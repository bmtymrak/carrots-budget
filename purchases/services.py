from django.core.exceptions import ValidationError

from .models import Purchase, Receipt
from .finance import finance_write, validate_entry


def _validate_purchase_user(user, purchase):
    if purchase.user_id not in (None, user.pk):
        raise ValidationError("Purchase belongs to a different user.")
    purchase.user = user


def save_purchases_with_receipts(user, purchases):
    """Save purchases under one receipt using the first row's metadata."""
    purchases = list(purchases)
    if not purchases:
        return []

    for purchase in purchases:
        _validate_purchase_user(user, purchase)

    first_purchase = purchases[0]

    with finance_write(user):
        for purchase in purchases:
            purchase.date = first_purchase.date
            purchase.source = first_purchase.source
            purchase.location = first_purchase.location
            validate_entry(purchase)
        receipt = Receipt.objects.create(
            user=user,
            date=first_purchase.date,
            source=first_purchase.source,
            location=first_purchase.location,
        )
        for purchase in purchases:
            purchase.receipt = receipt
            purchase.date = first_purchase.date
            purchase.source = first_purchase.source
            purchase.location = first_purchase.location
            purchase.save()

    return [receipt]


def save_purchases_with_individual_receipts(user, purchases):
    """Save each purchase with its own receipt in one atomic batch."""
    purchases = list(purchases)
    if not purchases:
        return []

    for purchase in purchases:
        _validate_purchase_user(user, purchase)

    receipts = []
    with finance_write(user):
        for purchase in purchases:
            validate_entry(purchase)
        for purchase in purchases:
            receipt = Receipt.objects.create(
                user=user,
                date=purchase.date,
                source=purchase.source,
                location=purchase.location,
            )
            purchase.receipt = receipt
            purchase.save()
            receipts.append(receipt)

    return receipts


def save_receipt_with_purchases(receipt, purchases):
    """Save receipt details and all of its purchases atomically."""
    purchases = list(purchases)
    if not purchases:
        return receipt

    for purchase in purchases:
        _validate_purchase_user(receipt.user, purchase)
        if purchase.receipt_id != receipt.pk:
            raise ValidationError("Purchase does not belong to this receipt.")

    with finance_write(receipt.user_id):
        locked_receipt = Receipt.objects.select_for_update().get(
            pk=receipt.pk,
            user_id=receipt.user_id,
        )
        expected_ids = set(
            Purchase.objects.filter(
                user_id=receipt.user_id,
                receipt_id=locked_receipt.pk,
            ).values_list("pk", flat=True)
        )
        submitted_ids = {purchase.pk for purchase in purchases}
        if submitted_ids != expected_ids or len(submitted_ids) != len(purchases):
            raise ValidationError(
                "All purchases on this receipt must be submitted together."
            )

        locked_receipt.date = receipt.date
        locked_receipt.source = receipt.source
        locked_receipt.location = receipt.location
        for purchase in purchases:
            purchase.date = locked_receipt.date
            purchase.source = locked_receipt.source
            purchase.location = locked_receipt.location
            validate_entry(purchase)
        locked_receipt.save()
        for purchase in purchases:
            purchase.save()

    return receipt


def save_purchase_with_receipt(purchase):
    """Save an edited purchase and keep its receipt metadata in sync."""
    with finance_write(purchase.user_id):
        if not purchase.receipt_id:
            purchase.save()
            return purchase

        receipt = Receipt.objects.select_for_update().get(
            pk=purchase.receipt_id,
            user_id=purchase.user_id,
        )
        siblings = list(Purchase.objects.filter(receipt_id=receipt.pk).exclude(pk=purchase.pk))
        for sibling in siblings:
            sibling.date = purchase.date
            sibling.source = purchase.source
            sibling.location = purchase.location
        for line in [purchase, *siblings]:
            validate_entry(line)
        purchase.save()
        receipt.date = purchase.date
        receipt.source = purchase.source
        receipt.location = purchase.location
        receipt.save()
        for sibling in siblings:
            sibling.save()
        return purchase
