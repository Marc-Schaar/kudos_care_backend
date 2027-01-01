"""Wann die Startseite nach dem Wetter fragt (`app_auth/weather_prompt.py`)."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from app_auth.testing import make_profile


class WeatherPromptTests(APITestCase):
    def setUp(self) -> None:
        user = get_user_model().objects.create_user(username="ask", password="pw")
        self.profile = make_profile(user=user)
        self.client.force_login(user)

    def _asks(self) -> bool:
        return self.client.get("/api/strava/me/").data["ask_for_weather"]

    def _patch(self, **body) -> None:
        res = self.client.patch("/api/strava/me/", body, format="json")
        self.assertEqual(res.status_code, 200, res.data)

    def _days_pass(self, days: int) -> None:
        self.profile.refresh_from_db()
        self.profile.weather_prompt_declined_at = timezone.now() - timedelta(days=days)
        self.profile.save(update_fields=["weather_prompt_declined_at"])

    def test_not_now_is_asked_once_more_after_thirty_days(self) -> None:
        self.assertTrue(self._asks())
        self._patch(weather_prompt_declined=True)
        self.assertFalse(self._asks())
        self._days_pass(29)
        self.assertFalse(self._asks())
        self._days_pass(31)
        self.assertTrue(self._asks())
        self._patch(weather_prompt_declined=True)
        self._days_pass(400)
        self.assertFalse(self._asks())

    def test_declining_on_two_devices_counts_once(self) -> None:
        self._patch(weather_prompt_declined=True)
        self._patch(weather_prompt_declined=True)
        self._days_pass(31)
        self.assertTrue(self._asks())

    @patch("app_auth.api.views.start_weather_backfill")
    def test_never_asks_after_consent_or_withdrawal(self, _start) -> None:
        self._patch(weather_consent=True)
        self.assertFalse(self._asks())
        self._patch(weather_consent=False)
        self.assertFalse(self._asks())
