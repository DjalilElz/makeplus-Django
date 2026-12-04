"""
Replaces filler names ("N.A." / "Dr." from an imported list) on accounts
whose owner later registered with their real name through a registration
form. Before the fix in get_or_create_user_by_email, the form reused the
imported account as-is, so the badge, caisse and attestation kept showing
"N.A. Dr.".

Only placeholder parts are replaced; a real name is never touched. The
name comes from the person's most recent completed form registration.

Dry run by default:  manage.py fix_placeholder_names [--event <uuid>]
Write the changes:   manage.py fix_placeholder_names --apply
"""
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.db.models import Q

from dashboard.models_form import FormSubmission
from events.form_validation_service import PLACEHOLDER_NAMES, _fill_placeholder_names, _is_placeholder_name
from events.models import FormRegistrationVerification


def _real_name_from_forms(email):
    """(first_name, last_name) typed on the person's latest registration
    form, or None when every form they filled carried filler too."""
    sources = [
        v.form_data for v in FormRegistrationVerification.objects
        .filter(email__iexact=email, is_used=True).order_by('-created_at').only('form_data')[:10]
    ] + [
        s.data for s in FormSubmission.objects
        .filter(email__iexact=email).order_by('-submitted_at').only('data')[:10]
    ]
    for data in sources:
        if not isinstance(data, dict):
            continue
        first, last = str(data.get('first_name') or '').strip(), str(data.get('last_name') or '').strip()
        if not _is_placeholder_name(first) or not _is_placeholder_name(last):
            return first, last
    return None


class Command(BaseCommand):
    help = 'Replace "N.A." / "Dr." filler names with the name typed on a registration form'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the changes (default: dry run)')
        parser.add_argument('--event', help='Only accounts registered to this event id')

    def handle(self, *args, **options):
        names = Q()
        for value in PLACEHOLDER_NAMES - {''}:
            names |= Q(first_name__iexact=value) | Q(last_name__iexact=value)
        users = User.objects.filter(names).exclude(email='')
        if options['event']:
            users = users.filter(participant_profile__registrations__event_id=options['event']).distinct()

        fixed = skipped = 0
        for user in list(users):
            found = _real_name_from_forms(user.email)
            if not found:
                skipped += 1
                continue
            before = f'{user.first_name} {user.last_name}'.strip()
            if options['apply']:
                _fill_placeholder_names(user, *found)
                after = f'{user.first_name} {user.last_name}'.strip()
            else:
                after = ' '.join(
                    (new.strip() if _is_placeholder_name(old) and not _is_placeholder_name(new) else old)
                    for old, new in ((user.first_name, found[0]), (user.last_name, found[1]))
                ).strip()
            if after == before:
                skipped += 1
                continue
            fixed += 1
            self.stdout.write(f'  {user.email}: "{before}" -> "{after}"')

        mode = 'Updated' if options['apply'] else 'Would update (dry run, add --apply)'
        self.stdout.write(self.style.SUCCESS(f'{mode}: {fixed} account(s); left as is: {skipped}'))
