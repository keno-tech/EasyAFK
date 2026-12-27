from getpass import getpass

from django.contrib.auth import password_validation
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.db.models import Q


ROLES = {
    "viewer": ["view_customers"],
    "support": ["view_customers", "resend_instructions", "unlink_device"],
    "manager": ["view_customers", "resend_instructions", "unlink_device", "rotate_key", "view_auditevent"],
}


class Command(BaseCommand):
    help = "Create a dedicated staff login. Never promotes or overwrites an existing account."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("email")
        parser.add_argument("--role", choices=ROLES.keys(), default="viewer")

    def handle(self, username, email, role, **options):
        email = email.strip().lower()
        username = username.strip()
        if not email or username.casefold().startswith("email-"):
            raise CommandError("Use a dedicated staff username and a work email address.")
        user = User(username=username, email=email, is_staff=True)
        try:
            user.full_clean(exclude=["password"])
        except ValidationError as error:
            raise CommandError("; ".join(error.messages)) from error
        if User.objects.filter(email__iexact=email).exists():
            raise CommandError("This address is already in use. Choose a dedicated staff mailbox.")
        wanted = Q(content_type__app_label="operations", codename__in=ROLES[role])
        expected = len(ROLES[role])
        if role in ("support", "manager"):
            wanted |= Q(content_type__app_label="support", codename="change_ticket")
            expected += 1
        permissions = list(Permission.objects.filter(wanted))
        if len(permissions) != expected:
            raise CommandError("Missing permissions. Apply migrations before adding staff.")
        password = getpass("New password (at least 14 characters): ")
        try:
            password_validation.validate_password(password, user, password_validators=[
                password_validation.MinimumLengthValidator(14),
                password_validation.CommonPasswordValidator(),
                password_validation.NumericPasswordValidator(),
                password_validation.UserAttributeSimilarityValidator(),
            ])
        except ValidationError as error:
            raise CommandError("; ".join(error.messages)) from error
        if password != getpass("Repeat password: "):
            raise CommandError("Passwords did not match.")
        user.set_password(password)
        try:
            with transaction.atomic():
                user.save(force_insert=True)
                user.user_permissions.add(*permissions)
        except IntegrityError as error:
            raise CommandError("Could not create a new staff login.") from error
        self.stdout.write(f"Staff account created ({role}). Open /ops/login/ to sign in.")
