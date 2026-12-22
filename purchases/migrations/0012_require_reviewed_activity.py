"""One-time cutover: refuse unresolved history, then require kinds everywhere.

This validator intentionally uses historical models, not runtime write guards.
The offline review script uses the same checkpoint; normal app requests do not.
"""
from collections import defaultdict

from django.db import migrations, models


def review_issues(apps, alias="default"):
    def rows(app, name):
        return apps.get_model(app, name).objects.using(alias).all()

    issues = []
    def issue(row, message):
        issues.append(f"{row._meta.label} #{row.pk}: {message}")

    categories = {r.pk: r for r in rows("purchases", "Category")}
    years = {r.pk: r for r in rows("budgets", "YearlyBudget")}
    months = {r.pk: r for r in rows("budgets", "MonthlyBudget")}
    seen = set()
    for row in years.values():
        key = (row.user_id, row.date.year)
        if key in seen:
            issue(row, "duplicate calendar year")
        seen.add(key)
    seen = set()
    for row in months.values():
        parent = years[row.yearly_budget_id]
        if (row.user_id, row.date.year) != (parent.user_id, parent.date.year):
            issue(row, "month and year must share owner and calendar year")
        key = (row.user_id, row.date.year, row.date.month)
        if key in seen:
            issue(row, "duplicate calendar month")
        seen.add(key)
    matches = defaultdict(list)
    types = defaultdict(set)
    for row in rows("budgets", "BudgetItem"):
        month = months[row.monthly_budget_id]
        year = years.get(row.yearly_budget_id)
        if (categories[row.category_id].user_id != row.user_id or month.user_id != row.user_id
                or year is None or year.user_id != row.user_id
                or month.yearly_budget_id != row.yearly_budget_id or month.date.year != year.date.year):
            issue(row, "budget category, month and year must share owner and year")
        if row.amount is None or row.amount < 0:
            issue(row, "budget amount must be nonnegative")
        key = (row.user_id, row.category_id, month.date.year)
        types[key].add(row.savings)
        matches[(*key, month.date.month)].append(row)
    for key, values in types.items():
        if len(values) != 1:
            issues.append(f"owner/category/year {key}: mixed spending/savings type")
    for row in rows("budgets", "Rollover"):
        if categories[row.category_id].user_id != row.user_id or years[row.yearly_budget_id].user_id != row.user_id:
            issue(row, "rollover ownership mismatch")
    receipts = {r.pk: r.user_id for r in rows("purchases", "Receipt")}
    subcategories = {r.pk: r.user_id for r in rows("purchases", "Subcategory")}
    recurring = {r.pk: r.user_id for r in rows("purchases", "RecurringPurchase")}
    for name in ("Purchase", "Income", "RecurringPurchase"):
        for row in rows("purchases", name):
            if row.category_id and categories[row.category_id].user_id != row.user_id:
                issue(row, "category belongs to another owner")
            kind = getattr(row, "activity_kind", None)
            if name != "Income":
                if kind not in {"expense", "contribution", "savings_purchase"}:
                    issue(row, "review required: choose an explicit activity kind")
                elif kind != "expense" and (not row.category_id or row.amount is None or row.amount <= 0
                                             or (name == "Purchase" and not row.date)):
                    issue(row, "savings activity requires positive amount, category and purchase date")
            if name == "Purchase":
                for field, owners in (("receipt_id", receipts), ("subcategory_id", subcategories),
                                      ("recurring_purchase_id", recurring)):
                    value = getattr(row, field)
                    if value and owners.get(value) != row.user_id:
                        issue(row, f"{field} belongs to another owner")
            if name == "RecurringPurchase" or not row.category_id:
                continue
            items = matches.get((row.user_id, row.category_id, row.date.year, row.date.month), []) if row.date else []
            if len(items) != 1:
                issue(row, "requires exactly one budget item for its owner, category and month")
            elif name == "Purchase" and kind in {"expense", "contribution", "savings_purchase"}:
                if items[0].savings != (kind != "expense"):
                    issue(row, "activity kind conflicts with the category/year type")
    return issues


def require_review(apps, schema_editor):
    issues = review_issues(apps, schema_editor.connection.alias)
    if issues:
        raise RuntimeError("Finance review required before cutover. Keep the app stopped, resolve the records "
                           "at purchases migration 0011, then migrate again.\n" + "\n".join(issues[:50]))


class Migration(migrations.Migration):
    dependencies = [
        ("purchases", "0011_purchase_activity_kind"),
        ("budgets", "0007_expensesource_monthlyexpensesource"),
    ]
    operations = [
        migrations.RunPython(require_review, migrations.RunPython.noop),
        *[migrations.AlterField(
            model_name=name, name="activity_kind",
            field=models.CharField(max_length=20, choices=[
                ("expense", "Ordinary expense"), ("contribution", "Contribution to savings"),
                ("savings_purchase", "Purchase from savings"),
            ]),
        ) for name in ("purchase", "recurringpurchase")],
    ]
