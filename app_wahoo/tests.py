"""
Wahoo verbinden, neue und alte Fahrten, trennen. Die Cloud API spielt `FakeWahoo`, mit
denselben Regeln wie das Original: kurzes Token, wechselndes Refresh-Token, Anfragelimit.
"""

import shutil
import tempfile
import time
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
from celery.exceptions import Retry
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from app_auth.testing import make_profile
from app_dashboard.api.partner_policy import component_has_partner_data
from app_dashboard.models import Ride, RideSource
from app_dashboard.ride_file_samples import make_fit
from app_dashboard.test_ride_import import SUMMER
from app_maintenance.api.serializers import compute_wear
from app_maintenance.api.services import WeatherWearService
from app_maintenance.models import Bike, Component, MaintenanceInterval
from app_maintenance.test_part_lifecycle import RAINY, WheelScenario

from . import client as wahoo_client
from .history import STALE_AFTER, history_step
from .importer import Outcome, import_workout, ride_id
from .models import HistoryStatus, WahooConnection
from .tasks import import_wahoo_workout

KEYS = {
    "WAHOO_CLIENT_ID": "kudos",
    "WAHOO_CLIENT_SECRET": "geheim",
    "WAHOO_WEBHOOK_TOKEN": "hook-token",
    "FRONTEND_URL": "https://kudos.example",
}
ROAD, MOUNTAIN, INDOOR, RUNNING, MOTORBIKE = 15, 13, 12, 1, 17


class Answer:
    def __init__(self, code=200, data=None, content=None, headers=None):
        self.status_code = code
        self.data = data
        self.content = content if content is not None else b"{}"
        self.headers = headers or {}

    def json(self):
        if self.data is None:
            raise ValueError("kein JSON")
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def iter_content(self, size):
        yield self.content

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FakeWahoo:
    """Ein Nutzer mit Trainings. `calls` zählt nur, was gegen das Limit zählt."""

    def __init__(self, user_id=777):
        self.user_id = user_id
        self.workouts: dict[int, dict] = {}
        self.files: dict[str, bytes] = {}
        self.access, self.refresh, self.pair = "access-0", "refresh-0", 0
        self.calls: list[str] = []
        self.budget: int | None = None
        self.revoked = False
        self.list_has_summaries = True

    def add(
        self, workout_id, start=SUMMER, type_id=ROAD, file=True, name="cycling", **extra
    ):
        summary = {
            "distance_accum": "24909.71",
            "duration_active_accum": "3179.00",
            "duration_total_accum": "3600.00",
            "ascent_accum": "450.00",
            "time_zone": "Europe/Berlin",
            "file": {},
            **extra,
        }
        if file:
            url = f"https://cdn.wahoo.example/{workout_id}.fit"
            self.files[url] = make_fit(start) if file is True else file
            summary["file"] = {"url": url}
        self.workouts[workout_id] = {
            "id": workout_id,
            "starts": start.isoformat().replace("+00:00", ".000Z"),
            "name": name,
            "workout_type_id": type_id,
            "workout_summary": summary,
        }
        return self.workouts[workout_id]

    def _new_pair(self):
        self.pair += 1
        self.access, self.refresh = f"access-{self.pair}", f"refresh-{self.pair}"
        return Answer(
            data={
                "access_token": self.access,
                "refresh_token": self.refresh,
                "expires_in": 7200,
            }
        )

    def post(self, url, data, timeout):
        assert url == "https://api.wahooligan.com/oauth/token"
        assert (data["client_id"], data["client_secret"]) == ("kudos", "geheim")
        good = (
            data.get("code") == "gut"
            and data.get("redirect_uri") == "https://kudos.example/app/wahoo-callback"
            if data["grant_type"] == "authorization_code"
            else data["refresh_token"] == self.refresh and not self.revoked
        )
        return self._new_pair() if good else Answer(400, {"error": "invalid_grant"})

    def request(self, method, url, params, headers, timeout):
        path = urlsplit(url).path
        self.calls.append(f"{method} {path}")
        if headers["Authorization"] != f"Bearer {self.access}" or self.revoked:
            return Answer(401, {"error": "token"})
        if self.budget is not None:
            if self.budget == 0:
                return Answer(429, {}, headers={"X-RateLimit-Reset": "1800"})
            self.budget -= 1
        if path == "/v1/user":
            return Answer(data={"id": self.user_id, "email": "x@example.com"})
        if path == "/v1/permissions" and method == "DELETE":
            self.revoked = True
            return Answer(data={"success": "ok"})
        if path == "/v1/workouts":
            newest = sorted(self.workouts.values(), key=lambda w: w["starts"])[::-1]
            first = (params["page"] - 1) * params["per_page"]
            shown = newest[first : first + params["per_page"]]
            if not self.list_has_summaries:
                shown = [{**w, "workout_summary": None} for w in shown]
            return Answer(data={"workouts": shown, "total": len(newest)})
        workout = self.workouts.get(int(path.rsplit("/", 1)[-1]))
        return Answer(data=workout) if workout else Answer(404, {})

    def get(self, url, timeout, stream):
        content = self.files.get(url)
        return Answer(content=content) if content is not None else Answer(404)


class WahooMixin:
    """Schlüssel, die falsche Cloud, und keine Rechnungen im Hintergrund."""

    def start_wahoo(self):
        self.wahoo = FakeWahoo()
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        settings = override_settings(**KEYS, RIDE_FILES_ROOT=media)
        settings.enable()
        self.addCleanup(settings.disable)
        for target, replacement in (
            ("app_wahoo.client.requests.post", self.wahoo.post),
            ("app_wahoo.client.requests.request", self.wahoo.request),
            ("app_wahoo.client.requests.get", self.wahoo.get),
        ):
            patcher = patch(target, side_effect=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target in (
            "app_dashboard.api.services.recompute_weather_wear_for_bike.delay",
            "app_dashboard.api.tasks.settle_bulk_import.apply_async",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def connection(self, profile, **fields):
        connection = WahooConnection(
            profile=profile, wahoo_user_id=self.wahoo.user_id, **fields
        )
        connection.tokens = {
            "access": "access-0",
            "refresh": "refresh-0",
            "expires_at": int(time.time()) + 3600,
        }
        connection.save()
        return connection


class WahooTestCase(WahooMixin, APITestCase):
    def setUp(self):
        self.start_wahoo()
        self.profile = make_profile(email="rad@example.com")
        self.client.force_login(self.profile.user)
        self.bike = Bike.objects.create(athlete=self.profile, name="Rennrad")

    def begin(self) -> str:
        res = self.client.post("/api/wahoo/authorize/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return res.data["url"]

    def finish(self, **data):
        return self.client.post("/api/wahoo/connect/", data, format="json")


class ConnectTests(WahooTestCase):
    def test_without_keys_wahoo_is_not_there(self):
        with override_settings(WAHOO_CLIENT_SECRET=""):
            self.assertFalse(self.client.get("/api/wahoo/").data["available"])
            self.assertEqual(self.client.post("/api/wahoo/authorize/").status_code, 404)
            self.assertEqual(self.client.post("/api/wahoo/webhook/").status_code, 404)

    def test_connecting(self):
        query = parse_qs(urlsplit(self.begin()).query)
        self.assertEqual(
            query["redirect_uri"], ["https://kudos.example/app/wahoo-callback"]
        )
        self.assertEqual(query["scope"], ["user_read workouts_read offline_data"])

        res = self.finish(code="gut", state=query["state"][0])

        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertTrue(res.data["connected"])
        self.assertEqual(res.data["bike"], self.bike.pk)  # das einzige Rad
        connection = WahooConnection.objects.get(profile=self.profile)
        self.assertEqual(connection.wahoo_user_id, 777)
        self.assertEqual(connection.tokens["refresh"], self.wahoo.refresh)
        self.assertNotIn(self.wahoo.refresh, connection.ciphertext)

    def test_with_several_bikes_the_app_has_to_ask(self):
        Bike.objects.create(athlete=self.profile, name="Gravel")
        self.begin()

        self.assertIsNone(self.finish(code="gut").data["bike"])

    def test_a_foreign_link_does_not_connect(self):
        """Ein untergeschobener Code bringt sonst fremde Fahrten in dieses Konto."""
        self.assertEqual(self.finish(code="gut").data["code"], "wahoo_wrong_state")

        self.begin()
        res = self.finish(code="gut", state="geraten")
        self.assertEqual(res.data["code"], "wahoo_wrong_state")
        # Der Anfang ist damit verbraucht.
        self.assertEqual(self.finish(code="gut").status_code, 400)
        self.assertFalse(WahooConnection.objects.exists())

    def test_an_old_start_is_void(self):
        self.begin()
        with patch("app_wahoo.connect.time.time", return_value=time.time() + 1000):
            self.assertEqual(self.finish(code="gut").status_code, 400)

    def test_wahoo_account_of_someone_else(self):
        self.connection(make_profile())
        self.begin()

        res = self.finish(code="gut")

        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["code"], "wahoo_account_in_use")

    def test_second_wahoo_account_is_refused_the_same_one_renews(self):
        connection = self.connection(self.profile, needs_reconnect=True)
        self.begin()
        self.assertFalse(self.finish(code="gut").data["needs_reconnect"])
        connection.refresh_from_db()
        self.assertEqual(connection.tokens["access"], self.wahoo.access)

        self.wahoo.user_id = 888
        self.begin()
        self.assertEqual(
            self.finish(code="gut").data["code"], "wahoo_already_connected"
        )

    def test_wrong_code(self):
        self.begin()
        res = self.finish(code="schlecht")
        self.assertEqual(res.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(res.data["code"], "wahoo_unreachable")

    def test_only_own_bikes(self):
        self.connection(self.profile)
        theirs = Bike.objects.create(athlete=make_profile(), name="Fremd")

        res = self.client.patch("/api/wahoo/", {"bike": theirs.pk}, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        res = self.client.patch("/api/wahoo/", {"bike": self.bike.pk}, format="json")
        self.assertEqual(res.data["bike"], self.bike.pk)

    def test_needs_an_account(self):
        self.client.logout()
        for method, path in (
            ("get", ""),
            ("patch", ""),
            ("delete", ""),
            ("post", "authorize/"),
            ("post", "connect/"),
            ("post", "history/"),
        ):
            res = getattr(self.client, method)(f"/api/wahoo/{path}")
            self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN, path)


class TokenTests(WahooTestCase):
    def setUp(self):
        super().setUp()
        self.wahoo.add(1)
        self.linked = self.connection(self.profile)

    def expire(self):
        self.linked.tokens = {**self.linked.tokens, "expires_at": int(time.time())}
        self.linked.save()

    def test_a_valid_token_is_not_renewed(self):
        wahoo_client.fetch_workout(self.linked, 1)
        self.assertEqual(self.wahoo.access, "access-0")

    def test_an_expired_token_is_renewed_and_the_new_pair_kept(self):
        self.expire()

        wahoo_client.fetch_workout(self.linked, 1)

        self.linked.refresh_from_db()
        self.assertEqual(self.linked.tokens["access"], "access-1")
        self.assertEqual(self.linked.tokens["refresh"], "refresh-1")

    def test_a_token_wahoo_rejects_is_renewed_once(self):
        self.wahoo.access = "anders"

        self.assertEqual(wahoo_client.fetch_workout(self.linked, 1)["id"], 1)
        self.assertEqual(len(self.wahoo.calls), 2)

    def test_someone_else_renewed_it_meanwhile(self):
        """Das alte Refresh-Token ist da schon ungültig: nicht noch einmal erneuern."""
        stale = WahooConnection.objects.get(pk=self.linked.pk)
        self.expire()
        wahoo_client.access_token(self.linked)

        self.assertEqual(
            wahoo_client.access_token(stale, rejected="access-0"), "access-1"
        )
        self.assertEqual(self.wahoo.pair, 1)

    def test_revoked_at_wahoo(self):
        self.wahoo.revoked = True

        with self.assertRaises(wahoo_client.WahooRefused):
            wahoo_client.fetch_workout(self.linked, 1)

        res = self.client.get("/api/wahoo/")
        self.assertTrue(res.data["needs_reconnect"])
        self.wahoo.calls.clear()
        with self.assertRaises(wahoo_client.WahooRefused):
            wahoo_client.fetch_workout(self.linked, 1)
        self.assertEqual(self.wahoo.calls, [])

    def test_after_losing_the_encryption_key(self):
        WahooConnection.objects.update(ciphertext="unlesbar")
        with self.assertRaises(wahoo_client.WahooRefused):
            wahoo_client.fetch_workout(self.linked, 1)
        self.assertTrue(self.client.get("/api/wahoo/").data["needs_reconnect"])

    def test_our_own_wrong_keys_do_not_cost_anyone_the_connection(self):
        self.expire()
        with patch(
            "app_wahoo.client.requests.post",
            return_value=Answer(401, {"error": "invalid_client"}),
        ):
            with self.assertRaises(wahoo_client.WahooUnreachable):
                wahoo_client.fetch_workout(self.linked, 1)
        self.linked.refresh_from_db()
        self.assertFalse(self.linked.needs_reconnect)


@patch("app_wahoo.views.import_wahoo_workout.delay")
class WebhookTests(WahooTestCase):
    def setUp(self):
        super().setUp()
        self.linked = self.connection(self.profile)
        self.client.logout()

    def report(self, **changes):
        body = {
            "event_type": "workout_summary",
            "webhook_token": "hook-token",
            "user": {"id": 777},
            "workout_summary": {
                "file": {"url": "https://boese.example/x.fit"},
                "workout": {"id": 42},
            },
            **changes,
        }
        return self.client.post("/api/wahoo/webhook/", body, format="json")

    def test_only_the_ids_go_on(self, delay):
        self.assertEqual(self.report().status_code, 200)
        delay.assert_called_once_with(self.linked.pk, 42)

    def test_wrong_token(self, delay):
        for token in ("falsch", "", None, 5, ["hook-token"]):
            self.assertEqual(self.report(webhook_token=token).status_code, 403)
        delay.assert_not_called()

    def test_what_is_none_of_our_business_is_fine_too(self, delay):
        for changes in (
            {"user": {"id": 1}},
            {"user": None},
            {"event_type": "plan"},
            {"workout_summary": {"workout": {"id": "42; drop"}}},
            {"workout_summary": []},
        ):
            self.assertEqual(self.report(**changes).status_code, 200)
        delay.assert_not_called()

    def test_not_an_object(self, delay):
        res = self.client.post("/api/wahoo/webhook/", ["x"], format="json")
        self.assertEqual(res.status_code, 403)


class ImportTests(WahooTestCase):
    def setUp(self):
        super().setUp()
        self.linked = self.connection(self.profile, bike=self.bike)

    def fetch(self, workout_id):
        return import_wahoo_workout(self.linked.pk, workout_id)

    def test_a_ride_arrives(self):
        self.wahoo.add(1, name="Feierabendrunde")

        self.assertEqual(self.fetch(1), Outcome.ADDED)

        ride = Ride.objects.get()
        self.assertEqual(ride.source, RideSource.WAHOO)
        self.assertEqual(ride.external_id, ride_id(1))
        self.assertEqual(ride.bike, self.bike)
        self.assertEqual(ride.name, "Feierabendrunde")
        self.assertEqual(ride.start_date_utc, SUMMER)
        self.assertEqual(ride.indoor, "")
        self.assertIsNotNone(ride.track)
        self.linked.refresh_from_db()
        self.assertIsNotNone(self.linked.last_ride_at)

        # Wahoo meldet dasselbe gern mehrmals.
        self.assertEqual(self.fetch(1), Outcome.KNOWN)
        self.assertEqual(Ride.objects.count(), 1)

    def test_an_unnamed_ride_is_called_by_the_time_of_day(self):
        self.wahoo.add(1)
        self.fetch(1)
        self.assertEqual(Ride.objects.get().name, "Morgenrunde")

    def test_indoors_has_no_place(self):
        self.wahoo.add(1, type_id=INDOOR)
        self.fetch(1)
        ride = Ride.objects.get()
        self.assertEqual(ride.indoor, "direct")
        self.assertIsNone(ride.start_latlng)

    def test_only_cycling(self):
        for number, type_id in enumerate((RUNNING, MOTORBIKE, None), start=1):
            self.wahoo.add(number, type_id=type_id)
            self.assertEqual(self.fetch(number), Outcome.NOT_CYCLING)
        self.assertFalse(Ride.objects.exists())

    def test_without_a_file_the_figures_count(self):
        self.wahoo.add(1, file=False)
        self.wahoo.add(2, start=SUMMER + timedelta(days=1), file=b"kaputt")

        self.assertEqual(self.fetch(1), Outcome.ADDED)
        self.assertEqual(self.fetch(2), Outcome.ADDED)

        ride = Ride.objects.get(external_id=ride_id(1))
        self.assertEqual(ride.source, RideSource.WAHOO)
        self.assertEqual(ride.distance, 24909.71)
        self.assertEqual(ride.moving_time, 3179)
        self.assertEqual(ride.elapsed_time, 3600)
        self.assertEqual(ride.ascent_m, 450)
        self.assertEqual(ride.start_date_utc, SUMMER)
        self.assertEqual(ride.start_date.hour, 8)  # Ortszeit
        self.assertIsNone(ride.track)

    def test_nothing_to_go_by(self):
        self.wahoo.add(1, file=False, distance_accum=None)
        self.wahoo.add(2)["workout_summary"] = None
        self.assertEqual(self.fetch(1), Outcome.EMPTY)
        self.assertEqual(self.fetch(2), Outcome.UNFINISHED)
        self.assertEqual(self.fetch(3), "gibt es nicht")

    def test_the_bike_computer_recorded_the_same_ride(self):
        Ride.objects.create(
            athlete=self.profile,
            name="Radcomputer",
            source=RideSource.RECORDER,
            distance=2600,
            start_date=SUMMER,
            start_date_utc=SUMMER - timedelta(minutes=4),
            elapsed_time=1200,
        )
        self.wahoo.add(1)
        self.wahoo.add(2, file=False)

        self.assertEqual(self.fetch(1), Outcome.DUPLICATE)
        self.assertEqual(self.fetch(2), Outcome.DUPLICATE)

    def test_a_retired_bike_gets_no_new_rides(self):
        Bike.objects.filter(pk=self.bike.pk).update(retired=True)
        self.wahoo.add(1)
        self.fetch(1)
        self.assertIsNone(Ride.objects.get().bike)

    def test_what_someone_deleted_here_stays_away(self):
        self.wahoo.add(1)
        self.fetch(1)

        res = self.client.delete(f"/api/activities/{Ride.objects.get().pk}/")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(self.fetch(1), Outcome.DELETED)

    def test_wahoo_wants_a_break(self):
        self.wahoo.add(1)
        self.wahoo.budget = 0
        with (
            patch.object(import_wahoo_workout, "retry", side_effect=Retry) as retry,
            self.assertRaises(Retry),
        ):
            self.fetch(1)
        self.assertEqual(retry.call_args.kwargs["countdown"], 1800)

    def test_file_only_over_https(self):
        with self.assertRaises(wahoo_client.WahooUnreachable):
            wahoo_client.download("http://cdn.wahoo.example/1.fit")


@patch("app_wahoo.tasks.fetch_wahoo_history.apply_async")
@patch("app_wahoo.tasks.fetch_wahoo_history.delay")
class HistoryTests(WahooTestCase):
    def setUp(self):
        super().setUp()
        self.linked = self.connection(self.profile, bike=self.bike)
        for number in range(1, 36):
            self.wahoo.add(
                number,
                start=SUMMER - timedelta(days=number),
                type_id=RUNNING if number % 7 == 0 else MOUNTAIN,
            )

    def state(self):
        return self.client.get("/api/wahoo/").data["history"]

    def test_page_by_page(self, delay, apply_async):
        res = self.client.post("/api/wahoo/history/")
        self.assertEqual(res.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(res.data["history"]["status"], "running")
        delay.assert_called_once_with(self.linked.pk)
        # Ein zweiter Tipp startet nichts.
        self.client.post("/api/wahoo/history/")
        delay.assert_called_once()

        self.assertEqual(history_step(self.linked.pk), "weiter")
        delay.assert_called_with(self.linked.pk, 2)
        self.assertEqual(self.state()["seen"], 30)

        self.assertEqual(history_step(self.linked.pk, 2), "fertig")
        state = self.state()
        self.assertEqual(
            (state["status"], state["total"], state["seen"], state["added"]),
            ("done", 35, 35, 30),
        )
        self.assertEqual(Ride.objects.filter(bike=self.bike).count(), 30)
        # Die Liste trägt alles schon bei sich: zwei Anfragen für 35 Trainings.
        self.assertEqual(len(self.wahoo.calls), 2)
        self.linked.refresh_from_db()
        self.assertIsNone(self.linked.last_ride_at)

    def test_once_more_finds_nothing_new(self, delay, apply_async):
        for _ in range(2):
            self.client.post("/api/wahoo/history/")
            history_step(self.linked.pk)
            history_step(self.linked.pk, 2)
        self.assertEqual(self.state()["added"], 0)
        self.assertEqual(Ride.objects.count(), 30)

    def test_wahoo_wants_a_break(self, delay, apply_async):
        self.client.post("/api/wahoo/history/")
        self.wahoo.list_has_summaries = False
        self.wahoo.budget = 4  # die Liste und drei Trainings

        self.assertEqual(history_step(self.linked.pk), "wartet auf Wahoo")

        self.assertEqual(Ride.objects.count(), 3)
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertGreater(state["resume_at"], timezone.now() + timedelta(minutes=29))
        self.assertEqual(apply_async.call_args.args[0], (self.linked.pk, 1, 0))
        self.assertEqual(apply_async.call_args.kwargs["countdown"], 1800)

    def test_gives_up_after_some_attempts(self, delay, apply_async):
        self.client.post("/api/wahoo/history/")
        with patch(
            "app_wahoo.client.requests.request", side_effect=requests.ConnectionError
        ):
            self.assertEqual(history_step(self.linked.pk), "später noch einmal")
            self.assertEqual(history_step(self.linked.pk, 1, 4), "abgebrochen")
        self.assertEqual(self.state()["status"], "failed")

    def test_one_broken_workout_does_not_stop_the_rest(self, delay, apply_async):
        self.client.post("/api/wahoo/history/")
        real = import_workout

        def sometimes(connection, workout, **kwargs):
            if workout["id"] == 3:
                raise KeyError("starts")
            return real(connection, workout, **kwargs)

        with patch("app_wahoo.history.import_workout", side_effect=sometimes):
            self.assertEqual(history_step(self.linked.pk), "weiter")
        self.assertEqual(self.state()["seen"], 30)

    def test_revoked_meanwhile(self, delay, apply_async):
        self.client.post("/api/wahoo/history/")
        self.wahoo.revoked = True
        self.assertEqual(history_step(self.linked.pk), "neu verbinden")
        self.assertEqual(self.state()["status"], "failed")
        self.assertEqual(self.client.post("/api/wahoo/history/").status_code, 409)

    def test_a_torn_chain_can_start_again(self, delay, apply_async):
        self.client.post("/api/wahoo/history/")
        long_ago = timezone.now() - STALE_AFTER - timedelta(minutes=1)
        WahooConnection.objects.update(history_beat_at=long_ago)
        self.assertEqual(self.state()["status"], "failed")
        # Wartet sie auf Wahoo, ist sie nicht abgerissen.
        WahooConnection.objects.update(history_resume_at=timezone.now())
        self.assertEqual(self.state()["status"], "running")

        WahooConnection.objects.update(history_resume_at=None)
        self.client.post("/api/wahoo/history/")
        self.assertEqual(delay.call_count, 2)

    def test_disconnected_meanwhile(self, delay, apply_async):
        self.assertEqual(history_step(self.linked.pk), "nichts zu tun")
        self.assertEqual(history_step(0), "nichts zu tun")
        self.linked.refresh_from_db()
        self.assertEqual(self.linked.history_status, "")
        self.assertNotEqual(self.linked.history_status, HistoryStatus.RUNNING)


class DisconnectTests(WahooMixin, WheelScenario):
    def setUp(self):
        super().setUp()
        self.start_wahoo()
        self.profile = self.bike.athlete
        self.linked = self.connection(self.profile, bike=self.bike)
        self.wheel = self.assembly(self.rear_group, "Alu", self.tire_rear, "Conti")
        self.tire = self.part_in(self.wheel, self.tire_rear)
        self.interval = MaintenanceInterval.objects.create(
            bike=self.bike, label="Kette ölen", interval_km=300
        )
        self.ride(900, weather=RAINY, source=RideSource.WAHOO)
        self.own = self.ride(50, source=RideSource.RECORDER)

    def worn(self) -> tuple:
        WeatherWearService.recompute_bike(self.bike)
        wear = compute_wear(Component.objects.get(pk=self.tire.pk))
        interval = MaintenanceInterval.objects.get(pk=self.interval.pk)
        return wear["wear_km"], wear["wear_ratio"], interval.km_since_done()

    def test_the_choice_is_mandatory(self):
        res = self.client.delete("/api/wahoo/")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(WahooConnection.objects.exists())

    def test_keeping_the_rides(self):
        res = self.client.delete("/api/wahoo/?rides=keep")

        self.assertEqual(res.data["deleted_rides"], 0)
        self.assertFalse(res.data["connected"])
        self.assertEqual(res.data["rides"], 1)
        self.assertEqual(Ride.objects.count(), 2)
        self.assertTrue(self.wahoo.revoked)
        self.assertFalse(WahooConnection.objects.exists())

        # Später doch noch löschen geht ohne Verbindung.
        res = self.client.delete("/api/wahoo/?rides=delete")
        self.assertEqual(res.data["deleted_rides"], 1)

    def test_deleting_them_leaves_the_wear_where_it_was(self):
        before = self.worn()

        res = self.client.delete("/api/wahoo/?rides=delete")

        self.assertEqual(res.data["deleted_rides"], 1)
        self.assertEqual(list(Ride.objects.values_list("pk", flat=True)), [self.own.pk])
        self.assertEqual(self.worn(), before)
        tire = Component.objects.get(pk=self.tire.pk)
        self.assertTrue(component_has_partner_data(tire))

    def test_wahoo_is_down(self):
        with patch(
            "app_wahoo.client.requests.request", side_effect=requests.ConnectionError
        ):
            res = self.client.delete("/api/wahoo/?rides=keep")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(WahooConnection.objects.exists())

    def test_deleting_the_account_revokes_too(self):
        res = self.client.delete("/api/strava/me/?confirm=true")
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(self.wahoo.revoked)
        self.assertFalse(WahooConnection.objects.exists())

    def test_the_export_has_the_connection_without_the_tokens(self):
        from app_auth.export import account_data

        exported = account_data(self.profile)["wahoo_connection"]
        self.assertEqual(exported["wahoo_user_id"], 777)
        self.assertNotIn("ciphertext", exported)
