import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('govjobs', '0008_govjobposting_external_fetch_tracking'),
        ('resume', '0051_harness_key_and_usage'),
    ]

    operations = [
        migrations.CreateModel(
            name='PostingMatch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('coverage', models.FloatField(default=0.0)),
                ('matched_count', models.PositiveIntegerField(default=0)),
                ('total_terms', models.PositiveIntegerField(default=0)),
                ('content_hash', models.CharField(max_length=32)),
                ('master_updated_at', models.DateTimeField()),
                ('computed_at', models.DateTimeField(auto_now=True)),
                ('master_resume', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='posting_matches', to='resume.masterresume')),
                ('posting', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='matches', to='govjobs.govjobposting')),
            ],
        ),
        migrations.AddConstraint(
            model_name='postingmatch',
            constraint=models.UniqueConstraint(fields=('posting', 'master_resume'), name='unique_posting_match_per_resume'),
        ),
        migrations.CreateModel(
            name='PostingEmbedding',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('model', models.CharField(max_length=100)),
                ('content_hash', models.CharField(max_length=32)),
                ('vector', models.JSONField()),
                ('computed_at', models.DateTimeField(auto_now=True)),
                ('posting', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='embedding', to='govjobs.govjobposting')),
            ],
        ),
    ]
