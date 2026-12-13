"""Offline, one-time review at migration 0011. See docs/backend-phase-0-pr-2b.md.

Run with the application stopped and a backup. No activation flag is involved.
Only reviewed activity kinds are changed; other repairs must be deliberate.
"""
import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "project.settings")


def fingerprint(row):
    data = {field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def private_json(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        json.dump(data, output, indent=2, default=str)
        output.write("\n")


def run(*, export=None, mapping=None, apply=False, audit_log=None):
    from django.db import connection, transaction
    from django.db.migrations.executor import MigrationExecutor
    checkpoint = ("purchases", "0011_purchase_activity_kind")
    final = ("purchases", "0012_require_reviewed_activity")
    executor = MigrationExecutor(connection)
    applied = executor.loader.applied_migrations
    if checkpoint not in applied or final in applied:
        raise ValueError("Stop at purchases migration 0011 before review; this script cannot edit a completed cutover.")
    if apply and (not mapping or not audit_log):
        raise ValueError("--apply requires --mapping and a new --audit-log path.")
    apps = executor.loader.project_state([checkpoint, ("budgets", "0007_expensesource_monthlyexpensesource")]).apps
    models = {name: apps.get_model("purchases", name) for name in ("Purchase", "RecurringPurchase")}
    validate = importlib.import_module("purchases.migrations.0012_require_reviewed_activity").review_issues
    if export:
        private_json(export, {"rows": [
            {"model": name, "id": row.pk, "before": row.activity_kind,
             "activity_kind": row.activity_kind, "fingerprint": fingerprint(row),
             "context": {field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}}
            for name, model in models.items() for row in model.objects.order_by("pk")
        ]})
    if not mapping:
        return validate(apps)
    with transaction.atomic():
        # Offline operation; historical models intentionally bypass runtime guards.
        changes, seen = [], set()
        for row in json.loads(Path(mapping).read_text())["rows"]:
            key = (row.get("model"), row.get("id"))
            if key[0] not in models or key in seen:
                raise ValueError("Unknown or duplicate mapping record.")
            seen.add(key)
            record = models[key[0]].objects.get(pk=key[1])
            if fingerprint(record) != row.get("fingerprint") or record.activity_kind != row.get("before"):
                raise ValueError("Stale mapping; export and review again.")
            if row.get("activity_kind") not in {"expense", "contribution", "savings_purchase"}:
                raise ValueError("Every mapped record requires an explicit valid activity kind.")
            before = fingerprint(record)
            record.activity_kind = row["activity_kind"]
            record.save(update_fields=["activity_kind"])
            changes.append({"model": key[0], "id": key[1], "before": row["before"],
                            "after": record.activity_kind, "before_fingerprint": before,
                            "after_fingerprint": fingerprint(record)})
        issues = validate(apps)
        if issues:
            raise ValueError("Review failed; no mapping changes applied.\n" + "\n".join(issues))
        if apply:
            # A commit failure may leave an attempted-change log: verify fingerprints.
            private_json(audit_log, {"changes": changes})
        else:
            transaction.set_rollback(True)
    return []


def main():
    import django
    django.setup()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export")
    parser.add_argument("--mapping")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--audit-log")
    options = vars(parser.parse_args())
    issues = run(**options)
    if issues:
        raise ValueError("\n".join(issues))
    print("Review passed." if not options["mapping"] else "Mapping applied." if options["apply"] else "Mapping checked; dry run rolled back.")


if __name__ == "__main__":
    main()
