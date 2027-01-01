"""
Auf der Rolle verschleißt nur, was sich dort bewegt. Kernfall ist, dass **alle** Stellen
dieselbe Regel lesen (`usage.counts_indoor`): km, Wetter-km, die Rechnung je Fahrt und der
Übertrag beim Trennen von Strava.
"""

from unittest.mock import patch

from app_dashboard.api.services import StravaImportService
from app_dashboard.models import IndoorMount, Ride, RideStream
from app_maintenance.api.services import WeatherWearService, ride_wear_breakdown
from app_maintenance.api.usage import IndoorWear, counts_indoor
from app_maintenance.models import (
    Component,
    ComponentGroup,
    ComponentTemplate,
    MaintenanceInterval,
)
from app_maintenance.test_part_lifecycle import RAINY, P, WheelScenario
from app_radcomputer.models import RadcomputerSettings


class IndoorScenario(WheelScenario):
    def setUp(self):
        super().setUp()
        self.chain = ComponentTemplate.objects.get(name="Kette")
        self.cassette = ComponentTemplate.objects.get(name="Kassette")
        self.parts = {}
        for name, group, template in (
            ("Kette", ComponentGroup.objects.get(name="Antrieb"), self.chain),
            ("vorne", self.front_group, self.tire_front),
            ("hinten", self.rear_group, self.tire_rear),
            ("Belag", self.brake_group, self.pad_rear),
        ):
            assembly = self.assembly(group, name, template, name)
            self.parts[name] = self.part_in(assembly, template)

    def indoor_ride(self, km: float, mount: str, **extra) -> Ride:
        ride = self.ride(km, **extra)
        Ride.objects.filter(pk=ride.pk).update(indoor=mount)
        ride.refresh_from_db()
        return ride

    def km(self) -> dict[str, float]:
        return {name: self.wear_km(part) for name, part in self.parts.items()}

    def weather_km(self) -> dict[str, float]:
        WeatherWearService.recompute_bike(self.bike)
        return {
            name: Component.objects.get(pk=part.pk).weather_wear_km
            for name, part in self.parts.items()
        }


class IndoorWearTests(IndoorScenario):
    def test_catalog(self):
        wears = dict(
            ComponentTemplate.objects.catalog().values_list("name", "wears_indoor")
        )
        expected = {
            "Kette": "always",
            "Kurbel": "always",
            "Schaltwerk": "always",
            "Umwerfer": "always",
            "Kettenöl / Kettenschmierung auffrischen": "always",
            "Kassette": "wheel_on",
            "Reifen hinten": "wheel_on",
            "Tubeless Dichtmilch hinten": "wheel_on",
            "Reifen vorne": "never",
            "Bremsbeläge Scheibe hinten": "never",
            "Bremsflüssigkeit (DOT/Mineral)": "never",
            "Gabel Full Service (Kartusche)": "never",
        }
        self.assertEqual({name: wears[name] for name in expected}, expected)

    def test_each_part_counts_only_what_moves(self):
        self.ride(100)
        self.indoor_ride(40, IndoorMount.DIRECT)
        self.indoor_ride(7, IndoorMount.WHEEL_ON)

        expected = {"Kette": 147, "vorne": 100, "hinten": 107, "Belag": 100}
        self.assertEqual(self.km(), expected)
        # Ohne Regen sind beide Achsen gleich, also zählen sie dieselben Fahrten.
        self.assertEqual(self.weather_km(), expected)

    def test_ride_breakdown_names_only_those_parts(self):
        direct = self.indoor_ride(40, IndoorMount.DIRECT)
        wheel_on = self.indoor_ride(40, IndoorMount.WHEEL_ON)

        def names(ride):
            return {
                part["brand"]
                for category in ride_wear_breakdown(ride)["categories"]
                for part in category["components"]
            }

        self.assertEqual(names(direct), {"Kette"})
        self.assertEqual(names(wheel_on), {"Kette", "hinten"})

    def test_intervals_and_wheels_follow_the_same_rule(self):
        front = self.parts["vorne"].slot.assembly
        sealant = MaintenanceInterval.objects.create(
            bike=self.bike, assembly=front, label="Dichtmilch", interval_km=500
        )
        bleed = MaintenanceInterval.objects.create(
            bike=self.bike,
            template=ComponentTemplate.objects.get(
                name="Bremsflüssigkeit (DOT/Mineral)"
            ),
            label="Entlüften",
            interval_km=500,
        )
        oil = MaintenanceInterval.objects.create(
            bike=self.bike, label="Kette ölen", interval_km=300
        )
        self.indoor_ride(40, IndoorMount.WHEEL_ON)

        self.assertEqual([i.km_since_done() for i in (oil, sealant, bleed)], [40, 0, 0])
        self.assertEqual(front.compute_km(), 0)
        self.assertEqual(self.parts["hinten"].slot.assembly.compute_km(), 40)

    def test_bike_shows_the_share_on_the_trainer(self):
        self.ride(100)
        self.indoor_ride(40, IndoorMount.DIRECT)

        bikes = self.client.get(f"{P}/bikes/").data["bikes"]
        detail = self.client.get(f"{P}/bikes/{self.bike.id}/").data
        for bike in (bikes[0], detail):
            self.assertEqual(bike["total_distance_km"], 140)
            self.assertEqual(bike["indoor_distance_km"], 40)

    def test_periods_add_up_to_the_part(self):
        self.ride(100)
        self.indoor_ride(40, IndoorMount.DIRECT)
        part = self.parts["Belag"]
        data = self.client.get(f"{P}/components/{part.id}/").data
        self.assertEqual(sum(p["km"] for p in data["periods"]), data["wear_km"])

    def test_own_templates_derive_the_rule(self):
        own = ComponentTemplate.objects.create(
            name="Eigener Belag", owner=self.profile, category="brakes"
        )
        self.assertEqual(own.wears_indoor, IndoorWear.NEVER)

    def test_outdoor_rides_count_for_everything(self):
        self.assertTrue(all(counts_indoor(w, "") for w in IndoorWear.values))

    @patch("app_dashboard.api.strava_disconnect.requests.post")
    def test_disconnecting_strava_keeps_every_number(self, revoke):
        self.ride(100)
        self.indoor_ride(40, IndoorMount.DIRECT)
        self.indoor_ride(7, IndoorMount.WHEEL_ON)
        before = (self.km(), self.weather_km())

        res = self.client.delete("/api/strava/connection/?confirm=true")

        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(Ride.objects.exists())
        self.assertEqual((self.km(), self.weather_km()), before)


@patch(
    "app_dashboard.api.services.StravaStreamService.fetch_activity_streams",
    return_value=None,
)
@patch("app_dashboard.api.services.recompute_weather_wear_for_bike.delay")
class StravaIndoorTests(IndoorScenario):
    def activity(self, activity_id: int, **extra) -> dict:
        return {
            "id": activity_id,
            "name": "Zwift",
            "sport_type": "Ride",
            "distance": 30000.0,
            "start_date": "2026-07-01T06:00:30Z",
            "start_date_local": "2026-07-01T08:00:30Z",
            "elapsed_time": 3600,
            "start_latlng": [-11.6, 166.9],
            "map": {"summary_polyline": ""},
            **extra,
        }

    def imported(self, activity_id: int, **extra) -> Ride:
        return StravaImportService.sync_activity_to_db(
            self.activity(activity_id, **extra), self.profile
        )

    def test_trainer_and_virtual_rides_are_indoor(self, *_):
        self.assertEqual(self.imported(1).indoor, "")
        self.assertEqual(self.imported(2, trainer=True).indoor, "direct")

        RadcomputerSettings.objects.create(
            profile=self.profile, trainer_mount="wheel_on"
        )
        virtual = self.imported(3, sport_type="VirtualRide")
        self.assertEqual(virtual.indoor, "wheel_on")

    @patch("app_dashboard.api.services.WeatherService.get_historical_weather")
    def test_no_weather_for_a_virtual_place(self, weather, *_):
        self.profile.weather_consent_at = self._now
        self.profile.save()
        self.assertIsNone(self.imported(4, sport_type="VirtualRide").weather_data)
        weather.assert_not_called()


@patch("app_dashboard.api.views.recompute_weather_wear_for_bike.delay")
class ChangeIndoorTests(IndoorScenario):
    def change(self, ride: Ride, indoor: str):
        return self.client.patch(
            f"/api/activities/{ride.pk}/", {"indoor": indoor}, format="json"
        )

    def test_correcting_a_ride_moves_the_km(self, recompute):
        ride = self.ride(40, weather=RAINY)
        Ride.objects.filter(pk=ride.pk).update(
            wear_impact_summary="alt", ai_summary="alt", aero_result={"key": "x"}
        )
        stream = RideStream.objects.create(
            ride=ride, latlngs=[[51, 7]], time_series=[0], watts=[200], avg_headwind=3
        )

        res = self.change(ride, "direct")

        self.assertEqual((res.status_code, res.data["indoor"]), (200, "direct"))
        self.assertEqual(self.km()["hinten"], 0)
        self.assertEqual(self.km()["Kette"], 40)
        ride.refresh_from_db()
        self.assertIsNone(ride.weather_data)
        self.assertIsNone(ride.aero_result)
        self.assertEqual((ride.wear_impact_summary, ride.ai_summary), ("", ""))
        stream.refresh_from_db()
        self.assertIsNone(stream.avg_headwind)
        self.assertEqual(stream.watts, [200])
        recompute.assert_called_once_with(self.bike.pk)

        self.change(ride, "wheel_on")
        self.assertEqual(self.km()["hinten"], 40)

    @patch("app_dashboard.api.services.WeatherService.get_ride_rain", return_value=None)
    @patch("app_dashboard.api.services.WeatherService.get_historical_weather")
    def test_back_outside_fetches_the_weather(self, weather, rain, recompute):
        weather.return_value = None
        self.profile.weather_consent_at = self._now
        self.profile.save()
        ride = self.indoor_ride(40, IndoorMount.DIRECT)
        Ride.objects.filter(pk=ride.pk).update(start_latlng="SRID=4326;POINT(7 51)")

        self.assertEqual(self.change(ride, "").status_code, 200)

        weather.assert_called_once()
        self.assertEqual(self.km()["Belag"], 40)

    def test_nonsense_and_other_profiles_are_refused(self, recompute):
        ride = self.ride(40)
        self.assertEqual(self.change(ride, "ja").status_code, 400)
        self.login(self.make_profile())
        self.assertEqual(self.change(ride, "direct").status_code, 404)
