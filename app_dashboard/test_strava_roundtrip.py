"""
Selbst erfasste Fahrten und Strava: hochladen, zurückmelden, nichts doppelt — und
trennen, ohne dass der Verschleiß-Stand verloren geht.

(`api/strava_upload.py`, `api/services.py::link_to_local_ride`,
`api/strava_disconnect.py`, Webhook in `app_strava_webhook/api/tasks.py`)
"""

import shutil
import tempfile
import uuid
from datetime import datetime
from datetime import timezone as dt_timezone
from unittest.mock import Mock, patch

import requests
from django.core import mail
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework import status

from app_auth.models import StravaConnection
from app_dashboard.api.partner_policy import (
    component_has_partner_data,
    components_have_partner_data,
)
from app_dashboard.api.services import StravaImportService
from app_dashboard.api.strava_upload import (
    UploadOutcome,
    link_ride_to_strava,
    upload_step,
)
from app_dashboard.models import Ride, RideSource, StravaUpload
from app_dashboard.ride_file_samples import make_gpx
from app_maintenance.api.serializers import compute_wear
from app_maintenance.models import Component, MaintenanceInterval
from app_maintenance.test_part_lifecycle import RAINY, WheelScenario
from app_strava_webhook.api.tasks import process_strava_webhook

P = "/api/maintenance"
START = datetime(2026, 7, 1, 6, 0, tzinfo=dt_timezone.utc)
START_LOCAL = datetime(2026, 7, 1, 8, 0, tzinfo=dt_timezone.utc)


def response(status_code=200, body=None):
    res = Mock()
    res.status_code = status_code
    res.json.return_value = body if body is not None else {}
    return res


class StravaTestCase(WheelScenario):
    """Ein Konto mit Strava (inkl. Upload-Recht) und Dateien in einem Temp-Ordner."""

    def setUp(self):
        super().setUp()
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        override = override_settings(RIDE_FILES_ROOT=root)
        override.enable()
        self.addCleanup(override.disable)

        connection = self.profile.strava
        connection.scope = "activity:read_all,activity:write"
        connection.save()
        self.bike.strava_bike_id = "b42"
        self.bike.save()

        # Celery läuft im Test nicht; was angestoßen wird, prüfen die Tests selbst.
        for target in (
            "app_dashboard.api.tasks.upload_ride_to_strava.delay",
            "app_maintenance.api.tasks.recompute_weather_wear_for_bike.delay",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def local_ride(
        self, *, with_file=True, distance=2224.0, source=RideSource.RECORDER, **extra
    ) -> Ride:
        ride = Ride.objects.create(
            athlete=self.profile,
            bike=self.bike,
            source=source,
            external_id=uuid.uuid4(),
            name="Feierabend",
            distance=distance,
            start_date=START_LOCAL,
            start_date_utc=START,
            elapsed_time=900,
            **extra,
        )
        if with_file:
            ride.source_file.save("fahrt.gpx", ContentFile(make_gpx(START)))
        return ride

    def activity(self, activity_id=555, **extra) -> dict:
        """Wie Strava sie per `GET /activities/{id}` liefert."""
        return {
            "id": activity_id,
            "name": "Feierabend",
            "type": "Ride",
            "sport_type": "Ride",
            "distance": 2230.0,
            "start_date": "2026-07-01T06:00:30Z",
            "start_date_local": "2026-07-01T08:00:30Z",
            "elapsed_time": 900,
            "gear_id": "b42",
            "map": {"summary_polyline": ""},
            **extra,
        }


@patch("app_dashboard.api.strava_upload.strava_request")
class UploadTests(StravaTestCase):
    def test_upload_links_the_ride_and_sets_the_bike(self, strava):
        ride = self.local_ride()
        StravaUpload.objects.create(ride=ride, options={"sport_type": "GravelRide"})
        strava.side_effect = [
            response(
                201, {"id": 77, "status": "Your activity is still being processed."}
            ),
            response(200, {"id": 77, "activity_id": None}),
            response(200, {"id": 77, "activity_id": 555}),
            response(200, {}),  # PUT /activities
        ]

        self.assertEqual(upload_step(ride.pk), UploadOutcome.PROCESSING)
        sent = strava.call_args_list[0].kwargs["data"]
        self.assertEqual(sent["external_id"], str(ride.external_id))
        self.assertEqual(upload_step(ride.pk), UploadOutcome.PROCESSING)
        self.assertEqual(upload_step(ride.pk), UploadOutcome.DONE)

        ride.refresh_from_db()
        self.assertEqual(ride.strava_id, 555)
        self.assertEqual(ride.source, RideSource.RECORDER)  # bleibt eine eigene Fahrt
        self.assertEqual(StravaUpload.objects.get(ride=ride).status, "done")
        tags = strava.call_args_list[3].kwargs["json"]
        self.assertEqual(tags, {"gear_id": "b42", "sport_type": "GravelRide"})

    def test_duplicate_on_strava_is_linked_not_reported(self, strava):
        """Der Garmin hat sie selbst hochgeladen."""
        ride = self.local_ride()
        StravaUpload.objects.create(ride=ride)
        strava.side_effect = [
            response(
                201,
                {
                    "id": 78,
                    "error": "fahrt.gpx duplicate of <a href='/activities/9001' "
                    "target='_blank'>Feierabend</a>",
                },
            ),
            response(200, {}),
        ]

        self.assertEqual(upload_step(ride.pk), UploadOutcome.DONE)

        ride.refresh_from_db()
        self.assertEqual(ride.strava_id, 9001)

    def test_temporary_errors_are_retried(self, strava):
        ride = self.local_ride()
        StravaUpload.objects.create(ride=ride)
        strava.return_value = response(503, {})

        self.assertEqual(upload_step(ride.pk), UploadOutcome.RETRY)
        self.assertEqual(StravaUpload.objects.get(ride=ride).status, "pending")

    def test_rejected_file_fails_and_the_ride_stays(self, strava):
        ride = self.local_ride()
        StravaUpload.objects.create(ride=ride)
        strava.return_value = response(201, {"id": 79, "error": "Datei unlesbar"})

        self.assertEqual(upload_step(ride.pk), UploadOutcome.FAILED)
        upload = StravaUpload.objects.get(ride=ride)
        self.assertEqual((upload.status, upload.error), ("failed", "Datei unlesbar"))
        self.assertTrue(Ride.objects.filter(pk=ride.pk).exists())

    def test_manual_ride_becomes_a_manual_activity(self, strava):
        ride = self.local_ride(with_file=False, source=RideSource.MANUAL)
        StravaUpload.objects.create(ride=ride)
        strava.side_effect = [response(201, {"id": 600}), response(200, {})]

        self.assertEqual(upload_step(ride.pk), UploadOutcome.DONE)

        method, url = strava.call_args_list[0].args[1:3]
        self.assertEqual((method, url.rsplit("/", 1)[-1]), ("POST", "activities"))
        self.assertEqual(
            strava.call_args_list[0].kwargs["data"]["start_date_local"],
            "2026-07-01T08:00:00Z",
        )
        ride.refresh_from_db()
        self.assertEqual(ride.strava_id, 600)

    def test_nothing_to_do_once_the_webhook_linked_it(self, strava):
        ride = self.local_ride(strava_id=555)
        StravaUpload.objects.create(ride=ride, upload_id=77, status="processing")

        self.assertEqual(upload_step(ride.pk), UploadOutcome.DONE)
        strava.assert_not_called()


class NoDuplicatesTests(StravaTestCase):
    """Strava meldet unsere eigene Fahrt zurück — sie darf nicht zweimal dastehen."""

    @patch("app_dashboard.api.services.StravaStreamService.fetch_activity_streams")
    def test_webhook_before_the_upload_finished_links_instead_of_importing(
        self, streams
    ):
        ride = self.local_ride()
        StravaUpload.objects.create(ride=ride, upload_id=77, status="processing")

        result = StravaImportService.sync_activity_to_db(
            self.activity(external_id=f"{ride.external_id}.gpx"), self.profile
        )

        self.assertIsNone(result)  # nichts neu angelegt
        self.assertEqual(Ride.objects.count(), 1)
        ride.refresh_from_db()
        self.assertEqual(ride.strava_id, 555)
        self.assertEqual(StravaUpload.objects.get(ride=ride).status, "done")
        streams.assert_not_called()

    @patch("app_dashboard.api.services.StravaStreamService.fetch_activity_streams")
    def test_without_external_id_start_time_and_distance_decide(self, streams):
        ride = self.local_ride()

        StravaImportService.sync_activity_to_db(
            self.activity(external_id="garmin_push_1"), self.profile
        )

        self.assertEqual(Ride.objects.count(), 1)
        ride.refresh_from_db()
        self.assertEqual(ride.strava_id, 555)

    @patch(
        "app_dashboard.api.services.StravaStreamService.fetch_activity_streams",
        return_value=None,
    )
    def test_a_different_ride_is_imported(self, streams):
        self.local_ride()

        StravaImportService.sync_activity_to_db(
            self.activity(
                activity_id=556,
                start_date="2026-07-01T16:00:00Z",
                start_date_local="2026-07-01T18:00:00Z",
            ),
            self.profile,
        )

        self.assertEqual(Ride.objects.count(), 2)
        self.assertEqual(Ride.objects.get(strava_id=556).source, RideSource.STRAVA)

    @patch("app_dashboard.api.strava_upload.strava_request", return_value=response())
    def test_copy_imported_by_a_racing_webhook_is_removed(self, strava):
        ride = self.local_ride()
        copy = Ride.objects.create(
            athlete=self.profile,
            bike=self.bike,
            name="Kopie",
            strava_id=555,
            source=RideSource.STRAVA,
            distance=2230,
        )

        link_ride_to_strava(ride, 555)

        self.assertFalse(Ride.objects.filter(pk=copy.pk).exists())
        ride.refresh_from_db()
        self.assertEqual(ride.strava_id, 555)

    def test_import_endpoint_queues_the_upload(self):
        res = self.client.post(
            "/api/activities/import/",
            {
                "file": SimpleUploadedFile("f.gpx", make_gpx(START)),
                "source": "recorder",
                "external_id": str(uuid.uuid4()),
                "sport_type": "GravelRide",
                "commute": "true",
            },
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        self.assertEqual(res.data["strava_upload"]["status"], "pending")
        upload = StravaUpload.objects.get(ride_id=res.data["id"])
        self.assertEqual(upload.options["sport_type"], "GravelRide")
        self.assertTrue(upload.options["commute"])

    def test_upload_can_be_switched_off(self):
        self.profile.auto_upload_to_strava = False
        self.profile.save()

        res = self.client.post(
            "/api/activities/import/",
            {"file": SimpleUploadedFile("f.gpx", make_gpx(START))},
            format="multipart",
        )

        self.assertEqual(res.data["strava_upload"]["status"], "off")
        self.assertFalse(StravaUpload.objects.exists())

    def test_missing_write_scope_is_reported(self):
        connection = self.profile.strava
        connection.scope = "activity:read_all"
        connection.save()

        res = self.client.post(
            "/api/activities/import/",
            {"file": SimpleUploadedFile("f.gpx", make_gpx(START))},
            format="multipart",
        )

        self.assertEqual(res.data["strava_upload"]["status"], "scope_missing")
        ride_id = res.data["id"]
        retry = self.client.post(f"/api/activities/{ride_id}/strava-upload/", {})
        self.assertEqual(retry.data["code"], "scope_missing")

    def test_retry_after_a_failure(self):
        ride = self.local_ride()
        StravaUpload.objects.create(ride=ride, status="failed", error="weg")

        res = self.client.post(f"/api/activities/{ride.pk}/strava-upload/", {})

        self.assertEqual(res.status_code, status.HTTP_202_ACCEPTED)
        upload = StravaUpload.objects.get(ride=ride)
        self.assertEqual((upload.status, upload.error), ("pending", ""))


class OnlyCyclingTests(StravaTestCase):
    """Von Strava kommen nur Radfahrten an — Lauf, Schwimmen & Co. bleiben draußen."""

    @patch(
        "app_dashboard.api.services.StravaStreamService.fetch_activity_streams",
        return_value=None,
    )
    def test_cycling_sport_types_are_imported(self, streams):
        for i, sport in enumerate(("GravelRide", "MountainBikeRide", "VirtualRide")):
            ride = StravaImportService.sync_activity_to_db(
                self.activity(activity_id=600 + i, type="Ride", sport_type=sport),
                self.profile,
            )
            self.assertIsNotNone(ride, sport)
        self.assertEqual(Ride.objects.count(), 3)

    @patch("app_dashboard.api.services.StravaStreamService.fetch_activity_streams")
    def test_other_sports_are_skipped(self, streams):
        for i, sport in enumerate(("Run", "Swim", "Hike", "Walk", "TrailRun")):
            result = StravaImportService.sync_activity_to_db(
                self.activity(activity_id=700 + i, type=sport, sport_type=sport),
                self.profile,
            )
            self.assertIsNone(result, sport)
        self.assertFalse(Ride.objects.exists())
        streams.assert_not_called()

    @patch("app_dashboard.api.services.StravaStreamService.fetch_activity_streams")
    def test_sport_type_wins_over_legacy_type(self, streams):
        result = StravaImportService.sync_activity_to_db(
            self.activity(type="Ride", sport_type="Run"), self.profile
        )
        self.assertIsNone(result)
        self.assertFalse(Ride.objects.exists())

    @patch("app_dashboard.api.services.StravaStreamService.fetch_activity_streams")
    def test_a_run_does_not_link_to_a_local_ride(self, streams):
        ride = self.local_ride()
        StravaImportService.sync_activity_to_db(
            self.activity(type="Run", sport_type="Run"), self.profile
        )
        ride.refresh_from_db()
        self.assertIsNone(ride.strava_id)


class WebhookTests(StravaTestCase):
    """
    Der Webhook ist nicht signiert, also entscheidet vor dem Löschen Strava: `strava`
    ist die Antwort auf die Rückfrage.
    """

    def setUp(self):
        super().setUp()
        patcher = patch("app_strava_webhook.api.tasks.strava_get")
        self.strava = patcher.start()
        self.addCleanup(patcher.stop)
        self.strava.return_value = self.answer(404)

    @staticmethod
    def answer(status_code: int) -> requests.Response:
        res = requests.Response()
        res.status_code = status_code
        return res

    def send(self, **event):
        athlete_id = self.profile.strava.athlete_id
        return process_strava_webhook(
            {"owner_id": athlete_id, "object_id": athlete_id, **event}
        )

    def revoke_event(self):
        return self.send(
            object_type="athlete",
            aspect_type="update",
            updates={"authorized": "false"},
        )

    def is_connected(self) -> bool:
        return StravaConnection.objects.filter(profile=self.profile).exists()

    def test_forged_revocation_deletes_nothing(self):
        ride = self.ride(10)
        self.strava.return_value = self.answer(200)

        self.revoke_event()

        self.assertTrue(self.is_connected())
        self.assertTrue(Ride.objects.filter(pk=ride.pk).exists())

    def test_forged_delete_keeps_the_ride(self):
        ride = self.ride(10)
        self.strava.return_value = self.answer(200)

        self.send(
            object_type="activity", aspect_type="delete", object_id=ride.strava_id
        )

        self.assertTrue(Ride.objects.filter(pk=ride.pk).exists())

    def test_strava_outage_deletes_nothing_yet(self):
        ride = self.ride(10)
        for answer in (self.answer(503), self.answer(429)):
            self.strava.return_value = answer
            with self.assertRaises(requests.HTTPError):
                self.revoke_event()

        self.assertTrue(self.is_connected())
        self.assertTrue(Ride.objects.filter(pk=ride.pk).exists())

    def test_refused_token_refresh_counts_as_revoked(self):
        self.strava.side_effect = requests.HTTPError(response=self.answer(400))

        self.revoke_event()

        self.assertFalse(self.is_connected())

    def test_someone_elses_activity_is_not_imported(self):
        res = self.answer(200)
        res._content = b'{"id": 77, "athlete": {"id": 1}, "sport_type": "Ride"}'
        self.strava.return_value = res

        self.send(object_type="activity", aspect_type="create", object_id=77)

        self.assertFalse(Ride.objects.filter(strava_id=77).exists())

    def test_deleting_our_ride_on_strava_only_unlinks_it(self):
        ride = self.local_ride(strava_id=555)

        process_strava_webhook(
            {
                "object_type": "activity",
                "aspect_type": "delete",
                "object_id": 555,
                "owner_id": self.profile.strava.athlete_id,
            }
        )

        ride.refresh_from_db()
        self.assertIsNone(ride.strava_id)

    def test_deleting_a_strava_ride_removes_it(self):
        ride = self.ride(10)

        process_strava_webhook(
            {
                "object_type": "activity",
                "aspect_type": "delete",
                "object_id": ride.strava_id,
                "owner_id": self.profile.strava.athlete_id,
            }
        )

        self.assertFalse(Ride.objects.filter(pk=ride.pk).exists())

    @patch("app_dashboard.api.strava_disconnect.requests.post")
    def test_revoking_access_on_strava_disconnects(self, revoke):
        self.strava.return_value = self.answer(401)
        self.ride(10)
        own = self.local_ride(strava_id=999)

        process_strava_webhook(
            {
                "object_type": "athlete",
                "aspect_type": "update",
                "object_id": self.profile.strava.athlete_id,
                "owner_id": self.profile.strava.athlete_id,
                "updates": {"authorized": "false"},
            }
        )

        self.assertFalse(StravaConnection.objects.filter(profile=self.profile).exists())
        self.assertEqual(list(Ride.objects.values_list("pk", flat=True)), [own.pk])
        revoke.assert_not_called()  # Strava hat schon widerrufen


@patch("app_dashboard.api.strava_disconnect.requests.post")
class DisconnectTests(StravaTestCase):
    def setUp(self):
        super().setUp()
        self.profile.user.email = "rad@example.com"
        self.profile.user.save()
        self.wheel = self.assembly(self.rear_group, "Alu", self.tire_rear, "Conti")
        self.tire = self.part_in(self.wheel, self.tire_rear)
        self.interval = MaintenanceInterval.objects.create(
            bike=self.bike, label="Kette ölen", interval_km=300
        )

    def snapshot(self) -> dict:
        from app_maintenance.api.services import WeatherWearService

        WeatherWearService.recompute_bike(self.bike)
        tire = Component.objects.get(pk=self.tire.pk)
        wear = compute_wear(tire)
        interval = MaintenanceInterval.objects.get(pk=self.interval.pk)
        return {
            "wear_km": wear["wear_km"],
            "weather_wear_km": wear["weather_wear_km"],
            "status": wear["warn_status_overall"],
            "ratio": wear["wear_ratio"],
            "interval_km": interval.km_since_done(),
            "interval_status": interval.status(),
        }

    def test_wear_stays_exactly_where_it_was(self, revoke):
        self.ride(1500, weather=RAINY)
        self.post(f"{P}/components/{self.tire.id}/check/", {"condition_pct": 70})
        self.ride(900, weather=RAINY)
        own = self.ride(50, source=RideSource.RECORDER)
        self.post(f"{P}/intervals/{self.interval.id}/log/")
        self.ride(200)
        before = self.snapshot()

        res = self.client.delete("/api/strava/connection/?confirm=true")

        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual(res.data["deleted_rides"], 3)
        self.assertEqual(self.snapshot(), before)
        # Nur die eigene Fahrt ist noch da.
        self.assertEqual(list(Ride.objects.values_list("pk", flat=True)), [own.pk])

    def test_later_recompute_keeps_the_weather_status(self, revoke):
        """Die Baseline der Prüfung wird nachgerechnet; der Übertrag muss das überleben."""
        self.post(f"{P}/components/{self.tire.id}/check/", {"condition_pct": 70})
        self.ride(2000, weather=RAINY)
        before = self.snapshot()
        self.client.delete("/api/strava/connection/?confirm=true")

        self.client.patch(
            f"{P}/components/{self.tire.id}/", {"notes": "x"}, format="json"
        )
        self.ride(1, source=RideSource.RECORDER)

        self.assertAlmostEqual(self.snapshot()["ratio"], before["ratio"], delta=0.002)

    def test_ai_stays_blocked_for_carried_strava_km(self, revoke):
        self.ride(500, weather=RAINY)
        self.client.delete("/api/strava/connection/?confirm=true")

        tire = Component.objects.get(pk=self.tire.pk)
        self.assertTrue(component_has_partner_data(tire))
        self.assertTrue(components_have_partner_data(self.bike, [tire]))

    def test_part_without_strava_km_stays_free_for_ai(self, revoke):
        self.ride(500, source=RideSource.RECORDER)
        self.client.delete("/api/strava/connection/?confirm=true")

        tire = Component.objects.get(pk=self.tire.pk)
        self.assertFalse(component_has_partner_data(tire))

    def test_a_new_check_or_done_starts_from_zero_again(self, revoke):
        self.ride(1500)
        self.post(f"{P}/components/{self.tire.id}/check/", {"condition_pct": 70})
        self.ride(100)
        self.client.delete("/api/strava/connection/?confirm=true")

        self.post(f"{P}/intervals/{self.interval.id}/log/")

        interval = MaintenanceInterval.objects.get(pk=self.interval.pk)
        self.assertEqual(interval.km_since_done(), 0)

    def test_strava_is_cleaned_up_and_revoked(self, revoke):
        self.ride(10)
        own = self.local_ride(strava_id=999)
        StravaUpload.objects.create(ride=own, status="done")

        self.client.delete("/api/strava/connection/?confirm=true")

        self.assertFalse(StravaConnection.objects.filter(profile=self.profile).exists())
        own.refresh_from_db()
        self.assertIsNone(own.strava_id)
        self.assertTrue(own.source_file)  # die eigene Datei bleibt
        self.bike.refresh_from_db()
        self.assertIsNone(self.bike.strava_bike_id)
        revoke.assert_called_once()
        self.assertEqual(
            self.client.get("/api/strava/me/").data["strava_connected"], False
        )

    def test_deletion_is_confirmed_in_writing(self, revoke):
        self.ride(10)

        self.client.delete("/api/strava/connection/?confirm=true")

        self.assertEqual(mail.outbox[-1].to, ["rad@example.com"])
        self.assertIn("1 Fahrt von Strava gelöscht", mail.outbox[-1].body)

    def test_needs_confirmation(self, revoke):
        self.ride(10)

        res = self.client.delete("/api/strava/connection/")

        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data["strava_rides"], 1)
        self.assertTrue(StravaConnection.objects.filter(profile=self.profile).exists())
        revoke.assert_not_called()


class DeviceNameTests(StravaTestCase):
    """Garmin-Daten müssen als solche erkennbar sein (Strava API Policy §4.4)."""

    @patch(
        "app_dashboard.api.services.StravaStreamService.fetch_activity_streams",
        return_value=None,
    )
    def test_device_from_the_detail_view_is_kept_by_a_later_list_sync(self, _):
        StravaImportService.sync_activity_to_db(
            self.activity(device_name="Garmin Edge 530"), self.profile
        )
        StravaImportService.sync_activity_to_db(self.activity(), self.profile)

        ride = Ride.objects.get(strava_id=555)
        self.assertEqual(ride.device_name, "Garmin Edge 530")
        self.client.force_authenticate(self.profile.user)
        detail = self.client.get(f"/api/activities/{ride.pk}/")
        self.assertEqual(detail.data["device_name"], "Garmin Edge 530")
