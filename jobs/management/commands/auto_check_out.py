from django.core.management.base import BaseCommand

from jobs.auto_checkout import run


class Command(BaseCommand):
    help = ('Check out everyone still on an event shift that was scheduled to end before the last midnight. '
            'Each check-out is recorded at the scheduled end of the shift.')

    def add_arguments(self, parser):
        parser.add_argument('--base-url', help='Site address for links in the thank-you email, e.g. https://townhall.example.org. '
                                               'Without it, no thank-you emails are sent.')

    def handle(self, *args, **options):
        ended = run(base_url=options.get('base_url'))
        self.stdout.write(self.style.SUCCESS(f'Checked out {ended} forgotten shift(s).'))
