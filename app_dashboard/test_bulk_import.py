"""
Viele alte Fahrten mitbringen (`api/bulk_import.py`, `api/ride_sport.py`,
`ride_source.py`) und die schlanke Fahrtenliste (`api/ride_outline.py`).
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.gis.geos import LineString
from django.core.files.base import ContentFile
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework import status

from app_dashboard import ride_source
from app_dashboard.api import bulk_import
from app_dashboard.api.ride_files import RideFileError, parse_ride_file
from app_dashboard.api.ride_outline import outline
from app_dashboard.api.ride_sport import CYCLING, OTHER, UNKNOWN, kind_of
from app_dashboard.models import IndoorMount, Ride, RideSource, RideStream
from app_dashboard.ride_file_samples import make_fit, make_gpx, make_tcx
from app_dashboard.test_ride_import import SUMMER, RideImportTestCase

RUNNING, BIKING, E_BIKING = 1, 2, 21
VIRTUAL = 58
MONITORING_FILE = 32


class RideSportTests(SimpleTestCase):
    def test_what_devices_and_apps_write(self):
        for sport, kind in {
            "cycling": CYCLING,
            "e_biking": CYCLING,
            "Biking": CYCLING,
            "road_biking": CYCLING,
            "gravel_cycling": CYCLING,
            "virtual_ride": CYCLING,
            "EBikeRide": CYCLING,
            "Ride": CYCLING,
            "1": CYCLING,
            "Radfahren": CYCLING,
            "ciclismo": CYCLING,
            "running": OTHER,
            "Running": OTHER,
            "9": OTHER,
            "motorcycling": OTHER,
            "horseback_riding": OTHER,
            "hiking": OTHER,
            "generic": UNKNOWN,
            "Other": UNKNOWN,
            "": UNKNOWN,
            None: UNKNOWN,
        }.items():
            with self.subTest(sport=sport):
                self.assertEqual(kind_of(sport), kind)

    def test_read_from_all_three_formats(self):
        for content in (
            make_fit(SUMMER, sport=RUNNING),
            make_gpx(SUMMER, sport="running"),
            make_tcx(SUMMER, sport="Running"),
        ):
            self.assertEqual(parse_ride_file(content).sport, OTHER)
        self.assertEqual(parse_ride_file(make_fit(SUMMER, sport=2)).sport, CYCLING)
        self.assertEqual(parse_ride_file(make_gpx(SUMMER)).sport, UNKNOWN)

    def test_a_night_of_sleep_is_no_activity(self):
        content = make_fit(SUMMER, file_type=MONITORING_FILE, session=False)
        with self.assertRaises(RideFileError) as ctx:
            parse_ride_file(content)
        self.assertEqual(ctx.exception.code, "not_an_activity")


class SingleImportTests(RideImportTestCase):
    def test_a_run_is_refused_until_someone_insists(self):
        run = make_fit(SUMMER, sport=RUNNING)

        res = self.upload(run, "lauf.fit")

        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data["code"], "not_cycling")
        self.assertFalse(Ride.objects.exists())
        res = self.upload(run, "lauf.fit", any_sport="true")
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

    def test_a_virtual_ride_has_no_place(self):
        """Zwift schreibt Koordinaten aus Watopia, das liegt bei den Salomonen."""
        res = self.upload(
            make_fit(SUMMER, sport=BIKING, sub_sport=VIRTUAL), "zwift.fit"
        )

        ride = Ride.objects.get(pk=res.data["id"])
        self.assertEqual(ride.indoor, IndoorMount.DIRECT)
        self.assertIsNone(ride.start_latlng)

    def test_what_the_client_says_wins_over_the_file(self):
        res = self.upload(
            make_fit(SUMMER, sport=BIKING, sub_sport=VIRTUAL), "x.fit", indoor=""
        )

        self.assertEqual(Ride.objects.get(pk=res.data["id"]).indoor, "")


class BulkImportTests(RideImportTestCase):
    def setUp(self):
        super().setUp()
        for target, attr in (
            ("app_dashboard.api.tasks.settle_bulk_import.apply_async", "settle"),
            ("app_dashboard.api.services.WeatherService.get_historical_weather", "sky"),
            ("app_dashboard.api.tasks.backfill_ride_weather.delay", "backfill"),
        ):
            started = patch(target)
            setattr(self, attr, started.start())
            self.addCleanup(started.stop)
        self.profile.weather_consent_at = timezone.now()
        self.profile.save()

    def bring(self, days=0, **fields):
        content = make_fit(SUMMER - timedelta(days=days), sport=BIKING)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.upload(
                content, "x.fit", bulk="true", bike=self.bike.pk, **fields
            )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        return Ride.objects.get(pk=res.data["id"])

    def test_only_stores_and_orders_the_rest_for_later(self):
        ride = self.bring()

        self.assertEqual(ride.source, RideSource.FILE)
        self.assertTrue(RideStream.objects.filter(ride=ride).exists())
        self.sky.assert_not_called()
        self.recompute.assert_not_called()
        self.settle.assert_called_once_with(
            (self.profile.pk, ride.pk), countdown=bulk_import.SETTLE_AFTER_S
        )

    def test_never_goes_to_strava(self):
        self.profile.auto_upload_to_strava = True
        self.profile.save()
        with patch("app_dashboard.api.views.queue_upload") as queued:
            self.bring(upload_to_strava="true")
        queued.assert_not_called()

    def test_only_the_last_one_settles(self):
        first, last = self.bring(days=2), self.bring(days=1)

        self.assertEqual(
            bulk_import.settle(self.profile.pk, first.pk),
            "überholt",
        )
        self.recompute.assert_not_called()

        with self.captureOnCommitCallbacks(execute=True):
            outcome = bulk_import.settle(self.profile.pk, last.pk)
        self.assertEqual(outcome, "fertig")
        self.recompute.assert_called_once_with(self.bike.pk)
        self.backfill.assert_called_once_with(self.profile.pk)

    def test_waits_for_a_weather_run_that_does_not_know_the_new_rides(self):
        self.profile.weather_backfill_at = timezone.now()
        self.profile.save()
        ride = self.bring()

        self.assertEqual(
            bulk_import.settle(self.profile.pk, ride.pk), "wetter läuft noch"
        )

    def test_without_consent_no_weather(self):
        self.profile.weather_consent_at = None
        self.profile.save()
        ride = self.bring()

        self.assertEqual(bulk_import.settle(self.profile.pk, ride.pk), "fertig")
        self.backfill.assert_not_called()


class ImportCheckTests(RideImportTestCase):
    def check(self, rides):
        return self.client.post(
            "/api/activities/import/check/", {"rides": rides}, format="json"
        )

    def item(self, start=SUMMER, distance_m=2600.0, external_id=None):
        return {
            "external_id": str(external_id or uuid.uuid4()),
            "start": start.isoformat(),
            "distance_m": distance_m,
        }

    def test_finds_rides_by_id_and_by_start_and_length(self):
        ext = uuid.uuid4()
        self.upload(make_fit(SUMMER), "x.fit", external_id=str(ext))
        same = self.item(SUMMER + timedelta(minutes=12), external_id=ext)
        near = self.item(SUMMER + timedelta(seconds=90), distance_m=2550.0)
        longer = self.item(SUMMER, distance_m=9000.0)
        other_day = self.item(SUMMER - timedelta(days=1))

        res = self.check([same, near, longer, other_day])

        self.assertEqual(res.data["known"], [same["external_id"], near["external_id"]])

    def test_somebody_elses_rides_stay_unknown(self):
        from app_auth.testing import make_profile

        self.upload(make_fit(SUMMER), "x.fit")
        self.client.force_login(make_profile(email="andere@example.com").user)

        self.assertEqual(self.check([self.item()]).data["known"], [])

    def test_is_private_and_has_a_limit(self):
        self.assertEqual(
            self.check([self.item()] * 501).status_code, status.HTTP_400_BAD_REQUEST
        )
        self.client.logout()
        self.assertIn(
            self.check([self.item()]).status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

    def test_many_rides_need_few_queries(self):
        found = [
            {"external_id": uuid.uuid4(), "start": SUMMER - timedelta(days=i)}
            for i in range(200)
        ]
        with self.assertNumQueries(2):
            bulk_import.already_here(self.profile, found)


class ThinTests(SimpleTestCase):
    def stream(self, count):
        return {
            "latlng": {"data": [[50.0, 7.0 + i / 1e5] for i in range(count)]},
            "time": {"data": list(range(count))},
            "watts": {"data": [200] * count},
        }

    def test_keeps_the_ends_and_the_rows_together(self):
        thinned = bulk_import.thin(self.stream(14_400))

        times = thinned["time"]["data"]
        self.assertLessEqual(len(times), bulk_import.MAX_STREAM_POINTS)
        self.assertEqual((times[0], times[-1]), (0, 14_399))
        self.assertEqual(len(thinned["latlng"]["data"]), len(times))
        self.assertAlmostEqual(
            thinned["latlng"]["data"][5][1], 7.0 + times[5] / 1e5, places=9
        )

    def test_leaves_short_and_placeless_rides_alone(self):
        short = self.stream(100)
        self.assertEqual(bulk_import.thin(short), short)
        self.assertIsNone(bulk_import.thin(None))
        indoor = {**self.stream(5000), "latlng": {"data": []}}
        self.assertEqual(bulk_import.thin(indoor)["latlng"]["data"], [])


class RideSourceTests(RideImportTestCase):
    def test_is_packed_and_reads_back_unchanged(self):
        content = make_gpx(SUMMER)
        res = self.upload(content)

        ride = Ride.objects.get(pk=res.data["id"])
        self.assertTrue(ride.source_file.name.endswith(".gpx.gz"))
        self.assertLess(ride.source_file.size, len(content))
        self.assertEqual(ride_source.read(ride), (content, "gpx"))

    def test_older_files_lie_there_unpacked(self):
        ride = Ride.objects.create(athlete=self.profile, name="Alt")
        ride.source_file.save("fahrt.tcx", ContentFile(make_tcx(SUMMER)))

        self.assertEqual(ride_source.read(ride), (make_tcx(SUMMER), "tcx"))


class RideListTests(RideImportTestCase):
    def test_the_list_carries_only_the_shape(self):
        long_way = LineString(
            [(7.0 + i / 500, 50.7 + (i % 7) / 1000) for i in range(300)], srid=4326
        )
        Ride.objects.create(
            athlete=self.profile,
            name="Lang",
            track=long_way,
            weather_data={
                "time": ["2026-07-01T08:00"],
                "precipitation": [0.1],
                "temperature_2m": [18.0],
                "ride_rain": {"mm_h": 0.1},
                "wind_speed_10m": [12.0],
            },
        )

        ride = self.client.get("/api/activities/").data[0]

        self.assertTrue(ride["track"].startswith("SRID=4326;LINESTRING ("))
        self.assertLess(len(ride["track"]), 400)
        self.assertEqual(
            set(ride["weather_data"]),
            {"time", "precipitation", "temperature_2m", "ride_rain"},
        )

    def test_a_short_loop_keeps_its_corners(self):
        loop = LineString(
            [(7.1, 50.73), (7.1004, 50.73), (7.1004, 50.7303), (7.1, 50.73)], srid=4326
        )
        self.assertEqual(outline(loop).count(","), 3)
        self.assertIsNone(outline(None))
