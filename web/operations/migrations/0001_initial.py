import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='AuditEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('timestamp', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('action', models.CharField(choices=[('login', 'Signed in'), ('logout', 'Signed out'), ('locked', 'Verification locked'), ('rotate', 'Replaced key'), ('unlink', 'Removed PC'), ('resend', 'Queued instructions')], max_length=20)),
                ('reason', models.CharField(blank=True, choices=[('request', 'Verified customer request'), ('security', 'Suspected key exposure'), ('device', 'Lost or replaced PC'), ('delivery', 'Email delivery issue')], max_length=20)),
                ('customer_id', models.PositiveBigIntegerField(db_index=True, null=True)),
                ('device_id', models.PositiveBigIntegerField(null=True)),
                ('actor', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ('-timestamp', '-pk'),
                'permissions': [('view_customers', 'View the subscription dashboard and customer records'), ('rotate_key', 'Replace a customer key and revoke all activations'), ('unlink_device', 'Remove a customer activation'), ('resend_instructions', 'Queue customer activation instructions')],
                'default_permissions': ('view',),
            },
        ),
        migrations.CreateModel(
            name='StaffChallenge',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('nonce', models.UUIDField(default=uuid.uuid4, unique=True)),
                ('digest', models.CharField(max_length=64)),
                ('expires_at', models.DateTimeField()),
                ('attempts', models.PositiveSmallIntegerField(default=0)),
                ('staff', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
