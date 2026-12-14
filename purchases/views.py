from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q, Sum
from django.shortcuts import get_object_or_404, render
from django.urls import reverse_lazy, reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from project.http import safe_next_url
from django.views.generic import (
    ListView,
    CreateView,
)
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
import datetime

from .models import Purchase, Category, Income, RecurringPurchase
from .forms import (
    PurchaseForm,
    PurchaseFormSetReceipt,
    ReceiptForm,
    ReceiptPurchaseFormSet,
    IncomeForm,
    RecurringPurchaseForm,
    RecurringPurchaseAddToMonthFormSet,
)
from django_htmx.http import HttpResponseClientRedirect
from budgets.models import MonthlyBudget
from .services import (
    save_purchase_with_receipt,
    save_receipt_with_purchases,
    save_purchases_with_individual_receipts,
    save_purchases_with_receipts,
)


class AddUserMixin:
    def form_valid(self, form):
        form.instance.user = self.request.user
        return super().form_valid(form)


class PurchaseListView(LoginRequiredMixin, ListView):
    model = Purchase
    context_object_name = "purchases"
    template_name = "purchases/purchase_list.html"
    ordering = ["-date", "-created_at", "-pk"]
    paginate_by = 100

    def get_queryset(self):
        def parse_request_date_param(name):
            return parse_date(self.request.GET.get(name, ""))

        qs = (
            super()
            .get_queryset()
            .filter(user=self.request.user)
            .select_related("category")
        )

        purchase_date_from = parse_request_date_param("purchase_date_from")
        purchase_date_to = parse_request_date_param("purchase_date_to")
        date_added_from = parse_request_date_param("date_added_from")
        date_added_to = parse_request_date_param("date_added_to")
        search = self.request.GET.get("search", "").strip()
        category = self.request.GET.get("category", "").strip()
        try:
            category_id = int(category)
        except ValueError:
            category_id = None

        if purchase_date_from:
            qs = qs.filter(date__gte=purchase_date_from)
        if purchase_date_to:
            qs = qs.filter(date__lte=purchase_date_to)

        current_timezone = timezone.get_current_timezone()

        def start_of_date(value):
            return timezone.make_aware(
                datetime.datetime.combine(value, datetime.time.min),
                current_timezone,
            )

        if date_added_from:
            qs = qs.filter(created_at__gte=start_of_date(date_added_from))
        if date_added_to:
            qs = qs.filter(
                created_at__lt=start_of_date(
                    date_added_to + datetime.timedelta(days=1)
                )
            )
        if search:
            qs = qs.filter(
                Q(item__icontains=search)
                | Q(location__icontains=search)
                | Q(source__icontains=search)
            )
        if category_id is not None:
            qs = qs.filter(category_id=category_id)

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        query_params = self.request.GET.copy()
        query_params.pop("page", None)

        context["filters"] = {
            "purchase_date_from": self.request.GET.get("purchase_date_from", ""),
            "purchase_date_to": self.request.GET.get("purchase_date_to", ""),
            "date_added_from": self.request.GET.get("date_added_from", ""),
            "date_added_to": self.request.GET.get("date_added_to", ""),
            "search": self.request.GET.get("search", ""),
            "category": self.request.GET.get("category", ""),
        }
        used_categories = Purchase.objects.filter(
            user=self.request.user,
            category_id=OuterRef("pk"),
        )
        context["filter_categories"] = (
            Category.objects.filter(user=self.request.user)
            .annotate(has_purchases=Exists(used_categories))
            .filter(has_purchases=True)
            .only("id", "name")
            .order_by("name")
        )
        filter_query_string = query_params.urlencode()
        query_string_prefix = f"{filter_query_string}&" if filter_query_string else ""
        context["purchase_list_return_url"] = self.request.path
        if filter_query_string:
            context["purchase_list_return_url"] += f"?{filter_query_string}"
        context["previous_page_url"] = None
        context["next_page_url"] = None

        if context["page_obj"].has_previous():
            context["previous_page_url"] = (
                f"?{query_string_prefix}page="
                f'{context["page_obj"].previous_page_number()}'
            )
        if context["page_obj"].has_next():
            context["next_page_url"] = (
                f"?{query_string_prefix}page="
                f'{context["page_obj"].next_page_number()}'
            )
        return context

class CategoryCreateView(LoginRequiredMixin, AddUserMixin, CreateView):
    model = Category
    fields = ["name", "rollover"]
    template_name = "purchases/category_create.html"
    success_url = reverse_lazy("yearly_list")

    def get_context_data(self, **kwargs):
        kwargs = super().get_context_data(**kwargs)
        categories = Category.objects.filter(user=self.request.user)
        kwargs.update({"categories": categories})
        return kwargs


@login_required
def purchase_delete_htmx(request, pk):
    purchase = get_object_or_404(Purchase, user=request.user, pk=pk)
    next_url = safe_next_url(request, fallback=reverse("purchase_list"))

    if request.method == "DELETE":
        purchase.delete()
        return HttpResponseClientRedirect(next_url)

    return render(
        request,
        "purchases/purchase_delete_modal.html",
        {"purchase": purchase, "next": next_url},
    )


@login_required
def income_delete_htmx(request, pk):
    income = get_object_or_404(Income, user=request.user, pk=pk)
    next_url = safe_next_url(request, fallback=reverse("yearly_list"))

    if request.method == "DELETE":
        income.delete()
        return HttpResponseClientRedirect(next_url)

    return render(
        request,
        "purchases/income_delete_modal.html",
        {"income": income, "next": next_url},
    )


@login_required
def purchase_create(request):
    next_url = safe_next_url(request, fallback=reverse("purchase_list"))

    if request.method == "POST":
        formset_data = request.POST.copy()  # Makes Querydict mutable
        formset_date = formset_data["form-0-date"]

        for key in formset_data.keys():
            if "date" in key:
                formset_data[key] = formset_date

        # Parse the date to pass to forms
        try:
            parsed_date = datetime.datetime.strptime(formset_date, "%Y-%m-%d").date()
            form_kwargs = {"user": request.user, "date": parsed_date}
        except ValueError:

            form_kwargs = {"user": request.user}

        purchase_formset = PurchaseFormSetReceipt(
            form_kwargs=form_kwargs, data=formset_data
        )

        if purchase_formset.is_valid():
            instances = purchase_formset.save(commit=False)
            if not instances:
                return HttpResponseClientRedirect(next_url)

            save_purchases_with_receipts(request.user, instances)
            return HttpResponseClientRedirect(next_url)

    if request.method == "GET":
        # Check if a date is provided as a query parameter
        date_param = request.GET.get("date")
        if date_param:
            try:
                parsed_date = datetime.datetime.strptime(date_param, "%Y-%m-%d").date()
                form_kwargs = {"user": request.user, "date": parsed_date}
            except ValueError:
                # If date parsing fails, just pass the user
                form_kwargs = {"user": request.user}
        else:
            form_kwargs = {"user": request.user}
            
        purchase_formset = PurchaseFormSetReceipt(
            queryset=Purchase.objects.none(), form_kwargs=form_kwargs
        )

    return render(
        request,
        "purchases/purchase_create.html",
        {"purchase_formset": purchase_formset, "next": next_url},
    )


@login_required
def purchase_edit(request, pk):
    purchase = get_object_or_404(
        Purchase.objects.select_related("receipt"),
        user=request.user,
        pk=pk,
    )
    receipt = purchase.receipt
    receipt_purchases = Purchase.objects.none()
    receipt_total = None
    receipt_form = None
    purchase_formset = None

    if receipt:
        receipt_purchases = (
            Purchase.objects.filter(user=request.user, receipt_id=receipt.pk)
            .select_related("category", "subcategory")
            .order_by("date", "pk")
        )
        receipt_total = receipt_purchases.aggregate(total=Sum("amount"))["total"] or 0
        receipt_form = ReceiptForm(instance=receipt)
        purchase_formset = ReceiptPurchaseFormSet(
            queryset=receipt_purchases,
            form_kwargs={"user": request.user},
        )
    else:
        form = PurchaseForm(instance=purchase, user=request.user)

    next_url = safe_next_url(request, fallback=reverse("purchase_list"))

    if request.method == "POST":
        if receipt:
            receipt_form = ReceiptForm(request.POST, instance=receipt)
            purchase_formset = ReceiptPurchaseFormSet(
                request.POST,
                queryset=receipt_purchases,
                form_kwargs={"user": request.user},
            )
            if receipt_form.is_valid() and purchase_formset.is_valid():
                purchase_formset.save(commit=False)
                save_receipt_with_purchases(
                    receipt_form.save(commit=False),
                    [form.instance for form in purchase_formset.forms],
                )
                return HttpResponseClientRedirect(next_url)
        else:
            form = PurchaseForm(instance=purchase, data=request.POST, user=request.user)
            if form.is_valid():
                save_purchase_with_receipt(form.save(commit=False))
                return HttpResponseClientRedirect(next_url)

    return render(
        request,
        "purchases/purchase_edit_modal.html",
        {
            "form": locals().get("form"),
            "purchase": purchase,
            "receipt": receipt,
            "receipt_form": receipt_form,
            "receipt_purchases": receipt_purchases,
            "receipt_total": receipt_total,
            "purchase_formset": purchase_formset,
            "next": next_url,
        },
    )


@login_required
def income_edit(request, pk):
    income = get_object_or_404(Income, user=request.user, pk=pk)
    next_url = safe_next_url(request, fallback=reverse("yearly_list"))

    form = IncomeForm(instance=income, user=request.user)

    if request.method == "POST":
        form = IncomeForm(instance=income, data=request.POST, user=request.user)
        if form.is_valid():
            form.save()
            return HttpResponseClientRedirect(next_url)

    return render(
        request,
        "purchases/income_edit_modal.html",
        {"form": form, "income": income, "next": next_url},
    )


@login_required
def income_create(request):
    next_url = safe_next_url(request, fallback=reverse("yearly_list"))
    form = IncomeForm(user=request.user)

    if request.method == "POST":
        form = IncomeForm(data=request.POST, user=request.user)
        form.instance.user = request.user

        if form.is_valid():
            form.save()
            return HttpResponseClientRedirect(next_url)

    return render(
        request,
        "purchases/income_create_modal.html",
        {"form": form, "next": next_url},
    )


@login_required
def recurring_purchase_list(request):
    """List all recurring purchases for the user with option to create new ones."""
    recurring_purchases = RecurringPurchase.objects.filter(
        user=request.user
    ).select_related("category")
    form = RecurringPurchaseForm(user=request.user)
    next_url = safe_next_url(request, fallback=reverse("yearly_list"))

    if request.method == "POST":
        form = RecurringPurchaseForm(data=request.POST, user=request.user)
        form.instance.user = request.user

        if form.is_valid():
            form.save()
            form = RecurringPurchaseForm(user=request.user)
            recurring_purchases = RecurringPurchase.objects.filter(
                user=request.user
            ).select_related("category")

    return render(
        request,
        "purchases/recurring_purchase_list_modal.html",
        {
            "recurring_purchases": recurring_purchases,
            "form": form,
            "next": next_url,
        },
    )


@login_required
def recurring_purchase_edit(request, pk):
    """Edit a recurring purchase."""
    recurring_purchase = get_object_or_404(RecurringPurchase, user=request.user, pk=pk)
    form = RecurringPurchaseForm(instance=recurring_purchase, user=request.user)
    next_url = safe_next_url(request, fallback=reverse("yearly_list"))

    if request.method == "POST":
        form = RecurringPurchaseForm(
            instance=recurring_purchase, data=request.POST, user=request.user
        )
        if form.is_valid():
            form.save()
            return HttpResponseClientRedirect(next_url)

    return render(
        request,
        "purchases/recurring_purchase_edit_modal.html",
        {"form": form, "recurring_purchase": recurring_purchase, "next": next_url},
    )


@login_required
def recurring_purchase_delete(request, pk):
    """Delete a recurring purchase."""
    recurring_purchase = get_object_or_404(RecurringPurchase, user=request.user, pk=pk)
    next_url = safe_next_url(request, fallback=reverse("yearly_list"))

    if request.method == "DELETE":
        recurring_purchase.delete()
        return HttpResponseClientRedirect(next_url)

    return render(
        request,
        "purchases/recurring_purchase_delete_modal.html",
        {"recurring_purchase": recurring_purchase, "next": next_url},
    )


@login_required
def recurring_purchase_add_to_month(request, year, month):
    """Add recurring purchases to a specific month as actual purchases."""
    monthly_budget = get_object_or_404(MonthlyBudget, user=request.user, date__year=year, date__month=month)
    recurring_purchases = list(RecurringPurchase.objects.filter(
        user=request.user, is_active=True
    ).select_related("category"))
    next_url = safe_next_url(
        request, fallback=reverse("monthly_detail", kwargs={"year": year, "month": month})
    )
    
    # Check which recurring purchases have already been added this month
    # by looking for purchases with a foreign key to a recurring purchase
    purchase_date = monthly_budget.date
    already_added_purchases = list(Purchase.objects.filter(
        user=request.user,
        date__year=year,
        date__month=month,
        recurring_purchase__isnull=False
    ).select_related("category", "recurring_purchase"))
    
    # Create a dict mapping recurring_purchase_id to the actual purchase details
    already_added_details = {
        p.recurring_purchase_id: {
            "date": p.date,
            "amount": p.amount,
            "source": p.source,
            "location": p.location,
            "category": p.category,
            "category_id": p.category_id,
            "activity_label": p.get_activity_kind_display(),
            "notes": p.notes,
        }
        for p in already_added_purchases
    }
    already_added = {
        purchase.recurring_purchase_id
        for purchase in already_added_purchases
    }
    formset_kwargs = {
        "user": request.user,
        "recurring_purchases": recurring_purchases,
        "purchase_date": purchase_date,
        "already_added_details": already_added_details,
    }

    if request.method == "POST":
        formset = RecurringPurchaseAddToMonthFormSet(
            data=request.POST,
            **formset_kwargs,
        )

        # Each form binds by position. A deleted or paused definition can leave
        # more submitted rows than there are active definitions to bind.
        if formset.total_form_count() > len(recurring_purchases):
            raise ValidationError("Recurring purchases changed. Reopen the list and review your selections.")

        if formset.is_valid():
            purchases_to_create = []
            for selected_purchase in formset.selected_purchases:
                recurring = selected_purchase["recurring_purchase"]
                if recurring.id in already_added:
                    continue

                purchases_to_create.append(
                    Purchase(
                        user=request.user,
                        item=recurring.item,
                        date=selected_purchase["date"],
                        amount=selected_purchase["amount"],
                        source=selected_purchase["source"],
                        location=selected_purchase["location"],
                        category=selected_purchase["category"],
                        notes=selected_purchase["notes"],
                        savings=False,
                        activity_kind=recurring.activity_kind,
                        recurring_purchase=recurring,
                    )
                )
                already_added.add(recurring.id)

            save_purchases_with_individual_receipts(request.user, purchases_to_create)

            return HttpResponseClientRedirect(next_url)
    else:
        formset = RecurringPurchaseAddToMonthFormSet(**formset_kwargs)

    return render(
        request,
        "purchases/recurring_purchase_add_to_month_modal.html",
        {
            "already_added": already_added,
            "has_form_errors": formset.is_bound and (formset.total_error_count() > 0 or bool(formset.non_form_errors())),
            "formset": formset,
            "monthly_budget": monthly_budget,
            "all_already_added": bool(recurring_purchases) and len(already_added) == len(recurring_purchases),
            "next": next_url,
        },
    )
