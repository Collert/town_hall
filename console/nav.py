"""
The console rail: sections (groups) and their pages, in the shared Hamlet admin-rail style (Pavilion's AdminRail).

Each page lists the url names it owns: an exact name, or a prefix ending in '*'. The group holding the current page
is open. A group with a single page is a plain link (no chevron, no page list). Badges are counts shown as a pill;
a group's badge is the sum of its pages' badges.
"""
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

# (group id, label, short label for the portrait bottom bar, Material Symbols icon, [(page id, label, url name, owned url names)])
MENU = [
    ('home', _('Admin Home'), _('Home'), 'space_dashboard', [
        ('dashboard', _('Admin Home'), 'console_dashboard', ['console_dashboard']),
    ]),
    ('events', _('Events'), _('Events'), 'calendar_month', [
        ('planner', _('Event Planner'), 'console_events', [
            'console_event*', 'console_add_role_slots', 'console_slot_*', 'console_delete_slot', 'console_chain_*',
            'console_area_*', 'console_invite_*', 'console_monitor_*', 'console_manual_check_in',
            'console_export_shift_log', 'console_task_*',
        ]),
        ('venues', _('Venues'), 'console_venues', ['console_venue*']),
    ]),
    ('people', _('People'), _('People'), 'group', [
        ('volunteers', _('Volunteer Pool'), 'console_volunteers', [
            'console_volunteer*', 'console_export_volunteers', 'console_message_volunteer', 'console_adjust_points',
            'console_skill_search', 'console_skill_chip',
        ]),
        ('roles', _('Role Directory'), 'console_roles', ['console_role*']),
    ]),
    ('training', _('Training'), _('Training'), 'school', [
        ('modules', _('Training Modules'), 'console_modules', [
            'console_module*', 'console_lesson_*', 'console_quiz_*', 'console_question_*', 'console_move_item',
            'console_markdown_preview',
        ]),
        ('certificates', _('Certificates'), 'console_certificates', ['console_certificate*', 'console_doc_row']),
        ('submissions', _('Submissions'), 'console_verifications', ['console_verification*']),
    ]),
    ('communication', _('Communication'), _('Messages'), 'forum', [
        ('email', _('Email'), 'console_communication_email', ['console_communication_email', 'console_listmonk_*']),
        ('notifications', _('Notifications'), 'console_communication_notifications',
         ['console_communication_notifications', 'console_push_*']),
    ]),
    ('organization', _('Organization'), _('Settings'), 'tune', [
        ('identity', _('Identity'), 'console_settings', ['console_settings', 'console_auto_translate']),
        ('home_page', _('Home Page'), 'console_settings_home', ['console_settings_home']),
        ('levels', _('Levels'), 'console_settings_levels', ['console_settings_levels']),
        ('skills', _('Skills'), 'console_settings_skills', ['console_settings_skill*']),
        ('points', _('Points'), 'console_settings_points', ['console_settings_points']),
        ('region', _('Region'), 'console_settings_region', ['console_settings_region']),
        ('backend', _('Backend'), 'console_settings_backend', [
            'console_settings_backend', 'console_settings_test_*', 'console_belltower_*', 'console_mcp_*',
            'console_post_office_*', 'console_email_service', 'console_restart*',
        ]),
        ('api', _('API'), 'console_settings_api', ['console_settings_api*']),
    ]),
]


def _owns(patterns, url_name):
    for pattern in patterns:
        if pattern.endswith('*'):
            if url_name.startswith(pattern[:-1]):
                return True
        elif url_name == pattern:
            return True
    return False


def badges():
    """{page id: count}: certificate documents waiting for review."""
    from education.models import UserCertification
    pending = UserCertification.objects.filter(verified=False, rejected=False, files__isnull=False).distinct().count()
    return {'submissions': pending}


def rail(url_name):
    """The rail's groups and pages for the page at `url_name` (request.resolver_match.url_name)."""
    url_name = url_name or ''
    counts = badges()
    groups = []
    for group_id, label, short, icon, pages in MENU:
        items = [{
            'id': page_id, 'label': page_label, 'url': reverse(page_url),
            'current': _owns(owned, url_name), 'badge': counts.get(page_id, 0),
        } for page_id, page_label, page_url, owned in pages]
        groups.append({
            'id': group_id, 'label': label, 'short': short, 'icon': icon, 'url': items[0]['url'], 'items': items,
            'single': len(items) == 1,
            'open': any(item['current'] for item in items),
            'badge': sum(item['badge'] for item in items),
        })
    return groups
