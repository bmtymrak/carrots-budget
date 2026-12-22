"""Read and calculate Budget activity reports before adapting their presentation.

Activity kinds, period cutoffs and financial meanings belong together here.
Monthly and yearly contexts retain their existing shapes without a correction
pass that changes the meaning of already-calculated rows or totals.
"""
import datetime
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Q, Sum

from budgets.models import BudgetItem, Rollover
from purchases.models import ActivityKind, Income, Purchase


ZERO = Decimal("0")


def usage_percent(activity, budgeted):
    if budgeted:
        return round(activity / budgeted * 100)
    return 100 if activity else 0


@dataclass(frozen=True)
class _CategoryActivity:
    plan: Decimal
    savings: bool
    spent: Decimal
    contributions: Decimal
    savings_spent: Decimal
    income: Decimal
    rollover: Decimal = ZERO

    @property
    def saved(self):
        return self.contributions + self.income

    @property
    def remaining(self):
        if self.savings:
            return self.plan - self.contributions
        return self.plan - self.spent + self.income

    @property
    def usage(self):
        if self.savings:
            return round(self.contributions / self.plan * 100) if self.plan > 0 else None
        return usage_percent(self.spent, self.plan)

    @property
    def above_plan(self):
        return max(-self.remaining, ZERO)

    @property
    def fund_balance(self):
        if self.savings:
            return self.rollover + self.saved - self.savings_spent
        return self.rollover + self.remaining


class BudgetActivityReport:
    """Own aggregation and calculations for one owner's report period.

    All category activity is read in grouped queries. Row calculation and
    presentation never query per category, including the optional YTD period.
    """

    def __init__(self, user, start, end, *, ytd_end=None):
        self.user = user
        self.start = start
        self.end = end
        self.ytd_end = ytd_end
        self.purchases = Purchase.objects.filter(user=user, date__gte=start, date__lt=end)
        self.incomes = Income.objects.filter(user=user, date__gte=start, date__lt=end)
        aggregates = {"total": Sum("amount")}
        if ytd_end is not None:
            aggregates["total_ytd"] = Sum("amount", filter=Q(date__lt=ytd_end))
        self._purchases = {
            (row["category"], row["activity_kind"]): row
            for row in self.purchases.values("category", "activity_kind").annotate(**aggregates)
        }
        self._incomes = {
            row["category"]: row
            for row in self.incomes.values("category").annotate(**aggregates)
        }

    @staticmethod
    def _amount(row, ytd=False):
        return row.get("total_ytd" if ytd else "total") or ZERO

    def _purchase_amount(self, category_id, kind, ytd=False):
        return self._amount(self._purchases.get((category_id, kind), {}), ytd)

    def _category_activity(self, category_id, plan, savings, *, ytd=False, rollover=ZERO):
        return _CategoryActivity(
            plan=plan,
            savings=savings,
            spent=self._purchase_amount(category_id, ActivityKind.EXPENSE, ytd),
            contributions=self._purchase_amount(category_id, ActivityKind.CONTRIBUTION, ytd),
            savings_spent=self._purchase_amount(category_id, ActivityKind.SAVINGS_PURCHASE, ytd),
            income=self._amount(self._incomes.get(category_id, {}), ytd),
            rollover=rollover,
        )

    def _totals(self, activities, *, ytd=False):
        spending = [activity for activity in activities if not activity.savings]
        savings = [activity for activity in activities if activity.savings]
        uncategorized_spent = self._purchase_amount(None, ActivityKind.EXPENSE, ytd)
        spending_plan = sum((activity.plan for activity in spending), ZERO)
        spent = sum((activity.spent for activity in spending), ZERO) + uncategorized_spent
        spending_remaining = sum((activity.remaining for activity in spending), ZERO) - uncategorized_spent
        savings_plan = sum((activity.plan for activity in savings), ZERO)
        contributions = sum((activity.contributions for activity in savings), ZERO)
        saved = sum((activity.saved for activity in savings), ZERO)
        savings_remaining = sum((activity.remaining for activity in savings), ZERO)
        savings_spent = sum(
            (self._amount(row, ytd) for (_, kind), row in self._purchases.items()
             if kind == ActivityKind.SAVINGS_PURCHASE),
            ZERO,
        )
        budgeted_income = self._amount(self._incomes.get(None, {}), ytd)
        category_income = sum(
            (self._amount(row, ytd) for category_id, row in self._incomes.items()
             if category_id is not None),
            ZERO,
        )
        income = budgeted_income + category_income
        budgeted = spending_plan + savings_plan
        plan_usage = spent + contributions
        spent_saved = spent + saved
        return {
            "total_spending_budgeted": spending_plan,
            "total_spending_spent": spent,
            "total_spending_remaining": spending_remaining,
            "total_savings_budgeted": savings_plan,
            "total_saved": saved,
            "total_savings_remaining": savings_remaining,
            "total_budgeted": budgeted,
            "total_spent_saved": spent_saved,
            "total_remaining": spending_remaining + savings_remaining,
            "total_contributions": contributions,
            "total_savings_spent": savings_spent,
            "total_actual_spent": spent + savings_spent,
            "total_plan_usage": plan_usage,
            "total_usage": usage_percent(plan_usage, budgeted),
            "spending_usage": usage_percent(spent, spending_plan),
            "savings_usage": round(contributions / savings_plan * 100) if savings_plan > 0 else None,
            "total_income": {"amount": income},
            "total_income_budgeted": {"amount": budgeted_income},
            "total_income_category": {"amount": category_income},
            "budgeted_income_diff": budgeted_income - budgeted,
            "budgeted_income_spent_diff": budgeted_income - plan_usage,
            # Retained comparison: all income minus spending and gross savings.
            "total_income_spent_diff": income - spent_saved,
        }

    def monthly_context(self, monthly_budget):
        budget_items = []
        savings_items = []
        activities = []
        items = BudgetItem.objects.filter(
            user=self.user, monthly_budget=monthly_budget,
        ).select_related("category").order_by("category__name")
        for item in items:
            activity = self._category_activity(item.category_id, item.amount, item.savings)
            activities.append(activity)
            item.income = activity.income
            item.diff = activity.remaining
            item.usage_percent = activity.usage
            if item.savings:
                item.saved = activity.saved
                item.contributions = activity.contributions
                item.savings_spent = activity.savings_spent
                item.above_plan = activity.above_plan
                savings_items.append(item)
            else:
                item.spent = activity.spent
                budget_items.append(item)

        totals = self._totals(activities)
        uncategorized_spent = self._purchase_amount(None, ActivityKind.EXPENSE)
        # Monthly income has always meant uncategorized (budgeted) income.
        # Keep that presentation distinct from yearly total_income (all income).
        return {
            "budget_items": budget_items,
            "savings_items": savings_items,
            "purchases": self.purchases.order_by("date", "source").select_related("category"),
            "incomes": self.incomes.order_by("date", "source").select_related("category"),
            "total_budgeted": totals["total_budgeted"],
            "total_spent": totals["total_spending_spent"],
            "total_spent_saved": totals["total_spent_saved"],
            "total_spending_budgeted": {"amount": totals["total_spending_budgeted"]},
            "total_spending_spent": {"amount": totals["total_spending_spent"]},
            "total_spending_remaining": {"amount": totals["total_spending_remaining"]},
            "total_remaining": totals["total_remaining"],
            "total_saved": {"amount": totals["total_saved"]},
            "total_savings_budgeted": {"amount": totals["total_savings_budgeted"]},
            "total_savings_remaining": {"amount": totals["total_savings_remaining"]},
            "total_income": totals["total_income_budgeted"],
            "uncategorized_purchases": {
                "amount": uncategorized_spent,
                "remaining": -uncategorized_spent,
                "budgeted": 0,
            },
            **{key: totals[key] for key in (
                "total_contributions", "total_savings_spent", "total_actual_spent",
                "total_plan_usage", "total_usage", "savings_usage",
                "budgeted_income_spent_diff",
            )},
        }

    def yearly_context(self):
        incoming = dict(Rollover.objects.filter(
            user=self.user,
            yearly_budget__date__gte=datetime.date(self.start.year - 1, 1, 1),
            yearly_budget__date__lt=self.start,
        ).values_list("category_id", "amount"))
        outgoing = dict(Rollover.objects.filter(
            user=self.user,
            yearly_budget__date__gte=self.start,
            yearly_budget__date__lt=self.end,
        ).values_list("category_id", "amount"))
        allocations = BudgetItem.objects.filter(
            user=self.user,
            monthly_budget__date__gte=self.start,
            monthly_budget__date__lt=self.end,
        ).values("category", "category__name", "savings").annotate(
            plan=Sum("amount"),
            plan_ytd=Sum("amount", filter=Q(monthly_budget__date__lt=self.ytd_end)),
        ).order_by("category__name")

        budget_items = []
        savings_items = []
        activities = []
        ytd_activities = []
        for allocation in allocations:
            category_id = allocation["category"]
            activity = self._category_activity(
                category_id, allocation["plan"], allocation["savings"],
                rollover=incoming.get(category_id) or ZERO,
            )
            ytd_activity = self._category_activity(
                category_id, allocation["plan_ytd"] or ZERO, allocation["savings"], ytd=True,
            )
            activities.append(activity)
            ytd_activities.append(ytd_activity)
            row = {
                "category": category_id,
                "category__name": allocation["category__name"],
                "amount_total": activity.plan,
                "diff": activity.remaining,
                "amount_total_ytd": ytd_activity.plan,
                "diff_ytd": ytd_activity.remaining,
                "rollover_current": activity.rollover,
                "rollover_next": outgoing.get(category_id, ZERO),
                "usage_total": activity.usage,
                "usage_ytd": ytd_activity.usage,
                "fund_balance": activity.fund_balance,
            }
            if activity.savings:
                row.update(
                    saved=activity.saved, saved_ytd=ytd_activity.saved,
                    contributions=activity.contributions,
                    contributions_ytd=ytd_activity.contributions,
                    savings_spent=activity.savings_spent,
                    savings_spent_ytd=ytd_activity.savings_spent,
                    above_plan=activity.above_plan,
                    above_plan_ytd=ytd_activity.above_plan,
                    is_savings=True,
                )
                savings_items.append(row)
            else:
                row.update(spent=activity.spent, spent_ytd=ytd_activity.spent)
                budget_items.append(row)

        totals = self._totals(activities)
        ytd_totals = self._totals(ytd_activities, ytd=True)
        # Fund totals describe categorized funds; uncategorized expenses affect
        # budget remaining, without being charged to an individual fund.
        spending_funds = sum((activity.fund_balance for activity in activities if not activity.savings), ZERO)
        savings_funds = sum((activity.fund_balance for activity in activities if activity.savings), ZERO)
        return {
            **totals,
            **{f"{key}_ytd": value for key, value in ytd_totals.items()
               if key != "total_income_spent_diff"},
            "total_spending_remaining_current_year": totals["total_spending_remaining"],
            "total_remaining_current_year": totals["total_remaining"],
            "total_spending_fund_balance": spending_funds,
            "total_savings_fund_balance": savings_funds,
            "total_fund_balance": spending_funds + savings_funds,
            "budget_items_combined": budget_items,
            "savings_items_combined": savings_items,
            "incomes": self.incomes.select_related("category"),
            "purchases_uncategorized": self.purchases.filter(category=None),
        }
