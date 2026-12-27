import uuid

from django.conf import settings
from django.db import models


class StaffChallenge(models.Model):
    # One pending code per staff member. A new password check revokes the old one.
    staff = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    nonce = models.UUIDField(default=uuid.uuid4, unique=True)
    digest = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)


class AuditEvent(models.Model):
    class Action(models.TextChoices):
        SIGN_IN = "login", "Signed in"
        SIGN_OUT = "logout", "Signed out"
        LOCKED = "locked", "Verification locked"
        ROTATE = "rotate", "Replaced key"
        UNLINK = "unlink", "Removed PC"
        RESEND = "resend", "Queued instructions"

    class Reason(models.TextChoices):
        REQUEST = "request", "Verified customer request"
        SECURITY = "security", "Suspected key exposure"
        DEVICE = "device", "Lost or replaced PC"
        DELIVERY = "delivery", "Email delivery issue"

    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    action = models.CharField(max_length=20, choices=Action.choices)
    reason = models.CharField(max_length=20, choices=Reason.choices, blank=True)
    # Keep only internal IDs so removing a PC cannot remove its audit record.
    customer_id = models.PositiveBigIntegerField(null=True, db_index=True)
    device_id = models.PositiveBigIntegerField(null=True)

    class Meta:
        ordering = ("-timestamp", "-pk")
        default_permissions = ("view",)
        permissions = [
            ("view_customers", "View the subscription dashboard and customer records"),
            ("rotate_key", "Replace a customer key and revoke all activations"),
            ("unlink_device", "Remove a customer activation"),
            ("resend_instructions", "Queue customer activation instructions"),
        ]
