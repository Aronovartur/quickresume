import os
from django.apps import AppConfig


class ResumeConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'resume'
    verbose_name = 'Resume Manager'

    def ready(self):
        """Ensure all storage directories exist when the app starts."""
        from django.conf import settings
        for subdir in ('resumes', 'cover_letters'):
            path = os.path.join(settings.MEDIA_ROOT, subdir)
            os.makedirs(path, exist_ok=True)
