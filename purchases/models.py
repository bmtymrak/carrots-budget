from django.db import models
from django.conf import settings
from django.db.models.fields.related import ForeignKey
from django.core.exceptions import ValidationError


from .finance import FinanceModel, finance_write


class ActivityKind(models.TextChoices):
    EXPENSE = "expense", "Ordinary expense"
    CONTRIBUTION = "contribution", "Contribution to savings"
    SAVINGS_PURCHASE = "savings_purchase", "Purchase from savings"


class Category(FinanceModel):
    name = models.CharField(db_index=True, max_length=250, blank=False)
    rollover = models.BooleanField(null=False, default=False)
    notes = models.TextField(blank=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="categories",
        null=False,
        default=None,
    )

    def __str__(self):
        return self.name

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["name", "user"], name="unique_category")
        ]
        ordering = ["name"]


class Subcategory(models.Model):
    name = models.CharField(max_length=250, blank=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="subcategories",
        null=False,
        default=None,
    )

    def __str__(self):
        return self.name

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["name", "user"], name="unique_subcategory")
        ]


class Receipt(FinanceModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="receipts",
        null=False,
    )
    date = models.DateField(db_index=True, null=True, default=None)
    source = models.CharField(max_length=250, blank=True)
    location = models.CharField(max_length=250, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        date_part = self.date.isoformat() if self.date else "No date"
        merchant_part = self.source or "No source"
        return f"{date_part} - {merchant_part}"

    class Meta:
        indexes = [
            models.Index(fields=["user", "date"], name="idx_receipt_user_date"),
        ]


class Purchase(FinanceModel):
    activity_kind = models.CharField(max_length=20, choices=ActivityKind.choices)

    item = models.CharField(max_length=250, blank=True)
    date = models.DateField(db_index=True, null=True, default=None)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="purchases",
        null=False,
    )
    receipt = models.ForeignKey(
        Receipt,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="purchases",
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    source = models.CharField(max_length=250, blank=True)
    location = models.CharField(max_length=250, blank=True)
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="purchases",
    )
    subcategory = models.ForeignKey(
        Subcategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="purchases",
    )
    recurring_purchase = models.ForeignKey(
        "RecurringPurchase",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="purchases",
    )
    notes = models.TextField(blank=True)
    savings = models.BooleanField(null=False, default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.item

    def _validate_receipt_owner(self):
        if not self.receipt_id or not self.user_id:
            return

        receipt_user_id = Receipt.objects.filter(pk=self.receipt_id).values_list(
            "user_id", flat=True
        ).first()
        if receipt_user_id != self.user_id:
            raise ValidationError({"receipt": "Receipt must belong to the purchase user."})

    def clean(self):
        super().clean()
        self._validate_receipt_owner()

    def save(self, *args, **kwargs):
        with finance_write(self.user_id):
            self._validate_receipt_owner()
            return super().save(*args, **kwargs)
    
    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(activity_kind__isnull=True) | models.Q(activity_kind__in=ActivityKind.values), name="purchase_valid_activity"),
            models.CheckConstraint(condition=(models.Q(activity_kind__isnull=True) | models.Q(activity_kind=ActivityKind.EXPENSE) | models.Q(amount__isnull=False, amount__gt=0, category__isnull=False, date__isnull=False)), name="purchase_positive_savings"),
        ]
        indexes = [
            models.Index(fields=['user', 'date'], name='idx_purchase_user_date'),
            models.Index(fields=['user', 'category', 'date'], name='idx_purchase_user_cat_date'),
            models.Index(fields=['category', 'date'], name='idx_purchase_category_date'),
            models.Index(fields=['user', 'created_at'], name='idx_purchase_user_created'),
        ]


class Income(FinanceModel):
    user = ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="incomes",
        null=False,
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    date = models.DateField(blank=True, null=True)
    source = models.CharField(max_length=250, blank=True)
    payer = models.CharField(max_length=250, blank=True)
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="incomes",
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['user', 'date'], name='idx_income_user_date'),
            models.Index(fields=['user', 'category', 'date'], name='idx_income_user_cat_date'),
        ]


class RecurringPurchase(FinanceModel):
    activity_kind = models.CharField(max_length=20, choices=ActivityKind.choices)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recurring_purchases",
        null=False,
    )
    item = models.CharField(max_length=250)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name="recurring_purchases",
    )
    source = models.CharField(max_length=250, blank=True)
    location = models.CharField(max_length=250, blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.item} ({self.category.name})"

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(activity_kind__isnull=True) | models.Q(activity_kind__in=ActivityKind.values), name="recurringpurchase_valid_activity"),
            models.CheckConstraint(condition=(models.Q(activity_kind__isnull=True) | models.Q(activity_kind=ActivityKind.EXPENSE) | models.Q(amount__isnull=False, amount__gt=0, category__isnull=False)), name="recurringpurchase_positive_savings"),
        ]
        ordering = ["item"]
        indexes = [
            models.Index(fields=["user", "is_active"], name="idx_recurring_user_active"),
        ]
