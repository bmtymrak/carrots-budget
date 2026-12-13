from decimal import Decimal, InvalidOperation

from django import template


register = template.Library()


@register.filter
def negative_class(value):
    """Return the shared negative-value class for numeric template values."""
    if value is None or value == "":
        return ""

    try:
        return "value-negative" if Decimal(str(value)) < 0 else ""
    except (InvalidOperation, TypeError, ValueError):
        return ""


@register.filter
def contribution_status(variance):
    """Keep signed arithmetic in the report, format excess contributions clearly."""
    if variance is None:
        return ""
    if variance < 0:
        return f"${abs(variance):,.2f} above plan"
    return f"${variance:,.2f} remaining"


@register.filter
def contribution_progress(value):
    return "No plan" if value is None else f"{value}%"
