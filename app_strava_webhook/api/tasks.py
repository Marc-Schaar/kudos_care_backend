from celery import shared_task

from app_auth.api.utils import strava_get
from app_auth.models import StravaConnection
from app_dashboard.api.services import StravaImportService
from app_dashboard.models import Ride
from app_maintenance.api.tasks import recompute_weather_wear_for_bike


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def process_strava_webhook(self, data):
    activity_id = data.get("object_id")
    athlete_id = data.get("owner_id")
    event_type = data.get("aspect_type")
    if event_type == "delete":
        rides = Ride.objects.filter(
            strava_id=activity_id, athlete__strava__athlete_id=athlete_id
        )
        bike_ids = list(
            rides.exclude(bike__isnull=True).values_list("bike_id", flat=True)
        )
        deleted_count, _ = rides.delete()

        # Die km stimmen von selbst, der Wetter-Verschleiß ist aber gespeichert.
        for bike_id in bike_ids:
            recompute_weather_wear_for_bike.delay(bike_id)

        if deleted_count > 0:
            return f"Aktivität {activity_id} erfolgreich gelöscht."
        return f"Aktivität {activity_id} nicht gefunden, nichts zu löschen."

    if event_type == "create":
        if not activity_id or event_type != "create":
            return "Kein Import nötig"

        connection = (
            StravaConnection.objects.select_related("profile")
            .filter(athlete_id=athlete_id)
            .first()
        )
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

            StravaImportService.sync_activity_to_db(
                response.json(),
                connection.profile,
            )
            return f"Aktivität {activity_id} importiert"

        except Exception as exc:
            raise self.retry(exc=exc)
