import django.db.models.deletion
from django.db import migrations, models


def keep_one_per_posting(apps, schema_editor):
    """Earlier builds kept one read per (posting, resume); keep the oldest read of each posting."""
    PostingAssessment = apps.get_model('govjobs', 'PostingAssessment')
    seen = set()
    for row in PostingAssessment.objects.order_by('posting_id', 'id'):
        if row.posting_id in seen:
            row.delete()
        seen.add(row.posting_id)


class Migration(migrations.Migration):

    dependencies = [
        ('govjobs', '0010_postingassessment'),
    ]

    operations = [
        migrations.RunPython(keep_one_per_posting, migrations.RunPython.noop),
        migrations.RemoveConstraint(model_name='postingassessment', name='unique_posting_assessment_per_resume'),
        migrations.RemoveField(model_name='postingassessment', name='content_hash'),
        migrations.RemoveField(model_name='postingassessment', name='master_updated_at'),
        migrations.AlterField(
            model_name='postingassessment',
            name='master_resume',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='posting_assessments', to='resume.masterresume'),
        ),
        migrations.AlterField(
            model_name='postingassessment',
            name='posting',
            field=models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='assessment_record', to='govjobs.govjobposting'),
        ),
        migrations.AlterField(
            model_name='postingassessment',
            name='computed_at',
            field=models.DateTimeField(auto_now_add=True),
        ),
    ]
