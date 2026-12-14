import datetime as dt
from decimal import Decimal as D
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import connection, OperationalError
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from budgets.models import YearlyBudget, BudgetItem, Rollover
from budgets.services import BudgetService
from purchases.finance import finance_write
from purchases.models import ActivityKind as K, Category, Purchase, Income, Receipt, RecurringPurchase
from purchases.services import save_purchases_with_receipts, save_purchase_with_receipt, save_receipt_with_purchases
from purchases.tests.factories import UserFactory


class ActivityFixture:
    def setup_activity(self):
        self.user = UserFactory()
        self.year = YearlyBudget.objects.create(user=self.user, date=dt.date(2026, 1, 1))
        self.month = self.year.monthly_budgets.get(date__month=1)
        self.savings = Category.objects.create(user=self.user, name="Repairs")
        self.spending = Category.objects.create(user=self.user, name="Food")
        self.saving_item = self.budget(self.savings, "200", True)
        self.spending_item = self.budget(self.spending, "100", False)

    def budget(self, category, amount, savings, month=None):
        return BudgetItem.objects.create(user=self.user, category=category, amount=D(amount), savings=savings,
                                         monthly_budget=month or self.month, yearly_budget=self.year)

    def purchase(self, kind=K.CONTRIBUTION, amount="30", category=None, date=None, **kwargs):
        return Purchase.objects.create(user=self.user, category=category or self.savings,
                                       date=date or dt.date(2026, 1, 15), amount=D(amount),
                                       activity_kind=kind, **kwargs)

    def monthly(self):
        return BudgetService().get_monthly_budget_context(self.user, 2026, 1)

    def yearly(self, month=1):
        return BudgetService().get_yearly_budget_context(self.user, 2026, month)


class FinanceReportTests(ActivityFixture, TestCase):
    def setUp(self):
        self.setup_activity()

    def test_approved_contribution_income_purchase_and_rollover_example(self):
        self.purchase()
        self.purchase(K.SAVINGS_PURCHASE, "100")
        Income.objects.create(user=self.user, category=self.savings, date=dt.date(2026, 1, 5), amount=50)
        Income.objects.create(user=self.user, date=dt.date(2026, 1, 5), amount=500)
        self.purchase(K.EXPENSE, "80", self.spending)
        prior = YearlyBudget.objects.create(user=self.user, date=dt.date(2025, 1, 1))
        Rollover.objects.create(user=self.user, yearly_budget=prior, category=self.savings, amount=500)
        Rollover.objects.create(user=self.user, yearly_budget=prior, category=self.spending, amount=300)
        month = self.monthly()
        row = month["savings_items"][0]
        self.assertEqual((row.saved, row.diff, row.usage_percent), (80, 170, 15))
        self.assertEqual((month["total_spent"], month["total_actual_spent"], month["total_plan_usage"]), (80, 180, 110))
        self.assertEqual(month["budgeted_income_spent_diff"], 390)
        self.assertEqual(month["total_spending_remaining"]["amount"], 20)
        year = self.yearly()
        row = year["savings_items_combined"][0]
        self.assertEqual((row["fund_balance"], row["diff"], row["usage_total"], row["usage_ytd"]), (480, 170, 15, 15))
        spending = year["budget_items_combined"][0]
        self.assertEqual((spending["diff"], spending["diff_ytd"], spending["fund_balance"]), (20, 20, 320))
        self.assertEqual(year["total_fund_balance"], 800)
        self.assertEqual(year["total_spending_remaining"], 20)
        self.assertEqual(year["total_usage"], 37)
        self.assertEqual(year["total_usage_ytd"], 37)
        self.assertEqual(year["budgeted_income_spent_diff"], 390)
        self.assertEqual(year["total_spent_saved"], 160)  # Gross additions still include I.

    def test_above_plan_and_negative_fund_preserve_actuals(self):
        self.purchase(amount="250")
        self.purchase(K.SAVINGS_PURCHASE, "1000")
        row = self.monthly()["savings_items"][0]
        self.assertEqual((row.diff, row.above_plan, row.usage_percent), (-50, 50, 125))
        year = self.yearly()
        self.assertEqual(year["savings_items_combined"][0]["fund_balance"], -750)
        self.assertEqual((year["total_actual_spent"], year["total_spending_spent"]), (1000, 0))
        self.client.force_login(self.user)
        response = self.client.get(reverse("yearly_detail", args=[2026]))
        self.assertContains(response, "50.00 above plan")
        self.assertContains(response, "shortfall")
        self.assertContains(response, "125%")

    def test_zero_plan_no_percentage_and_zero_fund(self):
        self.saving_item.amount = 0
        self.saving_item.save()
        self.purchase(amount="25")
        self.purchase(K.SAVINGS_PURCHASE, "25")
        row = self.monthly()["savings_items"][0]
        self.assertIsNone(row.usage_percent)
        self.assertEqual(row.above_plan, 25)
        self.assertEqual(self.yearly()["total_savings_fund_balance"], 0)
        self.client.force_login(self.user)
        response = self.client.get(reverse("monthly_detail", args=[2026, 1]))
        self.assertContains(response, "No plan")
        self.assertNotContains(response, "None%")
        self.assertNotContains(response, "Full-year fund balance")

    def test_period_cutoffs_and_user_isolation(self):
        february = self.year.monthly_budgets.get(date__month=2)
        self.budget(self.savings, "100", True, february)
        self.purchase(amount="30")
        self.purchase(K.SAVINGS_PURCHASE, "40")
        self.purchase(K.SAVINGS_PURCHASE, "70", date=dt.date(2026, 2, 1))
        self.purchase(amount="90", date=dt.date(2026, 2, 28))
        other = UserFactory()
        Purchase.objects.create(user=other, date=dt.date(2026, 1, 1), amount=999, activity_kind=K.EXPENSE)
        january = self.yearly()
        self.assertEqual((january["total_actual_spent"], january["total_actual_spent_ytd"]), (110, 40))
        self.assertEqual((january["total_contributions"], january["total_contributions_ytd"]), (120, 30))
        self.assertEqual((january["savings_usage"], january["savings_usage_ytd"]), (40, 15))
        self.assertEqual(self.yearly(2)["total_actual_spent_ytd"], 110)
        self.assertEqual(self.monthly()["total_actual_spent"], 40)

    def test_query_count_stays_constant_with_more_categories(self):
        def count():
            with CaptureQueriesContext(connection) as captured:
                self.yearly()
                self.monthly()
            return len(captured)
        small = count()
        for index in range(8):
            cat = Category.objects.create(user=self.user, name=f"Fund {index}")
            self.budget(cat, "100", True)
            self.purchase(K.CONTRIBUTION, "20", cat)
            self.purchase(K.SAVINGS_PURCHASE, "5", cat)
        self.assertEqual(count(), small)

    def test_monthly_activity_reconciles_with_yearly_and_ytd_reports(self):
        february = self.year.monthly_budgets.get(date__month=2)
        self.budget(self.savings, "200", True, february)
        self.budget(self.spending, "100", False, february)
        prior = YearlyBudget.objects.create(user=self.user, date=dt.date(2025, 1, 1))
        Rollover.objects.create(user=self.user, yearly_budget=prior, category=self.savings, amount=500)
        Rollover.objects.create(user=self.user, yearly_budget=prior, category=self.spending, amount=300)
        for month, expense, contribution, withdrawal, income in (
            (1, "80", "30", "100", "50"),
            (2, "10", "70", "40", "25"),
        ):
            date = dt.date(2026, month, 1)
            self.purchase(K.EXPENSE, expense, self.spending, date)
            self.purchase(K.CONTRIBUTION, contribution, self.savings, date)
            self.purchase(K.SAVINGS_PURCHASE, withdrawal, self.savings, date)
            Income.objects.create(user=self.user, category=self.savings, amount=D(income), date=date)
            Income.objects.create(user=self.user, category=self.spending, amount=20, date=date)
            Income.objects.create(user=self.user, amount=500, date=date)
            Purchase.objects.create(user=self.user, amount=7, date=date, activity_kind=K.EXPENSE)

        service = BudgetService()
        january = self.monthly()
        february = service.get_monthly_budget_context(self.user, 2026, 2)
        year_january = self.yearly(1)
        year_february = self.yearly(2)
        for key in (
            "total_budgeted", "total_spent_saved", "total_remaining",
            "total_contributions", "total_savings_spent", "total_actual_spent",
            "total_plan_usage",
        ):
            with self.subTest(total=key):
                self.assertEqual(year_january[key], january[key] + february[key])
                self.assertEqual(year_january[f"{key}_ytd"], january[key])
                self.assertEqual(year_february[f"{key}_ytd"], year_january[key])
                self.assertEqual(year_february[key], year_january[key])
        for key in (
            "total_spending_budgeted", "total_spending_spent", "total_spending_remaining",
            "total_savings_budgeted", "total_saved", "total_savings_remaining",
        ):
            with self.subTest(total=key):
                self.assertEqual(year_january[key], january[key]["amount"] + february[key]["amount"])
                self.assertEqual(year_january[f"{key}_ytd"], january[key]["amount"])

        savings_row = year_january["savings_items_combined"][0]
        spending_row = year_january["budget_items_combined"][0]
        self.assertIsInstance(january["savings_items"][0], BudgetItem)
        self.assertIsInstance(savings_row, dict)
        self.assertEqual(savings_row["diff"], sum(month["savings_items"][0].diff for month in (january, february)))
        self.assertEqual(spending_row["diff"], sum(month["budget_items"][0].diff for month in (january, february)))
        self.assertEqual(savings_row["fund_balance"], 535)
        self.assertEqual(spending_row["fund_balance"], 450)
        self.assertEqual(year_january["total_fund_balance"], year_february["total_fund_balance"])
        self.assertNotIn("total_fund_balance", january)
        self.assertFalse(hasattr(january["savings_items"][0], "fund_balance"))


class FinanceWriteTests(ActivityFixture, TestCase):
    def setUp(self):
        self.setup_activity()
        self.client.force_login(self.user)

    def test_savings_kinds_require_positive_amount_date_category(self):
        for kind in (K.CONTRIBUTION, K.SAVINGS_PURCHASE):
            for overrides in ({"amount": 0}, {"amount": -1}, {"amount": None}, {"date": None}, {"category": None}):
                values = dict(user=self.user, category=self.savings, amount=20, date=dt.date(2026, 1, 1), activity_kind=kind)
                values.update(overrides)
                with self.subTest(kind=kind, overrides=overrides), self.assertRaises(ValidationError):
                    Purchase.objects.create(**values)
        self.assertFalse(Purchase.objects.exists())

    def test_direct_saves_enforce_decimal_places_and_digit_limits(self):
        for amount in ("0.001", "12.345", "10000000000.00"):
            with self.subTest(amount=amount), self.assertRaises(ValidationError):
                self.purchase(amount=amount)
        self.assertFalse(Purchase.objects.exists())

        for amount in ("0.01", "9999999999.99"):
            purchase = self.purchase(amount=amount)
            purchase.refresh_from_db()
            self.assertEqual(purchase.amount, D(amount))

    def test_float_amounts_preserve_cents_without_rounding_invalid_values(self):
        income = Income.objects.create(user=self.user, amount=1.99)
        income.amount = 1.999
        with self.assertRaises(ValidationError):
            income.save()
        income.refresh_from_db()
        self.assertEqual(income.amount, D("1.99"))

    def test_partial_saves_validate_only_the_amount_being_persisted(self):
        purchase = self.purchase(amount="12.34")
        purchase.amount = D("0.001")
        purchase.notes = "Keep this change"
        purchase.save(update_fields=["notes"])
        with self.assertRaises(ValidationError):
            purchase.save(update_fields=["amount"])
        purchase.refresh_from_db()
        self.assertEqual((purchase.amount, purchase.notes), (D("12.34"), "Keep this change"))

    def test_fractional_cents_are_rejected_across_finance_models(self):
        for instance, name in (
            (Income(user=self.user), "amount"),
            (RecurringPurchase(user=self.user, category=self.savings, item="Transfer",
                               activity_kind=K.CONTRIBUTION), "amount"),
            (self.saving_item, "amount"),
            (Rollover(user=self.user, category=self.savings, yearly_budget=self.year), "amount"),
            (self.month, "expected_income"),
        ):
            with self.subTest(model=type(instance).__name__):
                setattr(instance, name, "12.345")
                with self.assertRaisesMessage(ValidationError, "decimal places"):
                    instance.save()

    def test_fractional_cents_reject_entire_receipt_before_any_writes(self):
        lines = [
            Purchase(user=self.user, category=self.savings, date=self.month.date,
                     activity_kind=K.CONTRIBUTION, amount=D(amount))
            for amount in ("10.00", "0.001")
        ]
        with finance_write(self.user):
            with self.assertRaises(ValidationError):
                save_purchases_with_receipts(self.user, lines)
        self.assertFalse(Receipt.objects.exists())
        self.assertFalse(Purchase.objects.exists())

    def test_monthly_matching_for_purchase_and_income_including_zero_budget(self):
        self.saving_item.amount = 0
        self.saving_item.save()
        self.purchase()
        Income.objects.create(user=self.user, category=self.savings, amount=0, date=dt.date(2026, 1, 1))
        for model, kwargs in [(Purchase, {"activity_kind": K.CONTRIBUTION}), (Income, {})]:
            with self.subTest(model=model), self.assertRaisesMessage(ValidationError, "budget item"):
                model.objects.create(user=self.user, category=self.savings, amount=10, date=dt.date(2026, 2, 1), **kwargs)

    def test_foreign_owner_and_kind_mismatch(self):
        other = UserFactory()
        foreign = Category.objects.create(user=other, name="Foreign")
        for kind, cat in [(K.EXPENSE, self.savings), (K.CONTRIBUTION, self.spending), (K.CONTRIBUTION, foreign)]:
            with self.subTest(kind=kind, cat=cat.pk), self.assertRaises(ValidationError):
                self.purchase(kind, category=cat)

    def test_type_change_updates_whole_year_only_and_preserves_other_fields(self):
        feb = self.year.monthly_budgets.get(date__month=2)
        second = self.budget(self.savings, "45", True, feb)
        second.notes = "Keep these notes"
        second.save()
        self.saving_item.savings = False
        self.saving_item.save()
        second.refresh_from_db()
        self.assertFalse(second.savings)
        self.assertEqual((second.amount, second.notes), (45, "Keep these notes"))
        self.assertEqual(self.year.budget_items.filter(category=self.savings, savings=True).count(), 0)

    def test_failed_type_change_rolls_back_peers_when_caller_catches_validation_error(self):
        february = self.year.monthly_budgets.get(date__month=2)
        peer = self.budget(self.spending, "45", False, february)

        with finance_write(self.user):
            self.spending_item.savings = True
            self.spending_item.amount = D("-50")
            with self.assertRaisesMessage(ValidationError, "nonnegative budget amount"):
                self.spending_item.save()

            self.saving_item.notes = "Unrelated edit"
            self.saving_item.save(update_fields=["notes"])

        self.spending_item.refresh_from_db()
        peer.refresh_from_db()
        self.saving_item.refresh_from_db()
        self.assertFalse(self.spending_item.savings)
        self.assertEqual(self.spending_item.amount, 100)
        self.assertFalse(peer.savings)
        self.assertEqual(self.saving_item.notes, "Unrelated edit")

    def test_zero_income_locks_type_but_amount_and_notes_edit_is_allowed(self):
        Income.objects.create(user=self.user, category=self.savings, date=dt.date(2026, 1, 1), amount=0)
        self.saving_item.savings = False
        with self.assertRaisesMessage(ValidationError, "locked"):
            self.saving_item.save()
        self.saving_item.refresh_from_db()
        self.saving_item.amount = 0
        self.saving_item.notes = "Still editable"
        self.saving_item.save()
        self.assertEqual(self.saving_item.notes, "Still editable")

    def test_creation_and_reassignment_cannot_bypass_type_or_matching(self):
        feb = self.year.monthly_budgets.get(date__month=2)
        with self.assertRaisesMessage(ValidationError, "same spending/savings type"):
            self.budget(self.savings, "10", False, feb)
        self.purchase()
        self.saving_item.category = self.spending
        self.saving_item.savings = False
        with self.assertRaises(ValidationError):
            self.saving_item.save()

    def test_budget_category_and_period_deletion_are_protected(self):
        self.purchase()
        for obj in (self.saving_item, self.savings, self.month, self.year):
            with self.subTest(model=type(obj)), self.assertRaises(ValidationError):
                obj.delete()
        with self.assertRaises(ValidationError):
            BudgetItem.objects.filter(user=self.user).delete()
        self.assertEqual(BudgetItem.objects.filter(user=self.user).count(), 2)

    def test_partial_saves_validate_persisted_category_and_kind_together(self):
        purchase = self.purchase()
        purchase.category = self.spending
        purchase.activity_kind = K.EXPENSE
        for field in ("category", "category_id", "activity_kind"):
            with self.subTest(field=field), self.assertRaisesMessage(ValidationError, "Activity must match"):
                purchase.save(update_fields=[field])
        self.assertEqual(self.yearly()["total_contributions"], 30)
        purchase.save(update_fields=["category_id", "activity_kind"])
        self.assertEqual(self.yearly()["total_actual_spent"], 30)

    def test_stale_partial_save_uses_new_month_and_preserves_local_edits(self):
        purchase = self.purchase()
        stale = Purchase.objects.get(pk=purchase.pk)
        february = self.year.monthly_budgets.get(date__month=2)
        self.budget(self.savings, "50", True, february)
        purchase.date = february.date
        purchase.save(update_fields=["date"])
        stale.category = self.spending
        stale.activity_kind = K.EXPENSE
        with self.assertRaisesMessage(ValidationError, "exactly one budget item"):
            stale.save(update_fields=["category", "activity_kind"])
        stale.notes = "Keep this"
        stale.save(update_fields=["notes"])
        self.assertEqual(stale.category, self.spending)
        purchase.refresh_from_db()
        self.assertEqual((purchase.category, purchase.date, purchase.notes),
                         (self.savings, february.date, "Keep this"))

    def test_stale_instance_cannot_delete_reassigned_budget_with_activity(self):
        stale = BudgetItem.objects.get(pk=self.saving_item.pk)
        new = Category.objects.create(user=self.user, name="Travel")
        self.saving_item.category = new
        self.saving_item.save()
        self.purchase(category=new)
        with self.assertRaisesMessage(ValidationError, "supports purchases"):
            stale.delete()
        self.assertEqual(self.yearly()["total_contributions"], 30)

    def test_account_cascade_removes_its_own_finance_history(self):
        other = UserFactory()
        untouched = Purchase.objects.create(user=other, amount=10, activity_kind=K.EXPENSE)
        recurring = RecurringPurchase.objects.create(
            user=self.user, category=self.savings, item="Repair", amount=30, activity_kind=K.CONTRIBUTION,
        )
        receipt = Receipt.objects.create(user=self.user, date=self.month.date)
        purchase = self.purchase(recurring_purchase=recurring, receipt=receipt)
        Income.objects.create(user=self.user, category=self.savings, date=self.month.date, amount=50)
        self.user.delete()
        for instance in (purchase, recurring, receipt, self.savings, self.year, self.saving_item):
            self.assertFalse(type(instance).objects.filter(pk=instance.pk).exists())
        self.assertTrue(Purchase.objects.filter(pk=untouched.pk).exists())

    def test_account_queryset_deletion_allows_cascade(self):
        self.purchase()
        type(self.user).objects.filter(pk=self.user.pk).delete()
        self.assertFalse(Purchase.objects.filter(user_id=self.user.pk).exists())

    def test_batch_receipt_creation_rolls_back_every_line(self):
        rows = [Purchase(user=self.user, category=category, amount=10, date=dt.date(2026, 1, 1), activity_kind=K.CONTRIBUTION)
                for category in (self.savings, self.spending)]
        with self.assertRaises(ValidationError):
            save_purchases_with_receipts(self.user, rows)
        self.assertFalse(Purchase.objects.exists())
        self.assertFalse(Receipt.objects.exists())

    def test_receipt_date_propagation_validates_every_sibling(self):
        lines = [Purchase(user=self.user, category=category, amount=10, date=dt.date(2026, 1, 1), activity_kind=kind)
                 for category, kind in [(self.savings, K.CONTRIBUTION), (self.spending, K.EXPENSE)]]
        receipt = save_purchases_with_receipts(self.user, lines)[0]
        feb = self.year.monthly_budgets.get(date__month=2)
        self.budget(self.savings, "50", True, feb)
        lines[0].date = dt.date(2026, 2, 1)
        with self.assertRaises(ValidationError):
            save_purchase_with_receipt(lines[0])
        receipt.refresh_from_db()
        self.assertEqual(receipt.date, dt.date(2026, 1, 1))
        self.assertEqual(set(Purchase.objects.values_list("date", flat=True)), {dt.date(2026, 1, 1)})
        self.budget(self.spending, "50", False, feb)
        save_purchase_with_receipt(lines[0])
        self.assertEqual(set(Purchase.objects.values_list("date", flat=True)), {dt.date(2026, 2, 1)})
        self.assertEqual(set(Purchase.objects.values_list("activity_kind", flat=True)), {K.CONTRIBUTION, K.EXPENSE})

    def test_complete_receipt_edit_rejects_invalid_effective_month(self):
        line = self.purchase()
        receipt = Receipt.objects.create(user=self.user, date=line.date)
        line.receipt = receipt
        line.save()
        receipt.date = dt.date(2026, 3, 1)
        with self.assertRaises(ValidationError):
            save_receipt_with_purchases(receipt, [line])
        line.refresh_from_db()
        self.assertEqual(line.date.month, 1)

    def test_bulk_import_and_update_cannot_bypass_validation(self):
        purchase = self.purchase()
        with self.assertRaises(ValidationError):
            Purchase.objects.filter(pk=purchase.pk).update(activity_kind=None)
        with self.assertRaises(ValidationError):
            Purchase.objects.bulk_create([Purchase(user=self.user)])

    def formset(self, category, kind="", date="2026-01-15"):
        return {"form-TOTAL_FORMS": "1", "form-INITIAL_FORMS": "0", "form-MAX_NUM_FORMS": "1000",
                "form-0-date": date, "form-0-item": "test", "form-0-amount": "25", "form-0-category": category.pk,
                "form-0-activity_kind": kind}

    def test_http_entry_requires_savings_choice_and_ordinary_entry_needs_none(self):
        url = reverse("purchase_create")
        response = self.client.post(url, self.formset(self.savings))
        self.assertContains(response, "Choose a savings action")
        self.assertFalse(Purchase.objects.exists())
        response = self.client.post(url, self.formset(self.spending))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Purchase.objects.get().activity_kind, K.EXPENSE)
        response = self.client.post(url, self.formset(self.savings, K.SAVINGS_PURCHASE))
        self.assertIn("HX-Redirect", response)
        self.assertEqual(Purchase.objects.filter(activity_kind=K.SAVINGS_PURCHASE).count(), 1)

    def test_savings_entry_shows_field_errors_before_database_constraints(self):
        url = reverse("purchase_create")
        for kind in (K.CONTRIBUTION, K.SAVINGS_PURCHASE):
            for amount in ("", "0", "-10"):
                with self.subTest(kind=kind, amount=amount):
                    data = self.formset(self.savings, kind)
                    data["form-0-amount"] = amount
                    response = self.client.post(url, data, HTTP_HX_REQUEST="true")
                    self.assertContains(response, "Enter a savings amount greater than zero.")
                    self.assertNotContains(response, "purchase_positive_savings")
            data = self.formset(self.savings, kind)
            data["form-0-category"] = ""
            self.assertContains(self.client.post(url, data), "Choose a savings category.")
        self.assertFalse(Purchase.objects.exists())

    def test_invalid_savings_edits_show_errors_and_preserve_amount(self):
        purchase = self.purchase()
        url = reverse("purchase_edit_htmx", args=[purchase.pk])
        data = {"category": self.savings.pk, "amount": "0", "date": purchase.date,
                "activity_kind": K.CONTRIBUTION}
        self.assertContains(self.client.post(url, data), "Enter a savings amount greater than zero.")
        purchase.receipt = Receipt.objects.create(user=self.user, date=purchase.date)
        purchase.save()
        receipt_data = self.formset(self.savings, K.CONTRIBUTION)
        receipt_data.update({"form-INITIAL_FORMS": "1", "form-0-id": purchase.pk,
                             "form-0-amount": "-1", "date": purchase.date})
        self.assertContains(self.client.post(url, receipt_data), "Enter a savings amount greater than zero.")
        purchase.refresh_from_db()
        self.assertEqual(purchase.amount, 30)

    def test_stale_recurring_kind_rejects_the_submission(self):
        recurring = RecurringPurchase.objects.create(
            user=self.user, category=self.savings, amount=15, item="Saving", activity_kind=K.CONTRIBUTION,
        )
        url = reverse("recurring_purchase_add_to_month", args=[2026, 1])
        response = self.client.get(url)
        self.assertContains(response, "Contribution to savings")
        self.assertContains(response, 'name="form-0-expected_kind" value="contribution"')
        recurring.activity_kind = K.SAVINGS_PURCHASE
        recurring.save()
        data = {"form-TOTAL_FORMS": "1", "form-INITIAL_FORMS": "1", "form-0-selected": "on",
                "form-0-recurring_purchase_id": recurring.pk, "form-0-date": "2026-01-20",
                "form-0-amount": "15", "form-0-category": self.savings.pk}
        for expected in (K.CONTRIBUTION, ""):
            data["form-0-expected_kind"] = expected
            self.assertContains(self.client.post(url, data), "The activity type changed")
        recurring.is_active = False
        recurring.save()
        self.assertContains(self.client.post(url, data, HTTP_HX_REQUEST="true"), "Recurring purchases changed")
        self.assertFalse(Purchase.objects.exists())
        self.assertFalse(Receipt.objects.exists())

    def test_protected_delete_returns_a_navigable_page(self):
        self.purchase()
        url = reverse("budget_item_delete", args=[2026, 1, self.savings.name])
        response = self.client.post(url, {"delete-all": "true"})
        self.assertContains(response, "supports purchases or income")
        self.assertContains(response, reverse("monthly_detail", args=[2026, 1]))
        self.assertTemplateUsed(response, "_layouts/app.html")

    def test_checklist_errors_retarget_the_modal_even_on_lock_conflicts(self):
        url = reverse("expense_source_toggle", args=[2026, 1, 1])
        for error, status in ((ValidationError("paused"), 200), (OperationalError("locked"), 503)):
            with patch("purchases.middleware.finance_write", side_effect=error):
                response = self.client.post(url, HTTP_HX_REQUEST="true", HTTP_HX_TARGET="expense-source-checklist")
            self.assertEqual(response.status_code, status)
            self.assertEqual(response["HX-Retarget"], "#modal-content")
            self.assertEqual(response["HX-Reswap"], "innerHTML")
            self.assertTemplateUsed(response, "purchases/finance_error.html")

    def test_json_busy_error_is_retryable_json(self):
        with patch("purchases.middleware.finance_write", side_effect=OperationalError("database is busy")):
            response = self.client.post(reverse("rollover_update"), {}, content_type="application/json")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "1")
        self.assertIn("retry", response.json()["errors"]["__all__"][0])

    def test_monthly_entry_and_income_edit_enforce_month(self):
        response = self.client.post(reverse("monthly_detail", args=[2026, 1]), self.formset(self.savings, K.CONTRIBUTION, "2026-02-01"))
        self.assertContains(response, "budget item")
        self.assertFalse(Purchase.objects.exists())
        income = Income.objects.create(user=self.user, category=self.savings, amount=10, date=dt.date(2026, 1, 1))
        response = self.client.post(reverse("income_edit_htmx", args=[income.pk]), {"category": self.savings.pk, "amount": 10, "date": "2026-02-01"})
        self.assertContains(response, "budget item")
        income.refresh_from_db()
        self.assertEqual(income.date.month, 1)

    def test_recurring_copies_kind_and_revalidates_effective_category(self):
        recurring = RecurringPurchase.objects.create(user=self.user, category=self.savings, amount=15, item="Saving", activity_kind=K.SAVINGS_PURCHASE)
        url = reverse("recurring_purchase_add_to_month", args=[2026, 1])
        data = {"form-TOTAL_FORMS": "1", "form-INITIAL_FORMS": "1", "form-0-selected": "on",
                "form-0-expected_kind": recurring.activity_kind, "form-0-recurring_purchase_id": recurring.pk, "form-0-date": "2026-01-20", "form-0-amount": "15", "form-0-category": self.spending.pk}
        self.assertContains(self.client.post(url, data), "Activity must match")
        self.assertFalse(Purchase.objects.exists())
        data["form-0-category"] = self.savings.pk
        response = self.client.post(url, data)
        self.assertIn("HX-Redirect", response)
        self.assertEqual(Purchase.objects.get().activity_kind, K.SAVINGS_PURCHASE)
        # Retry is serialized and does not duplicate the monthly entry.
        self.client.post(url, data)
        self.assertEqual(Purchase.objects.count(), 1)

    def test_lock_error_returns_retryable_response_and_no_write(self):
        with patch("purchases.middleware.finance_write", side_effect=OperationalError("database is locked")):
            response = self.client.post(reverse("purchase_create"), self.formset(self.savings, K.CONTRIBUTION))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "1")
        self.assertFalse(Purchase.objects.exists())


class FinanceRecoveryTests(ActivityFixture, TestCase):
    def setUp(self):
        self.setup_activity()

    def test_paused_writes_keep_typed_reports_and_data_intact(self):
        self.purchase()
        before = self.yearly()["total_contributions"]
        with self.settings(FINANCE_WRITES_PAUSED=True):
            with self.assertRaisesMessage(ValidationError, "paused"):
                self.purchase(K.SAVINGS_PURCHASE, "20")
            with self.assertRaisesMessage(ValidationError, "paused"):
                Purchase.objects.filter(user=self.user).delete()
            self.assertEqual(self.yearly()["total_contributions"], before)
        self.assertEqual(Purchase.objects.count(), 1)

    def test_database_rejects_invalid_kind_and_nonpositive_savings(self):
        from django.db import models, transaction, IntegrityError
        for kind, amount in [(None, 1), ("", 1), ("not-a-kind", 1), (K.SAVINGS_PURCHASE, -1), (K.CONTRIBUTION, None)]:
            row = Purchase(user=self.user, category=self.savings, date=dt.date(2026, 1, 1), amount=amount, activity_kind=kind)
            with self.subTest(kind=kind, amount=amount), self.assertRaises(IntegrityError):
                with transaction.atomic():
                    models.Model.save(row)  # Deliberately bypass application validation.
        self.assertFalse(Purchase.objects.exists())

    def test_write_coordination_does_not_change_the_user_record(self):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        before = User.objects.filter(pk=self.user.pk).values().get()
        with finance_write(self.user):
            with finance_write(self.user):
                self.purchase()
        self.assertEqual(User.objects.filter(pk=self.user.pk).values().get(), before)
        self.assertEqual(Purchase.objects.count(), 1)

    def test_new_owner_requires_explicit_kind_without_activation(self):
        with self.assertRaisesMessage(ValidationError, "Choose"):
            Purchase.objects.create(user=self.user, category=self.savings, date=dt.date(2026, 1, 1), amount=10)

    def test_http_type_lock_and_delete_rejection_leave_all_rows_intact(self):
        self.client.force_login(self.user)
        feb = self.year.monthly_budgets.get(date__month=2)
        self.budget(self.savings, "70", True, feb)
        self.purchase(date=dt.date(2026, 2, 1))
        edit = reverse("budgetitem_edit_htmx", args=[2026, 1, self.savings.name])
        response = self.client.post(edit, {"category": self.savings.pk, "amount": "999", "notes": "Should roll back"})
        self.assertContains(response, "locked")
        self.saving_item.refresh_from_db()
        self.assertEqual(self.saving_item.amount, 200)
        response = self.client.delete(reverse("budget_item_delete_htmx", args=[2026, self.savings.name]))
        self.assertContains(response, "supports purchases or income")
        self.assertEqual(BudgetItem.objects.filter(category=self.savings).count(), 2)

    def test_type_change_does_not_propagate_to_other_year_or_user(self):
        next_year = YearlyBudget.objects.create(user=self.user, date=dt.date(2027, 1, 1))
        next_item = BudgetItem.objects.create(user=self.user, category=self.savings, amount=5, savings=True,
                                             monthly_budget=next_year.monthly_budgets.get(date__month=1), yearly_budget=next_year)
        self.saving_item.savings = False
        self.saving_item.save()
        next_item.refresh_from_db()
        self.assertTrue(next_item.savings)
        other = UserFactory()
        self.saving_item.user = other
        with self.assertRaisesMessage(ValidationError, "ownership"):
            self.saving_item.save()
