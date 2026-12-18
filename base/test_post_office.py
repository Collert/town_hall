"""Post Office connecting to Town Hall (base/post_office.py; contract: Post Office's INTEGRATION.md §0)."""
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from base import crypto, post_office
from base.models import PostOfficeCode, PostOfficeConnection, SiteSettings

CALLBACK = 'https://post.example.org/settings/buildings/callback/'
PARAMS = {'callback': CALLBACK, 'state': 'st4te', 'name': 'Maple Grove', 'post_office': 'https://post.example.org'}


class PostOfficeTestCase(TestCase):
    def setUp(self):
        cache.clear()
        site = SiteSettings.get_settings()
        site.company_name = 'Holy Parish'
        site.save()
        cache.clear()
        self.staff = User.objects.create_user('staff', 'staff@example.org', 'pw', is_staff=True)
        self.volunteer = User.objects.create_user('vol', 'vol@example.org', 'pw')

    def approve(self, user=None):
        self.client.force_login(user or self.staff)
        response = self.client.post(reverse('post_office_authorize'), {**PARAMS, 'decision': 'approve'})
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlsplit(response['Location']).query)['code'][0]

    def post_token(self, code, **overrides):
        body = {'code': code, 'api_key': 'po_bld_secret', 'api_url': 'https://post.example.org/api/v1/',
                'name': 'Maple Grove', 'post_office': 'https://post.example.org', **overrides}
        return self.client.post(reverse('post_office_token'), json.dumps(body), content_type='application/json')


class DiscoveryTests(PostOfficeTestCase):
    def test_discovery_names_the_org_and_endpoints(self):
        response = self.client.get('/.well-known/post-office')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'name': 'Holy Parish', 'kind': 'town_hall',
            'authorize_url': '/post-office/authorize', 'token_url': '/post-office/v1/token',
        })


class AuthorizeTests(PostOfficeTestCase):
    def test_signed_out_goes_to_login_and_back(self):
        response = self.client.get(reverse('post_office_authorize'), PARAMS)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])
        self.assertIn('next=', response['Location'])
        self.assertIn('post-office', response['Location'])

    def test_staff_see_who_asks_and_both_buttons(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('post_office_authorize'), PARAMS)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Maple Grove (Post Office at post.example.org) wants to connect')
        self.assertContains(response, 'value="approve"')
        self.assertContains(response, 'value="cancel"')

    def test_non_staff_see_a_message_and_only_cancel(self):
        self.client.force_login(self.volunteer)
        response = self.client.get(reverse('post_office_authorize'), PARAMS)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Only staff who can change organization settings')
        self.assertNotContains(response, 'value="approve"')
        self.assertContains(response, 'value="cancel"')

    def test_non_staff_cannot_approve(self):
        self.client.force_login(self.volunteer)
        response = self.client.post(reverse('post_office_authorize'), {**PARAMS, 'decision': 'approve'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(PostOfficeCode.objects.exists())

    def test_approve_redirects_with_a_code_and_keeps_only_its_hash(self):
        code = self.approve()
        row = PostOfficeCode.objects.get()
        self.assertEqual(row.code_hash, post_office.digest(code))
        self.assertNotEqual(row.code_hash, code)
        self.assertEqual(row.callback_host, 'post.example.org')
        self.assertEqual(row.approved_by, self.staff)
        self.assertIsNone(row.used_at)
        self.assertAlmostEqual(row.expires_at, timezone.now() + timedelta(minutes=10), delta=timedelta(seconds=30))

    def test_approve_keeps_state_and_callback(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse('post_office_authorize'), {**PARAMS, 'decision': 'approve'})
        location = urlsplit(response['Location'])
        self.assertEqual(f'{location.scheme}://{location.netloc}{location.path}', CALLBACK)
        self.assertEqual(parse_qs(location.query)['state'], ['st4te'])

    def test_cancel_redirects_with_access_denied(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse('post_office_authorize'), {**PARAMS, 'decision': 'cancel'})
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlsplit(response['Location']).query)
        self.assertEqual(query, {'error': ['access_denied'], 'state': ['st4te']})
        self.assertFalse(PostOfficeCode.objects.exists())

    def test_bad_callback_shows_an_error_without_redirecting(self):
        self.client.force_login(self.staff)
        for callback in ('javascript:alert(1)', 'ftp://post.example.org/', '/relative/', 'https://', ''):
            response = self.client.get(reverse('post_office_authorize'), {**PARAMS, 'callback': callback})
            self.assertEqual(response.status_code, 400, callback)
            self.assertContains(response, "Can't connect", status_code=400)
            response = self.client.post(reverse('post_office_authorize'), {**PARAMS, 'callback': callback, 'decision': 'approve'})
            self.assertEqual(response.status_code, 400, callback)
        self.assertFalse(PostOfficeCode.objects.exists())


class TokenTests(PostOfficeTestCase):
    def test_token_stores_an_encrypted_key(self):
        code = self.approve()
        response = self.post_token(code)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'name': 'Holy Parish', 'kind': 'town_hall'})
        conn = PostOfficeConnection.objects.get()
        self.assertEqual(conn.name, 'Maple Grove')
        self.assertEqual(conn.api_url, 'https://post.example.org/api/v1/')
        self.assertEqual(conn.post_office_url, 'https://post.example.org')
        self.assertEqual(conn.connected_by, self.staff)
        self.assertNotIn('po_bld_secret', conn.api_key_encrypted)
        self.assertEqual(crypto.decrypt(conn.api_key_encrypted), 'po_bld_secret')
        self.assertEqual(post_office.credentials(), {
            'api_url': 'https://post.example.org/api/v1/', 'api_key': 'po_bld_secret', 'name': 'Maple Grove',
        })
        self.assertIsNotNone(PostOfficeCode.objects.get().used_at)

    def test_a_new_connection_replaces_the_old(self):
        self.post_token(self.approve(), api_key='po_bld_old')
        response = self.post_token(self.approve(), api_key='po_bld_new', name='Renamed')
        self.assertEqual(response.status_code, 200)
        conn = PostOfficeConnection.objects.get()
        self.assertEqual(conn.api_key, 'po_bld_new')
        self.assertEqual(conn.name, 'Renamed')

    def test_code_works_once(self):
        code = self.approve()
        self.assertEqual(self.post_token(code).status_code, 200)
        response = self.post_token(code, api_key='po_bld_other')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'invalid_code')
        self.assertEqual(PostOfficeConnection.objects.get().api_key, 'po_bld_secret')

    def test_expired_code_is_refused(self):
        code = self.approve()
        PostOfficeCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        response = self.post_token(code)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'invalid_code')
        self.assertFalse(PostOfficeConnection.objects.exists())

    def test_wrong_code_is_refused(self):
        self.approve()
        response = self.post_token('thpo_made_up')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'invalid_code')

    def test_api_url_on_another_host_is_refused(self):
        code = self.approve()
        response = self.post_token(code, api_url='https://evil.example.com/api/v1/')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'invalid_code')
        self.assertFalse(PostOfficeConnection.objects.exists())

    def test_malformed_bodies_are_invalid_requests(self):
        url = reverse('post_office_token')
        for body in ('not json', '[1, 2]', json.dumps({'code': 'x'}), json.dumps({'code': 'x', 'api_key': 'k', 'api_url': 'nope'})):
            response = self.client.post(url, body, content_type='application/json')
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.json()['error']['code'], 'invalid_request', body)

    def test_token_needs_no_csrf_token(self):
        from django.test import Client
        code = self.approve()
        client = Client(enforce_csrf_checks=True)
        body = {'code': code, 'api_key': 'k', 'api_url': 'https://post.example.org/api/v1/', 'name': 'M', 'post_office': 'https://post.example.org'}
        response = client.post(reverse('post_office_token'), json.dumps(body), content_type='application/json')
        self.assertEqual(response.status_code, 200)


class BackendCardTests(PostOfficeTestCase):
    def test_backend_shows_how_to_connect_when_not_connected(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('console_settings_backend'))
        self.assertContains(response, 'Connected buildings')
        self.assertContains(response, 'http://testserver')

    def test_backend_shows_the_connection_and_disconnect_deletes_it(self):
        self.post_token(self.approve())
        self.client.force_login(self.staff)
        response = self.client.get(reverse('console_settings_backend'))
        self.assertContains(response, 'Maple Grove')
        self.assertContains(response, 'https://post.example.org')
        self.assertContains(response, reverse('console_post_office_disconnect'))
        response = self.client.post(reverse('console_post_office_disconnect'))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(PostOfficeConnection.objects.exists())
        self.assertIsNone(post_office.credentials())

    def test_volunteers_cannot_disconnect(self):
        self.post_token(self.approve())
        self.client.force_login(self.volunteer)
        response = self.client.post(reverse('console_post_office_disconnect'))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(PostOfficeConnection.objects.exists())


# ---------------------------------------------------------------------------
# Connecting from Town Hall, choosing the email service, sending through Post Office
# ---------------------------------------------------------------------------

import re  # noqa: E402
from unittest import mock, skipUnless  # noqa: E402

from django.test import override_settings  # noqa: E402

from base import email, email_templates, triggers  # noqa: E402
from base.models import EmailTrigger  # noqa: E402

try:
    import jinja2
    from jinja2 import nodes
except ImportError:  # not a Town Hall dependency; installed in development
    jinja2 = None


def connect(api_url='https://post.example.org/api/v1/', key='po_bld_secret'):
    return PostOfficeConnection.objects.create(
        name='Maple Grove', post_office_url='https://post.example.org', api_url=api_url,
        api_key_encrypted=crypto.encrypt(key))


def connect_listmonk(**extra):
    site = SiteSettings.get_settings()
    site.listmonk_url, site.listmonk_api_user, site.listmonk_api_token = 'http://lists.local', 'th', 'tok'
    for name, value in extra.items():
        setattr(site, name, value)
    site.save()


class FakePostOffice:
    """Stands in for base.post_office._http. ``fail`` holds PostOfficeErrors to raise, in order,
    for POST /messages; ``errors`` maps (method, url suffix) to errors to raise, in order.
    ``lists`` is what GET /lists answers."""

    def __init__(self):
        self.calls, self.fail, self.errors = [], [], {}
        self.lists = []
        self.campaign_state = 'scheduled'

    def __call__(self, method, url, key, payload=None):
        self.calls.append((method, url, key, payload))
        for (m, suffix), errors in self.errors.items():
            if m == method and url.endswith(suffix) and errors:
                raise errors.pop(0)
        if method == 'POST' and url.endswith('/messages') and self.fail:
            raise self.fail.pop(0)
        if method == 'PUT' and url.endswith('/templates'):
            return {'created': len(payload['templates']), 'updated': 0, 'kept': 0}
        if method == 'PUT' and '/push-apps/' in url and '/members/' not in url:
            return {'audience': 'notifications', 'label': payload['label'], 'secret': 's' * 43, 'list': 'holy-parish-notifications'}
        if method == 'PUT' and '/push-apps/' in url:
            return {'person': 'p_1', 'audience': 'notifications', 'external_id': url.rsplit('/', 1)[1], 'push': 'on'}
        if method == 'PUT' and '/members/' in url:
            return {'person': 'p_1', 'list': url.split('/lists/')[1].split('/')[0], 'external_id': url.rsplit('/', 1)[1],
                    'channels': {'email': 'on'}}
        if method == 'PUT' and '/lists/' in url:
            return {'slug': url.rsplit('/', 1)[1], 'kind': payload.get('kind'), 'name': payload.get('name'), 'owner': 'you'}
        if method == 'DELETE':
            return {}
        if method == 'GET' and url.endswith('/lists'):
            return {'lists': self.lists}
        if method == 'GET' and url.endswith('/preferences-link'):
            return {'person': 'p_1', 'url': 'https://post.example.org/p/abc123/'}
        if method == 'POST' and url.endswith('/campaigns'):
            return {'id': 'cmp_9', 'state': self.campaign_state, 'url': 'https://post.example.org/campaigns/cmp_9/',
                    'problems': []}
        if method == 'POST' and url.endswith('/subscribe'):
            return {'ok': True}
        return {'id': 'msg_1', 'channels': ['email']}

    def of(self, method, suffix):
        return [c for c in self.calls if c[0] == method and c[1].endswith(suffix)]


class ConnectFromTownHallTests(PostOfficeTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def test_connect_sends_the_browser_to_post_office(self):
        response = self.client.post(reverse('console_post_office_connect'), {'post_office_url': ' post.example.org/ '})
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response['Location'])
        self.assertEqual(f'{location.scheme}://{location.netloc}{location.path}',
                         'https://post.example.org/settings/buildings/connect/')
        query = parse_qs(location.query)
        self.assertEqual(query['address'], ['http://testserver'])
        self.assertEqual(query['return_to'], ['http://testserver' + reverse('console_settings_backend')])

    def test_connect_keeps_an_explicit_scheme_and_refuses_junk(self):
        response = self.client.post(reverse('console_post_office_connect'), {'post_office_url': 'http://po.local:8000'})
        self.assertTrue(response['Location'].startswith('http://po.local:8000/settings/buildings/connect/?'))
        response = self.client.post(reverse('console_post_office_connect'), {'post_office_url': ''})
        self.assertTrue(response['Location'].startswith(reverse('console_settings_backend')))

    def test_coming_back_shows_the_result(self):
        url = reverse('console_settings_backend')
        response = self.client.get(url + '?post_office=connected', follow=True)
        self.assertContains(response, 'Connected to Post Office')
        response = self.client.get(url + '?post_office=failed', follow=True)
        self.assertContains(response, "Post Office couldn&#x27;t connect")

    def test_backend_lists_post_office_above_listmonk(self):
        html = self.client.get(reverse('console_settings_backend')).content.decode()
        self.assertIn('name="post_office_url"', html)
        self.assertLess(html.index('id="post-office"'), html.index('Email server (listmonk)'))

    def test_choice_shows_only_when_both_are_connected(self):
        connect()
        self.assertNotContains(self.client.get(reverse('console_settings_backend')), 'name="email_service"')
        connect_listmonk()
        self.assertContains(self.client.get(reverse('console_settings_backend')), 'name="email_service"')
        self.client.post(reverse('console_email_service'), {'email_service': 'listmonk'})
        self.assertEqual(SiteSettings.get_settings().email_service, 'listmonk')
        self.client.post(reverse('console_email_service'), {'email_service': 'smtp'})
        self.assertEqual(SiteSettings.get_settings().email_service, 'listmonk')

    def test_update_templates_button_registers_them(self):
        connect()
        fake = FakePostOffice()
        with mock.patch('base.post_office._http', fake):
            response = self.client.post(reverse('console_post_office_templates'), follow=True)
        (method, url, key, payload), = fake.of('PUT', '/templates')
        self.assertEqual((method, url, key), ('PUT', 'https://post.example.org/api/v1/templates', 'po_bld_secret'))
        kinds = {t['key']: t.get('kind', 'app') for t in payload['templates']}
        self.assertEqual(kinds['town_hall.shift_reminder'], 'app')
        self.assertEqual(kinds['town_hall.event_published'], 'campaign')
        self.assertContains(response, 'Templates sent to Post Office')


class EmailServiceTests(PostOfficeTestCase):
    def test_nothing_connected_prints_to_the_console(self):
        self.assertIsNone(email.service())

    def test_whichever_is_connected(self):
        connect_listmonk()
        self.assertEqual(email.service(), 'listmonk')
        connect()
        self.assertEqual(email.service(), 'post_office')  # the default choice

    def test_post_office_alone_even_when_listmonk_was_chosen(self):
        connect()
        site = SiteSettings.get_settings()
        site.email_service = 'listmonk'
        site.save()
        self.assertEqual(email.service(), 'post_office')

    def test_the_choice_wins_when_both_are_connected(self):
        connect()
        connect_listmonk(email_service='listmonk')
        self.assertEqual(email.service(), 'listmonk')
        connect_listmonk(email_service='post_office')
        self.assertEqual(email.service(), 'post_office')

    def test_an_unreadable_key_counts_as_not_connected(self):
        PostOfficeConnection.objects.create(post_office_url='https://post.example.org',
                                            api_url='https://post.example.org/api/v1/', api_key_encrypted='garbage')
        connect_listmonk()
        self.assertEqual(email.service(), 'listmonk')


class SendThroughPostOfficeTests(PostOfficeTestCase):
    def setUp(self):
        super().setUp()
        connect()
        self.volunteer.first_name = 'Val'
        self.volunteer.save()
        Profile = self.volunteer.profile.__class__
        Profile.objects.filter(user=self.volunteer).update(language='es')
        self.volunteer.refresh_from_db()
        EmailTrigger.objects.create(key='volunteer_message', enabled=True)
        self.fake = FakePostOffice()
        patcher = mock.patch('base.post_office._http', self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def notify(self):
        with mock.patch('base.email.threading.Thread') as thread, self.captureOnCommitCallbacks(execute=True):
            email.notify('volunteer_message', self.volunteer, {'message': 'Hola', 'message_html': '<p>Hola</p>',
                                                               'link': 'https://th.example/'})
        call = thread.call_args.kwargs
        email._deliver_in_background(*call['args'], **call['kwargs'])

    def test_notify_posts_the_message(self):
        self.notify()
        (method, url, key, payload), = self.fake.of('POST', '/messages')
        self.assertEqual((url, key), ('https://post.example.org/api/v1/messages', 'po_bld_secret'))
        self.assertEqual(payload['template'], 'town_hall.volunteer_message')
        self.assertEqual(payload['to'], {'email': 'vol@example.org', 'external_id': f'user_{self.volunteer.pk}',
                                         'first_name': 'Val', 'language': 'es'})
        self.assertEqual(payload['list'], 'town-hall-users')
        self.assertEqual(payload['data']['message'], 'Hola')
        self.assertEqual(payload['data']['name'], 'Val')
        self.assertEqual(payload['data']['org'], 'Holy Parish')
        self.assertRegex(payload['idempotency_key'], r'^[0-9a-f]{32}$')

    def test_templates_are_registered_once_until_they_change(self):
        self.notify()
        self.notify()
        self.assertEqual(len(self.fake.of('PUT', '/templates')), 1)
        self.assertEqual(len(self.fake.of('POST', '/messages')), 2)
        site = SiteSettings.get_settings()
        site.company_name = 'Renamed Parish'  # changes the variables' samples
        site.save()
        self.notify()
        self.assertEqual(len(self.fake.of('PUT', '/templates')), 2)

    def test_unknown_template_registers_and_retries_once(self):
        self.notify()  # templates registered, hash cached
        self.fake.fail = [post_office.PostOfficeError('no', 404, 'unknown_template')]
        self.notify()
        self.assertEqual(len(self.fake.of('PUT', '/templates')), 2)
        first, second = self.fake.of('POST', '/messages')[1:]
        self.assertEqual(first[3]['idempotency_key'], second[3]['idempotency_key'])

    def test_other_errors_are_not_retried(self):
        self.fake.fail = [post_office.PostOfficeError('down', 500, 'server_error')]
        with self.assertRaises(post_office.PostOfficeError):
            email.deliver('volunteer_message', ['vol@example.org'], {'message': 'x'}, 'en')
        self.assertEqual(len(self.fake.of('POST', '/messages')), 1)

    def test_send_mail_goes_through_post_office(self):
        from django.core.mail import send_mail
        with override_settings(EMAIL_BACKEND='base.email.ListmonkEmailBackend'):
            send_mail('Hello', 'Body text', None, ['vol@example.org'])
        (_m, _u, _k, payload), = self.fake.of('POST', '/messages')
        self.assertEqual(payload['template'], 'town_hall.system')
        self.assertEqual(payload['data']['body'], 'Body text')
        self.assertEqual(payload['to']['external_id'], f'user_{self.volunteer.pk}')

    def test_listmonk_is_used_when_chosen(self):
        connect_listmonk(email_service='listmonk')
        with mock.patch('base.email.listmonk.send_tx') as send_tx, \
                mock.patch('base.email.template_for', return_value=7):
            email.deliver('volunteer_message', ['vol@example.org'], {'message': 'x'}, 'en')
        send_tx.assert_called_once()
        self.assertEqual(self.fake.calls, [])


class PostOfficeTemplateTests(PostOfficeTestCase):
    TAG = re.compile(r'{%-?\s*(\w+)(.*?)-?%}')

    def render(self, key, lang='en'):
        brand = email_templates.brand_values(SiteSettings.get_settings())
        return email_templates.render_post_office(triggers.BY_KEY[key], lang, brand)

    def test_every_template_uses_only_variables_if_and_for(self):
        for trigger in triggers.TRIGGERS:
            if trigger.campaign:
                continue
            rendered = self.render(trigger.key)
            html = rendered['html']
            self.assertNotIn('.Tx', html, trigger.key)
            self.assertNotRegex(html, r'{{\s*[.$]', trigger.key)
            self.assertNotIn('<html', html, trigger.key)  # the body only: Post Office adds its layout
            self.assertNotIn('class="th-', html, trigger.key)
            self.assertNotIn('|', ''.join(re.findall(r'{{.*?}}|{%.*?%}', html)), trigger.key)  # no filters
            stack = []
            for name, _rest in self.TAG.findall(html):
                self.assertIn(name, ('if', 'else', 'endif', 'for', 'endfor'), trigger.key)
                if name in ('if', 'for'):
                    stack.append(name)
                elif name.startswith('end'):
                    self.assertEqual(stack.pop(), name[3:], trigger.key)
            self.assertEqual(stack, [], trigger.key)
            self.assertNotIn('{{', rendered['subject'], trigger.key)

    @skipUnless(jinja2, 'jinja2 is not installed')
    def test_jinja_parses_them_with_post_offices_rules(self):
        allowed = (nodes.Template, nodes.Output, nodes.TemplateData, nodes.Name, nodes.Getattr, nodes.Getitem,
                   nodes.Const, nodes.For, nodes.If, nodes.Not, nodes.And, nodes.Or)
        env = jinja2.Environment(autoescape=True)
        for key in ('shift_thanks', 'invitation', 'certificate_rejected', 'system', 'welcome'):
            tree = env.parse(self.render(key)['html'])
            for node in tree.find_all(nodes.Node):
                self.assertIsInstance(node, allowed, key)
            out = env.from_string(self.render(key)['html']).render(name='Val', points=0, hours='3', notes='')
            self.assertNotIn('{', out, key)

    def test_shift_thanks_content(self):
        rendered = self.render('shift_thanks')
        self.assertEqual(rendered['subject'], 'Thank you for volunteering at {event}')
        html = rendered['html']
        self.assertIn('{{ hours }}', html)
        self.assertIn('{% if points %}', html)
        self.assertIn('{% endif %}', html)
        self.assertIn('href="{{ link }}"', html)
        self.assertRegex(html, r'<a style="[^"]*background|<td style="[^"]*background-color')  # the button keeps its look

    def test_staff_html_prints_as_text(self):
        self.assertIn('{{ message }}', self.render('invitation')['html'])
        self.assertNotIn('message_html', self.render('invitation')['html'])
        self.assertIn('{{ body }}', self.render('system')['html'])

    def test_definitions_have_variables_samples_and_every_language(self):
        with override_settings(LANGUAGES=[('en', 'English'), ('es', 'Spanish')], LANGUAGE_CODE='en'):
            defs = {d['key']: d for d in post_office.definitions()}
        shift = defs['town_hall.shift_thanks']
        self.assertEqual(shift['name'], 'Thank you after a shift')
        self.assertTrue(shift['fires'])
        self.assertEqual(set(shift['content']), {'en', 'es'})
        self.assertEqual(set(shift['content']['en']), {'email'})
        self.assertEqual(set(shift['variables']), {'name', 'org', 'event', 'role', 'hours', 'points', 'link', 'feedback_link'})
        self.assertEqual(shift['variables']['org']['sample'], 'Holy Parish')
        for definition in defs.values():
            for name, spec in definition['variables'].items():
                self.assertTrue(spec['label'] and spec['sample'], (definition['key'], name))

    def test_listmonk_seeds_are_unchanged(self):
        brand = email_templates.brand_values(SiteSettings.get_settings())
        body = email_templates.render('shift_thanks', 'en', brand)['body']
        self.assertIn('{{ if .Tx.Data.points }}', body)
        self.assertIn('<!doctype html>', body)


# ---------------------------------------------------------------------------
# Everything listmonk did, through Post Office: the users list, essential and plain templates,
# event announcements as campaigns, the newsletter form and the preferences page
# ---------------------------------------------------------------------------

from django.contrib.auth.models import User as _User  # noqa: E402,F401

from base.models import Profile  # noqa: E402


class InlineThread:
    """threading.Thread that runs its target when started."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.target, self.args, self.kwargs = target, args, kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


class PostOfficeConnectedCase(PostOfficeTestCase):
    """Connected to Post Office, with its API faked and background jobs run inline."""

    def setUp(self):
        super().setUp()
        connect()
        self.fake = FakePostOffice()
        for target, value in (('base.post_office._http', self.fake), ('base.post_office.threading.Thread', InlineThread)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def members(self, method='PUT'):
        return [c for c in self.fake.calls if c[0] == method and '/members/' in c[1]]


class UsersListTests(PostOfficeConnectedCase):
    def test_messages_go_to_the_users_list_which_is_made_once(self):
        email.deliver('volunteer_message', ['vol@example.org'], {'message': 'Hi', 'message_html': '<p>Hi</p>'}, 'en')
        email.deliver('volunteer_message', ['vol@example.org'], {'message': 'Again'}, 'en')
        (_m, url, _k, payload), = self.fake.of('PUT', '/lists/town-hall-users')
        self.assertEqual(payload['kind'], 'app')
        self.assertEqual(payload['name']['en'], 'Holy Parish users')
        self.assertEqual(set(payload['name']), set(email_templates.languages()))
        first, second = self.fake.of('POST', '/messages')
        self.assertEqual(first[3]['list'], 'town-hall-users')
        self.assertNotIn('message_html', first[3]['data'])  # Post Office prints the plain text
        self.assertEqual(first[3]['data']['message'], 'Hi')

    def test_unknown_list_makes_it_again_and_retries(self):
        email.deliver('volunteer_message', ['vol@example.org'], {'message': 'Hi'}, 'en')
        self.fake.fail = [post_office.PostOfficeError('no list', 404, 'unknown_list')]
        email.deliver('volunteer_message', ['vol@example.org'], {'message': 'Hi'}, 'en')
        self.assertEqual(len(self.fake.of('PUT', '/lists/town-hall-users')), 2)
        self.assertEqual(len(self.fake.of('POST', '/messages')), 3)

    def test_a_new_account_is_added_with_its_language(self):
        with self.captureOnCommitCallbacks(execute=True):
            user = User.objects.create_user('olena', 'olena@example.org', 'pw', first_name='Olena')
        Profile.objects.filter(user=user).update(language='uk')
        with self.captureOnCommitCallbacks(execute=True):
            user.save()
        (_m, url, _k, body) = self.members()[-1]
        self.assertTrue(url.endswith(f'/lists/town-hall-users/members/user_{user.pk}'))
        self.assertEqual({k: body[k] for k in ('email', 'first_name', 'language')},
                         {'email': 'olena@example.org', 'first_name': 'Olena', 'language': 'uk'})
        # New events are updates to everyone on the users list: no separate yes to news.
        self.assertNotIn('news', body)
        self.assertNotIn('consent', body)

    def test_email_and_name_changes_are_synced(self):
        self.volunteer.email, self.volunteer.first_name = 'new@example.org', 'Vasyl'
        with self.captureOnCommitCallbacks(execute=True):
            self.volunteer.save()
        body = self.members()[-1][3]
        self.assertEqual((body['email'], body['first_name']), ('new@example.org', 'Vasyl'))

    def test_logging_in_syncs_nothing(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.volunteer.save(update_fields=['last_login'])
        self.assertEqual(self.fake.calls, [])

    def test_deactivated_and_deleted_accounts_are_removed(self):
        self.volunteer.is_active = False
        with self.captureOnCommitCallbacks(execute=True):
            self.volunteer.save()
        (_m, url, _k, _p), = self.members('DELETE')
        self.assertTrue(url.endswith(f'/members/user_{self.volunteer.pk}'))
        pk = self.staff.pk
        with self.captureOnCommitCallbacks(execute=True):
            self.staff.delete()
        self.assertTrue(self.members('DELETE')[-1][1].endswith(f'/members/user_{pk}'))

    def test_removing_someone_post_office_never_had_is_fine(self):
        self.fake.errors[('DELETE', f'/members/user_{self.volunteer.pk}')] = [post_office.PostOfficeError('gone', 404, 'not_found')]
        post_office.remove_member(self.volunteer.pk)  # no error

    def test_a_language_switch_is_synced(self):
        self.client.force_login(self.volunteer)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get('/es/')
        self.assertEqual(self.members()[-1][3]['language'], 'es')

    def test_failures_never_break_the_request_and_are_shown(self):
        self.fake.errors[('PUT', f'/members/user_{self.volunteer.pk}')] = [post_office.PostOfficeError('down', 503)]
        self.volunteer.first_name = 'Changed'
        with self.captureOnCommitCallbacks(execute=True):
            self.volunteer.save()
        self.assertIn('down', post_office.last_error())

    def test_nothing_is_synced_while_not_connected(self):
        PostOfficeConnection.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            User.objects.create_user('x', 'x@example.org', 'pw')
        self.assertEqual(self.fake.calls, [])

    def test_connecting_registers_templates_and_syncs_everyone(self):
        PostOfficeConnection.objects.all().delete()
        code = self.approve()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.post_token(code).status_code, 200)
        self.assertEqual(len(self.fake.of('PUT', '/templates')), 1)
        self.assertTrue(self.fake.of('PUT', '/lists/town-hall-users'))
        synced = {c[1].rsplit('/', 1)[1] for c in self.members()}
        self.assertEqual(synced, {f'user_{self.staff.pk}', f'user_{self.volunteer.pk}'})

    def test_sync_button_syncs_everyone(self):
        User.objects.create_user('noemail', '', 'pw')
        self.client.force_login(self.staff)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('console_post_office_sync'))
        self.assertEqual(response.status_code, 302)
        synced = {c[1].rsplit('/', 1)[1] for c in self.members()}  # (the page also synced the staff member's language)
        self.assertEqual(synced, {f'user_{self.staff.pk}', f'user_{self.volunteer.pk}'})  # not the one without an email


class TemplateDefinitionTests(PostOfficeTestCase):
    def defs(self):
        with override_settings(LANGUAGES=[('en', 'English'), ('uk', 'Ukrainian')], LANGUAGE_CODE='en'):
            return {d['key']: d for d in post_office.definitions()}

    def test_only_password_resets_and_system_mail_are_essential(self):
        essential = {k for k, d in self.defs().items() if d.get('essential')}
        self.assertEqual(essential, {'town_hall.password_reset', 'town_hall.system'})

    def test_staff_written_messages_are_plain_blocks(self):
        defs = self.defs()
        event = defs['town_hall.event_message']['content']['en']['email']
        self.assertNotIn('html', event)
        self.assertEqual(event['subject'], 'News about {event}')
        self.assertIn({'type': 'text', 'text': '{message}'}, event['blocks'])
        self.assertIn({'type': 'button', 'text': 'View event', 'href': '{link}'}, event['blocks'])
        volunteer = defs['town_hall.volunteer_message']['content']['en']['email']['blocks']
        self.assertIn({'type': 'text', 'text': '{message}'}, volunteer)
        self.assertIn({'type': 'text', 'text': '{link}'}, volunteer)  # optional: empty shows nothing
        system = defs['town_hall.system']['content']['uk']['email']
        self.assertEqual(system, {'subject': '{subject}', 'blocks': [{'type': 'text', 'text': '{body}'}]})
        self.assertNotIn('message_html', defs['town_hall.event_message']['variables'])
        self.assertIn('html', defs['town_hall.invitation']['content']['en']['email'])  # the rest keep their HTML

    def test_event_published_is_a_campaign_template(self):
        definition = self.defs()['town_hall.event_published']
        self.assertEqual(definition['kind'], 'campaign')
        self.assertNotIn('essential', definition)
        self.assertEqual(set(definition['variables']), {'org', 'event', 'date', 'location', 'description', 'link'})
        content = definition['content']['en']['email']
        self.assertEqual(content['subject'], 'New opportunity: {event}')
        for name in ('event', 'date', 'location', 'description', 'link'):
            self.assertIn('{{ %s }}' % name, content['html'])
        self.assertNotIn('|', ''.join(re.findall(r'{{.*?}}|{%.*?%}', content['html'])))
        self.assertNotIn('class="th-', content['html'])
        note = definition['content']['en']['notification']  # the short form for phones with notifications on
        self.assertIn('{event}', note['text'])
        self.assertEqual(note['button_url'], '{link}')


class AnnouncementTests(PostOfficeConnectedCase):
    def setUp(self):
        super().setUp()
        from events.models import Event
        start = timezone.now() + timedelta(days=7)
        self.event = Event.objects.create(
            title='Food Drive', description='Bring {{ bags }}\n<b>and</b> gloves.', location='Parish Hall',
            latitude=49.2, longitude=-122.9, start_date=start, end_date=start + timedelta(hours=3))
        Event.objects.filter(pk=self.event.pk).update(title_uk='Збір їжі')
        self.event.refresh_from_db()
        EmailTrigger.objects.create(key='event_published', enabled=True)
        site = SiteSettings.get_settings()
        site.post_office_announcement_lists = ['parish-news', 'town-hall-news']
        site.save()

    def test_a_campaign_in_every_language_to_the_users_and_the_chosen_lists(self):
        with override_settings(LANGUAGES=[('en', 'English'), ('uk', 'Ukrainian')], LANGUAGE_CODE='en'):
            result = email.announce_event(self.event, 'https://th.example/en/opportunities/1/', 'en')
        self.assertEqual(result, 'post_office_sent')
        (_m, url, _k, payload), = self.fake.of('POST', '/campaigns')
        self.assertEqual(payload['lists'], ['town-hall-users', 'parish-news', 'town-hall-news'])
        self.assertEqual(payload['channels'], ['email', 'push'])  # by email, and on phones with notifications on
        self.assertEqual(payload['send'], 'now')
        self.assertEqual(payload['template'], 'town_hall.event_published')
        self.assertEqual(payload['idempotency_key'], f'event-{self.event.pk}-announced')
        # The template staff styled in Post Office writes it; the event goes as data, in each language.
        self.assertNotIn('content', payload)
        data = payload['data']
        self.assertEqual(set(data['by_language']), {'en', 'uk'})
        self.assertEqual(data['by_language']['uk']['event'], 'Збір їжі')
        self.assertEqual(data['by_language']['en']['event'], 'Food Drive')
        self.assertEqual(data['event'], 'Food Drive')  # the default language's, for readers of any other
        self.assertEqual(data['description'], 'Bring {{ bags }}\n<b>and</b> gloves.')  # as written: Post Office escapes it
        self.assertEqual(data['link'], 'https://th.example/en/opportunities/1/')
        self.assertEqual(set(data['by_language']['en']), {'event', 'description', 'date', 'location'})

    def test_draft_when_post_office_keeps_it(self):
        self.fake.campaign_state = 'draft'
        self.assertEqual(email.announce_event(self.event, 'https://th.example/', 'en'), 'post_office_draft')

    def test_without_lists_it_goes_to_the_users(self):
        site = SiteSettings.get_settings()
        site.post_office_announcement_lists = []
        site.save()
        self.assertEqual(email.announce_event(self.event, 'https://th.example/', 'en'), 'post_office_sent')
        (_m, _url, _k, payload), = self.fake.of('POST', '/campaigns')
        self.assertEqual(payload['lists'], ['town-hall-users'])

    def test_trigger_off_no_announcement(self):
        EmailTrigger.objects.filter(key='event_published').update(enabled=False)
        self.assertIsNone(email.announce_event(self.event, 'https://th.example/', 'en'))
        self.assertEqual(self.fake.of('POST', '/campaigns'), [])

    def test_publishing_says_where_it_went(self):
        from events.models import Event
        Event.objects.filter(pk=self.event.pk).update(published=False)
        self.client.force_login(self.staff)
        with mock.patch('base.push.announce_event'):
            response = self.client.post(reverse('console_event_publish', args=[self.event.pk]), follow=True)
        self.assertContains(response, 'Announcement sent through Post Office.')
        self.assertEqual(len(self.fake.of('POST', '/campaigns')), 1)

    def test_a_failure_is_shown_to_staff(self):
        from events.models import Event
        Event.objects.filter(pk=self.event.pk).update(published=False)
        self.fake.errors[('POST', '/campaigns')] = [post_office.PostOfficeError('Post Office returned 500: boom', 500)]
        self.client.force_login(self.staff)
        with mock.patch('base.push.announce_event'):
            response = self.client.post(reverse('console_event_publish', args=[self.event.pk]), follow=True)
        self.assertContains(response, 'The Post Office announcement failed')


class AnnouncementListsCardTests(PostOfficeConnectedCase):
    def setUp(self):
        super().setUp()
        self.fake.lists = [
            {'slug': 'parish-news', 'kind': 'campaign', 'name': {'en': 'Parish news', 'uk': 'Новини'}, 'owner': 'staff', 'members': 120},
            {'slug': 'town-hall-users', 'kind': 'app', 'name': {'en': 'Holy Parish users'}, 'owner': 'you', 'members': 2},
            {'slug': 'volunteer-news', 'kind': 'campaign', 'name': 'Volunteer news', 'owner': 'you', 'members': 0},
        ]
        self.client.force_login(self.staff)

    def test_the_card_offers_campaign_lists_only(self):
        response = self.client.get(reverse('console_settings_backend'))
        self.assertContains(response, 'Event announcements go to')
        self.assertContains(response, 'value="parish-news"')
        self.assertContains(response, 'value="volunteer-news"')
        self.assertNotContains(response, 'value="town-hall-users"')
        self.assertContains(response, 'Made by staff in Post Office')
        self.assertContains(response, 'event announcements go to Town Hall users only')
        self.assertNotContains(response, 'listmonk campaigns')

    def test_saving_the_ticked_lists(self):
        response = self.client.post(reverse('console_post_office_announcements'),
                                    {'lists': ['parish-news', 'made-up']})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SiteSettings.get_settings().post_office_announcement_lists, ['parish-news'])
        page = self.client.get(reverse('console_settings_backend'))
        self.assertRegex(page.content.decode(), r'value="parish-news"[^>]*checked')
        self.assertNotContains(page, "aren't sent through Post Office")

    def test_creating_a_list(self):
        self.client.post(reverse('console_post_office_announcements'), {'lists': ['parish-news'], 'new_list': 'Youth Events!'})
        (_m, url, _k, payload), = self.fake.of('PUT', '/lists/youth-events')
        self.assertEqual(payload, {'name': 'Youth Events!', 'kind': 'campaign'})
        self.assertEqual(SiteSettings.get_settings().post_office_announcement_lists, ['parish-news', 'youth-events'])

    def test_lists_that_cannot_load_say_why(self):
        self.fake.errors[('GET', '/lists')] = [post_office.PostOfficeError('Post Office unreachable', None)]
        response = self.client.get(reverse('console_settings_backend'))
        self.assertContains(response, "Post Office's lists couldn't be loaded")

    def test_when_listmonk_sends_the_card_says_so(self):
        connect_listmonk(email_service='listmonk')
        with mock.patch('base.listmonk.get_lists', return_value=[]):
            response = self.client.get(reverse('console_settings_backend'))
        self.assertContains(response, 'go out as listmonk campaigns')
        self.assertNotContains(response, 'Event announcements go to')


class NewsletterFormTests(PostOfficeConnectedCase):
    def choose(self, lists):
        site = SiteSettings.get_settings()
        site.post_office_announcement_lists = lists
        site.save()

    def test_the_form_shows_only_with_lists(self):
        self.assertNotContains(self.client.get(reverse('terms_of_service')), 'newsletter-form')
        self.choose(['parish-news'])
        self.assertContains(self.client.get(reverse('terms_of_service')), 'newsletter-form')

    def test_subscribing_sends_consent_and_the_wording(self):
        self.choose(['parish-news'])
        response = self.client.post(reverse('newsletter_subscribe'), {'email': 'visitor@example.org'},
                                    HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 204)
        (_m, _u, _k, payload), = self.fake.of('POST', '/subscribe')
        self.assertEqual(payload['email'], 'visitor@example.org')
        self.assertEqual(payload['lists'], ['parish-news'])
        self.assertIs(payload['consent'], True)
        self.assertEqual(payload['wording'], 'Join our list for local updates.')
        self.assertIn('Join our list for local updates.', self.client.get(reverse('terms_of_service')).content.decode())

    def test_no_lists_no_sign_up(self):
        self.client.post(reverse('newsletter_subscribe'), {'email': 'visitor@example.org'}, HTTP_HX_REQUEST='true')
        self.assertEqual(self.fake.of('POST', '/subscribe'), [])

    def test_a_failure_is_a_friendly_error(self):
        self.choose(['parish-news'])
        self.fake.errors[('POST', '/subscribe')] = [post_office.PostOfficeError('down', 503)]
        response = self.client.post(reverse('newsletter_subscribe'), {'email': 'visitor@example.org'}, follow=True)
        self.assertContains(response, 'We could not sign you up right now')


class EmailPreferencesTests(PostOfficeConnectedCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.volunteer)

    def test_account_settings_link_to_preferences(self):
        response = self.client.get(reverse('edit_profile'))
        self.assertContains(response, reverse('email_preferences'))
        response = self.client.get(reverse('email_preferences'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], 'https://post.example.org/p/abc123/')
        (_m, url, _k, _p), = self.fake.of('GET', '/preferences-link')
        self.assertTrue(url.endswith(f'/people/user_{self.volunteer.pk}/preferences-link'))

    def test_someone_post_office_does_not_know_yet_is_added_first(self):
        self.fake.errors[('GET', '/preferences-link')] = [post_office.PostOfficeError('who?', 404, 'unknown_person')]
        response = self.client.get(reverse('email_preferences'))
        self.assertEqual(response['Location'], 'https://post.example.org/p/abc123/')
        self.assertTrue(self.members())

    def test_failure_goes_back_with_a_message(self):
        self.fake.errors[('GET', '/preferences-link')] = [post_office.PostOfficeError('down', 503)]
        response = self.client.get(reverse('email_preferences'), follow=True)
        self.assertContains(response, "Your email preferences can&#x27;t be opened right now")

    def test_hidden_while_listmonk_sends(self):
        connect_listmonk(email_service='listmonk')
        self.assertNotContains(self.client.get(reverse('edit_profile')), reverse('email_preferences'))
        response = self.client.get(reverse('email_preferences'))
        self.assertEqual(response['Location'], reverse('edit_profile'))
        self.assertEqual(self.fake.of('GET', '/preferences-link'), [])


class PushTests(PostOfficeConnectedCase):
    """Town Hall's Notifications channel in Post Office: set up once, members follow devices, signed deliveries."""

    def add_device(self, user, n=1):
        from base.models import PushSubscription
        return PushSubscription.objects.create(user=user, endpoint=f'https://push.example/{n}', p256dh='k', auth='a')

    def test_a_device_makes_its_owner_a_member_and_removing_it_takes_them_off(self):
        with self.captureOnCommitCallbacks(execute=True):
            device = self.add_device(self.volunteer)
        (_m, url, _k, body), = self.fake.of('PUT', '/push-apps/notifications')
        self.assertEqual(body['list'], 'town-hall-users')  # a channel of the users list, not a list of its own
        self.assertEqual((body['label'], body['endpoint']), ('Notifications', '/post-office/v1/push'))
        self.assertEqual(crypto.decrypt(PostOfficeConnection.objects.get().push_secret_encrypted), 's' * 43)
        self.assertEqual(len(self.fake.of('PUT', f'/push-apps/notifications/members/user_{self.volunteer.pk}')), 1)
        with self.captureOnCommitCallbacks(execute=True):
            device.delete()
        self.assertEqual(len(self.fake.of('DELETE', f'/push-apps/notifications/members/user_{self.volunteer.pk}')), 1)
        self.assertEqual(len(self.fake.of('PUT', '/push-apps/notifications')), 1)  # set up once per connection

    def test_a_channel_gone_in_post_office_is_set_up_again(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.add_device(self.volunteer)
        member = f'/push-apps/notifications/members/user_{self.volunteer.pk}'
        self.fake.errors[('PUT', member)] = [post_office.PostOfficeError('no', 404, 'unknown_audience')]
        post_office.sync_push(self.volunteer.pk)
        self.assertEqual(len(self.fake.of('PUT', '/push-apps/notifications')), 2)
        self.assertEqual(len(self.fake.of('PUT', member)), 3)  # first sync, refused, then again

    def post(self, body, secret='s' * 43):
        import hashlib
        import hmac
        raw = json.dumps(body).encode()
        signature = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.post('/post-office/v1/push', raw, content_type='application/json',
                                HTTP_X_POSTOFFICE_SIGNATURE=signature)

    def test_a_signed_batch_goes_to_each_persons_devices(self):
        self.assertEqual(self.post({'audience': 'notifications', 'messages': []}).status_code, 403)  # not set up yet
        PostOfficeConnection.objects.update(push_secret_encrypted=crypto.encrypt('s' * 43))
        device = self.add_device(self.volunteer)
        body = {'audience': 'notifications', 'idempotency_key': 'cmp_3:push:1', 'messages': [
            {'external_id': f'user_{self.volunteer.pk}', 'title': 'Holy Parish', 'body': 'Food drive Saturday', 'url': ''},
            {'external_id': f'user_{self.staff.pk}', 'title': 'Holy Parish', 'body': 'Food drive Saturday', 'url': ''},
        ]}
        sent = []
        with mock.patch('base.push.send', lambda sub, note: sent.append((sub.pk, note)) or True):
            response = self.post(body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'accepted': [f'user_{self.volunteer.pk}'], 'rejected': [f'user_{self.staff.pk}']})
            self.assertEqual(sent, [(device.pk, {'title': 'Holy Parish', 'body': 'Food drive Saturday', 'url': '/'})])
            self.assertEqual(self.post(body).json()['accepted'], [f'user_{self.volunteer.pk}'])  # a retry
            self.assertEqual(len(sent), 1)
        self.assertEqual(self.post(body, secret='wrong').status_code, 401)

    def test_their_notifications_box_in_post_office_holds_back_every_device(self):
        """Unticked on Post Office's preferences page: Town Hall's own pushes (shift reminders and the
        like) skip all their devices until they tick it again; the account page says why."""
        from base import push
        from base.models import Profile
        PostOfficeConnection.objects.update(push_secret_encrypted=crypto.encrypt('s' * 43))
        self.add_device(self.volunteer)
        ident = f'user_{self.volunteer.pk}'
        self.assertEqual(self.post({'type': 'preferences', 'audience': 'notifications', 'idempotency_key': 'pref_1',
                                    'people': [{'external_id': ident, 'push': 'off'}]}).status_code, 200)
        self.assertTrue(Profile.objects.get(user=self.volunteer).post_office_push_off)
        self.volunteer.refresh_from_db()
        with mock.patch('base.push.is_on', return_value=True), mock.patch('base.push.run_after_commit') as run:
            push.notify('shift_reminder', self.volunteer, {})
            run.assert_not_called()
        self.client.force_login(self.volunteer)
        self.assertContains(self.client.get(reverse('edit_profile')), 'none of your devices gets them')

        # Ticked again there (or a member PUT answers "on"): their devices get them again.
        self.fake.calls.clear()
        with self.captureOnCommitCallbacks(execute=True):
            post_office.sync_push(self.volunteer.pk)
        self.assertFalse(Profile.objects.get(user=self.volunteer).post_office_push_off)
        self.volunteer.refresh_from_db()
        with mock.patch('base.push.is_on', return_value=True), mock.patch('base.push.run_after_commit') as run:
            push.notify('shift_reminder', self.volunteer, {})
            run.assert_called_once()


class ThrottleTests(PostOfficeTestCase):
    """Post Office answers 429 past 60 requests a second: wait a second and continue (INTEGRATION.md)."""

    def test_a_throttled_call_waits_and_tries_again(self):
        throttled = post_office.PostOfficeError('slow down', 429, 'throttled')
        with mock.patch('base.post_office._http_once', side_effect=[throttled, {'ok': True}]) as once, \
                mock.patch('base.post_office.time.sleep') as sleep:
            self.assertEqual(post_office._http('GET', 'https://post.example.org/api/v1/lists', 'k'), {'ok': True})
        self.assertEqual(once.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_it_gives_up_after_a_few_tries_and_other_errors_are_not_retried(self):
        throttled = post_office.PostOfficeError('slow down', 429, 'throttled')
        with mock.patch('base.post_office._http_once', side_effect=throttled) as once, \
                mock.patch('base.post_office.time.sleep'):
            with self.assertRaises(post_office.PostOfficeError):
                post_office._http('GET', 'https://post.example.org/api/v1/lists', 'k')
        self.assertEqual(once.call_count, post_office.THROTTLE_RETRIES + 1)
        with mock.patch('base.post_office._http_once', side_effect=post_office.PostOfficeError('no', 403)) as once:
            with self.assertRaises(post_office.PostOfficeError):
                post_office._http('GET', 'https://post.example.org/api/v1/lists', 'k')
        self.assertEqual(once.call_count, 1)
