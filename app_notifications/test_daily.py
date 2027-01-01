"""Höchstens eine Nachricht am Tag: Anlässe, Wege, Uhrzeit, Fahrtipp."""

from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core import mail
from django.test import SimpleTestCase, TestCase

from app_auth.models import Profile
from app_auth.testing import make_profile
from app_dashboard.api.ride_window import Habit, RideWindow, build_days, outlook
from app_dashboard.models import Ride
from app_dashboard.test_ride_window import MONDAY, forecast, put
from app_maintenance.models import Bike, BikeType, MaintenanceInterval
from app_notifications.daily import (
    after_ride_notice,
    is_morning,
    morning_notice,
    run_morning,
)
from app_notifications.models import NoticeState
from app_notifications.ride_tip import headline, is_worth_it, sentences
from app_notifications.test_web_push import CHROME, DEVICE_AUTH, DEVICE_KEY
from app_notifications.testing import at_nine, next_morning
from core.region import reader

PUSH = "app_notifications.daily.send_push"
WINDOW = "app_notifications.ride_tip.ride_window"


def good_day(rides=(3, 6, 9), day=None, payload=None, hour=9) -> RideWindow:
    """Gutes Wetter; `rides`: vor wie vielen Tagen zuletzt gefahren wurde."""
    day = day or date.today()
    starts = [
        (datetime(day.year, day.month, day.day, 17) - timedelta(days=ago), 5400)
        for ago in rides
    ]
    found = outlook(
        build_days(payload or forecast(start=day)),
        Habit(),
        datetime(day.year, day.month, day.day, hour),
    )
    return RideWindow("ok", found, starts)


class NoticeCase(TestCase):
    def setUp(self):
        self.profile = make_profile(email="rad@example.org")
        self.bike = Bike.objects.create(
            athlete=self.profile, name="Renner", bike_type=BikeType.ROAD
        )

    def add_device(self):
        self.profile.push_subscriptions.create(
            endpoint=CHROME, p256dh=DEVICE_KEY, auth=DEVICE_AUTH
        )

    def make_due(self, label="Kette ölen", bike=None):
        return MaintenanceInterval.objects.create(
            bike=bike or self.bike,
            label=label,
            interval_days=30,
            last_done_at=date.today() - timedelta(days=60),
        )


class OnePerDayTests(NoticeCase):
    def test_second_reason_waits_for_the_next_morning(self):
        self.make_due()
        run_morning(at_nine())
        later = self.make_due("Bremsflüssigkeit")

        self.assertFalse(after_ride_notice(self.bike, at_nine()))
        self.assertEqual(len(mail.outbox), 1)
        later.refresh_from_db()
        self.assertEqual(later.last_warn_notified_status, "")

        next_morning()
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Bremsflüssigkeit", mail.outbox[1].subject)

    def test_after_ride_counts_for_the_day(self):
        self.make_due()
        self.assertTrue(after_ride_notice(self.bike, at_nine()))
        self.make_due("Bremsflüssigkeit")
        self.assertEqual(run_morning(at_nine()), 0)

    def test_device_instead_of_mail(self):
        self.add_device()
        self.make_due()
        with patch(PUSH, return_value=True) as push:
            next_morning()
        self.assertEqual(len(mail.outbox), 0)
        message = push.call_args.args[1]
        self.assertEqual(message.title, "Kette ölen: 30 Tage drüber")
        self.assertEqual(message.body, "Renner.")
        self.assertEqual(
            message.path, f"/app/maintenance/bikes/{self.bike.pk}/werkstatt"
        )

    def test_mail_when_no_device_takes_it(self):
        self.add_device()
        self.make_due()
        with patch(PUSH, return_value=False):
            next_morning()
        self.assertEqual(len(mail.outbox), 1)

    def test_device_works_without_mail(self):
        Profile.objects.update(email_notifications_enabled=False)
        self.add_device()
        self.make_due()
        with patch(PUSH, return_value=True) as push:
            next_morning()
        push.assert_called_once()

    def test_failed_delivery_is_tried_again(self):
        interval = self.make_due()
        with patch("app_notifications.daily.send_templated_email", return_value=False):
            next_morning()
        interval.refresh_from_db()
        self.assertEqual(interval.last_warn_notified_status, "")
        self.assertIsNone(NoticeState.objects.get().sent_on)

    def test_error_with_one_profile_does_not_stop_the_others(self):
        self.make_due()
        other = make_profile(email="zwei@example.org")
        bike = Bike.objects.create(
            athlete=other, name="Stadtrad", bike_type=BikeType.ROAD
        )
        self.make_due(bike=bike)

        def explode(profile, now):
            if profile == self.profile:
                raise RuntimeError
            return morning_notice(profile, now)

        with patch("app_notifications.daily.morning_notice", side_effect=explode):
            self.assertEqual(run_morning(at_nine()), 1)

    def test_no_phone_rings_at_night(self):
        self.add_device()
        self.make_due()
        night = at_nine().replace(hour=23)
        with patch(PUSH, return_value=True) as push:
            self.assertFalse(after_ride_notice(self.bike, night))
        push.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)


class MorningTests(NoticeCase):
    def test_morning_is_where_the_rider_is(self):
        self.make_due()
        Profile.objects.update(timezone="America/Denver")
        self.assertEqual(run_morning(at_nine()), 0)
        denver = datetime.combine(
            at_nine().date(), at_nine().time(), ZoneInfo("America/Denver")
        )
        self.assertEqual(run_morning(denver), 1)

    def test_weekend_starts_later(self):
        saturday = datetime(2026, 6, 20, 7, 5)
        self.assertFalse(is_morning(saturday))
        self.assertTrue(is_morning(saturday + timedelta(hours=1)))
        self.assertTrue(is_morning(saturday - timedelta(days=1)))

    def test_quiet_morning_is_looked_at_once(self):
        with patch(
            "app_notifications.daily.morning_notice", return_value=False
        ) as look:
            run_morning(at_nine())
            run_morning(at_nine())
        look.assert_called_once()

    def test_unknown_timezone_falls_back(self):
        self.make_due()
        Profile.objects.update(timezone="Mars/Olympus")
        self.assertEqual(run_morning(at_nine()), 1)

    def test_settings_accept_only_real_timezones(self):
        self.client.force_login(self.profile.user)
        url = "/api/strava/me/"
        body = {"timezone": "America/Denver", "ride_tips_enabled": False}
        res = self.client.patch(url, body, content_type="application/json")
        self.assertEqual(res.json()["timezone"], "America/Denver")
        self.assertFalse(res.json()["ride_tips_enabled"])
        res = self.client.patch(
            url, {"timezone": "Mars"}, content_type="application/json"
        )
        self.assertEqual(res.status_code, 400)


class RideTipNoticeTests(NoticeCase):
    def setUp(self):
        super().setUp()
        self.add_device()
        Ride.objects.create(
            athlete=self.profile,
            bike=self.bike,
            name="Runde",
            distance=30000,
            start_date=datetime.now(dt_timezone.utc) - timedelta(days=3),
        )

    def test_good_day_is_worth_a_message(self):
        with patch(WINDOW, return_value=good_day()), patch(PUSH) as push:
            self.assertEqual(next_morning(), 1)
        message = push.call_args.args[1]
        self.assertEqual(message.title, "Gutes Radwetter von 9 bis 22 Uhr")
        self.assertEqual(message.body, "Trocken, 18 °C. Am Rad ist nichts überfällig.")
        self.assertEqual(NoticeState.objects.get().ride_tip_on, at_nine().date())

    def test_due_part_and_good_day_are_one_message(self):
        self.make_due()
        with patch(WINDOW, return_value=good_day()), patch(PUSH) as push:
            next_morning()
        push.assert_called_once()
        message = push.call_args.args[1]
        self.assertEqual(message.title, "Kette ölen: 30 Tage drüber")
        self.assertEqual(message.body, "Renner. Gutes Radwetter von 9 bis 22 Uhr.")

    def test_ride_tip_never_becomes_a_mail(self):
        with patch(WINDOW, return_value=good_day()), patch(PUSH, return_value=False):
            self.assertEqual(next_morning(), 0)
        self.assertEqual(len(mail.outbox), 0)
        self.assertIsNone(NoticeState.objects.get().ride_tip_on)

    def test_can_be_switched_off(self):
        Profile.objects.update(ride_tips_enabled=False)
        with patch(WINDOW) as window, patch(PUSH) as push:
            next_morning()
        window.assert_not_called()
        push.assert_not_called()


class WorthItTests(SimpleTestCase):
    def test_only_when_the_own_rhythm_says_so(self):
        self.assertTrue(is_worth_it(good_day(rides=(3, 6, 9)), None))
        self.assertFalse(is_worth_it(good_day(rides=(1, 8, 15)), None))

    def test_last_good_day_beats_the_rhythm(self):
        payload = forecast()
        for ahead in (1, 2, 3):
            day = MONDAY + timedelta(days=ahead)
            put(payload, day, range(0, 23), precipitation=2.0)
        found = good_day(rides=(1, 8, 15), day=MONDAY, payload=payload)
        self.assertTrue(is_worth_it(found, None))
        self.assertIn("Die Tage danach werden schlechter.", sentences(found.outlook))

    def test_bad_weather_is_no_news(self):
        payload = put(forecast(), MONDAY, range(0, 23), precipitation=2.0)
        self.assertFalse(is_worth_it(good_day(day=MONDAY, payload=payload), None))

    def test_silence_for_beginners_and_during_a_break(self):
        self.assertFalse(is_worth_it(good_day(rides=(3, 6)), None))
        self.assertFalse(is_worth_it(good_day(rides=(40, 43, 46)), None))

    def test_unanswered_tip_buys_some_days_of_quiet(self):
        today = date.today()
        found = good_day(rides=(5, 8, 11))
        self.assertFalse(is_worth_it(found, today - timedelta(days=2)))
        self.assertTrue(is_worth_it(found, today - timedelta(days=3)))
        # Auf den Hinweis folgte eine Fahrt.
        self.assertTrue(is_worth_it(found, today - timedelta(days=6)))


class WordingTests(TestCase):
    def texts(self, language, units):
        payload = forecast()
        payload["hourly"]["wind_speed_10m"] = [18.0] * len(payload["hourly"]["time"])
        found = good_day(day=MONDAY, payload=payload).outlook
        with reader(Profile(language=language, units=units)):
            return headline(found), " ".join(sentences(found))

    def test_three_languages(self):
        self.assertEqual(
            self.texts("de", "metric"),
            (
                "Gutes Radwetter von 9 bis 22 Uhr",
                "Trocken, 18 °C. Fahr zuerst nach Westen, dann schiebt dich der Wind "
                "nach Hause.",
            ),
        )
        self.assertEqual(
            self.texts("en", "us"),
            (
                "Good riding weather from 9\u00a0AM to 10\u00a0PM",
                "Dry, 64 °F. Head west first and the wind will push you home.",
            ),
        )
        self.assertEqual(
            self.texts("it", "metric"),
            (
                "Tempo ideale per la bici dalle 9 alle 22",
                "Asciutto, 18 °C. Parti verso ovest: al ritorno il vento ti spinge.",
            ),
        )
