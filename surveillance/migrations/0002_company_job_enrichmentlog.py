from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('surveillance', '0001_initial'),
    ]

    operations = [
        migrations.CreateModel(
            name='Company',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=200)),
                ('city', models.CharField(blank=True, max_length=100)),
                ('province', models.CharField(blank=True, max_length=100)),
                ('website_url', models.URLField(blank=True)),
                ('careers_url', models.URLField(blank=True)),
                ('greenhouse_token', models.CharField(blank=True, max_length=200)),
                ('description', models.TextField(blank=True)),
                ('enrichment_status', models.CharField(
                    choices=[
                        ('pending', 'Pending'),
                        ('enriched', 'Enriched'),
                        ('flagged', 'Flagged'),
                        ('manual_review', 'Manual Review'),
                    ],
                    default='pending', max_length=20,
                )),
                ('enrichment_attempts', models.PositiveIntegerField(default=0)),
                ('last_enriched_at', models.DateTimeField(blank=True, null=True)),
                ('last_scraped_at', models.DateTimeField(blank=True, null=True)),
                ('last_job_count', models.PositiveIntegerField(default=0)),
                ('consecutive_zero_scrapes', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'ordering': ['name'],
                'verbose_name_plural': 'Companies',
            },
        ),
        migrations.AddIndex(
            model_name='company',
            index=models.Index(fields=['enrichment_status'], name='surveillance_company_status_idx'),
        ),
        migrations.CreateModel(
            name='Job',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('greenhouse_job_id', models.BigIntegerField()),
                ('title', models.CharField(max_length=300)),
                ('location', models.CharField(blank=True, max_length=200)),
                ('location_matches_company', models.BooleanField(default=False)),
                ('url', models.URLField(blank=True)),
                ('content', models.TextField(blank=True)),
                ('first_seen_at', models.DateTimeField(auto_now_add=True)),
                ('last_seen_at', models.DateTimeField(auto_now=True)),
                ('company', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name='jobs', to='surveillance.company',
                )),
            ],
            options={
                'ordering': ['-last_seen_at'],
            },
        ),
        migrations.AddConstraint(
            model_name='job',
            constraint=models.UniqueConstraint(
                fields=('company', 'greenhouse_job_id'), name='unique_company_greenhouse_job',
            ),
        ),
        migrations.CreateModel(
            name='EnrichmentLog',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('old_status', models.CharField(blank=True, max_length=20)),
                ('new_status', models.CharField(max_length=20)),
                ('reason', models.TextField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('company', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name='enrichment_logs',
                    to='surveillance.company',
                )),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
    ]
