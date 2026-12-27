"""Piped into the production image by ops.py. Emit only a fixed result code."""
import os
import sys
from email.utils import parseaddr


def check(action, host, providers):
    stage = "django"
    try:
        os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
        import django
        django.setup()
        from django.conf import settings
        from django.core import checks, mail
        from django.core.validators import validate_email
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from accounts.releases import release_ready

        if (settings.DEBUG or settings.SITE_URL != "https://" + host or os.getuid() == 0
                or not settings.EMAIL_USE_TLS or not 0 < settings.EMAIL_PORT <= 65535):
            return stage
        validate_email(parseaddr(settings.DEFAULT_FROM_EMAIL)[1])
        validate_email(settings.SUPPORT_EMAIL)
        # The base deployment deliberately uses host-only HSTS without preload.
        if any(issue.level >= checks.WARNING and issue.id not in {"security.W005", "security.W021"}
               for issue in checks.run_checks(include_deployment_checks=True)):
            return stage

        stage = "release"
        if os.access(settings.DOWNLOAD_DIR, os.W_OK) or not release_ready():
            return stage
        if action == "ready":
            stage = "database"
            executor = MigrationExecutor(connection)
            executor.loader.check_consistent_history(connection)
            if (executor.migration_plan(executor.loader.graph.leaf_nodes())
                    or not (settings.STATIC_ROOT / "staticfiles.json").is_file()):
                return stage

        if providers == "providers":
            stage = "stripe"
            from billing import services
            api = services._api()
            for currency, (price_id, amount) in services._plans().items():
                price = api.prices.retrieve(price_id).to_dict()
                if not price.get("active") or not services._matches_plan(price, currency, price_id, amount):
                    return stage
            stage = "smtp"
            with mail.get_connection() as smtp:
                if not smtp.connection:
                    return stage
        return "ok"
    except Exception:
        return stage


if __name__ == "__main__":
    print(check(*sys.argv[1:]))
