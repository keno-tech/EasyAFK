from django.db import models


class DashboardPreferences(models.Model):
    """One replaceable backup shared by a license's devices. No arbitrary JSON or free text."""

    license = models.OneToOneField("accounts.License", primary_key=True, on_delete=models.CASCADE)
    language = models.CharField(max_length=2)
    sort = models.CharField(max_length=6)
    filter = models.CharField(max_length=7)
    width = models.PositiveSmallIntegerField(null=True)  # null fits the window automatically
    hide_list = models.BooleanField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(language__in=("en", "th"), sort__in=("name", "game", "recent"),
                             filter__in=("all", "running", "stopped"))
                    & (models.Q(width__isnull=True) | models.Q(width__range=(4, 24)))
                ),
                name="valid_dashboard_preferences",
            ),
        ]
