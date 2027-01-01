"""
Alte Fahrten von Wahoo holen: einmal durch alle Trainings, neueste zuerst.

Gearbeitet wird seitenweise, jede Seite ist ein eigener Auftrag und bestellt die nächste.
Ein Lauf über alles hielte einen Worker lange fest, und Wahoos Limits können mittendrin eine
Stunde Pause verlangen. Dann steht in `history_resume_at`, wann es weitergeht.

Was schon da ist, wird ohne Anfrage übersprungen. „Noch einmal“ nach einem Abbruch beginnt
deshalb einfach von vorn. Wetter und Verschleiß rechnet `bulk_import.py` danach für alle
zusammen.
"""

import logging
from datetime import timedelta

from django.db.models import F, Q
from django.utils import timezone

from . import client
from .importer import Outcome, import_workout
from .models import HistoryStatus, WahooConnection

logger = logging.getLogger("my_app_debug")

PER_PAGE = 30
MAX_ATTEMPTS = 5
RETRY_S = 60
#: Ohne Lebenszeichen ist eine Kette abgerissen (Worker neu gestartet).
STALE_AFTER = timedelta(hours=1)


def start_history(connection: WahooConnection) -> bool:
    """Beginnt von vorn. `False`, wenn es schon läuft."""
    from .tasks import fetch_wahoo_history

    now = timezone.now()
    claimed = (
        WahooConnection.objects.filter(pk=connection.pk)
        .exclude(Q(history_status=HistoryStatus.RUNNING) & ~_stale(now))
        .update(
            history_status=HistoryStatus.RUNNING,
            history_total=0,
            history_seen=0,
            history_added=0,
            history_resume_at=None,
            history_beat_at=now,
        )
    )
    if not claimed:
        return False
    fetch_wahoo_history.delay(connection.pk)
    return True


def _stale(now) -> Q:
    return Q(history_beat_at__lt=now - STALE_AFTER) & (
        Q(history_resume_at__isnull=True) | Q(history_resume_at__lt=now - STALE_AFTER)
    )


def current_status(connection: WahooConnection) -> str:
    """Wie `history_status`, nur sieht eine abgerissene Kette auch so aus."""
    if connection.history_status != HistoryStatus.RUNNING:
        return connection.history_status
    torn = WahooConnection.objects.filter(pk=connection.pk).filter(
        _stale(timezone.now())
    )
    return HistoryStatus.FAILED if torn.exists() else HistoryStatus.RUNNING


def history_step(connection_id: int, page: int = 1, attempt: int = 0) -> str:
    """Eine Seite. Bestellt die nächste, oder dieselbe noch einmal nach einer Pause."""
    from .tasks import fetch_wahoo_history

    connection = (
        WahooConnection.objects.select_related("profile", "bike")
        .filter(pk=connection_id, history_status=HistoryStatus.RUNNING)
        .first()
    )
    if connection is None:
        return "nichts zu tun"  # inzwischen getrennt
    mine = WahooConnection.objects.filter(pk=connection_id)
    mine.update(history_beat_at=timezone.now(), history_resume_at=None)
    try:
        payload = client.fetch_workouts(connection, page, PER_PAGE)
        workouts = payload.get("workouts") or []
        mine.update(history_total=payload.get("total") or 0)
        for position, workout in enumerate(workouts, start=1):
            outcome = _import_one(connection, workout)
            mine.update(
                history_seen=(page - 1) * PER_PAGE + position,
                history_added=F("history_added") + int(outcome == Outcome.ADDED),
                history_beat_at=timezone.now(),
            )
    except client.WahooBusy as exc:
        resume = timezone.now() + timedelta(seconds=exc.retry_after)
        mine.update(history_resume_at=resume)
        fetch_wahoo_history.apply_async(
            (connection_id, page, attempt), countdown=exc.retry_after
        )
        return "wartet auf Wahoo"
    except client.WahooRefused:
        mine.update(history_status=HistoryStatus.FAILED)
        return "neu verbinden"
    except client.WahooError as exc:
        logger.warning("Alte Fahrten von Wahoo, Seite %s: %s", page, exc)
        if attempt + 1 >= MAX_ATTEMPTS:
            mine.update(history_status=HistoryStatus.FAILED)
            return "abgebrochen"
        fetch_wahoo_history.apply_async(
            (connection_id, page, attempt + 1), countdown=RETRY_S * 2**attempt
        )
        return "später noch einmal"

    if len(workouts) < PER_PAGE:
        mine.update(history_status=HistoryStatus.DONE)
        return "fertig"
    fetch_wahoo_history.delay(connection_id, page + 1)
    return "weiter"


def _import_one(connection: WahooConnection, workout: dict) -> Outcome | None:
    """Ein einzelnes kaputtes Training hält die übrigen nicht auf."""
    try:
        return import_workout(connection, workout, bulk=True)
    except client.WahooNotFound:
        return None
    except client.WahooError:
        raise
    except Exception:
        logger.exception(
            "Wahoo-Training nicht übernommen (Profil %s).", connection.profile_id
        )
        return None
