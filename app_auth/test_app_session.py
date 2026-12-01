"""
Anmeldung der Store-App über den Session-Header (`app_auth/app_session.py`).

Kernfälle: die App bekommt ihren Schlüssel im Header statt als Cookie, braucht kein CSRF,
wird ihn beim Abmelden los — und der Browser-Weg bleibt beim Cookie samt CSRF-Schutz.
"""

from rest_framework.test import APIClient, APITestCase

from app_auth.app_session import SESSION_HEADER
from app_auth.testing import make_profile

APP = {"HTTP_X_KUDOS_CLIENT": "app"}
ADDRESS = "app@example.org"
PASSWORD = "ein-langes-Passwort-42"


class AppSessionTests(APITestCase):
    def setUp(self):
        self.profile = make_profile(email=ADDRESS, verified_email=ADDRESS)
        self.profile.user.set_password(PASSWORD)
        self.profile.user.save()
        # Mit CSRF-Prüfung wie im echten Betrieb.
        self.client = APIClient(enforce_csrf_checks=True)

    def login(self) -> str:
        response = self.client.post(
            "/api/auth/login/",
            {"email": ADDRESS, "password": PASSWORD},
            format="json",
            **APP,
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response[SESSION_HEADER]

    def app(self, key: str) -> dict:
        return {**APP, "HTTP_X_KUDOS_SESSION": key}

    def test_login_returns_the_key_in_the_header_not_as_cookie(self):
        key = self.login()

        self.assertTrue(key)
        self.assertNotIn("sessionid", self.client.cookies)

    def test_the_key_authenticates_and_needs_no_csrf(self):
        key = self.login()
        fresh = APIClient(enforce_csrf_checks=True)

        me = fresh.get("/api/strava/me/", **self.app(key))
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data["login_email"], ADDRESS)

        patch = fresh.patch(
            "/api/strava/me/",
            {"email_notifications_enabled": False},
            format="json",
            **self.app(key),
        )
        self.assertEqual(patch.status_code, 200, patch.data)

    def test_logout_ends_the_session(self):
        key = self.login()
        fresh = APIClient(enforce_csrf_checks=True)

        out = fresh.post("/api/strava/logout/", **self.app(key))
        self.assertEqual(out[SESSION_HEADER], "")
        self.assertEqual(fresh.get("/api/strava/me/", **self.app(key)).status_code, 401)

    def test_unknown_key_is_simply_logged_out(self):
        response = APIClient().get("/api/strava/me/", **self.app("ausgedacht"))
        self.assertEqual(response.status_code, 401)

    def test_browser_session_still_needs_csrf(self):
        self.client.post(
            "/api/auth/login/", {"email": ADDRESS, "password": PASSWORD}, format="json"
        )
        self.assertIn("sessionid", self.client.cookies)

        patch = self.client.patch(
            "/api/strava/me/", {"email_notifications_enabled": False}, format="json"
        )
        self.assertEqual(patch.status_code, 403)

    def test_a_browser_cookie_is_ignored_in_app_mode(self):
        """Wer den App-Header schickt, wird nur über den Header-Schlüssel angemeldet."""
        self.client.post(
            "/api/auth/login/", {"email": ADDRESS, "password": PASSWORD}, format="json"
        )
        response = self.client.get("/api/strava/me/", **APP)
        self.assertEqual(response.status_code, 401)
