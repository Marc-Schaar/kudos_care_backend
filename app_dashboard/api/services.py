import logging
import statistics
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from datetime import date as dt_date
from datetime import timedelta

import polyline
import requests
from django.conf import settings
from django.contrib.gis.geos import LineString as DjangoLineString
from django.contrib.gis.geos import Point
from django.db import transaction
from django.db.models import F
from django.utils.dateparse import parse_datetime
from shapely.geometry import LineString as ShapelyLineString

from app_auth.api.utils import strava_get, sync_bikes_from_strava
from app_auth.consent import has_route_weather_consent, has_weather_consent
from app_auth.models import Profile, StravaConnection
from app_maintenance.api.tasks import recompute_weather_wear_for_bike
from app_maintenance.models import Bike
from app_radcomputer.models import RadcomputerSettings
from core.region import answer_language, distance, rain, speed, temperature

from ..models import (
    AUTOMATIC_SOURCES,
    IndoorMount,
    Ride,
    RideSource,
    RideStream,
    StravaUpload,
    StravaUploadStatus,
)
from .ride_figures import FIELDS as FIGURES
from .ride_figures import figures_from_strava
from .ride_matching import find_matching_ride, find_overlapping_ride
from .ride_rain import (
    SOURCE_ROUTE,
    build_ride_rain,
    merge_route_minutely,
    ride_precipitation,
    route_rain_locations,
    to_aware,
)
from .road_wetness import DRYING_FIELDS
from .wind import (
    average_headwind,
    compute_ride_wind,
    get_filtered_weather,
)

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 10
HISTORICAL_FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"

# Fahrt-Vorhersage (siehe predict_next_ride_date / app_notifications) — reine
# Heuristik auf Basis der juengsten Ride-Historie eines Bikes, keine ML-Prognose.
LOOKBACK_RIDE_COUNT = 10
MIN_RIDES_FOR_PREDICTION = 4

# Strava-Sportarten, die als Fahrt importiert werden. Alles andere (Lauf, Schwimmen,
# Wandern, ...) hat mit dem Verschleiß eines Rads nichts zu tun und bleibt draußen.
CYCLING_SPORT_TYPES = frozenset(
    {
        "Ride",
        "GravelRide",
        "MountainBikeRide",
        "EBikeRide",
        "EMountainBikeRide",
        "VirtualRide",
        "Velomobile",
        "Handcycle",
    }
)


def is_cycling_activity(activity_data: dict) -> bool:
    """
    Ist die Strava-Aktivität eine Radfahrt? Maßgeblich ist `sport_type`, ältere
    Antworten haben nur `type`. Fehlen beide, wird nicht geraten, sondern importiert —
    Strava liefert sie immer mit, ausgeschlossen wird nur, was sich als etwas anderes
    ausweist.
    """
    sport = activity_data.get("sport_type") or activity_data.get("type")
    return sport is None or sport in CYCLING_SPORT_TYPES


def indoor_mount(activity_data: dict, profile) -> str:
    """
    `Ride.indoor` für eine Strava-Aktivität. Strava sagt nur „auf der Rolle“, nicht wie das
    Rad darin steht: das kommt aus den Radcomputer-Einstellungen, sonst Direktantrieb.
    An der Fahrt lässt es sich danach ändern (`PATCH activities/<id>/`).
    """
    sport = activity_data.get("sport_type") or activity_data.get("type")
    if not activity_data.get("trainer") and sport != "VirtualRide":
        return ""
    return usual_mount(profile)


def usual_mount(profile) -> str:
    """Wie das Rad auf der Rolle steht, wenn es nur „Rolle“ heißt."""
    settings = RadcomputerSettings.objects.filter(profile=profile).first()
    return settings.trainer_mount if settings else IndoorMount.DIRECT


class StravaSyncService:
    @staticmethod
    def sync_bikes(connection: StravaConnection):
        """Holt die Bikes vom /athlete Endpunkt und synchronisiert sie."""
        profile = connection.profile
        try:
            resp = strava_get(
                connection,
                "https://www.strava.com/api/v3/athlete",
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()

            # Der Name wird nur beim ersten Mal übernommen (sonst setzte jeder Sync
            # zurück, was der Nutzer in der App umbenannt hat), und ein gleichnamiges
            # Rad ohne Strava-Id wird verknüpft statt verdoppelt.
            sync_bikes_from_strava(data, profile)
            logger.info("Bikes für Athlet %s synchronisiert.", connection.athlete_id)
        except Exception as e:
            logger.error("Fehler beim Bike-Sync für %s: %s", connection.athlete_id, e)
            raise

    MAX_SYNC_PAGES = 50

    @staticmethod
    def estimate_new_activity_count(connection: StravaConnection):
        """
        Schätzt die Anzahl noch zu importierender Aktivitäten: Strava-Gesamtzahl
        (aus /athletes/{id}/stats, Summe aller Sportarten-Totals) abzüglich der
        bereits in der DB vorhandenen Rides dieses Athleten. Liefert None, wenn
        die Gesamtzahl nicht ermittelt werden konnte (z.B. Strava-Fehler) –
        der Fortschritt wird dann ohne Gesamtzahl (nur laufender Zähler) angezeigt.
        """
        try:
            resp = strava_get(
                connection,
                f"https://www.strava.com/api/v3/athletes/{connection.athlete_id}/stats",
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            stats = resp.json()
        except requests.exceptions.RequestException as e:
            logger.warning(
                "Konnte Strava-Gesamtzahl für Athlet %s nicht ermitteln: %s",
                connection.athlete_id,
                e,
            )
            return None

        # Nur Radfahrten werden importiert (`is_cycling_activity`).
        total_on_strava = (stats.get("all_ride_totals") or {}).get("count", 0)
        already_synced = Ride.objects.filter(
            athlete_id=connection.profile_id, strava_id__isnull=False
        ).count()
        return max(total_on_strava - already_synced, 0)

    @classmethod
    def sync_activities(cls, connection: StravaConnection):
        """Holt die komplette Aktivitäten-Historie (paginiert) und synchronisiert sie."""
        try:
            total_count = 0
            page = 1

            while page <= cls.MAX_SYNC_PAGES:
                resp = strava_get(
                    connection,
                    "https://www.strava.com/api/v3/athlete/activities",
                    params={"per_page": settings.STRAVA_SYNC_PAGE_SIZE, "page": page},
                    timeout=REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                activities = resp.json()

                if not activities:
                    break

                for activity in activities:
                    try:
                        ride = StravaImportService.sync_activity_to_db(
                            activity, connection.profile
                        )
                        if ride is not None:
                            # Nur tatsächlich neu importierte Aktivitäten zählen für
                            # den Fortschritt – bereits synchronisierte werden von
                            # sync_activity_to_db mit None übersprungen.
                            StravaConnection.objects.filter(pk=connection.pk).update(
                                sync_progress_current=F("sync_progress_current") + 1
                            )
                    except Exception as e:
                        logger.error(
                            "Import fehlgeschlagen für Aktivität %s: %s",
                            activity.get("id"),
                            e,
                        )

                total_count += len(activities)

                if len(activities) < settings.STRAVA_SYNC_PAGE_SIZE:
                    break

                page += 1

            return total_count
        except requests.exceptions.RequestException as e:
            logger.error(f"Fehler beim Activity-Sync: {e}")
            raise

    @classmethod
    def full_sync(cls, connection: StravaConnection):
        """Kombinierter Sync-Prozess."""
        cls.sync_bikes(connection)

        total_new = cls.estimate_new_activity_count(connection)
        StravaConnection.objects.filter(pk=connection.pk).update(
            sync_progress_current=0, sync_progress_total=total_new
        )

        count = cls.sync_activities(connection)
        return count


class StravaImportService:
    def sync_activity_to_db(activity_data, profile):
        """
        Wandelt Strava-JSON in ein Ride-Objekt um und speichert es in PostGIS.
        """

        strava_id = activity_data["id"]
        if not is_cycling_activity(activity_data):
            return None
        known = (
            Ride.objects.filter(strava_id=strava_id)
            .only("pk", "source", "athlete_id", *FIGURES)
            .first()
        )
        if known is not None:
            fill_missing_figures(known, activity_data, profile)
            return None
        if link_to_local_ride(activity_data, profile) is not None:
            return None

        polyline_str = activity_data.get("map", {}).get("summary_polyline")
        start_latlng = activity_data.get("start_latlng")

        track = None
        point = None

        if polyline_str:
            coords = [(lon, lat) for lat, lon in polyline.decode(polyline_str)]
            reduced_coords = GeoSimplifyService.reduce_track(coords, tolerance=0.001)
            track = DjangoLineString(reduced_coords, srid=4326)

        if start_latlng and len(start_latlng) == 2:
            point = Point(start_latlng[1], start_latlng[0], srid=4326)

        gear_id = activity_data.get("gear_id")
        bike = (
            Bike.objects.filter(strava_bike_id=gear_id, athlete=profile).first()
            if gear_id
            else None
        )

        # Die Listenansicht des Voll-Syncs kennt kein Gerät: dann nichts überschreiben.
        device = (
            {"device_name": activity_data["device_name"][:120]}
            if activity_data.get("device_name")
            else {}
        )
        ride, created = Ride.objects.update_or_create(
            strava_id=activity_data["id"],
            defaults={
                **device,
                "name": activity_data.get("name"),
                "track": track,
                "start_latlng": point,
                "distance": activity_data.get("distance"),
                "start_date": activity_data.get("start_date_local"),
                "start_date_utc": activity_data.get("start_date"),
                "elapsed_time": activity_data.get("elapsed_time"),
                **figures_from_strava(activity_data),
                "athlete": profile,
                "bike": bike,
                "source": RideSource.STRAVA,
                "indoor": indoor_mount(activity_data, profile),
            },
        )

        try:
            stream_data = StravaStreamService.fetch_activity_streams(
                ride.strava_id, profile
            )
        except requests.exceptions.RequestException as e:
            logger.error(
                "Stream-Abruf fehlgeschlagen für Ride %s: %s", ride.strava_id, e
            )
            stream_data = None

        enrich_ride(ride, profile, stream_data)
        return ride


def fill_missing_figures(ride: Ride, activity_data: dict, profile) -> None:
    """
    Trägt an einer schon importierten Fahrt nur nach, was leer ist: Fahrten von vor diesen
    Feldern bekommen sie so beim nächsten Abgleich. Name, Rad und alles andere bleiben,
    wie sie sind, auch wenn sie in Kudos geändert wurden. Eigene Fahrten, die nur
    verknüpft sind, bekommen keine Strava-Werte: sie blieben sonst nach dem Trennen stehen.
    """
    if ride.source != RideSource.STRAVA or ride.athlete_id != profile.pk:
        return
    missing = {
        key: value
        for key, value in figures_from_strava(activity_data).items()
        if value is not None and getattr(ride, key) is None
    }
    if missing:
        Ride.objects.filter(pk=ride.pk).update(**missing)


def enrich_ride(ride: Ride, profile, stream_data: dict | None) -> None:
    """
    Alles, was nach dem Anlegen einer Fahrt kommt, egal woher sie stammt: Wetter, Wind
    und Regen (nur mit Einwilligung), der GPS-Stream und der Wetter-Verschleiß des
    Rads. `stream_data` hat die Form von Stravas Streams; Dateien bringen ihre Punkte
    in dieselbe Form (`ride_files.ParsedRide.stream_data()`).
    """
    avg_headwind = add_weather(ride, profile, stream_data)

    # Auch ohne Wetterdaten (Rolle, kein GPS): die Fahrt zählt für die Teile, und
    # auch für welche, die inzwischen im Regal liegen.
    if ride.bike_id:
        recompute_weather_wear_for_bike.delay(ride.bike_id)

    save_stream(ride, stream_data, avg_headwind)


def save_stream(
    ride: Ride, stream_data: dict | None, avg_headwind: float | None
) -> None:
    if not stream_data:
        return
    RideStream.objects.update_or_create(
        ride=ride,
        defaults={
            "latlngs": stream_data.get("latlng", {}).get("data"),
            "time_series": stream_data.get("time", {}).get("data"),
            "avg_headwind": avg_headwind,
            **raw_stream_fields(stream_data),
        },
    )


def add_weather(ride: Ride, profile, stream_data: dict | None) -> float | None:
    """
    Holt Wetter, Wind und Regen zur Fahrt und speichert sie; gibt den mittleren Gegenwind
    zurück. Nur mit Einwilligung und nie auf der Rolle: draußen regnete es dort umsonst,
    und die Strecke einer virtuellen Fahrt liegt irgendwo auf der Welt.
    """
    if ride.indoor:
        return None
    start_latlng = (
        [ride.start_latlng.y, ride.start_latlng.x] if ride.start_latlng else None
    )
    start_date = _local_date_string(ride.start_date)

    avg_headwind = None
    if start_latlng and start_date and has_weather_consent(profile):
        weather_info = WeatherService.get_historical_weather(
            start_latlng[0], start_latlng[1], start_date
        )
        # Ein einziger Segment-Durchlauf speist beides: den Stunden-Zeitverlauf
        # fuers Chart und den Durchschnitt fuer die Kopfzeile. Dadurch koennen
        # Text, Chart und Karte gar nicht mehr auseinanderlaufen.
        segments, _wind_source = compute_ride_wind(
            ride, (weather_info or {}).get("hourly") or {}, stream_data
        )
        avg_headwind = average_headwind(segments)
        ride.weather_data = {
            **get_filtered_weather(ride, weather_info, segments),
            "avg_headwind": avg_headwind,
        }
        ride_rain = WeatherService.get_ride_rain(
            ride, start_latlng[0], start_latlng[1], stream_data
        )
        if ride_rain:
            ride.weather_data["ride_rain"] = ride_rain
        ride.save()
    return avg_headwind


def set_indoor(ride: Ride, profile, indoor: str) -> None:
    """
    Korrigiert, ob und wie eine Fahrt auf der Rolle gefahren wurde. Drinnen fällt das
    Wetter weg, draußen wird es nachgeholt, sofern die Fahrt einen Startpunkt hat.
    """
    was_indoor = bool(ride.indoor)
    ride.indoor = indoor
    ride.aero_result = None
    if bool(indoor) == was_indoor:
        ride.save(update_fields=["indoor", "aero_result"])
        return
    ride.weather_data = None
    ride.save(update_fields=["indoor", "aero_result", "weather_data"])
    stream = RideStream.objects.filter(ride=ride).first()
    stream_data = (
        {"latlng": {"data": stream.latlngs}, "time": {"data": stream.time_series}}
        if stream and stream.latlngs
        else None
    )
    try:
        avg_headwind = add_weather(ride, profile, stream_data)
    except Exception:
        # Wie beim Import: ohne Wetter ist besser als gar nicht gespeichert.
        logger.exception("Wetter für Fahrt %s nicht nachgeholt.", ride.pk)
        avg_headwind = None
    if stream:
        stream.avg_headwind = avg_headwind
        stream.save(update_fields=["avg_headwind"])


#: Stravas Stream-Name -> Feld an `RideStream`. Dieselben Namen liefert
#: `ride_files.ParsedRide.stream_data()`.
RAW_STREAMS = {
    "altitude": "altitude",
    "watts": "watts",
    "velocity_smooth": "velocity",
    "distance": "distance",
    "temp": "temp",
}


def raw_stream_fields(stream_data: dict | None) -> dict:
    """
    Die Rohdaten für die Aero-Auswertung, nur wenn sie zur Punktzahl von `latlng`
    passen: ein verschobener Stream wäre schlimmer als keiner.
    """
    stream_data = stream_data or {}
    # Auf der Rolle gibt es keine Punkte; dann zählt die Zeitreihe.
    count = len(
        (stream_data.get("latlng") or {}).get("data")
        or (stream_data.get("time") or {}).get("data")
        or []
    )
    fields = {}
    for key, field in RAW_STREAMS.items():
        values = (stream_data.get(key) or {}).get("data")
        fields[field] = (
            values
            if values and len(values) == count and any(v is not None for v in values)
            else None
        )
    return fields


def _local_date_string(value) -> str | None:
    """`YYYY-MM-DD` der Ortszeit — `start_date` ist Ortszeit, als UTC beschriftet."""
    if not value:
        return None
    if isinstance(value, str):
        return value.split("T")[0]
    return value.date().isoformat()


def _strava_external_uuid(value) -> str | None:
    """
    Unsere `external_id` steckt am Anfang von Stravas Feld — Strava hängt je nach
    Upload-Weg die Dateiendung an. Fremde Werte (`garmin_push_…`) ergeben `None`.
    """
    if not value:
        return None
    candidate = str(value)[:36]
    try:
        return str(uuid.UUID(candidate))
    except ValueError:
        return None


def link_to_local_ride(activity_data: dict, profile) -> Ride | None:
    """
    Gehört diese Strava-Aktivität zu einer Fahrt, die schon in Kudos Care steht (im
    Radcomputer aufgezeichnet, als Datei importiert, von Hand eingetragen)? Dann wird
    nur die Strava-Id angehängt — die Fahrt bleibt, wie sie ist, samt Herkunft. Unter
    der Profilsperre, damit Webhook, Sync und Upload-Task nicht gleichzeitig entscheiden.
    """
    with transaction.atomic():
        Profile.objects.select_for_update().filter(pk=profile.pk).first()
        if Ride.objects.filter(strava_id=activity_data["id"]).exists():
            return None
        local = find_matching_ride(
            profile,
            external_id=_strava_external_uuid(activity_data.get("external_id")),
            start_utc=parse_datetime(activity_data.get("start_date") or ""),
            start_local=parse_datetime(activity_data.get("start_date_local") or ""),
            distance_m=activity_data.get("distance"),
            queryset=Ride.objects.filter(strava_id__isnull=True),
        ) or find_overlapping_ride(
            profile,
            start_utc=parse_datetime(activity_data.get("start_date") or ""),
            elapsed_s=activity_data.get("elapsed_time"),
            queryset=Ride.objects.filter(
                strava_id__isnull=True, source__in=AUTOMATIC_SOURCES
            ),
        )
        if local is None:
            return None
        Ride.objects.filter(pk=local.pk).update(strava_id=activity_data["id"])
        StravaUpload.objects.filter(ride=local).exclude(
            status=StravaUploadStatus.DONE
        ).update(status=StravaUploadStatus.DONE, error="")
        local.strava_id = activity_data["id"]
        return local


class StravaStreamService:
    @staticmethod
    def fetch_activity_streams(activity_id, profile):
        url = f"https://www.strava.com/api/v3/activities/{activity_id}/streams"
        # Höhe, Leistung, Tempo, Distanz und Temperatur für die Aero-Auswertung
        # (`aero.py`). Strava liefert nur, was die Aufzeichnung hat.
        params = {
            "keys": "latlng,time,altitude,watts,velocity_smooth,distance,temp",
            "key_by_type": "true",
        }

        response = strava_get(profile, url, params=params, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        return response.json()


class GeoSimplifyService:
    @staticmethod
    def reduce_track(points, tolerance=0.001):
        """
        Vereinfacht einen Track mit dem Ramer-Douglas-Peucker-Algorithmus.

        :param points: Liste von (lon, lat) Tupeln
        :param tolerance: Grad der Vereinfachung (0.001 ≈ 100–110 m)
        """
        line = ShapelyLineString(points)
        simplified = line.simplify(tolerance, preserve_topology=True)
        return list(simplified.coords)


def _mean(values):
    values = [v for v in (values or []) if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def build_ride_summary_prompt(ride: Ride) -> tuple[str, str]:
    """
    Baut (system_prompt, user_prompt) fuer die KI-Zusammenfassung einer Fahrt.
    Fasst nur bereits vorhandene Zahlen (Distanz/Dauer/Wetter/Gegenwind) in
    Worten zusammen — die KI berechnet nichts selbst.
    """
    weather = ride.weather_data or {}
    distance_km = round(ride.distance / 1000, 1) if ride.distance else None
    duration_min = round(ride.elapsed_time / 60) if ride.elapsed_time else None
    precipitation = ride_precipitation(weather, ride.start_date, ride.elapsed_time)

    def written(value: float | None, unit: Callable[[float], str]) -> str:
        return "unbekannt" if value is None else unit(value)

    system_prompt = (
        "Du bist ein Assistent für eine Fahrrad-Wartungs-App mit Strava-Integration. Du "
        "bekommst bereits fertig berechnete Kennzahlen zu einer einzelnen Fahrt (Distanz, "
        "Dauer, Wetter, Gegenwind). Fasse die Fahrt in 2-3 kurzen, allgemeinverständlichen "
        f"Sätzen auf {answer_language()} zusammen, wie ein kurzer Rückblick. Nutze ausschließlich die "
        "gegebenen Zahlen — führe KEINE eigenen Berechnungen durch und erfinde KEINE "
        "zusätzlichen Werte oder Statistiken. Fehlende Werte einfach weglassen, nicht "
        "erwähnen. Halte den Ton sachlich, aber freundlich. Antworte nur mit dem Text, "
        "ohne Einleitung, ohne Anführungszeichen."
    )
    user_prompt = (
        f"Name der Fahrt: {ride.name}\n"
        f"Fahrrad: {ride.bike.name if ride.bike else 'unbekannt'}\n"
        f"Datum: {ride.start_date}\n"
        f"Distanz: {written(distance_km, lambda km: distance(km, 1))}\n"
        f"Dauer: {duration_min} Minuten\n"
        "Durchschnittstemperatur: "
        f"{written(_mean(weather.get('temperature_2m')), temperature)}\n"
        "Durchschnittlicher Niederschlag pro Stunde: "
        f"{written(precipitation, rain)}\n"
        "Durchschnittliche Windgeschwindigkeit: "
        f"{written(_mean(weather.get('wind_speed_10m')), speed)}\n"
        f"Durchschnittlicher Gegenwind: {written(weather.get('avg_headwind'), speed)}\n"
    )
    return system_prompt, user_prompt


@dataclass(frozen=True)
class RideRhythm:
    """
    Wie dieses Bike zuletzt gefahren wurde, als Grundlage für die Fahrt-Vorhersage.
    Reine Heuristik auf den letzten `LOOKBACK_RIDE_COUNT` Fahrten, kein ML.

    `next_ride_raw` ist die ungeklemmte Schätzung: liegt sie in der Vergangenheit, ist
    der Nutzer nach seinem eigenen Rhythmus "überfällig" (Winterpause, Urlaub). Die
    App sagt das dann so, statt jeden Tag aufs Neue "heute" zu behaupten.
    """

    rides_considered: int
    last_ride: date
    median_gap_days: float
    median_km: float | None
    next_ride_raw: date

    @property
    def next_ride(self) -> date:
        # Keine Rückwärts-Projektion: compute_wear(as_of=...) soll nie in die
        # Vergangenheit schauen, also ist "heute" der früheste sinnvolle Punkt.
        return max(self.next_ride_raw, date.today())

    @property
    def is_overdue(self) -> bool:
        return self.next_ride_raw < date.today()


def ride_rhythm(bike: Bike) -> RideRhythm | None:
    """
    Median der Tage-Lücken und der Distanzen über die letzten Fahrten dieses Bikes.
    Median statt Mittelwert, damit eine lange Pause oder eine einzelne Tagestour die
    Schätzung nicht verzieht. None bei zu wenig Historie (`MIN_RIDES_FOR_PREDICTION`).

    Eine Query für Datum und Strecke — vorher fragten `predict_next_ride_date` und
    `predict_next_ride_km` getrennt.
    """
    rows = list(
        Ride.objects.filter(bike=bike, start_date__isnull=False)
        .order_by("-start_date")
        .values_list("start_date", "distance")[:LOOKBACK_RIDE_COUNT]
    )
    if len(rows) < MIN_RIDES_FOR_PREDICTION:
        return None

    dates = [start for start, _ in rows]
    gaps_days = [(dates[i] - dates[i + 1]).days for i in range(len(dates) - 1)]
    median_gap = statistics.median(gaps_days)

    distances = [dist for _, dist in rows if dist is not None]
    median_km = (
        round(statistics.median(distances) / 1000, 1)
        if len(distances) >= MIN_RIDES_FOR_PREDICTION
        else None
    )

    last_ride = dates[0].date()
    return RideRhythm(
        rides_considered=len(rows),
        last_ride=last_ride,
        median_gap_days=median_gap,
        median_km=median_km,
        next_ride_raw=last_ride + timedelta(days=median_gap),
    )


def predict_next_ride_date(bike: Bike) -> date | None:
    """
    Wann dieses Bike voraussichtlich wieder gefahren wird (frühestens heute) — Basis
    für die "voraussichtlich unsafe bei nächster Fahrt"-Benachrichtigung (siehe
    app_maintenance.api.services.get_predicted_unsafe_bikes) und die Prognose im
    Dashboard. Details in `ride_rhythm()`.
    """
    rhythm = ride_rhythm(bike)
    return rhythm.next_ride if rhythm else None


def predict_next_ride_km(bike: Bike) -> float | None:
    """
    Schätzt die Strecke der nächsten Fahrt (Median, siehe `ride_rhythm()`).

    Ohne diesen Wert projizierte die Vorhersage-Mail nur die Tage-Achse, und die meisten
    Teile sind über km begrenzt — die Mail ging dadurch praktisch nie raus.
    """
    rhythm = ride_rhythm(bike)
    return rhythm.median_km if rhythm else None


class WeatherService:
    @staticmethod
    def get_historical_weather(lat, lon, date):
        """
        Ruft das historische Wetter für einen Punkt an einem Datum ab.

        `timezone=auto` ist Pflicht: `Ride.start_date` kommt aus Stravas
        `start_date_local` — Ortszeit, trotz des angehängten `Z`. Ohne den Parameter
        antwortet Open-Meteo in UTC, und das Wetterfenster jeder Fahrt lag um den
        UTC-Abstand daneben (im Winter eine, im Sommer zwei Stunden zu spät). Ein
        Schauer während der Fahrt fiel so regelmäßig aus dem Fenster. Mit `auto`
        liefert Open-Meteo die Stunden in Ortszeit ohne Zonenangabe, `_to_aware()`
        liest sie wie `start_date` als „UTC" — beide Seiten zählen dieselbe Uhr.

        Ab dem Vortag, damit `road_wetness.LOOKBACK_HOURS` vor einer Morgenfahrt
        abgedeckt sind; Sonne und Luftfeuchte braucht das Abtrocknen der Straße.
        """
        url = "https://archive-api.open-meteo.com/v1/archive"
        day = dt_date.fromisoformat(str(date)[:10])
        params = {
            "latitude": lat,
            "longitude": lon,
            "start_date": (day - timedelta(days=1)).isoformat(),
            "end_date": day.isoformat(),
            "hourly": ",".join(
                (
                    "temperature_2m",
                    "precipitation",
                    "wind_speed_10m",
                    "wind_direction_10m",
                    *DRYING_FIELDS,
                )
            ),
            "timezone": "auto",
        }
        try:
            response = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as e:
            # Ohne Koordinaten: der Startpunkt ist oft die Wohnadresse, und auch der Text
            # der Exception enthält sie (als Teil der URL).
            logger.error("Wetterdaten-Abruf fehlgeschlagen: %s", type(e).__name__)
            return None

    @staticmethod
    def get_ride_rain(ride, lat, lon, stream_data=None) -> dict | None:
        """
        Regen in 15-Minuten-Schritten für die Dauer der Fahrt.

        Mit `route_weather_consent_at` und GPS-Stream dort, wo die Fahrt gerade war, sonst
        am Startpunkt. Die Einwilligung wird hier geprüft, direkt vor dem Aufruf.

        Das Archiv kennt nur Stundenwerte, deshalb die Historical-Forecast-API. Nativ
        viertelstündlich ist sie in Mitteleuropa und Nordamerika, anderswo interpoliert
        Open-Meteo die Stundenwerte. Ein Fehlschlag kostet nur die Auflösung: Die Fahrt
        rechnet dann mit den Stundenwerten weiter.
        """
        start = to_aware(ride.start_date)
        if start is None or not ride.elapsed_time:
            return None

        if stream_data and has_route_weather_consent(ride.athlete):
            route_rain = WeatherService._get_route_rain(ride, start, stream_data)
            if route_rain:
                return route_rain

        forecasts = WeatherService._fetch_minutely(ride, start, [(lat, lon)])
        if not forecasts:
            return None
        return build_ride_rain(start, ride.elapsed_time, forecasts[0])

    @staticmethod
    def _get_route_rain(ride, start, stream_data) -> dict | None:
        locations = route_rain_locations(start, ride.elapsed_time, stream_data)
        places = list(dict.fromkeys((lat, lon) for _, lat, lon in locations))
        if not places:
            return None
        forecasts = WeatherService._fetch_minutely(ride, start, places)
        if not forecasts or len(forecasts) != len(places):
            return None
        minutely = merge_route_minutely(locations, dict(zip(places, forecasts)))
        return build_ride_rain(start, ride.elapsed_time, minutely, SOURCE_ROUTE)

    @staticmethod
    def _fetch_minutely(ride, start, places) -> list[dict] | None:
        """
        `minutely_15`-Blöcke in der Reihenfolge von `places`. Die Fehlermeldung bleibt aus
        dem Log, weil die URL darin die Koordinaten enthält.
        """
        end = start + timedelta(seconds=ride.elapsed_time)
        params = {
            "latitude": ",".join(str(lat) for lat, _ in places),
            "longitude": ",".join(str(lon) for _, lon in places),
            "start_date": start.date().isoformat(),
            "end_date": end.date().isoformat(),
            "minutely_15": "precipitation",
            "timezone": "auto",
        }
        try:
            response = requests.get(
                HISTORICAL_FORECAST_URL, params=params, timeout=REQUEST_TIMEOUT
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.exceptions.RequestException, ValueError):
            logger.warning("15-Minuten-Regen für Ride %s nicht abrufbar.", ride.pk)
            return None
        results = payload if isinstance(payload, list) else [payload]
        return [result.get("minutely_15") or {} for result in results]
