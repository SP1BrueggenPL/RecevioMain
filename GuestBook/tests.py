import os
import shutil
import tempfile
from datetime import timedelta
from io import BytesIO
from unittest import mock

import openpyxl
from PIL import Image
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import activate

from GuestBook.models import (
    AdminProfile,
    Company,
    CompletionScreenContent,
    Host,
    Package,
    Recipient,
    RegistrationMethod,
    RegistrationStage,
    Reservation,
    ReservationCode,
    Sender,
    Visitor,
)
from GuestBook.backends import ChipPinBackend
from GuestBook.forms import VisitorForm
from GuestBook.mail_service import send_pending_package_reminder
from GuestBook.views import (
    _build_package_registered_email,
    _match_masked_name,
    _mark_package_issued,
    _normalize_host_phone,
)
from GuestBook.utils import generate_bhp_pdf, _resolve_staff_signature_bytes


def _non_blank_signature_data_url():
    """A base64 PNG data URL with real (non-transparent) pixel content,
    for POSTing to signature-pad views whose server-side validation now
    rejects a visually blank canvas."""
    import base64

    image = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    image.putpixel((5, 5), (0, 0, 0, 255))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode()
    return f"data:image/png;base64,{encoded}"


class MatchMaskedNameLegalSuffixTests(TestCase):
    def test_sa_and_spolka_akcyjna_are_the_same_sender(self):
        db_names = ["AB Spółka Akcyjna"]
        self.assertEqual(_match_masked_name("AB S.A.", db_names), "AB Spółka Akcyjna")

    def test_sp_zoo_and_full_form_are_the_same_sender(self):
        db_names = ["Przykład Spółka z ograniczoną odpowiedzialnością"]
        self.assertEqual(
            _match_masked_name("Przykład Sp. z o.o.", db_names),
            "Przykład Spółka z ograniczoną odpowiedzialnością",
        )

    def test_low_confidence_guess_is_rejected(self):
        db_names = ["Completely Unrelated Company"]
        self.assertIsNone(_match_masked_name("Totally Different Name", db_names))

    def test_empty_name_returns_none(self):
        self.assertIsNone(_match_masked_name("", ["Anything"]))


class MarkPackageIssuedTests(TestCase):
    def setUp(self):
        self.sender = Sender.objects.create(name="Test Sender")
        self.recipient = Recipient.objects.create(name="Test Recipient", email="r@example.com")
        self.user = User.objects.create_user("staffuser", password="pw")
        self.pkg = Package.objects.create(
            sender=self.sender, recipient=self.recipient, code="BXTESTCODE",
        )

    def test_marks_issued_with_registered_recipient(self):
        who = _mark_package_issued(self.pkg, self.recipient, "", self.user, notify=False)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.status, Package.Status.ISSUED)
        self.assertEqual(self.pkg.collected_by, self.recipient)
        self.assertEqual(self.pkg.collected_by_name, "")
        self.assertIsNotNone(self.pkg.issued_at)
        self.assertEqual(who, "Test Recipient")

    def test_marks_issued_with_free_text_name(self):
        who = _mark_package_issued(self.pkg, None, "Jan Kowalski", self.user, notify=False)
        self.pkg.refresh_from_db()
        self.assertIsNone(self.pkg.collected_by)
        self.assertEqual(self.pkg.collected_by_name, "Jan Kowalski")
        self.assertEqual(who, "Jan Kowalski")


class PackageLocationTests(TestCase):
    def setUp(self):
        self.sender = Sender.objects.create(name="Test Sender")
        self.recipient = Recipient.objects.create(name="Izabela Benicka", email="r@example.com")

    def test_defaults_to_main_office(self):
        pkg = Package.objects.create(sender=self.sender, recipient=self.recipient, code="BXDEFAULT1")
        self.assertEqual(pkg.location, Package.Location.MAIN_OFFICE)
        self.assertEqual(pkg.location_email_phrase(), "recepcji biura głównego Brüggen")

    def test_social_building_phrase(self):
        pkg = Package.objects.create(
            sender=self.sender, recipient=self.recipient, code="BXSOCIAL1",
            location=Package.Location.SOCIAL_BUILDING,
        )
        self.assertEqual(pkg.location_email_phrase(), "recepcji budynku socjalnego Brüggen")


class PackageRegisteredEmailTests(TestCase):
    def setUp(self):
        self.sender = Sender.objects.create(name="Allegro")
        self.recipient = Recipient.objects.create(name="Izabela Benicka", email="r@example.com")

    def test_main_office_subject_and_body(self):
        pkg = Package.objects.create(
            sender=self.sender, recipient=self.recipient, code="BXC2URAHUB",
        )
        subject, body = _build_package_registered_email(pkg)
        self.assertEqual(subject, "Recepcja Brüggen - paczka w paczkomacie: BXC2URAHUB")
        self.assertIn(
            "Dla odbiorcy: Izabela Benicka zarejestrowano paczkę w paczkomacie "
            "recepcji biura głównego Brüggen.",
            body,
        )

    def test_social_building_subject_and_body(self):
        pkg = Package.objects.create(
            sender=self.sender, recipient=self.recipient, code="BXC2URAHUB",
            location=Package.Location.SOCIAL_BUILDING,
        )
        subject, body = _build_package_registered_email(pkg)
        self.assertEqual(subject, "Recepcja Brüggen - paczka w paczkomacie: BXC2URAHUB")
        self.assertIn(
            "Dla odbiorcy: Izabela Benicka zarejestrowano paczkę w paczkomacie "
            "recepcji budynku socjalnego Brüggen.",
            body,
        )


class PendingPackageReminderEmailTests(TestCase):
    """Mail is sent exclusively via Azure Communication Services (no SMTP
    fallback — see mail_service.send_via_acs), so these mock the ACS send
    rather than relying on Django's test email backend."""

    def _mock_acs_available(self):
        return mock.patch.multiple(
            "GuestBook.mail_service._mail_service",
            conn_str="endpoint=https://example;accesskey=fake",
            sender="recepcja@example.com",
        )

    def test_reminder_includes_location_phrase(self):
        with self._mock_acs_available(), \
             mock.patch("GuestBook.mail_service.MailService.send") as mock_send:
            mock_send.return_value = {"status": "sent", "message_id": "abc"}
            status = send_pending_package_reminder("r@example.com", [{
                "code": "BXC2URAHUB",
                "sender": "Allegro",
                "delivered_at": timezone.now(),
                "comment": "",
                "location_phrase": "recepcji budynku socjalnego Brüggen",
            }])
        self.assertEqual(status, "sent")
        mock_send.assert_called_once()
        body = mock_send.call_args.args[2]
        self.assertIn("paczkomat: recepcji budynku socjalnego Brüggen", body)

    def test_reminder_falls_back_to_main_office_phrase_when_missing(self):
        with self._mock_acs_available(), \
             mock.patch("GuestBook.mail_service.MailService.send") as mock_send:
            mock_send.return_value = {"status": "sent", "message_id": "abc"}
            status = send_pending_package_reminder("r@example.com", [{
                "code": "BXNOPHRASE",
                "sender": "Allegro",
                "delivered_at": timezone.now(),
                "comment": "",
            }])
        self.assertEqual(status, "sent")
        body = mock_send.call_args.args[2]
        self.assertIn("paczkomat: recepcji biura głównego Brüggen", body)

    def test_returns_error_when_acs_not_configured(self):
        """No SMTP fallback remains: an unconfigured ACS means the send fails
        outright instead of silently going out through the retired recevio
        SMTP mailbox."""
        status = send_pending_package_reminder("r@example.com", [{
            "code": "BXC2URAHUB",
            "sender": "Allegro",
            "delivered_at": timezone.now(),
            "comment": "",
        }])
        self.assertEqual(status, "error")


class RemindUnpickedPackagesCommandTests(TestCase):
    def setUp(self):
        self.sender = Sender.objects.create(name="Test Sender")
        self.recipient = Recipient.objects.create(name="Test Recipient", email="r@example.com")

    def _make_package(self, code, hours_ago):
        return Package.objects.create(
            sender=self.sender,
            recipient=self.recipient,
            code=code,
            delivered_at=timezone.now() - timedelta(hours=hours_ago),
        )

    def test_reminds_only_packages_older_than_48h_and_marks_them(self):
        old_pkg = self._make_package("BXOLD00001", hours_ago=50)
        recent_pkg = self._make_package("BXNEW00001", hours_ago=2)

        call_command("remind_unpicked_packages")

        old_pkg.refresh_from_db()
        recent_pkg.refresh_from_db()
        self.assertIsNotNone(old_pkg.reminder_sent_at)
        self.assertIsNone(recent_pkg.reminder_sent_at)

    def test_does_not_resend_once_reminder_sent(self):
        pkg = self._make_package("BXOLD00002", hours_ago=72)
        call_command("remind_unpicked_packages")
        pkg.refresh_from_db()
        first_sent_at = pkg.reminder_sent_at
        self.assertIsNotNone(first_sent_at)

        call_command("remind_unpicked_packages")
        pkg.refresh_from_db()
        self.assertEqual(pkg.reminder_sent_at, first_sent_at)


def _make_helpdesk_user():
    group, _ = Group.objects.get_or_create(name="Recevio_Helpdesk")
    user = User.objects.create_user("helpdeskuser", password="pw")
    user.groups.add(group)
    return user


def _make_reception_user():
    group, _ = Group.objects.get_or_create(name="Recevio_Reception")
    user = User.objects.create_user(f"receptionuser{User.objects.count()}", password="pw")
    user.groups.add(group)
    return user


class KioskRoutingTestCase(TestCase):
    """All kiosk/panel URLs are wrapped in i18n_patterns(), registered under the
    'pl' prefix (settings.LANGUAGES), while settings.LANGUAGE_CODE is 'pl-pl' —
    a pre-existing mismatch that makes a bare reverse() outside of a request
    context (as in test setup) emit '/pl-pl/...' instead of the '/pl/...' the
    URLconf actually serves. Activating 'pl' explicitly works around that here;
    the settings mismatch itself is a separate, pre-existing issue to flag,
    not something to fix as a side effect of adding tests."""

    def setUp(self):
        super().setUp()
        activate('pl')


class ChooseMethodTemplateTests(KioskRoutingTestCase):
    """The 0036 data migration seeds all four methods active, matching today's
    behavior before this feature existed, so these assert against the seeded state."""

    def test_only_active_methods_render_as_tiles(self):
        RegistrationMethod.objects.filter(slug="badge").update(is_active=False)
        response = self.client.get(reverse("choose_method"))
        self.assertContains(response, reverse("enter_id"))
        self.assertNotContains(response, reverse("enter_badge"))

    def test_unavailable_banner_shown_when_flagged(self):
        response = self.client.get(reverse("choose_method"), {"unavailable": "badge"})
        self.assertContains(response, "currently unavailable")


class DisabledMethodRedirectTests(KioskRoutingTestCase):
    def test_disabled_method_redirects_to_choose_method(self):
        RegistrationMethod.objects.filter(slug="badge").update(is_active=False)
        response = self.client.get(reverse("enter_badge"))
        self.assertRedirects(
            response,
            f"{reverse('choose_method')}?unavailable=badge",
            fetch_redirect_response=False,
        )

    def test_active_method_is_reachable(self):
        RegistrationMethod.objects.filter(slug="badge").update(is_active=True)
        response = self.client.get(reverse("enter_badge"))
        self.assertEqual(response.status_code, 200)


class RegistrationStageToggleTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.user = _make_helpdesk_user()
        self.client.force_login(self.user)

    def test_configurable_stage_can_be_toggled(self):
        stage = RegistrationStage.objects.get(method__slug="badge", stage_key="safety_subflow")
        self.assertTrue(stage.is_configurable)
        response = self.client.post(reverse("registration_stage_toggle"), {
            "stage_id": stage.id, "is_active": "false",
        })
        self.assertEqual(response.status_code, 200)
        stage.refresh_from_db()
        self.assertFalse(stage.is_active)

    def test_locked_stage_cannot_be_toggled(self):
        stage = RegistrationStage.objects.get(method__slug="manual", stage_key="safety_subflow")
        self.assertFalse(stage.is_configurable)
        was_active = stage.is_active
        response = self.client.post(reverse("registration_stage_toggle"), {
            "stage_id": stage.id, "is_active": "false",
        })
        self.assertEqual(response.status_code, 400)
        stage.refresh_from_db()
        self.assertEqual(stage.is_active, was_active)


class RegistrationMethodsPanelPermissionTests(KioskRoutingTestCase):
    def test_anonymous_user_is_redirected(self):
        response = self.client.get(reverse("registration_methods_panel"))
        self.assertEqual(response.status_code, 302)

    def test_non_helpdesk_user_is_denied(self):
        User.objects.create_user("plainuser", password="pw")
        self.client.login(username="plainuser", password="pw")
        response = self.client.get(reverse("registration_methods_panel"))
        self.assertNotEqual(response.status_code, 200)

    def test_helpdesk_user_can_view_panel(self):
        self.client.force_login(_make_helpdesk_user())
        response = self.client.get(reverse("registration_methods_panel"))
        self.assertEqual(response.status_code, 200)

    def test_anonymous_cannot_toggle_method(self):
        method = RegistrationMethod.objects.get(slug="badge")
        response = self.client.post(reverse("registration_method_toggle"), {
            "method_id": method.id, "is_active": "false",
        })
        self.assertNotEqual(response.status_code, 200)
        method.refresh_from_db()
        self.assertTrue(method.is_active)

    def test_anonymous_cannot_create_reservation_code(self):
        response = self.client.get(reverse("reservation_code_create"))
        self.assertEqual(response.status_code, 302)

    def test_plain_user_cannot_create_reservation_code(self):
        User.objects.create_user("plainuser2", password="pw")
        self.client.login(username="plainuser2", password="pw")
        response = self.client.get(reverse("reservation_code_create"))
        self.assertNotEqual(response.status_code, 200)

    def test_reception_alone_cannot_create_reservation_code(self):
        """Reservation access is its own dedicated group now — Reception
        membership by itself is no longer enough (see Recevio_Reservation)."""
        group, _ = Group.objects.get_or_create(name="Recevio_Reception")
        user = User.objects.create_user("receptionuser0", password="pw")
        user.groups.add(group)
        self.client.force_login(user)
        response = self.client.get(reverse("reservation_code_create"))
        self.assertNotEqual(response.status_code, 200)

    def test_reservation_group_can_create_reservation_code(self):
        """The dedicated Recevio_Reservation group (manageable from the Users
        page) is what actually grants access, independent of Reception/Helpdesk."""
        group, _ = Group.objects.get_or_create(name="Recevio_Reservation")
        user = User.objects.create_user("receptionuser", password="pw")
        user.groups.add(group)
        self.client.force_login(user)
        response = self.client.get(reverse("reservation_code_create"))
        self.assertEqual(response.status_code, 200)


class CompletionScreenContentTemplateTests(KioskRoutingTestCase):
    def test_print_popup_hidden_by_default(self):
        content = CompletionScreenContent.get_for("manual")
        self.assertFalse(content.print_popup_enabled)
        response = self.client.get(reverse("choose_method"))  # sanity: app boots
        self.assertEqual(response.status_code, 200)

    @staticmethod
    def _ctx(content, lang="pl", **extra):
        ctx = {
            "content": content,
            "heading": content.get_text("heading", lang),
            "subheading": content.get_text("subheading", lang),
            "body_no_badge": content.get_text("body_no_badge", lang),
            "footer_note": content.get_text("footer_note", lang),
            "badge_issuance_note": content.get_text("badge_issuance_note", lang),
        }
        ctx.update(extra)
        return ctx

    def test_complete_html_omits_popup_when_disabled(self):
        from django.template.loader import render_to_string
        content = CompletionScreenContent.get_for("manual")
        content.print_popup_enabled = False
        html = render_to_string("kiosk/complete.html", self._ctx(
            content, is_production=True, visitor_id=1,
        ))
        self.assertNotIn("window.open(", html)

    def test_complete_html_includes_popup_when_enabled(self):
        from django.template.loader import render_to_string
        content = CompletionScreenContent.get_for("manual")
        content.print_popup_enabled = True
        html = render_to_string("kiosk/complete.html", self._ctx(
            content, is_production=True, visitor_id=1,
        ))
        self.assertIn("window.open(", html)

    def test_custom_heading_appears_on_screen(self):
        from django.template.loader import render_to_string
        content = CompletionScreenContent.get_for("code")
        content.heading_pl = "Dziękujemy za rejestrację!"
        html = render_to_string("kiosk/complete_code.html", self._ctx(
            content, lang="pl", is_production=False,
        ))
        self.assertIn("Dziękujemy za rejestrację!", html)


class CodeRegistrationFlowTests(KioskRoutingTestCase):
    """End-to-end walk through the restored 'enter code' method. factory=False
    so the test stays fast and deterministic (no printer/SMTP network calls)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The signature step writes a real file via default_storage; media/ is
        # tracked in git (guest signature images), so tests must never write
        # there — route uploads to a throwaway directory for this class only.
        cls._media_root = tempfile.mkdtemp(prefix="recevio-test-media-")
        cls._media_root_override = override_settings(MEDIA_ROOT=cls._media_root)
        cls._media_root_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._media_root_override.disable()
        shutil.rmtree(cls._media_root, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.reservation = Reservation.objects.create(
            user=_make_helpdesk_user(),
            visitor_first_name="Jan",
            visitor_last_name="Kowalski",
            phone="123456789",
            factory=False,
            date=timezone.now().date(),
        )
        self.code = ReservationCode.objects.create(reservation=self.reservation)

    def test_full_chain_creates_visitor_without_sms(self):
        c = self.client

        resp = c.post(reverse("enter_code"), {"code": self.code.code})
        self.assertRedirects(
            resp, reverse("enter_visitor_id_for_code", args=[self.reservation.id]),
        )

        resp = c.post(
            reverse("enter_visitor_id_for_code", args=[self.reservation.id]),
            {"visitor_id": "001"},
        )
        self.assertRedirects(resp, reverse("signature_from_code"))

        resp = c.post(reverse("signature_from_code"), {
            "signature_data": _non_blank_signature_data_url(),
        })
        # finalize_from_code is itself a process-and-redirect view (never
        # returns 200), so don't follow it here — just check where it points.
        self.assertRedirects(
            resp, reverse("finalize_from_code"), fetch_redirect_response=False,
        )

        # This is the view that regressed with @login_required — an anonymous
        # kiosk session must be able to reach it.
        resp = c.get(reverse("finalize_from_code"))
        self.assertRedirects(
            resp, reverse("complete_code", args=[self.reservation.id]),
        )

        resp = c.get(reverse("complete_code", args=[self.reservation.id]))
        self.assertEqual(resp.status_code, 200)

        visitor = Visitor.objects.get(reservation=self.reservation)
        self.assertEqual(visitor.first_name, "Jan")
        self.assertIn(visitor.sms_status, ("skipped", "sent", "timeout", "error"))
        self.assertNotEqual(self.reservation.sms_status, "sent")  # never touched by SMS gateway

        self.code.refresh_from_db()
        self.assertGreaterEqual(self.code.usage_count, 1)


from django.contrib.auth.hashers import make_password


class ChipPinBackendTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("chipuser", password="unused")
        self.profile = AdminProfile.objects.create(user=self.user, chip_number="12345")

    def test_correct_pin_authenticates(self):
        self.profile.pin_hash = make_password("654321")
        self.profile.save(update_fields=["pin_hash"])
        authenticated = ChipPinBackend().authenticate(None, chip_number="12345", pin="654321")
        self.assertEqual(authenticated, self.user)

    def test_wrong_pin_fails(self):
        self.profile.pin_hash = make_password("654321")
        self.profile.save(update_fields=["pin_hash"])
        self.assertIsNone(ChipPinBackend().authenticate(None, chip_number="12345", pin="000000"))

    def test_no_pin_set_yet_fails(self):
        self.assertIsNone(ChipPinBackend().authenticate(None, chip_number="12345", pin="654321"))

    def test_unknown_chip_number_does_not_crash(self):
        self.assertIsNone(ChipPinBackend().authenticate(None, chip_number="99999", pin="654321"))

    def test_missing_kwargs_returns_none(self):
        self.assertIsNone(ChipPinBackend().authenticate(None))


class ChipLoginFlowTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("chipflow", password="unused")
        self.profile = AdminProfile.objects.create(user=self.user, chip_number="54321")

    def test_first_login_sets_pin_and_logs_in(self):
        c = self.client
        resp = c.post(reverse("login"), {"step": "chip", "chip_number": "54321"})
        self.assertContains(resp, 'name="step" value="set_pin"')

        resp = c.post(reverse("login"), {
            "step": "set_pin", "pin": "111222", "pin_confirm": "111222",
        })
        self.assertEqual(resp.status_code, 302)
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.has_pin())
        self.assertIsNotNone(self.profile.pin_set_at)

        self.assertEqual(c.get(reverse("profile")).status_code, 200)

    def test_mismatched_pin_confirmation_is_not_saved(self):
        c = self.client
        c.post(reverse("login"), {"step": "chip", "chip_number": "54321"})
        c.post(reverse("login"), {
            "step": "set_pin", "pin": "111222", "pin_confirm": "999999",
        })
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.has_pin())

    def test_existing_pin_correct_code_logs_in(self):
        self.profile.pin_hash = make_password("777888")
        self.profile.pin_set_at = timezone.now()
        self.profile.save()
        c = self.client
        c.post(reverse("login"), {"step": "chip", "chip_number": "54321"})
        resp = c.post(reverse("login"), {"step": "enter_pin", "pin": "777888"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(c.get(reverse("profile")).status_code, 200)

    def test_existing_pin_wrong_code_does_not_log_in(self):
        self.profile.pin_hash = make_password("777888")
        self.profile.pin_set_at = timezone.now()
        self.profile.save()
        c = self.client
        c.post(reverse("login"), {"step": "chip", "chip_number": "54321"})
        c.post(reverse("login"), {"step": "enter_pin", "pin": "000000"})
        # still anonymous -> @login_required bounces to login
        self.assertEqual(c.get(reverse("profile")).status_code, 302)

    def test_unknown_chip_number_does_not_log_in(self):
        c = self.client
        c.post(reverse("login"), {"step": "chip", "chip_number": "00000"})
        self.assertEqual(c.get(reverse("profile")).status_code, 302)

    def test_superuser_login_redirects_to_django_admin(self):
        su = User.objects.create_superuser("superchip", "s@example.com", "unused")
        AdminProfile.objects.create(user=su, chip_number="90000")
        c = self.client
        c.post(reverse("login"), {"step": "chip", "chip_number": "90000"})
        resp = c.post(reverse("login"), {
            "step": "set_pin", "pin": "135790", "pin_confirm": "135790",
        })
        self.assertRedirects(resp, "/nimda/", fetch_redirect_response=False)


class ResetAuthorizationCodeTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.admin = _make_helpdesk_user()
        self.client.force_login(self.admin)
        self.target_user = User.objects.create_user("resetme", password="unused")
        self.profile = AdminProfile.objects.create(
            user=self.target_user, chip_number="11111",
            pin_hash=make_password("222222"), pin_set_at=timezone.now(),
        )

    def test_reset_clears_pin(self):
        resp = self.client.post(
            reverse("helpdesk_user_edit", args=[self.target_user.pk]),
            {"action": "reset_pin"},
        )
        self.assertEqual(resp.status_code, 302)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.pin_hash, "")
        self.assertIsNone(self.profile.pin_set_at)

    def test_user_must_set_new_pin_after_reset(self):
        self.client.post(
            reverse("helpdesk_user_edit", args=[self.target_user.pk]),
            {"action": "reset_pin"},
        )
        c2 = self.client
        resp = c2.post(reverse("login"), {"step": "chip", "chip_number": "11111"})
        self.assertContains(resp, 'name="step" value="set_pin"')


class ChipNumberAssignmentTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.admin = _make_helpdesk_user()
        self.client.force_login(self.admin)
        self.user_a = User.objects.create_user("usera", password="unused")
        self.user_b = User.objects.create_user("userb", password="unused")
        AdminProfile.objects.create(user=self.user_a, chip_number="33333")

    def test_cannot_assign_duplicate_chip_number(self):
        self.client.post(
            reverse("helpdesk_user_edit", args=[self.user_b.pk]),
            {"action": "update", "chip_number": "33333"},
        )
        profile_b, _ = AdminProfile.objects.get_or_create(user=self.user_b)
        self.assertNotEqual(profile_b.chip_number, "33333")

    def test_invalid_chip_number_format_is_rejected(self):
        self.client.post(
            reverse("helpdesk_user_edit", args=[self.user_b.pk]),
            {"action": "update", "chip_number": "abc12"},
        )
        profile_b, _ = AdminProfile.objects.get_or_create(user=self.user_b)
        self.assertNotEqual(profile_b.chip_number, "abc12")

    def test_valid_chip_number_is_saved(self):
        self.client.post(
            reverse("helpdesk_user_edit", args=[self.user_b.pk]),
            {"action": "update", "chip_number": "44444"},
        )
        profile_b, _ = AdminProfile.objects.get_or_create(user=self.user_b)
        self.assertEqual(profile_b.chip_number, "44444")


class RegistrationMethodLabelI18nTests(KioskRoutingTestCase):
    """The kiosk method-name regression: labels must follow the visitor's
    selected language again (see RegistrationMethod.get_label)."""

    def test_get_label_prefers_requested_language(self):
        method = RegistrationMethod.objects.get(slug="badge")
        method.label_pl = "Identyfikator"
        method.label_en = "Badge"
        method.save(update_fields=["label_pl", "label_en"])
        self.assertEqual(method.get_label("pl"), "Identyfikator")
        self.assertEqual(method.get_label("en"), "Badge")

    def test_get_label_falls_back_to_legacy_label_when_blank(self):
        method = RegistrationMethod.objects.get(slug="badge")
        method.label_pl = ""
        method.label_en = ""
        method.label = "Badge"
        method.save(update_fields=["label_pl", "label_en", "label"])
        self.assertEqual(method.get_label("pl"), "Badge")

    def test_choose_method_view_renders_polish_label(self):
        RegistrationMethod.objects.filter(slug="manual").update(
            label_pl="Formularz tożsamości", label_en="Identification form",
        )
        session = self.client.session
        session[settings.LANGUAGE_COOKIE_NAME] = "pl"
        session.save()
        response = self.client.get(reverse("choose_method"))
        self.assertContains(response, "Formularz tożsamości")
        self.assertNotContains(response, "Identification form")

    def test_choose_method_view_renders_english_label(self):
        RegistrationMethod.objects.filter(slug="manual").update(
            label_pl="Formularz tożsamości", label_en="Identification form",
        )
        session = self.client.session
        session[settings.LANGUAGE_COOKIE_NAME] = "en"
        session.save()
        response = self.client.get(reverse("choose_method"))
        self.assertContains(response, "Identification form")
        self.assertNotContains(response, "Formularz tożsamości")


class VisitorFormKeyboardClassTests(TestCase):
    """The kiosk's on-screen keyboard only binds to input.kb-alpha (see
    kiosk/_virtual_keyboard.html) — VisitorForm must put that class on its
    free-text fields for the keyboard to appear on the guest-details form."""

    def test_text_fields_get_kb_alpha_class(self):
        form = VisitorForm()
        for name in ("first_name", "last_name", "phone", "other_company", "other_purpose"):
            self.assertIn("kb-alpha", form.fields[name].widget.attrs.get("class", ""))

    def test_non_text_fields_do_not_get_kb_alpha_class(self):
        form = VisitorForm()
        for name in ("factory", "host", "no_company", "visit_purpose_choice"):
            self.assertNotIn("kb-alpha", form.fields[name].widget.attrs.get("class", ""))


class ReservationManagementTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.reception = _make_reception_user()
        reservation_group, _ = Group.objects.get_or_create(name="Recevio_Reservation")
        self.reception.groups.add(reservation_group)
        self.client.force_login(self.reception)
        self.reservation = Reservation.objects.create(
            user=self.reception,
            visitor_first_name="Jan",
            visitor_last_name="Kowalski",
            phone="123456789",
            factory=False,
            date=timezone.now().date(),
            status="sent",
        )
        self.code = ReservationCode.objects.create(reservation=self.reservation)
        self.code.usage_count = 2
        self.code.save(update_fields=["usage_count"])

    def test_reset_usage_zeroes_counter(self):
        resp = self.client.post(reverse("reservation_code_reset_usage", args=[self.code.pk]))
        self.assertEqual(resp.status_code, 302)
        self.code.refresh_from_db()
        self.assertEqual(self.code.usage_count, 0)

    def test_reset_usage_requires_reservation_permission(self):
        User.objects.create_user("plainuser3", password="pw")
        self.client.logout()
        self.client.login(username="plainuser3", password="pw")
        resp = self.client.post(reverse("reservation_code_reset_usage", args=[self.code.pk]))
        self.assertNotEqual(resp.status_code, 200)
        self.code.refresh_from_db()
        self.assertEqual(self.code.usage_count, 2)

    def test_cancel_sets_status_cancelled(self):
        resp = self.client.post(reverse("reservation_cancel", args=[self.reservation.pk]))
        self.assertEqual(resp.status_code, 302)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, "cancelled")
        self.assertIsNotNone(self.reservation.cancelled_at)

    def test_helpdesk_alone_cannot_cancel_someone_elses_reservation(self):
        """Recevio_Helpdesk by itself no longer implies Reservation access —
        it has to carry the dedicated Recevio_Reservation group too."""
        self.client.logout()
        self.client.force_login(_make_helpdesk_user())
        resp = self.client.post(reverse("reservation_cancel", args=[self.reservation.pk]))
        self.assertEqual(resp.status_code, 403)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, "sent")

    def test_non_owner_with_reservation_group_can_cancel(self):
        self.client.logout()
        other = _make_helpdesk_user()
        reservation_group, _ = Group.objects.get_or_create(name="Recevio_Reservation")
        other.groups.add(reservation_group)
        self.client.force_login(other)
        resp = self.client.post(reverse("reservation_cancel", args=[self.reservation.pk]))
        self.assertEqual(resp.status_code, 302)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, "cancelled")

    def test_completed_reservation_cannot_be_cancelled(self):
        self.reservation.status = "completed"
        self.reservation.save(update_fields=["status"])
        self.client.post(reverse("reservation_cancel", args=[self.reservation.pk]))
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, "completed")


class ComingVisitorsViewTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(_make_reception_user())

    def test_lists_upcoming_unarrived_reservation(self):
        reservation = Reservation.objects.create(
            user=_make_reception_user(),
            visitor_first_name="Anna",
            visitor_last_name="Nowak",
            phone="987654321",
            factory=False,
            date=timezone.now().date() + timedelta(days=1),
            status="sent",
        )
        response = self.client.get(reverse("coming_visitors"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Anna")
        self.assertContains(response, "Nowak")


class AccountDeactivationTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.admin = _make_helpdesk_user()
        self.client.force_login(self.admin)
        self.target_user = User.objects.create_user("deactivateme", password="unused")
        self.profile = AdminProfile.objects.create(
            user=self.target_user, chip_number="55555",
            pin_hash=make_password("123456"), pin_set_at=timezone.now(),
        )

    def test_deactivate_sets_is_active_false(self):
        resp = self.client.post(
            reverse("helpdesk_user_edit", args=[self.target_user.pk]),
            {"action": "deactivate"},
        )
        self.assertEqual(resp.status_code, 302)
        self.target_user.refresh_from_db()
        self.assertFalse(self.target_user.is_active)

    def test_reactivate_sets_is_active_true(self):
        self.target_user.is_active = False
        self.target_user.save(update_fields=["is_active"])
        resp = self.client.post(
            reverse("helpdesk_user_edit", args=[self.target_user.pk]),
            {"action": "reactivate"},
        )
        self.assertEqual(resp.status_code, 302)
        self.target_user.refresh_from_db()
        self.assertTrue(self.target_user.is_active)

    def test_cannot_deactivate_own_account(self):
        resp = self.client.post(
            reverse("helpdesk_user_edit", args=[self.admin.pk]),
            {"action": "deactivate"},
        )
        self.assertEqual(resp.status_code, 302)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_deactivated_user_cannot_log_in_via_chip_pin(self):
        self.target_user.is_active = False
        self.target_user.save(update_fields=["is_active"])
        user = ChipPinBackend().authenticate(None, chip_number="55555", pin="123456")
        self.assertIsNone(user)

    def test_active_user_can_still_log_in_via_chip_pin(self):
        user = ChipPinBackend().authenticate(None, chip_number="55555", pin="123456")
        self.assertEqual(user, self.target_user)


class CompletionScreenContentI18nTests(KioskRoutingTestCase):
    def test_get_text_prefers_requested_language(self):
        content = CompletionScreenContent.get_for("manual")
        content.heading_pl = "Zarejestrowano"
        content.heading_en = "Registered"
        content.save(update_fields=["heading_pl", "heading_en"])
        self.assertEqual(content.get_text("heading", "pl"), "Zarejestrowano")
        self.assertEqual(content.get_text("heading", "en"), "Registered")

    def test_get_text_falls_back_to_other_language_then_legacy(self):
        content = CompletionScreenContent.get_for("manual")
        content.heading_pl = ""
        content.heading_en = "Registered"
        content.heading = "Legacy heading"
        content.save(update_fields=["heading_pl", "heading_en", "heading"])
        self.assertEqual(content.get_text("heading", "pl"), "Registered")

        content.heading_en = ""
        content.save(update_fields=["heading_en"])
        self.assertEqual(content.get_text("heading", "pl"), "Legacy heading")

    def test_badge_issuance_note_rendered_only_when_production(self):
        from django.template.loader import render_to_string
        CompletionScreenContent.objects.filter(screen="code").update(
            badge_issuance_note_pl="Naklejkę wyda recepcja.",
            badge_issuance_note_en="Reception will issue the badge.",
        )
        content = CompletionScreenContent.get_for("code")
        html_production = render_to_string("kiosk/complete_code.html", {
            "content": content, "is_production": True, "badge_color": "Green",
            "heading": content.get_text("heading", "pl"),
            "subheading": content.get_text("subheading", "pl"),
            "body_no_badge": content.get_text("body_no_badge", "pl"),
            "footer_note": content.get_text("footer_note", "pl"),
            "badge_issuance_note": content.get_text("badge_issuance_note", "pl"),
        })
        self.assertIn("Naklejkę wyda recepcja.", html_production)

        html_no_badge = render_to_string("kiosk/complete_code.html", {
            "content": content, "is_production": False,
            "heading": content.get_text("heading", "pl"),
            "subheading": content.get_text("subheading", "pl"),
            "body_no_badge": content.get_text("body_no_badge", "pl"),
            "footer_note": content.get_text("footer_note", "pl"),
            "badge_issuance_note": content.get_text("badge_issuance_note", "pl"),
        })
        self.assertNotIn("Naklejkę wyda recepcja.", html_no_badge)


class ChooseMethodAutoSkipTests(KioskRoutingTestCase):
    def test_redirects_straight_to_the_only_active_method(self):
        RegistrationMethod.objects.exclude(slug="badge").update(is_active=False)
        RegistrationMethod.objects.filter(slug="badge").update(is_active=True)
        response = self.client.get(reverse("choose_method"))
        self.assertRedirects(response, reverse("enter_badge"), fetch_redirect_response=False)

    def test_still_shows_picker_when_exit_also_active(self):
        RegistrationMethod.objects.exclude(slug__in=["badge", "exit"]).update(is_active=False)
        RegistrationMethod.objects.filter(slug__in=["badge", "exit"]).update(is_active=True)
        response = self.client.get(reverse("choose_method"))
        self.assertEqual(response.status_code, 200)

    def test_still_shows_picker_with_multiple_registration_methods(self):
        RegistrationMethod.objects.filter(slug__in=["manual", "badge"]).update(is_active=True)
        RegistrationMethod.objects.exclude(slug__in=["manual", "badge"]).update(is_active=False)
        response = self.client.get(reverse("choose_method"))
        self.assertEqual(response.status_code, 200)

    def test_does_not_auto_skip_right_after_a_method_was_disabled(self):
        RegistrationMethod.objects.exclude(slug="badge").update(is_active=False)
        RegistrationMethod.objects.filter(slug="badge").update(is_active=True)
        response = self.client.get(reverse("choose_method"), {"unavailable": "code"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "currently unavailable")


class NotificationsBellTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.staff = _make_helpdesk_user()
        self.client.force_login(self.staff)

    def _make_kiosk_visitor(self, **kwargs):
        defaults = dict(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, approved=False,
        )
        defaults.update(kwargs)
        return Visitor.objects.create(**defaults)

    def test_status_counts_unapproved_visitors(self):
        self._make_kiosk_visitor()
        self._make_kiosk_visitor(visitor_id="002")
        resp = self.client.get(reverse("notifications_status"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 2)

    def test_approved_visitors_are_not_counted(self):
        self._make_kiosk_visitor(approved=True)
        resp = self.client.get(reverse("notifications_status"))
        self.assertEqual(resp.json()["count"], 0)

    def test_mark_seen_only_hides_older_registrations(self):
        self._make_kiosk_visitor()
        self.client.post(reverse("notifications_mark_seen"))
        resp = self.client.get(reverse("notifications_status"))
        self.assertEqual(resp.json()["count"], 0)

        self._make_kiosk_visitor(visitor_id="003")
        resp = self.client.get(reverse("notifications_status"))
        self.assertEqual(resp.json()["count"], 1)

    def test_mark_seen_only_affects_the_caller(self):
        self._make_kiosk_visitor()
        self.client.post(reverse("notifications_mark_seen"))

        other_staff = _make_reception_user()
        self.client.logout()
        self.client.force_login(other_staff)
        resp = self.client.get(reverse("notifications_status"))
        self.assertEqual(resp.json()["count"], 1)


class VisitorDeleteTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
        )

    def test_helpdesk_can_delete_visitor(self):
        self.client.force_login(_make_helpdesk_user())
        resp = self.client.post(reverse("visitor_delete", args=[self.visitor.pk]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Visitor.objects.filter(pk=self.visitor.pk).exists())

    def test_non_helpdesk_user_cannot_delete_visitor(self):
        User.objects.create_user("plainuser4", password="pw")
        self.client.login(username="plainuser4", password="pw")
        resp = self.client.post(reverse("visitor_delete", args=[self.visitor.pk]))
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(Visitor.objects.filter(pk=self.visitor.pk).exists())

    def test_get_request_is_not_allowed(self):
        self.client.force_login(_make_helpdesk_user())
        resp = self.client.get(reverse("visitor_delete", args=[self.visitor.pk]))
        self.assertEqual(resp.status_code, 405)
        self.assertTrue(Visitor.objects.filter(pk=self.visitor.pk).exists())

    def test_dashboard_renders_delete_column_for_helpdesk(self):
        """Regression: dashboard.html uses the has_group filter in its own
        {% if %} (the Delete column header/button) — {% load %} tags don't
        inherit through {% extends %}, so this crashed with a
        TemplateSyntaxError in production until dashboard.html got its own
        {% load user_groups %}."""
        self.client.force_login(_make_helpdesk_user())
        resp = self.client.get(reverse("dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse("visitor_delete", args=[self.visitor.pk]))

    def test_dashboard_renders_for_non_helpdesk_user(self):
        plain = User.objects.create_user("plainuser5", password="pw")
        self.client.force_login(plain)
        resp = self.client.get(reverse("dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, reverse("visitor_delete", args=[self.visitor.pk]))


class ProfilePersonalInfoTests(KioskRoutingTestCase):
    """Regression: the profile page showed AdminProfile.first_name/last_name/
    email, duplicate fields that default to '-'/'' and are only ever filled
    by the LDAP backend — which is disabled (on-prem AD unreachable from
    Azure). The real, populated values live on auth.User."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            "janek", password="pw",
            first_name="Jan", last_name="Kowalski", email="jan.kowalski@brueggen.com",
        )
        self.client.force_login(self.user)

    def test_profile_shows_the_real_user_fields(self):
        response = self.client.get(reverse("profile"))
        self.assertContains(response, "Jan")
        self.assertContains(response, "Kowalski")
        self.assertContains(response, "jan.kowalski@brueggen.com")

    def test_profile_does_not_blank_out_when_adminprofile_defaults_are_unset(self):
        # AdminProfile.first_name/last_name/email default to "-" — confirm the
        # page no longer renders those placeholders instead of the real name.
        profile, _ = AdminProfile.objects.get_or_create(user=self.user)
        self.assertEqual(profile.first_name, "-")
        response = self.client.get(reverse("profile"))
        self.assertNotContains(response, "<strong>First Name:</strong> -")


class GenerateBhpPdfTests(TestCase):
    """Regression: the BHP PDF stamped visitor.end_time on the page, but
    end_time is only set when a visitor checks out — generating this for
    anyone still on-site crashed with AttributeError ('NoneType' has no
    strftime). start_time (auto_now_add, always set) is the right field —
    it's already what the view uses for the PDF's filename."""

    def test_generates_for_a_visitor_still_on_site(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, language="pl",
            end_time=None,
        )
        pdf_stream = generate_bhp_pdf(visitor)
        self.assertGreater(len(pdf_stream.getvalue()), 0)

    def test_generates_in_english(self):
        visitor = Visitor.objects.create(
            first_name="John", last_name="Smith", visit_purpose="",
            visitor_id="002", production_area=False, language="en",
            end_time=None,
        )
        pdf_stream = generate_bhp_pdf(visitor)
        self.assertGreater(len(pdf_stream.getvalue()), 0)

    def test_skips_corrupt_visitor_signature_bytes_instead_of_crashing(self):
        """Visitor.signed can in principle hold bytes fitz can't decode as
        an image. generate_bhp_pdf must degrade gracefully instead of
        raising."""
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, language="pl",
            end_time=None,
        )
        visitor.signed = b"not a real image"
        visitor.save()
        pdf_stream = generate_bhp_pdf(visitor)
        self.assertGreater(len(pdf_stream.getvalue()), 0)

    def test_skips_corrupt_staff_signature_bytes_instead_of_crashing(self):
        approver = User.objects.create_user("approver_missing_sig", password="pw")
        profile = AdminProfile.objects.create(user=approver)
        profile.signature = b"not a real image"
        profile.save(update_fields=["signature"])
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, language="pl",
            end_time=None, approved_by=approver,
        )
        pdf_stream = generate_bhp_pdf(visitor)
        self.assertGreater(len(pdf_stream.getvalue()), 0)


class StaffSignatureResolutionTests(TestCase):
    """_resolve_staff_signature_bytes prefers the fresh host signature from
    the kiosk's Confirm guest screen over the old returned_by admin-profile
    signature, which in turn beats the generic default image."""

    def test_falls_back_to_default_image_when_nothing_set(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
        )
        default_path = os.path.join(settings.BASE_DIR, "GuestBook", "static", "images", "default_signature.png")
        with open(default_path, "rb") as f:
            expected = f.read()
        self.assertEqual(_resolve_staff_signature_bytes(visitor), expected)

    def test_prefers_host_signature_over_returned_by(self):
        admin = User.objects.create_user("admin1", password="pw")
        profile = AdminProfile.objects.create(user=admin)
        profile.signature = b"RETURNED_SIG"
        profile.save(update_fields=["signature"])
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
            returned_by=admin, host_signature=b"HOST_SIG",
        )
        self.assertEqual(_resolve_staff_signature_bytes(visitor), b"HOST_SIG")

    def test_prefers_approved_by_over_returned_by(self):
        approver = User.objects.create_user("approver1", password="pw")
        approver_profile = AdminProfile.objects.create(user=approver)
        approver_profile.signature = b"APPROVER_SIG"
        approver_profile.save(update_fields=["signature"])

        returner = User.objects.create_user("returner1", password="pw")
        returner_profile = AdminProfile.objects.create(user=returner)
        returner_profile.signature = b"RETURNER_SIG"
        returner_profile.save(update_fields=["signature"])

        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
            approved_by=approver, returned_by=returner,
        )
        self.assertEqual(_resolve_staff_signature_bytes(visitor), b"APPROVER_SIG")

    def test_host_signature_still_wins_over_approved_by(self):
        approver = User.objects.create_user("approver2", password="pw")
        profile = AdminProfile.objects.create(user=approver)
        profile.signature = b"APPROVER_SIG"
        profile.save(update_fields=["signature"])
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
            approved_by=approver, host_signature=b"HOST_SIG",
        )
        self.assertEqual(_resolve_staff_signature_bytes(visitor), b"HOST_SIG")


class ConfirmGuestListTests(KioskRoutingTestCase):
    def test_lists_approved_present_unsigned_visitor(self):
        visitor = Visitor.objects.create(
            first_name="Anna", last_name="Nowak", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
        )
        response = self.client.get(reverse("confirm_guest_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Anna")

    def test_excludes_unapproved_visitor(self):
        Visitor.objects.create(
            first_name="Anna", last_name="Nowak", visit_purpose="",
            visitor_id="001", production_area=False, approved=False,
        )
        response = self.client.get(reverse("confirm_guest_list"))
        self.assertNotContains(response, "Anna")

    def test_excludes_already_signed_visitor(self):
        Visitor.objects.create(
            first_name="Anna", last_name="Nowak", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
            host_signature=b"HOST_SIG",
        )
        response = self.client.get(reverse("confirm_guest_list"))
        self.assertNotContains(response, "Anna")

    def test_excludes_visitor_who_already_left(self):
        Visitor.objects.create(
            first_name="Anna", last_name="Nowak", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
            end_time=timezone.now(),
        )
        response = self.client.get(reverse("confirm_guest_list"))
        self.assertNotContains(response, "Anna")

    def test_list_is_sorted_alphabetically_by_first_name(self):
        Visitor.objects.create(
            first_name="Zbigniew", last_name="Nowak", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
        )
        Visitor.objects.create(
            first_name="Anna", last_name="Kowalski", visit_purpose="",
            visitor_id="002", production_area=False, approved=True,
        )
        response = self.client.get(reverse("confirm_guest_list"))
        content = response.content.decode()
        self.assertLess(content.index("Anna"), content.index("Zbigniew"))

    def test_search_input_carries_a_lowercase_name_for_each_row(self):
        """The template filters client-side on `data-name` — confirm it's
        actually emitted (lowercased) for the JS to match against."""
        Visitor.objects.create(
            first_name="Anna", last_name="Nowak", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
        )
        response = self.client.get(reverse("confirm_guest_list"))
        self.assertContains(response, 'data-name="anna nowak"')


class ConfirmGuestSignatureTests(KioskRoutingTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_root = tempfile.mkdtemp(prefix="recevio-test-media-")
        cls._media_root_override = override_settings(MEDIA_ROOT=cls._media_root)
        cls._media_root_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._media_root_override.disable()
        shutil.rmtree(cls._media_root, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.visitor = Visitor.objects.create(
            first_name="Anna", last_name="Nowak", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
        )

    def test_post_saves_host_signature(self):
        resp = self.client.post(
            reverse("confirm_guest_signature", args=[self.visitor.pk]),
            {"signature_data": _non_blank_signature_data_url()},
        )
        self.assertRedirects(resp, reverse("confirm_guest_list"))
        self.visitor.refresh_from_db()
        self.assertTrue(self.visitor.host_signature)
        self.assertIsNotNone(self.visitor.host_signed_at)

    def test_signed_visitor_disappears_from_the_list(self):
        self.client.post(
            reverse("confirm_guest_signature", args=[self.visitor.pk]),
            {"signature_data": _non_blank_signature_data_url()},
        )
        response = self.client.get(reverse("confirm_guest_list"))
        self.assertNotContains(response, "Anna")


class ConfirmGuestSignatureGuestDetailsTests(KioskRoutingTestCase):
    """The host confirming they've received a guest now sees a full guest
    details block (everything shown on the GuestBook detail view, plus the
    safety-question answers) above the signature pad, so they don't have to
    separately look the visitor up to check who/why/for whom."""

    def setUp(self):
        super().setUp()
        self.host = Host.objects.create(host_name="Jacek Suchocki", phone="123456789")

    def _response_for(self, **overrides):
        defaults = dict(
            first_name="Anna", last_name="Nowak", phone="987654321",
            visit_purpose="audit", visitor_id="099", production_area=True,
            with_supervision=True, host=self.host, approved=True,
            audit_number="XYZ999",
            safety_question_1="Nie", safety_question_2="Polska", safety_question_3="Tak",
        )
        defaults.update(overrides)
        visitor = Visitor.objects.create(**defaults)
        return self.client.get(reverse("confirm_guest_signature", args=[visitor.pk])), visitor

    def test_shows_guest_details_heading_above_signature_pad(self):
        response, _ = self._response_for()
        content = response.content.decode()
        heading_idx = content.index("Informacje o g")
        canvas_idx = content.index('id="signature-pad"')
        self.assertLess(heading_idx, canvas_idx)

    def test_shows_phone_company_and_purpose(self):
        response, _ = self._response_for()
        self.assertContains(response, "987654321")
        self.assertContains(response, "Audyt")

    def test_company_falls_back_to_no_company_text(self):
        response, _ = self._response_for(factory=None, company_name_text="")
        self.assertContains(response, "Brak")

    def test_company_shows_factory_name(self):
        company = Company.objects.create(company_name="Acme Sp. z o.o.", host_name=self.host)
        response, _ = self._response_for(factory=company)
        self.assertContains(response, "Acme Sp. z o.o.")

    def test_shows_audit_number_and_dates_when_present(self):
        response, _ = self._response_for()
        self.assertContains(response, "XYZ999")

    def test_hides_audit_number_when_absent(self):
        response, visitor = self._response_for(visit_purpose="", audit_number=None)
        self.assertNotContains(response, "Numer audytu")

    def test_shows_safety_question_answers_when_production_area(self):
        response, _ = self._response_for()
        self.assertContains(response, "Nie")
        self.assertContains(response, "Polska")

    def test_hides_safety_questions_when_not_production_area(self):
        response, _ = self._response_for(
            production_area=False, safety_question_1="", safety_question_2="", safety_question_3="",
        )
        self.assertNotContains(response, "biegunka")

    def test_shows_allergy_warning_when_allergic(self):
        response, _ = self._response_for(safety_question_3="Tak")
        self.assertContains(response, "strefy alergenne")

    def test_no_allergy_warning_when_not_allergic(self):
        response, _ = self._response_for(safety_question_3="Nie")
        self.assertNotContains(response, "strefy alergenne")

    def test_shows_host_and_visitor_id(self):
        response, _ = self._response_for()
        self.assertContains(response, "Jacek Suchocki")
        self.assertContains(response, "099")

    def test_blank_signature_error_rerender_still_shows_guest_details(self):
        visitor = Visitor.objects.create(
            first_name="Anna", last_name="Nowak", phone="987654321",
            visit_purpose="audit", visitor_id="099", production_area=True,
            with_supervision=True, host=self.host, approved=True,
            audit_number="XYZ999",
            safety_question_1="Nie", safety_question_2="Polska", safety_question_3="Tak",
        )
        blank_png = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
        buffer = BytesIO()
        blank_png.save(buffer, format="PNG")
        import base64
        data_url = f"data:image/png;base64,{base64.b64encode(buffer.getvalue()).decode()}"
        response = self.client.post(
            reverse("confirm_guest_signature", args=[visitor.pk]),
            {"signature_data": data_url},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "XYZ999")
        self.assertContains(response, "Jacek Suchocki")


class KnownGuestSkipsHostConfirmationTests(KioskRoutingTestCase):
    """Badge/trusted-visitor registrations (and anyone staff manually marked
    as a known guest in Approvals) are already known to their host, so they
    shouldn't need a separate host sign-off: excluded from the Confirm guest
    list, and the direct signature URL bounces back rather than asking a
    host to sign for them."""

    def setUp(self):
        super().setUp()
        self.known_visitor = Visitor.objects.create(
            first_name="Anna", last_name="Known", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
            known_guest=True,
        )
        self.unknown_visitor = Visitor.objects.create(
            first_name="Piotr", last_name="Unknown", visit_purpose="",
            visitor_id="002", production_area=False, approved=True,
            known_guest=False,
        )

    def test_known_guest_is_excluded_from_confirm_guest_list(self):
        response = self.client.get(reverse("confirm_guest_list"))
        self.assertNotContains(response, "Known")
        self.assertContains(response, "Unknown")

    def test_known_guest_direct_signature_url_redirects_away(self):
        response = self.client.get(
            reverse("confirm_guest_signature", args=[self.known_visitor.pk])
        )
        self.assertRedirects(response, reverse("confirm_guest_list"))

    def test_known_guest_cannot_be_signed_via_direct_post(self):
        response = self.client.post(
            reverse("confirm_guest_signature", args=[self.known_visitor.pk]),
            {"signature_data": _non_blank_signature_data_url()},
        )
        self.assertRedirects(response, reverse("confirm_guest_list"))
        self.known_visitor.refresh_from_db()
        self.assertFalse(self.known_visitor.host_signature)

    def test_unknown_guest_still_reachable_for_signing(self):
        response = self.client.get(
            reverse("confirm_guest_signature", args=[self.unknown_visitor.pk])
        )
        self.assertEqual(response.status_code, 200)


class PendingApprovalsMarksSeenTests(KioskRoutingTestCase):
    def test_visiting_pending_approvals_updates_notifications_seen_at(self):
        staff = _make_helpdesk_user()
        profile, _ = AdminProfile.objects.get_or_create(user=staff)
        self.assertIsNone(profile.notifications_seen_at)
        self.client.force_login(staff)

        self.client.get(reverse("pending_approvals"))

        profile.refresh_from_db()
        self.assertIsNotNone(profile.notifications_seen_at)

    def test_count_drops_to_zero_after_visiting_pending_approvals(self):
        staff = _make_helpdesk_user()
        self.client.force_login(staff)
        Visitor.objects.create(
            first_name="Anna", last_name="Nowak", visit_purpose="",
            visitor_id="001", production_area=False, approved=False,
        )
        self.assertEqual(self.client.get(reverse("notifications_status")).json()["count"], 1)

        self.client.get(reverse("pending_approvals"))

        self.assertEqual(self.client.get(reverse("notifications_status")).json()["count"], 0)


class NormalizeHostPhoneTests(TestCase):
    """Host.phone is max_length=9 — Excel stores phone numbers as a number
    with the '48' country-code prefix, e.g. 48668376832 (read back as an
    11-digit string), which overflowed the column and crashed host_import."""

    def test_strips_48_country_code_prefix(self):
        self.assertEqual(_normalize_host_phone("48668376832"), "668376832")

    def test_strips_plus_48_and_separators(self):
        self.assertEqual(_normalize_host_phone("+48 668-376-832"), "668376832")

    def test_leaves_plain_9_digit_number_untouched(self):
        self.assertEqual(_normalize_host_phone("668376832"), "668376832")

    def test_truncates_to_last_9_digits_if_still_too_long(self):
        self.assertEqual(len(_normalize_host_phone("1234567890123")), 9)


class HostImportTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(_make_helpdesk_user())

    def _upload_xlsx(self, rows):
        wb = openpyxl.Workbook()
        sheet = wb.active
        sheet.append(["ImieNazwisko", "Telefon", "Email"])
        for row in rows:
            sheet.append(row)
        stream = BytesIO()
        wb.save(stream)
        stream.seek(0)
        return SimpleUploadedFile(
            "hosts.xlsx", stream.read(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_import_normalizes_phone_with_country_code(self):
        upload = self._upload_xlsx([["Jan Kowalski", 48668376832, "jan.kowalski@brueggen.com"]])
        resp = self.client.post(reverse("host_import"), {"file": upload})
        self.assertEqual(resp.status_code, 302)
        host = Host.objects.get(host_name="Jan Kowalski")
        self.assertEqual(host.phone, "668376832")
        self.assertEqual(host.email, "jan.kowalski@brueggen.com")


class VisitorIdTwoOrThreeCharsTests(KioskRoutingTestCase):
    """The ID-entry screens hard-coded 'exactly 3 characters' client-side
    (enter_id.html and its two duplicates) — now accept 2 or 3. There was
    never a server-side length restriction, so this just locks in that a
    2-char ID keeps working end to end and the templates advertise the new
    range to the browser/virtual keyboard."""

    def test_enter_visitor_id_accepts_a_two_character_id(self):
        resp = self.client.post(reverse("enter_id"), {"visitor_id": "42"})
        self.assertRedirects(resp, reverse("guest_form", args=["42"]))

    def test_enter_id_template_advertises_2_to_3_chars(self):
        response = self.client.get(reverse("enter_id"))
        self.assertContains(response, 'pattern=".{2,3}"')


class VisitorDetailDisplayTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(_make_helpdesk_user())

    def test_shows_real_question_text_not_generic_labels(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=True,
            safety_question_1="Nie", safety_question_2="Polska", safety_question_3="Nie",
        )
        response = self.client.get(reverse("visitor_detail", args=[visitor.pk]))
        self.assertContains(response, "Which countries have you visited in the past four weeks?")
        self.assertNotContains(response, "Question 1:")
        self.assertNotContains(response, "Question 2:")
        self.assertNotContains(response, "Question 3:")

    def test_shows_approver_signature_when_present(self):
        approver = User.objects.create_user("approver3", password="pw")
        profile = AdminProfile.objects.create(user=approver)
        profile.signature = b"APPROVER_SIG"
        profile.save(update_fields=["signature"])
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, approved_by=approver,
        )
        response = self.client.get(reverse("visitor_detail", args=[visitor.pk]))
        self.assertContains(response, "Approver Signature")

    def test_shows_placeholder_when_approver_has_no_saved_signature(self):
        approver = User.objects.create_user("approver4", password="pw")
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, approved_by=approver,
        )
        response = self.client.get(reverse("visitor_detail", args=[visitor.pk]))
        self.assertContains(response, "No saved signature on this admin's profile yet.")

    def test_shows_translated_purpose_label_not_raw_stored_value(self):
        """KioskRoutingTestCase activates 'pl', so the lazily-translated label
        should render as the Polish 'Audyt', not the raw stored 'audit' key."""
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="audit",
            visitor_id="001", production_area=False,
        )
        response = self.client.get(reverse("visitor_detail", args=[visitor.pk]))
        self.assertContains(response, "Audyt")
        self.assertNotContains(response, ">audit<")

    def test_shows_audit_number_when_present(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="audit",
            visitor_id="001", production_area=False, audit_number="ABC123",
        )
        response = self.client.get(reverse("visitor_detail", args=[visitor.pk]))
        self.assertContains(response, "Audit Number")
        self.assertContains(response, "ABC123")

    def test_does_not_show_audit_number_row_when_absent(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
        )
        response = self.client.get(reverse("visitor_detail", args=[visitor.pk]))
        self.assertNotContains(response, "Audit Number")


class NearbyPersonsDisplayTests(KioskRoutingTestCase):
    def test_renders_without_send_print_columns(self):
        self.client.force_login(_make_helpdesk_user())
        Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
        )
        response = self.client.get(reverse("nearby_persons"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<th>Send</th>")
        self.assertNotContains(response, "<th>Print</th>")


class AuditNumberGenerationTests(KioskRoutingTestCase):
    def test_generates_unique_audit_number_on_first_audit_registration(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="audit",
            visitor_id="001", production_area=False,
        )
        session = self.client.session
        session['registration_mode'] = 'manual'
        session.save()
        self.client.get(reverse('finish_registration', args=[visitor.visitor_id]))
        visitor.refresh_from_db()
        self.assertIsNotNone(visitor.audit_number)
        self.assertEqual(len(visitor.audit_number), 6)

    def test_does_not_regenerate_when_already_set(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="audit",
            visitor_id="001", production_area=False, audit_number="ABC123",
        )
        session = self.client.session
        session['registration_mode'] = 'manual'
        session.save()
        self.client.get(reverse('finish_registration', args=[visitor.visitor_id]))
        visitor.refresh_from_db()
        self.assertEqual(visitor.audit_number, "ABC123")

    def test_non_audit_purpose_gets_no_audit_number(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski",
            visit_purpose="Business meeting with partners or contractors",
            visitor_id="001", production_area=False,
        )
        session = self.client.session
        session['registration_mode'] = 'manual'
        session.save()
        self.client.get(reverse('finish_registration', args=[visitor.visitor_id]))
        visitor.refresh_from_db()
        self.assertIsNone(visitor.audit_number)

    def test_shows_generated_audit_number_on_completion_screen(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="audit",
            visitor_id="001", production_area=False,
        )
        session = self.client.session
        session['registration_mode'] = 'manual'
        session.save()
        response = self.client.get(reverse('finish_registration', args=[visitor.visitor_id]))
        visitor.refresh_from_db()
        self.assertContains(response, visitor.audit_number)


class EnterAuditNumberTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.original = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="audit",
            visitor_id="001", production_area=False, audit_number="ABC123",
        )

    def test_unknown_number_shows_error(self):
        """KioskRoutingTestCase activates 'pl', so the now-translated error
        message renders in Polish, not the raw English msgid."""
        response = self.client.post(reverse('enter_audit_number'), {'audit_number': 'ZZZZZZ'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Nieprawidłowy numer audytu")

    def test_valid_number_redirects_to_id_entry(self):
        response = self.client.post(reverse('enter_audit_number'), {'audit_number': 'abc123'})
        self.assertRedirects(response, reverse('enter_visitor_id_for_audit'))
        self.assertEqual(self.client.session['audit_number'], 'ABC123')

    def test_rejects_date_outside_audit_range(self):
        self.original.audit_start_date = timezone.localdate() - timedelta(days=10)
        self.original.audit_end_date = timezone.localdate() - timedelta(days=9)
        self.original.save()
        response = self.client.post(reverse('enter_audit_number'), {'audit_number': 'ABC123'})
        self.assertContains(response, "nie jest dziś ważny")

    def test_accepts_date_inside_audit_range(self):
        today = timezone.localdate()
        self.original.audit_start_date = today
        self.original.audit_end_date = today
        self.original.save()
        response = self.client.post(reverse('enter_audit_number'), {'audit_number': 'ABC123'})
        self.assertRedirects(response, reverse('enter_visitor_id_for_audit'))


class AuditContinuationFlowTests(KioskRoutingTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_root = tempfile.mkdtemp(prefix="recevio-test-media-")
        cls._media_root_override = override_settings(MEDIA_ROOT=cls._media_root)
        cls._media_root_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._media_root_override.disable()
        shutil.rmtree(cls._media_root, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.host = Host.objects.create(host_name="Host A", phone="123456789")
        self.original = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="audit",
            visitor_id="001", production_area=True, with_supervision=True,
            audit_number="ABC123", host=self.host, approved=True,
            safety_question_1="Nie", safety_question_2="Polska", safety_question_3="Nie",
        )

    def _walk_the_flow(self, new_id="02"):
        self.client.post(reverse('enter_audit_number'), {'audit_number': 'ABC123'})
        self.client.post(reverse('enter_visitor_id_for_audit'), {'visitor_id': new_id})
        return self.client.post(
            reverse('signature_for_audit'),
            {'signature_data': _non_blank_signature_data_url()},
            follow=True,
        )

    def test_creates_a_new_visitor_row_with_copied_fields(self):
        response = self._walk_the_flow()
        self.assertEqual(Visitor.objects.count(), 2)
        new_visitor = Visitor.objects.exclude(pk=self.original.pk).get()

        self.assertEqual(new_visitor.visitor_id, '02')
        self.assertEqual(new_visitor.first_name, 'Jan')
        self.assertEqual(new_visitor.last_name, 'Kowalski')
        self.assertEqual(new_visitor.visit_purpose, 'audit')
        self.assertEqual(new_visitor.audit_number, 'ABC123')
        self.assertEqual(new_visitor.host_id, self.host.id)
        self.assertTrue(new_visitor.production_area)
        self.assertEqual(new_visitor.safety_question_1, 'Nie')
        self.assertTrue(new_visitor.signed)

        # Each day is independently trackable: its own approval/host-confirmation,
        # not inherited from the original visit.
        self.assertFalse(new_visitor.approved)
        self.assertFalse(new_visitor.host_signature)

        self.assertContains(response, 'ABC123')

    def test_original_visit_is_untouched(self):
        self._walk_the_flow()
        self.original.refresh_from_db()
        self.assertTrue(self.original.approved)
        self.assertEqual(self.original.visitor_id, '001')


class ApproveVisitorDefaultTests(KioskRoutingTestCase):
    def test_known_guest_select_defaults_to_unknown(self):
        self.client.force_login(_make_helpdesk_user())
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
        )
        response = self.client.get(reverse("approve_visitor", args=[visitor.pk]))
        content = response.content.decode()
        unknown_idx = content.index('value="False"')
        known_idx = content.index('value="True"')
        self.assertLess(unknown_idx, known_idx, "'Unknown guest' should be the first <option>")
        self.assertIn('value="False" selected', content)


class HostOrderingTests(TestCase):
    def test_hosts_are_returned_alphabetically(self):
        Host.objects.create(host_name="Zenon", phone="123456789")
        Host.objects.create(host_name="Anna", phone="123456789")
        Host.objects.create(host_name="Marek", phone="123456789")
        names = list(Host.objects.values_list("host_name", flat=True))
        self.assertEqual(names, sorted(names))


class VisitorFormHostRequiredTests(TestCase):
    def test_host_is_required(self):
        form = VisitorForm(data={
            "first_name": "Jan", "last_name": "Kowalski", "phone": "123456789",
            "no_company": "on", "visit_purpose_choice": "other", "other_purpose": "x",
        })
        self.assertFalse(form.is_valid())
        self.assertIn("host", form.errors)

    def test_valid_with_host_selected(self):
        host = Host.objects.create(host_name="Anna", phone="123456789")
        form = VisitorForm(data={
            "first_name": "Jan", "last_name": "Kowalski", "phone": "123456789",
            "no_company": "on", "visit_purpose_choice": "other", "other_purpose": "x",
            "host": host.pk,
        })
        self.assertTrue(form.is_valid(), form.errors)


class GuestFormHostComboboxTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.host = Host.objects.create(host_name="Anna Host", phone="123456789")

    def _payload(self, **overrides):
        payload = {
            "first_name": "Jan", "last_name": "Kowalski", "phone": "123456789",
            "no_company": "on", "visit_purpose_choice": "other", "other_purpose": "x",
            "host": str(self.host.pk),
        }
        payload.update(overrides)
        return payload

    def test_missing_host_blocks_submission_with_visible_error(self):
        response = self.client.post(reverse("guest_form", args=["001"]), self._payload(host=""))
        self.assertEqual(response.status_code, 200)
        self.assertIn("host", response.context["form"].errors)
        self.assertNotIn('id="host-error" style="display:none;', response.content.decode())

    def test_valid_host_proceeds_to_next_step(self):
        response = self.client.post(reverse("guest_form", args=["001"]), self._payload())
        self.assertRedirects(response, reverse("safety_pdf_only", args=["001"]))

    def test_hosts_render_sorted_alphabetically_in_combobox(self):
        Host.objects.create(host_name="Zenon Host", phone="123456789")
        response = self.client.get(reverse("guest_form", args=["001"]))
        content = response.content.decode()
        self.assertLess(content.index("Anna Host"), content.index("Zenon Host"))


class ProfileSignatureUploadTests(KioskRoutingTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_root = tempfile.mkdtemp(prefix="recevio-test-media-")
        cls._media_root_override = override_settings(MEDIA_ROOT=cls._media_root)
        cls._media_root_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._media_root_override.disable()
        shutil.rmtree(cls._media_root, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("sigupload", password="pw")
        self.client.force_login(self.user)

    def _png_bytes(self):
        buf = BytesIO()
        Image.new("RGB", (2, 2), color="white").save(buf, format="PNG")
        return buf.getvalue()

    def test_valid_png_is_saved(self):
        upload = SimpleUploadedFile("sig.png", self._png_bytes(), content_type="image/png")
        self.client.post(reverse("profile"), {"signature_submit": "1", "signature": upload})
        profile = AdminProfile.objects.get(user=self.user)
        self.assertTrue(profile.signature)

    def test_non_image_file_is_rejected(self):
        upload = SimpleUploadedFile("sig.heic", b"not a real image, just text bytes", content_type="image/heic")
        self.client.post(reverse("profile"), {"signature_submit": "1", "signature": upload})
        profile = AdminProfile.objects.get(user=self.user)
        self.assertFalse(profile.signature)


class SignatureServingViewTests(KioskRoutingTestCase):
    """Signatures are served straight from the database (see
    Visitor.signed/host_signature and AdminProfile.signature) rather than
    via MEDIA_URL, since the files themselves no longer exist anywhere."""

    def setUp(self):
        super().setUp()
        self.client.force_login(_make_helpdesk_user())

    def test_visitor_signature_image_returns_bytes(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, signed=b"PNGDATA",
        )
        response = self.client.get(reverse("visitor_signature_image", args=[visitor.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"PNGDATA")
        self.assertEqual(response["Content-Type"], "image/png")

    def test_visitor_signature_image_404_when_absent(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
        )
        response = self.client.get(reverse("visitor_signature_image", args=[visitor.pk]))
        self.assertEqual(response.status_code, 404)

    def test_host_signature_image_returns_bytes(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, host_signature=b"HOSTDATA",
        )
        response = self.client.get(reverse("visitor_host_signature_image", args=[visitor.pk]))
        self.assertEqual(response.content, b"HOSTDATA")

    def test_admin_signature_image_uses_recorded_content_type(self):
        admin = User.objects.create_user("sigserveadmin", password="pw")
        profile = AdminProfile.objects.create(
            user=admin, signature=b"JPEGDATA", signature_content_type="image/jpeg"
        )
        response = self.client.get(reverse("admin_signature_image", args=[profile.pk]))
        self.assertEqual(response.content, b"JPEGDATA")
        self.assertEqual(response["Content-Type"], "image/jpeg")

    def test_signature_images_require_login(self):
        self.client.logout()
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False, signed=b"PNGDATA",
        )
        response = self.client.get(reverse("visitor_signature_image", args=[visitor.pk]))
        self.assertNotEqual(response.status_code, 200)


class KioskVirtualKeyboardFixTests(KioskRoutingTestCase):
    """Regression guard for two kiosk bugs reported against the Host search
    combobox: the on-screen keyboard never exposed which input was active
    outside its own script (so per-field filter hooks like guest_form.html's
    host search never ran), and a tap on a keyboard button bubbled up and
    immediately re-closed any dropdown that keystroke had just opened."""

    def test_virtual_keyboard_exposes_active_input_globally(self):
        # base_kiosk.html includes _virtual_keyboard.html on every kiosk page.
        response = self.client.get(reverse('choose_method'))
        self.assertContains(response, 'window.activeInput = input')

    def test_virtual_keyboard_scrolls_active_field_above_itself(self):
        response = self.client.get(reverse('choose_method'))
        self.assertContains(response, 'scrollActiveIntoView')

    def test_host_search_dropdown_ignores_virtual_keyboard_clicks(self):
        response = self.client.get(reverse('guest_form', args=['001']))
        self.assertContains(response, "e.target.closest('#virtual-keyboard')")

    def test_guest_form_has_bottom_padding_for_keyboard_clearance(self):
        response = self.client.get(reverse('guest_form', args=['001']))
        self.assertContains(response, 'padding-bottom: 50vh')

    def test_confirm_guest_search_hooks_virtual_keyboard(self):
        response = self.client.get(reverse('confirm_guest_list'))
        self.assertContains(response, "window.typeKey = function (k)")


class KioskVirtualKeyboardReliabilityTests(KioskRoutingTestCase):
    """Regression guard for the reported "klawiatura się zacina" problem:
    reproduced via Playwright as two concrete bugs — (1) after the idle
    auto-hide timeout (or any other hide path) fired, the input kept DOM
    focus, so re-clicking the SAME field never re-fired 'focus' and the
    keyboard stayed hidden with no visible way to bring it back; (2) the
    keyboard's fixed height:40vh with 80px buttons overflowed past the
    bottom of the viewport on every tested screen size once a 5th row
    (Polish diacritics) was added, making Enter/Space/Backspace unreachable.
    Real interaction (click-to-reopen, overflow measurement, typing
    diacritics) was verified with Playwright against a local dev server;
    these are the server-rendered-content regression guards."""

    def test_polish_diacritics_are_available(self):
        response = self.client.get(reverse('choose_method'))
        self.assertContains(response, 'ąćęłńóśźż')

    def test_alpha_inputs_reopen_keyboard_on_pointerdown_not_just_focus(self):
        # A plain 'focus' listener can't reopen the keyboard for a field that
        # never lost DOM focus (only got visually hidden) — 'pointerdown'
        # fires on every tap regardless of whether focus actually changes.
        response = self.client.get(reverse('choose_method'))
        self.assertContains(response, 'activateAlphaInput(input)')
        self.assertContains(response, 'input.addEventListener("pointerdown", () => activateAlphaInput(input));')

    def test_numeric_inputs_reopen_keyboard_on_pointerdown_not_just_focus(self):
        response = self.client.get(reverse('choose_method'))
        self.assertContains(response, 'activateNumericInput(input)')
        self.assertContains(response, 'input.addEventListener("pointerdown", () => activateNumericInput(input));')

    def test_keyboard_container_no_longer_uses_fixed_overflowing_height(self):
        response = self.client.get(reverse('choose_method'))
        self.assertNotContains(response, 'height: 40vh')
        self.assertContains(response, 'max-height: 50vh')
        self.assertContains(response, 'overflow-y: auto')

    def test_keyboard_defaults_to_uppercase(self):
        # Easier to type a name/ID without reaching for Caps every time;
        # the Caps button still toggles back to lowercase if ever needed.
        response = self.client.get(reverse('choose_method'))
        self.assertContains(response, 'isShift = false, isCaps = true')


class ApproveVisitorAuditNumberDisplayTests(KioskRoutingTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(_make_helpdesk_user())

    def test_shows_audit_number_when_present(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="audit",
            visitor_id="001", production_area=False, audit_number="ABC123",
        )
        response = self.client.get(reverse("approve_visitor", args=[visitor.pk]))
        self.assertContains(response, "Audit Number")
        self.assertContains(response, "ABC123")

    def test_does_not_show_audit_number_row_when_absent(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
        )
        response = self.client.get(reverse("approve_visitor", args=[visitor.pk]))
        self.assertNotContains(response, "Audit Number")


class VisitorFormPurposeRequiredTests(TestCase):
    def setUp(self):
        self.host = Host.objects.create(host_name="Anna", phone="123456789")

    def _payload(self, **overrides):
        payload = {
            "first_name": "Jan", "last_name": "Kowalski", "phone": "123456789",
            "no_company": "on", "visit_purpose_choice": "Job interview",
            "host": self.host.pk,
        }
        payload.update(overrides)
        return payload

    def test_purpose_is_required(self):
        form = VisitorForm(data=self._payload(visit_purpose_choice=""))
        self.assertFalse(form.is_valid())

    def test_placeholder_value_is_rejected(self):
        form = VisitorForm(data=self._payload(visit_purpose_choice="--- Select ---"))
        self.assertFalse(form.is_valid())

    def test_other_purpose_requires_free_text(self):
        form = VisitorForm(data=self._payload(visit_purpose_choice="other", other_purpose=""))
        self.assertFalse(form.is_valid())

    def test_other_purpose_with_text_is_valid(self):
        form = VisitorForm(data=self._payload(visit_purpose_choice="other", other_purpose="x"))
        self.assertTrue(form.is_valid(), form.errors)

    def test_valid_with_known_purpose(self):
        form = VisitorForm(data=self._payload())
        self.assertTrue(form.is_valid(), form.errors)


class GuestFormContinueButtonGatingTests(KioskRoutingTestCase):
    def test_continue_button_starts_disabled(self):
        response = self.client.get(reverse('guest_form', args=['001']))
        self.assertContains(response, 'id="continue-btn"')
        self.assertContains(response, 'disabled')

    def test_update_continue_state_function_present(self):
        response = self.client.get(reverse('guest_form', args=['001']))
        self.assertContains(response, 'function updateContinueState')


class BlankSignatureValidationTests(TestCase):
    def test_empty_bytes_is_blank(self):
        from GuestBook.utils import is_blank_signature
        self.assertTrue(is_blank_signature(b""))

    def test_garbage_bytes_is_blank(self):
        from GuestBook.utils import is_blank_signature
        self.assertTrue(is_blank_signature(b"not a real image"))

    def test_transparent_png_is_blank(self):
        from GuestBook.utils import is_blank_signature
        buffer = BytesIO()
        Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(buffer, format="PNG")
        self.assertTrue(is_blank_signature(buffer.getvalue()))

    def test_png_with_drawn_content_is_not_blank(self):
        from GuestBook.utils import is_blank_signature
        image = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
        image.putpixel((5, 5), (0, 0, 0, 255))
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        self.assertFalse(is_blank_signature(buffer.getvalue()))


class SignatureViewsRejectBlankSignatureTests(KioskRoutingTestCase):
    def _blank_signature_data_url(self):
        import base64
        buffer = BytesIO()
        Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(buffer, format="PNG")
        return f"data:image/png;base64,{base64.b64encode(buffer.getvalue()).decode()}"

    def test_signature_form_rejects_blank_signature(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
        )
        response = self.client.post(
            reverse("signature_form", args=[visitor.visitor_id]),
            {"signature_data": self._blank_signature_data_url()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Please provide your signature")
        visitor.refresh_from_db()
        self.assertFalse(visitor.signed)

    def test_confirm_guest_signature_rejects_blank_signature(self):
        visitor = Visitor.objects.create(
            first_name="Anna", last_name="Nowak", visit_purpose="",
            visitor_id="001", production_area=False, approved=True,
        )
        response = self.client.post(
            reverse("confirm_guest_signature", args=[visitor.pk]),
            {"signature_data": self._blank_signature_data_url()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Please provide your signature")
        visitor.refresh_from_db()
        self.assertFalse(visitor.host_signature)


class SupportCenterReceptionGroupTests(KioskRoutingTestCase):
    """Recevio_SupportCenter_Reception is a narrower grant than full
    Helpdesk/SupportCenter: it may view/add/edit Hosts, Companies and
    Recipients, but not delete them, and has no access to Senders/Users/etc."""

    def setUp(self):
        super().setUp()
        self.reception_group, _ = Group.objects.get_or_create(
            name="Recevio_SupportCenter_Reception"
        )
        self.reception_user = User.objects.create_user("reception1", password="pw")
        self.reception_user.groups.add(self.reception_group)

        self.helpdesk_group, _ = Group.objects.get_or_create(name="Recevio_Helpdesk")
        self.helpdesk_user = User.objects.create_user("helpdesk1", password="pw")
        self.helpdesk_user.groups.add(self.helpdesk_group)

        self.plain_user = User.objects.create_user("plain1", password="pw")

        self.host = Host.objects.create(host_name="Anna Host", phone="123456789")
        self.company = Company.objects.create(company_name="Acme", host_name=self.host)

    def test_reception_group_can_view_and_add_hosts(self):
        self.client.force_login(self.reception_user)
        self.assertEqual(self.client.get(reverse("hosts")).status_code, 200)
        resp = self.client.post(reverse("host_add"), {
            "host_name": "New Host", "phone": "111222333", "email": "",
        })
        self.assertRedirects(resp, reverse("hosts"))
        self.assertTrue(Host.objects.filter(host_name="New Host").exists())

    def test_reception_group_can_edit_hosts(self):
        self.client.force_login(self.reception_user)
        resp = self.client.post(reverse("host_edit", args=[self.host.pk]), {
            "host_name": "Renamed Host", "phone": "123456789", "email": "",
        })
        self.assertRedirects(resp, reverse("hosts"))
        self.host.refresh_from_db()
        self.assertEqual(self.host.host_name, "Renamed Host")

    def test_reception_group_cannot_delete_hosts(self):
        self.client.force_login(self.reception_user)
        self.client.post(reverse("host_delete", args=[self.host.pk]))
        self.assertTrue(Host.objects.filter(pk=self.host.pk).exists())

    def test_reception_group_can_view_and_add_companies(self):
        self.client.force_login(self.reception_user)
        self.assertEqual(self.client.get(reverse("companies")).status_code, 200)
        resp = self.client.post(reverse("company_add"), {
            "company_name": "NewCo", "host_name": str(self.host.pk),
        })
        self.assertRedirects(resp, reverse("companies"))
        self.assertTrue(Company.objects.filter(company_name="NewCo").exists())

    def test_reception_group_cannot_delete_companies(self):
        self.client.force_login(self.reception_user)
        self.client.post(reverse("company_delete", args=[self.company.pk]))
        self.assertTrue(Company.objects.filter(pk=self.company.pk).exists())

    def test_reception_group_can_view_and_add_recipients(self):
        self.client.force_login(self.reception_user)
        self.assertEqual(self.client.get(reverse("helpdesk_recipients")).status_code, 200)
        resp = self.client.post(reverse("helpdesk_recipients"), {
            "name": "New Recipient", "email": "", "phone": "",
        })
        self.assertRedirects(resp, reverse("helpdesk_recipients"))
        self.assertTrue(Recipient.objects.filter(name="New Recipient").exists())

    def test_reception_group_has_no_access_to_senders(self):
        self.client.force_login(self.reception_user)
        resp = self.client.get(reverse("helpdesk_senders"))
        self.assertNotEqual(resp.status_code, 200)

    def test_plain_user_without_group_is_blocked_from_hosts(self):
        self.client.force_login(self.plain_user)
        resp = self.client.get(reverse("hosts"))
        self.assertNotEqual(resp.status_code, 200)

    def test_plain_user_without_group_is_blocked_from_companies(self):
        self.client.force_login(self.plain_user)
        resp = self.client.get(reverse("companies"))
        self.assertNotEqual(resp.status_code, 200)

    def test_plain_user_without_group_is_blocked_from_recipients(self):
        self.client.force_login(self.plain_user)
        resp = self.client.get(reverse("helpdesk_recipients"))
        self.assertNotEqual(resp.status_code, 200)

    def test_full_helpdesk_can_still_delete_hosts_and_companies(self):
        self.client.force_login(self.helpdesk_user)
        self.client.post(reverse("host_delete", args=[self.host.pk]))
        self.assertFalse(Host.objects.filter(pk=self.host.pk).exists())
        self.client.post(reverse("company_delete", args=[self.company.pk]))
        self.assertFalse(Company.objects.filter(pk=self.company.pk).exists())

    def test_reception_group_sees_limited_support_center_menu(self):
        self.client.force_login(self.reception_user)
        response = self.client.get(reverse("hosts"))
        self.assertContains(response, "SupportCenter")
        self.assertContains(response, reverse("companies"))
        self.assertContains(response, reverse("helpdesk_recipients"))
        self.assertNotContains(response, reverse("helpdesk_senders"))
        self.assertNotContains(response, reverse("helpdesk_users"))

    def test_support_center_reception_group_is_assignable_on_users_page(self):
        self.client.force_login(self.helpdesk_user)
        response = self.client.get(reverse("helpdesk_user_edit", args=[self.reception_user.pk]))
        self.assertContains(response, "Recevio_SupportCenter_Reception")


class CompleteScreenLogoTests(KioskRoutingTestCase):
    def test_logo_is_small_and_top_right(self):
        visitor = Visitor.objects.create(
            first_name="Jan", last_name="Kowalski", visit_purpose="",
            visitor_id="001", production_area=False,
        )
        session = self.client.session
        session['registration_mode'] = 'manual'
        session.save()
        response = self.client.get(reverse('finish_registration', args=[visitor.visitor_id]))
        self.assertContains(response, 'max-height: 70px')
        self.assertContains(response, 'right: 1rem')
        self.assertNotContains(response, 'max-height:160px')


class DashboardSearchTests(KioskRoutingTestCase):
    """Regression guard: the dashboard's "q" search crashed with a
    FieldError in production the moment anyone actually typed a query,
    because it tried icontains directly on the factory/host foreign keys
    (instead of a related field on them) and referenced host_name/host_phone
    fields that haven't existed on Visitor since the Host FK was introduced."""

    def setUp(self):
        super().setUp()
        self.client.force_login(_make_helpdesk_user())
        self.host = Host.objects.create(host_name="Jacek Suchocki", phone="123456789")
        self.company = Company.objects.create(company_name="Acme Sp. z o.o.", host_name=self.host)
        self.visitor = Visitor.objects.create(
            first_name="Anna", last_name="Nowak", visit_purpose="audit",
            visitor_id="001", production_area=False, approved=True,
            host=self.host, factory=self.company,
        )
        self.other = Visitor.objects.create(
            first_name="Piotr", last_name="Zawadzki", visit_purpose="",
            visitor_id="002", production_area=False, approved=True,
            company_name_text="Other Co",
        )

    def test_search_does_not_crash(self):
        response = self.client.get(reverse("dashboard"), {"q": "anything"})
        self.assertEqual(response.status_code, 200)

    def test_search_by_company_from_factory(self):
        response = self.client.get(reverse("dashboard"), {"q": "Acme"})
        self.assertContains(response, "Anna")
        self.assertNotContains(response, "Piotr")

    def test_search_by_free_text_company(self):
        response = self.client.get(reverse("dashboard"), {"q": "Other Co"})
        self.assertContains(response, "Piotr")
        self.assertNotContains(response, "Anna")

    def test_search_by_host_name(self):
        response = self.client.get(reverse("dashboard"), {"q": "Suchocki"})
        self.assertContains(response, "Anna")
        self.assertNotContains(response, "Piotr")

    def test_search_by_host_phone(self):
        response = self.client.get(reverse("dashboard"), {"q": "123456789"})
        self.assertContains(response, "Anna")
        self.assertNotContains(response, "Piotr")

    def test_search_by_visitor_id(self):
        response = self.client.get(reverse("dashboard"), {"q": "002"})
        self.assertContains(response, "Piotr")
        self.assertNotContains(response, "Anna")
