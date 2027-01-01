import itertools
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.template.loader import render_to_string
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from app_auth.testing import make_profile
from app_dashboard.api.services import predict_next_ride_date, predict_next_ride_km
from app_dashboard.models import Ride
from app_maintenance.api import lifecycle
from app_maintenance.models import (
    Bike,
    BikeType,
    Component,
    ComponentCategory,
    ComponentSlot,
    ComponentTemplate,
    MaintenanceInterval,
)
from app_notifications.services import html_to_plaintext, send_templated_email
from app_notifications.tasks import (
    check_bike_unsafe_predictions,
    check_component_warnings,
    check_component_warnings_for_bike,
    send_welcome_email_task,
)


def _make_profile(user, strava_athlete_id=80001, email_enabled=True):
    return make_profile(
        user=user,
        strava_athlete_id=strava_athlete_id,
        access_token="token",
        refresh_token="refresh",
        expires_at=0,
        email_notifications_enabled=email_enabled,
    )


class SendTemplatedEmailTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="mail-athlete", password="pw", email="athlete@example.com"
        )
        self.profile = _make_profile(self.user)

    def test_sends_email_when_enabled_and_address_present(self):
        sent = send_templated_email(
            self.profile,
            subject="Test-Betreff",
            template_name="emails/welcome.html",
            context={},
        )
        self.assertTrue(sent)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["athlete@example.com"])
        self.assertEqual(mail.outbox[0].subject, "Test-Betreff")
        self.assertEqual(mail.outbox[0].alternatives[0][1], "text/html")

    def test_skips_when_notifications_disabled(self):
        self.profile.email_notifications_enabled = False
        self.profile.save(update_fields=["email_notifications_enabled"])

        sent = send_templated_email(
            self.profile,
            subject="Test",
            template_name="emails/welcome.html",
            context={},
        )

        self.assertFalse(sent)
        self.assertEqual(len(mail.outbox), 0)

    def test_skips_when_no_email_address(self):
        self.user.email = ""
        self.user.save(update_fields=["email"])

        sent = send_templated_email(
            self.profile,
            subject="Test",
            template_name="emails/welcome.html",
            context={},
        )

        self.assertFalse(sent)
        self.assertEqual(len(mail.outbox), 0)


class PredictNextRideDateTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="predict-athlete", password="pw"
        )
        self.profile = _make_profile(self.user, strava_athlete_id=80002)
        self.bike = Bike.objects.create(
            athlete=self.profile,
            strava_bike_id="pb1",
            name="Vorhersagerad",
            bike_type=BikeType.ROAD,
        )
        self._ride_id_counter = itertools.count(90000)

    def _create_rides(self, gap_days, count, last_ride_days_ago):
        now = timezone.now()
        for i in range(count):
            Ride.objects.create(
                strava_id=next(self._ride_id_counter),
                name=f"Fahrt {i}",
                distance=20000,
                start_date=now - timedelta(days=last_ride_days_ago + i * gap_days),
                athlete=self.profile,
                bike=self.bike,
            )

    def test_returns_none_with_insufficient_history(self):
        self._create_rides(gap_days=7, count=2, last_ride_days_ago=6)
        self.assertIsNone(predict_next_ride_date(self.bike))

    def test_predicts_median_gap_from_last_ride(self):
        self._create_rides(gap_days=7, count=5, last_ride_days_ago=6)
        predicted = predict_next_ride_date(self.bike)
        self.assertEqual(predicted, date.today() + timedelta(days=1))

    def test_clamps_to_today_when_overdue(self):
        self._create_rides(gap_days=7, count=5, last_ride_days_ago=30)
        predicted = predict_next_ride_date(self.bike)
        self.assertEqual(predicted, date.today())

    def test_predicts_median_distance_in_km(self):
        self._create_rides(gap_days=7, count=5, last_ride_days_ago=6)
        # Eine Tagestour darf den Median nicht verschieben.
        Ride.objects.create(
            strava_id=next(self._ride_id_counter),
            name="Tagestour",
            distance=180000,
            start_date=timezone.now() - timedelta(days=1),
            athlete=self.profile,
            bike=self.bike,
        )
        self.assertEqual(predict_next_ride_km(self.bike), 20.0)

    def test_distance_none_with_insufficient_history(self):
        self._create_rides(gap_days=7, count=2, last_ride_days_ago=6)
        self.assertIsNone(predict_next_ride_km(self.bike))


class ComponentWarningDigestTestsBase(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="warn-athlete", password="pw", email="warn@example.com"
        )
        self.profile = _make_profile(self.user, strava_athlete_id=80003)
        self._ride_id_counter = itertools.count(91000)

    def _add_ride_history(self, bike, gap_days=7, count=5, last_ride_days_ago=6):
        now = timezone.now()
        for i in range(count):
            Ride.objects.create(
                strava_id=next(self._ride_id_counter),
                name="Fahrt",
                distance=20000,
                start_date=now - timedelta(days=last_ride_days_ago + i * gap_days),
                athlete=self.profile,
                bike=bike,
            )

    def _make_bike(self, strava_bike_id):
        return Bike.objects.create(
            athlete=self.profile,
            strava_bike_id=strava_bike_id,
            name=f"Bike {strava_bike_id}",
            bike_type=BikeType.ROAD,
        )

    def _make_overdue_component(
        self, bike, warn_days=10, installed_days_ago=100, name="Kette", warn_km=None
    ):
        template = ComponentTemplate.objects.create(
            name=name,
            category=ComponentCategory.DRIVETRAIN,
            warn_days=warn_days,
            warn_km=warn_km,
        )
        slot = ComponentSlot.objects.create(bike=bike, template=template)
        component = Component.objects.create(
            slot=slot,
            brand="Test",
            installed_at=date.today() - timedelta(days=installed_days_ago),
        )
        return slot, component


class CheckComponentWarningsTests(ComponentWarningDigestTestsBase):
    def test_sends_digest_for_new_warning_and_sets_dedupe(self):
        bike = self._make_bike("cw1")
        _, component = self._make_overdue_component(bike)

        check_component_warnings()

        self.assertEqual(len(mail.outbox), 1)
        component.refresh_from_db()
        self.assertEqual(component.last_warn_notified_status, "critical")

    def test_mail_uses_language_and_units_of_the_account(self):
        self.profile.language = "en"
        self.profile.units = "us"
        self.profile.save(update_fields=["language", "units"])
        bike = self._make_bike("cwen")
        self._add_ride_history(bike, count=5, last_ride_days_ago=1)
        # 29 Tage mit fünf Fahrten zu je 20 km, erlaubt sind 50 km (31 mi).
        self._make_overdue_component(bike, warn_days=None, warn_km=50)

        check_component_warnings()

        message = mail.outbox[0]
        self.assertEqual(message.subject, "Chain: 31 mi over")
        self.assertIn("1 part overdue", message.body)
        self.assertIn("62 of 31 mi", message.body)
        self.assertNotRegex(message.body, r"\d km|überfällig|drüber")

    def test_second_run_does_not_resend_for_unchanged_status(self):
        bike = self._make_bike("cw2")
        self._make_overdue_component(bike)

        check_component_warnings()
        self.assertEqual(len(mail.outbox), 1)

        check_component_warnings()
        self.assertEqual(len(mail.outbox), 1)

    def test_escalation_resends_even_if_previously_notified(self):
        bike = self._make_bike("cw3")
        _, component = self._make_overdue_component(
            bike, warn_days=10, installed_days_ago=100
        )
        component.last_warn_notified_status = "warn"
        component.save(update_fields=["last_warn_notified_status"])

        check_component_warnings()

        self.assertEqual(len(mail.outbox), 1)

    def test_bundles_multiple_components_into_one_email(self):
        bike1 = self._make_bike("cw4a")
        bike2 = self._make_bike("cw4b")
        self._make_overdue_component(bike1, name="Kette")
        self._make_overdue_component(bike2, name="Bremsbeläge")

        check_component_warnings()

        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].alternatives[0][0]
        self.assertIn("Kette", body)
        self.assertIn("Bremsbeläge", body)

    def test_skips_profile_without_email(self):
        self.user.email = ""
        self.user.save(update_fields=["email"])
        bike = self._make_bike("cw5")
        self._make_overdue_component(bike)

        check_component_warnings()

        self.assertEqual(len(mail.outbox), 0)


class CheckComponentWarningsForBikeTests(ComponentWarningDigestTestsBase):
    def test_sends_immediate_email_and_shares_dedupe_with_daily_task(self):
        bike = self._make_bike("cwb1")
        _, component = self._make_overdue_component(bike)

        check_component_warnings_for_bike(bike.id)

        self.assertEqual(len(mail.outbox), 1)
        component.refresh_from_db()
        self.assertEqual(component.last_warn_notified_status, "critical")

        # Der taegliche Voll-Scan darf denselben, bereits gemeldeten Status nicht
        # erneut versenden — gemeinsamer Dedupe via last_warn_notified_status.
        check_component_warnings()
        self.assertEqual(len(mail.outbox), 1)

    def test_only_reports_the_given_bike(self):
        bike1 = self._make_bike("cwb2a")
        bike2 = self._make_bike("cwb2b")
        self._make_overdue_component(bike1, name="Kette")
        _, comp2 = self._make_overdue_component(bike2, name="Bremsbeläge")

        check_component_warnings_for_bike(bike1.id)

        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].alternatives[0][0]
        self.assertIn("Kette", body)
        self.assertNotIn("Bremsbeläge", body)

        comp2.refresh_from_db()
        self.assertEqual(comp2.last_warn_notified_status, "")


class CheckBikeUnsafePredictionsTests(ComponentWarningDigestTestsBase):
    def test_sends_when_projected_critical_but_not_today(self):
        bike = self._make_bike("up1")
        self._add_ride_history(bike)  # predicted date = heute + 1
        # warn_days=6, installiert vor 5 Tagen -> heute ratio 5/6 (warn), am
        # vorhergesagten Tag (heute+1) ratio 6/6=1.0 (critical).
        self._make_overdue_component(bike, warn_days=6, installed_days_ago=5)

        check_bike_unsafe_predictions()

        self.assertEqual(len(mail.outbox), 1)
        bike.refresh_from_db()
        self.assertEqual(
            bike.predicted_unsafe_notified_for_date, date.today() + timedelta(days=1)
        )

    def test_skips_when_already_critical_today(self):
        bike = self._make_bike("up2")
        self._add_ride_history(bike)
        self._make_overdue_component(bike, warn_days=6, installed_days_ago=100)

        check_bike_unsafe_predictions()

        self.assertEqual(len(mail.outbox), 0)

    def test_does_not_resend_for_same_predicted_date(self):
        bike = self._make_bike("up3")
        self._add_ride_history(bike)
        self._make_overdue_component(bike, warn_days=6, installed_days_ago=5)

        check_bike_unsafe_predictions()
        self.assertEqual(len(mail.outbox), 1)

        check_bike_unsafe_predictions()
        self.assertEqual(len(mail.outbox), 1)

    def test_sends_when_next_ride_km_crosses_the_limit(self):
        """
        Der eigentliche Fall: ein km-begrenztes Teil kurz vor der Grenze. Vorher
        projizierte die Vorhersage nur Tage und meldete so etwas nie.
        """
        bike = self._make_bike("up5")
        self._add_ride_history(bike)  # 5 x 20 km = 100 km, naechste Fahrt ~20 km
        self._make_overdue_component(
            bike, warn_days=None, installed_days_ago=100, warn_km=110
        )

        check_bike_unsafe_predictions()

        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertIn("~20 km", body)
        self.assertIn("120 von 110 km", body)

    def test_no_mail_when_next_ride_stays_below_limit(self):
        bike = self._make_bike("up6")
        self._add_ride_history(bike)  # 100 km + ~20 km = 120 km < 200 km * 1.0
        self._make_overdue_component(
            bike, warn_days=None, installed_days_ago=100, warn_km=200
        )

        check_bike_unsafe_predictions()

        self.assertEqual(len(mail.outbox), 0)

    def test_skips_bikes_without_enough_ride_history(self):
        bike = self._make_bike("up4")
        self._make_overdue_component(bike, warn_days=6, installed_days_ago=5)

        check_bike_unsafe_predictions()

        self.assertEqual(len(mail.outbox), 0)


class IntervalNotificationTests(ComponentWarningDigestTestsBase):
    """
    Pflege-Intervalle („Kette ölen“, „Bremsflüssigkeit“) gehören in dieselben Mails wie
    Teile. Bis Dezember 2026 prüften beide Mails nur montierte Teile, ein überfälliges
    Intervall löste nie eine Mail aus.
    """

    def _make_interval(self, bike, done_days_ago, interval_days=30, label="Kette ölen"):
        return MaintenanceInterval.objects.create(
            bike=bike,
            label=label,
            interval_days=interval_days,
            last_done_at=date.today() - timedelta(days=done_days_ago),
        )

    def test_overdue_interval_triggers_warning_mail(self):
        bike = self._make_bike("iv1")
        interval = self._make_interval(bike, done_days_ago=60)

        check_component_warnings()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Kette ölen", mail.outbox[0].subject)
        self.assertIn("60 von 30 Tagen", mail.outbox[0].body)
        interval.refresh_from_db()
        self.assertEqual(interval.last_warn_notified_status, "critical")

        check_component_warnings()
        self.assertEqual(len(mail.outbox), 1)  # Dedupe wie bei Teilen

    def test_done_resets_dedupe_for_the_next_cycle(self):
        bike = self._make_bike("iv2")
        interval = self._make_interval(bike, done_days_ago=60)
        check_component_warnings()

        lifecycle.log_interval_done(interval)

        interval.refresh_from_db()
        self.assertEqual(interval.last_warn_notified_status, "")

    def test_interval_without_due_date_stays_quiet(self):
        """Nie erledigt und ohne km-Grenze: kein Stand, also keine Mail (Status unknown)."""
        bike = self._make_bike("iv3")
        MaintenanceInterval.objects.create(
            bike=bike, label="Bremsflüssigkeit", interval_days=730
        )

        check_component_warnings()

        self.assertEqual(len(mail.outbox), 0)

    def test_prediction_includes_interval_becoming_due(self):
        bike = self._make_bike("iv4")
        self._add_ride_history(bike)  # nächste Fahrt morgen
        # Heute 29/30 (warn), morgen 30/30 (critical).
        self._make_interval(bike, done_days_ago=29)

        check_bike_unsafe_predictions()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Kette ölen", mail.outbox[0].body)

    def test_one_critical_part_does_not_silence_the_bike(self):
        """
        Früher fiel das ganze Rad aus der Vorhersage, sobald ein Teil schon kritisch war.
        Ein liegengelassenes Teil schaltete sie so dauerhaft ab.
        """
        bike = self._make_bike("iv5")
        self._add_ride_history(bike)
        self._make_overdue_component(
            bike, warn_days=6, installed_days_ago=100, name="Reifen"
        )
        self._make_overdue_component(
            bike, warn_days=6, installed_days_ago=5, name="Kette"
        )

        check_bike_unsafe_predictions()

        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertIn("Kette", body)
        self.assertNotIn("Reifen", body)  # meldet die Warn-Mail


class SendWelcomeEmailTaskTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="welcome-athlete", password="pw", email="welcome@example.com"
        )
        self.profile = _make_profile(self.user, strava_athlete_id=80004)

    def test_sends_email_and_sets_timestamp(self):
        self.assertIsNone(self.profile.welcome_email_sent_at)

        send_welcome_email_task(self.profile.id)

        self.assertEqual(len(mail.outbox), 1)
        self.profile.refresh_from_db()
        self.assertIsNotNone(self.profile.welcome_email_sent_at)

    def test_missing_profile_does_not_raise(self):
        result = send_welcome_email_task(999999)
        self.assertIn("nicht gefunden", result)
        self.assertEqual(len(mail.outbox), 0)


class HtmlToPlaintextTests(SimpleTestCase):
    """
    Der Plaintext-Teil jeder Mail. `strip_tags()` allein liefert hier Muell:
    es entfernt nur Tags, nicht den Inhalt von <style>, und laesst Entities stehen.
    """

    def test_strips_stylesheet_content_not_just_tags(self):
        html = "<html><head><style>.a { color: red; }</style></head><body><p>Hallo</p></body></html>"
        result = html_to_plaintext(html)

        self.assertIn("Hallo", result)
        self.assertNotIn("color: red", result)
        self.assertNotIn(".a {", result)

    def test_resolves_html_entities(self):
        self.assertEqual(html_to_plaintext("<p>A &middot; B</p>"), "A · B")

    def test_collapses_excess_blank_lines(self):
        html = "<p>Eins</p>\n\n\n\n\n<p>Zwei</p>"
        self.assertEqual(html_to_plaintext(html), "Eins\n\nZwei")

    def test_real_template_has_no_css_leftovers(self):
        html = render_to_string(
            "emails/welcome.html", {"frontend_url": "http://localhost:3000"}
        )
        result = html_to_plaintext(html)

        self.assertIn("Willkommen bei Kudos Care", result)
        self.assertNotIn("background-color", result)
        self.assertNotIn("font-family", result)
        self.assertNotIn("{% ", result)
