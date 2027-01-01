"""Standort teilen: wer was sieht, und dass danach nichts übrig bleibt."""

from datetime import timedelta
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from app_auth.testing import make_profile
from app_maintenance.models import Bike
from app_radcomputer.live import KEEP_HOURS, forget, pack, unpack
from app_radcomputer.models import LiveShare

SHARE = "/api/radcomputer/live/"
POSITION = "/api/radcomputer/live/position/"


class PackTests(SimpleTestCase):
    def test_round_trip(self):
        points = [[49.44061, 7.75712], [49.4411, 7.758], [-0.5, -179.99999]]
        self.assertEqual(unpack(pack(points)), points)

    def test_goes_on_after_the_last_point(self):
        points = [[49.1, 7.1], [49.2, 7.2], [49.3, 7.3]]
        packed = pack(points[:1]) + pack(points[1:], points[0])
        self.assertEqual(unpack(packed), points)


class LiveCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create(username="rider")
        self.profile = make_profile(user=self.user)
        self.client.force_login(self.user)
        self.family = APIClient()
        self.ride_id = str(uuid4())
        self.started = timezone.now() - timedelta(hours=1)

    def share(self, every_ride=False) -> str:
        res = self.client.put(
            SHARE, {"name": "Jo", "every_ride": every_ride}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.token = res.data["share"]["token"]
        return self.token

    def send(self, **data):
        return self.client.post(
            POSITION,
            {
                "ride_id": self.ride_id,
                "state": "riding",
                "started_at": self.started.isoformat(),
                "distance_m": 12_400,
                "moving_s": 1800,
                **data,
            },
            format="json",
        )

    def watch(self, **query):
        return self.family.get(f"/api/live/{self.token}/", query)


class SharingTests(LiveCase):
    def test_needs_an_account_to_share(self):
        for res in (self.family.get(SHARE), self.family.post(POSITION, {})):
            self.assertIn(res.status_code, (401, 403))

    def test_nothing_is_shared_without_asking(self):
        self.assertEqual(self.client.get(SHARE).data, {"share": None})
        self.assertEqual(self.send().status_code, 410)
        self.assertFalse(LiveShare.objects.exists())

    def test_renaming_keeps_the_link(self):
        token = self.share()
        res = self.client.put(SHARE, {"name": "Johanna", "every_ride": True})
        self.assertEqual(res.data["share"]["token"], token)
        self.assertEqual(self.watch().data["name"], "Johanna")

    def test_a_name_is_required(self):
        self.assertEqual(self.client.put(SHARE, {"name": "  "}).status_code, 400)

    def test_stopping_ends_the_link_at_once(self):
        self.share()
        self.send(points=[[49.44, 7.75]], here=[49.44, 7.75])
        self.assertEqual(self.client.delete(SHARE).status_code, 204)
        self.assertEqual(self.watch().status_code, 404)
        self.assertEqual(self.send().status_code, 410)

    def test_someone_elses_bike_stays_out(self):
        other = make_profile(user=User.objects.create(username="other"))
        bike = Bike.objects.create(athlete=other, name="Fremd")
        self.share()
        self.send(bike_id=bike.pk)
        self.assertIsNone(self.watch().data["bike"])


class WatchingTests(LiveCase):
    def test_waits_until_the_ride_starts(self):
        self.share()
        res = self.watch()
        self.assertEqual(res.data["state"], "waiting")
        self.assertIsNone(res.data["here"])
        self.assertEqual(res["Cache-Control"], "no-store")
        self.assertEqual(res["X-Robots-Tag"], "noindex")

    def test_shows_the_ride_and_nothing_about_the_account(self):
        bike = Bike.objects.create(
            athlete=self.profile, name="Mein Renner", bike_type="road"
        )
        self.share()
        self.send(
            points=[[49.44, 7.75], [49.45, 7.76]],
            here=[49.451, 7.761],
            heading=40,
            fix_at=timezone.now().isoformat(),
            bike_id=bike.pk,
            remaining_m=8000,
            eta=(timezone.now() + timedelta(minutes=20)).isoformat(),
        )
        res = self.watch()
        self.assertEqual(res.data["state"], "riding")
        self.assertEqual(res.data["here"], [49.451, 7.761])
        self.assertEqual(res.data["track"], [[49.44, 7.75], [49.45, 7.76]])
        self.assertEqual(res.data["distance_m"], 12_400)
        self.assertEqual(res.data["bike"]["type"], "road")
        self.assertNotContains(res, "Renner")
        self.assertNotContains(res, self.user.username)

    def test_sends_only_what_the_page_does_not_have_yet(self):
        self.share()
        self.send(points=[[49.1, 7.1], [49.2, 7.2]], route_id="r1", route=[[49.1, 7.1]])
        first = self.watch()
        self.assertEqual(first.data["route"], [[49.1, 7.1]])
        self.send(from_index=2, points=[[49.3, 7.3]], route_id="r1")
        res = self.watch(ride=self.ride_id, since=2, route="r1")
        self.assertEqual(res.data["track_from"], 2)
        self.assertEqual(res.data["track"], [[49.3, 7.3]])
        self.assertNotIn("route", res.data)
        # Die Seite hat die Spur einer anderen Fahrt: dann alles von vorn.
        res = self.watch(ride=str(uuid4()), since=2)
        self.assertEqual(len(res.data["track"]), 3)
        # Unsinn im Link ist kein Fehler.
        self.assertEqual(self.watch(since="-4x").status_code, 200)

    def test_says_when_someone_looked(self):
        self.share()
        self.assertIsNone(self.send().data["watched_at"])
        self.watch()
        self.assertIsNotNone(self.send().data["watched_at"])

    def test_near_the_start_there_is_no_position(self):
        """Der Client schickt dort keine. Täte er es doch, käme sie nicht an."""
        self.share()
        self.send(near_start=True, here=[49.44, 7.75], heading=10)
        res = self.watch()
        self.assertTrue(res.data["near_start"])
        self.assertIsNone(res.data["here"])
        self.assertIsNone(res.data["heading"])

    def test_a_pause_says_since_when(self):
        self.share()
        since = timezone.now() - timedelta(minutes=12)
        self.send(state="paused", paused_since=since.isoformat())
        self.assertEqual(self.watch().data["paused_since"], since)
        self.send(state="riding", paused_since=since.isoformat())
        self.assertIsNone(self.watch().data["paused_since"])


class DeadSpotTests(LiveCase):
    """Nachrichten gehen verloren, kommen doppelt oder spät."""

    def test_asks_for_what_is_missing(self):
        self.share()
        self.assertEqual(self.send(points=[[49.1, 7.1]]).data["have"], 1)
        # Die zweite Nachricht ging verloren, die dritte beginnt bei 3.
        self.assertEqual(self.send(from_index=3, points=[[49.4, 7.4]]).data["have"], 1)
        res = self.send(from_index=1, points=[[49.2, 7.2], [49.3, 7.3], [49.4, 7.4]])
        self.assertEqual(res.data["have"], 4)

    def test_sending_twice_changes_nothing(self):
        self.share()
        points = [[49.1, 7.1], [49.2, 7.2]]
        self.send(points=points)
        self.assertEqual(self.send(points=points).data["have"], 2)
        self.assertEqual(self.watch().data["track"], points)

    def test_a_late_ending_does_not_stop_the_next_ride(self):
        self.share(every_ride=True)
        self.send()
        old_ride, old_start = self.ride_id, self.started
        self.ride_id, self.started = str(uuid4()), timezone.now()
        self.send(points=[[49.1, 7.1]])
        self.ride_id, self.started = old_ride, old_start
        self.send(state="finished")
        self.assertEqual(self.watch().data["state"], "riding")


class EndingTests(LiveCase):
    def ride_and_finish(self):
        self.send(
            points=[[49.1, 7.1]], here=[49.1, 7.1], route_id="r", route=[[49.1, 7.1]]
        )
        return self.send(state="finished")

    def test_after_the_ride_no_place_is_left(self):
        self.share()
        self.ride_and_finish()
        res = self.watch()
        self.assertEqual(res.data["state"], "finished")
        self.assertEqual(res.data["distance_m"], 12_400)
        self.assertIsNotNone(res.data["ended_at"])
        self.assertEqual((res.data["track"], res.data["here"]), ([], None))
        self.assertEqual(LiveShare.objects.get().ciphertext, "")

    def test_one_link_shows_one_ride(self):
        old = self.share()
        self.ride_and_finish()
        self.assertEqual(self.client.get(SHARE).data, {"share": None})
        self.ride_id = str(uuid4())
        self.started = timezone.now()
        self.assertEqual(self.send().status_code, 410)
        self.assertNotEqual(self.share(), old)
        self.token = old
        self.assertEqual(self.watch().status_code, 404)

    def test_the_lasting_link_shows_the_next_ride_too(self):
        self.share(every_ride=True)
        self.ride_and_finish()
        self.ride_id = str(uuid4())
        self.started = timezone.now()
        self.send(points=[[49.5, 7.5]])
        res = self.watch()
        self.assertEqual(res.data["state"], "riding")
        self.assertEqual(res.data["track"], [[49.5, 7.5]])

    def test_a_discarded_ride_keeps_the_link(self):
        """Nach zehn Metern verworfen und neu begonnen: der Link ist schon verschickt."""
        self.share()
        self.send(points=[[49.1, 7.1]])
        self.send(state="discarded")
        self.assertEqual(self.watch().data["state"], "waiting")
        self.ride_id = str(uuid4())
        self.started = timezone.now()
        self.assertEqual(self.send().status_code, 200)

    def test_what_stays_silent_is_forgotten(self):
        self.share()
        self.send(points=[[49.1, 7.1]], here=[49.1, 7.1])
        LiveShare.objects.update(
            received_at=timezone.now() - timedelta(hours=KEEP_HOURS, minutes=1)
        )
        # Auch bevor aufgeräumt ist, sieht es niemand mehr.
        res = self.watch()
        self.assertEqual((res.data["state"], res.data["track"]), ("waiting", []))
        self.assertEqual(forget(), 1)
        self.assertFalse(LiveShare.objects.exists())

    def test_the_lasting_link_survives_the_cleanup(self):
        self.share(every_ride=True)
        self.send(points=[[49.1, 7.1]])
        LiveShare.objects.update(received_at=timezone.now() - timedelta(days=3))
        self.assertEqual(forget(), 1)
        share = LiveShare.objects.get()
        self.assertEqual((share.state, share.ciphertext), ("waiting", ""))
        self.assertEqual(forget(), 0)

    def test_places_never_stand_readable_in_the_database(self):
        self.share()
        self.send(points=[[49.12345, 7.1]], here=[49.12345, 7.1])
        row = LiveShare.objects.values().get()
        self.assertNotIn("49.12", str(row))
        self.assertNotIn("4912345", str(row))
