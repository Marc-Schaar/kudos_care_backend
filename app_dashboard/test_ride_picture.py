"""
Tests für die Zahlen zum Bild der Fahrt (`GET /api/activities/<id>/picture/`).
"""

from datetime import datetime
from datetime import timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase

from app_dashboard.api.ride_picture import PROFILE_STEPS, _highest, _profile, _route
from app_dashboard.models import IndoorMount, RideSource, RideStream
from app_maintenance.testing import MaintenanceTestCase


def stream(altitude=None, distance=None, points=None) -> RideStream:
    count = len(altitude or distance or [])
    return RideStream(
        latlngs=points or [[47.0 + i * 0.001, 8.5] for i in range(count)],
        time_series=list(range(count)),
        altitude=altitude,
        distance=distance,
    )


class ProfileTests(SimpleTestCase):
    def test_runs_over_the_distance_not_over_time(self):
        # Oben zehn Punkte Pause: im Profil bleibt der Gipfel eine Spitze.
        distance = [0, 500, *[1000] * 10, 1500, 2000]
        altitude = [400, 450, *[500] * 10, 450, 400]
        profile = _profile(stream(altitude, distance))
        self.assertEqual([m for _, m in profile], [400, 450, 500, 450, 400])
        self.assertEqual(profile[0][0], 0)
        self.assertAlmostEqual(profile[2][0], 0.5, places=2)
        self.assertEqual(profile[-1][0], 1)

    def test_distance_is_measured_when_it_was_not_recorded(self):
        profile = _profile(stream([400, 420, 440]))
        self.assertAlmostEqual(profile[1][0], 0.5, places=2)

    def test_long_rides_are_thinned_out(self):
        count = 20_000
        profile = _profile(
            stream([400 + i % 7 for i in range(count)], [i * 5 for i in range(count)])
        )
        self.assertEqual(len(profile), PROFILE_STEPS)

    def test_gaps_and_missing_altitude(self):
        self.assertIsNone(_profile(None))
        self.assertIsNone(_profile(stream(None, [0, 100, 200])))
        self.assertIsNone(_profile(stream([None, None, None], [0, 100, 200])))
        self.assertIsNone(_profile(stream([400, 410, 420], [0, 0, 0])))
        profile = _profile(stream([400, None, 420], [0, 100, 200]))
        self.assertEqual([m for _, m in profile], [400, 420])

    def test_a_single_spike_is_no_summit(self):
        altitude = [400, 410, 900, 420, 430, 440, 441, 440, 430, 420]
        self.assertEqual(_highest(stream(altitude)), 440)
        self.assertIsNone(_highest(stream([400, 401])))
        self.assertIsNone(_highest(None))

    def test_route_keeps_its_end(self):
        points = [[47.0, 8.0 + i * 0.001] for i in range(1501)]
        route = _route(points)
        self.assertLessEqual(len(route), 601)
        self.assertEqual(route[0], [8.0, 47.0])
        self.assertEqual(route[-1], [9.5, 47.0])
        self.assertIsNone(_route([]))


class PictureEndpointTests(MaintenanceTestCase):
    def setUp(self):
        super().setUp()
        self.trip = self.ride(12, source=RideSource.RECORDER)
        self.trip.elapsed_time = 3600
        self.trip.start_date_utc = datetime(2027, 1, 2, 9, 30, tzinfo=dt_timezone.utc)
        self.trip.save()
        recorded = stream([400 + i for i in range(20)], [i * 600 for i in range(20)])
        recorded.ride = self.trip
        recorded.save()

    def get(self, ride=None):
        return self.client.get(f"/api/activities/{(ride or self.trip).pk}/picture/")

    def test_what_the_picture_needs(self):
        data = self.get().json()
        self.assertEqual(data["profile"][0], [0, 400])
        self.assertEqual(data["highest_m"], 417)
        self.assertEqual(data["route"][0], [8.5, 47.0])
        self.assertEqual(data["started_at"], "2027-01-02T09:30:00Z")
        self.assertEqual(data["ended_at"], "2027-01-02T10:30:00Z")
        self.assertEqual(data["bike"]["bike_type"], self.bike.bike_type)
        self.assertEqual(set(data["bike"]["brakes"]), {"front", "rear"})

    def test_indoors_there_is_no_place_and_no_mountain(self):
        self.trip.indoor = IndoorMount.choices[0][0]
        self.trip.save()
        data = self.get().json()
        self.assertIsNone(data["profile"])
        self.assertIsNone(data["highest_m"])
        self.assertIsNone(data["route"])

    def test_a_ride_without_stream_or_bike(self):
        ride = self.ride(12, source=RideSource.MANUAL)
        ride.bike = None
        ride.save()
        data = self.get(ride).json()
        self.assertEqual(
            (data["profile"], data["route"], data["bike"]), (None, None, None)
        )

    def test_nothing_from_strava(self):
        self.trip.source = RideSource.STRAVA
        self.trip.save()
        response = self.get()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "strava_data_private")

    def test_only_for_the_rider(self):
        stranger = get_user_model().objects.create_user("fremd", password="x")
        self.client.force_login(stranger)
        self.assertEqual(self.get().status_code, 404)
        self.client.logout()
        self.assertIn(self.get().status_code, (401, 403))
