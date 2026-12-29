"""
Regressionstests für Stellen, an denen sich zwei Aussagen der App widersprachen:
Ampel gegen Text, km-Achse gegen Wetter-Achse, Nutzungszeiträume zweier Teile im selben
Platz, KI-Text gegen Zahlen.
"""

from datetime import date, timedelta
from unittest.mock import patch

from django.core import mail
from django.utils import timezone

from app_dashboard.api import services as dashboard_services
from app_dashboard.models import Ride
from app_maintenance.api.serializers import compute_wear
from app_maintenance.api.services import WeatherWearService, ride_wear_impact_is_stale
from app_maintenance.models import Component, MaintenanceInterval, WarnLevel
from app_maintenance.test_part_lifecycle import RAINY, P, WheelScenario
from app_notifications.presentation import wear_line
from app_notifications.tasks import (
    check_bike_unsafe_predictions,
    check_component_warnings,
)


class ConsistencyCase(WheelScenario):
    def setUp(self):
        super().setUp()
        self.wheel = self.assembly(self.front_group, "Alu", self.tire_front, "Conti")
        self.slot = self.slot_of(self.wheel, self.tire_front)
        self.tire = self.slot.mounted_component
        self.limit = self.tire.effective_warn_km

    def wear(self, component=None) -> dict:
        return compute_wear(Component.objects.get(pk=(component or self.tire).pk))

    def recompute(self) -> None:
        WeatherWearService.recompute_bike(self.bike)

    def check_tire(self, **body):
        self.post(f"{P}/components/{self.tire.id}/check/", body)

    def patch_tire(self, component=None, **body):
        return self.client.patch(
            f"{P}/components/{(component or self.tire).id}/", body, format="json"
        )


class ReleasedPartTests(ConsistencyCase):
    def test_text_counts_from_the_check_like_the_status(self):
        self.ride(self.limit + 863)
        self.check_tire()
        self.ride(100)

        wear = self.wear()
        line = wear_line("Reifen", self.tire, wear)

        self.assertEqual(wear["warn_status_overall"], WarnLevel.OK)
        self.assertEqual(line.remaining, "noch 4.900 km")
        self.assertEqual(line.detail, "100 von 5.000 km seit der Prüfung")

    def test_basis_is_the_axis_behind_the_ratio(self):
        self.ride(1000, weather=RAINY)
        self.recompute()

        wear = self.wear()

        self.assertTrue(wear["wear_basis"]["weather"])
        self.assertAlmostEqual(
            wear["wear_basis"]["used"] / wear["wear_basis"]["limit"],
            wear["wear_ratio"],
            places=3,
        )

    def test_weather_share_covers_the_same_time_as_the_basis(self):
        # Sonst steht der Aufschlag seit dem Einbau neben den km seit der Prüfung.
        self.ride(1000, weather=RAINY)
        self.recompute()
        self.check_tire(snooze_km=1000)
        self.ride(100, weather=RAINY)
        self.recompute()

        wear = self.wear()
        basis = wear["wear_basis"]

        self.assertTrue(basis["weather"])
        self.assertTrue(basis["since_check"])
        self.assertEqual(basis["tacho"], 100)
        self.assertGreater(basis["used"], basis["tacho"])
        self.assertLess(
            basis["used"] - basis["tacho"], wear["weather_wear_km"] - wear["wear_km"]
        )

    def test_weather_share_without_a_check_counts_from_the_install(self):
        self.ride(1000, weather=RAINY)
        self.recompute()

        wear = self.wear()

        self.assertEqual(wear["wear_basis"]["tacho"], wear["wear_km"])

    def test_dry_part_has_no_weather_share(self):
        self.ride(1000)
        self.recompute()

        self.assertIsNone(self.wear()["wear_basis"]["tacho"])

    def test_later_prior_km_are_not_wear_since_the_check(self):
        self.ride(100, weather=RAINY)
        self.check_tire()
        self.patch_tire(prior_km=9000)

        self.assertEqual(self.wear()["warn_status_overall"], WarnLevel.OK)

    def test_late_imported_ride_before_the_check_does_not_count(self):
        self.patch_tire(installed_at=str(self.days_ago(30)))
        self.check_tire()
        self.ride(self.limit, days_ago=10, weather=RAINY)
        self.recompute()

        self.assertEqual(self.wear()["warn_status_overall"], WarnLevel.OK)

    def test_rain_after_the_check_still_counts(self):
        self.check_tire()
        self.ride(self.limit * 0.9, weather=RAINY)
        self.recompute()

        self.assertEqual(self.wear()["warn_status_weather_km"], WarnLevel.CRITICAL)

    def test_snooze_applies_to_the_weather_axis_too(self):
        self.check_tire(snooze_km=self.limit * 3)
        self.ride(self.limit * 1.05, weather=RAINY)
        self.recompute()

        self.assertEqual(self.wear()["warn_status_overall"], WarnLevel.OK)


class BackdatedInstallTests(ConsistencyCase):
    """Eine Fahrt gehört genau einem Teil, auch nach dem Rückdatieren."""

    def setUp(self):
        super().setUp()
        self.patch_tire(installed_at=str(self.days_ago(30)))
        self.ride(100, days_ago=20)
        self.ride(100, days_ago=5)

    def test_previous_tire_ends_where_the_new_one_begins(self):
        new = self.add_part(self.slot, "Pirelli")

        res = self.patch_tire(new, installed_at=str(self.days_ago(14)))

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.wear_km(self.tire), 100)
        self.assertEqual(self.wear_km(new), 100)

    def test_date_before_the_previous_tire_is_rejected(self):
        new = self.add_part(self.slot, "Pirelli")

        res = self.patch_tire(new, installed_at=str(self.days_ago(40)))

        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.wear_km(self.tire), 200)
        self.assertEqual(self.wear_km(new), 0)

    def test_bulk_date_keeps_known_swaps(self):
        new = self.add_part(self.slot, "Pirelli")

        self.post(
            f"{P}/bikes/{self.bike.id}/installed-at/",
            {"installed_at": str(self.days_ago(40))},
        )

        self.assertEqual(self.wear_km(self.tire), 200)
        self.assertEqual(self.wear_km(new), 0)


class NotificationTests(ConsistencyCase):
    def setUp(self):
        super().setUp()
        self.user.email = "rad@example.com"
        self.user.save()

    def test_prediction_is_mailed_once_during_a_break(self):
        for days in (12, 11, 10, 9):
            self.ride(100, days_ago=days)
        self.patch_tire(installed_at=str(self.days_ago(20)), custom_warn_km=450)
        # Auf „bald fällig" steht das Teil schon; hier geht es um die Vorhersage.
        for offset in range(4):

            class LaterDate(date):
                @classmethod
                def today(cls, offset=offset):
                    return date.today() + timedelta(days=offset)

            with patch.object(dashboard_services, "date", LaterDate):
                check_bike_unsafe_predictions()

        self.assertEqual(len(mail.outbox), 1)

    def test_undoing_a_check_does_not_mail_again(self):
        self.ride(self.limit + 10)
        check_component_warnings()
        self.assertEqual(len(mail.outbox), 1)

        self.check_tire()
        self.client.delete(f"{P}/components/{self.tire.id}/check/")
        check_component_warnings()

        self.assertEqual(len(mail.outbox), 1)

    def test_undoing_done_does_not_mail_again(self):
        interval = MaintenanceInterval.objects.create(
            bike=self.bike, label="Kette ölen", interval_km=50
        )
        self.ride(100)
        check_component_warnings()
        self.assertEqual(len(mail.outbox), 1)

        self.post(f"{P}/intervals/{interval.id}/log/")
        self.client.delete(f"{P}/intervals/{interval.id}/log/")
        check_component_warnings()

        self.assertEqual(len(mail.outbox), 1)


class IntervalMidnightTests(ConsistencyCase):
    def test_days_are_never_negative(self):
        """Kurz nach Mitternacht ist der Server (UTC) noch beim Vortag."""
        interval = MaintenanceInterval(
            interval_days=30, last_done_at=date.today() + timedelta(days=1)
        )

        self.assertEqual(interval.days_since_done(), 0)
        self.assertEqual(interval.usage_ratio(), 0)


class CachedRideTextTests(ConsistencyCase):
    def ride_with_texts(self) -> Ride:
        ride = self.ride(100, weather=RAINY)
        self.advance(hours=1)
        self.write_texts(ride)
        return ride

    def write_texts(self, ride: Ride) -> None:
        Ride.objects.filter(pk=ride.pk).update(
            ai_summary="Mit dem Testrad",
            ai_summary_generated_at=timezone.now(),
            wear_impact_summary="Der Conti",
            wear_impact_generated_at=timezone.now(),
        )

    def patch_ride(self, ride: Ride, **body) -> Ride:
        with patch("app_dashboard.api.views.recompute_weather_wear_for_bike"):
            res = self.client.patch(f"/api/activities/{ride.pk}/", body, format="json")
        self.assertEqual(res.status_code, 200)
        return Ride.objects.get(pk=ride.pk)

    def test_other_bike_drops_both_texts(self):
        ride = self.patch_ride(self.ride_with_texts(), bike=self.make_bike().pk)

        self.assertEqual(ride.ai_summary, "")
        self.assertTrue(ride_wear_impact_is_stale(ride))

    def test_new_name_drops_both_texts(self):
        ride = self.patch_ride(self.ride_with_texts(), name="Feierabend")

        # Der Verschleiß-Text erzählt inzwischen auch die Fahrt und nennt ihren Namen.
        self.assertEqual(ride.ai_summary, "")
        self.assertEqual(ride.wear_impact_summary, "")

    def test_same_values_keep_the_texts(self):
        ride = self.ride_with_texts()
        ride = self.patch_ride(ride, name=ride.name, bike=self.bike.pk)

        self.assertEqual(ride.ai_summary, "Mit dem Testrad")

    def test_backdated_wheel_change_makes_the_text_stale(self):
        self.patch_tire(installed_at=str(self.days_ago(30)))
        ride = self.ride(100, days_ago=3, weather=RAINY)
        carbon = self.assembly(self.front_group, "Carbon", self.tire_front, "Schwalbe")
        self.advance(minutes=1)
        self.write_texts(ride)
        self.assertFalse(ride_wear_impact_is_stale(Ride.objects.get(pk=ride.pk)))
        self.advance(minutes=1)

        self.post(
            f"{P}/assemblies/{carbon.id}/activate/", {"on": str(self.days_ago(7))}
        )

        self.assertEqual(self.wear_km(self.tire), 0)
        self.assertTrue(ride_wear_impact_is_stale(Ride.objects.get(pk=ride.pk)))
