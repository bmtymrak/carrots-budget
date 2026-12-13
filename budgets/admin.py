from django.contrib import admin

from .models import (
    YearlyBudget,
    MonthlyBudget,
    BudgetItem,
    Rollover,
    ExpenseSource,
    MonthlyExpenseSource,
)


class BudgetItemAdmin(admin.ModelAdmin):
    list_display = ("category", "amount", "monthly_budget", "user")


admin.site.register(YearlyBudget)
admin.site.register(MonthlyBudget)
admin.site.register(BudgetItem, BudgetItemAdmin)
admin.site.register(Rollover)
admin.site.register(ExpenseSource)
admin.site.register(MonthlyExpenseSource)


# Finance mutations use the application workflows so shared validation runs.
class FinanceReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

for model in (YearlyBudget, MonthlyBudget, BudgetItem, Rollover):
    admin.site.unregister(model)
    admin.site.register(model, FinanceReadOnlyAdmin)
