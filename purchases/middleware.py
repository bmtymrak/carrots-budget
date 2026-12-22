"""Serialize HTTP finance mutations before the view reads validation inputs."""
from django.core.exceptions import ValidationError
from django.db import OperationalError
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.deprecation import MiddlewareMixin

from .finance import finance_write


def finance_error(request, errors, *, busy=False):
    if request.content_type == "application/json":
        return JsonResponse({"errors": {"__all__": errors}}, status=503 if busy else 400)

    if request.htmx:
        response = render(request, "purchases/finance_error.html", {"errors": errors},
                          status=503 if busy else 200)
        # Checklist forms normally replace the whole checklist. Keep it in
        # place and show the failure in the same dialog as other finance errors.
        response["HX-Retarget"] = "#modal-content"
        response["HX-Reswap"] = "innerHTML"
        return response

    return render(request, "purchases/finance_error_page.html", {"errors": errors},
                  status=503 if busy else 200)


class FinanceWriteMiddleware(MiddlewareMixin):
    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"} or not request.user.is_authenticated:
            return None
        if view_func.__module__ not in {"purchases.views", "budgets.views"}:
            return None
        try:
            with finance_write(request.user):
                return view_func(request, *view_args, **view_kwargs)
        except ValidationError as exc:
            return finance_error(request, exc.messages)
        except OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            response = finance_error(
                request, ["Another finance change is being saved. Please retry your change."], busy=True
            )
            response["Retry-After"] = "1"
            response["X-Finance-Retry"] = "1"
            return response
