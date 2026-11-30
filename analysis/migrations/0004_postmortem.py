import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('resume', '0026_atsreport_job_description_masterresume_is_default_and_more'),
        ('analysis', '0003_candidateprofilerun'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='PostMortem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(choices=[('queued', 'Queued'), ('generating', 'Generating'), ('completed', 'Completed'), ('failed', 'Failed')], default='queued', max_length=20)),
                ('error', models.TextField(blank=True, default='')),
                ('model_id', models.CharField(blank=True, default='', max_length=200)),
                ('raw_response', models.TextField(blank=True, default='')),
                ('summary', models.TextField(blank=True, default='')),
                ('lessons_learned', models.TextField(blank=True, default='')),
                ('action_items', models.TextField(blank=True, default='')),
                ('prompt_suggestions', models.TextField(blank=True, default='')),
                ('queued_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('application', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='post_mortems', to='resume.application')),
                ('owner', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='post_mortems', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
    ]
