import uuid

from django.conf import settings
from django.db import models


class Ticket(models.Model):
    class State(models.TextChoices):
        OPEN = "open", "Awaiting support"
        ANSWERED = "answered", "Answered"
        CLOSED = "closed", "Closed"

    class Topic(models.TextChoices):
        SETUP = "setup", "Windows setup"
        LICENSE = "license", "Activation and PCs"
        BILLING = "billing", "Billing"
        DASHBOARD = "dashboard", "Dashboard"
        OTHER = "other", "Other"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    subject = models.CharField(max_length=120)
    topic = models.CharField(max_length=12, choices=Topic.choices)
    language = models.CharField(max_length=2, choices=settings.LANGUAGES)
    state = models.CharField(max_length=10, choices=State.choices, default=State.OPEN)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["state", "updated_at"]),
            models.Index(fields=["owner", "-updated_at"]),
        ]

    @property
    def reference(self):
        return self.pk.hex[:8].upper()


class Message(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="entries")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    by_staff = models.BooleanField(default=False)
    body = models.TextField(max_length=3000)
    created_at = models.DateTimeField(auto_now_add=True)
