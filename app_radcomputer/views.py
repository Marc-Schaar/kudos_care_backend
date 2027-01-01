"""
Radcomputer: gespeicherte Strava-Routen holen, Einstellungen, Orte und Wind.

Aufgezeichnete Fahrten laufen nicht mehr hier durch: der Radcomputer schickt sie an
`POST /api/activities/import/` (app_dashboard), das sie in Kudos Care speichert und —
wenn gewünscht — im Hintergrund zu Strava hochlädt (`api/strava_upload.py`).

Routen nutzen den Strava-Zugang aus app_auth (Token-Refresh); ohne Verbindung antworten
sie mit 403 `strava_not_connected`. Orte stehen nur verschlüsselt in der Datenbank, der
Wind kommt von Open-Meteo, nur mit Wetter-Einwilligung.
"""

import logging

import requests
from django.core.cache import cache
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from app_auth.api.utils import StravaNotConnected, strava_request
from app_auth.consent import has_weather_consent
from app_auth.models import Profile, StravaConnection
from app_auth.profiles import (
    StravaNotConnectedError,
    profile_for,
    strava_connection_for,
)

from .crypto import InvalidToken
from .models import RadcomputerSettings, SavedPlace, SavedWorkout
from .serializers import (
    RadcomputerSettingsSerializer,
    SavedPlaceSerializer,
    SavedWorkoutSerializer,
)

logger = logging.getLogger("my_app_debug")

STRAVA_API = "https://www.strava.com/api/v3"


def _error(message: str, http_status: int, **extra) -> Response:
    return Response({"detail": message, **extra}, status=http_status)


class RadcomputerView(APIView):
    permission_classes = [IsAuthenticated]

    def get_athlete(self) -> Profile:
        return profile_for(self.request)

    def get_strava(self) -> StravaConnection:
        """Die Strava-Verbindung, sonst 403 `strava_not_connected`."""
        return strava_connection_for(self.request)

    def strava(self, profile, method: str, path: str, **kwargs):
        """Aufruf mit Klartext-Fehlern statt Exceptions."""
        try:
            res = strava_request(profile, method, f"{STRAVA_API}{path}", **kwargs)
        except StravaNotConnected:
            raise StravaNotConnectedError()
        except requests.HTTPError:
            # Refresh abgelehnt: Zugriff in Strava widerrufen.
            return None, _error(
                _("Die Strava-Verbindung ist abgelaufen. Bitte neu anmelden."), 401
            )
        except requests.RequestException:
            logger.exception("Strava nicht erreichbar")
            return None, _error(_("Strava ist gerade nicht erreichbar."), 502)
        if res.status_code == 429:
            return None, _error(
                _(
                    "Strava-Anfragelimit erreicht. Bitte in 15 Minuten erneut versuchen."
                ),
                429,
            )
        return res, None


class RouteListView(RadcomputerView):
    """GET /api/radcomputer/routes/?page=1 — gespeicherte Routen, Radrouten zuerst."""

    def get(self, request):
        profile = self.get_athlete()
        try:
            page = max(1, int(request.query_params.get("page", 1)))
        except ValueError:
            page = 1
        res, err = self.strava(
            profile,
            "GET",
            f"/athletes/{self.get_strava().athlete_id}/routes",
            params={"page": page, "per_page": 50},
        )
        if err:
            return err
        if res.status_code != 200:
            return _error(
                _("Strava antwortet mit HTTP {status_code}.").format(
                    status_code=res.status_code
                ),
                502,
            )
        routes = [
            {
                # id_str: Routen-IDs sind länger, als eine JS-Zahl genau abbilden kann.
                "id": r.get("id_str") or str(r.get("id")),
                "name": r.get("name") or "Route",
                "distance_m": r.get("distance") or 0,
                "elevation_m": r.get("elevation_gain") or 0,
                "ride": r.get("type") == 1,
                "private": bool(r.get("private")),
                "updated_at": r.get("updated_at"),
                # Grobe Form der Strecke (Google-Polyline) für den Umriss in der Liste
                "polyline": (r.get("map") or {}).get("summary_polyline") or "",
            }
            for r in res.json()
        ]
        routes.sort(key=lambda r: not r["ride"])
        return Response({"routes": routes, "page": page, "more": len(routes) == 50})


class RouteGpxView(RadcomputerView):
    """GET /api/radcomputer/routes/<id>/gpx/ — Route als GPX zum Nachfahren."""

    def get(self, request, route_id: str):
        profile = self.get_athlete()
        if not route_id.isdigit():
            return _error(_("Ungültige Routen-ID."), 400)
        res, err = self.strava(
            profile, "GET", f"/routes/{route_id}/export_gpx", timeout=30
        )
        if err:
            return err
        if res.status_code == 404:
            return _error(_("Route nicht gefunden oder privat ohne Freigabe."), 404)
        if res.status_code != 200:
            return _error(
                _("Strava antwortet mit HTTP {status_code}.").format(
                    status_code=res.status_code
                ),
                502,
            )
        return HttpResponse(
            res.content, content_type="application/gpx+xml; charset=utf-8"
        )


# --- Einstellungen und gespeicherte Orte ------------------------------------------------

MAX_PLACES = 50


class SettingsView(RadcomputerView):
    """
    GET /api/radcomputer/settings/  — gespeicherte Einstellungen; `stored: false` heißt,
                                      es gibt noch keine (dann die Standardwerte).
    PUT /api/radcomputer/settings/  — legt an oder aktualisiert. Teilweise Angaben sind
                                      erlaubt, damit ältere Clients ohne neue Felder nichts
                                      zurücksetzen.
    """

    def get(self, request):
        profile = self.get_athlete()
        instance = RadcomputerSettings.objects.filter(profile=profile).first()
        data = RadcomputerSettingsSerializer(
            instance or RadcomputerSettings(profile=profile)
        ).data
        return Response({**data, "stored": instance is not None})

    def put(self, request):
        profile = self.get_athlete()
        instance, _ = RadcomputerSettings.objects.get_or_create(profile=profile)
        serializer = RadcomputerSettingsSerializer(
            instance, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({**serializer.data, "stored": True})


def _place_payload(place: SavedPlace) -> dict | None:
    try:
        return {"id": place.id, **place.data}
    except (InvalidToken, ValueError, KeyError):
        # Falscher Schlüssel oder kaputter Eintrag: überspringen statt die Liste zu
        # sprengen. Ohne Namen loggen, der wäre Klartext.
        logger.error("Gespeicherter Ort %s nicht entschlüsselbar", place.id)
        return None


class SavedPlaceListView(RadcomputerView):
    """
    GET  /api/radcomputer/places/  — alle Orte, entschlüsselt.
    POST /api/radcomputer/places/  — {name, lat, lon}; ein Ort gleichen Namens wird ersetzt
                                     (wie bisher im Frontend), Antwort 201 bzw. 200.
    """

    def get(self, request):
        places = SavedPlace.objects.filter(profile=self.get_athlete())
        return Response([p for p in map(_place_payload, places) if p is not None])

    def post(self, request):
        profile = self.get_athlete()
        serializer = SavedPlaceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        existing = None
        places = list(SavedPlace.objects.filter(profile=profile))
        for place in places:
            payload = _place_payload(place)
            if payload and payload["name"] == data["name"]:
                existing = place
                break
        if existing is None and len(places) >= MAX_PLACES:
            return _error(
                _("Höchstens {max} Orte speicherbar.").format(max=MAX_PLACES),
                400,
            )

        place = existing or SavedPlace(profile=profile)
        place.data = data
        place.save()
        return Response(
            {"id": place.id, **place.data},
            status=status.HTTP_200_OK if existing else status.HTTP_201_CREATED,
        )


class SavedPlaceDetailView(RadcomputerView):
    """DELETE /api/radcomputer/places/<id>/"""

    def delete(self, request, place_id: int):
        place = get_object_or_404(SavedPlace, id=place_id, profile=self.get_athlete())
        place.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- Gespeicherte Trainings ---------------------------------------------------------------

MAX_WORKOUTS = 50


class SavedWorkoutListView(RadcomputerView):
    """
    GET  /api/radcomputer/workouts/  — alle Trainings samt Inhalt, zuletzt benutzte zuerst
                                       (der Client hält sie für die Fahrt ohne Netz vor).
    POST /api/radcomputer/workouts/  — {name, file_name, content}; dieselbe Datei wird
                                       ersetzt und rückt nach oben. 201 bzw. 200.
    """

    def get(self, request):
        workouts = SavedWorkout.objects.filter(profile=self.get_athlete())
        return Response(SavedWorkoutSerializer(workouts, many=True).data)

    def post(self, request):
        profile = self.get_athlete()
        serializer = SavedWorkoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        mine = SavedWorkout.objects.filter(profile=profile)
        known = mine.filter(file_name=data["file_name"]).exists()
        if not known and mine.count() >= MAX_WORKOUTS:
            return _error(
                _("Höchstens {max} Trainings speicherbar.").format(max=MAX_WORKOUTS),
                400,
            )
        workout, created = SavedWorkout.objects.update_or_create(
            profile=profile,
            file_name=data["file_name"],
            defaults={"name": data["name"], "content": data["content"]},
        )
        return Response(
            SavedWorkoutSerializer(workout).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class SavedWorkoutDetailView(RadcomputerView):
    """DELETE /api/radcomputer/workouts/<id>/"""

    def delete(self, request, workout_id: int):
        get_object_or_404(
            SavedWorkout, id=workout_id, profile=self.get_athlete()
        ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- Aktueller Wind ---------------------------------------------------------------------

OPEN_METEO_FORECAST = "https://api.open-meteo.com/v1/forecast"
# Zwei Nachkommastellen ≈ 1 km: reicht für ein Wettermodell mit km-Raster, und Open-Meteo
# erfährt nicht die genaue Position. Gleichzeitig der Cache-Schlüssel.
WIND_COORD_DIGITS = 2
# Open-Meteo rechnet die aktuellen Werte im 15-Minuten-Takt neu.
WIND_CACHE_SECONDS = 10 * 60
WIND_TIMEOUT_SECONDS = 8


def _coordinate(raw: str | None, limit: float) -> float | None:
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if value != value or abs(value) > limit:  # NaN oder außerhalb
        return None
    return round(value, WIND_COORD_DIGITS)


class GuestWindThrottle(AnonRateThrottle):
    """Nur für Gäste. Der Radcomputer fragt alle zehn Minuten, eine Familie teilt eine IP."""

    scope = "guest_wind"


class WindView(RadcomputerView):
    """
    GET /api/radcomputer/wind/?lat=..&lon=..  — aktueller Wind am Standort.

    Antwort: {speed_kmh, gusts_kmh, direction_deg, temperature_c, precipitation_mm,
    observed_at, lat, lon}. `precipitation_mm` ist die Summe der letzten 15 Minuten. `direction_deg`
    ist meteorologisch, also die Richtung, AUS der der Wind kommt (0 = Nord), wie in
    `app_dashboard/api/wind.py`. `lat`/`lon` sind die gerundeten Koordinaten, für die
    der Wert gilt.

    Live-Koordinaten gehen an einen Dritten, deshalb nur mit Wetter-Einwilligung (403
    `weather_consent_required`). Koordinaten werden nicht geloggt.

    Auch ohne Konto: der Radcomputer läuft ohne Anmeldung. Die Einwilligung steht dann auf
    dem Gerät und kommt als `consent=1` mit, gespeichert wird hier nichts. Mit Konto gilt
    allein die Einwilligung im Konto.
    """

    permission_classes = [AllowAny]
    throttle_classes = [GuestWindThrottle]

    def get(self, request):
        if request.user.is_authenticated:
            consent = has_weather_consent(self.get_athlete())
        else:
            consent = request.query_params.get("consent") == "1"
        if not consent:
            return _error(
                _("Für Winddaten fehlt die Einwilligung in die Wetterdaten."),
                status.HTTP_403_FORBIDDEN,
                code="weather_consent_required",
            )
        lat = _coordinate(request.query_params.get("lat"), 90)
        lon = _coordinate(request.query_params.get("lon"), 180)
        if lat is None or lon is None:
            return _error(_("lat und lon fehlen oder sind ungültig."), 400)

        key = f"rc-wind:{lat:.{WIND_COORD_DIGITS}f}:{lon:.{WIND_COORD_DIGITS}f}"
        payload = cache.get(key)
        if payload is None:
            payload = _fetch_wind(lat, lon)
            if payload is None:
                return _error(_("Winddaten sind gerade nicht verfügbar."), 502)
            cache.set(key, payload, WIND_CACHE_SECONDS)
        return Response(payload)


def _fetch_wind(lat: float, lon: float) -> dict | None:
    try:
        res = requests.get(
            OPEN_METEO_FORECAST,
            params={
                "latitude": lat,
                "longitude": lon,
                # Temperatur und Niederschlag kommen im selben Abruf mit: Die
                # Datenfelder „Temperatur" und „Regen jetzt" kosten so keinen
                # zweiten Weg zu Open-Meteo.
                "current": (
                    "wind_speed_10m,wind_direction_10m,wind_gusts_10m,"
                    "temperature_2m,precipitation"
                ),
                "wind_speed_unit": "kmh",
                "timezone": "GMT",
            },
            timeout=WIND_TIMEOUT_SECONDS,
        )
        res.raise_for_status()
        current = res.json().get("current") or {}
    except (requests.RequestException, ValueError, AttributeError) as exc:
        logger.warning(
            "Open-Meteo (aktueller Wind) fehlgeschlagen: %s", type(exc).__name__
        )
        return None

    speed = current.get("wind_speed_10m")
    direction = current.get("wind_direction_10m")
    if not isinstance(speed, (int, float)) or not isinstance(direction, (int, float)):
        logger.warning("Open-Meteo lieferte keinen aktuellen Wind")
        return None
    gusts = current.get("wind_gusts_10m")
    temperature = current.get("temperature_2m")
    precipitation = current.get("precipitation")
    observed = current.get("time")
    return {
        "speed_kmh": float(speed),
        "gusts_kmh": float(gusts) if isinstance(gusts, (int, float)) else None,
        "temperature_c": (
            float(temperature) if isinstance(temperature, (int, float)) else None
        ),
        "precipitation_mm": (
            float(precipitation) if isinstance(precipitation, (int, float)) else None
        ),
        "direction_deg": float(direction) % 360,
        # timezone=GMT: Open-Meteo liefert die Zeit ohne Zonenangabe.
        "observed_at": f"{observed}Z" if isinstance(observed, str) else None,
        "lat": lat,
        "lon": lon,
    }
