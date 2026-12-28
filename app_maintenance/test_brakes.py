"""
Die Bremse gehört ans einzelne Rad (`Bike.front_brake`/`rear_brake`), nicht an den Radtyp:
ein Zeitfahrrad gibt es mit Scheibe, mit Felgenbremse und mit einer hinten am Tretlager.
"""

from unittest.mock import patch

from django.utils import timezone
from rest_framework import status

from app_maintenance.api.services import (
    WeatherWearService,
    bike_coefficients,
    ride_wear_breakdown,
)
from app_maintenance.api.year_stats import bike_year_stats
from app_maintenance.models import (
    Bike,
    BikeAssembly,
    BikeType,
    Component,
    ComponentCategory,
    ComponentGroup,
    ComponentSlot,
    ComponentTemplate,
)
from app_maintenance.testing import MaintenanceTestCase


def names(group: dict) -> set[str]:
    return {t["name"] for t in group["parts"] + group["consumables"]}


class BrakeTestBase(MaintenanceTestCase):
    bike_type = BikeType.TRIATHLON

    def url(self, bike: Bike | None = None) -> str:
        return f"/api/maintenance/bikes/{(bike or self.bike).pk}/"

    def catalog(self, side: str) -> set[str]:
        res = self.client.get(f"/api/maintenance/groups/?bike_id={self.bike.pk}")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return names(next(g for g in res.data if g["name"] == f"Bremse {side}"))

    def mount(self, template_name: str) -> None:
        template = ComponentTemplate.objects.get(name=template_name, owner=None)
        slot = ComponentSlot.objects.create(bike=self.bike, template=template)
        Component.objects.create(slot=slot)


class BikeBrakeSettingTests(BrakeTestBase):
    def test_each_side_is_set_on_its_own(self):
        res = self.client.patch(
            self.url(), {"front_brake": "rim", "rear_brake": "rim_bb"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["brakes"], {"front": "rim", "rear": "rim_bb"})
        listed = self.client.get("/api/maintenance/bikes/").data["bikes"][0]
        self.assertEqual(listed["brakes"], {"front": "rim", "rear": "rim_bb"})

    def test_bottom_bracket_brake_exists_only_at_the_rear(self):
        res = self.client.patch(self.url(), {"front_brake": "rim_bb"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_new_bike_takes_the_brakes_along(self):
        res = self.client.post(
            "/api/maintenance/bikes/",
            {
                "name": "TT",
                "bike_type": "triathlon",
                "front_brake": "rim",
                "rear_brake": "rim_bb",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["brakes"], {"front": "rim", "rear": "rim_bb"})

    def test_can_be_cleared_again(self):
        self.client.patch(self.url(), {"front_brake": "rim"}, format="json")
        res = self.client.patch(self.url(), {"front_brake": ""}, format="json")
        self.assertEqual(res.data["front_brake"], "")
        self.assertEqual(res.data["brakes"]["front"], "disc")


class BrakeGuessTests(BrakeTestBase):
    """Ohne Angabe sagen es die Teile: Bestandsräder zeigen von selbst das richtige Bild."""

    def test_mounted_rim_pads_mean_a_rim_brake(self):
        self.mount("Bremsbeläge Felge hinten")
        self.assertEqual(self.bike.brakes, {"front": "disc", "rear": "rim"})

    def test_cable_and_disc_pads_mean_a_cable_disc(self):
        self.mount("Bremszug vorne")
        self.mount("Bremsbeläge Scheibe vorne")
        self.assertEqual(self.bike.brakes["front"], "disc_cable")

    def test_the_users_word_beats_the_parts(self):
        self.mount("Bremsbeläge Felge hinten")
        self.bike.rear_brake = "disc"
        self.assertEqual(self.bike.brakes["rear"], "disc")

    def test_contradicting_parts_fall_back_to_the_default(self):
        self.mount("Bremsbeläge Felge hinten")
        self.mount("Bremsscheibe hinten")
        self.assertEqual(self.bike.brakes["rear"], "disc")


class BrakeCatalogTests(BrakeTestBase):
    def set_brakes(self, front: str, rear: str) -> None:
        Bike.objects.filter(pk=self.bike.pk).update(front_brake=front, rear_brake=rear)

    def test_rim_brakes_offer_rim_pads_and_cable_on_any_bike_type(self):
        self.set_brakes("rim", "rim_bb")
        self.assertEqual(
            self.catalog("vorne"), {"Bremsbeläge Felge vorne", "Bremszug vorne"}
        )
        self.assertEqual(
            self.catalog("hinten"), {"Bremsbeläge Felge hinten", "Bremszug hinten"}
        )

    def test_hydraulic_disc_offers_fluid_instead_of_a_cable(self):
        self.set_brakes("disc", "disc_cable")
        front = self.catalog("vorne")
        self.assertIn("Bremsflüssigkeit (DOT/Mineral)", front)
        self.assertIn("Bremsscheibe vorne", front)
        self.assertNotIn("Bremszug vorne", front)
        self.assertIn("Bremszug hinten", self.catalog("hinten"))

    def test_add_dialog_uses_the_same_rule(self):
        self.set_brakes("rim", "rim")
        res = self.client.get(f"/api/maintenance/bikes/{self.bike.pk}/assemblies/")
        rear = next(
            g for g in res.data["available_groups"] if g["name"] == "Bremse hinten"
        )
        self.assertEqual(names(rear), {"Bremsbeläge Felge hinten", "Bremszug hinten"})

    def test_existing_brake_area_offers_parts_of_the_new_brake(self):
        group = ComponentGroup.objects.get(name="Bremse hinten")
        BikeAssembly.objects.create(bike=self.bike, group=group)
        self.set_brakes("disc", "rim")
        res = self.client.get(f"/api/maintenance/bikes/{self.bike.pk}/assemblies/")
        self.assertEqual(
            names(res.data["assemblies"][0]["group_detail"]),
            {"Bremsbeläge Felge hinten", "Bremszug hinten"},
        )

    def test_catalog_of_a_foreign_bike_is_not_found(self):
        foreign = Bike.objects.create(
            athlete=self.make_profile(), name="Fremd", bike_type=BikeType.ROAD
        )
        for bike_id in (foreign.pk, "abc"):
            res = self.client.get(f"/api/maintenance/groups/?bike_id={bike_id}")
            self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_kudo_only_sees_matching_brake_parts(self):
        self.set_brakes("rim", "rim_bb")
        self.profile.ai_consent_at = timezone.now()
        self.profile.save(update_fields=["ai_consent_at"])
        with patch(
            "app_maintenance.api.bike_assistant.get_ai_provider"
        ) as get_provider:
            get_provider.return_value.generate_json_researched.return_value = None
            self.client.post(
                f"/api/maintenance/bikes/{self.bike.pk}/assistant/setup/",
                {"manufacturer": "X", "model": "Y"},
                format="json",
            )
            calls = get_provider.return_value.generate_json_researched.call_args_list
        for call in calls:
            prompt = call.args[1]
            self.assertIn("hinten: Felge am Tretlager", prompt)
            self.assertIn("Bremsbeläge Felge hinten", prompt)
            self.assertNotIn("Bremsscheibe", prompt)
        self.assertTrue(calls)


class BottomBracketBrakeRainTests(BrakeTestBase):
    """Am Tretlager kommt mehr Spritzwasser an: 1.1 statt 0.9 Regengewicht, nur hinten."""

    LIGHT_RAIN = {
        "precipitation": [0.5],
        "temperature_2m": [15.0],
        "wind_speed_10m": [10.0],
    }
    DRY = {**LIGHT_RAIN, "precipitation": [0.0]}

    def setUp(self):
        super().setUp()
        for side in ("vorne", "hinten"):
            self.mount(f"Bremsbeläge Felge {side}")
        self.advance(days=1)

    def set_rear(self, brake: str) -> None:
        res = self.client.patch(self.url(), {"rear_brake": brake}, format="json")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.bike.refresh_from_db()

    def weather_km(self, side: str) -> float:
        return Component.objects.get(
            slot__bike=self.bike, slot__template__name=f"Bremsbeläge Felge {side}"
        ).weather_wear_km

    def test_rain_counts_more_at_the_bottom_bracket_only(self):
        self.ride(100, weather=self.LIGHT_RAIN)
        self.set_rear("rim_bb")
        self.assertAlmostEqual(self.weather_km("hinten"), 210)
        self.assertAlmostEqual(self.weather_km("vorne"), 190)

    def test_dry_rides_cost_the_same(self):
        self.ride(100, weather=self.DRY)
        self.set_rear("rim_bb")
        self.assertAlmostEqual(self.weather_km("hinten"), 100)

    def test_switching_back_recomputes(self):
        self.ride(100, weather=self.LIGHT_RAIN)
        self.set_rear("rim_bb")
        self.set_rear("rim")
        self.assertAlmostEqual(self.weather_km("hinten"), 190)

    def test_other_brake_changes_do_not_recompute(self):
        with patch.object(WeatherWearService, "recompute_bike") as recompute:
            self.set_rear("rim")
        recompute.assert_not_called()

    def test_ride_and_year_name_the_most_affected_part(self):
        ride = self.ride(100, weather=self.LIGHT_RAIN)
        self.set_rear("rim_bb")
        brakes = next(
            c
            for c in ride_wear_breakdown(ride)["categories"]
            if c["category"] == ComponentCategory.BRAKES
        )
        self.assertEqual((brakes["extra_pct"], brakes["extra_km"]), (110, 110))
        self.assertEqual(
            {p["name"]: p["effective_km"] for p in brakes["components"]},
            {"Bremsbeläge Felge vorne": 190, "Bremsbeläge Felge hinten": 210},
        )
        year = bike_year_stats(self.bike, ride.start_date.year)["weather_wear"]
        self.assertEqual([w["extra_km"] for w in year], [110])

    def test_without_a_rear_part_the_bike_has_no_extra(self):
        Component.objects.filter(
            slot__template__name="Bremsbeläge Felge hinten"
        ).delete()
        self.bike.rear_brake = "rim_bb"
        (brakes,) = bike_coefficients(self.bike, [ComponentCategory.BRAKES])
        self.assertAlmostEqual(brakes.rain_sensitivity, 0.9)
