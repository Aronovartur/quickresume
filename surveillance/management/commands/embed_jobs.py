from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from surveillance.models import Job
from surveillance.services.semantic_ranking import EmbeddingError, embed_jobs, get_model


class Command(BaseCommand):
    help = (
        'Embed open jobs with a user\'s local Ollama server so the job list can sort by meaning '
        '(Sort -> "Closest in meaning"). Only jobs without a current embedding are sent; re-run '
        'any time after new jobs are synced. Takes a username because the Ollama address and '
        'embedding model are per-account settings; it may be left out when there is one account. '
        'Not offered on the Manual Jobs page for that reason.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--username', help='Account whose Ollama settings to use.')
        parser.add_argument('--limit', type=int, default=None, help='Embed at most this many jobs this run.')

    def handle(self, *args, **options):
        User = get_user_model()
        if options['username']:
            user = User.objects.filter(username=options['username']).first()
            if user is None:
                raise CommandError(f'No user named "{options["username"]}".')
        else:
            users = list(User.objects.all()[:2])
            if len(users) != 1:
                raise CommandError('Pass --username: there is not exactly one account.')
            user = users[0]

        jobs = Job.objects.filter(closed_at__isnull=True)
        self.stdout.write(f'Embedding with {get_model(user)}...')
        try:
            done = embed_jobs(
                user, jobs.iterator(chunk_size=500), limit=options['limit'],
                on_progress=lambda n, total: self.stdout.write(f'{n}/{total}'),
            )
        except EmbeddingError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f'Embedded {done} job(s).'))
