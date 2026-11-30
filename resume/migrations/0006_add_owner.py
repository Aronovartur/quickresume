from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import migrations, models
import django.db.models.deletion


def backfill_owner(apps, schema_editor):
    """
    All data created before per-user ownership existed gets assigned to an
    admin account: reuse an existing superuser if one exists (deploy.sh
    creates one during setup), otherwise create one named 'admin' with an
    unusable password — set a real one via `manage.py changepassword admin`.
    """
    User = apps.get_model('auth', 'User')
    MasterResume = apps.get_model('resume', 'MasterResume')
    JobDescription = apps.get_model('resume', 'JobDescription')
    TailoredResume = apps.get_model('resume', 'TailoredResume')

    admin = User.objects.filter(is_superuser=True).order_by('id').first()
    if admin is None:
        # apps.get_model() returns a historical model with only fields, not
        # the set_unusable_password()/set_password() methods AbstractBaseUser
        # normally provides — make_password(None) is the same sentinel value
        # those methods write, so this works on the bare field directly.
        admin = User.objects.create(
            username='admin',
            password=make_password(None),
            is_staff=True,
            is_superuser=True,
        )

    MasterResume.objects.filter(owner__isnull=True).update(owner=admin)
    JobDescription.objects.filter(owner__isnull=True).update(owner=admin)
    TailoredResume.objects.filter(owner__isnull=True).update(owner=admin)


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('resume', '0005_tailoredresume_qa'),
    ]

    operations = [
        migrations.AddField(
            model_name='masterresume',
            name='owner',
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name='master_resumes', to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name='jobdescription',
            name='owner',
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name='job_descriptions', to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name='tailoredresume',
            name='owner',
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name='tailored_resumes', to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(backfill_owner, noop_reverse),
        migrations.AlterField(
            model_name='masterresume',
            name='owner',
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name='master_resumes', to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name='jobdescription',
            name='owner',
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name='job_descriptions', to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name='tailoredresume',
            name='owner',
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name='tailored_resumes', to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
