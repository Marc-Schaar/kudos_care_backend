import json
import logging

from celery.result import AsyncResult
from django.core.serializers import serialize
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from app_auth.consent import ai_consent_required_response, has_ai_consent
from app_auth.mixins import CsrfExemptSessionAuthentication
from app_auth.models import StravaConnection
from app_auth.profiles import (
    STRAVA_NOT_CONNECTED_CODE,
    StravaNotConnectedError,
    in_own_units,
    profile_for,
    strava_connection_for,
)
from app_billing.entitlements import HasPro
from app_maintenance.api.ai_providers import generate_reviewed_text, get_ai_provider
from app_maintenance.api.services import (
    after_ride,
    attach_segment_wear,
    build_ride_wear_impact_prompt,
    ride_wear_breakdown,
    ride_wear_impact_is_stale,
)
from app_maintenance.api.tasks import recompute_weather_wear_for_bike
from app_notifications.services import send_disconnect_confirmation
from app_wahoo.connect import remember_deleted
from core.region import written_for

from ..models import Ride, RideSource, StravaUpload, StravaUploadStatus
from .aero import localized, ride_aero
from .bulk_import import already_here
from .ingest import DuplicateRide, IngestResult, ingest_file, ingest_manual
from .partner_policy import (
    no_ai_response,
    ride_from_partner,
    strava_sharing_response,
)
from .ride_files import RideFileError, parse_ride_file
from .ride_picture import ride_picture
from .ride_rain import ride_precipitation
from .ride_sport import OTHER
from .ride_window import ride_window
from .serializers import (
    ImportCheckSerializer,
    ManualRideSerializer,
    RideImportSerializer,
    RideSerializer,
    RideStravaUploadSerializer,
    RideUpdateSerializer,
    StravaSyncStatusSerializer,
)
from .services import build_ride_summary_prompt, set_indoor
from .strava_disconnect import disconnect_strava
from .strava_upload import can_upload, push_ride_edit, queue_upload
from .tasks import (  # noqa: F401 (Celery-Registrierung)
    run_strava_sync,
    upload_ride_to_strava,
)
from .wind import (
    compute_ride_wind,
    hourly_from_weather_data,
    segments_to_geojson,
)

logger = logging.getLogger("my_app_debug")


class StravaSyncView(APIView):
    """POST /api/strava/sync/ — Stößt einen asynchronen Strava-Sync an (Celery)."""

    authentication_classes = [CsrfExemptSessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        connection = strava_connection_for(request)

        updated = StravaConnection.objects.filter(
            pk=connection.pk, sync_status__in=["idle", "success", "error", "cancelled"]
        ).update(
            sync_status="running",
            sync_started_at=timezone.now(),
            sync_error="",
            sync_progress_current=None,
            sync_progress_total=None,
        )

        if updated:
            async_result = run_strava_sync.delay(connection.pk)
            StravaConnection.objects.filter(pk=connection.pk).update(
                sync_task_id=async_result.id
            )

        return Response({"status": "running"}, status=status.HTTP_202_ACCEPTED)


class StravaSyncCancelView(APIView):
    """POST /api/strava/sync/cancel/ — Bricht einen laufenden Sync manuell ab."""

    authentication_classes = [CsrfExemptSessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        connection = strava_connection_for(request)

        if connection.sync_status != "running":
            return Response(
                {"status": connection.sync_status}, status=status.HTTP_200_OK
            )

        if connection.sync_task_id:
            AsyncResult(connection.sync_task_id).revoke(terminate=True)

        StravaConnection.objects.filter(pk=connection.pk, sync_status="running").update(
            sync_status="cancelled",
            sync_finished_at=timezone.now(),
            sync_error=gettext_noop("Manuell abgebrochen"),
        )
        return Response({"status": "cancelled"}, status=status.HTTP_200_OK)


class StravaSyncStatusView(APIView):
    """GET /api/strava/sync-status/ — Aktueller Sync-Status des eingeloggten Athleten."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        connection = strava_connection_for(request)
        return Response(StravaSyncStatusSerializer(connection).data)


class ActivityListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        rides = (
            Ride.objects.filter(athlete__user=request.user)
            .select_related("strava_upload")
            .defer("source_file", "ai_summary", "wear_impact_summary")
        )
        serializer = RideSerializer(rides, many=True)
        return Response(serializer.data)


def _upload_state(ride: Ride) -> dict:
    upload = StravaUpload.objects.filter(ride=ride).first()
    if ride.strava_id is not None:
        return {"status": "done", "strava_id": ride.strava_id}
    if upload is None:
        return {"status": "off"}
    return {"status": upload.status, "error": _(upload.error) if upload.error else None}


def _start_upload_if_wanted(profile, ride: Ride, data: dict) -> dict:
    """
    Lädt eine neu erfasste Fahrt zu Strava hoch, wenn gewünscht. Antwortet mit dem
    Stand: `pending`, `off` (nicht gewünscht), `strava_not_connected` oder
    `scope_missing` (der Client holt die Erlaubnis nach und stößt
    `activities/<id>/strava-upload/` an).
    """
    wants = data.get("upload_to_strava")
    if wants is None:
        wants = profile.auto_upload_to_strava and profile.has_strava
    if not wants:
        return {"status": "off"}
    reason = can_upload(profile)
    if reason:
        return {"status": reason}
    queue_upload(ride, data)
    return {"status": StravaUploadStatus.PENDING}


def _ride_created_response(
    result: IngestResult, profile=None, data: dict | None = None
) -> Response:
    ride = result.ride
    if result.created and profile is not None:
        upload = _start_upload_if_wanted(profile, ride, data or {})
    else:
        upload = _upload_state(ride)
    return Response(
        {
            "id": ride.pk,
            "created": result.created,
            "name": ride.name,
            "source": ride.source,
            "strava_id": ride.strava_id,
            "strava_upload": upload,
        },
        status=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK,
    )


class ActivityStravaUploadView(APIView):
    """
    POST /api/activities/<id>/strava-upload/ {description?, commute?, trainer?,
                                              sport_type?, hide_from_home?}

    Lädt eine selbst erfasste Fahrt (erneut) zu Strava hoch — nach einem Fehler, nach
    dem Nachholen der Upload-Erlaubnis oder für eine Fahrt von vor der Verbindung.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, id):
        profile = profile_for(request)
        ride = get_object_or_404(Ride, id=id, athlete=profile)
        if ride.strava_id is not None:
            return Response({"status": "done", "strava_id": ride.strava_id})
        if ride.source == RideSource.STRAVA:
            return Response(
                {"error": _("Diese Fahrt kommt von Strava."), "code": "strava_ride"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if ride.source == RideSource.WAHOO:
            # Wahoo Data nicht an Dritte (`partner_policy.py`).
            return Response(
                {
                    "error": _(
                        "Diese Fahrt kommt von Wahoo. Zu Strava schickt sie die "
                        "Wahoo-App, wenn du dort beides verbindest."
                    ),
                    "code": "wahoo_ride",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = RideStravaUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reason = can_upload(profile)
        if reason == STRAVA_NOT_CONNECTED_CODE:
            raise StravaNotConnectedError()
        if reason:
            return Response(
                {
                    "error": _(
                        "Für den Upload fehlt die Strava-Erlaubnis „Aktivitäten "
                        "hochladen“."
                    ),
                    "code": reason,
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        upload = StravaUpload.objects.filter(ride=ride).first()
        if (
            upload is not None
            and upload.status
            in (
                StravaUploadStatus.PENDING,
                StravaUploadStatus.PROCESSING,
            )
            and upload.upload_id is not None
        ):
            # Läuft schon: nur weiter nachfragen, nicht ein zweites Mal hochladen.
            transaction.on_commit(lambda: upload_ride_to_strava.delay(ride.pk))
            return Response({"status": upload.status}, status=status.HTTP_202_ACCEPTED)
        queue_upload(ride, serializer.validated_data)
        return Response(
            {"status": StravaUploadStatus.PENDING}, status=status.HTTP_202_ACCEPTED
        )


class StravaConnectionView(APIView):
    """
    DELETE /api/strava/connection/?confirm=true — Strava trennen.

    Löscht alle von Strava bezogenen Fahrten (Stravas API Policy), behält den
    Verschleiß-Stand (`strava_disconnect.py`) und die selbst erfassten Fahrten, widerruft
    den Zugriff bei Strava und bestätigt die Löschung per Mail.
    """

    permission_classes = [IsAuthenticated]

    def delete(self, request):
        profile = profile_for(request)
        if not profile.has_strava:
            raise StravaNotConnectedError()
        if request.query_params.get("confirm") != "true":
            count = Ride.objects.filter(
                athlete=profile, source=RideSource.STRAVA
            ).count()
            return Response(
                {
                    "error": _(
                        "Trennen muss bestätigt werden (?confirm=true). Dabei "
                        "werden alle Fahrten gelöscht, die von Strava kommen."
                    ),
                    "code": "confirmation_required",
                    "strava_rides": count,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        result = disconnect_strava(profile)
        send_disconnect_confirmation(profile, result)
        return Response(
            {"deleted_rides": result.deleted_rides, "kept_rides": result.kept_rides}
        )


class ActivityImportView(APIView):
    """
    POST /api/activities/import/  multipart: file, source?, external_id?, bike?, name?,
                                  timezone?, indoor? (direct | wheel_on), bulk?,
                                  any_sport?

    Eine Fahrt aus dem Radcomputer (`source=recorder`) oder als GPX/TCX/FIT-Datei
    (`source=file`) oder aus Apple Health und Health Connect, in der Store-App zu einer
    Datei gemacht (`source=apple_health|health_connect`, dazu `device_name`). 201 mit der neuen Fahrt; 200 mit der vorhandenen, wenn diese
    `external_id` schon importiert ist; 409 `duplicate_ride`, wenn dieselbe Fahrt
    schon da ist (etwa von Strava, weil das Gerät sie selbst hochgeladen hat).
    400 `not_cycling`, wenn die Datei eine andere Sportart nennt; mit `any_sport` gilt sie
    trotzdem. `bulk` (eine von vielen, `bulk_import.py`) geht nie zu Strava.
    """

    parser_classes = [MultiPartParser]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        profile = profile_for(request)
        serializer = RideImportSerializer(
            data=request.data, context={"profile": profile}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        upload = data["file"]
        content = upload.read()
        try:
            parsed = parse_ride_file(content, upload.name or "")
        except RideFileError as exc:
            return Response(
                {"error": exc.message, "code": exc.code},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if parsed.sport == OTHER and not data["any_sport"]:
            return Response(
                {
                    "error": _("Laut Datei war das keine Radfahrt."),
                    "code": "not_cycling",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if data["bulk"]:
            data["upload_to_strava"] = False
        try:
            result = ingest_file(
                profile,
                parsed,
                content=content,
                filename=upload.name or "",
                source=data["source"],
                external_id=data.get("external_id"),
                bike=data.get("bike"),
                name=data.get("name", ""),
                client_zone=data.get("timezone") or None,
                aero_positions=data.get("aero_positions"),
                indoor=data.get("indoor"),
                bulk=data["bulk"],
                device_name=data.get("device_name", ""),
            )
        except DuplicateRide as exc:
            return Response(
                {
                    "error": _("Diese Fahrt ist schon da."),
                    "code": "duplicate_ride",
                    "ride_id": exc.ride.pk,
                },
                status=status.HTTP_409_CONFLICT,
            )
        return _ride_created_response(result, profile, data)


class ActivityImportCheckView(APIView):
    """
    POST /api/activities/import/check/
    {rides: [{external_id, start, distance_m?, elapsed_s?}, ...]}

    Vor dem Mitbringen vieler Fahrten: welche davon sind schon da? Antwort
    `{known: [external_id, ...]}`. So nennt die App die richtige Zahl, bevor sie etwas
    hochlädt, und nach einem Abbruch geht es dort weiter, wo es aufhörte.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ImportCheckSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        known = already_here(profile_for(request), serializer.validated_data["rides"])
        return Response({"known": [str(external_id) for external_id in known]})


class ActivityManualView(APIView):
    """POST /api/activities/manual/ — eine Fahrt ohne Datei (Pendeln, vergessene Aufzeichnung)."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        profile = profile_for(request)
        serializer = ManualRideSerializer(
            data=request.data, context={"profile": profile}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        result = ingest_manual(
            profile,
            name=data.get("name", ""),
            start_local=data["start_date"],
            elapsed_s=data["elapsed_time"],
            distance_m=data["distance_km"] * 1000,
            bike=data.get("bike"),
            external_id=data.get("external_id"),
            client_zone=data.get("timezone") or None,
        )
        return _ride_created_response(result, profile, data)


class ActivityDetailView(APIView):
    """
    GET    /api/activities/<id>/
    PATCH  /api/activities/<id>/  {name?, bike?, indoor?} — Radwechsel und Rolle rechnen
           die betroffenen Räder neu.
    DELETE /api/activities/<id>/  — nur Fahrten, die nicht von Strava stammen.
    """

    permission_classes = [IsAuthenticated]

    def patch(self, request, id):
        profile = profile_for(request)
        ride = get_object_or_404(Ride, id=id, athlete=profile)
        serializer = RideUpdateSerializer(
            data=request.data, context={"profile": profile}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        fields = []
        previous_name = ride.name
        if "name" in data:
            ride.name = data["name"]
            fields.append("name")
        previous_bike = ride.bike_id
        if "bike" in data:
            ride.bike = data["bike"]
            fields.append("bike")
        if "aero_positions" in data:
            ride.aero_positions = data["aero_positions"]
            fields.append("aero_positions")
        # Die KI-Texte nennen Fahrt- und Radnamen bzw. die Teile des Rads.
        indoor_changed = data.get("indoor", ride.indoor) != ride.indoor
        if (
            ride.bike_id != previous_bike
            or ride.name != previous_name
            or indoor_changed
        ):
            ride.wear_impact_summary = ""
            ride.wear_impact_generated_at = None
            fields += ["wear_impact_summary", "wear_impact_generated_at"]
            ride.ai_summary = ""
            ride.ai_summary_generated_at = None
            fields += ["ai_summary", "ai_summary_generated_at"]
        ride.save(update_fields=fields)
        if indoor_changed:
            set_indoor(ride, profile, data["indoor"])

        # Die km der Teile zählen live; gespeichert ist nur der Wetter-Verschleiß.
        if "bike" in data or indoor_changed:
            for bike_id in {previous_bike, ride.bike_id} - {None}:
                recompute_weather_wear_for_bike.delay(bike_id)
        # Was der Client schickt, geht mit, auch wenn es hier schon so stand: nach einem
        # Fehlschlag bei Strava ist derselbe Request der erneute Versuch.
        strava_update = push_ride_edit(ride, data.keys() & {"name", "bike", "indoor"})
        return Response(
            {
                "id": ride.pk,
                "name": ride.name,
                "bike": ride.bike_id,
                "indoor": ride.indoor,
                "aero_positions": ride.aero_positions,
                "strava_update": strava_update,
            }
        )

    def delete(self, request, id):
        profile = profile_for(request)
        ride = get_object_or_404(Ride, id=id, athlete=profile)
        if ride.source == RideSource.STRAVA:
            return Response(
                {
                    "error": _(
                        "Diese Fahrt kommt von Strava. Lösche sie dort, sonst "
                        "käme sie beim nächsten Abgleich zurück."
                    ),
                    "code": "strava_ride",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        bike_id = ride.bike_id
        still_on_strava = ride.strava_id is not None
        if ride.source == RideSource.WAHOO:
            remember_deleted(profile, ride.external_id)
        ride.delete()
        if bike_id:
            recompute_weather_wear_for_bike.delay(bike_id)
        return Response({"deleted": True, "still_on_strava": still_on_strava})

    def get(self, request, id):
        ride = get_object_or_404(Ride, id=id, athlete__user=request.user)
        geo_json = json.loads(serialize("geojson", [ride], geometry_field="track"))

        # Windabschnitte werden nicht persistiert (200 Abschnitte x Koordinaten wuerden
        # weather_data aufblaehen), sondern hier aus dem gespeicherten GPS-Stream plus
        # den Stundenwerten rekonstruiert — dieselbe Funktion wie beim Import, daher
        # per Konstruktion konsistent mit weather_data["avg_headwind"].
        hourly = hourly_from_weather_data(ride.weather_data)
        segments, wind_source = compute_ride_wind(ride, hourly)

        return Response(
            {
                "name": ride.name,
                "distance_km": (
                    round(ride.distance / 1000, 1) if ride.distance else None
                ),
                "elapsed_time": ride.elapsed_time,
                "moving_time": ride.moving_time,
                # Auf der Rolle ist die Höhe aus einer virtuellen Strecke oder Rauschen.
                "ascent_m": None if ride.indoor else ride.ascent_m,
                "avg_watts": ride.avg_watts,
                "start_date": ride.start_date,
                "bike_name": ride.bike.name if ride.bike else None,
                "bike": ride.bike_id,
                "source": ride.source,
                "device_name": ride.device_name,
                "indoor": ride.indoor,
                "strava_id": ride.strava_id,
                "strava_upload": _upload_state(ride),
                "geo_json_full": geo_json,
                "weather_timeline": ride.weather_data or {},
                "ride_precipitation": ride_precipitation(
                    ride.weather_data, ride.start_date, ride.elapsed_time
                ),
                "wind_segments": segments_to_geojson(segments, wind_source),
            }
        )


class ActivityAeroView(APIView):
    """
    GET /api/activities/<id>/aero/?refresh=true — Aerodynamik dieser Fahrt
    (`api/aero.py`): Vergleich der Sitzpositionen, absoluter CdA, wenn die Fahrt mehrere
    Richtungen hat, erkannte Positionswechsel bei Fahrten ohne Marken. Zwischengespeichert
    an der Fahrt, solange Masse, Marken und Wetter gleich bleiben. Nichts davon geht an
    Dritte, deshalb ohne Einwilligung.
    """

    permission_classes = [IsAuthenticated, HasPro]

    def get(self, request, id):
        profile = profile_for(request)
        ride = get_object_or_404(
            Ride.objects.select_related("bike", "streams"), id=id, athlete=profile
        )
        refresh = request.query_params.get("refresh") == "true"
        return Response(localized(ride_aero(ride, profile, refresh=refresh)))


class RideWindowView(APIView):
    """
    GET /api/ride-window/ — „Heute fahren?": das beste Zeitfenster für heute (oder morgen,
    wenn heute nichts mehr geht) mit den Stunden des Tages, für die Startseite.

    Ein Ausfall von Open-Meteo ist kein Fehler: `status` sagt, warum `outlook` leer ist.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        found = ride_window(profile_for(request))
        return Response(
            {
                "status": found.status,
                "outlook": found.outlook.as_dict() if found.outlook else None,
            }
        )


class ActivityAeroHistoryView(APIView):
    """
    GET /api/activities/aero-history/?bike=<id>&limit=15 — die Grundposition über die
    letzten Fahrten mit Leistung, neueste zuerst. Zeigt, ob eine neue Sitzposition, ein
    neuer Helm oder ein anderes Rad etwas bringt. Nur Fahrten mit absolutem CdA (mehrere
    Richtungen) und mit Vergleichen; die übrigen fehlen still.
    """

    permission_classes = [IsAuthenticated, HasPro]

    def get(self, request):
        profile = profile_for(request)
        try:
            limit = max(1, min(30, int(request.query_params.get("limit", 15))))
        except ValueError:
            limit = 15
        rides = (
            Ride.objects.select_related("bike", "streams")
            .filter(athlete=profile, streams__watts__isnull=False, indoor="")
            .order_by("-start_date")
        )
        bike_id = request.query_params.get("bike")
        if bike_id:
            rides = rides.filter(bike_id=bike_id)
        entries = []
        for ride in rides[: limit * 2]:
            result = localized(ride_aero(ride, profile))
            if result.get("status") != "ok":
                continue
            entries.append(
                {
                    "id": ride.pk,
                    "name": ride.name,
                    "start_date": ride.start_date,
                    "bike": ride.bike_id,
                    "cda": result.get("cda"),
                    "cda_range": result.get("cda_range"),
                    "base": result.get("base"),
                    "positions": [
                        {
                            "key": p["key"],
                            "name": p["name"],
                            "pct": (p.get("comparison") or {}).get("pct"),
                        }
                        for p in result.get("positions", [])
                        if not p["is_base"]
                    ],
                }
            )
            if len(entries) >= limit:
                break
        return Response({"rides": entries})


class ActivitySummaryView(APIView):
    """
    GET /api/activities/{id}/summary/?refresh=true

    Liefert eine gecachte, KI-generierte Zusammenfassung der Fahrt (Distanz,
    Dauer, Wetter, Gegenwind). Regeneriert nur wenn noch keine existiert oder
    ?refresh=true übergeben wurde — anders als beim Wetter-Verschleiß einer
    Komponente ändern sich die zugrunde liegenden Ride-Zahlen nach dem Import
    nicht mehr, es gibt daher keine separate Staleness-Prüfung. Die KI
    berechnet dabei nichts selbst — sie fasst nur bereits vorhandene Zahlen
    in Worten zusammen.
    """

    permission_classes = [IsAuthenticated, HasPro]

    @in_own_units
    def get(self, request, id):
        ride = get_object_or_404(Ride, id=id, athlete__user=request.user)

        if ride.distance is None and ride.elapsed_time is None:
            return Response(
                {
                    "error": _("Keine Fahrtdaten für eine Zusammenfassung vorhanden."),
                    "code": "no_data",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        if ride_from_partner(ride):
            return no_ai_response()

        force_refresh = request.query_params.get("refresh") == "true"
        if (
            ride.ai_summary
            and ride.ai_summary_for == written_for()
            and not force_refresh
        ):
            return Response(
                {
                    "summary": ride.ai_summary,
                    "generated_at": ride.ai_summary_generated_at,
                    "cached": True,
                }
            )

        if not has_ai_consent(ride.athlete):
            return ai_consent_required_response()

        system_prompt, user_prompt = build_ride_summary_prompt(ride)
        summary = get_ai_provider().generate_text(system_prompt, user_prompt)

        if summary is None:
            return Response(
                {
                    "error": _(
                        "KI-Zusammenfassung aktuell nicht verfügbar. Bitte später erneut versuchen."
                    ),
                    "code": "ai_unavailable",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        ride.ai_summary = summary
        ride.ai_summary_for = written_for()
        ride.ai_summary_generated_at = timezone.now()
        ride.save(
            update_fields=["ai_summary", "ai_summary_for", "ai_summary_generated_at"]
        )

        return Response(
            {
                "summary": summary,
                "generated_at": ride.ai_summary_generated_at,
                "cached": False,
            }
        )


class ActivityAfterRideView(APIView):
    """
    GET /api/activities/{id}/after-ride/

    Der Satz nach dem Speichern: welches Teil das Wetter am meisten gekostet hat und was am
    Rad jetzt ansteht (`after_ride()`). Gehört zur Ampel und ist deshalb frei; die Rechnung
    je Teil (`wear-impact/`) bleibt Pro.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, id):
        ride = get_object_or_404(
            Ride.objects.select_related("bike"), id=id, athlete__user=request.user
        )
        return Response(after_ride(ride))


class ActivityPictureView(APIView):
    """
    GET /api/activities/{id}/picture/

    Höhenprofil, Form der Strecke und Uhrzeit für das Bild der Fahrt (`ride_picture()`).
    Nur der eigenen Fahrt und nur für den Besitzer; das Bild entsteht im Browser.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, id):
        ride = get_object_or_404(
            Ride.objects.select_related("bike", "streams"),
            id=id,
            athlete__user=request.user,
        )
        if ride.source == RideSource.STRAVA:
            return strava_sharing_response()
        return Response(ride_picture(ride))


class ActivityWearImpactView(APIView):
    """
    GET /api/activities/{id}/wear-impact/?refresh=true|numbers_only=true

    Was diese eine Fahrt die Komponenten gekostet hat: je Kategorie der wetterbedingte
    Aufschlag (+X %) und je Komponente der Anteil an ihrer empfohlenen Lebensdauer.

    Die Zahlen kommen immer frisch aus `ride_wear_breakdown()` — nur der erklärende
    KI-Text ist gecacht (`Ride.wear_impact_summary`) und wird neu generiert, wenn sich
    die beteiligten Komponenten seither geändert haben (etwa weil ein Einbaudatum
    nachträglich korrigiert wurde) oder ?refresh=true übergeben wurde. Bleibt die KI
    aus, liefert der Endpoint trotzdem die berechneten Zahlen — nur ohne Erzähltext.

    Mit ?numbers_only=true wird nie eine KI gefragt: Zahlen und höchstens ein noch
    gültiger gespeicherter Text. Die Fahrt-Seite lädt damit von selbst.
    """

    permission_classes = [IsAuthenticated, HasPro]

    @in_own_units
    def get(self, request, id):
        ride = get_object_or_404(Ride, id=id, athlete__user=request.user)

        breakdown = ride_wear_breakdown(ride)
        if not breakdown["component_count"]:
            return Response(
                {
                    "error": _("Für diese Fahrt sind keine Komponenten hinterlegt."),
                    "code": "no_data",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # Dieselben Abschnitte wie im Detail-Request (gleiche Funktion, gleiche
        # Eingaben), damit der Index zu `wind_segments` passt.
        segments, _source = compute_ride_wind(
            ride, hourly_from_weather_data(ride.weather_data)
        )
        attach_segment_wear(breakdown, segments)

        # Die Zahlen rechnet die App selbst, nur der Erzähltext ginge an eine KI.
        if ride_from_partner(ride):
            return Response(
                {
                    "breakdown": breakdown,
                    "summary": "",
                    "generated_at": None,
                    "cached": False,
                    "strava_data": True,
                }
            )

        force_refresh = request.query_params.get("refresh") == "true"
        needs_generation = force_refresh or ride_wear_impact_is_stale(ride)

        if not needs_generation:
            return Response(
                {
                    "breakdown": breakdown,
                    "summary": ride.wear_impact_summary,
                    "generated_at": ride.wear_impact_generated_at,
                    "cached": True,
                }
            )

        if request.query_params.get("numbers_only") == "true":
            return Response(
                {
                    "breakdown": breakdown,
                    "summary": "",
                    "generated_at": None,
                    "cached": False,
                }
            )

        # Die Zahlen stehen für sich: ohne Einwilligung fehlt nur der Erzähltext.
        if not has_ai_consent(ride.athlete):
            return Response(
                {
                    "breakdown": breakdown,
                    "summary": "",
                    "generated_at": None,
                    "cached": False,
                    "ai_consent_required": True,
                }
            )

        system_prompt, user_prompt = build_ride_wear_impact_prompt(ride, breakdown)
        summary = generate_reviewed_text(system_prompt, user_prompt)

        if summary is None:
            # Anders als bei den reinen Erklär-Endpoints ist der Text hier nur die
            # Zugabe — die Zahlen stehen für sich, also kein 503.
            return Response(
                {
                    "breakdown": breakdown,
                    "summary": "",
                    "generated_at": None,
                    "cached": False,
                    "ai_unavailable": True,
                }
            )

        ride.wear_impact_summary = summary
        ride.wear_impact_for = written_for()
        ride.wear_impact_generated_at = timezone.now()
        ride.save(
            update_fields=[
                "wear_impact_summary",
                "wear_impact_for",
                "wear_impact_generated_at",
            ]
        )

        return Response(
            {
                "breakdown": breakdown,
                "summary": summary,
                "generated_at": ride.wear_impact_generated_at,
                "cached": False,
            }
        )
