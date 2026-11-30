from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('govjobs', '0007_govjobposting_deadline_metadata'),
    ]

    operations = [
        migrations.AddField(
            model_name='govjobposting',
            name='external_fetch_attempts',
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='govjobposting',
            name='external_fetch_attempted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='govjobposting',
            name='external_fetch_error',
            field=models.CharField(blank=True, max_length=300),
        ),
    ]
