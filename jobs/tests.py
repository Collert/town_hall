from datetime import datetime, timedelta

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from base.models import Notification
from events.models import Event, EventRoleSlot
from jobs import auto_checkout
from jobs.models import Role, Shift


def local(day, hour):
    return timezone.make_aware(datetime(2026, 6, day, hour), timezone.get_default_timezone())


class AutoCheckoutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.vol = User.objects.create_user('vol', 'vol@example.com', 'x')
        cls.role = Role.objects.create(name='Greeter')
        cls.event = Event.objects.create(
            title='Festival', description='d', location='Hall', latitude=49.28, longitude=-123.12,
            start_date=local(10, 9), end_date=local(11, 9),
        )

    def slot(self, start, end):
        return EventRoleSlot.objects.create(event=self.event, role=self.role, start_time=start, end_time=end)

    def test_forgotten_shift_ends_at_its_scheduled_end(self):
        slot = self.slot(local(10, 13), local(10, 17))
        shift = Shift.objects.create(user=self.vol, event_role_slot=slot, start_time=local(10, 13))
        # Before midnight nothing happens
        self.assertEqual(auto_checkout.run(now=local(10, 23)), 0)
        self.assertEqual(auto_checkout.run(now=local(11, 0) + timedelta(minutes=3)), 1)
        shift.refresh_from_db()
        self.assertEqual(shift.end_time, local(10, 17))
        self.assertEqual(shift.duration(), 4)
        self.assertIsNotNone(shift.end_impact_points)
        self.assertEqual(Notification.objects.filter(user=self.vol).count(), 1)
        # A second pass has nothing left to do
        self.assertEqual(auto_checkout.run(now=local(11, 8)), 0)
        self.assertEqual(Notification.objects.filter(user=self.vol).count(), 1)

    def test_overnight_shift_waits_for_the_next_midnight(self):
        slot = self.slot(local(10, 22), local(11, 6))
        shift = Shift.objects.create(user=self.vol, event_role_slot=slot, start_time=local(10, 22))
        self.assertEqual(auto_checkout.run(now=local(11, 0)), 0)
        self.assertEqual(auto_checkout.run(now=local(11, 20)), 0)
        self.assertEqual(auto_checkout.run(now=local(12, 0)), 1)
        shift.refresh_from_db()
        self.assertEqual(shift.end_time, local(11, 6))

    def test_own_check_out_and_permanent_shifts_are_left_alone(self):
        slot = self.slot(local(10, 13), local(10, 17))
        done = Shift.objects.create(user=self.vol, event_role_slot=slot, start_time=local(10, 13), end_time=local(10, 18))
        permanent = Shift.objects.create(user=self.vol, role=self.role, start_time=local(10, 13))
        self.assertEqual(auto_checkout.run(now=local(11, 1)), 0)
        done.refresh_from_db()
        permanent.refresh_from_db()
        self.assertEqual(done.end_time, local(10, 18))
        self.assertIsNone(permanent.end_time)

    def test_late_check_in_gets_an_empty_shift(self):
        slot = self.slot(local(10, 13), local(10, 17))
        shift = Shift.objects.create(user=self.vol, event_role_slot=slot, start_time=local(10, 19))
        self.assertEqual(auto_checkout.run(now=local(11, 1)), 1)
        shift.refresh_from_db()
        self.assertEqual(shift.end_time, shift.start_time)

    def test_command(self):
        slot = self.slot(timezone.now() - timedelta(days=3, hours=4), timezone.now() - timedelta(days=3))
        shift = Shift.objects.create(user=self.vol, event_role_slot=slot, start_time=slot.start_time)
        call_command('auto_check_out', verbosity=0)
        shift.refresh_from_db()
        self.assertEqual(shift.end_time, slot.end_time)
