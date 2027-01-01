"""
Rad-Pass und Übergabe (`api/bike_pass.py`, `api/handover.py`).

Zwei Dinge dürfen nie passieren: dass auf der öffentlichen Seite etwas über den Menschen
oder aus Strava steht, und dass ein Rad beim Käufer anders dasteht als beim Verkäufer.
"""

import json

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from app_auth.export import account_data
from app_dashboard.models import RideSource
from app_maintenance.api.bike_pass import pass_sheet
from app_maintenance.api.serializers import compute_wear
from app_maintenance.api.services import WeatherWearService, get_new_component_warnings
from app_maintenance.api.usage import RideLedger
from app_maintenance.models import (
    AssemblyStatus,
    Bike,
    BikePass,
    Component,
    ComponentCheck,
    ComponentGroup,
    ComponentSlot,
    ComponentTemplate,
    MaintenanceInterval,
    WarnLevel,
)
from app_maintenance.test_part_lifecycle import RAINY, P, WheelScenario


class PassScenario(WheelScenario):
    """Ein Rad mit Laufrad, Antrieb und Pflege, gefahren mit dem Radcomputer."""

    def setUp(self):
        super().setUp()
        cache.clear()  # der Zähler der Drosselung
        self.bike.frame_number = "WOW0123 4821"
        self.bike.save()
        self.wheel = self.assembly(self.front_group, "Alu", self.tire_front, "Conti")
        self.tire = self.part_in(self.wheel, self.tire_front)
        self.drive_group = ComponentGroup.objects.get(name="Antrieb")
        self.chain_t = ComponentTemplate.objects.get(name="Kette")
        self.drive = self.assembly(self.drive_group, "", self.chain_t, "KMC")
        self.chain = self.part_in(self.drive, self.chain_t)
        self.oil = MaintenanceInterval.objects.create(
            bike=self.bike,
            assembly=self.drive,
            template=ComponentTemplate.objects.filter(
                name__icontains="schmier"
            ).first(),
            label="Kette ölen",
            interval_km=300,
        )

    def own_ride(self, km: float, **extra):
        return self.ride(km, source=RideSource.RECORDER, **extra)

    def url(self, tail: str = "") -> str:
        return f"{P}/bikes/{self.bike.id}/pass/{tail}"

    def sheet(self) -> dict:
        res = self.client.get(self.url())
        self.assertEqual(res.status_code, 200)
        return res.data["sheet"]

    def part_on(self, sheet: dict, name: str) -> dict:
        for place in sheet["places"]:
            for part in place["parts"]:
                if part["name"] == name:
                    return part
        self.fail(f"{name} steht nicht auf dem Pass")

    def publish(self) -> str:
        return self.post(self.url("link/")).data["token"]

    def open_handover(self) -> tuple[str, str]:
        data = self.post(self.url("handover/")).data
        return data["token"], data["handover"]["secret"]

    def check(self, component: Component, **body):
        return self.post(f"{P}/components/{component.id}/check/", body)


class PublicPageTests(PassScenario):
    def test_anyone_with_the_link_can_read_it(self):
        self.own_ride(120)
        token = self.publish()
        self.client.logout()
        res = self.client.get(f"/api/pass/{token}/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["X-Robots-Tag"], "noindex")
        self.assertEqual(res.data["state"], "open")
        self.assertEqual(res.data["sheet"]["title"], "Testrad")
        self.assertEqual(res.data["sheet"]["recorded"]["km"], 120)

    def test_it_says_nothing_about_the_person(self):
        self.user.email = "jemand@example.org"
        self.user.first_name = "Jemand"
        self.user.save()
        self.own_ride(50)
        self.check(self.tire, condition_pct=70, note="Termin bei Dr. Müller")
        self.post(f"{P}/intervals/{self.oil.id}/log/", {"note": "vor der Garage"})
        token = self.publish()
        self.client.logout()
        raw = json.dumps(self.client.get(f"/api/pass/{token}/").json())
        for secret in (
            "jemand",
            "Jemand",
            self.user.username,
            "Müller",
            "Garage",
            "WOW0123",
            "note",
        ):
            self.assertNotIn(secret, raw)
        self.assertIn("4821", raw)

    def test_withdrawn_link_is_gone_at_once(self):
        token = self.publish()
        self.assertEqual(self.client.get(f"/api/pass/{token}/").status_code, 200)
        self.client.delete(self.url("link/"))
        self.assertEqual(self.client.get(f"/api/pass/{token}/").status_code, 404)
        self.assertNotEqual(self.publish(), token)

    def test_nobody_else_can_open_my_pass_page(self):
        stranger = self.make_profile()
        self.login(stranger)
        for method in (self.client.get, self.client.patch):
            self.assertEqual(method(self.url()).status_code, 404)
        for tail in ("link/", "handover/"):
            self.assertEqual(self.client.post(self.url(tail)).status_code, 404)

    def test_looking_at_the_page_saves_nothing(self):
        self.sheet()
        self.assertFalse(BikePass.objects.exists())

    def test_the_title_is_the_name_of_the_bike(self):
        """Auch bei einem Rad aus Strava, und auch wenn früher ein eigener Titel dastand."""
        self.bike.strava_bike_id = "b77"
        self.bike.save()
        BikePass.objects.create(bike=self.bike, title="Canyon Endurace")
        self.assertEqual(self.client.get(self.url()).data["title"], "Testrad")
        token = self.publish()
        res = self.client.get(f"/api/pass/{token}/")
        self.assertEqual(res.data["sheet"]["title"], "Testrad")

    def test_renaming_on_the_pass_renames_the_bike(self):
        self.client.patch(self.url(), {"title": " Grizl "}, format="json")
        self.bike.refresh_from_db()
        self.assertEqual(self.bike.name, "Grizl")
        self.client.patch(self.url(), {"title": ""}, format="json")
        self.assertEqual(self.sheet()["title"], "Grizl")

    def test_places_say_where_they_sit_and_what_the_owner_calls_them(self):
        places = {p["title"]: p["label"] for p in self.sheet()["places"]}
        self.assertEqual(places, {"Laufrad vorne": "Alu", "Antrieb": ""})

    def test_declared_km_carry_the_day(self):
        self.client.patch(self.url(), {"declared_km": 8200}, format="json")
        sheet = self.sheet()
        self.assertEqual(sheet["declared_km"], 8200)
        self.assertEqual(sheet["declared_at"], self.today())
        self.client.patch(self.url(), {"declared_km": None}, format="json")
        self.assertIsNone(self.sheet()["declared_at"])


class NothingFromStravaTests(PassScenario):
    """Strava-Daten dürfen nur dem gezeigt werden, dem sie gehören (Policy §2.3, §5.10)."""

    def test_own_rides_show_km_and_status(self):
        self.own_ride(100)
        tire = self.part_on(self.sheet(), "Reifen vorne")
        self.assertEqual(tire["mounted"]["km"], 100)
        self.assertEqual(tire["mounted"]["status"], "ok")
        self.assertFalse(self.sheet()["incomplete"])

    def test_one_strava_ride_hides_the_km_of_the_parts_it_wore(self):
        self.own_ride(100)
        self.ride(4321)
        sheet = self.sheet()
        tire = self.part_on(sheet, "Reifen vorne")["mounted"]
        self.assertIsNone(tire["km"])
        self.assertEqual(tire["status"], "unknown")
        self.assertNotEqual((tire["basis"] or {}).get("unit"), "km")
        self.assertTrue(sheet["incomplete"])
        self.assertEqual(sheet["recorded"]["km"], 100)
        raw = json.dumps(sheet, default=str)
        for leak in ("4321", "4421"):
            self.assertNotIn(leak, raw)

    def test_parts_from_after_the_strava_time_keep_their_km(self):
        self.ride(900)
        slot = self.slot_of(self.drive, self.chain_t)
        self.add_part(slot, "Shimano")
        self.own_ride(60)
        chain = self.part_on(self.sheet(), "Kette")
        self.assertEqual(chain["mounted"]["km"], 60)
        self.assertEqual([s["km"] for s in chain["segments"]], [60])

    def test_replacement_in_the_history_hides_them_too(self):
        self.ride(900)
        slot = self.slot_of(self.drive, self.chain_t)
        new = self.add_part(slot, "Shimano")
        self.post(f"{P}/components/{self.chain.id}/retire/")
        self.assertEqual(new.slot_id, self.chain.slot_id)
        swap = next(e for e in self.sheet()["events"] if e["replaces"])
        self.assertEqual(swap["replaces"]["label"], "KMC")
        self.assertIsNone(swap["replaces"]["km"])

    def test_disconnected_strava_still_counts_as_strava(self):
        Component.objects.filter(pk=self.tire.pk).update(
            has_partner_history=True, prior_km=4321
        )
        sheet = self.sheet()
        self.assertIsNone(self.part_on(sheet, "Reifen vorne")["mounted"]["km"])
        self.assertTrue(sheet["incomplete"])

    def test_measured_condition_stays(self):
        self.ride(900)
        self.check(self.tire, measure_kind="estimate", condition_pct=70)
        reading = self.part_on(self.sheet(), "Reifen vorne")["mounted"]["last_check"]
        self.assertEqual(reading["condition_pct"], 70)

    def test_a_percentage_worked_out_from_km_does_not(self):
        """„Kettenlehre unter 0,5" wird mit den km der App zu einem Prozent."""
        self.ride(900)
        self.check(self.chain, measure_kind="chain_wear", measure_value=0)
        self.assertIsNotNone(
            ComponentCheck.objects.get(component=self.chain).condition_pct
        )
        reading = self.part_on(self.sheet(), "Kette")["mounted"]["last_check"]
        self.assertEqual(reading["measure_value"], 0)
        self.assertIsNone(reading["condition_pct"])

    def test_care_counts_only_from_the_last_time_it_was_done(self):
        self.ride(900)
        oil = self._oil()
        self.assertEqual((oil["status"], oil["km_since"]), ("unknown", None))
        self.post(f"{P}/intervals/{self.oil.id}/log/")
        self.own_ride(30)
        oil = self._oil()
        self.assertEqual((oil["status"], oil["km_since"]), ("ok", 30))

    def _oil(self) -> dict:
        return next(
            row
            for place in self.sheet()["places"]
            for row in place["care"]
            if row["name"] == "Kette ölen"
        )

    def test_rain_is_known_only_with_weather(self):
        self.own_ride(40, weather=RAINY)
        self.assertEqual(self.sheet()["recorded"], {"km": 40, "wet_km": 40})
        self.own_ride(40)
        self.assertEqual(self.sheet()["recorded"], {"km": 80, "wet_km": None})


class SheetTests(PassScenario):
    def test_wheel_in_the_cellar_does_not_cut_the_tire_in_two(self):
        carbon = self.assembly(
            self.front_group, "Carbon", self.tire_front, "Vittoria", activate=False
        )
        self.advance(days=3)
        self.post(f"{P}/assemblies/{carbon.id}/activate/")
        self.advance(days=3)
        self.post(f"{P}/assemblies/{self.wheel.id}/activate/")
        sheet = self.sheet()
        self.assertEqual([p["title"] for p in sheet["places"]].count("Carbon"), 0)
        segments = self.part_on(sheet, "Reifen vorne")["segments"]
        self.assertEqual(
            [(s["product"], s["end"]) for s in segments], [("Conti", None)]
        )

        self.client.patch(self.url(), {"with_cellar": True}, format="json")
        carbon_place = next(p for p in self.sheet()["places"] if p["label"] == "Carbon")
        self.assertTrue(carbon_place["in_cellar"])

    def test_a_replaced_wheel_belongs_to_the_one_in_its_place(self):
        self.advance(days=30)
        self.post(f"{P}/assemblies/{self.wheel.id}/retire/")
        new = self.assembly(self.front_group, "Neu", self.tire_front, "Schwalbe")
        sheet = self.sheet()
        segments = self.part_on(sheet, "Reifen vorne")["segments"]
        self.assertEqual([s["product"] for s in segments], ["Conti", "Schwalbe"])
        place = next(p["key"] for p in sheet["places"] if p["label"] == new.name)
        kinds = {e["kind"] for e in sheet["events"] if e["place"] == place}
        self.assertIn("assembly_retired", kinds)

    def test_entries_know_whether_they_were_made_at_the_time(self):
        self.check(self.tire, condition_pct=80)
        late = self.add_part(
            self.slot_of(self.drive, self.chain_t),
            "Shimano",
            installed_at=self.days_ago(0).isoformat(),
        )
        Component.objects.filter(pk=late.pk).update(installed_at=self.days_ago(200))
        by_product = {
            (e["kind"], e["product"]): e["on_time"] for e in self.sheet()["events"]
        }
        self.assertTrue(by_product["checked", "Conti"])
        self.assertFalse(by_product["installed", "Shimano"])
        entries = self.sheet()["entries"]
        self.assertEqual(entries["total"] - entries["on_time"], 1)

    def test_number_of_queries_does_not_depend_on_the_parts(self):
        before = self._queries()
        for template in ComponentTemplate.objects.filter(
            group=self.drive_group, maintenance_kind="part"
        ).exclude(pk=self.chain_t.pk):
            slot = ComponentSlot.objects.create(
                bike=self.bike, assembly=self.drive, template=template
            )
            Component.objects.create(slot=slot, brand="X")
        self.assertEqual(self._queries(), before)

    def _queries(self) -> int:
        bike = Bike.objects.get(pk=self.bike.pk)
        with CaptureQueriesContext(connection) as queries:
            pass_sheet(bike, BikePass(bike=bike))
        return len(queries)


class HandoverTests(PassScenario):
    def setUp(self):
        super().setUp()
        self.buyer = self.make_profile()

    def claim(self, token: str, secret: str, who=None):
        self.login(who or self.buyer)
        return self.client.post(
            f"/api/pass/{token}/claim/", {"secret": secret}, format="json"
        )

    def take(self) -> Bike:
        res = self.claim(*self.open_handover())
        self.assertEqual(res.status_code, 201, res.data)
        return Bike.objects.get(pk=res.data["bike_id"])

    # ── Schlüssel ────────────────────────────────────────────────────────────────

    def test_reading_the_pass_is_not_enough_to_take_the_bike(self):
        token = self.publish()
        res = self.claim(token, "x" * 32)
        self.assertEqual((res.status_code, res.data["code"]), (409, "handover_closed"))
        self.login(self.profile)
        self.open_handover()
        res = self.claim(token, "x" * 32)
        self.assertEqual((res.status_code, res.data["code"]), (403, "wrong_secret"))
        public = self.client.get(f"/api/pass/{token}/")
        self.assertTrue(public.data["handover_open"])
        self.assertNotIn("secret", json.dumps(public.json()))

    def test_the_key_works_once(self):
        token, secret = self.open_handover()
        self.assertEqual(self.claim(token, secret).status_code, 201)
        res = self.claim(token, secret, who=self.make_profile())
        self.assertEqual(
            (res.status_code, res.data["code"]), (409, "already_handed_over")
        )
        self.assertEqual(Bike.objects.filter(frame_number__endswith="4821").count(), 2)

    def test_it_expires_and_can_be_called_off(self):
        token, secret = self.open_handover()
        self.advance(days=8)
        self.assertEqual(self.claim(token, secret).status_code, 409)
        self.login(self.profile)
        token, secret = self.open_handover()
        self.client.delete(self.url("handover/"))
        self.assertEqual(self.claim(token, secret).status_code, 409)

    def test_opening_it_again_keeps_the_link_already_sent(self):
        first = self.open_handover()
        self.advance(days=2)
        self.assertEqual(self.open_handover(), first)

    def test_guests_and_the_owner_cannot_take_it(self):
        token, secret = self.open_handover()
        self.assertEqual(
            self.claim(token, secret, who=self.profile).data["code"], "own_bike"
        )
        self.client.logout()
        res = self.client.post(f"/api/pass/{token}/claim/", {"secret": secret})
        self.assertIn(res.status_code, (401, 403))

    def test_afterwards_the_page_only_says_that_it_happened(self):
        token, secret = self.open_handover()
        self.claim(token, secret)
        self.client.logout()
        data = self.client.get(f"/api/pass/{token}/").data
        self.assertEqual((data["state"], data["sheet"]), ("handed_over", None))
        self.bike.refresh_from_db()
        self.assertTrue(self.bike.retired)

    def test_a_sale_that_fell_through_gets_a_new_link(self):
        token, _secret = self.open_handover()
        self.take()
        self.login(self.profile)
        fresh = self.publish()
        self.assertNotEqual(fresh, token)
        self.assertEqual(self.client.get(f"/api/pass/{fresh}/").data["state"], "open")

    # ── Der Käufer sieht dasselbe Rad ────────────────────────────────────────────

    def _wear(self, bike: Bike) -> dict:
        ledger = RideLedger.for_bike(bike.pk)
        fields = ("wear_km", "weather_wear_km", "wear_basis", "warn_status_overall")
        return {
            (c.slot.template.name, c.brand, c.status): {
                key: compute_wear(c, ledger)[key] for key in fields
            }
            for c in Component.objects.filter(slot__bike=bike).select_related(
                "slot__template"
            )
        }

    def test_wear_is_the_same_as_before(self):
        self.own_ride(1700, weather=RAINY)
        self.check(self.chain, measure_kind="chain_wear", measure_value=0.5)
        self.own_ride(700, weather=RAINY)
        self.post(f"{P}/intervals/{self.oil.id}/log/")
        self.own_ride(260)
        self.add_part(
            self.slot_of(self.wheel, self.tire_front), "Pirelli", prior_km=500
        )
        self.post(f"{P}/components/{self.tire.id}/retire/")
        self.own_ride(20)
        WeatherWearService.recompute_bike(self.bike)
        before = self._wear(self.bike)
        self.oil.refresh_from_db()
        oil = self.oil.status()

        taken = self.take()
        self.assertEqual(self._wear(taken), before)
        self.assertEqual(oil, WarnLevel.WARN)
        copy = MaintenanceInterval.objects.get(bike=taken, label="Kette ölen")
        self.assertEqual(copy.status(), oil)
        self.assertEqual(copy.km_since_done(), 280)

        # Auch nachdem der Käufer losgefahren ist und neu gerechnet wurde.
        WeatherWearService.recompute_bike(taken)
        self.assertEqual(self._wear(taken), before)
        self.ride(50, bike=taken, source=RideSource.RECORDER)
        WeatherWearService.recompute_bike(taken)
        chain = Component.objects.get(slot__bike=taken, slot__template=self.chain_t)
        self.assertEqual(
            compute_wear(chain)["wear_km"],
            before["Kette", "KMC", "mounted"]["wear_km"] + 50,
        )

    def test_rides_stay_with_the_seller(self):
        self.own_ride(100)
        taken = self.take()
        self.assertEqual(taken.rides.count(), 0)
        self.assertEqual(self.bike.rides.count(), 1)

    def test_history_comes_along_with_its_dates_but_without_notes(self):
        self.check(self.tire, condition_pct=80, note="privat")
        self.advance(days=40)
        taken = self.take()
        check = ComponentCheck.objects.get(component__slot__bike=taken)
        original = ComponentCheck.objects.get(component=self.tire)
        self.assertEqual(check.created_at, original.created_at)
        self.assertEqual(check.note, "")
        events = self.client.get(f"{P}/bikes/{taken.pk}/history/").data["events"]
        self.assertEqual(events[0]["kind"], "handed_over")
        checked = next(e for e in events if e["kind"] == "checked")
        self.assertTrue(checked["on_time"])

    def test_the_next_pass_tells_of_the_last_one(self):
        taken = self.take()
        sheet = self.client.get(f"{P}/bikes/{taken.pk}/pass/").data["sheet"]
        self.assertEqual(sheet["handovers"], [self.today().isoformat()])

    def test_cellar_only_comes_along_when_it_was_offered(self):
        self.assembly(
            self.front_group, "Carbon", self.tire_front, "Vittoria", activate=False
        )
        taken = self.take()
        self.assertFalse(taken.assemblies.filter(name="Carbon").exists())

        self.login(self.profile)
        self.client.patch(self.url(), {"with_cellar": True}, format="json")
        taken = self.take()
        carbon = taken.assemblies.get(name="Carbon")
        self.assertEqual(carbon.status, AssemblyStatus.PARKED)

    def test_links_between_wheels_point_to_the_copies(self):
        rear = self.assembly(self.rear_group, "Alu", self.tire_rear, "Conti")
        self.wheel.linked_assemblies.add(rear)
        taken = self.take()
        front = taken.assemblies.get(group=self.front_group)
        self.assertEqual([a.bike_id for a in front.linked_assemblies.all()], [taken.pk])

    def test_own_templates_become_the_buyers(self):
        mine = ComponentTemplate.objects.create(
            name="Schutzblech",
            owner=self.profile,
            is_system=False,
            category="accessories",
            notes="privat",
        )
        slot = ComponentSlot.objects.create(bike=self.bike, template=mine)
        Component.objects.create(slot=slot, brand="SKS")
        taken = self.take()
        copy = taken.slots.get(template__name="Schutzblech").template
        self.assertEqual((copy.owner, copy.notes), (self.buyer, ""))

    # ── Nichts aus Strava ────────────────────────────────────────────────────────

    def test_strava_km_arrive_as_unknown_not_as_zero(self):
        self.ride(2900)
        taken = self.take()
        chain = Component.objects.get(slot__bike=taken, slot__template=self.chain_t)
        self.assertIsNone(chain.prior_km)
        self.assertIsNone(chain.weather_wear_km)
        wear = compute_wear(chain)
        self.assertEqual(wear["warn_status_overall"], "unknown")
        self.assertTrue(wear["km_gap"])
        everything = json.dumps(account_data(self.buyer), default=str)
        self.assertIn("KMC", everything)
        self.assertNotIn("2900", everything)

    def test_first_check_by_the_buyer_starts_the_count(self):
        self.ride(2900)
        self.check(self.chain, measure_kind="chain_wear", measure_value=0)
        self.advance(days=1)
        taken = self.take()
        chain = Component.objects.get(slot__bike=taken, slot__template=self.chain_t)
        self.assertEqual(compute_wear(chain)["warn_status_overall"], "unknown")

        self.advance(hours=1)
        self.check(chain, measure_kind="chain_wear", measure_value=0)
        # Mindestens ein Drittel ist noch da, mehr weiß die Lehre nicht.
        self.assertEqual(chain.checks.first().condition_pct, 33)
        self.ride(100, bike=taken, source=RideSource.RECORDER)
        wear = compute_wear(Component.objects.get(pk=chain.pk))
        self.assertEqual(wear["warn_status_overall"], "ok")
        self.assertEqual(wear["wear_basis"]["used"], 100)

    def test_unknown_km_raise_no_alarm_by_mail(self):
        self.ride(9000)
        taken = self.take()
        self.assertEqual(get_new_component_warnings(self.buyer, taken), [])

    def test_a_worn_part_stays_worn(self):
        """Gemessen ist gemessen, auch ohne km."""
        self.ride(2900)
        self.check(self.tire, measure_kind="estimate", condition_pct=0)
        self.advance(days=1)
        taken = self.take()
        tire = Component.objects.get(slot__bike=taken, slot__template=self.tire_front)
        self.assertEqual(compute_wear(tire)["warn_status_overall"], "critical")


class ExportTests(PassScenario):
    def test_the_pass_is_part_of_the_export(self):
        self.client.patch(self.url(), {"declared_km": 8200}, format="json")
        self.open_handover()
        data = account_data(self.profile)
        self.assertEqual(data["bike_passes"][0]["declared_km"], 8200)
        self.assertNotIn("handover_nonce", data["bike_passes"][0])
        self.assertEqual(data["bikes"][0]["frame_number"], "WOW0123 4821")
