import datetime
import calendar

from budgets.models import MonthlyBudget, MonthlyExpenseSource
from budgets.reports import BudgetActivityReport, usage_percent


class BudgetService:
    @staticmethod
    def _usage_percent(activity, budgeted):
        return usage_percent(activity, budgeted)

    @staticmethod
    def month_bounds(year: int, month: int):
        month_start = datetime.date(year, month, 1)
        if month == 12:
            next_month_start = datetime.date(year + 1, 1, 1)
        else:
            next_month_start = datetime.date(year, month + 1, 1)
        return month_start, next_month_start

    @staticmethod
    def year_bounds(year: int):
        return datetime.date(year, 1, 1), datetime.date(year + 1, 1, 1)

    def get_expense_source_checklist(self, user, monthly_budget) -> dict:
        """Build the included checklist without writing monthly sources on GET."""

        included_monthly_sources = MonthlyExpenseSource.objects.filter(
            monthly_budget=monthly_budget,
            expense_source__user=user,
            is_included=True,
        ).select_related("expense_source").order_by(
            "expense_source__name",
            "expense_source_id",
        )
        checklist_items = [
            {
                "source": monthly_source.expense_source,
                "is_checked": monthly_source.is_checked,
                "checked_at": monthly_source.checked_at,
                "notes": monthly_source.notes,
            }
            for monthly_source in included_monthly_sources
        ]
        completed_count = sum(
            checklist_item["is_checked"] for checklist_item in checklist_items
        )

        return {
            "expense_source_checklist": checklist_items,
            "expense_source_count": len(checklist_items),
            "expense_source_completed_count": completed_count,
        }

    def get_monthly_budget_context(
        self, user, year: int, month: int, monthly_budget=None
    ) -> dict:
        month_start, next_month_start = self.month_bounds(year, month)
        if monthly_budget is None:
            monthly_budget = MonthlyBudget.objects.get(
                user=user, date__gte=month_start, date__lt=next_month_start,
            )
        report = BudgetActivityReport(user, month_start, next_month_start)
        return {
            **report.monthly_context(monthly_budget),
            "months": [(calendar.month_name[m], m) for m in range(1, 13)],
            **self.get_expense_source_checklist(user, monthly_budget),
        }

    def get_yearly_budget_context(self, user, year: int, ytd_month: int) -> dict:
        year_start, next_year_start = self.year_bounds(year)
        _, ytd_end = self.month_bounds(year, ytd_month)
        report = BudgetActivityReport(user, year_start, next_year_start, ytd_end=ytd_end)
        return {
            **report.yearly_context(),
            "months": [(calendar.month_name[m], m) for m in range(1, 13)],
            "ytd_month_name": calendar.month_name[ytd_month],
        }
