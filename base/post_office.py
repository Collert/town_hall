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
``town_hall.<trigger>``. The templates are the email seeds rendered for Post Office
(``email_templates.render_post_office``), registered with ``PUT <api_url>templates`` before
sending whenever their hash (kept in the cache) changes, on "Update templates in Post Office",
and again when Post Office answers ``unknown_template``. Campaign triggers ("New event
published") stay on listmonk: Post Office's API sends app messages only.
"""
import hashlib
import json
import logging
import secrets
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
    cache.delete(TEMPLATES_HASH_KEY)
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
    logger.info('Connected to Post Office at %s', post_office)
    return JsonResponse({'name': _org_name(), 'kind': KIND})


# ---------------------------------------------------------------------------
# Calling Post Office's API (templates, messages)
# ---------------------------------------------------------------------------

def _http(method, url, key, payload=None):
    """JSON in, JSON out. Raises PostOfficeError with Post Office's error code."""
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
}
# HTML copies of staff-written text: Post Office's templates print the plain text instead.
HTML_FIELDS = ('message_html', 'html')


def definitions():
    """Every app message template for PUT /templates: one per email trigger that isn't a
    campaign, with email content in every enabled language."""
    from . import email_templates, triggers

    site = SiteSettings.get_settings()
    brand = email_templates.brand_values(site)
    languages = email_templates.languages()
    result = []
    for trigger in triggers.TRIGGERS:
        if trigger.campaign:
            continue
        fields = [f for f in dict.fromkeys(triggers.COMMON_FIELDS + tuple(trigger.fields)) if f not in HTML_FIELDS]
        with translation.override(settings.LANGUAGE_CODE):
            variables = {}
            for field in fields:
                label, sample = FIELD_LABELS[field]
                variables[field] = {'label': str(label), 'sample': site.company_name if field == 'org' else sample}
            name, fires = str(trigger.label), str(trigger.description)
        result.append({
            'key': TEMPLATE_PREFIX + trigger.key, 'name': name, 'fires': fires, 'variables': variables,
            'content': {lang: {'email': email_templates.render_post_office(trigger, lang, brand)} for lang in languages},
        })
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
    """Send one app message through Post Office. Returns its answer ({id, channels})."""
    creds = _require()
    ensure_templates(creds)
    payload = {'template': TEMPLATE_PREFIX + trigger, 'to': to, 'data': data, 'idempotency_key': uuid.uuid4().hex}
    url = _endpoint(creds, 'messages')
    try:
        return _http('POST', url, creds['api_key'], payload)
    except PostOfficeError as exc:
        if exc.code != 'unknown_template' or exc.status not in (404, 422):
            raise
    register_templates(creds)  # deleted in Post Office, or the cache was wrong: register, then try once more
    return _http('POST', url, creds['api_key'], payload)
