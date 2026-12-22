import factory
from django.contrib.auth import get_user_model
from factory.django import DjangoModelFactory
from factory import fuzzy
import datetime

from purchases.models import Category, Subcategory, Purchase, Income, RecurringPurchase

class UserFactory(DjangoModelFactory):
    class Meta:
        model = get_user_model()

    username = factory.Sequence(lambda n: f'user{n}')
    email = factory.LazyAttribute(lambda obj: f'{obj.username}@example.com')
    password = factory.PostGenerationMethodCall('set_password', 'testpass123')

class CategoryFactory(DjangoModelFactory):
    class Meta:
        model = Category
        django_get_or_create = ('name', 'user')

    name = factory.Sequence(lambda n: f'Category {n}')
    rollover = False
    notes = factory.Faker('text', max_nb_chars=200)
    user = factory.SubFactory(UserFactory)

class SubcategoryFactory(DjangoModelFactory):
    class Meta:
        model = Subcategory
        django_get_or_create = ('name', 'user')

    name = factory.Sequence(lambda n: f'Subcategory {n}')
    user = factory.SubFactory(UserFactory)

class PurchaseFactory(DjangoModelFactory):
    class Meta:
        model = Purchase

    item = factory.Faker('word')
    date = factory.LazyFunction(datetime.date.today)
    user = factory.SubFactory(UserFactory)
    amount = fuzzy.FuzzyDecimal(0, 1000, precision=2)
    source = factory.Faker('company')
    location = factory.Faker('city')
    category = factory.SubFactory(
        CategoryFactory, user=factory.SelfAttribute("..user")
    )
    subcategory = None
    notes = factory.Faker('text', max_nb_chars=200)
    savings = False
    activity_kind = "expense"

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        ensure_budget_match(kwargs["user"], kwargs.get("category"), kwargs.get("date"),
                            kwargs["activity_kind"] != "expense")
        return super()._create(model_class, *args, **kwargs)

class IncomeFactory(DjangoModelFactory):
    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        ensure_budget_match(kwargs["user"], kwargs.get("category"), kwargs.get("date"))
        return super()._create(model_class, *args, **kwargs)

    class Meta:
        model = Income

    user = factory.SubFactory(UserFactory)
    amount = fuzzy.FuzzyDecimal(1000, 10000, precision=2)
    date = factory.LazyFunction(datetime.date.today)
    source = factory.Faker('company')
    payer = factory.Faker('company')
    category = factory.SubFactory(
        CategoryFactory, user=factory.SelfAttribute("..user")
    )
    notes = factory.Faker('text', max_nb_chars=200)


class RecurringPurchaseFactory(DjangoModelFactory):
    activity_kind = "expense"

    class Meta:
        model = RecurringPurchase

    user = factory.SubFactory(UserFactory)
    item = factory.Sequence(lambda n: f'Recurring Purchase {n}')
    amount = fuzzy.FuzzyDecimal(10, 500, precision=2)
    category = factory.SubFactory(
        CategoryFactory, user=factory.SelfAttribute("..user")
    )
    source = factory.Faker('company')
    location = factory.Faker('city')
    notes = factory.Faker('text', max_nb_chars=200)
    is_active = True


def ensure_budget_match(user, category, date, savings=False):
    """Build a zero-plan supporting fixture; never changes an existing allocation."""
    if category is None or date is None:
        return
    from budgets.models import YearlyBudget, BudgetItem
    year = YearlyBudget.objects.filter(user=user, date__year=date.year).first()
    if year is None:
        year = YearlyBudget.objects.create(user=user, date=datetime.date(date.year, 1, 1))
    month = year.monthly_budgets.get(date__month=date.month)
    item, _ = BudgetItem.objects.get_or_create(
        user=user, category=category, monthly_budget=month,
        defaults={"yearly_budget": year, "amount": 0, "savings": savings},
    )
    return item


def create_purchase(**kwargs):
    """Typed fixture for older endpoint/report tests, with a valid monthly match."""
    ensure_budget_match(kwargs["user"], kwargs.get("category"), kwargs.get("date"),
                        kwargs["activity_kind"] != "expense")
    return Purchase.objects.create(**kwargs)


def save_fixture_rows(rows):
    """Create query-growth fixtures through the same guarded saves as the app."""
    for row in rows:
        row.save()
    return rows
