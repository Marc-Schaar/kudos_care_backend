import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils.translation import gettext as _
from rest_framework import serializers

from app_auth.models import StravaConnection
from app_maintenance.models import Bike
from app_radcomputer.serializers import RIDE_SPORT_TYPES

from ..models import HEALTH_SOURCES, IndoorMount, Ride, RideSource, StravaUpload
from .aero import validate_markers
from .ride_outline import outline

#: Was die Fahrtenliste vom Wetter braucht (`ride-insights.ts` im Frontend).
LISTED_WEATHER = ("time", "precipitation", "temperature_2m", "ride_rain")


class StravaAuthSerializer(serializers.Serializer):
    code = serializers.CharField(required=True, write_only=True)


class StravaSyncStatusSerializer(serializers.ModelSerializer[StravaConnection]):
    # Gespeichert ist der deutsche Text (der Worker kennt keine Anfrage), übersetzt wird hier.
    sync_error = serializers.SerializerMethodField()

    class Meta:
        model = StravaConnection
        fields = [
            "sync_status",
            "sync_started_at",
            "sync_finished_at",
            "sync_error",
            "last_sync_count",
            "sync_progress_current",
            "sync_progress_total",
        ]

    def get_sync_error(self, connection: StravaConnection) -> str:
        return _(connection.sync_error) if connection.sync_error else ""


class RideSerializer(serializers.ModelSerializer[Ride]):
    """
    Die Fahrtenliste. Felder ausdrücklich: `source_file` hat bewusst keine URL und
    darf nie in eine Antwort, und die KI-Cache-Texte braucht die Liste nicht.
    """

    class Meta:
        model = Ride
        fields = [
            "id",
            "strava_id",
            "source",
            "device_name",
            "indoor",
            "name",
            "distance",
            "start_date",
            "elapsed_time",
            "bike",
            "track",
            "start_latlng",
            "weather_data",
            "created_at",
            "strava_upload_status",
        ]

    strava_upload_status = serializers.SerializerMethodField()
    track = serializers.SerializerMethodField()
    weather_data = serializers.SerializerMethodField()

    def get_track(self, ride: Ride) -> str | None:
        """Nur die Form: die Liste zeichnet sie 48 px groß, nicht auf eine Karte."""
        return outline(ride.track)

    def get_weather_data(self, ride: Ride) -> dict | None:
        """Nur, woraus die Liste „nass“ und die Temperatur liest."""
        if ride.weather_data is None:
            return None
        return {
            key: ride.weather_data[key]
            for key in LISTED_WEATHER
            if key in ride.weather_data
        }

    def get_strava_upload_status(self, ride: Ride) -> str | None:
        """`pending`/`processing`/`done`/`failed`, `None` ohne Upload."""
        try:
            return ride.strava_upload.status
        except StravaUpload.DoesNotExist:
            return None


class _BikeField(serializers.PrimaryKeyRelatedField):
    """Ein Rad des eingeloggten Nutzers; fremde Räder gelten als nicht vorhanden."""

    def get_queryset(self):
        return Bike.objects.filter(athlete=self.context["profile"])


def _validate_zone(value: str) -> str:
    if not value:
        return ""
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise serializers.ValidationError(_("Unbekannte Zeitzone."))
    return value


class StravaOptionsMixin(serializers.Serializer):
    """
    Was beim Upload zu Strava mitgeht. `upload_to_strava` leer = Einstellung des
    Profils (`Profile.auto_upload_to_strava`).
    """

    upload_to_strava = serializers.BooleanField(
        required=False, allow_null=True, default=None
    )
    description = serializers.CharField(
        required=False, allow_blank=True, max_length=2000
    )
    commute = serializers.BooleanField(required=False)
    trainer = serializers.BooleanField(required=False)
    sport_type = serializers.ChoiceField(choices=RIDE_SPORT_TYPES, required=False)
    hide_from_home = serializers.BooleanField(required=False)


class RideStravaUploadSerializer(StravaOptionsMixin):
    """`POST activities/<id>/strava-upload/` — Optionen für einen (erneuten) Upload."""


class AeroPositionsField(serializers.JSONField):
    """
    Positionsmarken `[{t, key, name}]` (siehe `aero.validate_markers`). Im Multipart des
    Imports kommt die Liste als JSON-Text, im PATCH als JSON.
    """

    def to_internal_value(self, data):
        if isinstance(data, (str, bytes)):
            try:
                data = json.loads(data)
            except ValueError:
                raise serializers.ValidationError(_("Kein gültiges JSON."))
        try:
            return validate_markers(data)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))


class RideImportSerializer(StravaOptionsMixin):
    """`POST activities/import/` — eine Datei aus dem Radcomputer oder vom Gerät."""

    aero_positions = AeroPositionsField(required=False)
    indoor = serializers.ChoiceField(
        choices=IndoorMount.choices, required=False, allow_blank=True
    )

    file = serializers.FileField()
    source = serializers.ChoiceField(
        choices=[RideSource.RECORDER, RideSource.FILE, *HEALTH_SOURCES],
        default=RideSource.FILE,
    )
    # Nur aus den Gesundheitsdaten: welche App oder Uhr aufgezeichnet hat.
    device_name = serializers.CharField(
        required=False, allow_blank=True, max_length=120
    )
    external_id = serializers.UUIDField(required=False, allow_null=True)
    bike = _BikeField(required=False, allow_null=True)
    name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    timezone = serializers.CharField(required=False, allow_blank=True, max_length=64)
    # Eine von vielen aus einem Archiv (`bulk_import.py`).
    bulk = serializers.BooleanField(default=False)
    # „Trotzdem speichern“, obwohl die Datei eine andere Sportart nennt.
    any_sport = serializers.BooleanField(default=False)

    def validate_timezone(self, value):
        return _validate_zone(value)


class _FoundRideSerializer(serializers.Serializer):
    external_id = serializers.UUIDField()
    start = serializers.DateTimeField()
    distance_m = serializers.FloatField(required=False, allow_null=True, min_value=0)
    # Nur für Fahrten aus den Gesundheitsdaten: dann zählt auch, ob in dieser Zeit schon
    # eine andere Aufzeichnung lief (`ride_matching.find_overlapping_ride`).
    elapsed_s = serializers.FloatField(
        required=False, allow_null=True, min_value=0, max_value=7 * 24 * 3600
    )


class ImportCheckSerializer(serializers.Serializer):
    """`POST activities/import/check/` — welche dieser Fahrten sind schon da?"""

    rides = _FoundRideSerializer(many=True, allow_empty=False, max_length=500)


class ManualRideSerializer(StravaOptionsMixin):
    """`POST activities/manual/` — eine Fahrt ohne Datei."""

    name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    start_date = serializers.DateTimeField()
    elapsed_time = serializers.IntegerField(min_value=60, max_value=7 * 24 * 3600)
    distance_km = serializers.FloatField(min_value=0.1, max_value=2000)
    bike = _BikeField(required=False, allow_null=True)
    external_id = serializers.UUIDField(required=False, allow_null=True)
    timezone = serializers.CharField(required=False, allow_blank=True, max_length=64)

    def validate_timezone(self, value):
        return _validate_zone(value)

    def validate_start_date(self, value):
        # Wanduhrzeit, wie eingegeben. Liegt sie (großzügig) in der Zukunft, ist es
        # ein Tippfehler im Datum.
        naive = value.replace(tzinfo=None)
        if naive > datetime.now() + timedelta(days=1):
            raise serializers.ValidationError(_("Die Fahrt liegt in der Zukunft."))
        return naive


class RideUpdateSerializer(serializers.Serializer):
    """`PATCH activities/<id>/` — Name, Rad, Rolle. Alles andere kommt aus der Aufzeichnung."""

    name = serializers.CharField(required=False, max_length=255)
    bike = _BikeField(required=False, allow_null=True)
    indoor = serializers.ChoiceField(
        choices=IndoorMount.choices, required=False, allow_blank=True
    )
    # Nachträglich zuordnen: ein erkannter Positionswechsel oder eine Korrektur.
    aero_positions = AeroPositionsField(required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(_("Nichts zu ändern."))
        return attrs
