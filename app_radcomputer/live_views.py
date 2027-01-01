"""
Endpoints zum geteilten Standort: für den Radcomputer (mit Konto) und für die Zuschauer
(nur mit dem Link). Die Regeln stehen in `live.py`.
"""

from django.http import Http404
from django.utils.translation import gettext as _
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from app_auth.profiles import profile_for
from app_maintenance.models import Bike

from .live import ShareGone, is_over, open_share, record, watch
from .models import LiveShare


class LatLonField(serializers.ListField):
    """[Breite, Länge]"""

    child = serializers.FloatField(min_value=-180, max_value=180)

    def __init__(self, **kwargs) -> None:
        super().__init__(min_length=2, max_length=2, **kwargs)

    def to_internal_value(self, data) -> list[float]:
        lat, lon = super().to_internal_value(data)
        if not -90 <= lat <= 90:
            raise serializers.ValidationError("lat")
        return [lat, lon]


class ShareSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=40)
    every_ride = serializers.BooleanField(default=False)


class PositionSerializer(serializers.Serializer):
    """Eine Nachricht vom Lenker, alle paar Sekunden."""

    ride_id = serializers.UUIDField()
    state = serializers.ChoiceField(
        choices=["riding", "paused", "finished", "discarded"]
    )
    started_at = serializers.DateTimeField()
    paused_since = serializers.DateTimeField(required=False, allow_null=True)
    ended_at = serializers.DateTimeField(required=False, allow_null=True)
    distance_m = serializers.IntegerField(min_value=0, max_value=5_000_000, default=0)
    moving_s = serializers.IntegerField(min_value=0, max_value=1_000_000, default=0)
    bike_id = serializers.IntegerField(required=False, allow_null=True)

    near_start = serializers.BooleanField(default=False)
    here = LatLonField(required=False, allow_null=True)
    heading = serializers.FloatField(
        min_value=0, max_value=360, required=False, allow_null=True
    )
    fix_at = serializers.DateTimeField(required=False, allow_null=True)

    # Ab welchem Punkt der Spur diese Nachricht erzählt.
    from_index = serializers.IntegerField(min_value=0, default=0)
    points = serializers.ListField(child=LatLonField(), max_length=1000, default=list)

    # Die geplante Strecke kommt nur mit, wenn die Antwort davor eine andere nannte.
    route_id = serializers.CharField(max_length=40, default="", allow_blank=True)
    route = serializers.ListField(child=LatLonField(), max_length=1500, required=False)
    remaining_m = serializers.IntegerField(
        min_value=0, max_value=5_000_000, required=False, allow_null=True
    )
    eta = serializers.DateTimeField(required=False, allow_null=True)


def _share_payload(share: LiveShare | None) -> dict:
    if share is None or is_over(share):
        return {"share": None}
    return {
        "share": {
            "token": share.token,
            "name": share.name,
            "every_ride": share.every_ride,
            "watched_at": share.watched_at,
        }
    }


class LiveShareView(APIView):
    """
    GET    /api/radcomputer/live/ → der eigene Link, sonst `share: null`
    PUT    {name, every_ride} → teilen oder ändern
    DELETE → beenden, der Link zeigt ab sofort nichts mehr
    """

    permission_classes = [IsAuthenticated]

    def get(self, request) -> Response:
        share = LiveShare.objects.filter(profile=profile_for(request)).first()
        return Response(_share_payload(share))

    def put(self, request) -> Response:
        serializer = ShareSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        share = open_share(profile_for(request), **serializer.validated_data)
        return Response(_share_payload(share))

    def delete(self, request) -> Response:
        LiveShare.objects.filter(profile=profile_for(request)).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class LivePositionView(APIView):
    """
    POST /api/radcomputer/live/position/ → {have, route_id, watched_at}

    410 `live_share_gone`, wenn nicht mehr geteilt wird: der Radcomputer hört dann auf.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "live_position"

    def post(self, request) -> Response:
        serializer = PositionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile = profile_for(request)
        data = dict(serializer.validated_data)
        bike_id = data.pop("bike_id", None)
        data["bike"] = (
            Bike.objects.filter(pk=bike_id, athlete=profile).first()
            if bike_id
            else None
        )
        try:
            share, have, route_id = record(profile, data)
        except ShareGone:
            return Response(
                {
                    "error": _("Dein Standort wird nicht mehr geteilt."),
                    "code": "live_share_gone",
                },
                status=status.HTTP_410_GONE,
            )
        return Response(
            {"have": have, "route_id": route_id, "watched_at": share.watched_at}
        )


class WatchLiveView(APIView):
    """
    GET /api/live/{token}/?ride=&since=&route= → die Fahrt, ohne Konto

    Die drei Parameter sagen, was die Seite schon hat. Ein beendeter oder falscher Link
    antwortet gleich (404): ob es ihn je gab, geht niemanden etwas an.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "live_watch"

    def get(self, request, token: str) -> Response:
        share = LiveShare.objects.select_related("bike").filter(token=token).first()
        if share is None:
            raise Http404
        since = request.query_params.get("since", "")
        return Response(
            watch(
                share,
                int(since) if since.isdecimal() else 0,
                request.query_params.get("ride", ""),
                request.query_params.get("route", ""),
            ),
            headers={"X-Robots-Tag": "noindex", "Cache-Control": "no-store"},
        )
