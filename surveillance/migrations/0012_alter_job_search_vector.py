import django.contrib.postgres.search
from django.contrib.postgres.indexes import GinIndex
from django.db import migrations, models


class Migration(migrations.Migration):
    """
    Django doesn't support ALTER-ing a plain field into a GeneratedField in
    place — it must be removed and re-added. The old field (added via raw SQL
    in 0011) is a regular, non-generated field as far as Django's ORM state is
    concerned, so every INSERT explicitly wrote NULL to it — which Postgres
    rejects for a GENERATED ALWAYS column. Re-adding it as GeneratedField
    fixes that: Django excludes GeneratedFields from INSERT/UPDATE entirely.

    The GIN index has to be dropped before the column and recreated after —
    otherwise Django's migration state and the actual DB schema (where
    Postgres would silently cascade-drop the index along with the column)
    would drift out of sync.
    """

    dependencies = [
        ('surveillance', '0011_job_search_vector'),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name='job',
            name='job_search_vector_gin',
        ),
        migrations.RemoveField(
            model_name='job',
            name='search_vector',
        ),
        migrations.AddField(
            model_name='job',
            name='search_vector',
            field=models.GeneratedField(
                db_persist=True,
                expression=django.contrib.postgres.search.SearchVector('title', 'content', config='english'),
                output_field=django.contrib.postgres.search.SearchVectorField(),
            ),
        ),
        migrations.AddIndex(
            model_name='job',
            index=GinIndex(fields=['search_vector'], name='job_search_vector_gin'),
        ),
    ]
