from django.contrib.auth.decorators import login_required
from django.shortcuts import render


@login_required
def logout_confirm(request):
    """Returns the log out confirmation modal for the sidebar Logout link."""
    return render(request, "account/logout_modal.html")
