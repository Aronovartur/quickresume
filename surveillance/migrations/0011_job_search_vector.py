from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('surveillance', '0010_alter_job_location'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name='job',
                    name='search_vector',
                    field=SearchVectorField(null=True, editable=False),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql="""
                        ALTER TABLE surveillance_job
                        ADD COLUMN search_vector tsvector
                        GENERATED ALWAYS AS (
                            to_tsvector('english', coalesce(title, '') || ' ' || coalesce(content, ''))
                        ) STORED;
                    """,
                    reverse_sql="ALTER TABLE surveillance_job DROP COLUMN search_vector;",
                ),
            ],
        ),
        migrations.AddIndex(
            model_name='job',
            index=models.Index(fields=['work_mode', '-last_seen_at'], name='job_workmode_lastseen_idx'),
        ),
        migrations.AddIndex(
            model_name='job',
            index=GinIndex(fields=['search_vector'], name='job_search_vector_gin'),
        ),
    ]
