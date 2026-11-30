"""Ask the Govt Fit Scoring Model for a read on the best-fitting government postings."""
import logging

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from govjobs.services import assessment, fit

logger = logging.getLogger('govjobs')

DEFAULT_TOP = 25


class Command(BaseCommand):
    help = (
        'Have the account\'s Govt Fit Scoring Model (Settings) read the best keyword-fit open '
        'postings against its default master resume. Costs tokens, so it is never scheduled. '
        'Each posting is read once, ever: it takes the --top best fits that have not been read '
        'and are not imported yet, and stops after repeated failures. Scores keyword fit first '
        'if needed.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--username', help='Account to use (default: the only account).')
        parser.add_argument('--top', type=int, default=DEFAULT_TOP,
                            help=f'Most postings to read in one run (default {DEFAULT_TOP}).')
        parser.add_argument('--include-closed', action='store_true', help='Also read postings that left the board.')
        parser.add_argument('--dry-run', action='store_true', help='List what would be read, without calling the model.')

    def handle(self, *args, **options):
        if options['top'] < 1:
            raise CommandError('--top must be at least 1.')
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

        model = assessment.get_model(user)
        if not model:
            raise CommandError('No Govt Fit Scoring Model is set. Add one in Settings first.')
        master = fit.pick_master_resume(user)
        if master is None:
            raise CommandError('This account has no master resume to read postings against.')

        # Keyword fit is what chooses the candidates, and it is free.
        from govjobs.models import GovJobPosting
        postings = GovJobPosting.objects.all()
        if not options['include_closed']:
            postings = postings.filter(is_active=True)
        postings = list(postings)
        fit.score_postings(postings, master, budget=len(postings))

        chosen = assessment.top_candidates(master, options['top'], include_closed=options['include_closed'])
        self.stdout.write(f'{len(chosen)} posting(s) to read with {model} against "{master.name}".')
        if options['dry_run']:
            for posting in chosen:
                self.stdout.write(f'  would read {posting.external_id}: {posting.title[:70]}')
            return

        def report(posting, result, error):
            if error:
                self.stdout.write(self.style.WARNING(f'  {posting.external_id}: {error}'))
            else:
                self.stdout.write(f'  {posting.external_id}: {result.get_fit_level_display()} - {posting.title[:60]}')

        stats = assessment.assess_many(user, master, chosen, on_each=report)
        logger.info(stats.summary())
        self.stdout.write(self.style.SUCCESS(stats.summary()))
