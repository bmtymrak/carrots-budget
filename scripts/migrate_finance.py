"""Review a standalone SQLite backup and build a verified, separate PR 2B database."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.finance_checks import check_history, legacy_totals, reconcile, states
from scripts.finance_plan import make_plan, mapping_rows, reviewed_kinds
from scripts.finance_reuse import compare, make_baseline, read_baseline, signatures
from scripts.review_finance_activity import private_json, run

BASE = ("purchases", "0010_receipt_purchase_receipt_and_more")
BUDGETS = ("budgets", "0007_expensesource_monthlyexpensesource")
CHECKPOINT = ("purchases", "0011_purchase_activity_kind")
FINAL = ("purchases", "0013_restrict_category_deletion")


def snapshot_hash(path):
    if not path.is_file():
        raise ValueError("Supply a standalone SQLite backup file.")
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(path) + suffix).exists():
            raise ValueError("SQLite sidecar detected. Use SQLite .backup to create a standalone snapshot.")
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def check_database(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed.")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("SQLite foreign key check failed.")


def load_snapshot(path):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    if connection.vendor != "sqlite" or connection.settings_dict["NAME"] != ":memory:":
        raise ValueError("The migration must run in a dedicated in-memory SQLite process.")
    source_hash = snapshot_hash(path)
    connection.ensure_connection()
    db = connection.connection
    if db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        raise ValueError("Expected an empty scratch database.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as src:
        src.execute("PRAGMA trusted_schema=OFF")
        src.execute("PRAGMA query_only=ON")
        src.backup(db)
    db.execute("PRAGMA trusted_schema=OFF")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view')").fetchone():
        raise ValueError("Unexpected triggers or views. Review this backup separately.")
    check_database(db)
    executor = MigrationExecutor(connection)
    applied = executor.loader.applied_migrations
    if BASE not in applied or BUDGETS not in applied or any(
        app == "purchases" and name > BASE[1] for app, name in applied
    ):
        raise ValueError("Expected purchases 0010 and budgets 0007. Start from a fresh pre-PR-2B backup.")
    executor.loader.check_consistent_history(connection)
    if snapshot_hash(path) != source_hash:
        raise ValueError("Source changed during copy. Take another backup.")
    return db, source_hash


def migrate_to(target):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    plan = executor.migration_plan([target])
    if any(backwards or migration.app_label != "purchases" for migration, backwards in plan):
        raise ValueError("Unexpected migration path. Check the backup's migration history.")
    return executor.migrate([target], plan=plan).apps


def report(path, data, template):
    from django.template import Context, Engine

    html = Engine(dirs=[str(ROOT / "scripts" / "templates")]).get_template(template)
    with path.open("x", encoding="utf-8") as file:
        file.write(html.render(Context(data, use_l10n=False)))


def publish(db, out):
    # The private staging directory is on the destination filesystem. Only
    # expose the final name once the standalone output has passed its checks.
    with TemporaryDirectory(dir=out) as tmp:
        candidate = Path(tmp) / "candidate.sqlite3"
        with closing(sqlite3.connect(candidate)) as result:
            db.backup(result)
            result.execute("PRAGMA journal_mode=DELETE")
            check_database(result)
        checksum = snapshot_hash(candidate)
        private_json(out / "checksums.json", {"migrated.sqlite3": checksum})
        os.link(candidate, out / "migrated.sqlite3")


def execute(args):
    source = args.backup.resolve(strict=True)
    out = args.out.resolve()
    if out.exists():
        raise ValueError("Choose a new output directory. Existing runs are never overwritten.")
    db, source_hash = load_snapshot(source)
    original = states(db)
    apps = migrate_to(CHECKPOINT)
    before = legacy_totals(apps)
    plan = make_plan(apps, source_hash)
    print(f"Backup {source_hash[:12]} · {plan['purchases']} purchases, "
          f"{plan['recurring']} recurring definitions, {plan['incomes']} income records.")
    if args.action == "audit":
        reuse = None
        if args.reuse:
            reuse = compare(plan, signatures(apps, original, plan), read_baseline(args.reuse))
            print(f"Reused {len(reuse['carried'])} activities. {len(reuse['new'])} new, "
                  f"{len(reuse['changed'])} changed, {len(reuse['removed']['activities'])} removed. "
                  f"{reuse['pending_repairs']} repairs need review.")
        out.mkdir(mode=0o700, parents=True)
        report(out / "review.html", {"plan": plan, "reuse": reuse}, "finance_review.html")
        print(f"{len(plan['repairs'])} proposed repairs, {len(plan['blockers'])} blockers. "
              f"Open {out / 'review.html'} locally.")
        return 1 if plan["blockers"] else 0

    decisions = json.loads(args.decisions.read_text(encoding="utf-8"))
    kinds = reviewed_kinds(plan, decisions)
    baseline = make_baseline(plan, signatures(apps, original, plan), kinds)
    out.mkdir(mode=0o700, parents=True)
    with TemporaryDirectory(dir=out) as tmp:
        mapping = Path(tmp) / "mapping.json"
        log = Path(tmp) / "log.json"
        private_json(mapping, {"rows": list(mapping_rows(apps, kinds))})
        # The only write target is disposable, even for a full build.
        run(mapping=mapping, apply=True, audit_log=log)
        changes = json.loads(log.read_text())["changes"]
    migrate_to(FINAL)
    check_database(db)
    check_history(original, states(db), plan["repairs"], kinds)
    comparisons = reconcile(before)
    if snapshot_hash(source) != source_hash:
        raise ValueError("Source changed during review. No database published.")
    private_json(out / "audit.json", dict(decisions=decisions, repairs=plan["repairs"],
                                          changes=changes, reports=comparisons))
    report(out / "reconciliation.html", dict(plan=plan, comparisons=comparisons,
           counts=dict(Counter(kinds.values())), dry_run=args.dry_run), "finance_reconciliation.html")
    print(f"Verified {len(changes)} classifications and {len(comparisons)} reports. "
          f"See {out / 'reconciliation.html'}.")
    private_json(out / "baseline.json", baseline)
    if args.dry_run:
        print("Dry run complete. No database written.")
    else:
        publish(db, out)
        print(f"Verified copy: {out / 'migrated.sqlite3'}. No live database was switched.")
    print(f"Reuse these approvals on a future audit with --reuse {out / 'baseline.json'}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("audit", "build"):
        action = sub.add_parser(name)
        action.add_argument("backup", type=Path, help="Standalone, pre-0011 SQLite backup")
        action.add_argument("--out", required=True, type=Path, help="New private directory")
        if name == "build":
            action.add_argument("--decisions", required=True, type=Path, help="Review export for this backup")
            action.add_argument("--dry-run", action="store_true", help="Run all checks without saving a database")
        else:
            action.add_argument("--reuse", type=Path, help="Prefill unchanged decisions from a verified baseline.json")
    args = parser.parse_args()
    os.umask(0o077)
    os.environ.update(DJANGO_SETTINGS_MODULE="project.settings", CARROTS_DB_PATH=":memory:")
    import django
    django.setup()
    from django.db import DatabaseError
    try:
        return execute(args)
    except (OSError, ValueError, sqlite3.Error, DatabaseError, RuntimeError) as exc:
        parser.exit(2, f"Stopped: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
