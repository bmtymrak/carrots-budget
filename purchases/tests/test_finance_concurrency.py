"""Run with project.finance_test_settings: in-memory SQLite is not evidence."""
import datetime as dt
import threading
from concurrent.futures import ThreadPoolExecutor

from django.core.exceptions import ValidationError
from django.db import connections, OperationalError
from django.test import TransactionTestCase

from purchases.finance import finance_write
from purchases.models import Purchase, ActivityKind as K
from purchases.tests.test_finance_activity import ActivityFixture
from budgets.models import BudgetItem


class FinanceConcurrencyTests(ActivityFixture, TransactionTestCase):
    def setUp(self):
        if "memory" in str(connections["default"].settings_dict["NAME"]):
            self.skipTest("Run with --settings=project.finance_test_settings for file-backed SQLite.")
        self.setup_activity()

    def race(self, first_action, second_action):
        acquired = threading.Event()
        competing = threading.Event()

        def first():
            connections.close_all()
            try:
                with finance_write(self.user.pk):
                    acquired.set()
                    self.assertTrue(competing.wait(5))
                    first_action()
                return "saved"
            finally:
                connections.close_all()

        def second():
            connections.close_all()
            try:
                self.assertTrue(acquired.wait(5))
                competing.set()
                try:
                    with finance_write(self.user.pk):
                        second_action()
                    return "saved"
                except ValidationError:
                    return "rejected"
                except OperationalError as exc:
                    if "locked" not in str(exc) and "busy" not in str(exc):
                        raise
                    return "retry"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1, f2 = pool.submit(first), pool.submit(second)
            return f1.result(timeout=10), f2.result(timeout=10)

    def entry(self):
        Purchase.objects.create(user_id=self.user.pk, category_id=self.savings.pk,
                                activity_kind=K.CONTRIBUTION, amount=20, date=dt.date(2026, 1, 1))

    def change_type(self):
        item = BudgetItem.objects.get(pk=self.saving_item.pk)
        item.savings = False
        item.save()

    def delete_budget(self):
        BudgetItem.objects.filter(pk=self.saving_item.pk).delete()

    def test_entry_then_type_change_sees_new_transaction(self):
        self.assertEqual(self.race(self.entry, self.change_type), ("saved", "rejected"))
        self.saving_item.refresh_from_db()
        self.assertTrue(self.saving_item.savings)
        self.assertEqual(Purchase.objects.count(), 1)

    def test_type_change_then_entry_rejects_old_kind(self):
        self.assertEqual(self.race(self.change_type, self.entry), ("saved", "rejected"))
        self.assertFalse(Purchase.objects.exists())

    def test_entry_then_delete_keeps_supporting_budget(self):
        self.assertEqual(self.race(self.entry, self.delete_budget), ("saved", "rejected"))
        self.assertTrue(BudgetItem.objects.filter(pk=self.saving_item.pk).exists())

    def test_delete_then_entry_cannot_create_orphan_transaction(self):
        self.assertEqual(self.race(self.delete_budget, self.entry), ("saved", "rejected"))
        self.assertFalse(Purchase.objects.exists())

    def test_real_sqlite_busy_failure_rolls_back_then_can_be_retried(self):
        locked = threading.Event()
        attempted = threading.Event()

        def hold_lock():
            connections.close_all()
            try:
                with finance_write(self.user.pk):
                    locked.set()
                    self.assertTrue(attempted.wait(5))
            finally:
                connections.close_all()

        def busy_writer():
            connections.close_all()
            try:
                self.assertTrue(locked.wait(5))
                with connections["default"].cursor() as cursor:
                    cursor.execute("PRAGMA busy_timeout = 100")
                try:
                    self.entry()
                except OperationalError as exc:
                    self.assertIn("locked", str(exc))
                    return "retry"
                return "unexpected write"
            finally:
                attempted.set()
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            holder = pool.submit(hold_lock)
            writer = pool.submit(busy_writer)
            self.assertEqual(writer.result(timeout=10), "retry")
            holder.result(timeout=10)
        self.assertFalse(Purchase.objects.exists())
        self.entry()
        self.assertEqual(Purchase.objects.count(), 1)
