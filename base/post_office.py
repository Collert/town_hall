"""Letting Post Office (Hamlet's messaging app) connect to Town Hall.

The contract is section 0 of Post Office's INTEGRATION.md:
1. ``GET /.well-known/post-office`` tells Post Office our name and the two addresses below.
2. Post Office sends an owner's browser to ``/post-office/authorize`` (callback, state, name,
   post_office). Staff who may change organization settings approve; we redirect to
   ``callback?code=…&state=…`` (or ``?error=access_denied``), keeping only a hash of the code.
3. Post Office POSTs the code with a fresh building key to ``/post-office/v1/token``, server to
   server. We claim the code once, check ``api_url`` is on the approved host, and store the key
   encrypted. A new connection replaces the old one.

Connecting can also start here (§0d): Console > Organization > Backend sends the browser to
Post Office's ``/settings/buildings/connect/`` with our address (``connect_url``).

Sending (§1, §2): ``send()`` posts one message to ``<api_url>messages`` with the template
``town_hall.<trigger>`` and ``"list": USERS_LIST``. The templates are the email seeds rendered for
Post Office (``email_templates.render_post_office``; staff-written messages as plain text blocks,
``render_post_office_plain``), registered with ``PUT <api_url>templates`` before sending whenever
their hash (kept in the cache) changes, on "Update templates in Post Office", and again when Post
Office answers ``unknown_template``. Password resets and Django's own mail ("system") are
``essential``: they're sent even to people who turned Town Hall's emails off.

People (§3): everyone with an active account and an email is on the app list ``USERS_LIST``
(``user_<pk>``, email, first name, language), kept in step from signals in base/models.py and
synced in full right after connecting (``after_connect``) and from the Backend card.

Newsletters (§2b, §5): "New event published" is a campaign (``announce_event``) to the campaign
lists picked on the Backend card (``SiteSettings.post_office_announcement_lists``), each language
written out in Town Hall; the footer newsletter form signs visitors up to the same lists
(``subscribe``), and the account page links to the person's preferences page (``preferences_link``).
"""
import hashlib
import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import timedelta
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

from django.conf import settings
from django.core.cache import cache
from django.utils import translation

from django.contrib.auth.views import redirect_to_login
from django.db import transaction
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _, gettext_lazy as _l
from django.views.decorators.csrf import csrf_exempt

from . import crypto
from .models import PostOfficeCode, PostOfficeConnection, SiteSettings

logger = logging.getLogger(__name__)

KIND = 'town_hall'
CODE_TTL = timedelta(minutes=10)
TIMEOUT = 15
TEMPLATE_PREFIX = 'town_hall.'
TEMPLATES_HASH_KEY = 'post_office_templates_hash'
USERS_LIST = 'town-hall-users'
LIST_READY_KEY = 'post_office_users_list'
SYNC_ERROR_KEY = 'post_office_sync_error'
SYNC_TASK_KEY = 'post_office_sync_task'
# Sent even to people who turned Town Hall's emails off: they need them to use their account.
ESSENTIAL = ('password_reset', 'system')


class PostOfficeError(Exception):
    """A failed call to Post Office. ``status`` is the HTTP status (None when unreachable) and
    ``code`` Post Office's error code, when it sent one."""

    def __init__(self, message, status=None, code=''):
        super().__init__(message)
        self.status, self.code = status, code


def digest(value):
    return hashlib.sha256((value or '').encode()).hexdigest()


def can_approve(user):
    """Who may connect Post Office: the people who can change organization settings
    (the console's Organization pages are open to active staff, console.decorators.staff_required)."""
    return user.is_authenticated and user.is_active and user.is_staff


def connection():
    return PostOfficeConnection.objects.select_related('connected_by').first()


def credentials():
    """``{'api_url', 'api_key', 'name'}`` for calling Post Office's API, or None when not connected
    (or the key can't be read any more because SECRET_KEY changed)."""
    conn = connection()
    if not conn:
        return None
    key = conn.api_key
    if not key:
        return None
    return {'api_url': conn.api_url, 'api_key': key, 'name': conn.name}


def is_connected():
    return credentials() is not None


def disconnect():
    """Forget the connection. Returns whether there was one."""
    deleted, _rows = PostOfficeConnection.objects.all().delete()
    cache.delete_many([TEMPLATES_HASH_KEY, LIST_READY_KEY, SYNC_ERROR_KEY])
    return bool(deleted)


def normalize_address(address):
    """Post Office's address as typed ("post.example.org", "https://post.example.org/")
    as an http(s) origin plus path, no trailing slash. Raises ValueError when it isn't one."""
    address = (address or '').strip()
    if address and '://' not in address:
        address = 'https://' + address
    if not _web_host(address):
        raise ValueError(_('Type Post Office\'s address, e.g. https://post.example.org'))
    parts = urlsplit(address)
    return f'{parts.scheme}://{parts.netloc}{parts.path}'.rstrip('/')


def connect_url(address, site_address, return_to):
    """Where to send the browser to start connecting from Town Hall (INTEGRATION.md §0d)."""
    return f'{normalize_address(address)}/settings/buildings/connect/?' + urlencode(
        {'address': site_address, 'return_to': return_to})


def _web_host(url):
    """The lowercased host of an http(s) address, or '' when it isn't one."""
    try:
        parts = urlsplit(url or '')
    except ValueError:
        return ''
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return ''
    return parts.hostname.lower()


def _org_name():
    return SiteSettings.get_settings().company_name


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def discovery(request):
    response = JsonResponse({
        'name': _org_name(),
        'kind': KIND,
        'authorize_url': reverse('post_office_authorize'),
        'token_url': reverse('post_office_token'),
    })
    response['Cache-Control'] = 'no-store'
    return response


# ---------------------------------------------------------------------------
# Approval screen
# ---------------------------------------------------------------------------

def _redirect_with(url, **params):
    """``url`` with ``params`` added to its query string."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True) + [(k, v) for k, v in params.items()]
    return HttpResponseRedirect(urlunsplit(parts._replace(query=urlencode(query))))


def authorize(request):
    params = request.POST if request.method == 'POST' else request.GET
    callback = params.get('callback', '')
    callback_host = _web_host(callback)
    if not callback_host:
        # Never redirect to an address we can't read.
        return render(request, 'base/post_office_authorize.html', {
            'error': _('This connection link is invalid or out of date. Start connecting again from Post Office.'),
        }, status=400)
    state = params.get('state', '')

    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())

    allowed = can_approve(request.user)
    if request.method == 'POST':
        if request.POST.get('decision') != 'approve':
            return _redirect_with(callback, error='access_denied', state=state)
        if not allowed:
            return render(request, 'base/post_office_authorize.html', {
                'error': _('Only staff who can change organization settings can connect Post Office.'),
            }, status=403)
        code = f'thpo_{secrets.token_urlsafe(32)}'
        now = timezone.now()
        PostOfficeCode.objects.filter(expires_at__lt=now - timedelta(days=1)).delete()
        PostOfficeCode.objects.create(
            code_hash=digest(code), callback_host=callback_host, approved_by=request.user,
            expires_at=now + CODE_TTL,
        )
        return _redirect_with(callback, code=code, state=state)

    return render(request, 'base/post_office_authorize.html', {
        'allowed': allowed,
        'org_name': params.get('name', '')[:200] or callback_host,
        'callback_host': urlsplit(callback).netloc,
        'post_office': params.get('post_office', '')[:500],
        'fields': {k: params.get(k, '') for k in ('callback', 'state', 'name', 'post_office')},
    })


# ---------------------------------------------------------------------------
# Receiving the key
# ---------------------------------------------------------------------------

def _error(code, message, status=400):
    response = JsonResponse({'error': {'code': code, 'message': message}}, status=status)
    response['Cache-Control'] = 'no-store'
    return response


@csrf_exempt
def token(request):
    if request.method != 'POST':
        return _error('invalid_request', 'Use POST.', 405)
    try:
        body = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return _error('invalid_request', 'The body must be JSON.')
    if not isinstance(body, dict):
        return _error('invalid_request', 'The body must be a JSON object.')
    fields = {k: body.get(k) for k in ('code', 'api_key', 'api_url', 'name', 'post_office')}
    for key in ('code', 'api_key', 'api_url'):
        if not isinstance(fields[key], str) or not fields[key].strip():
            return _error('invalid_request', f'"{key}" is required.')
    for key in ('name', 'post_office'):
        if fields[key] is not None and not isinstance(fields[key], str):
            return _error('invalid_request', f'"{key}" must be a string.')
    api_url = fields['api_url'].strip()
    api_host = _web_host(api_url)
    if not api_host or len(api_url) > 500:
        return _error('invalid_request', '"api_url" must be an http(s) address.')
    post_office = (fields['post_office'] or '').strip().rstrip('/')
    if not _web_host(post_office) or len(post_office) > 500:
        parts = urlsplit(api_url)
        post_office = f'{parts.scheme}://{parts.netloc}'

    now = timezone.now()
    with transaction.atomic():
        # Claim the code once: unused, unexpired, and approved for the host api_url is on.
        code = PostOfficeCode.objects.filter(
            code_hash=digest(fields['code']), used_at__isnull=True, expires_at__gt=now, callback_host=api_host,
        ).first()
        claimed = code and PostOfficeCode.objects.filter(pk=code.pk, used_at__isnull=True).update(used_at=now)
        if not claimed:
            return _error('invalid_code', 'The code is wrong, used or expired, or api_url is not on the approved host.')
        PostOfficeConnection.objects.all().delete()
        PostOfficeConnection.objects.create(
            name=(fields['name'] or '').strip()[:200], post_office_url=post_office, api_url=api_url,
            api_key_encrypted=crypto.encrypt(fields['api_key'].strip()), connected_by=code.approved_by,
        )
        cache.delete_many([TEMPLATES_HASH_KEY, LIST_READY_KEY, SYNC_ERROR_KEY])
        run_in_background(_l('Setting up Post Office'), after_connect)
    logger.info('Connected to Post Office at %s', post_office)
    return JsonResponse({'name': _org_name(), 'kind': KIND})


# ---------------------------------------------------------------------------
# Calling Post Office's API (templates, messages)
# ---------------------------------------------------------------------------

THROTTLE_RETRIES = 3  # Post Office allows 60 requests a second per key; past that it answers 429


def _http(method, url, key, payload=None):
    """JSON in, JSON out. Raises PostOfficeError with Post Office's error code. A 429 (``throttled``)
    waits a second and tries again, as the contract asks, a few times before giving up."""
    for attempt in range(THROTTLE_RETRIES + 1):
        try:
            return _http_once(method, url, key, payload)
        except PostOfficeError as exc:
            if exc.status != 429 or attempt == THROTTLE_RETRIES:
                raise
            time.sleep(1)


def _http_once(method, url, key, payload=None):
    data = json.dumps(payload, default=str).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        'Accept': 'application/json', 'Content-Type': 'application/json',
        'Authorization': f'Bearer {key}', 'User-Agent': 'TownHall',
    })
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        code, message = '', exc.read().decode(errors='replace')[:300]
        try:
            error = json.loads(message).get('error') or {}
            code, message = error.get('code', ''), error.get('message', message)
        except (ValueError, AttributeError):
            pass
        raise PostOfficeError(f'Post Office returned {exc.code}: {message}'[:300], exc.code, code) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise PostOfficeError(f'Post Office unreachable at {urlsplit(url).netloc}: {getattr(exc, "reason", exc)}') from exc
    try:
        return json.loads(body) if body else {}
    except ValueError:
        return {}


def _endpoint(creds, path):
    return creds['api_url'].rstrip('/') + '/' + path


def _require():
    creds = credentials()
    if creds is None:
        raise PostOfficeError('Post Office is not connected.')
    return creds


# What each data field is called in Post Office's editor, and a realistic sample for its preview.
FIELD_LABELS = {
    'name': (_l('first name'), 'Olena'),
    'org': (_l('organization name'), None),
    'link': (_l('main link'), 'https://volunteer.example.org/en/opportunities/12/'),
    'id_code': (_l('kiosk ID'), '482913'),
    'missing': (_l('what the profile lacks'), 'a profile photo, your skills'),
    'points': (_l('impact points'), '25'),
    'subject': (_l('subject'), 'Invitation: Greeter at the Community Food Drive'),
    'event': (_l('event'), 'Community Food Drive'),
    'role': (_l('role'), 'Greeter'),
    'date': (_l('date and time'), 'Saturday, June 13, 9:00 AM'),
    'location': (_l('location'), 'Parish Hall, 123 Main Street (side door)'),
    'message': (_l('message from staff'), 'Please bring a reusable bag and wear closed shoes.'),
    'from_name': (_l('endorsed by'), 'Andriy K.'),
    'skills': (_l('endorsed skills'), 'First aid, Cooking'),
    'hours': (_l('hours worked'), '3.5'),
    'feedback_link': (_l('feedback link'), 'https://volunteer.example.org/en/opportunities/12/thank-you/#feedback'),
    'module': (_l('training module'), 'Food safety basics'),
    'certificate': (_l('certificate'), 'FoodSafe Level 1'),
    'notes': (_l("reviewer's notes"), 'The scan is blurry; please upload a clearer copy.'),
    'body': (_l('message'), 'This is a test email from Town Hall.'),
    'description': (_l('event description'), 'Help us sort and pack donations for families in our neighbourhood.'),
}
# HTML copies of staff-written text: Post Office's templates print the plain text instead.
HTML_FIELDS = ('message_html', 'html')


def _variables(site, fields):
    with translation.override(settings.LANGUAGE_CODE):
        variables = {}
        for field in fields:
            label, sample = FIELD_LABELS[field]
            variables[field] = {'label': str(label), 'sample': site.company_name if field == 'org' else sample}
    return variables


def definitions():
    """Every template for PUT /templates, with email content in every enabled language: an app
    message per email trigger, plus "New event published" as a campaign template (``kind``
    campaign), the starting look staff see in Post Office."""
    from . import email_templates, triggers

    site = SiteSettings.get_settings()
    brand = email_templates.brand_values(site)
    languages = email_templates.languages()
    result = []
    for trigger in triggers.TRIGGERS:
        with translation.override(settings.LANGUAGE_CODE):
            name, fires = str(trigger.label), str(trigger.description)
        definition = {'key': TEMPLATE_PREFIX + trigger.key, 'name': name, 'fires': fires}
        if trigger.campaign:
            definition['kind'] = 'campaign'
            definition['variables'] = _variables(site, ('org',) + email_templates.EVENT_FIELDS)
            render = lambda lang: email_templates.render_event_post_office(lang, brand)  # noqa: E731
        else:
            fields = [f for f in dict.fromkeys(triggers.COMMON_FIELDS + tuple(trigger.fields)) if f not in HTML_FIELDS]
            definition['variables'] = _variables(site, fields)
            if trigger.key in email_templates.PLAIN_TRIGGERS:
                render = lambda lang, t=trigger: email_templates.render_post_office_plain(t, lang)  # noqa: E731
            else:
                render = lambda lang, t=trigger: email_templates.render_post_office(t, lang, brand)  # noqa: E731
            if trigger.key in ESSENTIAL:
                definition['essential'] = True
        definition['content'] = {lang: {'email': render(lang)} for lang in languages}
        if trigger.campaign:  # a short form for people's phones (the Notifications channel) and Telegram
            for lang in languages:
                with translation.override(lang):
                    definition['content'][lang]['notification'] = {
                        'text': str(_('*{event}*: {date}, {location}')), 'button_label': str(_('See the event')),
                        'button_url': '{link}'}
        result.append(definition)
    return result


def _definitions_hash(creds, defs):
    return hashlib.sha256(json.dumps([creds['api_url'], defs], sort_keys=True).encode()).hexdigest()


def register_templates(creds=None, defs=None):
    """PUT every template definition to Post Office. Returns its summary ({created, updated, kept})."""
    creds = creds or _require()
    defs = defs if defs is not None else definitions()
    summary = _http('PUT', _endpoint(creds, 'templates'), creds['api_key'], {'templates': defs})
    cache.set(TEMPLATES_HASH_KEY, _definitions_hash(creds, defs), timeout=None)
    return summary


def ensure_templates(creds=None):
    """Register the templates when they changed since the last time (a deploy, new languages,
    a new identity) or were never registered from this cache."""
    creds = creds or _require()
    defs = definitions()
    if cache.get(TEMPLATES_HASH_KEY) != _definitions_hash(creds, defs):
        register_templates(creds, defs)


def recipient(email, user=None, language=None):
    """The ``to`` of a message: the account's id, email, first name and language."""
    from django.contrib.auth.models import User

    user = user or User.objects.filter(email__iexact=email).select_related('profile').first()
    to = {'email': email}
    if user is not None:
        to['external_id'] = f'user_{user.pk}'
        if user.first_name:
            to['first_name'] = user.first_name
        profile = getattr(user, 'profile', None)
        language = language or (profile and profile.language)
    if language:
        to['language'] = language
    return to


def send(trigger, to, data):
    """Send one app message through Post Office to the users list. Returns its answer ({id, channels})."""
    creds = _require()
    ensure_templates(creds)
    ensure_users_list(creds)
    data = {k: v for k, v in data.items() if k not in HTML_FIELDS}  # Post Office prints the plain text
    payload = {'template': TEMPLATE_PREFIX + trigger, 'to': to, 'data': data, 'list': USERS_LIST,
               'idempotency_key': uuid.uuid4().hex}
    url = _endpoint(creds, 'messages')
    try:
        return _http('POST', url, creds['api_key'], payload)
    except PostOfficeError as exc:
        if exc.code == 'unknown_template' and exc.status in (404, 422):
            register_templates(creds)  # deleted in Post Office, or the cache was wrong
        elif exc.code == 'unknown_list':
            ensure_users_list(creds, force=True)
        else:
            raise
    return _http('POST', url, creds['api_key'], payload)  # once more, with the same key


# ---------------------------------------------------------------------------
# The users list (§3): everyone with an account
# ---------------------------------------------------------------------------

def ensure_users_list(creds=None, force=False):
    """Create (or rename) the app list everyone with an account is on. Safe to repeat; done
    once per connection unless ``force``."""
    from . import email_templates

    creds = creds or _require()
    if not force and cache.get(LIST_READY_KEY) == creds['api_url']:
        return
    org = _org_name()
    name = {}
    for lang in email_templates.languages():
        with translation.override(lang):
            name[lang] = _('%(org)s users') % {'org': org}
    _http('PUT', _endpoint(creds, f'lists/{USERS_LIST}'), creds['api_key'], {'name': name, 'kind': 'app'})
    cache.set(LIST_READY_KEY, creds['api_url'], timeout=None)


def external_id(user_or_pk):
    return f'user_{getattr(user_or_pk, "pk", user_or_pk)}'


def member(user):
    """What Post Office keeps about a person on the users list."""
    body = {'email': user.email}
    if user.first_name:
        body['first_name'] = user.first_name
    profile = getattr(user, 'profile', None)
    if profile is not None and profile.language:
        body['language'] = profile.language
    return body


def remove_member(user_pk, creds=None):
    creds = creds or _require()
    try:
        _http('DELETE', _endpoint(creds, f'lists/{USERS_LIST}/members/{external_id(user_pk)}'), creds['api_key'])
    except PostOfficeError as exc:
        if exc.status != 404:  # never on the list, or Post Office doesn't know them
            raise


def sync_user(user, creds=None):
    """Put ``user`` on the users list, or take them off when they have no email or the account
    is deactivated."""
    creds = creds or _require()
    if not user.email or not user.is_active:
        remove_member(user.pk, creds)
        return
    ensure_users_list(creds)
    # New events go to this list as updates to everyone on it (Town Hall has nothing to promote), so there is no
    # separate yes to news: someone who wants none unticks Town Hall on Post Office's preferences page.
    _http('PUT', _endpoint(creds, f'lists/{USERS_LIST}/members/{external_id(user)}'), creds['api_key'], member(user))
    sync_push(user.pk, creds)


def sync_all(creds=None):
    """Sync every active user with an email. Returns (synced, failed, first error)."""
    from django.contrib.auth.models import User

    creds = creds or _require()
    ensure_users_list(creds, force=True)
    synced, failed, first_error = 0, 0, None
    for user in User.objects.filter(is_active=True).exclude(email='').select_related('profile'):
        try:
            sync_user(user, creds)
            synced += 1
        except PostOfficeError as exc:
            failed += 1
            first_error = first_error or exc
            if exc.status in (None, 401, 403):  # unreachable or refused: the rest will fail too
                break
    if first_error:
        raise PostOfficeError(f'{synced} synced, {failed} failed: {first_error}', first_error.status, first_error.code)
    return f'{synced} people synced'


def after_connect():
    """Everything Post Office needs right after connecting: the users list, the templates and
    every person with an account."""
    creds = _require()
    register_templates(creds)
    register_push(creds)
    return sync_all(creds)


def run_in_background(label, job, *args):
    """Run ``job`` after the current transaction commits, in a thread, so Post Office being slow
    or down never holds up a request. While it runs ``current_task()`` names it; a failure is
    logged and kept for ``last_error()`` (shown on the Backend card)."""
    def run():
        from django.db import connection as db_connection

        cache.set(SYNC_TASK_KEY, str(label), 15 * 60)
        try:
            result = job(*args)
            cache.delete(SYNC_ERROR_KEY)
            logger.info('Post Office: %s: %s', label, result)
        except PostOfficeError as exc:
            logger.warning('Post Office: %s failed: %s', label, exc)
            cache.set(SYNC_ERROR_KEY, str(exc), 60 * 60)
        except Exception:  # never let a background job die silently
            logger.exception('Post Office: %s failed', label)
        finally:
            cache.delete(SYNC_TASK_KEY)
            db_connection.close()

    transaction.on_commit(lambda: threading.Thread(target=run, daemon=True).start())


def current_task():
    return cache.get(SYNC_TASK_KEY)


def last_error():
    return cache.get(SYNC_ERROR_KEY)


def queue_sync(user):
    """Sync ``user`` in the background after commit, while Post Office is connected."""
    if is_connected():
        run_in_background(_l('Updating a person'), _sync_by_pk, user.pk)


def queue_remove(user_pk):
    """Take a deleted account off the users list in the background."""
    if is_connected():
        run_in_background(_l('Removing a person'), remove_member, user_pk)


def _sync_by_pk(user_pk):
    from django.contrib.auth.models import User

    user = User.objects.select_related('profile').filter(pk=user_pk).first()
    if user is None:
        remove_member(user_pk)
    else:
        sync_user(user)


# ---------------------------------------------------------------------------
# Push notifications (§4): one channel, "Notifications"; Post Office never talks to phones
# ---------------------------------------------------------------------------

PUSH_AUDIENCE = 'notifications'
PUSH_ENDPOINT = '/post-office/v1/push'
PUSH_SEEN_KEY = 'post_office:push:{}'  # a batch already taken, its answer (two days)


PUSH_LIST_KEY = 'post_office:push_list:{}'  # the connection's channel already rides on the users list


def register_push(creds=None):
    """Set up Town Hall's push channel in Post Office (``PUT push-apps/notifications``) once per
    connection and keep the secret it signs deliveries with. Push is a channel of the users list,
    not a list of its own: a campaign to Town Hall users reaches people's devices next to email."""
    creds = creds or _require()
    conn = connection()
    if conn is None or (conn.push_secret_encrypted and cache.get(PUSH_LIST_KEY.format(conn.pk)) == USERS_LIST):
        return
    with translation.override(settings.LANGUAGE_CODE):
        label = str(_('Notifications'))
    answer = _http('PUT', _endpoint(creds, f'push-apps/{PUSH_AUDIENCE}'), creds['api_key'],
                   {'label': label, 'endpoint': PUSH_ENDPOINT, 'list': USERS_LIST})
    secret = str((answer or {}).get('secret') or '')
    if secret:
        from . import crypto
        PostOfficeConnection.objects.filter(pk=conn.pk).update(push_secret_encrypted=crypto.encrypt(secret))
    cache.set(PUSH_LIST_KEY.format(conn.pk), USERS_LIST, timeout=None)


def sync_push(user_pk, creds=None):
    """Tell Post Office whether this person has notifications on (any device of theirs), and keep
    where their push box on the users list stands (Post Office answers it): theirs alone, so a
    device turned on here never ticks it again once they unticked it there."""
    from django.contrib.auth.models import User

    from .models import PushSubscription

    creds = creds or _require()
    register_push(creds)
    user = User.objects.select_related('profile').filter(pk=user_pk).first()
    path = _endpoint(creds, f'push-apps/{PUSH_AUDIENCE}/members/{external_id(user_pk)}')
    has_device = bool(user is not None and user.is_active and user.email
                      and PushSubscription.objects.filter(user=user).exists())

    def call():
        if has_device:
            answer = _http('PUT', path, creds['api_key'], member(user)) or {}
            _keep_push_choice(user_pk, answer.get('push'))
        else:
            _http('DELETE', path, creds['api_key'])
    try:
        call()
    except PostOfficeError as exc:
        if exc.code != 'unknown_audience':
            raise
        # The channel is gone in Post Office (removed there, or set up from another cache): set it up again.
        conn = connection()
        if conn is not None:
            cache.delete(PUSH_LIST_KEY.format(conn.pk))
        register_push(creds)
        call()


def _keep_push_choice(user_pk, state):
    from .models import Profile
    if state in ('on', 'off'):
        Profile.objects.filter(user_id=user_pk).update(post_office_push_off=state == 'off')


def push_held_back(user):
    """They unticked notifications on Post Office's preferences page: Town Hall's own pushes skip
    their devices too (base/push.py). Never while Post Office isn't connected."""
    profile = getattr(user, 'profile', None)
    return bool(profile and profile.post_office_push_off) and is_connected()


def queue_push(user_pk):
    if user_pk and is_connected():
        run_in_background(_l('Updating a person'), sync_push, user_pk)


def _push_secret():
    from . import crypto
    conn = connection()
    return crypto.decrypt(conn.push_secret_encrypted) if conn and conn.push_secret_encrypted else ''


@csrf_exempt
def push_receive(request):
    """``POST /post-office/v1/push``: a signed batch of notifications from a Post Office campaign.
    Each goes to that person's devices; answers who Town Hall took and who it couldn't serve.
    A ``"type": "preferences"`` body says someone ticked or unticked notifications on Post
    Office's preferences page: kept on their profile, it holds back Town Hall's own pushes."""
    import hashlib
    import hmac

    from . import push
    from .models import PushSubscription

    if request.method != 'POST':
        return _error('invalid_request', 'Use POST.', 405)
    secret = _push_secret()
    if not secret:
        return _error('not_set_up', "Push isn't set up with Post Office.", 403)
    expected = 'sha256=' + hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get('X-PostOffice-Signature', '')):
        return _error('bad_signature', "The signature doesn't match.", 401)
    try:
        body = json.loads(request.body)
        messages = body.get('messages') or []
        key = str(body.get('idempotency_key') or '')[:200]
    except (ValueError, AttributeError, UnicodeDecodeError):
        return _error('invalid_request', 'The body must be JSON.')
    if body.get('audience') != PUSH_AUDIENCE:
        return _error('invalid_request', 'Unknown audience.')
    if body.get('type') == 'preferences':
        people = body.get('people') if isinstance(body.get('people'), list) else []
        for row in people[:500]:
            prefix, _sep, pk = str((row or {}).get('external_id') or '').partition('_') if isinstance(row, dict) else ('', '', '')
            if prefix == 'user' and pk.isdigit():
                _keep_push_choice(int(pk), row.get('push'))
        return JsonResponse({'ok': True})
    if not isinstance(messages, list):
        return _error('invalid_request', 'No messages list.')
    if key:
        seen = cache.get(PUSH_SEEN_KEY.format(key))
        if seen is not None:
            return JsonResponse(seen)  # the same batch again: nobody is notified twice
    accepted, rejected, jobs = [], [], []
    on = push.is_on('campaign')
    for item in messages[:500]:
        ident = str(item.get('external_id') or '') if isinstance(item, dict) else ''
        prefix, _sep, pk = ident.partition('_')
        devices = list(PushSubscription.objects.filter(user_id=int(pk), user__is_active=True)) \
            if on and prefix == 'user' and pk.isdigit() else []
        if not devices:
            rejected.append(ident)
            continue
        accepted.append(ident)
        note = {'title': str(item.get('title') or '')[:push.TITLE_MAX], 'body': str(item.get('body') or '')[:push.BODY_MAX],
                'url': str(item.get('url') or '') or '/'}
        jobs.append((devices, note))
    answer = {'accepted': accepted, 'rejected': rejected}
    if key:
        cache.set(PUSH_SEEN_KEY.format(key), answer, 2 * 24 * 3600)

    def deliver_all():
        for devices, note in jobs:
            for device in devices:
                push.send(device, note)
    if jobs:
        threading.Thread(target=deliver_all, daemon=True).start()
    return JsonResponse(answer)


# ---------------------------------------------------------------------------
# Campaign lists, newsletters and preferences (§2b, §3, §5)
# ---------------------------------------------------------------------------

def campaign_lists(creds=None):
    """The campaign lists Town Hall may send to: its own and the ones staff made in Post
    Office, as Post Office answers them ({slug, name, owner, members, ...})."""
    creds = creds or _require()
    answer = _http('GET', _endpoint(creds, 'lists'), creds['api_key'])
    return [lst for lst in answer.get('lists') or [] if lst.get('kind') == 'campaign']


def list_label(lst):
    """A list's name in the current language (names come keyed by language, or as text)."""
    name = lst.get('name')
    if isinstance(name, dict):
        lang = translation.get_language() or settings.LANGUAGE_CODE
        return name.get(lang) or name.get(lang.split('-')[0]) or name.get(settings.LANGUAGE_CODE) \
            or next(iter(name.values()), '') or lst.get('slug', '')
    return name or lst.get('slug', '')


def create_campaign_list(name, creds=None):
    """Create a Town Hall campaign list called ``name``. Returns its slug."""
    creds = creds or _require()
    name = (name or '').strip()[:120]
    slug = slugify(name)[:80].strip('-')
    if not slug:
        raise ValueError(_('Give the list a name with letters or digits.'))
    _http('PUT', _endpoint(creds, f'lists/{slug}'), creds['api_key'], {'name': name, 'kind': 'campaign'})
    return slug


def announcement_lists():
    """The extra campaign lists "New event published" goes to through Post Office (it always goes
    to the users list); empty while Post Office isn't connected."""
    if not is_connected():
        return []
    return list(SiteSettings.get_settings().post_office_announcement_lists or [])


def announce_event(event, link, lists):
    """Start the "New event published" campaign for ``event`` from the template registered in
    Post Office (as staff styled it there), to the users list (by email and on the phones of
    people with notifications on) and the extra ``lists``. The event goes as the campaign's data:
    its translated title and description, date and place in every enabled language under
    ``by_language`` (each reader gets theirs), the link and the organization's name as they are.
    Returns Post Office's answer ({id, state, url, problems})."""
    from django.utils import formats

    from . import email_templates, triggers

    creds = _require()
    ensure_templates(creds)
    site = SiteSettings.get_settings()
    by_language = {}
    for lang in email_templates.languages():
        with translation.override(lang):
            by_language[lang] = {
                'event': event.title, 'description': (event.description or '').replace('\r\n', '\n'),
                'date': formats.date_format(timezone.localtime(event.start_date), 'DATETIME_FORMAT'),
                'location': event.full_location,
            }
    data = {'org': site.company_name, 'link': link, **by_language.get(settings.LANGUAGE_CODE, {}),
            'by_language': by_language}
    with translation.override(settings.LANGUAGE_CODE):
        name = str(triggers.BY_KEY['event_published'].subject) % {'event': event.title}
    payload = {'template': TEMPLATE_PREFIX + 'event_published', 'name': name[:200],
               'lists': list(dict.fromkeys([USERS_LIST, *lists])), 'channels': ['email', 'push'],
               'data': data, 'send': 'now', 'idempotency_key': f'event-{event.pk}-announced'}
    return _http('POST', _endpoint(creds, 'campaigns'), creds['api_key'], payload)


def subscribe(email, lists, wording, language=''):
    """Sign a visitor up from the footer newsletter form. ``wording`` is exactly what the form
    showed them; Post Office sends its own confirmation where a list needs one."""
    creds = _require()
    payload = {'email': email, 'lists': list(lists), 'consent': True, 'wording': str(wording)}
    if language:
        payload['language'] = language
    return _http('POST', _endpoint(creds, 'subscribe'), creds['api_key'], payload)


def preferences_link(user):
    """The address of ``user``'s preferences page in Post Office, where they manage every list."""
    creds = _require()
    url = _endpoint(creds, f'people/{external_id(user)}/preferences-link')
    try:
        answer = _http('GET', url, creds['api_key'])
    except PostOfficeError as exc:
        if exc.status != 404:
            raise
        sync_user(user, creds)  # not synced yet: add them, then ask again
        answer = _http('GET', url, creds['api_key'])
    link = answer.get('url') or ''
    if not _web_host(link):
        raise PostOfficeError('Post Office answered no preferences address.')
    return link
