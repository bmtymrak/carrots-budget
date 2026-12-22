import datetime as dt
import json
import tempfile
from pathlib import Path

from django.db import connection, IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.exceptions import IrreversibleError
from django.test import TransactionTestCase

from scripts.review_finance_activity import run, fingerprint


class FinanceMigrationTests(TransactionTestCase):
    old = ("purchases", "0010_receipt_purchase_receipt_and_more")
    checkpoint = ("purchases", "0011_purchase_activity_kind")
    new = ("purchases", "0012_require_reviewed_activity")
    latest = ("purchases", "0013_restrict_category_deletion")
    budgets = ("budgets", "0007_expensesource_monthlyexpensesource")

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate([target, self.budgets])
        return executor.loader.project_state([target, self.budgets]).apps

    def tearDown(self):
        # Historical rows may intentionally be invalid. Flush without runtime
        # guards before restoring the final schema for other test classes.
        from django.core.management import call_command
        call_command("flush", verbosity=0, interactive=False)
        self.migrate(self.latest)
        super().tearDown()

    def legacy(self):
        apps = self.migrate(self.old)
        user = apps.get_model("accounts", "CustomUser").objects.create(username="legacy")
        purchase = apps.get_model("purchases", "Purchase").objects.create(
            user_id=user.pk, amount=-20, date=None, savings=True)
        return user, purchase

    def test_upgrade_preserves_unresolved_history_and_refuses_cutover(self):
        user, row = self.legacy()
        apps = self.migrate(self.checkpoint)
        model = apps.get_model("purchases", "Purchase")
        saved = model.objects.get(pk=row.pk)
        self.assertEqual((saved.amount, saved.date, saved.savings, saved.activity_kind), (-20, None, True, None))
        with self.assertRaisesMessage(RuntimeError, "review required"):
            self.migrate(self.new)
        self.assertIsNone(model.objects.get(pk=row.pk).activity_kind)
        self.migrate(self.old)  # Safe while no kind has been stored.

    def test_review_dry_run_stale_mapping_apply_and_required_schema(self):
        user, row = self.legacy()
        apps = self.migrate(self.checkpoint)
        model = apps.get_model("purchases", "Purchase")
        with tempfile.TemporaryDirectory() as directory:
            mapping = Path(directory) / "review.json"
            audit = Path(directory) / "applied.json"
            self.assertTrue(run(export=mapping))
            content = json.loads(mapping.read_text())
            content["rows"][0]["activity_kind"] = "expense"  # Human-reviewed, not inferred.
            mapping.write_text(json.dumps(content))
            self.assertEqual(run(mapping=mapping), [])
            self.assertIsNone(model.objects.get(pk=row.pk).activity_kind)
            model.objects.filter(pk=row.pk).update(notes="edited since review")
            with self.assertRaisesMessage(ValueError, "Stale"):
                run(mapping=mapping, apply=True, audit_log=audit)
            self.assertFalse(audit.exists())
            content["rows"][0]["fingerprint"] = fingerprint(model.objects.get(pk=row.pk))
            mapping.write_text(json.dumps(content))
            run(mapping=mapping, apply=True, audit_log=audit)
            self.assertEqual(model.objects.get(pk=row.pk).activity_kind, "expense")
            self.assertEqual(json.loads(audit.read_text())["changes"][0]["before"], None)
            self.assertEqual(audit.stat().st_mode & 0o777, 0o600)
        apps = self.migrate(self.new)
        with self.assertRaisesMessage(ValueError, "completed cutover"):
            run()
        with self.assertRaises(IntegrityError), transaction.atomic():
            apps.get_model("purchases", "Purchase").objects.create(user_id=user.pk, activity_kind=None)
        with self.assertRaisesMessage(IrreversibleError, "Typed finance activity exists"):
            self.migrate(self.old)

    def test_review_rejects_partial_mapping_and_missing_month_without_mutation(self):
        user, row = self.legacy()
        apps = self.migrate(self.checkpoint)
        model = apps.get_model("purchases", "Purchase")
        category = apps.get_model("purchases", "Category").objects.create(user_id=user.pk, name="Missing budget")
        second = model.objects.create(user_id=user.pk, category_id=category.pk, date=dt.date(2026, 1, 1), amount=10)
        with tempfile.TemporaryDirectory() as directory:
            mapping = Path(directory) / "review.json"
            run(export=mapping)
            content = json.loads(mapping.read_text())
            for entry in content["rows"]:
                entry["activity_kind"] = "expense"
            mapping.write_text(json.dumps(content))
            with self.assertRaisesMessage(ValueError, "exactly one budget item"):
                run(mapping=mapping)
            self.assertEqual(model.objects.filter(activity_kind__isnull=True).count(), 2)
            content["rows"] = content["rows"][:1]
            mapping.write_text(json.dumps(content))
            with self.assertRaisesMessage(ValueError, "explicit activity kind"):
                run(mapping=mapping)
            self.assertEqual(model.objects.filter(activity_kind__isnull=True).count(), 2)
        model.objects.filter(pk=second.pk).update(activity_kind="expense")
        model.objects.filter(pk=row.pk).update(activity_kind="expense")
        with self.assertRaisesMessage(RuntimeError, "exactly one budget item"):
            self.migrate(self.new)

    def test_clean_install_requires_kind_for_both_entry_models(self):
        self.migrate(self.old)
        apps = self.migrate(self.new)
        user = apps.get_model("accounts", "CustomUser").objects.create(username="fresh")
        for name in ("Purchase", "RecurringPurchase"):
            with self.subTest(model=name), self.assertRaises(IntegrityError), transaction.atomic():
                apps.get_model("purchases", name).objects.create(user_id=user.pk, activity_kind=None)
