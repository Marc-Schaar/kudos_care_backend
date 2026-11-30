import logging

import requests
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.utils import timezone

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
        connection.sync_error = "Synchronisation abgebrochen (Zeitlimit überschritten)"
        logger.error(
            "Strava-Sync für Athlet %s abgebrochen (Soft Time Limit).",
            connection.athlete_id,
        )
    except requests.exceptions.HTTPError as e:
        connection.sync_status = "error"
        status_code = e.response.status_code if e.response is not None else None
        if status_code == 403:
            connection.sync_error = (
                "Strava-Zugriff unzureichend. Bitte Strava-Konto neu verbinden."
            )
        else:
            connection.sync_error = "Synchronisation mit Strava fehlgeschlagen"
        logger.exception(
            "Strava-Sync für Athlet %s fehlgeschlagen (Strava-API-Fehler).",
            connection.athlete_id,
        )
    except Exception:
        connection.sync_status = "error"
        connection.sync_error = "Synchronisation fehlgeschlagen"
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
