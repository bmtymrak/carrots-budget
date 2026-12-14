"""Shared finance write boundary and validation.

QuerySet updates/bulk imports bypass model validation and are deliberately disabled
for finance models. Supported writes use save()/delete() within finance_write.
"""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import copy

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F

_write_owners = ContextVar("finance_write_owners", default=frozenset())


@contextmanager
def finance_write(user):
    """Order validation and writes using the existing owner row, including on SQLite.

    The no-op UPDATE acquires a real database write lock before validation reads.
    No counter or per-user rollout state is needed. SQLite serializes all writers;
    databases with row locks serialize writers for this owner.
    """
    if settings.FINANCE_WRITES_PAUSED:
        raise ValidationError("Finance changes are temporarily paused. Please try again later.")
    user_id = getattr(user, "pk", user)
    if user_id in _write_owners.get():
        yield
        return
    with transaction.atomic():
        if not get_user_model().objects.filter(pk=user_id).update(**{get_user_model()._meta.pk.name: F("pk")}):
            raise ValidationError("Finance changes require an existing owner.")
        token = _write_owners.set(_write_owners.get() | {user_id})
        try:
            yield
        finally:
            _write_owners.reset(token)


def transactions(user_id, category_id, year, month=None):
    from .models import Purchase, Income
    filters = dict(user_id=user_id, category_id=category_id, date__year=year)
    if month is not None:
        filters["date__month"] = month
    return any(model.objects.filter(**filters).exists() for model in (Purchase, Income))


def matching_item(user_id, category_id, date):
    from budgets.models import BudgetItem
    if not date:
        raise ValidationError("A dated entry is required for a category.")
    items = list(BudgetItem.objects.filter(
        user_id=user_id, category_id=category_id,
        monthly_budget__date__year=date.year, monthly_budget__date__month=date.month,
    ).select_related("category", "monthly_budget", "yearly_budget"))
    if len(items) != 1:
        raise ValidationError("Choose a category with exactly one budget item in the entry's month (a zero budget is allowed).")
    validate_budget_item(items[0])
    return items[0]


def _clean_finance_fields(instance):
    """Apply the same precision limits before receipt writes and direct saves."""
    for field in instance._meta.concrete_fields:
        if isinstance(field, models.DecimalField):
            value = getattr(instance, field.attname)
            # Avoid treating a float's binary representation as extra cents.
            if isinstance(value, float):
                value = str(value)
            setattr(instance, field.attname, field.clean(value, instance))
        elif field.name == "date":
            instance.date = field.to_python(instance.date)


def validate_entry(entry):
    from .models import Purchase, RecurringPurchase, ActivityKind, Category, Subcategory
    _clean_finance_fields(entry)
    if entry.category_id and not Category.objects.filter(pk=entry.category_id, user_id=entry.user_id).exists():
        raise ValidationError("Category must belong to the entry owner.")
    if isinstance(entry, Purchase):
        entry._validate_receipt_owner()
        if entry.subcategory_id and not Subcategory.objects.filter(pk=entry.subcategory_id, user_id=entry.user_id).exists():
            raise ValidationError("Subcategory must belong to the entry owner.")
        if entry.recurring_purchase_id and not RecurringPurchase.objects.filter(pk=entry.recurring_purchase_id, user_id=entry.user_id).exists():
            raise ValidationError("Recurring purchase must belong to the entry owner.")
    if isinstance(entry, (Purchase, RecurringPurchase)):
        if entry.activity_kind not in ActivityKind.values:
            raise ValidationError("Choose Contribution to savings or Purchase from savings for savings entries; use Ordinary expense for spending.")
        if entry.activity_kind != ActivityKind.EXPENSE:
            if not entry.category_id or entry.amount is None or entry.amount <= 0:
                raise ValidationError("Savings activity requires a category and a positive amount.")
            if isinstance(entry, Purchase) and not entry.date:
                raise ValidationError("Savings activity requires a date.")
        if isinstance(entry, RecurringPurchase):
            return  # Its effective month is validated at materialization.
    if entry.category_id:
        item = matching_item(entry.user_id, entry.category_id, entry.date)
        if isinstance(entry, Purchase) and item.savings != (entry.activity_kind != ActivityKind.EXPENSE):
            raise ValidationError("Activity must match the category type for this year. Choose a savings action for a savings category, or Ordinary expense for spending.")


def validate_budget_item(item):
    from budgets.models import BudgetItem
    if (item.category.user_id != item.user_id or item.monthly_budget.user_id != item.user_id
            or not item.yearly_budget_id or item.yearly_budget.user_id != item.user_id
            or item.monthly_budget.yearly_budget_id != item.yearly_budget_id
            or item.monthly_budget.date.year != item.yearly_budget.date.year):
        raise ValidationError("Budget category, month and year must belong to the same owner and year.")
    if item.amount is None or item.amount < 0:
        raise ValidationError("Enter a nonnegative budget amount; zero is allowed.")
    year = item.monthly_budget.date.year
    peers = BudgetItem.objects.filter(user_id=item.user_id, category_id=item.category_id,
                                     monthly_budget__date__year=year).exclude(pk=item.pk)
    if peers.exclude(savings=item.savings).exists():
        raise ValidationError("A category must have the same spending/savings type throughout a year.")
    if item.pk:
        old = BudgetItem.objects.select_related("monthly_budget").get(pk=item.pk)
        if old.user_id != item.user_id:
            raise ValidationError("The budget owner cannot be changed.")
        if (old.category_id != item.category_id or old.monthly_budget_id != item.monthly_budget_id):
            if transactions(old.user_id, old.category_id, old.monthly_budget.date.year, old.monthly_budget.date.month):
                raise ValidationError("This monthly budget supports transactions and cannot be reassigned.")
        if old.savings != item.savings and transactions(item.user_id, item.category_id, year):
            raise ValidationError("Category type is locked after any purchase or income exists in this year.")
    # Creation into a previously empty month cannot change established intent.
    from .models import Purchase, ActivityKind
    entries = Purchase.objects.filter(user_id=item.user_id, category_id=item.category_id, date__year=year)
    if item.savings:
        mismatch = entries.filter(activity_kind=ActivityKind.EXPENSE).exists()
    else:
        mismatch = entries.exclude(activity_kind=ActivityKind.EXPENSE).exists()
    if mismatch:
        raise ValidationError("The category type conflicts with recorded activity in this year.")


def validate_model(instance, old):
    from .models import Purchase, Income, RecurringPurchase
    from budgets.models import BudgetItem, MonthlyBudget, YearlyBudget, Rollover
    if isinstance(instance, (Purchase, Income, RecurringPurchase)):
        return validate_entry(instance)

    _clean_finance_fields(instance)
    if isinstance(instance, BudgetItem):
        validate_budget_item(instance)
    elif isinstance(instance, MonthlyBudget):
        if instance.yearly_budget.user_id != instance.user_id or instance.date.year != instance.yearly_budget.date.year:
            raise ValidationError("Month must belong to the same owner and year.")
        if MonthlyBudget.objects.filter(user_id=instance.user_id, date__year=instance.date.year, date__month=instance.date.month).exclude(pk=instance.pk).exists():
            raise ValidationError("A budget already exists for this month.")
    elif isinstance(instance, YearlyBudget):
        if YearlyBudget.objects.filter(user_id=instance.user_id, date__year=instance.date.year).exclude(pk=instance.pk).exists():
            raise ValidationError("A budget already exists for this year.")
    elif isinstance(instance, Rollover):
        if instance.category.user_id != instance.user_id or instance.yearly_budget.user_id != instance.user_id:
            raise ValidationError("Rollover must belong to the category and year owner.")
    if old and isinstance(instance, (MonthlyBudget, YearlyBudget)):
        if old.date != instance.date or (isinstance(instance, MonthlyBudget) and old.yearly_budget_id != instance.yearly_budget_id):
            raise ValidationError("Existing budget periods cannot be moved; create a new period instead.")


def protect_deletion(instance):
    from .models import Category, Purchase, Income
    from budgets.models import BudgetItem, MonthlyBudget, YearlyBudget
    if isinstance(instance, BudgetItem):
        if transactions(instance.user_id, instance.category_id, instance.monthly_budget.date.year, instance.monthly_budget.date.month):
            raise ValidationError("This budget item supports purchases or income. Move or delete those entries before deleting it.")
    elif isinstance(instance, Category):
        if Purchase.objects.filter(category=instance).exists() or Income.objects.filter(category=instance).exists():
            raise ValidationError("A category with recorded transactions cannot be deleted.")
    elif isinstance(instance, (MonthlyBudget, YearlyBudget)):
        filters = dict(user_id=instance.user_id, date__year=instance.date.year)
        if isinstance(instance, MonthlyBudget):
            filters["date__month"] = instance.date.month
        if any(model.objects.filter(**filters).exists() for model in (Purchase, Income)):
            raise ValidationError("A budget period with recorded transactions cannot be deleted.")


class FinanceQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Bulk finance updates are disabled; use validated individual saves.")

    def bulk_create(self, objs, **kwargs):
        raise ValidationError("Bulk finance imports are disabled; use validated individual saves.")

    def delete(self):
        if settings.FINANCE_WRITES_PAUSED:
            raise ValidationError("Finance changes are temporarily paused. Please try again later.")
        with transaction.atomic():
            # Acquire the write boundary before reading the objects to validate.
            get_user_model().objects.filter(pk__in=self.values("user_id")).update(**{get_user_model()._meta.pk.name: F("pk")})
            for instance in self.all():
                protect_deletion(instance)
            return super().delete()


class FinanceModel(models.Model):
    objects = FinanceQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, force_insert=False, force_update=False, using=None, update_fields=None):
        with finance_write(self.user_id):
            old = type(self).objects.filter(pk=self.pk).first() if self.pk else None
            if old and old.user_id != self.user_id:
                raise ValidationError("Finance record ownership cannot be changed.")

            # Validate the row Django will actually persist. Excluded fields can
            # contain unrelated local edits or values from before the lock.
            candidate = self
            if update_fields is not None:
                update_fields = frozenset(update_fields)
                if not update_fields:
                    return
                if old:
                    candidate = copy(old)
                    for field in self._meta.concrete_fields:
                        if field.name in update_fields or field.attname in update_fields:
                            setattr(candidate, field.attname, getattr(self, field.attname))

            from budgets.models import BudgetItem
            peers = None
            if isinstance(candidate, BudgetItem) and old and old.savings != candidate.savings:
                if old.category_id != candidate.category_id or old.monthly_budget_id != candidate.monthly_budget_id:
                    raise ValidationError("Change category and type separately; reassignment must use the destination year's type.")
                year = candidate.monthly_budget.date.year
                if transactions(candidate.user_id, candidate.category_id, year):
                    raise ValidationError("Category type is locked after any purchase or income exists in this year.")
                peers = BudgetItem.objects.filter(user_id=candidate.user_id, category_id=candidate.category_id,
                                                 monthly_budget__date__year=year).exclude(pk=candidate.pk)

            # Roll back the entire type change even if the caller catches a
            # validation error inside an outer finance_write().
            with transaction.atomic() if peers is not None else nullcontext():
                if peers is not None:
                    models.QuerySet.update(peers, savings=candidate.savings)
                validate_model(candidate, old)
                return super().save(
                    force_insert=force_insert, force_update=force_update,
                    using=using, update_fields=update_fields,
                )

    def delete(self, *args, **kwargs):
        with finance_write(self.user_id):
            # Django's collector and pre_delete signals use this instance too.
            # Reload after locking so they see the current category and period.
            self.refresh_from_db(from_queryset=type(self).objects.filter(user_id=self.user_id))
            protect_deletion(self)
            return super().delete(*args, **kwargs)
