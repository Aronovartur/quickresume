from django.db import migrations


def backfill_ats_type(apps, schema_editor):
    """
    enrichment_status='enriched' is only ever reached via a Greenhouse-token
    path in this codebase, but ats_type wasn't tracked until later — so
    companies enriched before that existed are stuck with a blank ats_type
    despite having a valid greenhouse_token. Backfill them.
    """
    Company = apps.get_model('surveillance', 'Company')
    Company.objects.filter(enrichment_status='enriched').exclude(ats_type='Greenhouse').update(ats_type='Greenhouse')


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('surveillance', '0006_job_external_id_and_source'),
    ]

    operations = [
        migrations.RunPython(backfill_ats_type, noop_reverse),
    ]
