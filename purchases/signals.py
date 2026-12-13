from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import Purchase, Receipt


@receiver(post_delete, sender=Purchase)
def delete_orphaned_receipt(sender, instance, **kwargs):
    if instance.receipt_id:
        Receipt.objects.filter(pk=instance.receipt_id, purchases__isnull=True).delete()


from django.db.models.signals import pre_delete
from .finance import protect_deletion
from .models import Category
from budgets.models import BudgetItem, MonthlyBudget, YearlyBudget


@receiver(pre_delete, sender=Category)
@receiver(pre_delete, sender=BudgetItem)
@receiver(pre_delete, sender=MonthlyBudget)
@receiver(pre_delete, sender=YearlyBudget)
def protect_finance_dependencies(sender, instance, **kwargs):
    protect_deletion(instance)
