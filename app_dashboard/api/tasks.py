import logging

import requests
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.utils import timezone
from django.utils.translation import gettext_noop

from app_auth.models import StravaConnection

from .services import StravaSyncService

logger = logging.getLogger("my_app_debug")


@shared_task
def run_strava_sync(connection_id):
    connection = StravaConnection.objects.select_related("profile").get(
        pk=connection_id
    )

    try:
        count = StravaSyncService.full_sync(connection)
        connection.sync_status = "success"
        connection.last_sync_count = count
        connection.sync_error = ""
    except SoftTimeLimitExceeded:
        connection.sync_status = "error"
        connection.sync_error = gettext_noop(
            "Synchronisation abgebrochen (Zeitlimit überschritten)"
        )
        logger.error(
            "Strava-Sync für Athlet %s abgebrochen (Soft Time Limit).",
            connection.athlete_id,
        )
    except requests.exceptions.HTTPError as e:
        connection.sync_status = "error"
        status_code = e.response.status_code if e.response is not None else None
        if status_code == 403:
            connection.sync_error = gettext_noop(
                "Strava-Zugriff unzureichend. Bitte Strava-Konto neu verbinden."
            )
        else:
            connection.sync_error = gettext_noop(
                "Synchronisation mit Strava fehlgeschlagen"
            )
        logger.exception(
            "Strava-Sync für Athlet %s fehlgeschlagen (Strava-API-Fehler).",
            connection.athlete_id,
        )
    except Exception:
        connection.sync_status = "error"
        connection.sync_error = gettext_noop("Synchronisation fehlgeschlagen")
        logger.exception(
            "Strava-Sync für Athlet %s fehlgeschlagen.", connection.athlete_id
        )
    finally:
        # Nur übernehmen, wenn der Sync in der Zwischenzeit nicht manuell
        # abgebrochen wurde (sonst würde ein Race das "cancelled" überschreiben).
        StravaConnection.objects.filter(pk=connection.pk, sync_status="running").update(
            sync_status=connection.sync_status,
            sync_finished_at=timezone.now(),
            sync_error=connection.sync_error,
            last_sync_count=connection.last_sync_count,
        )


#: Strava verarbeitet meist in Sekunden, selten in Minuten. Erst dicht, dann seltener
#: nachfragen — und nach rund einer Stunde aufgeben (Status bleibt `processing`, ein
#: erneuter Anstoß über `activities/<id>/strava-upload/` macht dort weiter).
UPLOAD_POLL_COUNTDOWNS = [3, 5, 5, 10, 10, 15, 20, 30, 30, 60, 60, 120, 120, 300]
UPLOAD_MAX_RETRIES = 30


@shared_task(bind=True, max_retries=UPLOAD_MAX_RETRIES)
def upload_ride_to_strava(self, ride_id: int):
    from .strava_upload import UploadOutcome, upload_step

    outcome = upload_step(ride_id)
    if outcome in (UploadOutcome.PROCESSING, UploadOutcome.RETRY):
        step = min(self.request.retries, len(UPLOAD_POLL_COUNTDOWNS) - 1)
        try:
            raise self.retry(countdown=UPLOAD_POLL_COUNTDOWNS[step])
        except self.MaxRetriesExceededError:
            logger.warning(
                "Upload von Fahrt %s: Strava hat nicht geantwortet.", ride_id
            )
            return "timeout"
    return outcome


@shared_task(bind=True, max_retries=24)
def settle_bulk_import(self, profile_id: int, ride_id: int) -> str:
    """Nach dem Mitbringen vieler Fahrten einmal rechnen (`bulk_import.py`)."""
    from .bulk_import import WAIT_FOR_WEATHER_S, settle

    outcome = settle(profile_id, ride_id)
    if outcome == "wetter läuft noch" and not self.request.is_eager:
        raise self.retry(countdown=WAIT_FOR_WEATHER_S)
    return outcome


@shared_task
def backfill_ride_weather(
    profile_id: int, before_id: int | None = None, attempt: int = 0
) -> str:
    """Wetter alter Fahrten nach der Einwilligung nachholen (`weather_backfill.py`)."""
    from .weather_backfill import backfill_step

    return backfill_step(profile_id, before_id, attempt)
