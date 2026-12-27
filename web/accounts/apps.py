from django.apps import AppConfig
from django.contrib.auth.signals import user_logged_in
from django.utils import timezone


def customer_login(sender, user, request, **kwargs):
    if request is None or user.is_staff or user.is_superuser:
        return
    from .models import AccountEvent
    request.session["verified_at"] = int(timezone.now().timestamp())
    AccountEvent.record(user, AccountEvent.Kind.LOGIN)


class AccountsConfig(AppConfig):
    name = "accounts"

    def ready(self):
        user_logged_in.connect(customer_login, dispatch_uid="accounts.customer_login")
