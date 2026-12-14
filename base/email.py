"""Sending email through Post Office or listmonk.

``service()`` says which: the one chosen in Organization > Backend if it's connected, else
whichever is connected (Post Office first), else none (emails are printed in the console).
Campaigns ("New event published") go through the same service: a Post Office campaign to the
lists picked on the Backend card, or a listmonk campaign.

Views call ``notify(trigger, user, data)`` for an app event (base/triggers.py). The
wording lives in the listmonk template for that trigger and the recipient's language,
so views pass data only. Anything sent through Django's own mail API (the console's
"Send test email", say) goes out with the "system" trigger's template.
"""
import threading

from django.conf import settings
from django.core.mail import EmailMessage
from django.core.mail.backends.base import BaseEmailBackend
from django.core.mail.backends.console import EmailBackend as ConsoleBackend
from django.db import connection, transaction
from django.urls import reverse
from django.utils import formats, timezone, translation
from django.utils.html import linebreaks, urlize

from . import email_templates, listmonk, post_office, push, triggers
from .models import EmailTemplate, SiteSettings


def text_to_html(text):
    return linebreaks(urlize(text, autoescape=True))


def template_for(trigger, lang):
    """The listmonk template ID for ``trigger`` in ``lang``, else in the default language."""
    rows = dict(EmailTemplate.objects.filter(trigger=trigger).values_list('language', 'template_id'))
    return rows.get(lang) or rows.get(settings.LANGUAGE_CODE) or next(iter(rows.values()), None)


POST_OFFICE, LISTMONK = 'post_office', 'listmonk'


def service():
    """'post_office', 'listmonk' or None: what sends emails now."""
    choice = SiteSettings.get_settings().email_service
    if choice == LISTMONK and listmonk.is_configured():
        return LISTMONK
    if post_office.is_connected():
        return POST_OFFICE
    if listmonk.is_configured():
        return LISTMONK
    return None


def newsletter_lists():
    """Where the footer newsletter form signs people up: Post Office's announcement lists while
    it sends, else the listmonk lists picked for "New event published". Empty hides the form."""
    sender = service()
    if sender == POST_OFFICE:
        return post_office.announcement_lists()
    if sender == LISTMONK:
        return listmonk.newsletter_lists()
    return []


def deliver(trigger, emails, data, lang=None, user=None):
    """Send now with ``trigger``'s template. With no email service, print the data instead."""
    site = SiteSettings.get_settings()
    data = {'org': site.company_name, **data}
    sender = service()
    if sender == POST_OFFICE:
        for email in emails:
            post_office.send(trigger, post_office.recipient(email, user if len(emails) == 1 else None, lang), data)
        return
    if sender is None:
        message = EmailMessage(
            f'[{trigger}] {triggers.BY_KEY[trigger].label}',
            '\n'.join(f'{key}: {value}' for key, value in data.items()), None, emails)
        message.listmonk_kind, message.listmonk_data = trigger, data
        message.send()
        return
    template = template_for(trigger, lang or settings.LANGUAGE_CODE)
    if not template:  # a trigger added by an update since listmonk was connected
        listmonk.seed_templates(keys=[trigger])
        template = template_for(trigger, lang or settings.LANGUAGE_CODE)
    if not template:
        raise listmonk.ListmonkError(
            f'No listmonk template for "{trigger}". Use "Re-create missing templates" in Communication > Email.')
    listmonk.send_tx(template, emails, data, from_email=site.default_from_email or None)


def notify(trigger, user, data=None):
    """Email ``user`` about an app event, if that trigger is switched on in
    Communication > Email, in the language they last used the site in. Events with a
    push category (base/push.py) also go to the devices they turned notifications on
    for, if that category is on in Communication > Notifications.

    With Post Office or listmonk, the email is sent in the background after the transaction
    commits, so a slow or offline server never holds up the request.
    """
    data = {'name': user.first_name or user.username, **(data or {})}
    push.notify(trigger, user, data)
    if not user.email or not triggers.setting(trigger)[0]:
        return
    profile = getattr(user, 'profile', None)
    lang = (profile and profile.language) or settings.LANGUAGE_CODE
    if service() is None:
        deliver(trigger, [user.email], data, lang)
        return
    transaction.on_commit(lambda: threading.Thread(
        target=_deliver_in_background, args=(trigger, user.email, data, lang),
        kwargs={'user_id': user.pk}, daemon=True).start())


def _deliver_in_background(trigger, email, data, lang, user_id=None):
    from django.contrib.auth.models import User

    try:
        user = User.objects.filter(pk=user_id).select_related('profile').first() if user_id else None
        deliver(trigger, [email], data, lang, user=user)
    except listmonk.ListmonkError as exc:
        print(f'[listmonk] Could not send "{trigger}" email to {email}: {exc}')
    except post_office.PostOfficeError as exc:
        print(f'[post office] Could not send "{trigger}" email to {email}: {exc}')
    finally:
        connection.close()


def send_welcome_email(request, user):
    """'Account created' email, for sign-ups and volunteers added in the console."""
    notify('welcome', user, {
        'link': request.build_absolute_uri(reverse('explore_opportunities')),
        'id_code': user.profile.id_code,
    })


def announce_event(event, link, lang):
    """'New event published', when the trigger is on.

    Through Post Office: a campaign to the announcement lists picked on the Backend card, in
    every language (base/post_office.py). Returns 'post_office_sent', or 'post_office_draft' when
    Post Office kept it as a draft (no newsletter sender yet...), or None with no lists.

    Through listmonk: a visual campaign to "Town Hall users" (plus any lists staff added),
    built from the trigger's visual template in ``lang``. Returns 'sent' or 'draft'.

    None when the trigger is off or no service sends. Raises ListmonkError / PostOfficeError
    so staff see what went wrong.
    """
    enabled, auto_send, extra_lists = triggers.setting('event_published')
    sender = service()
    if not enabled or sender is None:
        return None
    if sender == POST_OFFICE:
        lists = post_office.announcement_lists()
        if not lists:
            return None
        answer = post_office.announce_event(event, link, lists)
        return 'post_office_draft' if answer.get('state') == 'draft' else 'post_office_sent'
    site = SiteSettings.get_settings()
    if not site.listmonk_list_id:
        raise listmonk.ListmonkError('The "Town Hall users" list is missing. Save Organization > Backend to create it.')
    template_id = template_for('event_published', lang)
    if not template_id:
        raise listmonk.ListmonkError('No template for "New event published". Re-create it in Communication > Email.')
    template = listmonk.api('GET', f'/templates/{template_id}')
    if template.get('type') != 'campaign_visual' or not template.get('body_source'):
        raise listmonk.ListmonkError(f'"{template.get("name")}" is not a visual campaign template.')

    image_url = listmonk.upload_file(event.image) if event.image else ''
    with translation.override(lang):
        subject = str(triggers.BY_KEY['event_published'].subject) % {'event': event.title}
        date = formats.date_format(timezone.localtime(event.start_date), 'DATETIME_FORMAT')
    body, source = email_templates.fill_event(template, {
        '[event_title]': event.title,
        '[event_date]': date,
        '[event_location]': event.full_location,
        '[event_description]': event.description,
    }, link, image_url)
    lists = [site.listmonk_list_id] + [i for i in extra_lists if i != site.listmonk_list_id]
    listmonk.create_visual_campaign(event.title, subject, body, source, lists, send=auto_send)
    return 'sent' if auto_send else 'draft'


class ListmonkEmailBackend(BaseEmailBackend):
    """Django mail backend for messages sent with ``send_mail`` and friends: they go
    through the email service (Post Office or listmonk) with the "system" template, which
    shows the message as-is.

    Prints emails to the server console when neither is connected.
    """

    def send_messages(self, email_messages):
        if service() is None:
            return ConsoleBackend(fail_silently=self.fail_silently).send_messages(email_messages)
        sent = 0
        for message in email_messages:
            html = next((content for content, mimetype in getattr(message, 'alternatives', ())
                         if mimetype == 'text/html'), None) or text_to_html(message.body)
            try:
                deliver('system', message.recipients(), {
                    'subject': message.subject, 'body': message.body, 'html': html,
                }, translation.get_language())
            except (listmonk.ListmonkError, post_office.PostOfficeError):
                if not self.fail_silently:
                    raise
            else:
                sent += 1
        return sent
