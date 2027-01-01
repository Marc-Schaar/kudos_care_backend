"""
Fahrzeit, Höhenmeter und Leistung (`api/ride_figures.py`), ihr Nachfüllen an vorhandenen
Fahrten und das Übertragen von Änderungen an Strava (`strava_upload.push_ride_edit`).
"""

from datetime import datetime
from datetime import timezone as dt_timezone
from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import call_command
from django.test import SimpleTestCase

from app_dashboard.api.ride_figures import figures_from_strava, measure
from app_dashboard.api.ride_files import _fit_figures, parse_ride_file
from app_dashboard.api.services import StravaImportService
from app_dashboard.models import Ride, RideSource, RideStream
from app_dashboard.ride_file_samples import BONN_TRACK, make_gpx, make_tcx
from app_dashboard.test_strava_roundtrip import START, StravaTestCase, response
from app_maintenance.api.services import build_ride_wear_impact_prompt
from app_maintenance.models import Bike

FIGURES = {
    "moving_time": 800,
    "total_elevation_gain": 412.0,
    "average_watts": 187.4,
    "device_watts": True,
    "map": {"summary_polyline": "_p~iF~ps|U_ulLnnqC_mqNvxq`@"},
}


class MeasureTests(SimpleTestCase):
    def test_a_pause_with_running_recording_does_not_count(self):
        offsets = list(range(0, 301))
        # 100 s Fahrt, 100 s an der Ampel, 100 s Fahrt, je 8 m/s.
        distance = [8.0 * (min(t, 100) + max(0, t - 200)) for t in offsets]
        self.assertEqual(measure(offsets, distance=distance)["moving_time"], 200)

    def test_a_pause_without_points_does_not_count(self):
        # Das Gerät hält an: zwischen 100 s und 700 s fehlt alles.
        offsets = list(range(0, 101)) + list(range(700, 801))
        distance = [8.0 * t for t in range(0, 101)] + [
            800.0 + 8.0 * t for t in range(0, 101)
        ]
        self.assertEqual(measure(offsets, distance=distance)["moving_time"], 200)

    def test_speed_is_used_without_distance(self):
        offsets = list(range(0, 201))
        velocity = [8.0 if t <= 100 else 0.0 for t in offsets]
        self.assertEqual(measure(offsets, velocity=velocity)["moving_time"], 100)

    def test_noise_does_not_climb(self):
        noise = [100 + (1.5 if i % 2 else 0) for i in range(500)]
        self.assertEqual(measure(range(500), altitude=noise)["ascent_m"], 0)
        hills = [100, 110, 120, 105, 125]
        self.assertEqual(measure(range(5), altitude=hills)["ascent_m"], 40)

    def test_watts_average_counts_coasting_but_not_pauses(self):
        offsets = list(range(0, 201))
        distance = [8.0 * min(t, 100) for t in offsets]
        watts = [200 if t <= 50 else 0 for t in offsets]
        self.assertEqual(
            measure(offsets, distance=distance, watts=watts)["avg_watts"], 100
        )

    def test_nothing_measured_stays_unknown(self):
        self.assertEqual(
            measure([0, 1, 2], watts=[0, 0, None]),
            {"moving_time": None, "ascent_m": None, "avg_watts": None},
        )


class StravaFiguresTests(SimpleTestCase):
    def test_estimated_power_is_left_out(self):
        self.assertEqual(figures_from_strava(FIGURES)["avg_watts"], 187.4)
        estimated = {**FIGURES, "device_watts": False}
        self.assertIsNone(figures_from_strava(estimated)["avg_watts"])

    def test_manual_activity_has_no_ascent(self):
        manual = {"moving_time": 0, "total_elevation_gain": 0.0, "map": None}
        self.assertEqual(
            figures_from_strava(manual),
            {"moving_time": None, "ascent_m": None, "avg_watts": None},
        )


class FileFiguresTests(SimpleTestCase):
    def test_gpx_without_distance_uses_the_track(self):
        figures = parse_ride_file(make_gpx(START)).figures
        self.assertEqual(figures["moving_time"], 900)
        self.assertEqual(figures["ascent_m"], 0)
        self.assertIsNone(figures["avg_watts"])

    def test_tcx_distance(self):
        self.assertEqual(parse_ride_file(make_tcx(START)).figures["moving_time"], 900)

    def test_tcx_without_movement_uses_the_lap_time(self):
        """Acht Sekunden ausprobiert und sieben Minuten gestanden: acht Sekunden Fahrzeit."""
        here = [BONN_TRACK[0]] * 3
        content = make_tcx(START, points=here, step_s=230, lap_distance=8.0)
        content = content.replace(b"<DistanceMeters>500.0<", b"<DistanceMeters>8.0<")
        content = content.replace(b"<DistanceMeters>1000.0<", b"<DistanceMeters>8.0<")
        content = content.replace(b"Seconds>900<", b"Seconds>8<")
        ride = parse_ride_file(content)
        self.assertEqual(ride.elapsed_s, 460)
        self.assertEqual(ride.figures["moving_time"], 8)

    def test_fit_session_values(self):
        class Frame:
            values = {"total_moving_time": 840.5, "total_ascent": 0, "avg_power": 0}

            def has_field(self, name):
                return name in self.values

            def get_value(self, name, fallback=None):
                return self.values.get(name, fallback)

        # 0 Watt heißt „kein Leistungsmesser“, 0 Höhenmeter heißt flach.
        self.assertEqual(_fit_figures(Frame()), {"moving_time": 840.5, "ascent_m": 0.0})


class FillInTests(StravaTestCase):
    def sync(self, **extra):
        with (
            patch(
                "app_dashboard.api.services.StravaStreamService.fetch_activity_streams",
                return_value=None,
            ),
            patch("app_dashboard.api.services.enrich_ride"),
        ):
            return StravaImportService.sync_activity_to_db(
                self.activity(**extra), self.profile
            )

    def test_import_stores_the_figures(self):
        ride = self.sync(**FIGURES)
        self.assertEqual(
            (ride.moving_time, ride.ascent_m, ride.avg_watts), (800, 412.0, 187.4)
        )

    def test_next_sync_fills_only_empty_fields(self):
        ride = self.sync()
        other = Bike.objects.create(athlete=self.profile, name="Winterrad")
        Ride.objects.filter(pk=ride.pk).update(
            name="Umbenannt", bike=other, moving_time=700
        )
        self.assertIsNone(self.sync(**FIGURES, name="Von Strava"))

        ride.refresh_from_db()
        self.assertEqual((ride.name, ride.bike), ("Umbenannt", other))
        self.assertEqual((ride.moving_time, ride.ascent_m), (700, 412.0))

    def test_own_linked_rides_take_nothing_from_strava(self):
        ride = self.local_ride(with_file=False, strava_id=555)
        self.sync(**FIGURES)
        ride.refresh_from_db()
        self.assertIsNone(ride.ascent_m)

    def test_known_ride_costs_no_extra_queries(self):
        self.sync(**FIGURES)
        with self.assertNumQueries(1):
            self.sync(**FIGURES)

    def test_backfill_reads_file_and_stream_but_not_strava(self):
        from_file = self.local_ride()
        from_stream = self.local_ride(with_file=False)
        RideStream.objects.create(
            ride=from_stream,
            latlngs=[],
            time_series=list(range(101)),
            distance=[8.0 * t for t in range(101)],
        )
        strava = self.local_ride(source=RideSource.STRAVA, strava_id=9)

        call_command("backfill_ride_figures", "--dry-run", stdout=StringIO())
        from_file.refresh_from_db()
        self.assertIsNone(from_file.moving_time)

        call_command("backfill_ride_figures", stdout=StringIO())
        times = {r.pk: r.moving_time for r in Ride.objects.filter(athlete=self.profile)}
        self.assertEqual(
            times, {from_file.pk: 900, from_stream.pk: 100, strava.pk: None}
        )

    def test_detail_hides_ascent_on_the_trainer(self):
        ride = self.local_ride(with_file=False, ascent_m=300, moving_time=850)
        url = f"/api/activities/{ride.pk}/"
        data = self.client.get(url).data
        self.assertEqual((data["ascent_m"], data["moving_time"]), (300, 850))
        Ride.objects.filter(pk=ride.pk).update(indoor="direct")
        self.assertIsNone(self.client.get(url).data["ascent_m"])


@patch("app_dashboard.api.strava_upload.strava_request")
class EditOnStravaTests(StravaTestCase):
    def patch_ride(self, ride, **data):
        return self.client.patch(f"/api/activities/{ride.pk}/", data, format="json")

    def imported(self) -> Ride:
        return self.local_ride(source=RideSource.STRAVA, strava_id=555)

    def test_name_bike_and_trainer_go_to_strava(self, strava):
        strava.return_value = response()
        res = self.patch_ride(self.imported(), name="Neu", bike=None, indoor="direct")

        self.assertEqual(res.data["strava_update"], "done")
        self.assertEqual(strava.call_args.args[1], "PUT")
        self.assertTrue(strava.call_args.args[2].endswith("/activities/555"))
        self.assertEqual(
            strava.call_args.kwargs["json"],
            {"name": "Neu", "gear_id": "none", "trainer": True},
        )

    def test_bike_without_strava_twin(self, strava):
        strava.return_value = response()
        own = Bike.objects.create(athlete=self.profile, name="Nur in Kudos")
        ride = self.imported()
        res = self.patch_ride(ride, bike=own.pk)

        self.assertEqual(res.data["strava_update"], "bike_unknown")
        strava.assert_not_called()
        ride.refresh_from_db()
        self.assertEqual(ride.bike, own)

    def test_kudos_keeps_the_change_when_strava_does_not(self, strava):
        ride = self.imported()
        for effect in (requests.ConnectionError(), [response(404)]):
            strava.side_effect = effect
            res = self.patch_ride(ride, name="Neu")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.data["strava_update"], "failed")
        ride.refresh_from_db()
        self.assertEqual(ride.name, "Neu")
        # Derselbe Request noch einmal ist der erneute Versuch.
        strava.side_effect = [response()]
        self.assertEqual(
            self.patch_ride(ride, name="Neu").data["strava_update"], "done"
        )

    def test_without_permission_nothing_is_sent(self, strava):
        self.profile.strava.scope = "activity:read_all"
        self.profile.strava.save()
        res = self.patch_ride(self.imported(), name="Neu")
        self.assertEqual(res.data["strava_update"], "scope_missing")
        strava.assert_not_called()

    def test_ride_that_is_not_on_strava(self, strava):
        res = self.patch_ride(self.local_ride(with_file=False), name="Neu")
        self.assertIsNone(res.data["strava_update"])
        strava.assert_not_called()

    def test_positions_do_not_touch_strava(self, strava):
        res = self.patch_ride(self.imported(), aero_positions=[])
        self.assertIsNone(res.data["strava_update"])
        strava.assert_not_called()


class JointTextPromptTests(SimpleTestCase):
    def prompt(self, **fields) -> str:
        ride = Ride(
            name="Regenrunde",
            start_date=datetime(2026, 7, 1, tzinfo=dt_timezone.utc),
            **fields,
        )
        return build_ride_wear_impact_prompt(ride, {"distance_km": 40.0})[1]

    def test_knows_the_ride_and_leaves_out_what_is_unknown(self):
        prompt = self.prompt(
            elapsed_time=6000, moving_time=5400, weather_data={"avg_headwind": 4.2}
        )
        self.assertIn("Fahrzeit: 90 Minuten", prompt)
        self.assertIn("negativ = Rückenwind): 4 km/h", prompt)
        for missing in ("Höhenmeter", "Leistung", "None"):
            self.assertNotIn(missing, prompt)

    def test_trainer_ride(self):
        prompt = self.prompt(indoor="direct", ascent_m=500)
        self.assertIn("Auf der Rolle gefahren", prompt)
        self.assertNotIn("Höhenmeter", prompt)
