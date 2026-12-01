"""
Aero-Auswertung über die API: Rohdaten aus Dateien, Positionsmarken aus dem Radcomputer,
der Endpoint samt Cache, nachträgliches Zuordnen, Gewichte und die Positionsliste.
"""

import json
from datetime import datetime, timedelta

from django.test import SimpleTestCase
from rest_framework import status
from rest_framework.test import APITestCase

from app_auth.testing import make_profile
from app_dashboard.api.ride_files import parse_ride_file
from app_dashboard.api.services import raw_stream_fields
from app_dashboard.models import Ride, RideSource, RideStream
from app_dashboard.test_aero import SQUARE, START, alternate, simulate
from app_dashboard.test_ride_import import SUMMER, RideImportTestCase
from app_maintenance.models import Bike, BikeType
from app_radcomputer.models import RadcomputerSettings


def tcx_with_power(start: datetime, seconds=5) -> bytes:
    points = []
    for i in range(seconds):
        t = (start + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        points.append(
            f"<Trackpoint><Time>{t}</Time><Position><LatitudeDegrees>{50.73 + i * 1e-4}"
            f"</LatitudeDegrees><LongitudeDegrees>7.1</LongitudeDegrees></Position>"
            f"<AltitudeMeters>{60 + i}</AltitudeMeters>"
            f"<DistanceMeters>{i * 11.0}</DistanceMeters><Extensions><ns3:TPX>"
            f"<ns3:Watts>{200 + i}</ns3:Watts></ns3:TPX></Extensions></Trackpoint>"
        )
    return (
        '<?xml version="1.0"?><TrainingCenterDatabase '
        'xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2" '
        'xmlns:ns3="http://www.garmin.com/xmlschemas/ActivityExtension/v2">'
        f'<Activities><Activity Sport="Biking"><Lap StartTime="{start.strftime("%Y-%m-%dT%H:%M:%SZ")}">'
        f"<Track>{''.join(points)}</Track></Lap></Activity></Activities>"
        "</TrainingCenterDatabase>"
    ).encode()


def gpx_with_extensions(start: datetime) -> bytes:
    pts = "".join(
        f'<trkpt lat="{50.73 + i * 1e-4}" lon="7.1"><ele>{100 + i}</ele>'
        f"<time>{(start + timedelta(seconds=i)).strftime('%Y-%m-%dT%H:%M:%SZ')}</time>"
        "<extensions><power>250</power><gpxtpx:TrackPointExtension>"
        "<gpxtpx:atemp>18</gpxtpx:atemp></gpxtpx:TrackPointExtension></extensions>"
        "</trkpt>"
        for i in range(3)
    )
    return (
        '<?xml version="1.0"?><gpx xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
        f"<trk><trkseg>{pts}</trkseg></trk></gpx>"
    ).encode()


class RawStreamParsingTests(SimpleTestCase):
    def test_tcx_power_and_altitude_reach_the_stream(self):
        stream = parse_ride_file(tcx_with_power(SUMMER)).stream_data()

        self.assertEqual(stream["watts"]["data"], [200, 201, 202, 203, 204])
        self.assertEqual(stream["altitude"]["data"], [60, 61, 62, 63, 64])
        self.assertEqual(stream["distance"]["data"][1], 11.0)
        self.assertNotIn("temp", stream)

    def test_gpx_extensions_by_local_name(self):
        stream = parse_ride_file(gpx_with_extensions(SUMMER)).stream_data()

        self.assertEqual(stream["watts"]["data"], [250, 250, 250])
        self.assertEqual(stream["temp"]["data"], [18, 18, 18])
        self.assertEqual(stream["altitude"]["data"], [100, 101, 102])

    def test_implausible_values_are_dropped(self):
        stream = {
            "latlng": {"data": [[1, 1], [1, 2]]},
            "watts": {"data": [200, None]},
            "altitude": {"data": [1]},  # passt nicht zur Punktzahl
        }
        fields = raw_stream_fields(stream)

        self.assertEqual(fields["watts"], [200, None])
        self.assertIsNone(fields["altitude"])


class ImportWithMarkersTests(RideImportTestCase):
    def test_recorder_upload_keeps_markers_and_raw_streams(self):
        marks = [{"t": 0, "key": "hoods"}, {"t": 2, "key": "drops", "name": "Tief"}]
        res = self.upload(
            tcx_with_power(SUMMER),
            "fahrt.tcx",
            source="recorder",
            aero_positions=json.dumps(marks),
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        ride = Ride.objects.get(pk=res.data["id"])
        self.assertEqual(
            ride.aero_positions,
            [
                {"t": 0.0, "key": "hoods", "name": "Bremsgriffe"},
                {"t": 2.0, "key": "drops", "name": "Tief"},
            ],
        )
        stream = RideStream.objects.get(ride=ride)
        self.assertEqual(stream.watts, [200, 201, 202, 203, 204])
        self.assertEqual(stream.altitude, [60, 61, 62, 63, 64])

    def test_invalid_markers_are_rejected(self):
        res = self.upload(
            tcx_with_power(SUMMER),
            "fahrt.tcx",
            aero_positions=json.dumps([{"t": 0, "key": "liegerad"}]),
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("aero_positions", res.data)


class AeroEndpointTests(APITestCase):
    def setUp(self):
        self.profile = make_profile(rider_weight_kg=75.5)
        self.bike = Bike.objects.create(
            athlete=self.profile, name="Renner", bike_type=BikeType.ROAD, weight_kg=8.5
        )
        self.client.force_login(self.profile.user)

    def make_ride(self, markers=True, **kwargs):
        times, latlngs, watts, alt, marks = simulate(SQUARE, alternate())
        ride = Ride.objects.create(
            athlete=self.profile,
            bike=self.bike,
            source=RideSource.RECORDER,
            name="Test",
            start_date=START,
            elapsed_time=times[-1],
            aero_positions=marks if markers else [],
            **kwargs,
        )
        RideStream.objects.create(
            ride=ride, latlngs=latlngs, time_series=times, watts=watts, altitude=alt
        )
        return ride

    def test_compares_positions_and_caches_the_result(self):
        ride = self.make_ride()

        res = self.client.get(f"/api/activities/{ride.pk}/aero/")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["status"], "ok")
        self.assertFalse(res.data["mass_assumed"])
        self.assertEqual(res.data["mass_kg"], 84.0)
        drops = next(p for p in res.data["positions"] if p["key"] == "drops")
        self.assertAlmostEqual(drops["comparison"]["pct"], -12.5, delta=1.0)
        ride.refresh_from_db()
        self.assertEqual(ride.aero_result["key"], res.data["key"])

    def test_cache_follows_the_inputs(self):
        ride = self.make_ride()
        first = self.client.get(f"/api/activities/{ride.pk}/aero/").data["key"]

        self.profile.rider_weight_kg = 90
        self.profile.save()
        second = self.client.get(f"/api/activities/{ride.pk}/aero/").data

        self.assertNotEqual(first, second["key"])
        self.assertEqual(second["mass_kg"], 98.5)

    def test_names_and_base_come_from_the_radcomputer_settings(self):
        RadcomputerSettings.objects.create(
            profile=self.profile,
            aero_positions=[
                {"key": "drops", "name": "Tief"},
                {"key": "hoods", "name": "Hoch"},
            ],
        )
        ride = self.make_ride()

        data = self.client.get(f"/api/activities/{ride.pk}/aero/").data

        self.assertEqual(data["base"], {"key": "drops", "name": "Tief"})
        hoods = next(p for p in data["positions"] if p["key"] == "hoods")
        self.assertAlmostEqual(hoods["comparison"]["pct"], 14.3, delta=1.2)

    def test_markers_can_be_assigned_afterwards(self):
        ride = self.make_ride(markers=False)
        data = self.client.get(f"/api/activities/{ride.pk}/aero/").data
        self.assertIsNone(data["base"])

        res = self.client.patch(
            f"/api/activities/{ride.pk}/",
            {"aero_positions": [{"t": 0, "key": "hoods"}, {"t": 120, "key": "drops"}]},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)

        data = self.client.get(f"/api/activities/{ride.pk}/aero/").data
        self.assertEqual(data["base"]["key"], "hoods")

    def test_history_lists_rides_with_a_result(self):
        self.make_ride()
        self.make_ride(markers=False)
        other = Bike.objects.create(athlete=self.profile, name="Alt", bike_type="mtb")

        res = self.client.get(f"/api/activities/aero-history/?bike={self.bike.pk}")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data["rides"]), 2)
        self.assertAlmostEqual(res.data["rides"][0]["cda"], 0.32, delta=0.01)
        empty = self.client.get(f"/api/activities/aero-history/?bike={other.pk}")
        self.assertEqual(empty.data["rides"], [])

    def test_without_stream(self):
        ride = Ride.objects.create(athlete=self.profile, name="Hand", start_date=START)
        res = self.client.get(f"/api/activities/{ride.pk}/aero/")
        self.assertEqual(res.data["status"], "no_stream")

    def test_foreign_ride_is_404_and_auth_is_required(self):
        stranger = make_profile()
        ride = Ride.objects.create(athlete=stranger, name="Fremd", start_date=START)

        self.assertEqual(
            self.client.get(f"/api/activities/{ride.pk}/aero/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.client.logout()
        self.assertIn(
            self.client.get(f"/api/activities/{ride.pk}/aero/").status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )


class WeightAndPositionSettingsTests(APITestCase):
    def setUp(self):
        self.profile = make_profile()
        self.client.force_login(self.profile.user)

    def test_rider_weight_is_set_and_cleared_via_me(self):
        res = self.client.patch("/api/strava/me/", {"rider_weight_kg": 72.5})
        self.assertEqual(res.data["rider_weight_kg"], 72.5)

        res = self.client.patch(
            "/api/strava/me/", {"rider_weight_kg": None}, format="json"
        )
        self.assertIsNone(res.data["rider_weight_kg"])

        res = self.client.patch("/api/strava/me/", {"rider_weight_kg": 10})
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_bike_weight(self):
        bike = Bike.objects.create(athlete=self.profile, name="R", bike_type="road")
        res = self.client.patch(
            f"/api/maintenance/bikes/{bike.pk}/", {"weight_kg": 7.9}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        bike.refresh_from_db()
        self.assertEqual(bike.weight_kg, 7.9)

    def test_position_list_validation(self):
        res = self.client.put(
            "/api/radcomputer/settings/",
            {"aero_positions": [{"key": "hoods"}, {"key": "aerobars", "name": "TT"}]},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual(
            res.data["aero_positions"],
            [
                {"key": "hoods", "name": "Bremsgriffe"},
                {"key": "aerobars", "name": "TT"},
            ],
        )

        for bad in (
            [{"key": "hoods"}, {"key": "hoods"}],
            [{"key": "sofa"}],
            [{"key": k} for k in ("hoods", "drops", "tops", "aerobars", "hoods")],
            [{"key": "drops", "name": "x" * 21}],
        ):
            res = self.client.put(
                "/api/radcomputer/settings/", {"aero_positions": bad}, format="json"
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, bad)
