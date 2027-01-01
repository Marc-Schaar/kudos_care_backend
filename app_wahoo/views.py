import logging

from django.conf import settings
from django.http import Http404
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from app_auth.profiles import profile_for

from . import client, connect
from .history import start_history
from .models import WahooConnection
from .serializers import WahooBikeSerializer, WahooConnectSerializer, wahoo_state
from .tasks import import_wahoo_workout

logger = logging.getLogger("my_app_debug")


def _error(message: str, code: str, http_status: int) -> Response:
    return Response({"error": message, "code": code}, status=http_status)


def _not_connected() -> Response:
    return _error(
        _("Wahoo ist nicht verbunden."),
        "wahoo_not_connected",
        status.HTTP_409_CONFLICT,
    )


class WahooView(APIView):
    """
    GET    /api/wahoo/ — Stand der Verbindung, auch ohne sie
    PATCH  /api/wahoo/ {bike} — auf welchem Rad neue und alte Fahrten landen
    DELETE /api/wahoo/?rides=keep|delete — trennen; die Angabe ist Pflicht
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = profile_for(request)
        return Response(wahoo_state(profile, connect.connection_of(profile)))

    def patch(self, request):
        profile = profile_for(request)
        connection = connect.connection_of(profile)
        if connection is None:
            return _not_connected()
        serializer = WahooBikeSerializer(data=request.data, profile=profile)
        serializer.is_valid(raise_exception=True)
        connection.bike = serializer.validated_data["bike"]
        connection.save(update_fields=["bike"])
        return Response(wahoo_state(profile, connection))

    def delete(self, request):
        profile = profile_for(request)
        choice = request.query_params.get("rides")
        if choice not in ("keep", "delete"):
            return _error(
                _("Sag dazu, ob die Fahrten von Wahoo bleiben sollen."),
                "confirmation_required",
                status.HTTP_400_BAD_REQUEST,
            )
        removed = connect.disconnect(profile, delete_rides=choice == "delete")
        return Response({**wahoo_state(profile, None), "deleted_rides": removed})


class WahooAuthorizeView(APIView):
    """POST /api/wahoo/authorize/ — die Adresse, unter der Wahoo um Erlaubnis fragt."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        profile_for(request)
        if not client.configured():
            raise Http404
        return Response({"url": connect.begin(request.session)})


class WahooConnectView(APIView):
    """POST /api/wahoo/connect/ {code, state} — zurück von Wahoo."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        profile = profile_for(request)
        if not client.configured():
            raise Http404
        serializer = WahooConnectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            connection = connect.finish(
                request.session,
                profile,
                code=serializer.validated_data["code"],
                state=serializer.validated_data.get("state", ""),
            )
        except connect.WrongState:
            return _error(
                _("Das Verbinden hat hier nicht begonnen. Fang bitte noch einmal an."),
                "wahoo_wrong_state",
                status.HTTP_400_BAD_REQUEST,
            )
        except connect.AccountInUse:
            return _error(
                _("Dieses Wahoo-Konto gehört schon zu einem anderen Kudos-Care-Konto."),
                "wahoo_account_in_use",
                status.HTTP_409_CONFLICT,
            )
        except connect.OtherAccountConnected:
            return _error(
                _(
                    "Du bist schon mit einem anderen Wahoo-Konto verbunden. Trenne es "
                    "zuerst."
                ),
                "wahoo_already_connected",
                status.HTTP_409_CONFLICT,
            )
        except client.WahooError as exc:
            logger.warning("Wahoo verbinden, Profil %s: %s", profile.pk, exc)
            return _error(
                _("Die Verbindung mit Wahoo hat nicht geklappt."),
                "wahoo_unreachable",
                status.HTTP_502_BAD_GATEWAY,
            )
        return Response(wahoo_state(profile, connection))


class WahooHistoryView(APIView):
    """POST /api/wahoo/history/ — alte Fahrten holen (`history.py`)."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        profile = profile_for(request)
        connection = connect.connection_of(profile)
        if connection is None or connection.needs_reconnect:
            return _not_connected()
        start_history(connection)
        connection.refresh_from_db()
        return Response(
            wahoo_state(profile, connection), status=status.HTTP_202_ACCEPTED
        )


class WahooWebhookView(APIView):
    """
    POST /api/wahoo/webhook/ — Wahoo meldet ein Training.

    Die Meldung ist nicht signiert, sie trägt nur das Token, das im Entwicklerportal
    hinterlegt ist. Daraus zählen deshalb allein die Ids (`tasks.import_wahoo_workout`).
    Alles andere als 200 wiederholt Wahoo drei Tage lang, also auch 200 für Nutzer, die es
    hier nicht gibt.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]

    def post(self, request):
        if not client.configured():
            raise Http404
        data = request.data if isinstance(request.data, dict) else {}
        if not constant_time_compare(
            str(data.get("webhook_token") or ""), settings.WAHOO_WEBHOOK_TOKEN
        ):
            return Response(status=status.HTTP_403_FORBIDDEN)
        user_id = _whole(data, "user", "id")
        workout_id = _whole(data, "workout_summary", "workout", "id")
        if data.get("event_type") == "workout_summary" and user_id and workout_id:
            connection = WahooConnection.objects.filter(wahoo_user_id=user_id).first()
            if connection is not None:
                import_wahoo_workout.delay(connection.pk, workout_id)
        return Response(status=status.HTTP_200_OK)


def _whole(data: object, *path: str) -> int | None:
    """Eine ganze Zahl tief in einer Antwort, oder `None`, wenn dort etwas anderes steht."""
    for key in path:
        data = data.get(key) if isinstance(data, dict) else None
    return data if isinstance(data, int) and not isinstance(data, bool) else None
