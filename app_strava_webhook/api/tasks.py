import requests
from celery import shared_task

from app_auth.api.utils import strava_get
from app_auth.models import StravaConnection
from app_dashboard.api.services import StravaImportService
from app_dashboard.api.strava_deleted import forget_strava_activity
from app_dashboard.api.strava_disconnect import disconnect_strava
from app_notifications.services import send_disconnect_confirmation

STRAVA_API = "https://www.strava.com/api/v3"
#: Löschungen müssen ankommen (Policy: binnen 48 h), also länger probieren als Importe.
DELETE_MAX_RETRIES = 30
DELETE_MAX_COUNTDOWN = 45 * 60


def _connection_for(athlete_id) -> StravaConnection | None:
    return (
        StravaConnection.objects.select_related("profile")
        .filter(athlete_id=athlete_id)
        .first()
    )


def _strava_refuses(connection: StravaConnection, path: str, refusals: set) -> bool:
    """
    Fragt bei Strava nach, bevor etwas gelöscht wird. Der Webhook ist nicht signiert:
    jeder kann einen Widerruf oder eine Löschung für eine fremde Athleten-Id schicken.

    True, wenn Strava mit einem Status aus `refusals` antwortet oder schon das
    Erneuern des Tokens ablehnt (Zugriff widerrufen). Wirft bei Netzfehlern, 429 und
    5xx — dann weiß man es noch nicht.
    """
    try:
        response = strava_get(connection, f"{STRAVA_API}{path}")
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code in (400, 401):
            return True
        raise
    if response.status_code in refusals:
        return True
    response.raise_for_status()
    return False


def _retry_delete(task, exc):
    countdown = min(60 * 4**task.request.retries, DELETE_MAX_COUNTDOWN)
    return task.retry(exc=exc, countdown=countdown, max_retries=DELETE_MAX_RETRIES)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def process_strava_webhook(self, data):
    activity_id = data.get("object_id")
    athlete_id = data.get("owner_id")
    event_type = data.get("aspect_type")

    # Widerruf in den Strava-Einstellungen: Strava meldet ihn als Update am Athleten.
    # Dann gilt dasselbe wie beim Trennen in der App (Daten löschen, Stand behalten).
    if data.get("object_type") == "athlete":
        updates = data.get("updates") or {}
        if event_type == "update" and str(updates.get("authorized")).lower() == "false":
            connection = _connection_for(athlete_id)
            if connection is None:
                return f"Athlet {athlete_id} ist nicht verbunden."
            try:
                revoked = _strava_refuses(connection, "/athlete", {401})
            except requests.RequestException as exc:
                raise _retry_delete(self, exc)
            if not revoked:
                return f"Athlet {athlete_id}: Strava gibt weiter Zugriff, ignoriert."
            profile = connection.profile
            result = disconnect_strava(profile, revoke_at_strava=False)
            send_disconnect_confirmation(profile, result)
            return f"Athlet {athlete_id} hat den Zugriff widerrufen; getrennt."
        return "Athleten-Update ohne Bedeutung für Kudos Care."

    if event_type == "delete":
        connection = _connection_for(athlete_id)
        if connection is None:
            return f"Athlet {athlete_id} ist nicht verbunden."
        try:
            gone = _strava_refuses(connection, f"/activities/{activity_id}", {401, 404})
        except requests.RequestException as exc:
            raise _retry_delete(self, exc)
        if not gone:
            return f"Aktivität {activity_id} gibt es bei Strava noch, ignoriert."
        deleted_count, unlinked = forget_strava_activity(
            activity_id, athlete_id=athlete_id
        )

        if deleted_count > 0:
            return f"Aktivität {activity_id} erfolgreich gelöscht."
        if unlinked:
            return f"Aktivität {activity_id} auf Strava gelöscht; lokale Fahrt bleibt."
        return f"Aktivität {activity_id} nicht gefunden, nichts zu löschen."

    if event_type == "create":
        if not activity_id or event_type != "create":
            return "Kein Import nötig"

        connection = _connection_for(athlete_id)
        if connection is None:
            return (
                f"Keine Strava-Verbindung für Athlet {athlete_id}, kein Import möglich."
            )

        try:
            response = strava_get(
                connection,
                f"https://www.strava.com/api/v3/activities/{activity_id}",
                timeout=10,
            )

            if response.status_code == 404:
                return f"Aktivität {activity_id} bei Strava nicht gefunden, kein Import möglich."

            response.raise_for_status()

            activity = response.json()
            # Strava liefert auch öffentliche Aktivitäten anderer Athleten.
            owner = (activity.get("athlete") or {}).get("id")
            if owner is not None and str(owner) != str(athlete_id):
                return f"Aktivität {activity_id} gehört nicht Athlet {athlete_id}."

            StravaImportService.sync_activity_to_db(
                activity,
                connection.profile,
            )
            return f"Aktivität {activity_id} importiert"

        except Exception as exc:
            raise self.retry(exc=exc)
