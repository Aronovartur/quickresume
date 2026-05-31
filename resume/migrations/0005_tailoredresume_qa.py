from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('resume', '0004_tailoredresume_assessment'),
    ]

    operations = [
        migrations.AddField(
            model_name='tailoredresume',
            name='qa_passed',
            field=models.BooleanField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='tailoredresume',
            name='qa_model',
            field=models.CharField(blank=True, max_length=200),
        ),
    ]
