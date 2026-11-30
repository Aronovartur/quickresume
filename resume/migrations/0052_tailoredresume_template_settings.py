from django.db import migrations

import resume.fields


class Migration(migrations.Migration):

    dependencies = [
        ('resume', '0051_harness_key_and_usage'),
    ]

    operations = [
        migrations.AddField(
            model_name='tailoredresume',
            name='template_settings',
            field=resume.fields.JSONTextField(blank=True, default=dict),
        ),
    ]
