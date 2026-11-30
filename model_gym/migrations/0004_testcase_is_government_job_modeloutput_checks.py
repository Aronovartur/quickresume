from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('model_gym', '0003_humanreview'),
    ]

    operations = [
        migrations.AddField(
            model_name='testcase',
            name='is_government_job',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='modeloutput',
            name='checks',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
