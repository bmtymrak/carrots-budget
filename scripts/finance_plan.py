"""Build the offline review from the historical models at purchases 0011."""
from collections import defaultdict
from decimal import Decimal
import hashlib
import json

from scripts.review_finance_activity import fingerprint, run


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def rows(apps, app, name):
    return list(apps.get_model(app, name).objects.order_by("pk"))


def period(entry):
    return entry.date.strftime("%Y-%m") if entry.date else "Undated"


def recurring_review(types, amount, is_active):
    """Use the most recent allocation for the suggestion and explain exceptions."""
    notes = []
    savings = types[max(types)] if types else False
    if not types:
        notes.append("No budget lists this category. Check whether future entries are ordinary expenses.")
    elif len(set(types.values())) > 1:
        for kind in (not savings, savings):
            years = sorted({month[:4] for month, value in types.items() if value == kind})
            label = "Savings" if kind else "Spending"
            notes.append(f"{label} in {', '.join(years)}.")
        if savings and amount > 0:
            notes.append("Keep Contribution to add money to this fund. Choose Purchase from savings to spend it.")
        elif not savings:
            notes.append("The latest budget uses spending. Confirm future entries are ordinary expenses.")
    if savings and amount <= 0:
        notes.append("Savings requires an amount above $0. Correct the amount or category before migrating.")
    elif amount < 0:
        notes.append("Check the negative amount. It will be kept as an ordinary expense.")
    if not is_active:
        notes.append("This template is paused. Check the activity it should use if resumed.")
    return savings, " ".join(notes)


def make_plan(apps, source_hash):
    """Simulate only supported repairs on the disposable, in-memory database.

    Regenerate the entire proposal on build. No repair instructions, SQL, or
    field values from the browser are executed against the database.
    """
    categories = {r.pk: r.name for r in rows(apps, "purchases", "Category")}
    months = {m.pk: m for m in rows(apps, "budgets", "MonthlyBudget")}
    by_month = {(m.user_id, period(m)): m for m in months.values()}
    plans = rows(apps, "budgets", "BudgetItem")
    entries = rows(apps, "purchases", "Purchase")
    incomes = rows(apps, "purchases", "Income")
    definitions = rows(apps, "purchases", "RecurringPurchase")
    BudgetItem = apps.get_model("budgets", "BudgetItem")
    history = defaultdict(dict)
    matches = {}
    repairs, blockers, groups = [], [], {}
    savings_income = []

    def repair(key, title, message, **change):
        repairs.append(dict(key=key, title=title, message=message, change=change))

    def category(row):
        return categories.get(row.category_id, "Uncategorized")

    for plan in plans:
        month = period(months[plan.monthly_budget_id])
        history[plan.user_id, plan.category_id][month] = plan.savings
        matches[plan.user_id, plan.category_id, month] = plan
        if plan.amount is None:
            repair(f"blank-{plan.pk}", f"Blank allocation · #{plan.pk}",
                   f"Owner {plan.user_id} · {month} · {category(plan)}. Set the blank budget amount to $0.",
                   model="BudgetItem", id=plan.pk, before=None, after="0.00")
            BudgetItem.objects.filter(pk=plan.pk).update(amount=0)

    # Only suggest a missing allocation where a single type is supported by
    # the same year, or by all other years if this year has no allocations.
    for row in entries + incomes:
        key = row.user_id, row.category_id, period(row)
        if not row.category_id or not row.date or key in matches:
            continue
        month = by_month.get((row.user_id, period(row)))
        types = history[row.user_id, row.category_id]
        same_year = {s for date, s in types.items() if date[:4] == period(row)[:4]}
        candidates = same_year or set(types.values())
        if not month or len(candidates) != 1:
            continue  # The migration validator below will report the unresolved row.
        savings = candidates.pop()
        plan = BudgetItem.objects.create(
            user_id=row.user_id, category_id=row.category_id, monthly_budget_id=month.pk,
            yearly_budget_id=month.yearly_budget_id, amount=Decimal("0.00"), savings=savings,
        )
        matches[key] = plan
        label = "savings" if savings else "spending"
        repair(f"missing-{month.pk}-{row.category_id}", f"Missing {label} allocation · {period(row)}",
               f"Owner {row.user_id} · {category(row)} · {row._meta.object_name} #{row.pk} "
               f"{getattr(row, 'item', row.source)} ({row.date}, {row.amount}). "
               f"Check the date and category before adding a $0 {label} allocation for this month.",
               model="BudgetItem", id=plan.pk, before=None,
               after=dict(owner=row.user_id, category=row.category_id, month=month.pk,
                          year=month.yearly_budget_id, savings=savings, amount="0.00"))

    for row in incomes:
        plan = matches.get((row.user_id, row.category_id, period(row)))
        if plan and plan.savings:
            savings_income.append(dict(owner=row.user_id, id=row.pk, date=row.date,
                                       category=category(row), amount=row.amount, source=row.source))

    savings_kinds = ["contribution", "savings_purchase"]
    for row in entries + definitions:
        model = row._meta.object_name
        is_recurring = model == "RecurringPurchase"
        flag = ""
        plan = None
        if is_recurring:
            types = history[row.user_id, row.category_id]
            savings, flag = recurring_review(types, row.amount, row.is_active)
            group = f"Recurring templates · owner {row.user_id}"
            choices = ["expense", *savings_kinds] if row.amount > 0 else ["expense"]
            if savings and row.amount <= 0:
                blockers.append(f"Recurring template #{row.pk} ({row.item}) needs an amount above $0 "
                                "for savings. Check the amount and category.")
        else:
            plan = matches.get((row.user_id, row.category_id, period(row)))
            savings = bool(plan and plan.savings)
            if savings:
                group = f"Savings · owner {row.user_id} · {row.date.year} · {category(row)}"
                choices = savings_kinds
                if not row.amount:
                    blockers.append(f"Purchase #{row.pk} needs a positive savings amount.")
                elif row.amount < 0:
                    repair(f"sign-{row.pk}", f"Negative savings entry · #{row.pk}",
                           f"Owner {row.user_id} · {row.date} · {category(row)} · {row.item}. "
                           f"Convert {row.amount} to {-row.amount} only if this was a purchase paid from savings. "
                           "Stop for a refund or correction.",
                           model=model, id=row.pk, before=row.amount, after=-row.amount)
                    type(row).objects.filter(pk=row.pk).update(amount=-row.amount)
                    choices = ["savings_purchase"]
                    flag = "Confirm the amount correction above."
                elif row.amount != plan.amount:
                    flag = "Amount differs from the monthly plan. Check whether this added to savings or spent from it."
            else:
                group = f"Ordinary expenses · owner {row.user_id}"
                choices = ["expense"]
                if not row.category_id:
                    flag = "No category assigned."
                if not row.date:
                    flag += " Missing purchase date."
                if row.amount is None:
                    flag += " Amount is blank."
                elif row.amount <= 0:
                    flag += " Check the zero amount." if row.amount == 0 else " Check the negative amount."
                if flag:
                    flag += " Kept as recorded."
            if row.savings:
                flag += " The old savings box was checked. Verify the activity against the budget."
        suggested = "contribution" if savings and "contribution" in choices else choices[0]
        groups.setdefault(group, []).append(dict(
            key=f"{model}-{row.pk}", id=row.pk, model=model, owner=row.user_id,
            date=None if is_recurring else row.date, category=category(row), item=row.item,
            amount=row.amount, plan=plan.amount if plan else None, note=flag.strip(),
            suggested=suggested, choices=choices,
        ))

    # Reuse the cutover's ownership, period, budget and matching checks.
    blockers.extend(issue for issue in run() if not issue.endswith("review required: choose an explicit activity kind"))
    sections = []
    for title, items in sorted(groups.items(), key=lambda pair: (pair[0].startswith("Ordinary"), pair[0])):
        items.sort(key=lambda r: (not r["note"], str(r["date"]), r["id"]))
        sections.append(dict(key=f"group-{len(sections)}", title=title, rows=items,
                             flagged=sum(bool(r["note"]) for r in items)))
    plan = dict(version=1, source_sha256=source_hash, groups=sections, repairs=repairs,
                blockers=blockers, income=savings_income, purchases=len(entries),
                recurring=len(definitions), incomes=len(incomes),
                latest=max((r.date for r in entries if r.date), default=None))
    plan["plan_sha256"] = digest(plan)
    return plan


def reviewed_kinds(plan, decisions):
    if plan["blockers"]:
        raise ValueError("Unresolved migration blockers. Correct a separate copy and audit again.")
    if not isinstance(decisions, dict) or set(decisions) != {
        "version", "source_sha256", "plan_sha256", "approved", "overrides"
    }:
        raise ValueError("Use an exported decisions file.")
    if any(decisions[k] != plan[k] for k in ("version", "source_sha256", "plan_sha256")):
        raise ValueError("Stale review or different backup. Audit this exact snapshot again.")
    required = {item["key"] for item in plan["groups"] + plan["repairs"]}
    approved = decisions["approved"]
    if (not isinstance(approved, list) or not all(isinstance(k, str) for k in approved)
            or len(approved) != len(required) or set(approved) != required):
        raise ValueError("Every group and repair needs explicit approval exactly once.")
    overrides = decisions["overrides"]
    if not isinstance(overrides, dict):
        raise ValueError("Invalid overrides.")
    result = {}
    for group in plan["groups"]:
        for row in group["rows"]:
            key = row["key"]
            kind = overrides.get(key, row["suggested"])
            if kind not in row["choices"]:
                raise ValueError(f"Invalid selection for {key}.")
            result[key] = kind
    if overrides.keys() - result.keys():
        raise ValueError("Unknown activity override.")
    return result


def mapping_rows(apps, kinds):
    for name in ("Purchase", "RecurringPurchase"):
        for row in rows(apps, "purchases", name):
            yield dict(model=name, id=row.pk, before=row.activity_kind,
                       fingerprint=fingerprint(row), activity_kind=kinds[f"{name}-{row.pk}"])
