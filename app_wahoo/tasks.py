import logging

from celery import shared_task

from . import client
from .history import history_step
from .importer import import_workout
from .models import WahooConnection

logger = logging.getLogger("my_app_debug")

RETRY_S = 60


@shared_task(bind=True, max_retries=8)
def import_wahoo_workout(self, connection_id: int, workout_id: int) -> str:
    """
    Wahoo hat ein Training gemeldet. Geholt wird es mit dem Token des Nutzers, aus der
    Meldung zählt nur die Id: so bekommt niemand etwas untergeschoben.
    """
    connection = (
        WahooConnection.objects.select_related("profile", "bike")
        .filter(pk=connection_id)
        .first()
    )
    if connection is None:
        return "getrennt"
    try:
        workout = client.fetch_workout(connection, workout_id)
        return import_workout(connection, workout)
    except client.WahooNotFound:
        return "gibt es nicht"
    except client.WahooRefused:
        return "neu verbinden"
    except client.WahooBusy as exc:
        raise self.retry(exc=exc, countdown=exc.retry_after)
    except client.WahooError as exc:
        raise self.retry(exc=exc, countdown=RETRY_S * 2**self.request.retries)


@shared_task
def fetch_wahoo_history(connection_id: int, page: int = 1, attempt: int = 0) -> str:
    """Alte Fahrten holen, eine Seite nach der anderen (`history.py`)."""
    return history_step(connection_id, page, attempt)
