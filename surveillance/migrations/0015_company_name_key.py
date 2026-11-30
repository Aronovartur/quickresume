from django.db import migrations, models


def backfill_name_key(apps, schema_editor):
    """
    Stamp name_key on every pre-existing company. Uses the same
    normalize_company_name() the model's save() calls, so rows written
    before this field existed key identically to rows written after.

    Importing the service here is safe: normalize_company_name is a pure
    string function with no model or settings dependency, so it can't
    drift out from under a historical migration the way importing a model
    would.
    """
    from surveillance.services.company_intake import normalize_company_name

    Company = apps.get_model('surveillance', 'Company')
    updates = []
    for company in Company.objects.all().only('id', 'name', 'name_key').iterator():
        key = normalize_company_name(company.name)
        if company.name_key != key:
            company.name_key = key
            updates.append(company)
        if len(updates) >= 500:
            Company.objects.bulk_update(updates, ['name_key'])
            updates = []
    if updates:
        Company.objects.bulk_update(updates, ['name_key'])


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('surveillance', '0014_companydiscoveryrequest'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='name_key',
            field=models.CharField(blank=True, db_index=True, max_length=200),
        ),
        migrations.RunPython(backfill_name_key, noop_reverse),
    ]
