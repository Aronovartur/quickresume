"""Seed last_seen_at for postings collected before the column existed.

A row's scraped_at is when it was first inserted, which is also the last time
it was known to be on the board — nothing since has checked. Leaving the column
null instead would make every pre-existing posting look like it had never been
seen, which is the opposite of what the data says.
"""
from django.db import migrations
from django.db.models import F


def seed_last_seen(apps, schema_editor):
    GovJobPosting = apps.get_model('govjobs', 'GovJobPosting')
    GovJobPosting.objects.filter(last_seen_at__isnull=True).update(last_seen_at=F('scraped_at'))


def clear_last_seen(apps, schema_editor):
    GovJobPosting = apps.get_model('govjobs', 'GovJobPosting')
    GovJobPosting.objects.update(last_seen_at=None)


class Migration(migrations.Migration):

    dependencies = [
        ('govjobs', '0004_govjobposting_is_active_govjobposting_last_seen_at'),
    ]

    operations = [
        migrations.RunPython(seed_last_seen, clear_last_seen),
    ]
