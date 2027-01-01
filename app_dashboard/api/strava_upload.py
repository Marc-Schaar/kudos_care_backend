"""
Selbst erfasste Fahrten zu Strava hochladen, ohne dass sie danach doppelt dastehen.

Ablauf (`upload_step`, vom Celery-Task `upload_ride_to_strava` wiederholt aufgerufen):

1. Datei an `POST /uploads` (bei einer Fahrt ohne Datei: `POST /activities`), mit der
   `external_id` der Fahrt. Stravas Upload-Id wird gespeichert, damit ein neuer
   Versuch nicht ein zweites Mal hochlädt.
2. `GET /uploads/{id}`, bis Strava eine Aktivitäts-Id meldet.
3. `link_ride_to_strava()`: die Id an die Fahrt hängen und nachtragen, was der Upload
   nicht kennt (Rad, Radtyp, Feed) per `PUT /activities/{id}`.

**Warum nichts doppelt wird.** Strava meldet die neue Aktivität zusätzlich per Webhook
und beim nächsten Sync. Beide gehen durch `StravaImportService.sync_activity_to_db`,
das zuerst nach einer passenden lokalen Fahrt sucht (`ride_matching.py`) und sie dann
nur verknüpft. Ist der Webhook schneller als Schritt 3 und hat die Aktivität doch als
eigene Fahrt angelegt (der Zeitabgleich hätte das schon verhindert, aber die Reihenfolge
ist nicht garantiert), löst `link_ride_to_strava()` das auf: die importierte Kopie trägt
nichts Eigenes und wird entfernt. Lädt ein Gerät dieselbe Fahrt selbst hoch, lehnt
Strava unsere Datei als „duplicate of activity …" ab — daraus wird die Id gelesen und
die Fahrt verknüpft statt als Fehler gemeldet.
"""

import logging
import re

import requests
from django.db import transaction
from django.utils import translation
from django.utils.translation import gettext, gettext_noop

from app_auth.api.utils import StravaNotConnected, strava_request
from app_auth.models import Profile
from app_maintenance.api.tasks import recompute_weather_wear_for_bike

from ..models import Ride, RideSource, StravaUpload, StravaUploadStatus

logger = logging.getLogger("my_app_debug")

STRAVA_API = "https://www.strava.com/api/v3"
DUPLICATE_RE = re.compile(r"duplicate of .*?/activities/(\d+)", re.IGNORECASE)
#: Was als Option mitgehen darf (siehe `RideStravaOptionsSerializer`).
OPTION_KEYS = ("description", "commute", "trainer", "sport_type", "hide_from_home")


class EditOutcome:
    """Was aus einer Änderung auf Strava wurde (`push_ride_edit`)."""

    DONE = "done"
    BIKE_UNKNOWN = "bike_unknown"  # alles übernommen, nur das Rad gibt es dort nicht
    SCOPE_MISSING = "scope_missing"
    NOT_CONNECTED = "strava_not_connected"
    FAILED = "failed"


class UploadOutcome:
    DONE = "done"
    PROCESSING = "processing"
    RETRY = "retry"  # vorübergehender Fehler (Netz, 5xx, Ratelimit)
    FAILED = "failed"


def can_upload(profile: Profile) -> str | None:
    """`None`, wenn hochgeladen werden kann, sonst der Grund als Code."""
    connection = profile.strava_connection
    if connection is None:
        return "strava_not_connected"
    if not connection.has_scope("activity:write"):
        return "scope_missing"
    return None


def queue_upload(ride: Ride, options: dict) -> StravaUpload:
    """Legt den Upload an (oder setzt einen gescheiterten zurück) und startet ihn."""
    from .tasks import upload_ride_to_strava

    upload, _ = StravaUpload.objects.update_or_create(
        ride=ride,
        defaults={
            "status": StravaUploadStatus.PENDING,
            "error": "",
            "attempts": 0,
            "options": {k: v for k, v in options.items() if k in OPTION_KEYS},
        },
    )
    # Erst nach dem Commit: sonst liest der Worker eine Fahrt, die es noch nicht gibt.
    transaction.on_commit(lambda: upload_ride_to_strava.delay(ride.pk))
    return upload


def upload_step(ride_id: int) -> str:
    upload = (
        StravaUpload.objects.select_related("ride__athlete__strava", "ride__bike")
        .filter(ride_id=ride_id)
        .first()
    )
    if upload is None or upload.status in (
        StravaUploadStatus.DONE,
        StravaUploadStatus.FAILED,
    ):
        return UploadOutcome.DONE
    ride = upload.ride
    if ride.strava_id is not None:  # Webhook oder Sync war schneller
        _finish(upload, StravaUploadStatus.DONE)
        return UploadOutcome.DONE

    upload.attempts += 1
    upload.save(update_fields=["attempts", "updated_at"])
    try:
        if upload.upload_id is None:
            return _start(upload, ride)
        return _poll(upload, ride)
    except StravaNotConnected:
        _finish(
            upload,
            StravaUploadStatus.FAILED,
            gettext_noop("Strava ist nicht mehr verbunden."),
        )
        return UploadOutcome.FAILED
    except requests.HTTPError:
        # Token-Refresh abgelehnt: Zugriff bei Strava widerrufen.
        _finish(
            upload,
            StravaUploadStatus.FAILED,
            gettext_noop("Die Strava-Verbindung ist abgelaufen. Bitte neu verbinden."),
        )
        return UploadOutcome.FAILED
    except requests.RequestException:
        logger.warning("Strava nicht erreichbar beim Upload von Fahrt %s.", ride.pk)
        return UploadOutcome.RETRY


def _start(upload: StravaUpload, ride: Ride) -> str:
    options = upload.options or {}
    if ride.source_file:
        with ride.source_file.open("rb") as fh:
            content = fh.read()
        data_type = ride.source_file.name.rsplit(".", 1)[-1].lower()
        res = strava_request(
            ride.athlete,
            "POST",
            f"{STRAVA_API}/uploads",
            data={
                "data_type": data_type,
                "name": ride.name or _default_name(ride),
                "description": str(options.get("description") or "")[:2000],
                "commute": "1" if options.get("commute") else "0",
                "trainer": "1" if options.get("trainer") else "0",
                "external_id": str(ride.external_id),
            },
            files={"file": (f"{ride.external_id}.{data_type}", content)},
            timeout=60,
        )
        return _handle_upload_response(upload, ride, res)

    # Ohne Datei: eine manuelle Aktivität. Strava antwortet sofort mit der Id.
    res = strava_request(
        ride.athlete,
        "POST",
        f"{STRAVA_API}/activities",
        data={
            "name": ride.name or _default_name(ride),
            "sport_type": options.get("sport_type") or "Ride",
            "start_date_local": ride.start_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "elapsed_time": ride.elapsed_time or 0,
            "distance": ride.distance or 0,
            "description": str(options.get("description") or "")[:2000],
            "trainer": 1 if options.get("trainer") else 0,
            "commute": 1 if options.get("commute") else 0,
        },
        timeout=20,
    )
    outcome = _transient(res)
    if outcome:
        return outcome
    if res.status_code >= 400:
        _finish(upload, StravaUploadStatus.FAILED, _error_text(res))
        return UploadOutcome.FAILED
    link_ride_to_strava(ride, int(res.json()["id"]), options)
    _finish(upload, StravaUploadStatus.DONE)
    return UploadOutcome.DONE


def _poll(upload: StravaUpload, ride: Ride) -> str:
    res = strava_request(
        ride.athlete, "GET", f"{STRAVA_API}/uploads/{upload.upload_id}", timeout=20
    )
    return _handle_upload_response(upload, ride, res)


def _handle_upload_response(upload: StravaUpload, ride: Ride, res) -> str:
    outcome = _transient(res)
    if outcome:
        return outcome
    try:
        body = res.json()
    except ValueError:
        body = {}
    if res.status_code >= 400 and not body.get("error"):
        _finish(upload, StravaUploadStatus.FAILED, _error_text(res))
        return UploadOutcome.FAILED

    if body.get("id") and upload.upload_id is None:
        upload.upload_id = body["id"]
        upload.status = StravaUploadStatus.PROCESSING
        upload.save(update_fields=["upload_id", "status", "updated_at"])

    error = body.get("error")
    if error:
        duplicate = DUPLICATE_RE.search(str(error))
        if duplicate:
            # Schon auf Strava (etwa vom Gerät selbst hochgeladen): verknüpfen.
            link_ride_to_strava(ride, int(duplicate.group(1)), upload.options or {})
            _finish(upload, StravaUploadStatus.DONE)
            return UploadOutcome.DONE
        _finish(upload, StravaUploadStatus.FAILED, str(error)[:255])
        return UploadOutcome.FAILED

    activity_id = body.get("activity_id")
    if activity_id:
        link_ride_to_strava(ride, int(activity_id), upload.options or {})
        _finish(upload, StravaUploadStatus.DONE)
        return UploadOutcome.DONE
    return UploadOutcome.PROCESSING


def link_ride_to_strava(
    ride: Ride, activity_id: int, options: dict | None = None
) -> None:
    """
    Hängt die Strava-Id an die lokale Fahrt. Hat ein schnellerer Webhook dieselbe
    Aktivität schon als eigene Fahrt importiert, verschwindet diese Kopie — sie trägt
    nichts, was die lokale Fahrt nicht auch hätte.
    """
    with transaction.atomic():
        Profile.objects.select_for_update().filter(pk=ride.athlete_id).first()
        copy = Ride.objects.filter(strava_id=activity_id).exclude(pk=ride.pk).first()
        if copy is not None:
            if copy.athlete_id != ride.athlete_id or copy.source != RideSource.STRAVA:
                logger.warning(
                    "Strava-Aktivität %s gehört schon zu Fahrt %s; Fahrt %s bleibt "
                    "unverknüpft.",
                    activity_id,
                    copy.pk,
                    ride.pk,
                )
                return
            copy_bike = copy.bike_id
            copy.delete()
            # Die Kopie hat den Wetter-Verschleiß mitgezählt; gespeichert ist er pro Teil.
            if copy_bike:
                transaction.on_commit(
                    lambda: recompute_weather_wear_for_bike.delay(copy_bike)
                )
        Ride.objects.filter(pk=ride.pk).update(strava_id=activity_id)
        ride.strava_id = activity_id
    _apply_activity_tags(ride, activity_id, options or {})


def _apply_activity_tags(ride: Ride, activity_id: int, options: dict) -> None:
    """Rad, Radtyp und Feed — kennt `POST /uploads` nicht. Ein Fehler hier ist kein Upload-Fehler."""
    changes = {}
    if ride.bike_id and ride.bike and ride.bike.strava_bike_id:
        changes["gear_id"] = ride.bike.strava_bike_id
    if options.get("sport_type"):
        changes["sport_type"] = options["sport_type"]
    if options.get("hide_from_home"):
        changes["hide_from_home"] = True
    if not changes:
        return
    try:
        res = strava_request(
            ride.athlete,
            "PUT",
            f"{STRAVA_API}/activities/{activity_id}",
            json=changes,
            timeout=20,
        )
        if res.status_code >= 400:
            logger.warning(
                "Strava-Aktivität %s: Tags nicht gesetzt (HTTP %s).",
                activity_id,
                res.status_code,
            )
    except (requests.RequestException, StravaNotConnected):
        logger.warning("Strava-Aktivität %s: Tags nicht gesetzt.", activity_id)


def push_ride_edit(ride: Ride, changed: set[str]) -> str | None:
    """
    Überträgt eine Änderung aus Kudos an die Aktivität auf Strava. `changed` nennt die
    Felder (`name`, `bike`, `indoor`). `None`, wenn es dort nichts zu ändern gibt.

    Bewusst im Request statt im Hintergrund: der Nutzer erfährt so gleich, ob Strava die
    Änderung hat. In Kudos ist sie da schon gespeichert, egal was hier herauskommt.
    """
    if ride.strava_id is None:
        return None
    changes: dict = {}
    bike_unknown = False
    if "name" in changed:
        changes["name"] = ride.name
    if "indoor" in changed:
        changes["trainer"] = bool(ride.indoor)
    if "bike" in changed:
        if ride.bike is None:
            changes["gear_id"] = "none"  # so entfernt Strava das Rad
        elif ride.bike.strava_bike_id:
            changes["gear_id"] = ride.bike.strava_bike_id
        else:
            bike_unknown = True
    if not changes and not bike_unknown:
        return None

    blocked = can_upload(ride.athlete)
    if blocked:
        return blocked
    if changes:
        try:
            res = strava_request(
                ride.athlete,
                "PUT",
                f"{STRAVA_API}/activities/{ride.strava_id}",
                json=changes,
                timeout=8,
            )
        except (requests.RequestException, StravaNotConnected):
            logger.warning("Fahrt %s: Änderung nicht bei Strava angekommen.", ride.pk)
            return EditOutcome.FAILED
        if res.status_code >= 400:
            logger.warning(
                "Fahrt %s: Strava lehnt die Änderung ab (HTTP %s).",
                ride.pk,
                res.status_code,
            )
            return EditOutcome.FAILED
    return EditOutcome.BIKE_UNKNOWN if bike_unknown else EditOutcome.DONE


def _transient(res) -> str | None:
    if res.status_code == 429 or res.status_code >= 500:
        return UploadOutcome.RETRY
    return None


def _default_name(ride) -> str:
    """Name auf Strava, wenn die Fahrt keinen hat, in der Sprache des Fahrers."""
    with translation.override(ride.athlete.language):
        return gettext("Radfahrt")


def _error_text(res) -> str:
    try:
        body = res.json()
    except ValueError:
        body = {}
    message = body.get("error") or body.get("message") or f"HTTP {res.status_code}"
    return str(message)[:255]


def _finish(upload: StravaUpload, status: str, error: str = "") -> None:
    upload.status = status
    upload.error = error
    upload.save(update_fields=["status", "error", "updated_at"])
