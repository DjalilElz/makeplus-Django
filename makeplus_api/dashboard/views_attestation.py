"""
Attestation (certificate) generation views: admin uploads/configures a
per-event template, picks recipients, and the system generates + e-mails
a personalized PDF to each of them.
"""
import json
from types import SimpleNamespace

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db.models import Q, Count
from django.http import JsonResponse, HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache

from events.models import Event, Participant, ParticipantEventRegistration
from .models_attestation import AttestationTemplate, AttestationSendLog, AttestationEmailTemplate, FONT_FILES
from .views import is_staff_user

BATCH_SIZE = 10

# A4 at 300 dpi: plenty for a printed certificate. Larger uploads are
# scaled down to this before storing.
TEMPLATE_MAX_SIDE = 3508


def _optimized_template_image(upload):
    """
    The uploaded certificate background re-encoded as a high-quality JPEG,
    at most A4/300 dpi. A raw designer PNG is often 5-20 MB, and the
    production media storage (cPanel over HTTP) is slow: uploading such a
    file could exceed its timeout and leave the "Enregistrer" button
    spinning, and every attestation sent later had to download it again.
    The text positions are fractions of the image and the preview scales
    font sizes from the stored image itself, so nothing else changes.
    Returns None if the file isn't a readable image.
    """
    import io
    import os
    from django.core.files.base import ContentFile
    from PIL import Image, ImageOps

    try:
        img = Image.open(upload)
        img = ImageOps.exif_transpose(img)
    except Exception:
        return None
    if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
        img = img.convert('RGBA')
        background = Image.new('RGB', img.size, 'white')
        background.paste(img, mask=img.split()[-1])
        img = background
    else:
        img = img.convert('RGB')
    img.thumbnail((TEMPLATE_MAX_SIDE, TEMPLATE_MAX_SIDE), Image.LANCZOS)
    buffer = io.BytesIO()
    img.save(buffer, format='JPEG', quality=90, optimize=True)
    base = os.path.splitext(os.path.basename(upload.name or ''))[0] or 'attestation'
    return ContentFile(buffer.getvalue(), name=f'{base}.jpg')


def _parse_fraction(post_data, key, default=0.5):
    try:
        return float(post_data.get(key, default))
    except (TypeError, ValueError):
        return default


def _parse_align(post_data, key, default='center'):
    value = post_data.get(key, default)
    return value if value in dict(AttestationTemplate.ALIGN_CHOICES) else default


def _parse_font_size(post_data, key, default):
    try:
        return max(8, min(300, int(post_data.get(key, default))))
    except (TypeError, ValueError):
        return default


def _parse_width(post_data, key, default=0.8):
    """Wrapping box width, sent by the page as a percentage (10-100)."""
    try:
        return max(0.1, min(1.0, float(post_data.get(key)) / 100))
    except (TypeError, ValueError):
        return default


def _parse_lines(post_data, key, default):
    try:
        return max(1, min(10, int(post_data.get(key, default))))
    except (TypeError, ValueError):
        return default


SAMPLE_POSTER_TITLE = (
    "Évaluation de la prise en charge multidisciplinaire des patients atteints de "
    "pathologies chroniques dans les services hospitaliers universitaires"
)
SAMPLE_CO_AUTHORS = (
    "Amine Kaci, Sarah Belkacem, Yacine Meziane, Nadia Haddad, Karim Bouzid, "
    "Lina Cherif, Mehdi Saadi, Rym Touati"
)


def eposter_preview_samples(event):
    """
    Texts for the ePoster preview: the event's own longest accepted poster
    title and its submission with the most co-authors, so the organizer
    positions the blocks against the worst real case. Falls back to long
    sample texts when the event has no accepted ePoster yet.
    """
    from .attestation_service import format_co_authors, poster_title, eposter_final_submissions
    from .models_eposter import ScientificContributionSubmission
    title, co_authors = '', ''
    submissions = list(ScientificContributionSubmission.objects.filter(
        event=event, type_participation='e_poster', status='accepted',
    ).only('titre_travail', 'auteurs')) + list(eposter_final_submissions(event).only('titre', 'co_auteurs'))
    for sub in submissions:
        if len(poster_title(sub)) > len(title):
            title = poster_title(sub)
        authors = format_co_authors(sub)
        if len(authors) > len(co_authors):
            co_authors = authors
    return title or SAMPLE_POSTER_TITLE, co_authors or SAMPLE_CO_AUTHORS


def _parse_template_fields_from_post(post_data):
    """
    Shared field parsing/validation for the settings form -- used both
    when actually saving the template and when building a throwaway,
    unsaved preview object straight from the same submitted form (see
    attestation_preview_pdf). Never raises; falls back to safe defaults
    for anything missing or invalid.

    Covers all three independently-positioned text elements (name,
    ePoster title, ePoster co-authors) -- font_choice/font_weight/
    font_color stay shared across all three for one consistent
    certificate typography, matching the model.
    """
    font_choice = post_data.get('font_choice', 'playfair')
    if font_choice not in dict(AttestationTemplate.FONT_CHOICES):
        font_choice = 'playfair'

    font_weight = post_data.get('font_weight', 'regular')
    if font_weight not in dict(AttestationTemplate.WEIGHT_CHOICES):
        font_weight = 'regular'

    font_color = post_data.get('font_color', '#000000').strip()
    if not (len(font_color) == 7 and font_color.startswith('#')):
        font_color = '#000000'

    return {
        'text_x': _parse_fraction(post_data, 'text_x'),
        'text_y': _parse_fraction(post_data, 'text_y'),
        'text_align': _parse_align(post_data, 'text_align'),
        'font_size': _parse_font_size(post_data, 'font_size', 60),

        'title_x': _parse_fraction(post_data, 'title_x'),
        'title_y': _parse_fraction(post_data, 'title_y', 0.65),
        'title_align': _parse_align(post_data, 'title_align'),
        'title_font_size': _parse_font_size(post_data, 'title_font_size', 30),
        'title_max_width': _parse_width(post_data, 'title_max_width'),
        'title_max_lines': _parse_lines(post_data, 'title_max_lines', 2),

        'co_authors_x': _parse_fraction(post_data, 'co_authors_x'),
        'co_authors_y': _parse_fraction(post_data, 'co_authors_y', 0.78),
        'co_authors_align': _parse_align(post_data, 'co_authors_align'),
        'co_authors_font_size': _parse_font_size(post_data, 'co_authors_font_size', 20),
        'co_authors_max_width': _parse_width(post_data, 'co_authors_max_width'),
        'co_authors_max_lines': _parse_lines(post_data, 'co_authors_max_lines', 3),

        'font_choice': font_choice,
        'font_weight': font_weight,
        'font_color': font_color,
    }


@never_cache
@login_required
@user_passes_test(is_staff_user)
def attestation_settings(request, event_id):
    """
    Upload/configure the event's attestation template: background image,
    where the participant's name goes on it (as a fraction of the
    image's own width/height, set by clicking the preview in the
    template), font, size, and color.
    """
    event = get_object_or_404(Event, id=event_id)
    template = AttestationTemplate.objects.filter(event=event).first()

    if request.method == 'POST':
        image_file = request.FILES.get('template_image')

        if not template and not image_file:
            messages.error(request, "Veuillez sélectionner une image pour le modèle d'attestation.")
            return redirect('dashboard:attestation_settings', event_id=event.id)

        if not template:
            template = AttestationTemplate(event=event, created_by=request.user)

        if image_file:
            optimized = _optimized_template_image(image_file)
            if optimized is None:
                messages.error(request, "Ce fichier n'est pas une image lisible. Choisissez un PNG ou un JPG.")
                return redirect('dashboard:attestation_settings', event_id=event.id)
            template.template_image = optimized

        for field, value in _parse_template_fields_from_post(request.POST).items():
            setattr(template, field, value)
        template.auto_send_on_presence = request.POST.get('auto_send_on_presence') == 'on'
        template.include_eposter_details = request.POST.get('include_eposter_details') == 'on'

        from django.db import transaction
        try:
            # Own savepoint: requests run inside a transaction, and a failed
            # upload must not leave it broken for the redirect/message below.
            with transaction.atomic():
                template.save()
        except Exception as e:
            import logging
            logging.getLogger(__name__).exception("[ATTESTATION] template save failed for event %s: %s", event.id, e)
            messages.error(
                request,
                "L'image n'a pas pu être enregistrée (stockage injoignable ou trop lent). Réessayez dans un instant."
            )
            return redirect('dashboard:attestation_settings', event_id=event.id)
        messages.success(request, "Modèle d'attestation enregistré.")
        return redirect('dashboard:attestation_settings', event_id=event.id)

    context = {
        'event': event,
        'template': template,
        'font_choices': AttestationTemplate.FONT_CHOICES,
        'weight_choices': AttestationTemplate.WEIGHT_CHOICES,
        'align_choices': AttestationTemplate.ALIGN_CHOICES,
    }
    if template:
        context['sample_title'], context['sample_co_authors'] = eposter_preview_samples(event)
    return render(request, 'dashboard/attestation/settings.html', context)


@never_cache
@login_required
@user_passes_test(is_staff_user)
def attestation_preview_pdf(request, event_id):
    """
    Renders a real sample PDF using the exact same Pillow pipeline as
    real sends -- submitted as a POST from the settings form itself
    (via formaction/formtarget="_blank" on the "Aperçu PDF" button, see
    the template) so it reflects whatever is CURRENTLY in the form,
    even unsaved changes, rather than only the last-saved template.

    That mismatch was the actual bug reported: the live click-to-position
    preview shows wherever you just clicked, but a plain link to this
    view always regenerated from the last SAVED position -- so clicking
    a new spot and previewing without saving first compared two
    different templates and looked "wrong" without anything really
    being broken.
    """
    event = get_object_or_404(Event, id=event_id)
    saved_template = AttestationTemplate.objects.filter(event=event).first()

    if request.method != 'POST':
        if not saved_template:
            messages.error(request, "Enregistrez d'abord un modèle d'attestation avant de prévisualiser.")
            return redirect('dashboard:attestation_settings', event_id=event.id)
        preview = saved_template
    else:
        image_file = request.FILES.get('template_image')
        if not image_file and not saved_template:
            messages.error(request, "Choisissez une image avant de prévisualiser.")
            return redirect('dashboard:attestation_settings', event_id=event.id)

        fields = _parse_template_fields_from_post(request.POST)
        preview = SimpleNamespace(
            template_image=image_file or saved_template.template_image,
            font_file_name=lambda: FONT_FILES[fields['font_choice']],
            **fields,
        )

    # The settings page previews both profiles (participant/ePoster) from
    # the same unsaved form state -- eposter_preview=1 requests the
    # ePoster sample text so the title/co-authors positions actually show
    # something; a plain participant preview passes neither.
    is_eposter_preview = request.POST.get('eposter_preview') == '1' if request.method == 'POST' else False

    from .attestation_service import generate_attestation_pdf
    sample_title, sample_co_authors = eposter_preview_samples(event) if is_eposter_preview else (None, None)
    try:
        pdf_bytes = generate_attestation_pdf(
            preview,
            "Jean Dupont",
            poster_title=sample_title,
            co_authors_text=sample_co_authors,
        )
    except Exception as e:
        messages.error(request, f"Erreur lors de la génération de l'aperçu : {e}")
        return redirect('dashboard:attestation_settings', event_id=event.id)

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = 'inline; filename="apercu_attestation.pdf"'
    return response


@never_cache
@login_required
@user_passes_test(is_staff_user)
def attestation_send(request, event_id):
    """
    Recipient picker (GET) and the two-phase send flow (POST):
    - action=start: create pending AttestationSendLog rows for the
      selected participants, show the progress page.
    - action=batch: process the next BATCH_SIZE pending rows for this
      event and report progress as JSON, mirroring campaign_send's
      batching so a large participant list can't time out a single
      request.
    """
    event = get_object_or_404(Event, id=event_id)
    template = AttestationTemplate.objects.filter(event=event).first()

    if not template:
        messages.error(request, "Configurez d'abord un modèle d'attestation pour cet événement.")
        return redirect('dashboard:attestation_settings', event_id=event.id)

    if request.method == 'POST' and request.POST.get('action') == 'start':
        participant_ids = request.POST.getlist('participant_ids')
        final_ids = set(request.POST.getlist('final_ids'))
        if not participant_ids and not final_ids:
            messages.error(request, "Veuillez sélectionner au moins un destinataire.")
            return redirect('dashboard:attestation_send', event_id=event.id)

        participants = Participant.objects.filter(
            id__in=participant_ids,
            registrations__event=event,
        ).distinct()

        # Unlike campaign_send (whose recipient rows already exist as
        # 'pending' before a send is ever started, so re-running is
        # naturally a resume), this used to bulk_create a fresh 'pending'
        # row per participant every time -- so closing the progress tab
        # partway through a large send (closer to certain the bigger the
        # list is) and clicking "send" again re-queued everyone, including
        # people who'd already received their PDF, sending it twice.
        # Now: skip anyone already sent/pending, and retry (not duplicate)
        # anyone whose last attempt failed.
        existing_by_participant = {
            log.participant_id: log
            for log in AttestationSendLog.objects.filter(event=event, participant__in=participants)
        }

        # "Renvoyer même si déjà envoyée": an explicit opt-in to send a
        # fresh attestation to people who already received one (e.g. after
        # a corrected template). Never applies to a send still in progress.
        resend = request.POST.get('resend') == '1'

        new_logs = []
        retried = 0
        already_in_progress = 0
        for p in participants:
            existing = existing_by_participant.get(p.id)
            if existing is None:
                new_logs.append(AttestationSendLog(event=event, participant=p, status='pending', sent_by=request.user))
            elif existing.status == 'failed' or (resend and existing.status == 'sent'):
                existing.status = 'pending'
                existing.error_message = ''
                existing.sent_by = request.user
                existing.sent_at = timezone.now()
                existing.save(update_fields=['status', 'error_message', 'sent_by', 'sent_at'])
                retried += 1
            else:
                already_in_progress += 1

        # ePoster presenters known only from the final submission form.
        from .attestation_service import unique_eposter_final_submissions
        finals = [f for f in unique_eposter_final_submissions(event) if str(f.id) in final_ids]
        existing_by_final = {
            log.final_submission_id: log
            for log in AttestationSendLog.objects.filter(event=event, final_submission__in=finals)
        }
        for f in finals:
            existing = existing_by_final.get(f.id)
            if existing is None:
                new_logs.append(AttestationSendLog(event=event, final_submission=f, status='pending', sent_by=request.user))
            elif existing.status == 'failed' or (resend and existing.status == 'sent'):
                existing.status = 'pending'
                existing.error_message = ''
                existing.sent_by = request.user
                existing.sent_at = timezone.now()
                existing.save(update_fields=['status', 'error_message', 'sent_by', 'sent_at'])
                retried += 1
            else:
                already_in_progress += 1

        AttestationSendLog.objects.bulk_create(new_logs)
        total = len(new_logs) + retried

        if already_in_progress:
            messages.info(
                request,
                f"{already_in_progress} destinataire(s) avaient déjà reçu leur attestation (ou étaient déjà en cours d'envoi) et ont été ignorés."
            )

        if total == 0:
            messages.warning(request, "Tous les destinataires sélectionnés ont déjà reçu leur attestation.")
            return redirect('dashboard:attestation_send', event_id=event.id)

        return render(request, 'dashboard/attestation/send_progress.html', {
            'event': event,
            'total': total,
        })

    if request.method == 'POST' and request.POST.get('action') == 'batch':
        pending_qs = AttestationSendLog.objects.filter(event=event, status='pending').select_related(
            'participant__user', 'final_submission')
        batch = list(pending_qs[:BATCH_SIZE])

        if not batch:
            return JsonResponse({'success': True, 'done': True, 'sent_this_batch': 0, 'failed_this_batch': 0, 'remaining': 0})

        from .attestation_service import send_attestation_for_log

        sent_count = 0
        failed_count = 0
        for log in batch:
            success, error = send_attestation_for_log(template, log, sent_by=request.user)
            log.status = 'sent' if success else 'failed'
            log.error_message = (error or '')[:500]
            log.save(update_fields=['status', 'error_message'])
            if success:
                sent_count += 1
            else:
                failed_count += 1

        if sent_count == 0 and failed_count > 0:
            # Whole batch failed -- likely a systemic outage (bad e-mail
            # credentials, API down), not per-recipient bounces. Put the
            # batch back to pending and stop instead of grinding through
            # the rest of the list marking everyone 'failed' for nothing.
            AttestationSendLog.objects.filter(
                id__in=[log.id for log in batch]
            ).update(status='pending', error_message='')
            return JsonResponse({
                'success': False,
                'done': True,
                'error': (
                    f"Échec de l'envoi : aucun des {failed_count} envoi(s) de ce lot n'a abouti. "
                    "Vérifiez la configuration d'envoi (e-mail) et réessayez."
                ),
            })

        remaining = AttestationSendLog.objects.filter(event=event, status='pending').count()
        return JsonResponse({
            'success': True,
            'done': remaining == 0,
            'sent_this_batch': sent_count,
            'failed_this_batch': failed_count,
            'remaining': remaining,
        })

    # GET -- recipient picker
    search = request.GET.get('search', '').strip()
    registrations = ParticipantEventRegistration.objects.filter(event=event).select_related('participant__user')
    if search:
        registrations = registrations.filter(
            Q(participant__user__first_name__icontains=search)
            | Q(participant__user__last_name__icontains=search)
            | Q(participant__user__email__icontains=search)
            | Q(participant__badge_id__icontains=search)
        )
    # Presence filter: "present" = checked in at the caisse
    # (ParticipantEventRegistration.is_checked_in, set by a transaction or
    # "Marquer comme présent"), so certificates can go to attendees only.
    presence = request.GET.get('presence', '')
    presence_counts = {
        'all': ParticipantEventRegistration.objects.filter(event=event).count(),
        'present': ParticipantEventRegistration.objects.filter(event=event, is_checked_in=True).count(),
    }
    presence_counts['absent'] = presence_counts['all'] - presence_counts['present']
    if presence == 'present':
        registrations = registrations.filter(is_checked_in=True)
    elif presence == 'absent':
        registrations = registrations.filter(is_checked_in=False)
    else:
        presence = ''

    # ePoster presenters: participants whose e-mail matches an accepted
    # e_poster submission for this event (same rule as
    # attestation_service.find_eposter_submission).
    from django.db.models.functions import Lower
    from .models_eposter import ScientificContributionSubmission
    eposter_emails = {
        e.lower() for e in ScientificContributionSubmission.objects.filter(
            event=event, type_participation='e_poster', status='accepted',
        ).values_list('email', flat=True) if e
    }
    profile = request.GET.get('profile', '')
    if profile == 'eposter':
        registrations = registrations.annotate(
            _email_lower=Lower('participant__user__email')
        ).filter(_email_lower__in=eposter_emails)
    else:
        profile = ''
    eposter_count = ParticipantEventRegistration.objects.filter(event=event).annotate(
        _email_lower=Lower('participant__user__email')
    ).filter(_email_lower__in=eposter_emails).count()

    from urllib.parse import urlencode

    def _filter_url(**changes):
        params = {'presence': presence, 'profile': profile, 'search': search}
        params.update(changes)
        return '?' + urlencode({k: v for k, v in params.items() if v})

    filter_urls = {
        'all': _filter_url(presence=''),
        'present': _filter_url(presence='present'),
        'absent': _filter_url(presence='absent'),
        'profile_all': _filter_url(profile=''),
        'profile_eposter': _filter_url(profile='eposter'),
        'clear_search': _filter_url(search=''),
    }
    registrations = registrations.order_by('participant__user__first_name', 'participant__user__last_name')

    # ePoster presenters who only filled in the final submission form: no
    # account and no registration, so they are not in the list above.
    # Anyone whose e-mail is a registered participant is left out here --
    # they already get theirs from the participant list.
    from .attestation_service import unique_eposter_final_submissions, final_presenter_name, poster_title
    registered_emails = {
        e.lower() for e in ParticipantEventRegistration.objects.filter(event=event)
        .values_list('participant__user__email', flat=True) if e
    }
    final_recipients = [
        f for f in unique_eposter_final_submissions(event)
        if (f.email or '').strip().lower() not in registered_emails
    ]
    final_total = len(final_recipients)
    for f in final_recipients:
        f.presenter_name = final_presenter_name(f)
        f.poster_title = poster_title(f)
    if search:
        needle = search.lower()
        final_recipients = [
            f for f in final_recipients
            if needle in f.presenter_name.lower() or needle in (f.email or '').lower()
            or needle in f.poster_title.lower() or needle in (f.contribution_number or '').lower()
        ]
    final_recipients.sort(key=lambda f: (f.presenter_name.lower(), f.poster_title.lower()))
    final_sent_ids = set(
        AttestationSendLog.objects.filter(event=event, status='sent', final_submission__isnull=False)
        .values_list('final_submission_id', flat=True)
    )

    sent_ids = set(
        AttestationSendLog.objects.filter(event=event, status='sent', participant__isnull=False)
        .values_list('participant_id', flat=True)
    )

    context = {
        'event': event,
        'template': template,
        'registrations': registrations,
        'search': search,
        'presence': presence,
        'presence_counts': presence_counts,
        'profile': profile,
        'eposter_count': eposter_count,
        'filter_urls': filter_urls,
        'sent_ids': sent_ids,
        'final_recipients': final_recipients,
        'final_total': final_total,
        'final_sent_ids': final_sent_ids,
        'status': _attestation_status_counts(event),
    }
    return render(request, 'dashboard/attestation/send_picker.html', context)


def _attestation_status_counts(event):
    counts = AttestationSendLog.objects.filter(event=event).values('status').annotate(n=Count('id'))
    by_status = {row['status']: row['n'] for row in counts}
    sent = by_status.get('sent', 0)
    failed = by_status.get('failed', 0)
    pending = by_status.get('pending', 0)
    total = sent + failed + pending
    return {
        'sent': sent,
        'failed': failed,
        'pending': pending,
        'total': total,
        'done_pct': round(100 * (sent + failed) / total) if total else 0,
    }


@never_cache
@login_required
@user_passes_test(is_staff_user)
def attestation_history(request, event_id):
    """
    Who already received (or failed to receive) their attestation for
    this event, plus an overall status summary (sent/failed/pending
    counts and a progress bar) -- pending here means an interrupted send
    (closed tab, etc.) that "Reprendre l'envoi" can pick back up.
    """
    event = get_object_or_404(Event, id=event_id)
    logs = AttestationSendLog.objects.filter(event=event).exclude(status='pending').select_related(
        'participant__user', 'final_submission', 'sent_by'
    ).order_by('-sent_at')[:500]

    context = {'event': event, 'logs': logs, 'status': _attestation_status_counts(event)}
    return render(request, 'dashboard/attestation/history.html', context)


@never_cache
@login_required
@user_passes_test(is_staff_user)
def attestation_send_resume(request, event_id):
    """
    Picks back up an interrupted send: attestation_send's 'batch' action
    already only cares that pending AttestationSendLog rows exist for
    this event, not how they got there -- so resuming is just reopening
    the same progress page against whatever's still pending, with no
    need to re-select participants.
    """
    event = get_object_or_404(Event, id=event_id)
    pending_count = AttestationSendLog.objects.filter(event=event, status='pending').count()

    if pending_count == 0:
        messages.info(request, "Aucun envoi en cours à reprendre.")
        return redirect('dashboard:attestation_send', event_id=event.id)

    return render(request, 'dashboard/attestation/send_progress.html', {
        'event': event,
        'total': pending_count,
    })


_EMAIL_TEMPLATE_DEFAULTS = {
    'participant': {
        'subject': "Votre attestation - {{event_name}}",
        'body_html': (
            "<p>Bonjour {{prenom}} {{nom}},</p>"
            "<p>Veuillez trouver ci-joint votre attestation de participation à <strong>{{event_name}}</strong>.</p>"
            "<p>Cordialement,<br>L'équipe organisatrice</p>"
        ),
    },
    'eposter': {
        'subject': "Votre attestation - {{event_name}}",
        'body_html': (
            "<p>Bonjour {{prenom}} {{nom}},</p>"
            "<p>Veuillez trouver ci-joint votre attestation de présentation ePoster à <strong>{{event_name}}</strong>"
            " pour le travail intitulé « {{titre}} ».</p>"
            "<p>Cordialement,<br>L'équipe organisatrice</p>"
        ),
    },
}


@never_cache
@login_required
@user_passes_test(is_staff_user)
def attestation_email_template_edit(request, event_id, recipient_type):
    """
    Edit the e-mail sent alongside the attestation PDF for one recipient
    profile ('participant' or 'eposter') -- get-or-create semantics, since
    there's always exactly one of each per event rather than an
    admin-managed list like the ePoster decision templates.
    """
    if recipient_type not in dict(AttestationEmailTemplate.RECIPIENT_TYPE_CHOICES):
        messages.error(request, "Type de destinataire invalide.")
        return redirect('dashboard:attestation_settings', event_id=event_id)

    event = get_object_or_404(Event, id=event_id)
    template = AttestationEmailTemplate.objects.filter(event=event, recipient_type=recipient_type).first()

    if request.method == 'POST':
        subject = request.POST.get('subject', '').strip()
        body_html = request.POST.get('body_html', '').strip()
        if not subject or not body_html:
            messages.error(request, "Le sujet et le contenu de l'e-mail sont obligatoires.")
            return redirect('dashboard:attestation_email_template_edit', event_id=event.id, recipient_type=recipient_type)

        try:
            design_json = json.loads(request.POST.get('design_json') or '{}')
        except (TypeError, ValueError):
            design_json = {}

        if not template:
            template = AttestationEmailTemplate(event=event, recipient_type=recipient_type, created_by=request.user)

        template.subject = subject
        template.body_html = body_html
        template.body_text = request.POST.get('body_text', '')
        template.design_json = design_json
        template.save()

        messages.success(request, "Modèle d'e-mail enregistré.")
        return redirect('dashboard:attestation_settings', event_id=event.id)

    defaults = _EMAIL_TEMPLATE_DEFAULTS[recipient_type]

    # Built here (as already-serialized JSON) rather than interpolated
    # into inline JS, so the literal "{{varname}}" placeholder strings
    # never pass through Django's own template engine -- embedding them
    # directly in a <script> block, as this page's ePoster counterpart
    # does, makes Django's engine treat {{prenom}} as ITS OWN (undefined)
    # template variable and silently render it as an empty string.
    merge_tags = {
        'prenom': {'name': 'Prénom', 'value': '{{prenom}}', 'sample': 'Jean'},
        'nom': {'name': 'Nom', 'value': '{{nom}}', 'sample': 'Dupont'},
        'event_name': {'name': "Nom de l'événement", 'value': '{{event_name}}', 'sample': event.name},
        'event_location': {'name': "Lieu de l'événement", 'value': '{{event_location}}', 'sample': 'Centre International de Conférences, Alger'},
        'event_start_date': {'name': 'Date de début', 'value': '{{event_start_date}}', 'sample': '15/06/2027'},
        'event_end_date': {'name': 'Date de fin', 'value': '{{event_end_date}}', 'sample': '17/06/2027'},
    }
    if recipient_type == 'eposter':
        merge_tags['titre'] = {'name': 'Titre du poster', 'value': '{{titre}}', 'sample': 'Étude sur les nouvelles approches thérapeutiques'}
        merge_tags['co_auteurs'] = {'name': 'Co-auteurs', 'value': '{{co_auteurs}}', 'sample': 'Amine Kaci, Sarah Belkacem, Yacine Meziane'}

    sample_values = {key: tag['sample'] for key, tag in merge_tags.items()}

    context = {
        'event': event,
        'template': template,
        'recipient_type': recipient_type,
        'recipient_type_label': dict(AttestationEmailTemplate.RECIPIENT_TYPE_CHOICES)[recipient_type],
        'defaults': defaults,
        'merge_tags_json': json.dumps(merge_tags),
        'sample_values_json': json.dumps(sample_values),
    }
    return render(request, 'dashboard/attestation/email_template_form.html', context)
