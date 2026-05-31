from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('resume', '0003_add_cover_letter'),
    ]

    operations = [
        migrations.AddField(
            model_name='tailoredresume',
            name='assessment',
            field=models.TextField(blank=True),
        ),
    ]
