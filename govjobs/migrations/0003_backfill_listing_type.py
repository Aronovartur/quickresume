"""Classify the postings that were already in the table.

Without this every existing row keeps the field default and reads as an
ordinary vacancy, which is the one answer we know is sometimes wrong.

Only title and description are available here — the board's raw closing-date
text is not stored — so a posting whose only signal was "Closing date: N/A"
stays `regular` until its next scrape. That is the conservative direction:
the next run reclassifies it, and nothing is mislabelled in the meantime.
"""
from django.db import migrations


def classify_existing(apps, schema_editor):
    from govjobs.services.listing_type import REGULAR, classify_listing_type

    GovJobPosting = apps.get_model('govjobs', 'GovJobPosting')
    for posting in GovJobPosting.objects.all().iterator():
        kind = classify_listing_type(posting.title, posting.description, '')
        if kind != REGULAR:
            posting.listing_type = kind
            posting.save(update_fields=['listing_type'])


def back_to_regular(apps, schema_editor):
    GovJobPosting = apps.get_model('govjobs', 'GovJobPosting')
    GovJobPosting.objects.update(listing_type='regular')


class Migration(migrations.Migration):

    dependencies = [
        ('govjobs', '0002_govjobposting_listing_type'),
    ]

    operations = [
        migrations.RunPython(classify_existing, back_to_regular),
    ]
