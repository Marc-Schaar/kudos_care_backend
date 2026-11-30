import json
import logging

from celery.result import AsyncResult
from django.core.serializers import serialize
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from app_auth.consent import ai_consent_required_response, has_ai_consent
from app_auth.mixins import CsrfExemptSessionAuthentication
from app_auth.models import StravaConnection
from app_auth.profiles import profile_for, strava_connection_for
from app_maintenance.api.ai_providers import generate_reviewed_text, get_ai_provider
from app_maintenance.api.services import (
    attach_segment_wear,
    build_ride_wear_impact_prompt,
    ride_wear_breakdown,
    ride_wear_impact_is_stale,
)
from app_maintenance.api.tasks import recompute_weather_wear_for_bike

from ..models import Ride, RideSource
from .ingest import DuplicateRide, IngestResult, ingest_file, ingest_manual
from .ride_files import RideFileError, parse_ride_file
from .ride_rain import ride_precipitation
from .serializers import (
    ManualRideSerializer,
    RideImportSerializer,
    RideSerializer,
    RideUpdateSerializer,
    StravaSyncStatusSerializer,
)
from .services import build_ride_summary_prompt
from .tasks import run_strava_sync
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
            sync_error="Manuell abgebrochen",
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
        rides = Ride.objects.filter(athlete__user=request.user).defer(
            "source_file", "ai_summary", "wear_impact_summary"
        )
        serializer = RideSerializer(rides, many=True)
        return Response(serializer.data)


def _ride_created_response(result: IngestResult) -> Response:
    ride = result.ride
    return Response(
        {
            "id": ride.pk,
            "created": result.created,
            "name": ride.name,
            "source": ride.source,
            "strava_id": ride.strava_id,
        },
        status=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK,
    )


class ActivityImportView(APIView):
    """
    POST /api/activities/import/  multipart: file, source?, external_id?, bike?, name?,
                                  timezone?

    Eine Fahrt aus dem Radcomputer (`source=recorder`) oder als GPX/TCX/FIT-Datei
    (`source=file`). 201 mit der neuen Fahrt; 200 mit der vorhandenen, wenn diese
    `external_id` schon importiert ist; 409 `duplicate_ride`, wenn dieselbe Fahrt
    schon da ist (etwa von Strava, weil das Gerät sie selbst hochgeladen hat).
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
            )
        except DuplicateRide as exc:
            return Response(
                {
                    "error": "Diese Fahrt ist schon da.",
                    "code": "duplicate_ride",
                    "ride_id": exc.ride.pk,
                },
                status=status.HTTP_409_CONFLICT,
            )
        return _ride_created_response(result)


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
        return _ride_created_response(result)


class ActivityDetailView(APIView):
    """
    GET    /api/activities/<id>/
    PATCH  /api/activities/<id>/  {name?, bike?} — ein Radwechsel rechnet beide Räder neu.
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
        if "name" in data:
            ride.name = data["name"]
            fields.append("name")
        previous_bike = ride.bike_id
        if "bike" in data:
            ride.bike = data["bike"]
            fields.append("bike")
        ride.save(update_fields=fields)

        # Die km der Teile zählen live; gespeichert ist nur der Wetter-Verschleiß.
        if "bike" in data:
            for bike_id in {previous_bike, ride.bike_id} - {None}:
                recompute_weather_wear_for_bike.delay(bike_id)
        return Response({"id": ride.pk, "name": ride.name, "bike": ride.bike_id})

    def delete(self, request, id):
        profile = profile_for(request)
        ride = get_object_or_404(Ride, id=id, athlete=profile)
        if ride.source == RideSource.STRAVA:
            return Response(
                {
                    "error": "Diese Fahrt kommt von Strava. Lösche sie dort, sonst "
                    "käme sie beim nächsten Abgleich zurück.",
                    "code": "strava_ride",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        bike_id = ride.bike_id
        still_on_strava = ride.strava_id is not None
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
                "start_date": ride.start_date,
                "bike_name": ride.bike.name if ride.bike else None,
                "bike": ride.bike_id,
                "source": ride.source,
                "strava_id": ride.strava_id,
                "geo_json_full": geo_json,
                "weather_timeline": ride.weather_data or {},
                "ride_precipitation": ride_precipitation(
                    ride.weather_data, ride.start_date, ride.elapsed_time
                ),
                "wind_segments": segments_to_geojson(segments, wind_source),
            }
        )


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

    permission_classes = [IsAuthenticated]

    def get(self, request, id):
        ride = get_object_or_404(Ride, id=id, athlete__user=request.user)

        if ride.distance is None and ride.elapsed_time is None:
            return Response(
                {
                    "error": "Keine Fahrtdaten für eine Zusammenfassung vorhanden.",
                    "code": "no_data",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        force_refresh = request.query_params.get("refresh") == "true"
        if ride.ai_summary and not force_refresh:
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
                    "error": "KI-Zusammenfassung aktuell nicht verfügbar. Bitte später erneut versuchen.",
                    "code": "ai_unavailable",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        ride.ai_summary = summary
        ride.ai_summary_generated_at = timezone.now()
        ride.save(update_fields=["ai_summary", "ai_summary_generated_at"])

        return Response(
            {
                "summary": summary,
                "generated_at": ride.ai_summary_generated_at,
                "cached": False,
            }
        )


class ActivityWearImpactView(APIView):
    """
    GET /api/activities/{id}/wear-impact/?refresh=true

    Was diese eine Fahrt die Komponenten gekostet hat: je Kategorie der wetterbedingte
    Aufschlag (+X %) und je Komponente der Anteil an ihrer empfohlenen Lebensdauer.

    Die Zahlen kommen immer frisch aus `ride_wear_breakdown()` — nur der erklärende
    KI-Text ist gecacht (`Ride.wear_impact_summary`) und wird neu generiert, wenn sich
    die beteiligten Komponenten seither geändert haben (etwa weil ein Einbaudatum
    nachträglich korrigiert wurde) oder ?refresh=true übergeben wurde. Bleibt die KI
    aus, liefert der Endpoint trotzdem die berechneten Zahlen — nur ohne Erzähltext.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, id):
        ride = get_object_or_404(Ride, id=id, athlete__user=request.user)

        breakdown = ride_wear_breakdown(ride)
        if not breakdown["component_count"]:
            return Response(
                {
                    "error": "Für diese Fahrt sind keine Komponenten hinterlegt.",
                    "code": "no_data",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # Dieselben Abschnitte wie im Detail-Request (gleiche Funktion, gleiche
        # Eingaben), damit der Index zu `wind_segments` passt.
        segments, _ = compute_ride_wind(
            ride, hourly_from_weather_data(ride.weather_data)
        )
        attach_segment_wear(breakdown, segments)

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
        ride.wear_impact_generated_at = timezone.now()
        ride.save(update_fields=["wear_impact_summary", "wear_impact_generated_at"])

        return Response(
            {
                "breakdown": breakdown,
                "summary": summary,
                "generated_at": ride.wear_impact_generated_at,
                "cached": False,
            }
        )
