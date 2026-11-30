from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('surveillance', '0003_company_ats_type'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='llm_enriched_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
