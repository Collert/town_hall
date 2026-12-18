from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import Count, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from base.email import notify
from base.models import Endorsement
from base.utils import photos_first, qr_svg, short_datetime, slot_when
from education.models import ExternalCertificate, TrainingModule, TrainingModuleCompletion, UserCertification
from jobs.models import RoleCertificateRequirement, RoleTrainingRequirement, Shift

from . import leadership, reliability
from .history import finished_shifts, worked_events
from .models import Event, EventCategory, EventFeedback, EventRoleSlot, EventSlotInvite

User = get_user_model()


def _visible_slots(event, user):
    """Public slots, plus invite-only slots the user is signed up or invited for."""
    slots = event.role_slots.select_related('role')
    if user.is_authenticated and user.is_staff:
        return slots
    if not user.is_authenticated:
        return slots.filter(is_public=True)
    return slots.filter(Q(is_public=True) | Q(signups=user) | Q(invites__user=user)).distinct()


def explore_events(request):
    events = Event.search_events(
        query=request.GET.get('q', ''),
        date_filter=request.GET.get('date'),
        category=request.GET.get('category'),
        user_lat=request.GET.get('lat'),
        user_lon=request.GET.get('lng'),
        distance=request.GET.get('distance'),
    )

    upcoming = Event.objects.filter(end_date__gte=timezone.now(), published=True)
    open_slots = EventRoleSlot.objects.filter(event__in=upcoming, is_public=True).annotate(n=Count('signups'))
    total_open_roles = sum(max(0, slot.required_qty - slot.n) for slot in open_slots)

    # Trending events based on cached view counts
    trending = sorted(upcoming, key=lambda e: cache.get(f'event_view_count_{e.pk}') or 0, reverse=True)[:2]

    return render(request, 'events/explore_events.html', {
        'events': events,
        'total_open_roles': total_open_roles,
        'categories': EventCategory.objects.all(),
        'trending_events': trending,
    })


def search_events(request):
    events = Event.search_events(
        query=request.GET.get('q', ''),
        date_filter=request.GET.get('date'),
        category=request.GET.get('category'),
        user_lat=request.GET.get('lat'),
        user_lon=request.GET.get('lng'),
        distance=request.GET.get('distance'),
    )
    return render(request, 'events/partials/events_grid.html', {'events': events})


def event_detail(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    if not event.published and not request.user.is_staff:
        raise Http404

    # Increment view count in cache
    cache_key = f'event_view_count_{event.pk}'
    try:
        cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=60 * 60 * 3)  # Cache for 3 hours

    user = request.user
    # Area lead shifts are assigned by coordinators, so they're not offered as roles.
    all_role_slots = list(_visible_slots(event, user).filter(role__system_key__isnull=True)
                          .select_related('area').order_by('start_time'))

    # One card per role; the first slot of each role stands in for the group.
    unique_role_slots = []
    seen_roles = {}
    for slot in all_role_slots:
        signed_up = slot.user_signed_up(user) if user.is_authenticated else False
        # Shifts that are over count as closed: no spots, nothing to select. Spots count
        # needed and extra places together; a slot closes once both are taken.
        spots = 0 if slot.has_ended else slot.overstaffing_slots_left()
        closed = slot.has_ended or slot.is_at_capacity()
        if slot.role_id not in seen_roles:
            seen_roles[slot.role_id] = slot
            slot.user_signed_up_any = signed_up
            slot.total_available_spots = spots
            slot.multiple_slots = False
            slot.all_fully_staffed = closed
            slot.all_ended = slot.has_ended
            slot.when = slot_when(slot.start_time, slot.end_time, event.start_date)
            unique_role_slots.append(slot)
        else:
            first_slot = seen_roles[slot.role_id]
            first_slot.user_signed_up_any = first_slot.user_signed_up_any or signed_up
            first_slot.total_available_spots += spots
            first_slot.multiple_slots = True
            first_slot.all_fully_staffed = first_slot.all_fully_staffed and closed
            first_slot.all_ended = first_slot.all_ended and slot.has_ended

    my_slots = list(
        event.role_slots.filter(signups=user).select_related('role', 'area', 'lead__profile')
        .prefetch_related('signups__profile').order_by('start_time')
    ) if user.is_authenticated else []

    # Volunteers signed up for a role can open its Bell Tower list ("Your tasks").
    if any(s.user_signed_up_any for s in unique_role_slots):
        from .belltower_sync import role_lists_for
        role_lists = role_lists_for(event)
        mine_by_role = {}
        for mine in my_slots:
            mine_by_role.setdefault(mine.role_id, mine)
        for slot in unique_role_slots:
            mine = mine_by_role.get(slot.role_id)
            task_list = role_lists.get((slot.role_id, mine.area_id)) if mine else None
            slot.task_list_id = task_list.pk if task_list else None

    completed_modules = set(
        TrainingModuleCompletion.objects.filter(user=user).values_list('training_module', flat=True)
    ) if user.is_authenticated else set()
    held_certificates = UserCertification.valid_certificate_ids(user)
    # Pending / rejected / expired submissions, so the modal can say where each one stands.
    certificate_status = {
        uc.certificate_id: uc.status
        for uc in UserCertification.objects.filter(user=user).annotate(n_files=Count('files'))
        if uc.verified or uc.rejected or uc.n_files
    } if user.is_authenticated else {}

    # Every shift the user holds, at any event, for the overlap check below.
    user_windows = list(EventRoleSlot.objects.filter(signups=user).values_list('start_time', 'end_time')) if user.is_authenticated else []
    for s in all_role_slots:
        s.user_signed_up_here = s.user_signed_up(user) if user.is_authenticated else False
        s.is_full = s.is_at_capacity()
        s.needs_met = s.is_fully_staffed()
        s.ended = s.has_ended
        s.conflict = not s.user_signed_up_here and any(s.start_time < end and s.end_time > start for start, end in user_windows)
        s.open_to_user = not (s.user_signed_up_here or s.ended or s.is_full or s.conflict)

    role_slots_data = {}
    for slot in all_role_slots:
        same_role = [s for s in all_role_slots if s.role_id == slot.role_id]
        # Preselect this slot if the user can take it, else the first one of the role they can.
        selected = slot if slot.open_to_user else next((s for s in same_role if s.open_to_user), None)
        timeslot_data = [{
            'id': s.pk,
            'start_time': s.start_time,
            'end_time': s.end_time,
            'when': slot_when(s.start_time, s.end_time, event.start_date),
            'available': s.overstaffing_slots_left(),
            'is_full': s.is_full,
            'needs_met': s.needs_met,
            'ended': s.ended,
            'is_selected': selected is not None and s.pk == selected.pk,
            'area': s.area.name if event.chain_of_command and s.area_id else '',
            'user_signed_up': s.user_signed_up_here,
            'conflict': s.conflict,
            'selectable': s.open_to_user,
        } for s in same_role]

        mandatory_module_ids = set(RoleTrainingRequirement.objects.filter(
            role=slot.role, mandatory=True,
        ).values_list('training_module_id', flat=True))

        training_data = []
        all_completed = True
        for mod in TrainingModule.objects.filter(roles=slot.role).distinct():
            is_completed = mod.id in completed_modules
            is_mandatory = mod.id in mandatory_module_ids
            if is_mandatory and not is_completed:
                all_completed = False
            training_data.append({
                'id': mod.pk,
                'title': mod.title,
                'completed': is_completed,
                'icon': mod.icon or 'school',
                'required': is_mandatory,
            })

        mandatory_cert_ids = set(RoleCertificateRequirement.objects.filter(
            role=slot.role, mandatory=True,
        ).values_list('certificate_id', flat=True))
        certificate_data = []
        for cert in ExternalCertificate.objects.filter(roles=slot.role).distinct():
            is_held = cert.pk in held_certificates
            is_mandatory = cert.pk in mandatory_cert_ids
            if is_mandatory and not is_held:
                all_completed = False
            certificate_data.append({
                'id': cert.pk,
                'title': cert.name,
                'issuer': cert.issuer,
                'completed': is_held,
                'status': certificate_status.get(cert.pk),
                'icon': cert.icon or 'workspace_premium',
                'required': is_mandatory,
            })

        role_slots_data[slot.pk] = {
            'role_names': slot.role.name,
            'role_icons': [slot.role.icon] if slot.role.icon else [],
            'role_desc': slot.role.description,
            'slots': timeslot_data,
            'training': training_data,
            'certificates': certificate_data,
            'all_completed': all_completed,
            'user_can_signup': user.is_authenticated and all_completed and selected is not None,
        }

    return render(request, 'events/event_detail.html', {
        'event': event,
        'role_slots': unique_role_slots,
        'role_slots_data': role_slots_data,
        'event_volunteers': photos_first(event.volunteers().select_related('profile')),
        'calendar_links': event.calendar_links(request.build_absolute_uri(reverse('opportunity_detail', args=[event.pk]))),
        'cancellable_slots': reliability.cancellable(my_slots, user) if user.is_authenticated else [],
        **_chain_context(event, user, my_slots),
    })


def _chain_context(event, user, my_slots):
    """Sidebar cards for the chain of command: the coordinators (with area leads when the
    event has areas), the volunteer's team for each of their shifts, and the leads they
    should contact first."""
    teams = []
    lead_slots_by_area = {}
    if event.chain_of_command:
        for area in event.areas.all():
            lead_slots_by_area[area.pk] = [s for s in area.lead_slots().select_related('area') if s.person]
    for slot in my_slots:
        if slot.is_area_lead:  # leading an area: their team is the area's shift leads
            teams.append({'slot': slot, 'leads_area': True, 'shift_leads': leadership.area_team(slot)})
            continue
        area_leads = leadership.area_leads_for_slot(slot, lead_slots_by_area.get(slot.area_id, []))
        lead = slot.lead if leadership.has_lead_position(slot, event) else None
        teammates = sorted((p for p in slot.signups.all() if p.pk != user.pk),
                           key=lambda p: (p.pk != slot.lead_id, (p.get_full_name() or p.username).lower()))
        teams.append({
            'slot': slot, 'lead': lead, 'i_lead': lead is not None and lead.pk == user.pk,
            'teammates': teammates, 'area_leads': [l for l in area_leads if l.person.pk != user.pk],
        })

    my_leads = leadership.my_area_leads(event, user)
    my_lead_ids = {lead.person.pk for lead in my_leads}
    coordinators = [{'user': c, 'general': True} for c in event.coordinators.select_related('profile')]
    if event.chain_of_command:
        for area in event.areas.all():
            for lead_slot in lead_slots_by_area.get(area.pk, []):
                coordinators.append({'user': lead_slot.person, 'area': area, 'lead': lead_slot})
    for entry in coordinators:
        entry['mine'] = entry['user'].pk in my_lead_ids
        # Contacting someone above your own lead asks whether to go to your lead first.
        entry['redirect'] = bool(my_leads) and not entry['mine'] and entry['user'].pk != user.pk
    return {
        'coordinators': coordinators,
        'teams': teams,
        'my_leads': my_leads,
    }


def _confirm_signup(request, slot):
    event = slot.event
    link = request.build_absolute_uri(reverse('opportunity_detail', args=[event.pk]))
    date = short_datetime(slot.start_time)
    location = event.full_location + (f' ({event.report_to_location})' if event.report_to_location else '')
    notify('signup_confirmed', request.user, {
        'event': event.title, 'role': slot.role.name, 'date': date, 'location': location, 'link': link,
    })


@login_required
@require_POST
def role_slot_signup(request, slot_id):
    # The time-slot picker posts the chosen slot as `slot_id`; it must be the same role at the same event.
    url_slot = get_object_or_404(EventRoleSlot, pk=slot_id)
    chosen = request.POST.get('slot_id')
    slot = url_slot
    if chosen and chosen.isdigit() and int(chosen) != url_slot.pk:
        slot = get_object_or_404(EventRoleSlot, pk=chosen, event=url_slot.event, role=url_slot.role)
    event_id = slot.event_id

    invite = EventSlotInvite.objects.filter(event_role_slot=slot, user=request.user, accepted=False).first()
    if not slot.is_public and not invite and not request.user.is_staff:
        messages.error(request, _('This time slot is invite-only.'))
        return redirect('opportunity_detail', event_id=event_id)

    if slot.has_ended:
        messages.error(request, _('This shift has already ended.'))
        return redirect('opportunity_detail', event_id=event_id)

    if not slot.role.has_user_completed_required_training(request.user):
        messages.error(request, _("You haven't completed the required training modules for %(role)s.") % {'role': slot.role.name})
        return redirect('opportunity_detail', event_id=event_id)

    if not slot.role.has_user_required_certificates(request.user):
        messages.error(request, _("You don't have the verified certificates %(role)s requires yet.") % {'role': slot.role.name})
        return redirect('opportunity_detail', event_id=event_id)

    if slot.is_at_capacity():
        messages.error(request, _('Sorry, this slot just filled up!'))
        return redirect('opportunity_detail', event_id=event_id)

    if slot.user_has_conflict(request.user):
        messages.error(request, _('You have other commitments that conflict with this slot.'))
        return redirect('opportunity_detail', event_id=event_id)

    as_backup = slot.is_fully_staffed()
    slot.add_signup(request.user)
    if invite:
        invite.accepted = True
        invite.save(update_fields=['accepted'])
    _confirm_signup(request, slot)
    if as_backup:
        messages.success(request, _("You're signed up for %(role)s at %(event)s as extra help. Thanks for backing up the team!") % {
            'role': slot.role.name, 'event': slot.event.title})
    else:
        messages.success(request, _('Successfully signed up for %(role)s at %(event)s!') % {
            'role': slot.role.name, 'event': slot.event.title})
    return redirect('opportunity_detail', event_id=event_id)


@login_required
@require_POST
def cancel_signup(request, event_id):
    """A volunteer takes themselves off one of their shifts at this event (the dialog
    posts its ``slot_id``). Less than 24 hours ahead it counts against their reliability."""
    slot_id = request.POST.get('slot_id', '')
    slot = get_object_or_404(EventRoleSlot.objects.select_related('event', 'role'),
                             pk=slot_id if slot_id.isdigit() else 0, event_id=event_id)
    if not slot.user_signed_up(request.user):
        messages.error(request, _("You aren't signed up for that shift."))
    elif not reliability.cancellable([slot], request.user):
        if slot.is_area_lead:
            messages.error(request, _('Area lead shifts are assigned by the coordinators. Ask them to take you off.'))
        else:
            messages.error(request, _("That shift has already started or ended, so it can't be cancelled."))
    elif reliability.cancel_signup(slot, request.user).late:
        messages.warning(request, _('You cancelled your %(role)s shift. It started less than 24 hours from now, so it counts against your reliability score.') % {
            'role': slot.role.name})
    else:
        messages.success(request, _('You cancelled your %(role)s shift. Your spot is open for someone else.') % {
            'role': slot.role.name})
    return redirect('opportunity_detail', event_id=event_id)


def respond_to_invite(request, token):
    invite = get_object_or_404(EventSlotInvite.objects.select_related('event_role_slot__event', 'event_role_slot__role'), token=token)
    slot = invite.event_role_slot

    if not request.user.is_authenticated:
        messages.info(request, _('Log in to respond to your invitation.'))
        return redirect(f"{reverse('login')}?next={request.path}")
    if invite.user_id and invite.user_id != request.user.pk:
        raise Http404

    if request.method == 'POST':
        if request.POST.get('response') == 'decline':
            from switchboard.events import invite_declined
            invite_declined(invite)  # tells connected Switchboards; the row is about to go
            invite.delete()
            messages.info(request, _('Invitation declined. Thanks for letting us know.'))
            return redirect('explore_opportunities')
        if slot.user_signed_up(request.user):
            messages.info(request, _("You're already signed up for this slot."))
        elif slot.has_ended:
            messages.error(request, _('This shift has already ended.'))
        elif not slot.role.has_user_completed_required_training(request.user):
            messages.error(request, _('Finish the required training first, then accept the invitation.'))
            return redirect('respond_to_invite', token=token)
        elif not slot.role.has_user_required_certificates(request.user):
            messages.error(request, _('Get the required certificates verified first, then accept the invitation.'))
            return redirect('respond_to_invite', token=token)
        elif slot.overstaffing_slots_left() <= 0:
            messages.error(request, _('Sorry, this slot is already full.'))
        elif slot.user_has_conflict(request.user):
            messages.error(request, _('You have other commitments that conflict with this slot.'))
            return redirect('respond_to_invite', token=token)
        else:
            slot.add_signup(request.user)
            _confirm_signup(request, slot)
            messages.success(request, _("You're on the team! See you at %(event)s.") % {'event': slot.event.title})
        invite.accepted = True
        invite.save(update_fields=['accepted'])
        return redirect('opportunity_detail', event_id=slot.event_id)

    required = RoleTrainingRequirement.objects.filter(role=slot.role, mandatory=True).select_related('training_module')
    completed = set(TrainingModuleCompletion.objects.filter(user=request.user).values_list('training_module_id', flat=True))
    required_certs = RoleCertificateRequirement.objects.filter(role=slot.role, mandatory=True).select_related('certificate')
    held = UserCertification.valid_certificate_ids(request.user)
    modules_ok = all(r.training_module_id in completed for r in required)
    certificates_ok = all(r.certificate_id in held for r in required_certs)
    return render(request, 'events/respond_to_invite.html', {
        'invite': invite,
        'slot': slot,
        'event': slot.event,
        'training': [{'module': r.training_module, 'done': r.training_module_id in completed} for r in required],
        'modules_ok': modules_ok,
        'certificates_ok': certificates_ok,
        'training_ok': modules_ok and certificates_ok,
        'certificates': [{'certificate': r.certificate, 'done': r.certificate_id in held} for r in required_certs],
        'conflict': slot.user_has_conflict(request.user) and not slot.user_signed_up(request.user),
    })


def download_ics(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    response = HttpResponse(event.generate_ics(), content_type='text/calendar; charset=utf-8')
    # Served inline, iPhones and Macs open the "Add event" sheet in Calendar instead of saving
    # a file; ?download=1 saves it for other calendar apps.
    disposition = 'attachment' if request.GET.get('download') else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="event-{event.pk}.ics"'
    return response


@login_required
def my_events(request):
    now = timezone.now()
    user = request.user

    # Upcoming: slots the user signed up for where the event hasn't ended yet
    upcoming_slots = (
        EventRoleSlot.objects
        .filter(signups=user, event__end_date__gte=now)
        .select_related('event__venue', 'role')
        .order_by('event__start_date', 'start_time')
    )

    # Group upcoming slots by event, keeping earliest slot per event for display
    upcoming_events_map = {}
    for slot in upcoming_slots:
        eid = slot.event.pk
        if eid not in upcoming_events_map:
            slot.event.is_today = timezone.localdate(slot.event.start_date) <= timezone.localdate() <= timezone.localdate(slot.event.end_date)
            upcoming_events_map[eid] = {'event': slot.event, 'slot': slot}

    upcoming_events = list(upcoming_events_map.values())
    today_shifts_count = sum(1 for item in upcoming_events if item['event'].is_today)

    profile = getattr(user, 'profile', None)
    return render(request, 'events/my_events.html', {
        'upcoming_events': upcoming_events,
        # One row per event, listed as soon as the volunteer clocks out of their first shift there
        'past_events': worked_events(finished_shifts(user)),
        'today_shifts_count': today_shifts_count,
        'total_available': Event.objects.filter(end_date__gte=now, published=True).count(),
        'upcoming_count': len(upcoming_events),
        'impact_points': profile.impact_points if profile else 0,
        'pending_invites': EventSlotInvite.objects.filter(
            user=user, accepted=False, event_role_slot__event__end_date__gte=now,
        ).select_related('event_role_slot__event', 'event_role_slot__role'),
        'now': now,
    })


# ---------------------------------------------------------------------------
# After the event: thank-you report, certificate and shareable card
# ---------------------------------------------------------------------------

def _participation(event, user):
    """A volunteer's slots and shifts at an event, or None if they weren't part of it."""
    slots = list(event.role_slots.filter(signups=user).select_related('role'))
    worked = worked_events(finished_shifts(user, event_role_slot__event=event))
    if not slots and not worked:
        return None
    if worked:
        worked = worked[0]
        return {
            'slots': slots,
            'worked': worked['slots'],
            'hours': round(worked['hours'], 1),
            'points': worked['points'],
            'roles': worked['roles'],
            'verified': True,
        }
    roles = []
    for slot in slots:
        if slot.role not in roles:
            roles.append(slot.role)
    return {
        'slots': slots,
        'worked': [],
        'hours': round(sum((s.end_time - s.start_time).total_seconds() / 3600 for s in slots), 1),
        'points': 0,
        'roles': roles,
        'verified': False,
    }


def _event_totals(event):
    shifts = list(Shift.objects.filter(event_role_slot__event=event, end_time__isnull=False))
    return {
        'hours': round(sum(s.duration() for s in shifts)),
        'volunteers': len({s.user_id for s in shifts}) or event.volunteers().count(),
    }


@login_required
def event_thank_you(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    participation = _participation(event, request.user)
    if not participation:
        messages.info(request, _("You weren't signed up for %(event)s.") % {'event': event.title})
        return redirect('my_events')

    feedback = EventFeedback.objects.filter(event=event, user=request.user).first()
    if request.method == 'POST':
        rating = request.POST.get('rating', '')
        if not (rating.isdigit() and 1 <= int(rating) <= 5):
            messages.error(request, _('Please choose a rating from 1 to 5 stars.'))
        else:
            EventFeedback.objects.update_or_create(event=event, user=request.user, defaults={
                'rating': int(rating),
                'enjoyed': request.POST.get('enjoyed', '').strip(),
                'suggestions': request.POST.get('suggestions', '').strip(),
            })
            messages.success(request, _('Thanks for sharing your experience!'))
        return redirect('event_thank_you', event_id=event.pk)

    teammates = list(event.volunteers().exclude(pk=request.user.pk).select_related('profile').prefetch_related('profile__skills')[:6])
    endorsed = set(Endorsement.objects.filter(endorser=request.user, endorsed__in=teammates).values_list('endorsed_id', 'skills'))
    role_by_user = {}
    for slot in event.role_slots.select_related('role').prefetch_related('signups'):
        for volunteer in slot.signups.all():
            role_by_user.setdefault(volunteer.pk, slot.role.name)
    from education.models import Skill
    fallback_skills = list(Skill.objects.annotate(n=Count('endorsements')).order_by('-n', 'name')[:2])
    teammate_cards = []
    for teammate in teammates:
        skills = list(teammate.profile.skills.all()[:2]) or fallback_skills
        teammate_cards.append({
            'user': teammate,
            'role': role_by_user.get(teammate.pk, ''),
            'skills': [{'skill': s, 'endorsed': (teammate.pk, s.pk) in endorsed} for s in skills],
        })

    return render(request, 'events/event_thank_you.html', {
        'event': event,
        'me': participation,
        'connections': max(0, event.volunteers().count() - 1),
        'teammates': teammate_cards,
        'feedback': feedback,
        'totals': _event_totals(event),
        'coordinator': event.coordinators.first(),
    })


def event_certificate(request, event_id, username):
    event = get_object_or_404(Event, pk=event_id)
    volunteer = get_object_or_404(User, username=username, is_active=True)
    participation = _participation(event, volunteer)
    # Available once the event is over, or as soon as the volunteer's own shift is done
    if not participation or not (event.is_past or participation['verified']):
        raise Http404
    url = request.build_absolute_uri(reverse('event_certificate', args=[event.pk, volunteer.username]))
    endorsement = Endorsement.objects.filter(endorsed=volunteer, event=event).exclude(text='').first()
    return render(request, 'events/event_certificate.html', {
        'event': event,
        'volunteer': volunteer,
        'me': participation,
        'summary': endorsement.text if endorsement else event.post_event_statement,
        'supervisor': event.coordinators.first(),
        'certificate_id': f'VI-{event.start_date:%Y}-{event.pk:03d}{volunteer.pk:04d}',
        'qr_svg': qr_svg(url),
        'is_owner': request.user == volunteer,
    })


def event_impact_card(request, event_id):
    event = get_object_or_404(Event, pk=event_id, published=True)
    totals = _event_totals(event)
    scheduled = sum(
        (slot.end_time - slot.start_time).total_seconds() / 3600 * slot.signups.count()
        for slot in event.role_slots.all()
    )
    return render(request, 'events/event_impact_card.html', {
        'event': event,
        'totals': totals,
        'efficiency': min(100, round(totals['hours'] / scheduled * 100)) if scheduled else None,
        'share_url': request.build_absolute_uri(),
    })
