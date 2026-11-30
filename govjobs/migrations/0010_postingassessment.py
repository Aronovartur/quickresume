import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('govjobs', '0009_postingmatch_postingembedding'),
        ('resume', '0051_harness_key_and_usage'),
    ]

    operations = [
        migrations.CreateModel(
            name='PostingAssessment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('fit_level', models.CharField(choices=[('strong', 'Strong'), ('moderate', 'Moderate'), ('weak', 'Weak')], max_length=10)),
                ('critical_gap', models.TextField(blank=True)),
                ('model_used', models.CharField(max_length=200)),
                ('content_hash', models.CharField(max_length=32)),
                ('master_updated_at', models.DateTimeField()),
                ('computed_at', models.DateTimeField(auto_now=True)),
                ('master_resume', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='posting_assessments', to='resume.masterresume')),
                ('posting', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='assessments', to='govjobs.govjobposting')),
            ],
        ),
        migrations.AddConstraint(
            model_name='postingassessment',
            constraint=models.UniqueConstraint(fields=('posting', 'master_resume'), name='unique_posting_assessment_per_resume'),
        ),
    ]
