from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("accounts", "0002_license_notified_at")]
    operations = [
        migrations.DeleteModel(name="CheckIn"),
        migrations.RemoveField(model_name="device", name="alert_language"),
        migrations.RemoveField(model_name="device", name="alerted_at"),
        migrations.RemoveField(model_name="device", name="last_seen"),
        migrations.AddField(model_name="device", name="activated_at", field=models.DateTimeField(default=django.utils.timezone.now)),
    ]
