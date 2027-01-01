"""
Fahrten ohne Strava: Datei-Import (GPX/TCX/FIT), Radcomputer, manuelle Fahrt
(`api/ride_files.py`, `api/ingest.py`, `api/ride_matching.py`).
"""

import gzip
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from app_auth.testing import make_profile
from app_dashboard import ride_source
from app_dashboard.api.ride_files import RideFileError, parse_ride_file
from app_dashboard.models import Ride, RideSource, RideStream
from app_dashboard.ride_file_samples import make_fit, make_gpx, make_tcx
from app_maintenance.models import Bike, BikeType

SUMMER = datetime(2026, 7, 1, 6, 0, tzinfo=dt_timezone.utc)  # 08:00 in Bonn
WINTER = datetime(2026, 1, 15, 7, 0, tzinfo=dt_timezone.utc)  # 08:00 in Bonn


class ParseRideFileTests(SimpleTestCase):
    def test_gpx(self):
        ride = parse_ride_file(make_gpx(SUMMER), "runde.gpx")

        self.assertEqual(ride.format, "gpx")
        self.assertEqual(ride.start_utc, SUMMER)
        self.assertEqual(ride.elapsed_s, 900)
        self.assertEqual(ride.name, "Feierabend")
        self.assertEqual(ride.offsets, [0, 300, 600, 900])
        # Ohne Distanz in der Datei: Länge des Tracks.
        self.assertAlmostEqual(ride.distance_m, 2224, delta=10)

    def test_tcx_uses_the_lap_distance(self):
        ride = parse_ride_file(make_tcx(SUMMER, lap_distance=2500.0), "x.tcx")

        self.assertEqual(ride.format, "tcx")
        self.assertEqual(ride.start_utc, SUMMER)
        self.assertEqual(ride.distance_m, 2500.0)

    def test_nan_in_a_file_is_no_number(self):
        """Gespeichert ließe sich die Fahrtenliste nicht mehr ausliefern."""
        for broken in (float("nan"), float("inf")):
            with self.subTest(broken=broken):
                ride = parse_ride_file(make_tcx(SUMMER, lap_distance=broken), "x.tcx")

                self.assertEqual(ride.distance_m, 1500.0)

    def test_fit_with_the_real_decoder(self):
        ride = parse_ride_file(make_fit(SUMMER, total_distance=2600.0), "x.fit")

        self.assertEqual(ride.format, "fit")
        self.assertEqual(ride.start_utc, SUMMER)
        self.assertEqual(ride.elapsed_s, 900)
        self.assertEqual(ride.distance_m, 2600.0)
        self.assertAlmostEqual(ride.points[0][0], 50.73, places=5)
        self.assertAlmostEqual(ride.points[0][1], 7.10, places=5)

    def test_format_is_detected_from_content_not_the_name(self):
        self.assertEqual(parse_ride_file(make_fit(SUMMER), "falsch.gpx").format, "fit")
        self.assertEqual(parse_ride_file(make_gpx(SUMMER), "falsch.tcx").format, "gpx")

    def test_stream_data_has_stravas_shape(self):
        stream = parse_ride_file(make_gpx(SUMMER)).stream_data()

        self.assertEqual(stream["latlng"]["data"][0], [50.73, 7.1])
        self.assertEqual(stream["time"]["data"], [0, 300, 600, 900])

    def test_route_without_timestamps_is_not_a_ride(self):
        with self.assertRaises(RideFileError) as ctx:
            parse_ride_file(make_gpx(SUMMER, times=False), "route.gpx")
        self.assertEqual(ctx.exception.code, "no_timestamps")

    def test_entity_bomb_is_refused(self):
        bomb = (
            b'<?xml version="1.0"?><!DOCTYPE gpx [<!ENTITY a "aaaaaaaaaa">'
            b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><gpx>&b;</gpx>'
        )
        with self.assertRaises(RideFileError):
            parse_ride_file(bomb, "bomb.gpx")

    def test_unknown_and_empty_files(self):
        with self.assertRaises(RideFileError) as ctx:
            parse_ride_file(b"hallo", "notiz.txt")
        self.assertEqual(ctx.exception.code, "unsupported_format")
        with self.assertRaises(RideFileError):
            parse_ride_file(b"", "leer.gpx")

    def test_future_ride_is_refused(self):
        future = datetime.now(dt_timezone.utc) + timedelta(days=2)
        with self.assertRaises(RideFileError) as ctx:
            parse_ride_file(make_gpx(future))
        self.assertEqual(ctx.exception.code, "future_ride")


class RideImportTestCase(APITestCase):
    def setUp(self):
        self.files_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.files_root, ignore_errors=True)
        override = override_settings(RIDE_FILES_ROOT=self.files_root)
        override.enable()
        self.addCleanup(override.disable)

        # Ein Task-Objekt, ein Patch: Views und services rufen dasselbe `.delay`.
        recompute = patch(
            "app_maintenance.api.tasks.recompute_weather_wear_for_bike.delay"
        )
        self.recompute = recompute.start()
        self.addCleanup(recompute.stop)

        self.profile = make_profile(email="rad@example.com")
        self.bike = Bike.objects.create(
            athlete=self.profile, name="Renner", bike_type=BikeType.ROAD
        )
        self.client.force_login(self.profile.user)

    def upload(self, content, filename="fahrt.gpx", **fields):
        data = {"file": SimpleUploadedFile(filename, content), **fields}
        return self.client.post("/api/activities/import/", data, format="multipart")


class ActivityImportTests(RideImportTestCase):
    def test_import_creates_a_ride_like_a_strava_one(self):
        ext = uuid.uuid4()
        res = self.upload(
            make_gpx(SUMMER), source="recorder", bike=self.bike.pk, external_id=str(ext)
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        ride = Ride.objects.get(pk=res.data["id"])
        self.assertEqual(ride.source, RideSource.RECORDER)
        self.assertIsNone(ride.strava_id)
        self.assertEqual(ride.external_id, ext)
        self.assertEqual(ride.bike, self.bike)
        self.assertEqual(ride.name, "Feierabend")
        # Ortszeit als UTC beschriftet, wie Stravas start_date_local: 08:00 in Bonn.
        self.assertEqual(
            ride.start_date, datetime(2026, 7, 1, 8, 0, tzinfo=dt_timezone.utc)
        )
        self.assertEqual(ride.start_date_utc, SUMMER)
        self.assertIsNotNone(ride.track)
        self.assertEqual(
            RideStream.objects.get(ride=ride).time_series, [0, 300, 600, 900]
        )
        self.recompute.assert_called_with(self.bike.pk)

    def test_original_file_is_kept_privately(self):
        content = make_fit(SUMMER)
        res = self.upload(content, "garmin.fit")

        ride = Ride.objects.get(pk=res.data["id"])
        with ride.source_file.open("rb") as fh:
            self.assertEqual(gzip.decompress(fh.read()), content)
        self.assertEqual(ride_source.read(ride), (content, "fit"))
        self.assertTrue(ride.source_file.path.startswith(self.files_root))
        # Die Liste nennt die Datei nicht.
        listed = self.client.get("/api/activities/").data[0]
        self.assertNotIn("source_file", listed)
        self.assertEqual(listed["source"], "file")

    def test_sending_the_same_ride_twice_keeps_one(self):
        ext = str(uuid.uuid4())
        first = self.upload(make_gpx(SUMMER), external_id=ext)
        second = self.upload(make_gpx(SUMMER), external_id=ext)

        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertFalse(second.data["created"])
        self.assertEqual(second.data["id"], first.data["id"])
        self.assertEqual(Ride.objects.count(), 1)

    def test_ride_already_imported_from_strava_is_refused(self):
        """Der Garmin hat sie schon zu Strava geschickt — Altfahrt ohne UTC-Start."""
        strava = Ride.objects.create(
            athlete=self.profile,
            name="Von Strava",
            strava_id=123,
            source=RideSource.STRAVA,
            distance=2250,
            start_date=datetime(2026, 7, 1, 8, 1, tzinfo=dt_timezone.utc),
        )

        res = self.upload(make_gpx(SUMMER))

        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["code"], "duplicate_ride")
        self.assertEqual(res.data["ride_id"], strava.pk)

    def test_a_different_ride_the_same_morning_is_not_a_duplicate(self):
        Ride.objects.create(
            athlete=self.profile,
            name="Längere Runde",
            distance=40_000,
            start_date_utc=SUMMER,
            start_date=SUMMER,
        )

        res = self.upload(make_gpx(SUMMER))

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

    def test_time_zone_comes_from_the_start_point(self):
        london = [(51.50, -0.12), (51.51, -0.12)]

        res = self.upload(make_gpx(SUMMER, points=london), timezone="Europe/Berlin")

        ride = Ride.objects.get(pk=res.data["id"])
        self.assertEqual(ride.start_date.hour, 7)  # BST, nicht die Zone des Clients

    def test_bike_of_someone_else_is_refused(self):
        other = make_profile(strava_athlete_id=5)
        foreign = Bike.objects.create(athlete=other, name="Fremd")

        res = self.upload(make_gpx(SUMMER), bike=foreign.pk)

        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Ride.objects.count(), 0)

    def test_broken_file_explains_itself(self):
        res = self.upload(make_gpx(SUMMER, times=False), "route.gpx")

        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data["code"], "no_timestamps")

    def test_weather_only_with_consent(self):
        with patch(
            "app_dashboard.api.services.WeatherService.get_historical_weather"
        ) as weather:
            self.upload(make_gpx(SUMMER))
            weather.assert_not_called()

            self.profile.weather_consent_at = SUMMER
            self.profile.save()
            weather.return_value = None
            with patch(
                "app_dashboard.api.services.WeatherService.get_ride_rain",
                return_value=None,
            ):
                self.upload(make_gpx(SUMMER + timedelta(days=1)))
            weather.assert_called_once()
            self.assertEqual(weather.call_args.args[2], "2026-07-02")

    def test_requires_login(self):
        self.client.logout()

        res = self.upload(make_gpx(SUMMER))

        self.assertIn(res.status_code, (401, 403))


class ManualRideTests(RideImportTestCase):
    def test_manual_ride_without_location(self):
        res = self.client.post(
            "/api/activities/manual/",
            {
                "name": "Zur Arbeit",
                "start_date": "2026-01-15T08:00:00",
                "elapsed_time": 1200,
                "distance_km": 7.5,
                "bike": self.bike.pk,
            },
            format="json",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        ride = Ride.objects.get(pk=res.data["id"])
        self.assertEqual(ride.source, RideSource.MANUAL)
        self.assertEqual(ride.distance, 7500)
        self.assertEqual(
            ride.start_date, datetime(2026, 1, 15, 8, 0, tzinfo=dt_timezone.utc)
        )
        self.assertEqual(ride.start_date_utc, WINTER)
        self.assertIsNone(ride.track)
        self.recompute.assert_called_with(self.bike.pk)

    def test_future_date_is_refused(self):
        res = self.client.post(
            "/api/activities/manual/",
            {
                "start_date": (datetime.now() + timedelta(days=3)).isoformat(),
                "elapsed_time": 600,
                "distance_km": 3,
            },
            format="json",
        )

        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)


class EditAndDeleteRideTests(RideImportTestCase):
    def test_moving_a_ride_to_another_bike_recomputes_both(self):
        res = self.upload(make_gpx(SUMMER), bike=self.bike.pk)
        other = Bike.objects.create(athlete=self.profile, name="Winterrad")
        self.recompute.reset_mock()

        res = self.client.patch(
            f"/api/activities/{res.data['id']}/", {"bike": other.pk}, format="json"
        )

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {c.args[0] for c in self.recompute.call_args_list},
            {self.bike.pk, other.pk},
        )

    def test_deleting_a_local_ride_removes_its_file(self):
        res = self.upload(make_gpx(SUMMER))
        ride = Ride.objects.get(pk=res.data["id"])
        path = ride.source_file.path

        res = self.client.delete(f"/api/activities/{ride.pk}/")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(Ride.objects.filter(pk=ride.pk).exists())
        self.assertFalse(os.path.exists(path))

    def test_strava_rides_are_deleted_on_strava(self):
        ride = Ride.objects.create(
            athlete=self.profile, name="x", strava_id=9, source=RideSource.STRAVA
        )

        res = self.client.delete(f"/api/activities/{ride.pk}/")

        self.assertEqual(res.data["code"], "strava_ride")
        self.assertTrue(Ride.objects.filter(pk=ride.pk).exists())

    def test_account_deletion_removes_the_files(self):
        res = self.upload(make_gpx(SUMMER))
        path = Ride.objects.get(pk=res.data["id"]).source_file.path

        self.client.delete("/api/strava/me/?confirm=true")

        self.assertFalse(os.path.exists(path))

    def test_foreign_ride_is_not_found(self):
        other = make_profile(strava_athlete_id=6)
        ride = Ride.objects.create(athlete=other, name="fremd")

        self.assertEqual(
            self.client.delete(f"/api/activities/{ride.pk}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/activities/{ride.pk}/", {"name": "x"}, format="json"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )


def _indoor_tcx(start: datetime) -> bytes:
    """Rolle: Leistung und Strecke, keine Position."""
    points = "".join(
        f"<Trackpoint><Time>{(start + timedelta(seconds=i)).isoformat()}</Time>"
        f"<DistanceMeters>{i * 10.0}</DistanceMeters>"
        f"<Extensions><Watts>{200 + i}</Watts></Extensions></Trackpoint>"
        for i in range(4)
    )
    return (
        '<?xml version="1.0"?><TrainingCenterDatabase><Activities><Activity>'
        f'<Lap StartTime="{start.isoformat()}"><DistanceMeters>30</DistanceMeters>'
        f"<Track>{points}</Track></Lap></Activity></Activities>"
        "</TrainingCenterDatabase>"
    ).encode()


class IndoorRideTests(RideImportTestCase):
    def test_keeps_distance_and_power_without_gps(self):
        res = self.upload(
            _indoor_tcx(WINTER), "rolle.tcx", bike=self.bike.pk, indoor="wheel_on"
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        ride = Ride.objects.get(pk=res.data["id"])
        self.assertEqual((ride.indoor, ride.distance), ("wheel_on", 30))
        self.assertEqual(ride.streams.latlngs, [])
        self.assertEqual(ride.streams.watts, [200, 201, 202, 203])
        self.assertEqual(ride.streams.time_series, [0, 1, 2, 3])
        self.recompute.assert_called_once_with(self.bike.pk)
        for path in ("", "aero/"):
            detail = self.client.get(f"/api/activities/{ride.pk}/{path}")
            self.assertEqual(detail.status_code, 200, path)
        history = self.client.get("/api/activities/aero-history/")
        self.assertEqual(history.status_code, 200)

    def test_position_and_outside_weather_do_not_count(self):
        self.profile.weather_consent_at = SUMMER
        self.profile.save()
        with patch(
            "app_dashboard.api.services.WeatherService.get_historical_weather"
        ) as weather:
            res = self.upload(make_gpx(SUMMER), indoor="direct")

        weather.assert_not_called()
        ride = Ride.objects.get(pk=res.data["id"])
        self.assertIsNone(ride.start_latlng)
        self.assertIsNone(ride.track)
        self.assertFalse(RideStream.objects.filter(ride=ride).exists())

    def test_rides_are_outdoor_by_default(self):
        res = self.upload(make_gpx(SUMMER))
        self.assertEqual(Ride.objects.get(pk=res.data["id"]).indoor, "")
        self.assertEqual(self.upload(make_gpx(WINTER), indoor="ja").status_code, 400)
