"""Independent checks for the offline SQLite migration. No database writes."""
from collections import Counter, defaultdict
from decimal import Decimal

from scripts.finance_plan import period, rows

CENT = Decimal("0.01")


def states(db):
    """Compare stored fields directly, including dates, notes and receipt links."""
    result = {}
    for table in ("purchases_purchase", "purchases_recurringpurchase", "purchases_income",
                  "purchases_receipt", "budgets_budgetitem", "budgets_rollover"):
        cursor = db.execute(f'SELECT * FROM "{table}"')
        fields = [column[0] for column in cursor.description]
        result[table] = {row[fields.index("id")]: dict(zip(fields, row)) for row in cursor}
    return result


def check_history(before, after, repairs, kinds):
    for change in repairs:
        record = change["change"]
        pk = record["id"]
        if change["key"].startswith("missing-"):
            data = record["after"]
            before["budgets_budgetitem"][pk] = dict(
                id=pk, category_id=data["category"], user_id=data["owner"],
                monthly_budget_id=data["month"], yearly_budget_id=data["year"],
                savings=data["savings"], amount=0, notes="",
            )
        elif change["key"].startswith("blank-"):
            before["budgets_budgetitem"][pk]["amount"] = 0
        elif change["key"].startswith("sign-"):
            row = before["purchases_purchase"][pk]
            row["amount"] = -row["amount"]
    for name in ("Purchase", "RecurringPurchase"):
        for pk, row in before["purchases_" + name.lower()].items():
            row["activity_kind"] = kinds[f"{name}-{pk}"]
    for table, expected in before.items():
        if expected != after[table]:
            raise ValueError(f"Unexpected record changes in {table}. No database published.")


def legacy_totals(apps):
    """Reconstruct main's ordinary spending and gross savings before repairs."""
    months = {m.pk: period(m) for m in rows(apps, "budgets", "MonthlyBudget")}
    types = {}
    for item in rows(apps, "budgets", "BudgetItem"):
        date = months[item.monthly_budget_id]
        for key in (date, date[:4]):
            types[item.user_id, key, item.category_id] = item.savings

    totals = defaultdict(Counter)
    for name in ("Purchase", "Income"):
        for row in rows(apps, "purchases", name):
            if not row.date:
                continue
            for key in (period(row), period(row)[:4]):
                saving = types.get((row.user_id, key, row.category_id))
                # Before PR 2A, only the monthly report included uncategorized expenses.
                if saving:
                    totals[row.user_id, key]["added"] += row.amount or 0
                elif name == "Purchase" and (saving is False or (not row.category_id and len(key) == 7)):
                    totals[row.user_id, key]["spent"] += row.amount or 0
    return totals


def reconcile(before):
    from budgets.models import BudgetItem, MonthlyBudget, YearlyBudget
    from budgets.services import BudgetService
    from purchases.models import Income, Purchase

    expected = defaultdict(Counter)
    savings = {(b.user_id, period(b.monthly_budget), b.category_id)
               for b in BudgetItem.objects.filter(savings=True).select_related("monthly_budget")}
    for model in (Purchase, Income):
        for row in model.objects.all():
            if not row.date:
                continue
            if model is Income and (row.user_id, period(row), row.category_id) not in savings:
                continue
            for key in (period(row), period(row)[:4]):
                expected[row.user_id, key][getattr(row, "activity_kind", "income")] += row.amount or 0

    result = []
    service = BudgetService()
    for model in (YearlyBudget, MonthlyBudget):
        for budget in model.objects.order_by("user_id", "date"):
            owner, year = budget.user_id, budget.date.year
            if model is YearlyBudget:
                key = str(year)
                ctx = service.get_yearly_budget_context(owner, year, 12)
                spent, added = ctx["total_spending_spent"], ctx["total_saved"]
            else:
                key = period(budget)
                ctx = service.get_monthly_budget_context(owner, year, budget.date.month, budget)
                spent, added = ctx["total_spent"], ctx["total_saved"]["amount"]
            sums = expected[owner, key]
            expense, contribution, withdrawal = (sums[k] for k in ("expense", "contribution", "savings_purchase"))
            checks = {
                "ordinary spending": (spent, expense),
                "added to savings": (added, contribution + sums["income"]),
                "contributions": (ctx["total_contributions"], contribution),
                "purchases from savings": (ctx["total_savings_spent"], withdrawal),
                "total spent": (ctx["total_actual_spent"], expense + withdrawal),
                "plan usage": (ctx["total_plan_usage"], expense + contribution),
            }
            for label, (actual, calculated) in checks.items():
                if Decimal(actual).quantize(CENT) != calculated:
                    raise ValueError(f"Report mismatch for owner {owner}, {key}, {label}.")
            old = before[owner, key]
            result.append(dict(owner=owner, period=key, old_spent=old["spent"], spent=expense,
                               old_added=old["added"], added=contribution + sums["income"],
                               contributions=contribution, withdrawals=withdrawal,
                               total_spent=expense + withdrawal, plan_usage=expense + contribution))
    return result
