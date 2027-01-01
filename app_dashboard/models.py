import os
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.gis.db import models
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible

from app_auth.models import Profile
from app_maintenance.models import Bike


@deconstructible
class RideFileStorage(FileSystemStorage):
    """
    Eigener Speicher ohne URL: die Dateien werden nie ausgeliefert. Liest
    `RIDE_FILES_ROOT` bei jedem Zugriff, damit Tests es überschreiben können.
    """

    def __init__(self):
        super().__init__(base_url=None)

    @property
    def base_location(self):
        return settings.RIDE_FILES_ROOT

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    def url(self, name):
        raise ValueError("Fahrt-Dateien haben bewusst keine URL.")


ride_file_storage = RideFileStorage()


def ride_file_path(ride: "Ride", filename: str) -> str:
    packed = ".gz" if filename.lower().endswith(".gz") else ""
    filename = filename[: len(filename) - len(packed)]
    ext = filename.rsplit(".", 1)[-1].lower() + packed if "." in filename else "bin"
    name = ride.external_id.hex if ride.external_id else "datei"
    return f"{ride.athlete_id}/{name}.{ext}"


class IndoorMount(models.TextChoices):
    """
    Fahrt auf der Rolle, und wie das Rad darin stand. Davon hängt ab, welche Teile
    dabei verschleißen: im Direktantrieb ist das Hinterrad ausgebaut (samt Kassette),
    auf einer Reifenrolle läuft der Hinterreifen mit. Leer = draußen gefahren.
    """

    DIRECT = "direct", "Direktantrieb"
    WHEEL_ON = "wheel_on", "Reifenrolle"


class RideSource(models.TextChoices):
    """
    Woher eine Fahrt stammt. Entscheidet, was beim Trennen von Strava passiert: Stravas
    API Policy verlangt, über die API bezogene Daten dann zu löschen (`strava`). Bei Wahoo
    (`wahoo`) entscheidet das der Nutzer. Alles andere hat er selbst erfasst und bleibt.

    `apple_health` und `health_connect`: die Gesundheitsdaten des Telefons, in denen
    andere Apps und Uhren ihre Fahrten ablegen. Die Store-App liest sie dort und baut
    daraus eine Datei.
    """

    STRAVA = "strava", "Strava-Import"
    RECORDER = "recorder", "Radcomputer"
    FILE = "file", "Datei-Import"
    MANUAL = "manual", "Manuell"
    APPLE_HEALTH = "apple_health", "Apple Health"
    HEALTH_CONNECT = "health_connect", "Health Connect"
    WAHOO = "wahoo", "Wahoo"


HEALTH_SOURCES = (RideSource.APPLE_HEALTH, RideSource.HEALTH_CONNECT)

#: Kommen von selbst und oft ein zweites Mal: Uhr oder ELEMNT zeichnen mit auf, was schon
#: der Radcomputer aufzeichnet (`api/ride_matching.py::find_overlapping_ride`).
AUTOMATIC_SOURCES = (*HEALTH_SOURCES, RideSource.WAHOO)

#: Kamen über die API eines anderen Dienstes, dessen Regeln für sie gelten
#: (`api/partner_policy.py`).
PARTNER_SOURCES = (RideSource.STRAVA, RideSource.WAHOO)


class Ride(models.Model):
    # NULL = nicht (oder noch nicht) auf Strava. Postgres behandelt NULLs in einem
    # Unique-Index als verschieden, beliebig viele lokale Fahrten sind also erlaubt.
    strava_id = models.BigIntegerField(unique=True, null=True, blank=True)
    # Default bewusst `manual`, nicht `strava`: eine fälschlich als `strava`
    # markierte Fahrt würde beim Trennen gelöscht, eine fälschlich lokale nur behalten.
    source = models.CharField(
        max_length=20, choices=RideSource.choices, default=RideSource.MANUAL
    )
    # Vom Client beim Aufzeichnen bzw. Import vergeben. Dient als Idempotenzschlüssel
    # (ein erneut gesendeter Upload legt keine zweite Fahrt an) und geht als
    # `external_id` mit zu Strava, damit der Webhook die Fahrt wiedererkennt.
    external_id = models.UUIDField(null=True, blank=True)
    # Auf der Rolle gefahren (siehe IndoorMount). Solche Fahrten haben keinen Ort und
    # kein Wetter, auch wenn die Datei Koordinaten enthält: api/ingest.py.
    indoor = models.CharField(
        max_length=10, choices=IndoorMount.choices, blank=True, default=""
    )
    # Startzeit in echter UTC. `start_date` ist Stravas `start_date_local`, also
    # Ortszeit mit `Z` — für den Abgleich mit einer Datei (UTC) taugt das nicht.
    # NULL bei Fahrten von vor diesem Feld; die haben ihre strava_id schon.
    start_date_utc = models.DateTimeField(null=True, blank=True)
    # Die hochgeladene Datei (Radcomputer oder Import), unverändert, aber gepackt: lesen
    # und schreiben nur über `ride_source.py`. Grundlage für den
    # Upload zu Strava, einen späteren Datenexport (Art. 20 DSGVO) und eine
    # Neuberechnung aus Rohdaten. Gelöscht mit der Fahrt (signals.py).
    source_file = models.FileField(
        storage=ride_file_storage,
        upload_to=ride_file_path,
        max_length=255,
        null=True,
        blank=True,
    )
    name = models.CharField(max_length=255)
    track = models.LineStringField(srid=4326, null=True, blank=True)
    start_latlng = models.PointField(srid=4326, null=True, blank=True)
    weather_data = models.JSONField(null=True, blank=True)
    distance = models.FloatField(null=True, blank=True)
    start_date = models.DateTimeField(null=True, blank=True)
    elapsed_time = models.IntegerField(null=True, blank=True)
    # Kennzahlen aus api/ride_figures.py. NULL = nicht bekannt, nie geschätzt.
    # Fahrzeit ohne Pausen in Sekunden.
    moving_time = models.PositiveIntegerField(null=True, blank=True)
    ascent_m = models.FloatField(null=True, blank=True)
    # Nur gemessene Leistung; Stravas Schätzung ohne Leistungsmesser bleibt draußen.
    avg_watts = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # Zwischengespeicherte KI-generierte Zusammenfassung der Fahrt (siehe
    # app_dashboard/api/services.py::build_ride_summary_prompt).
    ai_summary = models.TextField(blank=True, default="")
    # Sprache und Einheiten des Texts (core/region.py::written_for).
    ai_summary_for = models.CharField(
        max_length=12, default="de-metric", editable=False
    )
    ai_summary_generated_at = models.DateTimeField(null=True, blank=True)

    # Zwischengespeicherte KI-Erklaerung, was diese Fahrt die Komponenten gekostet hat
    # (siehe app_maintenance/api/services.py::build_ride_wear_impact_prompt). Anders als
    # ai_summary haengt das nicht nur an den unveraenderlichen Ride-Zahlen, sondern auch
    # daran, welche Komponenten zum Fahrtzeitpunkt montiert waren — Staleness daher ueber
    # services.py::ride_wear_impact_is_stale().
    wear_impact_summary = models.TextField(
        blank=True,
        default="",
        help_text="Zwischengespeicherte KI-Erklaerung (Deutsch) des Verschleiss-Anteils dieser Fahrt.",
    )
    wear_impact_for = models.CharField(
        max_length=12, default="de-metric", editable=False
    )
    wear_impact_generated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Zeitpunkt der letzten Generierung von wear_impact_summary.",
    )
    # Sitzpositionen während der Fahrt, aus der Positionstaste des Radcomputers oder
    # nachträglich zugeordnet: [{"t": Sekunden ab Start, "key": "drops", "name": ...}].
    # Geht nicht zu Strava (dort wären es Runden). Siehe api/aero.py.
    aero_positions = models.JSONField(default=list, blank=True)
    # Ergebnis von api/aero.py::analyse_ride(), zwischengespeichert. `aero_result["key"]`
    # beschreibt die Eingaben (Version, Masse, Marken); ändert sich eine, wird neu gerechnet.
    aero_result = models.JSONField(null=True, blank=True)
    # Aufzeichnungsgerät laut Strava („Garmin Edge 530“). Stravas API Policy §4.4
    # verlangt, Daten von Garmin-Geräten als solche zu kennzeichnen. Nur die
    # Detail-Abfrage (Webhook) liefert es; der Voll-Sync liest die Listenansicht.
    # Bei `AUTOMATIC_SOURCES` die App oder Uhr, die aufgezeichnet hat.
    device_name = models.CharField(max_length=120, blank=True, default="")
    athlete = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="rides",
    )

    bike = models.ForeignKey(
        Bike,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rides",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["athlete", "external_id"],
                condition=models.Q(external_id__isnull=False),
                name="uniq_ride_external_id_per_athlete",
            )
        ]
        indexes = [
            models.Index(
                fields=["athlete", "start_date_utc"], name="ride_athlete_start_utc"
            )
        ]

    if TYPE_CHECKING:
        id: int
        bike_id: int | None
        streams: "RideStream"

    def __str__(self):
        return self.name


class RideStream(models.Model):
    ride = models.OneToOneField(
        "Ride", on_delete=models.CASCADE, related_name="streams"
    )
    latlngs = models.JSONField()
    time_series = models.JSONField()
    avg_headwind = models.FloatField(null=True, blank=True)
    # Rohdaten für die Aero-Auswertung, je Punkt wie `latlngs` (Stravas Stream-Namen).
    # NULL = nicht aufgezeichnet bzw. Fahrt von vor diesen Feldern (backfill_ride_streams).
    altitude = models.JSONField(null=True, blank=True)
    watts = models.JSONField(null=True, blank=True)
    velocity = models.JSONField(null=True, blank=True)
    distance = models.JSONField(null=True, blank=True)
    temp = models.JSONField(null=True, blank=True)

    if TYPE_CHECKING:
        id: int


class StravaUploadStatus(models.TextChoices):
    PENDING = "pending", "Wartet"
    PROCESSING = "processing", "Strava verarbeitet"
    DONE = "done", "Auf Strava"
    FAILED = "failed", "Fehlgeschlagen"


class StravaUpload(models.Model):
    """
    Der Weg einer selbst erfassten Fahrt zu Strava (`api/strava_upload.py`).

    Die Fahrt steht schon in Kudos Care, bevor der Upload beginnt; scheitert er, bleibt
    sie trotzdem. `upload_id` ist Stravas Upload-Vorgang, die Aktivitäts-Id landet am
    Ende in `Ride.strava_id`. Strava-Felder, die es beim Upload nicht gibt (Radtyp,
    Feed), stehen in `options` und gehen danach per `PUT /activities/{id}` raus.
    """

    ride = models.OneToOneField(
        Ride, on_delete=models.CASCADE, related_name="strava_upload"
    )
    status = models.CharField(
        max_length=10,
        choices=StravaUploadStatus.choices,
        default=StravaUploadStatus.PENDING,
    )
    upload_id = models.BigIntegerField(null=True, blank=True)
    error = models.CharField(max_length=255, blank=True, default="")
    options = models.JSONField(default=dict, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    if TYPE_CHECKING:
        id: int
        ride_id: int

    def __str__(self):
        return f"Upload {self.ride_id}: {self.status}"
