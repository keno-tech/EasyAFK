from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from operations.models import StaffChallenge


class Command(BaseCommand):
    help = "Disable an existing staff account, invalidate its password and remove pending login codes."

    def add_arguments(self, parser):
        parser.add_argument("username")

    @transaction.atomic
    def handle(self, username, **options):
        user = User.objects.select_for_update().filter(
            username=username, is_staff=True, is_superuser=False,
        ).first()
        if not user:
            raise CommandError("Expected a staff username. This command cannot change customer or superuser accounts.")
        user.is_active = False
        user.set_unusable_password()
        user.save(update_fields=["is_active", "password"])
        StaffChallenge.objects.filter(staff=user).delete()
        self.stdout.write("Staff account disabled. Existing sessions will fail on their next request.")
