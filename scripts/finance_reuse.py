"""Carry approved classifications into an offline review of a later snapshot."""
from collections import defaultdict
import json
import re

from scripts.finance_plan import digest, period, rows


def signatures(apps, original, plan):
    """Hash pre-repair data and the proposal separately from the snapshot digest.

    Group positions and the PK SQLite will assign to a missing allocation can
    change between snapshots. Neither identifies an approved decision.
    """
    owners = {r.pk: (r.username, r.date_joined) for r in rows(apps, "accounts", "CustomUser")}
    categories = {r.pk: (r.user_id, r.name, r.rollover, r.notes) for r in rows(apps, "purchases", "Category")}
    months = {r.pk: period(r) for r in rows(apps, "budgets", "MonthlyBudget")}
    history = defaultdict(dict)
    allocations = {}
    for item in original["budgets_budgetitem"].values():
        month = months[item["monthly_budget_id"]]
        category = item["user_id"], item["category_id"]
        allocations[category, month] = item
        history[category][month] = item["savings"]

    def context(record):
        owner, category = record["user_id"], record["category_id"]
        return owners[owner], categories.get(category)

    # Missing allocations depend on the activity in that month and the
    # category type inferred from other allocations. Include every affected row.
    missing = {}
    for repair in plan["repairs"]:
        if repair["key"].startswith("missing-"):
            data = repair["change"]["after"]
            category = data["owner"], data["category"]
            missing[category, months[data["month"]]] = []
    if missing:
        for table in ("purchases_purchase", "purchases_income"):
            for record in original[table].values():
                key = (record["user_id"], record["category_id"]), str(record["date"])[:7]
                if key in missing:
                    missing[key].append(digest([table, record]))
        missing = {key: digest(sorted(values)) for key, values in missing.items()}

    def allocation(record):
        category = record["user_id"], record["category_id"]
        month = str(record["date"])[:7]
        return allocations.get((category, month)), missing.get((category, month))

    activities = {}
    for group in plan["groups"]:
        for row in group["rows"]:
            record = original["purchases_" + row["model"].lower()][row["id"]]
            if row["model"] == "RecurringPurchase":
                budget = history[record["user_id"], record["category_id"]]
            else:
                budget = allocation(record)
            activities[row["key"]] = digest([record, context(record), budget, row])

    repairs = {}
    for repair in plan["repairs"]:
        key = repair["key"]
        change = repair["change"]
        if key.startswith("sign-"):
            evidence = activities[f"Purchase-{change['id']}"]
        elif key.startswith("blank-"):
            item = original["budgets_budgetitem"][change["id"]]
            evidence = item, context(item)
        elif key.startswith("missing-"):
            data = change["after"]
            category = data["owner"], data["category"]
            month = months[data["month"]]
            types = history[category]
            same_year = {m: s for m, s in types.items() if m[:4] == month[:4]}
            evidence = (owners[data["owner"]], categories[data["category"]],
                        missing[category, month], same_year or types)
            # Only the simulated insert's generated ID is irrelevant.
            repair = {**repair, "change": {**change, "id": None}}
        else:
            raise ValueError("Unknown repair type. Update the review baseline format.")
        repairs[key] = digest([repair, evidence])

    income = {}
    for row in plan["income"]:
        record = original["purchases_income"][row["id"]]
        income[str(row["id"])] = digest([record, context(record), allocation(record), row])
    return dict(activities=activities, repairs=repairs, income=income)


def make_baseline(plan, hashes, kinds):
    data = dict(version=1, source_sha256=plan["source_sha256"], plan_sha256=plan["plan_sha256"],
                kinds=kinds, **hashes)
    return {**data, "checksum": digest(data)}


def read_baseline(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    error = "Invalid or damaged baseline. Use baseline.json from a successful build or dry run."
    if not isinstance(data, dict):
        raise ValueError(error)
    checksum = data.pop("checksum", None)
    if checksum != digest(data):
        raise ValueError(error)
    if (set(data) != {"version", "source_sha256", "plan_sha256", "activities", "repairs", "income", "kinds"}
            or type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["kinds"], dict)):
        raise ValueError(error)
    for section, pattern in (("activities", r"(Purchase|RecurringPurchase)-\d+"),
                             ("repairs", r"(sign|blank)-\d+|missing-\d+-\d+"), ("income", r"\d+")):
        if not isinstance(data[section], dict) or any(not re.fullmatch(pattern, k) for k in data[section]):
            raise ValueError(error)
    hashes = [data["source_sha256"], data["plan_sha256"], *data["activities"].values(),
              *data["repairs"].values(), *data["income"].values()]
    if (any(not isinstance(h, str) or not re.fullmatch("[0-9a-f]{64}", h) for h in hashes)
            or data["activities"].keys() != data["kinds"].keys()
            or any(v not in ("expense", "contribution", "savings_purchase") for v in data["kinds"].values())):
        raise ValueError(error)
    return data


def compare(plan, current, previous):
    """Only prefill the review. The build still requires exact current approvals."""
    carried, new, changed = {}, [], []
    for group in plan["groups"]:
        for row in group["rows"]:
            key = row["key"]
            if key not in previous["activities"]:
                new.append(key)
            elif (previous["activities"][key] == current["activities"][key]
                  and previous["kinds"][key] in row["choices"]):
                carried[key] = previous["kinds"][key]
            else:
                changed.append(key)

    def statuses(section):
        old = previous[section]
        return {key: "New" if key not in old else "Reused" if old[key] == value else "Changed"
                for key, value in current[section].items()}

    repairs = statuses("repairs")
    income = statuses("income")
    removed = {k: sorted(previous[k].keys() - current[k].keys()) for k in ("activities", "repairs", "income")}
    return dict(source=previous["source_sha256"], carried=carried, new=new, changed=changed,
                repairs=repairs, pending_repairs=sum(v != "Reused" for v in repairs.values()),
                income=income, removed=removed)
