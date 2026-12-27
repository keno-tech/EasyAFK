import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class LoginCode(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    email = models.EmailField()
    digest = models.CharField(max_length=64)
    expires_at = models.DateTimeField(db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)


class RateWindow(models.Model):
    digest = models.CharField(max_length=64, primary_key=True)
    attempts = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)


class License(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    seed = models.UUIDField(default=uuid.uuid4)
    digest = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    notified_at = models.DateTimeField(null=True)
    notice_retry_at = models.DateTimeField(null=True, db_index=True)
    notice_failures = models.PositiveSmallIntegerField(default=0)


class Device(models.Model):
    license = models.ForeignKey(License, related_name="devices", on_delete=models.CASCADE)
    identity = models.CharField(max_length=64)
    name = models.CharField(max_length=64)
    token_digest = models.CharField(max_length=64, unique=True)
    activated_at = models.DateTimeField(default=timezone.now)
    last_check_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["license", "identity"], name="one_installation")]


class ActivationDay(models.Model):
    """Short-lived counters only. No device fingerprints, IPs, key material or game data."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    date = models.DateField(db_index=True)
    links = models.PositiveIntegerField(default=0)
    full = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "date"], name="one_activation_day_per_customer")]


class AccountEvent(models.Model):
    """Customer-visible events. Store no session IDs, secrets, browser identifiers or IPs."""
    class Kind(models.TextChoices):
        LOGIN = "login", "Signed in"
        SIGN_OUT = "sign_out", "Signed out other browsers"
        LINK = "link", "Linked a PC"
        UNLINK = "unlink", "Removed a PC"
        REVEAL = "reveal", "Viewed the activation key"
        ROTATE = "rotate", "Replaced the activation key"
        EXPORT = "export", "Downloaded account data"
        CLEAR = "clear", "Deleted the settings backup"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [models.Index(fields=["user", "-created_at"])]
        ordering = ("-created_at", "-pk")

    @classmethod
    def record(cls, user, kind):
        cls.objects.create(user=user, kind=kind)
