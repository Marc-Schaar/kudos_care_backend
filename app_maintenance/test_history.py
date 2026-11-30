"""
Der Verlauf eines Rads (`GET maintenance/bikes/<id>/history/`, `api/history.py`).

Kernfall ist der Laufradwechsel: die Teile auf dem Laufrad bekommen dabei neue
Nutzungszeiträume, im Verlauf darf trotzdem kein "eingebaut" für sie stehen, nur das
Aufziehen des Satzes.
"""

from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from app_auth.models import StravaProfile

from .models import (
    AssemblyStatus,
    AssemblyUsagePeriod,
    Bike,
    BikeAssembly,
    BikeType,
    Component,
    ComponentCategory,
    ComponentCheck,
    ComponentGroup,
    ComponentSlot,
    ComponentTemplate,
    ComponentUsagePeriod,
    GroupKind,
    MaintenanceInterval,
    MaintenanceLog,
)


def _moment(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 12, tzinfo=dt_timezone.utc)


class BikeHistoryTests(APITestCase):
    def setUp(self) -> None:
        self.user = get_user_model().objects.create_user(username="hist", password="pw")
        self.profile = StravaProfile.objects.create(
            user=self.user,
            strava_athlete_id=82001,
            access_token="t",
            refresh_token="r",
            expires_at=0,
        )
        self.bike = Bike.objects.create(
            athlete=self.profile,
            strava_bike_id="h1",
            name="Gravel",
            bike_type=BikeType.GRAVEL,
        )
        self.client.force_login(self.user)
        session = self.client.session
        session["strava_athlete_id"] = self.profile.strava_athlete_id
        session.save()

        self.drive = ComponentGroup.objects.create(
            name="Antrieb", category=ComponentCategory.DRIVETRAIN, kind=GroupKind.AREA
        )
        self.wheel = ComponentGroup.objects.create(
            name="Laufrad hinten",
            category=ComponentCategory.WHEELS,
            kind=GroupKind.ASSEMBLY,
        )
        self.chain_t = ComponentTemplate.objects.create(
            name="Kette",
            category=ComponentCategory.DRIVETRAIN,
            group=self.drive,
            warn_km=2000,
        )
        self.tire_t = ComponentTemplate.objects.create(
            name="Reifen hinten",
            category=ComponentCategory.WHEELS,
            group=self.wheel,
            warn_km=4000,
        )
        self.today = date.today()

    def _get(self, bike: Bike | None = None):
        return self.client.get(
            reverse("bike-history", kwargs={"pk": (bike or self.bike).pk})
        )

    def _drive_with_chain(self, installed: date) -> tuple[BikeAssembly, Component]:
        assembly = BikeAssembly.objects.create(
            bike=self.bike, group=self.drive, status=AssemblyStatus.ACTIVE
        )
        slot = ComponentSlot.objects.create(
            bike=self.bike, assembly=assembly, template=self.chain_t
        )
        chain = Component.objects.create(
            slot=slot, brand="KMC", model_name="X11", installed_at=installed
        )
        return assembly, chain

    def test_lists_install_check_and_care_newest_first(self) -> None:
        assembly, chain = self._drive_with_chain(self.today - timedelta(days=100))
        ComponentCheck.objects.create(
            component=chain,
            checked_at=self.today - timedelta(days=20),
            condition_pct=70,
            note="noch gut",
        )
        interval = MaintenanceInterval.objects.create(
            bike=self.bike, assembly=assembly, label="Kette ölen", interval_km=300
        )
        MaintenanceLog.objects.create(
            interval=interval, done_at=self.today - timedelta(days=5)
        )

        res = self._get()
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        events = res.data["events"]
        self.assertEqual([e["kind"] for e in events], ["done", "checked", "installed"])
        self.assertEqual(events[0]["title"], "Kette ölen")
        self.assertEqual(events[0]["where"], "Antrieb")
        self.assertEqual(events[1]["title"], "KMC X11")
        self.assertEqual(events[1]["condition_pct"], 70)
        self.assertEqual(events[1]["note"], "noch gut")
        self.assertEqual(events[2]["date"], self.today - timedelta(days=100))
        self.assertEqual(events[2]["assembly_id"], assembly.id)

    def test_wheel_switch_is_one_event_not_part_installs(self) -> None:
        """Der Reifen bekommt beim Wechsel neue Zeiträume, eingebaut wurde er nur einmal."""
        # Geparkt angelegt: eine aktive Baugruppe legt sich ihren Zeitraum selbst an,
        # hier sollen die Zeiträume genau so liegen, wie der Test sie vorgibt.
        summer = BikeAssembly.objects.create(
            bike=self.bike,
            group=self.wheel,
            name="Sommer",
            status=AssemblyStatus.PARKED,
        )
        slot = ComponentSlot.objects.create(
            bike=self.bike, assembly=summer, template=self.tire_t
        )
        tire = Component.objects.create(
            slot=slot, brand="Schwalbe", installed_at=self.today - timedelta(days=60)
        )
        parked_on = self.today - timedelta(days=30)
        back_on = self.today - timedelta(days=10)
        for start, end in [
            (self.today - timedelta(days=60), parked_on),
            (back_on, None),
        ]:
            AssemblyUsagePeriod.objects.create(
                assembly=summer,
                started_at=_moment(start),
                ended_at=_moment(end) if end else None,
            )
            ComponentUsagePeriod.objects.create(
                component=tire,
                started_at=_moment(start),
                ended_at=_moment(end) if end else None,
            )

        events = self._get().data["events"]
        installed = [e for e in events if e["kind"] == "installed"]
        self.assertEqual(len(installed), 1)
        self.assertEqual(
            [(e["kind"], e["date"]) for e in events if e["title"] == "Sommer"],
            [
                ("mounted", back_on),
                ("parked", parked_on),
                ("mounted", self.today - timedelta(days=60)),
            ],
        )

    def test_same_day_lists_the_set_before_its_parts(self) -> None:
        day = self.today - timedelta(days=3)
        # Geparkt angelegt: eine aktive Baugruppe legt sich ihren Zeitraum selbst an,
        # hier sollen die Zeiträume genau so liegen, wie der Test sie vorgibt.
        summer = BikeAssembly.objects.create(
            bike=self.bike,
            group=self.wheel,
            name="Sommer",
            status=AssemblyStatus.PARKED,
        )
        slot = ComponentSlot.objects.create(
            bike=self.bike, assembly=summer, template=self.tire_t
        )
        Component.objects.create(slot=slot, brand="Schwalbe", installed_at=day)
        AssemblyUsagePeriod.objects.create(assembly=summer, started_at=_moment(day))

        self.assertEqual(
            [e["kind"] for e in self._get().data["events"]], ["mounted", "installed"]
        )

    def test_retiring_a_set_is_not_also_a_park(self) -> None:
        retired_on = self.today - timedelta(days=2)
        winter = BikeAssembly.objects.create(
            bike=self.bike,
            group=self.wheel,
            name="Winter",
            status=AssemblyStatus.RETIRED,
            retired_at=retired_on,
        )
        AssemblyUsagePeriod.objects.create(
            assembly=winter,
            started_at=_moment(self.today - timedelta(days=40)),
            ended_at=_moment(retired_on),
        )

        kinds = [e["kind"] for e in self._get().data["events"]]
        self.assertEqual(kinds, ["assembly_retired", "mounted"])

    def test_area_periods_are_not_mounts(self) -> None:
        """Einen Bereich zieht man nicht am Stück auf, seine Zeiträume bleiben stumm."""
        assembly, _ = self._drive_with_chain(self.today - timedelta(days=10))
        # Aktiv angelegt, also mit eigenem Zeitraum.
        self.assertTrue(assembly.periods.exists())
        self.assertEqual([e["kind"] for e in self._get().data["events"]], ["installed"])

    def test_retired_part_appears_with_its_date(self) -> None:
        _, chain = self._drive_with_chain(self.today - timedelta(days=200))
        chain.status = "retired"
        chain.retired_at = self.today - timedelta(days=1)
        chain.save()
        events = self._get().data["events"]
        self.assertEqual(events[0]["kind"], "retired")
        self.assertEqual(events[0]["date"], self.today - timedelta(days=1))

    def test_query_count_does_not_grow_with_events(self) -> None:
        assembly, chain = self._drive_with_chain(self.today - timedelta(days=50))
        for days in range(1, 6):
            ComponentCheck.objects.create(
                component=chain, checked_at=self.today - timedelta(days=days)
            )
        with CaptureQueriesContext(connection) as few:
            self._get()
        for days in range(6, 30):
            ComponentCheck.objects.create(
                component=chain, checked_at=self.today - timedelta(days=days)
            )
            slot = ComponentSlot.objects.create(
                bike=self.bike,
                assembly=assembly,
                template=ComponentTemplate.objects.create(
                    name=f"Teil {days}",
                    category=ComponentCategory.DRIVETRAIN,
                    group=self.drive,
                ),
            )
            Component.objects.create(
                slot=slot, installed_at=self.today - timedelta(days=days)
            )
        with CaptureQueriesContext(connection) as many:
            self._get()
        self.assertEqual(len(few.captured_queries), len(many.captured_queries))

    def test_empty_bike_has_empty_history(self) -> None:
        res = self._get()
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["events"], [])

    def test_foreign_bike_is_404(self) -> None:
        other_user = get_user_model().objects.create_user(
            username="other", password="pw"
        )
        other = StravaProfile.objects.create(
            user=other_user,
            strava_athlete_id=82002,
            access_token="t",
            refresh_token="r",
            expires_at=0,
        )
        foreign = Bike.objects.create(athlete=other, strava_bike_id="h2", name="Fremd")
        self.assertEqual(self._get(foreign).status_code, status.HTTP_404_NOT_FOUND)

    def test_requires_login(self) -> None:
        self.client.logout()
        self.assertIn(
            self._get().status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )
