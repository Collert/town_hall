"""Checking out people who forgot to.

After each midnight (the organization's time zone), anyone still checked in to an event shift
that was scheduled to end before that midnight is checked out, and the check-out is recorded
at the scheduled end, not at the time of the pass. Extra time only counts for people who check
out themselves, and staff no longer have to chase anyone to close a shift.

An overnight shift (10 PM to 6 AM) is still on at midnight, so it is left for the next one.
Shifts in permanent roles have no scheduled end and are never touched (API-started ones time
out through their heartbeat, api/shifts.py).

The rule only looks at the most recent midnight, so running the pass again at any time of day
changes nothing more: it works from request-time middleware without a scheduler, or from
`manage.py auto_check_out` in cron.
"""
from datetime import datetime, time

from django.core.cache import cache
from django.db import transaction
from django.utils import formats, timezone, translation
from django.utils.translation import gettext_lazy as _

from .models import Shift

CHECK_EVERY = 300  # seconds between passes run from middleware


def last_midnight(now=None):
    """The most recent midnight in the organization's time zone."""
    tz = timezone.get_default_timezone()
    local = timezone.localtime(now or timezone.now(), tz)
    return timezone.make_aware(datetime.combine(local.date(), time.min), tz)


def _tell(shift):
    """An in-app notification so the person knows."""
    from base.models import Notification
    slot = shift.event_role_slot
    lang = getattr(getattr(shift.user, 'profile', None), 'language', '') or None
    with translation.override(lang or translation.get_language()):
        ended = formats.date_format(timezone.localtime(shift.end_time, timezone.get_default_timezone()), 'SHORT_DATETIME_FORMAT')
        text = str(_('You forgot to check out of %(role)s at %(event)s, so your shift was ended at its scheduled time (%(time)s).')) % {
            'role': slot.role.name, 'event': slot.event.title, 'time': ended,
        }
    Notification.objects.create(user=shift.user, message=text[:255])


def run(now=None, base_url=None):
    """Check out everyone still on an event shift that was due to end before the last
    midnight, at the shift's scheduled end. Returns how many were checked out."""
    cutoff = last_midnight(now)
    open_shifts = Shift.objects.filter(
        end_time__isnull=True, event_role_slot__isnull=False, event_role_slot__end_time__lte=cutoff,
    ).values_list('pk', flat=True)
    ended = 0
    for pk in list(open_shifts):
        with transaction.atomic():
            # Claim it: re-read under a lock so two workers can't both end it. Only the shift's own
            # row is locked: PostgreSQL refuses FOR UPDATE on the nullable joins of select_related
            shift = (Shift.objects.select_for_update(of=('self',)).filter(pk=pk, end_time__isnull=True)
                     .select_related('event_role_slot__event', 'event_role_slot__role', 'user').first())
            if not shift:
                continue
            # Someone checked in after the scheduled end gets an empty shift, not a negative one
            shift.end_time = max(shift.event_role_slot.end_time, shift.start_time)
            shift.save()
            _tell(shift)
        ended += 1
        if base_url:
            from events.reminders import send_shift_thanks
            try:
                send_shift_thanks(shift, base_url)
            except Exception as exc:
                print(f'[auto check-out] thank-you for shift {shift.pk} failed: {exc}')
    return ended


def run_if_idle(request):
    """Run the pass at most every CHECK_EVERY seconds (called by middleware)."""
    if cache.add('auto_check_out_check', True, CHECK_EVERY):
        try:
            run(base_url=request.build_absolute_uri('/'))
        except Exception as exc:  # never break a page over this
            print(f'[auto check-out] pass failed: {exc}')
