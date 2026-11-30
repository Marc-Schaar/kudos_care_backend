from typing import TYPE_CHECKING

from django.contrib.gis.db import models

from app_auth.models import Profile
from app_maintenance.models import Bike


class RideSource(models.TextChoices):
    """
    Woher eine Fahrt stammt. Entscheidet, was beim Trennen von Strava passiert: Stravas
    API Policy verlangt, über die API bezogene Daten dann zu löschen (`strava`); alles
    andere hat der Nutzer selbst erfasst und bleibt.
    """

    STRAVA = "strava", "Strava-Import"
    RECORDER = "recorder", "Radcomputer"
    FILE = "file", "Datei-Import"
    MANUAL = "manual", "Manuell"


class Ride(models.Model):
    # NULL = nicht (oder noch nicht) auf Strava. Postgres behandelt NULLs in einem
    # Unique-Index als verschieden, beliebig viele lokale Fahrten sind also erlaubt.
    strava_id = models.BigIntegerField(unique=True, null=True, blank=True)
    # Default bewusst `manual`, nicht `strava`: eine fälschlich als `strava`
    # markierte Fahrt würde beim Trennen gelöscht, eine fälschlich lokale nur behalten.
    source = models.CharField(
        max_length=10, choices=RideSource.choices, default=RideSource.MANUAL
    )
    # Vom Client beim Aufzeichnen bzw. Import vergeben. Dient als Idempotenzschlüssel
    # (ein erneut gesendeter Upload legt keine zweite Fahrt an) und geht als
    # `external_id` mit zu Strava, damit der Webhook die Fahrt wiedererkennt.
    external_id = models.UUIDField(null=True, blank=True)
    # Startzeit in echter UTC. `start_date` ist Stravas `start_date_local`, also
    # Ortszeit mit `Z` — für den Abgleich mit einer Datei (UTC) taugt das nicht.
    # NULL bei Fahrten von vor diesem Feld; die haben ihre strava_id schon.
    start_date_utc = models.DateTimeField(null=True, blank=True)
    name = models.CharField(max_length=255)
    track = models.LineStringField(srid=4326, null=True, blank=True)
    start_latlng = models.PointField(srid=4326, null=True, blank=True)
    weather_data = models.JSONField(null=True, blank=True)
    distance = models.FloatField(null=True, blank=True)
    start_date = models.DateTimeField(null=True, blank=True)
    elapsed_time = models.IntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # Zwischengespeicherte KI-generierte Zusammenfassung der Fahrt (siehe
    # app_dashboard/api/services.py::build_ride_summary_prompt).
    ai_summary = models.TextField(blank=True, default="")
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
    wear_impact_generated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Zeitpunkt der letzten Generierung von wear_impact_summary.",
    )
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

    if TYPE_CHECKING:
        id: int
