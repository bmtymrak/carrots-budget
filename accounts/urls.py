from django.urls import path

from .views import logout_confirm

urlpatterns = [
    path("logout/confirm/", logout_confirm, name="logout_confirm"),
]
