"""Score every open government posting against each user's default master resume. Run nightly."""
import logging

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from govjobs.models import GovJobPosting
from govjobs.services import fit
from surveillance.services.semantic_ranking import EmbeddingError

logger = logging.getLogger('govjobs')


class Command(BaseCommand):
    help = (
        'Cache the keyword-coverage fit of every open government posting against each account\'s '
        'default master resume, so the Government JDs list can sort by it without scoring on the '
        'spot. Free: no model call. Only postings whose text is new or changed, or whose resume '
        'was edited, are rescored. With --embed, also embeds postings with the account\'s local '
        'Ollama server for "Closest in meaning" (skipped with a warning when Ollama is unreachable).'
    )

    def add_arguments(self, parser):
        parser.add_argument('--username', help='Only this account (default: every account with a master resume).')
        parser.add_argument('--embed', action='store_true', help='Also embed postings with local Ollama.')
        parser.add_argument('--include-closed', action='store_true', help='Also score postings that left the board.')

    def handle(self, *args, **options):
        User = get_user_model()
        users = User.objects.all()
        if options['username']:
            users = users.filter(username=options['username'])
            if not users:
                raise CommandError(f'No user named "{options["username"]}".')

        postings = GovJobPosting.objects.all()
        if not options['include_closed']:
            postings = postings.filter(is_active=True)
        postings = list(postings)

        scored_any = False
        for user in users:
            master = fit.pick_master_resume(user)
            if master is None:
                continue
            scored_any = True
            left = fit.score_postings(postings, master, budget=len(postings))
            scored = sum(1 for p in postings if p.match is not None)
            line = f'{user.get_username()}: {scored} of {len(postings)} postings scored against "{master.name}"'
            if left:
                line += f' ({left} left)'
            if options['embed']:
                try:
                    line += f'; embedded {fit.embed_postings(user, postings)}'
                except EmbeddingError as exc:
                    self.stdout.write(self.style.WARNING(f'{user.get_username()}: not embedded: {exc}'))
            logger.info('score_postings: %s', line)
            self.stdout.write(self.style.SUCCESS(line))
        if not scored_any:
            self.stdout.write(self.style.WARNING('No account has a master resume, so nothing was scored.'))
