from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('surveillance', '0002_company_job_enrichmentlog'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='ats_type',
            field=models.CharField(blank=True, max_length=100),
        ),
    ]
