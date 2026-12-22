from django.contrib.auth import get_user_model
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver

from budgets.models import BudgetItem, MonthlyBudget, YearlyBudget

from .finance import protect_deletion
from .models import Category, Purchase, Receipt


def deleting_accounts(origin):
    # Django passes either the instance or the queryset that started the cascade.
    return getattr(origin, "model", type(origin)) is get_user_model()


@receiver(post_delete, sender=Purchase)
def delete_orphaned_receipt(sender, instance, origin, **kwargs):
    if instance.receipt_id and not deleting_accounts(origin):
        Receipt.objects.filter(pk=instance.receipt_id, purchases__isnull=True).delete()


@receiver(pre_delete, sender=Category)
@receiver(pre_delete, sender=BudgetItem)
@receiver(pre_delete, sender=MonthlyBudget)
@receiver(pre_delete, sender=YearlyBudget)
def protect_finance_dependencies(sender, instance, origin, **kwargs):
    # Whole-account cascades remove the dependent transactions too.
    if not deleting_accounts(origin):
        protect_deletion(instance)
