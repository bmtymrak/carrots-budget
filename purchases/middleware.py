"""Serialize HTTP finance mutations before the view reads validation inputs."""
from django.core.exceptions import ValidationError
from django.db import OperationalError
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.deprecation import MiddlewareMixin

from .finance import finance_write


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
            if request.content_type == "application/json":
                return JsonResponse({"errors": {"__all__": exc.messages}}, status=400)
            return render(request, "purchases/finance_error.html", {"errors": exc.messages})
        except OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            response = render(request, "purchases/finance_error.html", {
                "errors": ["Another finance change is being saved. Please retry your change."],
            }, status=503)
            response["Retry-After"] = "1"
            response["X-Finance-Retry"] = "1"
            return response
