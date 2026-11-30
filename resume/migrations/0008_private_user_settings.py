from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def assign_existing_settings(apps, schema_editor):
    AppSettings = apps.get_model('resume', 'AppSettings')
    User = apps.get_model(*settings.AUTH_USER_MODEL.split('.'))

    fallback_owner = User.objects.filter(is_superuser=True).order_by('pk').first()
    if fallback_owner is None:
        fallback_owner = User.objects.order_by('pk').first()

    if fallback_owner is None:
        # Settings cannot be useful without an account and cannot be assigned
        # safely later without knowing their owner.
        AppSettings.objects.all().delete()
        return

    for setting in AppSettings.objects.all():
        owner = fallback_owner
        if setting.key.startswith('user_story_'):
            try:
                owner = User.objects.filter(pk=int(setting.key.removeprefix('user_story_'))).first() or fallback_owner
                setting.key = 'user_story'
            except ValueError:
                pass
        if owner is not None:
            setting.owner = owner
            setting.save(update_fields=['owner', 'key'])


class Migration(migrations.Migration):
    dependencies = [('resume', '0007_jdpushtoken')]

    operations = [
        migrations.AddField(
            model_name='apiusage',
            name='owner',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name='api_usage', to=settings.AUTH_USER_MODEL,
                help_text='User whose private workflow incurred this usage; blank for shared system jobs.',
            ),
        ),
        migrations.AddField(
            model_name='appsettings',
            name='owner',
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name='app_settings', to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name='appsettings', name='key', field=models.CharField(max_length=100),
        ),
        migrations.RunPython(assign_existing_settings, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='appsettings',
            name='owner',
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name='app_settings', to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddConstraint(
            model_name='appsettings',
            constraint=models.UniqueConstraint(fields=('owner', 'key'), name='unique_user_app_setting'),
        ),
    ]
