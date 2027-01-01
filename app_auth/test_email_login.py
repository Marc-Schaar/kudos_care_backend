"""
Anmelden ohne Strava: E-Mail-Link, Passwort und das Verbinden von Strava mit einem
bestehenden Konto (`app_auth/account.py`, `app_auth/strava_oauth.py`).
"""

import re
import time
from datetime import timedelta
from unittest.mock import Mock, patch
from urllib.parse import unquote
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from app_auth.account import SESSION_EMAIL_LOGIN_AT
from app_auth.models import LoginCode, Profile, StravaConnection
from app_auth.testing import make_profile
from app_maintenance.models import Bike

LINK = "/api/auth/email-link/"
CONFIRM = "/api/auth/email-link/confirm/"
CODE = "/api/auth/email-code/"


def token_from_last_mail() -> str:
    body = mail.outbox[-1].alternatives[0][0]
    match = re.search(r"/login/link\?token=([^\"&\s]+)", body)
    assert match, body
    return unquote(match.group(1))


def code_from_last_mail() -> str:
    match = re.search(r">(\d{3} \d{3})<", mail.outbox[-1].alternatives[0][0])
    assert match, "kein Code in der Mail"
    return match.group(1)


class AccountTestCase(APITestCase):
    def setUp(self):
        cache.clear()  # Drossel-Zähler zwischen den Tests zurücksetzen
        welcome = patch("app_auth.api.account_views.send_welcome_email_task.delay")
        self.welcome = welcome.start()
        self.addCleanup(welcome.stop)

    def request_link(self, email, **extra):
        return self.client.post(LINK, {"email": email, **extra}, format="json")

    def confirm(self, token):
        return self.client.post(CONFIRM, {"token": token}, format="json")

    def verified_account(self, email="rad@example.com"):
        profile = make_profile(email=email, verified_email=email)
        profile.user.last_login = None
        return profile


class RegisterByLinkTests(AccountTestCase):
    def test_new_address_gets_a_link_that_creates_the_account(self):
        res = self.request_link("Neu@Example.com ", weather_consent=True)

        self.assertEqual(res.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(mail.outbox[-1].to, ["neu@example.com"])
        self.assertEqual(mail.outbox[-1].subject, "Konto bei Kudos Care anlegen")
        profile = Profile.objects.get(user__email="neu@example.com")
        self.assertIsNone(profile.verified_email)  # erst nach dem Klick
        self.assertIsNotNone(profile.weather_consent_at)

        res = self.confirm(token_from_last_mail())

        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertTrue(res.data["new_account"])
        self.assertFalse(res.data["has_password"])
        profile.refresh_from_db()
        self.assertEqual(profile.verified_email, "neu@example.com")
        self.welcome.assert_called_once_with(profile.pk)
        me = self.client.get("/api/strava/me/").data
        self.assertTrue(me["email_verified"])
        self.assertFalse(me["strava_connected"])

    def test_requesting_twice_does_not_create_two_accounts(self):
        self.request_link("neu@example.com")
        self.request_link("neu@example.com")

        self.assertEqual(
            Profile.objects.filter(user__email="neu@example.com").count(), 1
        )

    def test_registration_never_takes_a_password(self):
        """Sonst könnte jemand eine fremde Adresse mit seinem Passwort vorab belegen."""
        self.request_link("opfer@example.com", password="angreifer-pw-123")

        user = get_user_model().objects.get(email="opfer@example.com")
        self.assertFalse(user.has_usable_password())

    def test_answer_does_not_reveal_whether_an_account_exists(self):
        self.verified_account("da@example.com")

        known = self.request_link("da@example.com")
        unknown = self.request_link("nicht-da@example.com")

        self.assertEqual(known.status_code, unknown.status_code)
        self.assertEqual(known.data.keys(), unknown.data.keys())
        self.assertEqual(known.data["status"], unknown.data["status"])


class LoginByLinkTests(AccountTestCase):
    def test_existing_account_gets_a_login_link(self):
        profile = self.verified_account()

        self.request_link("RAD@example.com")
        self.assertEqual(mail.outbox[-1].subject, "Dein Anmeldelink für Kudos Care")
        res = self.confirm(token_from_last_mail())

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data["new_account"])
        self.assertEqual(
            get_user_model().objects.filter(email="rad@example.com").count(), 1
        )
        self.assertEqual(int(self.client.session["_auth_user_id"]), profile.user.pk)
        self.welcome.assert_not_called()

    def test_link_works_only_once(self):
        self.verified_account()
        self.request_link("rad@example.com")
        token = token_from_last_mail()

        self.assertEqual(self.confirm(token).status_code, status.HTTP_200_OK)
        self.client.logout()
        res = self.confirm(token)

        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data["code"], "link_invalid")

    def test_login_link_expires_after_fifteen_minutes(self):
        self.verified_account()
        self.request_link("rad@example.com")
        token = token_from_last_mail()

        later = time.time() + 16 * 60
        with patch("django.core.signing.time.time", return_value=later):
            res = self.confirm(token)

        self.assertEqual(res.data["code"], "link_invalid")

    def test_account_link_stays_valid_for_days(self):
        self.request_link("neu@example.com")
        token = token_from_last_mail()

        later = time.time() + 2 * 24 * 60 * 60
        with patch("django.core.signing.time.time", return_value=later):
            res = self.confirm(token)

        self.assertEqual(res.status_code, status.HTTP_200_OK)

    def test_tampered_token_is_rejected(self):
        self.verified_account()
        self.request_link("rad@example.com")

        res = self.confirm(token_from_last_mail()[:-2] + "xx")

        self.assertEqual(res.data["code"], "link_invalid")

    def test_too_many_links_for_one_address_are_dropped_silently(self):
        self.verified_account()
        for _ in range(5):
            res = self.request_link("rad@example.com")
            self.assertEqual(res.status_code, status.HTTP_202_ACCEPTED)

        self.assertEqual(len(mail.outbox), 3)

    @patch("app_auth.api.account_views.send_account_email", return_value=False)
    def test_mail_failure_is_reported(self, _send):
        res = self.request_link("rad@example.com")

        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(res.data["code"], "email_unavailable")


class LoginByCodeTests(AccountTestCase):
    """Der Code aus der Mail meldet das Fenster an, das sie angefordert hat."""

    def enter(self, request_id, code):
        return self.client.post(
            CODE, {"request": request_id, "code": code}, format="json"
        )

    @staticmethod
    def wrong(code: str) -> str:
        return f"{(int(code.replace(' ', '')) + 1) % 10**6:06d}"

    def test_code_logs_in(self):
        self.verified_account()
        request_id = self.request_link("rad@example.com").data["request"]

        res = self.enter(request_id, code_from_last_mail())

        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual(res.data["purpose"], "login")
        self.assertEqual(self.client.get("/api/strava/me/").status_code, 200)

    def test_code_creates_the_account_for_a_new_address(self):
        request_id = self.request_link("neu@example.com").data["request"]

        res = self.enter(request_id, code_from_last_mail())

        self.assertTrue(res.data["new_account"])
        self.assertTrue(
            Profile.objects.filter(verified_email="neu@example.com").exists()
        )
        self.welcome.assert_called_once()

    def test_code_needs_the_request_it_belongs_to(self):
        self.verified_account()
        self.request_link("rad@example.com")

        res = self.enter(str(uuid4()), code_from_last_mail())

        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data["code"], "code_invalid")

    def test_five_attempts_then_even_the_right_code_fails(self):
        self.verified_account()
        request_id = self.request_link("rad@example.com").data["request"]
        code = code_from_last_mail()
        for _ in range(5):
            res = self.enter(request_id, self.wrong(code))
            self.assertEqual(res.data["code"], "code_invalid")

        self.assertEqual(self.enter(request_id, code).data["code"], "code_invalid")

    def test_link_and_code_use_each_other_up(self):
        self.verified_account()
        request_id = self.request_link("rad@example.com").data["request"]
        code, token = code_from_last_mail(), token_from_last_mail()

        self.assertEqual(self.confirm(token).status_code, status.HTTP_200_OK)
        self.assertEqual(self.enter(request_id, code).data["code"], "code_invalid")

    def test_code_expires_after_fifteen_minutes(self):
        self.verified_account()
        request_id = self.request_link("rad@example.com").data["request"]
        LoginCode.objects.update(created_at=timezone.now() - timedelta(minutes=16))

        res = self.enter(request_id, code_from_last_mail())

        self.assertEqual(res.data["code"], "code_invalid")

    def test_database_holds_no_code(self):
        self.verified_account()
        self.request_link("rad@example.com")
        code = code_from_last_mail().replace(" ", "")

        entry = LoginCode.objects.get()

        self.assertNotIn(code, entry.code_hash)
        self.assertEqual(len(entry.code_hash), 64)

    def test_too_many_codes_per_hour_leave_only_the_link(self):
        self.verified_account()
        for _ in range(6):
            cache.clear()  # die Drossel je Adresse greift sonst früher
            self.request_link("rad@example.com")
        cache.clear()
        self.request_link("rad@example.com")

        self.assertNotRegex(mail.outbox[-1].alternatives[0][0], r">\d{3} \d{3}<")
        self.assertEqual(
            self.confirm(token_from_last_mail()).status_code, status.HTTP_200_OK
        )


class PasswordTests(AccountTestCase):
    def login_by_link(self, email="rad@example.com", purpose="login"):
        self.request_link(email, purpose=purpose)
        return self.confirm(token_from_last_mail())

    def test_set_password_after_link_login_then_log_in_with_it(self):
        self.verified_account()
        self.login_by_link()

        res = self.client.post(
            "/api/auth/password/", {"password": "Kette-oelen-2026"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.client.logout()

        res = self.client.post(
            "/api/auth/login/",
            {"email": "Rad@Example.com", "password": "Kette-oelen-2026"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get("/api/strava/me/").status_code, 200)

    def test_wrong_password_and_unknown_address_answer_the_same(self):
        profile = self.verified_account()
        profile.user.set_password("richtig-1234")
        profile.user.save()

        wrong = self.client.post(
            "/api/auth/login/",
            {"email": "rad@example.com", "password": "falsch-1234"},
            format="json",
        )
        unknown = self.client.post(
            "/api/auth/login/",
            {"email": "wer@example.com", "password": "falsch-1234"},
            format="json",
        )

        self.assertEqual(wrong.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(wrong.data, unknown.data)

    def test_unverified_address_cannot_log_in_by_password(self):
        user = get_user_model().objects.create_user(
            username="x", email="offen@example.com", password="geheim-1234"
        )
        make_profile(user=user)

        res = self.client.post(
            "/api/auth/login/",
            {"email": "offen@example.com", "password": "geheim-1234"},
            format="json",
        )

        self.assertEqual(res.data["code"], "invalid_credentials")

    def test_changing_a_password_later_needs_the_current_one(self):
        profile = self.verified_account()
        profile.user.set_password("alt-passwort-1")
        profile.user.save()
        self.client.force_login(profile.user)

        res = self.client.post(
            "/api/auth/password/", {"password": "neu-passwort-2"}, format="json"
        )
        self.assertEqual(res.data["code"], "current_password_wrong")

        res = self.client.post(
            "/api/auth/password/",
            {"password": "neu-passwort-2", "current_password": "alt-passwort-1"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

    def test_forgotten_password_via_reset_link(self):
        profile = self.verified_account()
        profile.user.set_password("vergessen-123")
        profile.user.save()

        res = self.login_by_link(purpose="reset")
        self.assertEqual(res.data["purpose"], "reset")
        self.assertEqual(mail.outbox[-1].subject, "Neues Passwort festlegen")

        res = self.client.post(
            "/api/auth/password/", {"password": "wieder-da-456"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

    def test_link_login_window_closes_after_fifteen_minutes(self):
        profile = self.verified_account()
        profile.user.set_password("alt-passwort-1")
        profile.user.save()
        self.login_by_link()
        session = self.client.session
        session[SESSION_EMAIL_LOGIN_AT] = int(time.time()) - 16 * 60
        session.save()

        res = self.client.post(
            "/api/auth/password/", {"password": "neu-passwort-2"}, format="json"
        )

        self.assertEqual(res.data["code"], "current_password_wrong")

    def test_weak_password_is_rejected(self):
        self.verified_account()
        self.login_by_link()

        res = self.client.post(
            "/api/auth/password/", {"password": "123"}, format="json"
        )

        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data["code"], "weak")

    def test_password_needs_a_verified_address(self):
        profile = make_profile(strava_athlete_id=77)  # Strava-Konto ohne Adresse
        self.client.force_login(profile.user)

        res = self.client.post(
            "/api/auth/password/", {"password": "Kette-oelen-2026"}, format="json"
        )

        self.assertEqual(res.data["code"], "email_not_verified")


class AddressChangeTests(AccountTestCase):
    def test_strava_account_adds_and_confirms_an_address(self):
        profile = make_profile(strava_athlete_id=4711)
        self.client.force_login(profile.user)

        res = self.client.patch(
            "/api/strava/me/", {"email": "strava@example.com"}, format="json"
        )

        self.assertFalse(res.data["email_verified"])
        self.assertEqual(mail.outbox[-1].to, ["strava@example.com"])
        self.assertEqual(mail.outbox[-1].subject, "Adresse bestätigen")

        res = self.confirm(token_from_last_mail())
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data["new_account"])
        self.assertTrue(self.client.get("/api/strava/me/").data["email_verified"])

    def test_address_of_another_account_cannot_be_confirmed(self):
        self.verified_account("belegt@example.com")
        other = make_profile(strava_athlete_id=88)
        self.client.force_login(other.user)
        self.client.patch(
            "/api/strava/me/", {"email": "belegt@example.com"}, format="json"
        )

        res = self.confirm(token_from_last_mail())

        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["code"], "email_in_use")

    def test_resend_verification(self):
        profile = make_profile(strava_athlete_id=99, email="x@example.com")
        self.client.force_login(profile.user)

        res = self.client.post("/api/auth/verify-email/")

        self.assertEqual(res.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(mail.outbox[-1].to, ["x@example.com"])


def _grant_response(athlete_id, bikes=()):
    resp = Mock()
    resp.status_code = 200
    resp.json.return_value = {
        "access_token": "at",
        "refresh_token": "rt",
        "expires_at": 1,
        "athlete": {"id": athlete_id, "bikes": list(bikes)},
    }
    return resp


@patch("app_auth.strava_oauth.requests.post")
class StravaConnectTests(AccountTestCase):
    def setUp(self):
        super().setUp()
        self.profile = self.verified_account()
        self.client.force_login(self.profile.user)

    def connect(self, scope="read,activity:read_all"):
        return self.client.post(
            "/api/strava/connect/", {"code": "c", "scope": scope}, format="json"
        )

    def test_connects_and_links_a_bike_with_the_same_name(self, post):
        mine = Bike.objects.create(athlete=self.profile, name="Gravel")
        post.return_value = _grant_response(
            5150, bikes=[{"id": "b1", "name": "gravel"}, {"id": "b2", "name": "Rolle"}]
        )

        res = self.connect()

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        self.assertEqual(
            StravaConnection.objects.get(profile=self.profile).athlete_id, 5150
        )
        mine.refresh_from_db()
        self.assertEqual(mine.strava_bike_id, "b1")
        self.assertEqual(
            sorted(
                Bike.objects.filter(athlete=self.profile).values_list("name", flat=True)
            ),
            ["Gravel", "Rolle"],
        )

    def test_strava_account_of_someone_else_is_refused(self, post):
        make_profile(strava_athlete_id=5150)
        post.return_value = _grant_response(5150)

        res = self.connect()

        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["code"], "strava_account_in_use")
        self.assertFalse(StravaConnection.objects.filter(profile=self.profile).exists())

    def test_second_strava_account_is_refused(self, post):
        StravaConnection.objects.create(
            profile=self.profile,
            athlete_id=1,
            access_token="a",
            refresh_token="r",
            expires_at=0,
        )
        post.return_value = _grant_response(2)

        res = self.connect()

        self.assertEqual(res.data["code"], "strava_already_connected")

    def test_reconnecting_the_same_account_renews_the_scope(self, post):
        StravaConnection.objects.create(
            profile=self.profile,
            athlete_id=5150,
            access_token="alt",
            refresh_token="r",
            expires_at=0,
        )
        post.return_value = _grant_response(5150)

        res = self.connect(scope="read,activity:read_all,activity:write")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        connection = StravaConnection.objects.get(profile=self.profile)
        self.assertEqual(connection.access_token, "at")
        self.assertTrue(connection.has_scope("activity:write"))

    def test_requires_login(self, post):
        self.client.logout()

        res = self.connect()

        self.assertIn(res.status_code, (401, 403))
        post.assert_not_called()
