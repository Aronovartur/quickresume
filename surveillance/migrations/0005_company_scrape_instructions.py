from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('surveillance', '0004_company_llm_enriched_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='scrape_instructions',
            field=models.TextField(blank=True),
        ),
    ]
