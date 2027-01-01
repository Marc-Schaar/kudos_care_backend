"""Sprache und Einheiten: was das Gerät schickt, was im Konto steht, was davon ankommt."""

from django.core import mail
from django.utils import translation
from rest_framework import status

from app_auth.models import Profile
from app_auth.test_email_login import LINK, AccountTestCase
from app_auth.testing import login, make_profile
from app_notifications.tasks import send_welcome_email_task
from core.region import Units

ME = "/api/strava/me/"


class LanguageOfRequestTests(AccountTestCase):
    def setUp(self) -> None:
        super().setUp()
        # `LocaleMiddleware` stellt die Sprache um, aber nicht zurück.
        self.addCleanup(translation.deactivate)

    def wrong_password(self, language: str | None) -> str:
        headers = {"Accept-Language": language} if language else {}
        res = self.client.post(
            "/api/auth/login/",
            {"email": "rad@example.com", "password": "falsch"},
            format="json",
            headers=headers,
        )
        return str(res.data["error"])

    def test_answers_follow_the_header(self) -> None:
        self.assertEqual(
            self.wrong_password("en"), "The address or password is not correct."
        )
        self.assertEqual(
            self.wrong_password("it"), "Indirizzo o password non corretti."
        )

    def test_german_without_a_header_or_for_an_unknown_language(self) -> None:
        german = "Adresse oder Passwort stimmen nicht."
        self.assertEqual(self.wrong_password(None), german)
        self.assertEqual(self.wrong_password("fr"), german)

    def test_sign_up_mail_and_account_speak_the_language_of_the_device(self) -> None:
        res = self.client.post(
            LINK,
            {"email": "rider@example.com"},
            format="json",
            headers={"Accept-Language": "it"},
        )

        self.assertEqual(res.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(mail.outbox[-1].subject, "Crea il tuo account Kudos Care")
        self.assertIn('<html lang="it">', mail.outbox[-1].alternatives[0][0])
        profile = Profile.objects.get(user__email="rider@example.com")
        self.assertEqual(profile.language, "it")


class LanguageOfAccountTests(AccountTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.profile = make_profile(email="rider@example.com")
        login(self.client, self.profile)

    def test_starts_german_and_metric(self) -> None:
        me = self.client.get(ME).data
        self.assertEqual((me["language"], me["units"]), ("de", "metric"))

    def test_app_reports_language_and_units(self) -> None:
        res = self.client.patch(ME, {"language": "en", "units": "us"}, format="json")

        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual((res.data["language"], res.data["units"]), ("en", "us"))
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.units, Units.US)

    def test_unknown_values_are_refused(self) -> None:
        for body in ({"language": "fr"}, {"units": "parsec"}):
            res = self.client.patch(ME, body, format="json")
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, body)

    def test_mails_without_a_request_use_the_account(self) -> None:
        self.client.patch(ME, {"language": "en"}, format="json")
        send_welcome_email_task(self.profile.pk)
        self.assertEqual(mail.outbox[-1].subject, "Welcome to Kudos Care")
