"""Seed approved scenarios into a NEW account, never reclassify existing records."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from budgets.models import YearlyBudget, BudgetItem, Rollover
from purchases.models import ActivityKind as K, Category, Purchase, Income


class Command(BaseCommand):
    help = "Create a new demo account and valid 2026 savings scenarios. Use CARROTS_DB_PATH for an isolated database."

    def add_arguments(self, parser):
        parser.add_argument("--username", required=True)
        parser.add_argument("--password", help="Optional local demo password; omitted means login is disabled.")

    @transaction.atomic
    def handle(self, *args, **options):
        User = get_user_model()
        if User.objects.filter(username=options["username"]).exists():
            raise CommandError("That user already exists; no existing data will be changed.")
        user = User.objects.create_user(username=options["username"], email=f'{options["username"]}@example.test', password=options["password"])
        prior = YearlyBudget.objects.create(user=user, date=dt.date(2025, 1, 1))
        year = YearlyBudget.objects.create(user=user, date=dt.date(2026, 1, 1))
        january = year.monthly_budgets.get(date__month=1)
        for name, plan, contributions, extra, spent, opening, savings in [
            ("Home repair", 200, 30, 50, 100, 500, True),
            ("Above plan", 200, 250, 0, 0, 0, True),
            ("Shortfall", 0, 0, 0, 1000, 800, True),
            ("Ordinary spending", 2000, 0, 0, 1800, 300, False),
        ]:
            category = Category.objects.create(user=user, name=name)
            BudgetItem.objects.create(user=user, category=category, monthly_budget=january, yearly_budget=year, savings=savings, amount=Decimal(plan))
            Rollover.objects.create(user=user, category=category, yearly_budget=prior, amount=opening)
            Rollover.objects.create(user=user, category=category, yearly_budget=year, amount=0)
            for kind, amount in [(K.CONTRIBUTION, contributions), (K.SAVINGS_PURCHASE if savings else K.EXPENSE, spent)]:
                if amount:
                    Purchase.objects.create(user=user, category=category, item=kind.label, activity_kind=kind, amount=Decimal(amount), date=dt.date(2026, 1, 15))
            if extra:
                Income.objects.create(user=user, category=category, amount=extra, date=dt.date(2026, 1, 15))
        Income.objects.create(user=user, amount=3000, date=dt.date(2026, 1, 1))
        self.stdout.write(f"Created demo user {user.pk}; inspect January and full-year 2026.")
