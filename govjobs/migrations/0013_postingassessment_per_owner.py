import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def attribute_to_owner(apps, schema_editor):
    """A read belongs to whoever owned the resume it was made from; one that cannot be attributed is dropped."""
    PostingAssessment = apps.get_model('govjobs', 'PostingAssessment')
    for row in PostingAssessment.objects.select_related('master_resume'):
        if row.master_resume_id is None:
            row.delete()
        else:
            row.owner_id = row.master_resume.owner_id
            row.save(update_fields=['owner'])


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('govjobs', '0012_govjobsrunrequest'),
    ]

    operations = [
        migrations.AddField(
            model_name='postingassessment',
            name='owner',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='posting_assessments', to=settings.AUTH_USER_MODEL),
        ),
        migrations.RunPython(attribute_to_owner, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='postingassessment',
            name='owner',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='posting_assessments', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AlterField(
            model_name='postingassessment',
            name='posting',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='assessment_records', to='govjobs.govjobposting'),
        ),
        migrations.AddConstraint(
            model_name='postingassessment',
            constraint=models.UniqueConstraint(fields=('posting', 'owner'), name='unique_posting_assessment_per_owner'),
        ),
    ]
