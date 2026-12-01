import shutil
import tempfile
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from events.form_validation_service import create_participant_for_event
from events.models import Event

_TEST_MEDIA = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=_TEST_MEDIA)
class AttestationEposterDetailsTests(TestCase):
    """
    A participation attestation must not carry a poster title unless the
    event explicitly turned ePoster details on.
    """

    def setUp(self):
        from dashboard.models_attestation import AttestationTemplate
        from dashboard.models_eposter import ScientificContributionSubmission
        self.event = Event.objects.create(
            name="Congress", start_date=timezone.now(),
            end_date=timezone.now() + timedelta(days=2), location="Algiers",
        )
        user = User.objects.create_user(username='amina', email='amina@example.com', password='x',
                                        first_name='Amina', last_name='B')
        self.participant = create_participant_for_event(user, self.event)
        ScientificContributionSubmission.objects.create(
            event=self.event, nom='B', prenom='Amina', email='AMINA@example.com', telephone='0',
            secteur='public', etablissement='CHU', wilaya='Alger', type_participation='e_poster',
            theme='T', titre_travail='Poster title', auteurs=[{'prenom': 'Karim', 'nom': 'S'}],
            introduction='i', materiels_methodes='m', resultats='r', conclusion='c', status='accepted',
        )
        self.template = AttestationTemplate.objects.create(
            event=self.event,
            template_image=SimpleUploadedFile('t.png', b'x', content_type='image/png'),
        )

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_TEST_MEDIA, ignore_errors=True)

    def _send(self):
        from dashboard.attestation_service import send_attestation_to_participant
        with mock.patch('dashboard.attestation_service.generate_attestation_pdf', return_value=b'%PDF') as pdf, \
                mock.patch('dashboard.email_sender.send_email', return_value=(True, None, 'id')) as email:
            self.assertEqual(send_attestation_to_participant(self.template, self.participant), (True, None))
        return pdf.call_args.kwargs, email.call_args.kwargs

    def test_default_sends_plain_participation_attestation(self):
        self.assertFalse(self.template.include_eposter_details)
        pdf_kwargs, email_kwargs = self._send()
        self.assertIsNone(pdf_kwargs['poster_title'])
        self.assertIsNone(pdf_kwargs['co_authors_text'])
        self.assertIn('participation', email_kwargs['html_content'])
        self.assertNotIn('Poster title', email_kwargs['html_content'])

    def test_opted_in_event_draws_poster_details(self):
        self.template.include_eposter_details = True
        self.template.save()
        pdf_kwargs, email_kwargs = self._send()
        self.assertEqual(pdf_kwargs['poster_title'], 'Poster title')
        self.assertEqual(pdf_kwargs['co_authors_text'], 'Karim S')
        self.assertIn('Poster title', email_kwargs['html_content'])

    def test_settings_page_saves_the_switch(self):
        from django.urls import reverse
        admin = User.objects.create_superuser('admin', 'a@example.com', 'x')
        self.client.force_login(admin)
        url = reverse('dashboard:attestation_settings', args=[self.event.id])
        self.client.post(url, {'include_eposter_details': 'on'})
        self.template.refresh_from_db()
        self.assertTrue(self.template.include_eposter_details)
        self.client.post(url, {})
        self.template.refresh_from_db()
        self.assertFalse(self.template.include_eposter_details)


@override_settings(MEDIA_ROOT=_TEST_MEDIA)
class AttestationResendTests(AttestationEposterDetailsTests):
    """The send page can resend to people who already received theirs."""

    def setUp(self):
        super().setUp()
        from dashboard.models_attestation import AttestationSendLog
        admin = User.objects.create_superuser('boss', 'boss@example.com', 'x')
        self.client.force_login(admin)
        self.log = AttestationSendLog.objects.create(event=self.event, participant=self.participant, status='sent')
        plain = User.objects.create_user(username='omar', email='omar@example.com', password='x')
        self.plain = create_participant_for_event(plain, self.event)

    def _start(self, **extra):
        from django.urls import reverse
        data = {'action': 'start', 'participant_ids': [str(self.participant.id)]}
        data.update(extra)
        return self.client.post(reverse('dashboard:attestation_send', args=[self.event.id]), data, follow=True)

    def test_already_sent_is_skipped_without_the_option(self):
        self._start()
        self.log.refresh_from_db()
        self.assertEqual(self.log.status, 'sent')

    def test_resend_option_queues_it_again(self):
        page = self._start(resend='1')
        self.log.refresh_from_db()
        self.assertEqual(self.log.status, 'pending')
        self.assertEqual(page.status_code, 200)

    def test_eposter_filter_lists_only_presenters(self):
        from django.urls import reverse
        url = reverse('dashboard:attestation_send', args=[self.event.id])
        page = self.client.get(url + '?profile=eposter')
        self.assertContains(page, 'amina@example.com')
        self.assertNotContains(page, 'omar@example.com')
        self.assertContains(page, 'Présentateurs ePoster (1)')
        self.assertContains(self.client.get(url), 'omar@example.com')


class AttestationTextWrappingTests(TestCase):
    """Long poster titles and long co-author lists wrap inside their box."""

    LONG_TITLE = ("Évaluation de la prise en charge multidisciplinaire des patients atteints de "
                  "pathologies chroniques dans les services hospitaliers universitaires d'Algérie")
    MANY_AUTHORS = ', '.join(f'Prénom{i} Nom{i}' for i in range(1, 25))

    def setUp(self):
        from types import SimpleNamespace
        from PIL import Image, ImageDraw
        from dashboard.models_attestation import FONT_FILES
        self.img = Image.new('RGB', (2000, 1400), 'white')
        self.draw = ImageDraw.Draw(self.img)
        self.template = SimpleNamespace(font_file_name=lambda: FONT_FILES['playfair'], font_weight='regular',
                                        font_color='#000000')

    def _fit(self, text, size, width, lines, joiner=' '):
        from dashboard.attestation_service import fit_text_block, _text_width
        font, used, out = fit_text_block(self.draw, self.template, text, size, width, lines, joiner)
        for line in out:
            self.assertLessEqual(_text_width(self.draw, line, font), width, line)
        return used, out

    def test_short_title_stays_on_one_line_at_chosen_size(self):
        used, lines = self._fit("Titre court", 40, 1600, 2)
        self.assertEqual((used, lines), (40, ["Titre court"]))

    def test_long_title_wraps_without_losing_words(self):
        used, lines = self._fit(self.LONG_TITLE, 40, 1600, 3)
        self.assertGreater(len(lines), 1)
        self.assertLessEqual(len(lines), 3)
        self.assertEqual(' '.join(lines), self.LONG_TITLE)
        self.assertEqual(used, 40)

    def test_font_shrinks_to_respect_max_lines(self):
        used, lines = self._fit(self.LONG_TITLE, 40, 1000, 2)
        self.assertLess(used, 40)
        self.assertGreaterEqual(used, 20)
        self.assertLessEqual(len(lines), 2)

    def test_co_author_names_are_never_cut_in_half(self):
        used, lines = self._fit(self.MANY_AUTHORS, 30, 1600, 6, joiner=', ')
        self.assertGreater(len(lines), 1)
        rebuilt = ' '.join(lines)
        self.assertEqual(rebuilt, self.MANY_AUTHORS)
        for line in lines[:-1]:
            self.assertTrue(line.endswith(','), line)

    def test_too_much_text_ends_with_ellipsis_instead_of_overflowing(self):
        used, lines = self._fit(self.MANY_AUTHORS * 3, 30, 600, 2, joiner=', ')
        self.assertEqual(len(lines), 2)
        self.assertEqual(used, 15)
        self.assertTrue(lines[-1].endswith('…'))

    def test_single_huge_word_is_split(self):
        used, lines = self._fit('X' * 200, 30, 400, 10)
        self.assertEqual(''.join(lines), 'X' * 200)

    def test_pdf_draws_wrapped_blocks_inside_the_image(self):
        import io
        from types import SimpleNamespace
        from dashboard.attestation_service import generate_attestation_pdf
        buf = io.BytesIO()
        self.img.save(buf, format='PNG')
        buf.seek(0)
        tpl = SimpleNamespace(
            template_image=SimpleUploadedFile('t.png', buf.getvalue(), content_type='image/png'),
            font_file_name=self.template.font_file_name, font_weight='regular', font_color='#000000',
            text_x=0.5, text_y=0.4, text_align='center', font_size=60,
            title_x=0.5, title_y=0.55, title_align='center', title_font_size=40,
            title_max_width=0.8, title_max_lines=2,
            co_authors_x=0.1, co_authors_y=0.75, co_authors_align='left', co_authors_font_size=30,
            co_authors_max_width=0.8, co_authors_max_lines=3,
        )
        pdf = generate_attestation_pdf(tpl, 'Jean Dupont', self.LONG_TITLE, self.MANY_AUTHORS)
        self.assertTrue(pdf.startswith(b'%PDF'))

    def test_settings_form_saves_width_and_lines(self):
        from django.urls import reverse
        from dashboard.models_attestation import AttestationTemplate
        event = Event.objects.create(name="C", start_date=timezone.now(),
                                     end_date=timezone.now() + timedelta(days=1), location="A")
        with override_settings(MEDIA_ROOT=_TEST_MEDIA):
            tpl = AttestationTemplate.objects.create(
                event=event, template_image=SimpleUploadedFile('t.png', b'x', content_type='image/png'))
            admin = User.objects.create_superuser('root', 'r@example.com', 'x')
            self.client.force_login(admin)
            self.client.post(reverse('dashboard:attestation_settings', args=[event.id]), {
                'title_max_width': '65', 'title_max_lines': '3',
                'co_authors_max_width': '150', 'co_authors_max_lines': '0',
            })
        tpl.refresh_from_db()
        self.assertAlmostEqual(tpl.title_max_width, 0.65)
        self.assertEqual(tpl.title_max_lines, 3)
        self.assertEqual(tpl.co_authors_max_width, 1.0)   # clamped
        self.assertEqual(tpl.co_authors_max_lines, 1)     # clamped

    def test_settings_page_shows_wrap_controls_and_real_longest_title(self):
        from django.urls import reverse
        from dashboard.models_attestation import AttestationTemplate
        from dashboard.models_eposter import ScientificContributionSubmission
        event = Event.objects.create(name="C", start_date=timezone.now(),
                                     end_date=timezone.now() + timedelta(days=1), location="A")
        for title in ('Court', self.LONG_TITLE):
            ScientificContributionSubmission.objects.create(
                event=event, nom='B', prenom='A', email='a@example.com', telephone='0', secteur='public',
                etablissement='CHU', wilaya='Alger', type_participation='e_poster', theme='T',
                titre_travail=title, auteurs=[{'prenom': 'Karim', 'nom': 'S'}], introduction='i',
                materiels_methodes='m', resultats='r', conclusion='c', status='accepted')
        with override_settings(MEDIA_ROOT=_TEST_MEDIA):
            AttestationTemplate.objects.create(
                event=event, template_image=SimpleUploadedFile('t.png', b'x', content_type='image/png'))
            self.client.force_login(User.objects.create_superuser('root2', 'r2@example.com', 'x'))
            page = self.client.get(reverse('dashboard:attestation_settings', args=[event.id]))
        self.assertContains(page, 'id="active-width-input"')
        self.assertContains(page, 'name="title_max_width" id="title_max_width_input" value="80"')
        self.assertContains(page, "pathologies chroniques")


@override_settings(MEDIA_ROOT=_TEST_MEDIA)
class FinalSubmissionAttestationTests(TestCase):
    """
    Events without a call-for-abstracts stage: ePoster presenters only fill
    in the final submission form and never register -- they must still be
    listed and receive an attestation per poster.
    """

    CO = ("Nawel  Zehraoui  - CHU bab eloued\nNaima Bahaz  - CHU bab eloued\n"
          "Chafia Dahou-Makhloufi - CHU bab eloued\n\nfarida  mechid  - CHU bab eloued")

    def setUp(self):
        from dashboard.models_attestation import AttestationTemplate
        self.event = Event.objects.create(name="Rhumato", start_date=timezone.now(),
                                          end_date=timezone.now() + timedelta(days=2), location="Tizi Ouzou")
        self.template = AttestationTemplate.objects.create(
            event=self.event, include_eposter_details=True,
            template_image=SimpleUploadedFile('t.png', b'x', content_type='image/png'))
        self.poster = self._final('nadhir@example.com', 'nadhir ghecham', 'Goutte et arthrose', self.CO)
        # Re-submission of the same poster: listed once (latest kept).
        self.poster_v2 = self._final('NADHIR@example.com', 'Nadhir Ghecham', 'Goutte  et arthrose', self.CO)
        self.second = self._final('nadhir@example.com', 'Nadhir Ghecham', 'Ostéoporose', '')
        self.oral = self._final('oral@example.com', 'Oral Person', 'Talk', '', kind='communication_orale')
        registered = User.objects.create_user(username='reg', email='reg@example.com', password='x',
                                              first_name='Reg', last_name='Istered')
        self.participant = create_participant_for_event(registered, self.event)
        self.registered_final = self._final('REG@example.com', 'Reg Istered', 'Registered poster', '')
        self.admin = User.objects.create_superuser('boss', 'boss@example.com', 'x')
        self.client.force_login(self.admin)

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_TEST_MEDIA, ignore_errors=True)

    def _final(self, email, auteurs, titre, co, kind='e_poster'):
        from dashboard.models_eposter import ScientificContributionFinalSubmission
        return ScientificContributionFinalSubmission.objects.create(
            event=self.event, submission_type=kind, nom=auteurs.split()[-1], email=email, telephone='0',
            titre=titre, auteurs=auteurs, co_auteurs=co,
            abstract_file=SimpleUploadedFile('a.pdf', b'%PDF', content_type='application/pdf'))

    def _url(self):
        from django.urls import reverse
        return reverse('dashboard:attestation_send', args=[self.event.id])

    def test_co_authors_keep_names_and_drop_affiliations(self):
        from dashboard.attestation_service import format_co_authors
        self.assertEqual(format_co_authors(self.poster),
                         'Nawel Zehraoui, Naima Bahaz, Chafia Dahou-Makhloufi, Farida Mechid')
        self.poster.co_auteurs = 'Ali Ben, Sara Kaci'
        self.assertEqual(format_co_authors(self.poster), 'Ali Ben, Sara Kaci')

    def test_picker_lists_unregistered_presenters_once_per_poster(self):
        page = self.client.get(self._url())
        self.assertContains(page, 'Présentateurs ePoster -- soumission finale (2)')
        self.assertContains(page, 'Nadhir Ghecham')
        self.assertContains(page, 'Ostéoporose')
        self.assertContains(page, 'name="final_ids"', count=2)
        self.assertContains(page, 'value="%s"' % self.poster_v2.id)            # latest version of a re-submission
        self.assertNotContains(page, 'value="%s"' % self.poster.id)
        self.assertNotContains(page, 'value="%s"' % self.oral.id)              # oral talks are not ePosters
        self.assertNotContains(page, 'value="%s"' % self.registered_final.id)  # already in the participant list
        self.assertContains(self.client.get(self._url() + '?search=ostéo'), 'name="final_ids"', count=1)

    def test_send_to_final_submission_draws_poster_and_emails_the_presenter(self):
        from dashboard.models_attestation import AttestationSendLog
        finals = AttestationSendLog.objects.filter(final_submission__isnull=False)
        self.client.post(self._url(), {'action': 'start', 'final_ids': [str(self.second.id)]})
        self.assertEqual(finals.get().status, 'pending')
        with mock.patch('dashboard.attestation_service.generate_attestation_pdf', return_value=b'%PDF') as pdf, \
                mock.patch('dashboard.email_sender.send_email', return_value=(True, None, 'id')) as email:
            data = self.client.post(self._url(), {'action': 'batch'}).json()
        self.assertEqual((data['sent_this_batch'], data['done']), (1, True))
        self.assertEqual(pdf.call_args.args[1], 'Nadhir Ghecham')
        self.assertEqual(pdf.call_args.kwargs['poster_title'], 'Ostéoporose')
        self.assertEqual(email.call_args.kwargs['to_email'], 'nadhir@example.com')
        self.assertIn('Ostéoporose', email.call_args.kwargs['html_content'])
        self.assertEqual(finals.get().status, 'sent')
        # Shown as sent, skipped on a second send unless "resend".
        self.assertContains(self.client.get(self._url()), 'Déjà envoyée')
        self.client.post(self._url(), {'action': 'start', 'final_ids': [str(self.second.id)]})
        self.assertEqual(finals.get().status, 'sent')
        self.client.post(self._url(), {'action': 'start', 'final_ids': [str(self.second.id)], 'resend': '1'})
        self.assertEqual(finals.get().status, 'pending')

    def test_full_poster_details_from_a_final_submission(self):
        from dashboard.attestation_service import send_attestation_to_final_submission
        with mock.patch('dashboard.attestation_service.generate_attestation_pdf', return_value=b'%PDF') as pdf, \
                mock.patch('dashboard.email_sender.send_email', return_value=(True, None, 'id')):
            self.assertEqual(send_attestation_to_final_submission(self.template, self.poster), (True, None))
        self.assertEqual(pdf.call_args.args[1], 'Nadhir Ghecham')
        self.assertEqual(pdf.call_args.kwargs['co_authors_text'],
                         'Nawel Zehraoui, Naima Bahaz, Chafia Dahou-Makhloufi, Farida Mechid')

    def test_mixed_selection_and_history(self):
        from django.urls import reverse
        from dashboard.models_attestation import AttestationSendLog
        self.client.post(self._url(), {'action': 'start', 'participant_ids': [str(self.participant.id)],
                                       'final_ids': [str(self.poster_v2.id)]})
        self.assertEqual(AttestationSendLog.objects.filter(status='pending').count(), 2)
        with mock.patch('dashboard.attestation_service.generate_attestation_pdf', return_value=b'%PDF'), \
                mock.patch('dashboard.email_sender.send_email', return_value=(True, None, 'id')) as email:
            self.client.post(self._url(), {'action': 'batch'})
        self.assertEqual(sorted(c.kwargs['to_email'] for c in email.call_args_list),
                         ['NADHIR@example.com', 'reg@example.com'])
        history = self.client.get(reverse('dashboard:attestation_history', args=[self.event.id]))
        self.assertContains(history, 'Nadhir Ghecham')
        self.assertContains(history, 'Reg Istered')

    def test_registered_participant_with_only_a_final_submission_gets_poster_details(self):
        from dashboard.attestation_service import find_eposter_submission, poster_title
        self.assertEqual(poster_title(find_eposter_submission(self.participant, self.event)), 'Registered poster')

    def test_details_switch_off_sends_plain_attestation(self):
        from dashboard.attestation_service import send_attestation_to_final_submission
        self.template.include_eposter_details = False
        self.template.save()
        with mock.patch('dashboard.attestation_service.generate_attestation_pdf', return_value=b'%PDF') as pdf, \
                mock.patch('dashboard.email_sender.send_email', return_value=(True, None, 'id')):
            self.assertEqual(send_attestation_to_final_submission(self.template, self.second), (True, None))
        self.assertIsNone(pdf.call_args.kwargs['poster_title'])
