from django.db import migrations, models


def backfill_external_id(apps, schema_editor):
    Job = apps.get_model('surveillance', 'Job')
    for job in Job.objects.filter(external_id='').exclude(greenhouse_job_id__isnull=True):
        job.external_id = str(job.greenhouse_job_id)
        job.save(update_fields=['external_id'])


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('surveillance', '0005_company_scrape_instructions'),
    ]

    operations = [
        migrations.AddField(
            model_name='job',
            name='external_id',
            field=models.CharField(blank=True, default='', max_length=500),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name='job',
            name='source',
            field=models.CharField(
                choices=[('greenhouse', 'Greenhouse'), ('custom', 'Custom Scraper')],
                default='greenhouse', max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name='job',
            name='greenhouse_job_id',
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.RunPython(backfill_external_id, noop_reverse),
        migrations.RemoveConstraint(
            model_name='job',
            name='unique_company_greenhouse_job',
        ),
        migrations.AddConstraint(
            model_name='job',
            constraint=models.UniqueConstraint(fields=('company', 'external_id'), name='unique_company_external_id'),
        ),
    ]
