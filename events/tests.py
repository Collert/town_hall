from datetime import datetime, timezone as dt_timezone
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Event


class AddToCalendarTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User.objects.create_user('vol', 'vol@example.org', 'pw')  # past the first-run setup
        # Coordinates are set so Event.save() doesn't geocode over the network.
        cls.event = Event.objects.create(
            title='Bake Sale', description='Bring cookies.', location='Parish Hall, 1 Main St',
            latitude=49.28, longitude=-123.12, published=True,
            start_date=datetime(2030, 5, 1, 17, 0, tzinfo=dt_timezone.utc),
            end_date=datetime(2030, 5, 1, 20, 30, tzinfo=dt_timezone.utc),
        )

    def test_links_prefill_the_event(self):
        links = self.event.calendar_links('https://example.org/en/opportunities/1/')
        google = parse_qs(urlparse(links['google']).query)
        self.assertEqual(google['text'], ['Bake Sale'])
        self.assertEqual(google['dates'], ['20300501T170000Z/20300501T203000Z'])
        self.assertEqual(google['location'], ['Parish Hall, 1 Main St'])
        self.assertEqual(google['details'], ['Bring cookies.\n\nhttps://example.org/en/opportunities/1/'])
        outlook = parse_qs(urlparse(links['outlook']).query)
        self.assertEqual(outlook['subject'], ['Bake Sale'])
        self.assertEqual(outlook['startdt'], ['2030-05-01T17:00:00Z'])
        self.assertEqual(outlook['enddt'], ['2030-05-01T20:30:00Z'])
        self.assertTrue(links['office365'].startswith('https://outlook.office.com/'))

    def test_event_page_offers_calendar_menu(self):
        response = self.client.get(reverse('opportunity_detail', args=[self.event.pk]))
        self.assertContains(response, 'calendar.google.com/calendar/render')
        self.assertContains(response, 'outlook.live.com/calendar')

    def test_ics_opens_inline_unless_downloaded(self):
        url = reverse('event_download_ics', args=[self.event.pk])
        response = self.client.get(url)
        self.assertTrue(response['Content-Disposition'].startswith('inline'))
        self.assertIn(b'SUMMARY:Bake Sale', response.content)
        response = self.client.get(url + '?download=1')
        self.assertTrue(response['Content-Disposition'].startswith('attachment'))
