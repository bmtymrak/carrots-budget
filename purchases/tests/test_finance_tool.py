"""Exercise the offline CLI in a separate process, including output publication."""
from contextlib import closing
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from scripts.finance_plan import digest, recurring_review, reviewed_kinds
from scripts.finance_reuse import compare, read_baseline
from scripts.migrate_finance import BASE, BUDGETS, FINAL, ROOT, snapshot_hash


def approve(plan):
    return {
        **{key: plan[key] for key in ("version", "source_sha256", "plan_sha256")},
        "approved": [item["key"] for item in plan["groups"] + plan["repairs"]],
        "overrides": {},
    }


class RecurringReviewTests(SimpleTestCase):
    def test_category_change_explains_years_and_latest_suggestion(self):
        history = {"2024-01": True, "2023-12": False, "2024-02": True, "2025-01": True}
        savings, note = recurring_review(history, 300, True)
        self.assertTrue(savings)
        self.assertIn("Spending in 2023. Savings in 2024, 2025.", note)
        self.assertIn("Contribution", note)
        self.assertIn("Purchase from savings", note)
        history["2026-01"] = False
        savings, note = recurring_review(history, 0, True)
        self.assertFalse(savings)
        self.assertIn("latest budget uses spending", note)

    def test_zero_placeholder_preserves_unrelated_warnings(self):
        spending = {"2026-01": False}
        self.assertEqual(recurring_review(spending, 0, True), (False, ""))
        self.assertIn("paused", recurring_review(spending, 0, False)[1])
        self.assertIn("No budget", recurring_review({}, 0, True)[1])
        self.assertIn("negative", recurring_review(spending, -10, True)[1])


class ApprovalTests(SimpleTestCase):
    def test_baseline_rejects_corruption_and_incomplete_records(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "baseline.json"
            data = dict(version=1, source_sha256="a" * 64, plan_sha256="b" * 64,
                        activities={"Purchase-5": "c" * 64}, kinds={"Purchase-5": "expense"},
                        repairs={}, income={})
            for change in ({"checksum": "wrong"}, {"version": 2}, {"kinds": {}}, {"activities": []}):
                value = {**data, **change}
                value.setdefault("checksum", digest(value))
                path.write_text(json.dumps(value))
                with self.subTest(change=change), self.assertRaisesMessage(ValueError, "baseline"):
                    read_baseline(path)

    def test_disallowed_choice_is_never_carried(self):
        previous = dict(source_sha256="old", activities={"Purchase-1": "same"},
                        kinds={"Purchase-1": "savings_purchase"}, repairs={}, income={})
        current = dict(activities={"Purchase-1": "same"}, repairs={}, income={})
        plan = dict(groups=[dict(rows=[dict(key="Purchase-1", choices=["expense"])])])
        result = compare(plan, current, previous)
        self.assertEqual(result["carried"], {})
        self.assertEqual(result["changed"], ["Purchase-1"])

    def test_only_exact_approvals_and_valid_overrides_are_accepted(self):
        plan = dict(version=1, source_sha256="abc", plan_sha256="def", blockers=[],
                    repairs=[{"key": "repair"}], groups=[dict(key="group", rows=[
                        dict(key="Purchase-1", suggested="expense", choices=["expense"]),
                    ])])
        for change in ({"approved": ["group"]}, {"approved": ["group", "group"]},
                       {"overrides": {"Purchase-2": "expense"}},
                       {"overrides": {"Purchase-1": "savings_purchase"}},
                       {"plan_sha256": "old"}, {"source_sha256": "other"}, {"version": 0}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                reviewed_kinds(plan, {**approve(plan), **change})
        plan["blockers"].append("mixed category types")
        with self.assertRaises(ValueError):
            reviewed_kinds(plan, approve(plan))

    def test_sidecars_and_missing_sources_are_rejected(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "copy.sqlite3"
            with self.assertRaises(ValueError):
                snapshot_hash(path)
            self.assertFalse(path.exists())
            path.touch()
            Path(str(path) + "-wal").touch()
            with self.assertRaisesMessage(ValueError, "sidecar"):
                snapshot_hash(path)


class FinanceToolTests(TransactionTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.backup = self.folder / "input #1.sqlite3"
        self.decisions = self.folder / "decisions.json"
        apps = MigrationExecutor(connection).migrate([BASE, BUDGETS]).apps
        self.addCleanup(self.restore_schema)
        owner = apps.get_model("accounts", "CustomUser").objects.create(username="reviewer")
        year = apps.get_model("budgets", "YearlyBudget").objects.create(user=owner, date=dt.date(2026, 1, 1))
        month = apps.get_model("budgets", "MonthlyBudget")
        jan, feb = [month.objects.create(user=owner, yearly_budget=year, date=dt.date(2026, i, 1)) for i in (1, 2)]
        category = apps.get_model("purchases", "Category")
        food = category.objects.create(user=owner, name="Food")
        saving = category.objects.create(user=owner, name="Savings </script>")
        item = apps.get_model("budgets", "BudgetItem")
        for cat, amount in ((saving, 100), (food, None)):
            item.objects.create(user=owner, category=cat, amount=amount, savings=cat == saving,
                                yearly_budget=year, monthly_budget=jan)
        purchase = apps.get_model("purchases", "Purchase")
        self.entry = purchase.objects.create(user=owner, category=saving, date=jan.date, amount=100)
        purchase.objects.create(user=owner, category=saving, date=jan.date, amount=-25)
        purchase.objects.create(user=owner, category=food, date=feb.date, amount=10)
        purchase.objects.create(user=owner, date=feb.date, amount=5)
        recurring = apps.get_model("purchases", "RecurringPurchase")
        recurring.objects.create(user=owner, category=saving, item="Save", amount=100)
        recurring.objects.create(user=owner, category=food, item="Variable bill", amount=0)
        apps.get_model("purchases", "Income").objects.create(
            user=owner, category=saving, date=jan.date, amount=50)
        with closing(sqlite3.connect(self.backup)) as dest:
            connection.connection.backup(dest)
        self.initial = snapshot_hash(self.backup)

    def restore_schema(self):
        call_command("flush", verbosity=0, interactive=False)
        MigrationExecutor(connection).migrate([FINAL, BUDGETS])

    def cli(self, action, dest, *extra, status=0):
        output = self.folder / dest
        decoy = self.folder / "must-not-open.sqlite3"
        result = subprocess.run(
            [sys.executable, ROOT / "scripts/migrate_finance.py", action, self.backup, "--out", output, *extra],
            env={**os.environ, "CARROTS_DB_PATH": str(decoy)}, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, status, result.stderr + result.stdout)
        self.assertFalse(decoy.exists())
        return output

    def audit(self, status=0):
        folder = self.cli("audit", "review", status=status)
        html = (folder / "review.html").read_text()
        self.assertNotIn("Savings </script>", html)
        return json.loads(re.search(r'<script id="plan" type="application/json">(.*?)</script>', html)[1])

    def incremental(self, baseline, dest="incremental", status=0):
        folder = self.cli("audit", dest, "--reuse", baseline, status=status)
        html = (folder / "review.html").read_text()
        self.assertNotIn("Savings </script>", html)
        return [json.loads(re.search(f'<script id="{key}" type="application/json">(.*?)</script>', html)[1])
                for key in ("plan", "reuse")]

    def baseline(self):
        decisions = approve(self.audit())
        decisions["overrides"][f"Purchase-{self.entry.pk}"] = "savings_purchase"
        self.decisions.write_text(json.dumps(decisions))
        return self.cli("build", "trial", "--decisions", self.decisions, "--dry-run") / "baseline.json"

    def test_incremental_review_matches_records_in_mixed_groups_and_rechecks_repairs(self):
        baseline = self.baseline()
        key = f"Purchase-{self.entry.pk}"
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("UPDATE purchases_purchase SET notes='check me' WHERE amount < 0")
            deleted = db.execute("SELECT id FROM purchases_purchase WHERE category_id IS NULL").fetchone()[0]
            db.execute("DELETE FROM purchases_purchase WHERE id=?", (deleted,))
            inserted = db.execute("INSERT INTO purchases_purchase "
                                  "(item,date,amount,source,location,notes,category_id,user_id,savings,created_at,updated_at) "
                                  "SELECT 'new',date,amount,source,location,notes,category_id,user_id,savings,created_at,updated_at "
                                  "FROM purchases_purchase WHERE id=?", (self.entry.pk,)).lastrowid
            db.execute("UPDATE purchases_income SET amount=75")
            db.execute("UPDATE budgets_budgetitem SET notes='modified' WHERE amount IS NULL")
            db.commit()
        new_hash = snapshot_hash(self.backup)
        plan, reuse = self.incremental(baseline)
        self.assertEqual(reuse["source"], self.initial)
        self.assertEqual(plan["source_sha256"], new_hash)
        self.assertEqual(reuse["new"], [f"Purchase-{inserted}"])
        self.assertEqual(reuse["removed"]["activities"], [f"Purchase-{deleted}"])
        self.assertEqual(reuse["carried"][key], "savings_purchase")
        self.assertEqual(len(reuse["changed"]), 1)
        self.assertEqual(len(reuse["carried"]), 4)
        self.assertEqual(list(reuse["income"].values()), ["Changed"])
        self.assertEqual({k.split("-")[0]: v for k, v in reuse["repairs"].items()},
                         {"sign": "Changed", "blank": "Changed", "missing": "Reused"})
        self.assertEqual(reuse["pending_repairs"], 2)
        self.assertFalse(self.cli("build", "stale", "--decisions", self.decisions, status=2).exists())
        decisions = approve(plan)
        decisions["overrides"][key] = reuse["carried"][key]
        self.decisions.write_text(json.dumps(decisions))
        fresh = self.cli("build", "fresh", "--decisions", self.decisions, "--dry-run")
        self.assertEqual(read_baseline(fresh / "baseline.json")["kinds"][key], "savings_purchase")
        self.assertEqual(snapshot_hash(self.backup), new_hash)

    def test_context_changes_reopen_decisions_even_when_entries_are_untouched(self):
        baseline = self.baseline()
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("UPDATE budgets_budgetitem SET amount=200 WHERE savings=1")
            db.execute("UPDATE purchases_category SET name='Groceries' WHERE name='Food'")
            db.commit()
        plan, reuse = self.incremental(baseline)
        self.assertIn(f"Purchase-{self.entry.pk}", reuse["changed"])
        self.assertEqual(len(reuse["changed"]), 4)
        self.assertEqual(reuse["pending_repairs"], 3)
        self.assertFalse(plan["blockers"])
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("UPDATE budgets_budgetitem SET savings=0 WHERE savings=1")
            db.commit()
        plan, reuse = self.incremental(baseline, "changed-type")
        self.assertTrue(any(key.startswith("RecurringPurchase-") for key in reuse["changed"]))
        self.assertEqual(len(reuse["changed"]), 5)
        self.assertEqual(len(reuse["removed"]["repairs"]), 1)
        self.assertEqual(len(reuse["removed"]["income"]), 1)
        self.assertNotIn(f"Purchase-{self.entry.pk}", reuse["carried"])

    def test_missing_allocation_tracks_evidence_instead_of_next_insert_id(self):
        baseline = self.baseline()
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("UPDATE sqlite_sequence SET seq=1000 WHERE name='budgets_budgetitem'")
            db.commit()
        plan, reuse = self.incremental(baseline)
        missing = next(r for r in plan["repairs"] if r["key"].startswith("missing-"))
        self.assertEqual(missing["change"]["id"], 1001)
        self.assertEqual(reuse["repairs"][missing["key"]], "Reused")
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("UPDATE purchases_purchase SET notes='receipt changed' WHERE amount=10")
            db.execute("UPDATE purchases_recurringpurchase SET amount=0 WHERE item='Save'")
            db.commit()
        blocked, reuse = self.incremental(baseline, "changed", status=1)
        self.assertEqual(reuse["repairs"][missing["key"]], "Changed")
        self.assertTrue(blocked["blockers"])
        self.assertEqual(len(reuse["changed"]), 2)
        with self.assertRaisesMessage(ValueError, "blockers"):
            reviewed_kinds(blocked, approve(blocked))

    def test_audit_dry_run_and_build_preserve_source(self):
        plan = self.audit()
        self.assertEqual(len(plan["repairs"]), 3)
        self.assertEqual(len(plan["income"]), 1)
        templates = next(g for g in plan["groups"] if g["rows"][0]["model"] == "RecurringPurchase")
        self.assertEqual(templates["flagged"], 0)
        bill = next(r for r in templates["rows"] if r["item"] == "Variable bill")
        self.assertEqual(bill["choices"], ["expense"])
        self.assertEqual(bill["note"], "")
        decisions = approve(plan)
        decisions["overrides"][f"Purchase-{self.entry.pk}"] = "savings_purchase"
        self.decisions.write_text(json.dumps(decisions))
        trial = self.cli("build", "trial", "--decisions", self.decisions, "--dry-run")
        self.assertFalse((trial / "migrated.sqlite3").exists())
        final = self.cli("build", "final", "--decisions", self.decisions)
        baseline = final / "baseline.json"
        self.assertEqual(baseline.stat().st_mode & 0o777, 0o600)
        self.assertEqual(baseline.read_bytes(), (trial / "baseline.json").read_bytes())
        same, reuse = self.incremental(baseline)
        self.assertEqual(same, plan)
        self.assertEqual(len(reuse["carried"]), 6)
        self.assertEqual(reuse["pending_repairs"], 0)
        self.assertEqual(reuse["carried"][f"Purchase-{self.entry.pk}"], "savings_purchase")
        self.assertEqual((trial / "audit.json").read_bytes(), (final / "audit.json").read_bytes())
        report = json.loads((final / "audit.json").read_text())
        self.assertEqual(len(report["changes"]), 6)
        self.assertEqual(len(report["reports"]), 3)
        self.assertIn("125.00", (final / "reconciliation.html").read_text())
        path = final / "migrated.sqlite3"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),
                         json.loads((final / "checksums.json").read_text())[path.name])
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT sum(amount) FROM purchases_purchase "
                                        "WHERE activity_kind='savings_purchase'").fetchone(), (125,))
            self.assertEqual(db.execute("SELECT count(*) FROM budgets_budgetitem WHERE amount=0").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT amount, activity_kind FROM purchases_recurringpurchase "
                                        "ORDER BY amount").fetchall(), [(0, "expense"), (100, "contribution")])
            self.assertEqual(db.execute("SELECT amount FROM purchases_income").fetchone(), (50,))
            self.assertEqual(db.execute("SELECT max(name) FROM django_migrations WHERE app='purchases'").fetchone(),
                             (FINAL[1],))
        self.cli("build", "final", "--decisions", self.decisions, status=2)
        self.assertEqual(self.initial, snapshot_hash(self.backup))

    def test_zero_savings_template_still_blocks_migration(self):
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("UPDATE purchases_recurringpurchase SET amount=0 WHERE item='Save'")
            db.commit()
        plan = self.audit(status=1)
        self.assertTrue(any("amount above $0" in issue for issue in plan["blockers"]))
        templates = next(g for g in plan["groups"] if g["rows"][0]["model"] == "RecurringPurchase")
        self.assertEqual(templates["flagged"], 1)
        self.assertIn("above $0", templates["rows"][0]["note"])

    def test_changed_snapshot_cannot_use_old_decisions(self):
        self.decisions.write_text(json.dumps(approve(self.audit())))
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("UPDATE purchases_purchase SET notes='changed'")
            db.commit()
        output = self.cli("build", "stale", "--decisions", self.decisions, status=2)
        self.assertFalse(output.exists())

    def test_unresolved_rows_block_output_even_with_approvals(self):
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("UPDATE budgets_budgetitem SET amount=-1 WHERE amount IS NULL")
            db.commit()
        plan = self.audit(status=1)
        self.assertTrue(plan["blockers"])
        self.decisions.write_text(json.dumps(approve(plan)))
        output = self.cli("build", "blocked", "--decisions", self.decisions, status=2)
        self.assertFalse(output.exists())
