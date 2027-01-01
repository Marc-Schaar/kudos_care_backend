"""
Endpoints zum Rad-Pass: die Seite des Verkäufers (mit Konto) und die öffentliche.
Inhalt in `bike_pass.py`, Übergabe in `handover.py`.
"""

from django.core.cache import cache
from django.shortcuts import get_object_or_404
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from app_auth.profiles import profile_for

from ..models import AssemblyStatus, Bike, BikePass, Component, ComponentStatus
from .bike_pass import pass_sheet
from .handover import (
    HandoverError,
    claim,
    close_handover,
    handover_secret,
    open_handover,
    publish,
    withdraw,
)
from .usage import ride_clock_now

#: Die öffentliche Seite rechnet über alle Fahrten. Hinter einer Anzeige öffnen sie viele
#: kurz nacheinander; ob der Link noch gilt, wird trotzdem jedes Mal gefragt.
SHEET_CACHE_SECONDS = 300


class BikePassSettingsSerializer(serializers.Serializer):
    """Was der Verkäufer selbst angibt."""

    title = serializers.CharField(max_length=80, required=False, allow_blank=True)
    declared_km = serializers.IntegerField(
        min_value=0, max_value=500_000, required=False, allow_null=True
    )
    with_cellar = serializers.BooleanField(required=False)
    frame_number = serializers.CharField(
        max_length=40, required=False, allow_blank=True
    )


class ClaimSerializer(serializers.Serializer):
    secret = serializers.CharField(max_length=64)


def _has_cellar(bike: Bike) -> bool:
    return (
        bike.assemblies.filter(status=AssemblyStatus.PARKED).exists()
        or Component.objects.filter(
            slot__bike=bike, status=ComponentStatus.SPARE
        ).exists()
    )


class BikePassMixin:
    permission_classes = [IsAuthenticated]

    def get_pass(self, request, bike_id: int) -> BikePass:
        bike = get_object_or_404(Bike, pk=bike_id, athlete=profile_for(request))
        # Bis der Verkäufer etwas angibt oder veröffentlicht, gibt es keine Zeile.
        return BikePass.objects.filter(bike=bike).first() or BikePass(bike=bike)

    def respond(self, bike_pass: BikePass) -> Response:
        bike = bike_pass.bike
        secret = handover_secret(bike_pass)
        return Response(
            {
                "title": bike_pass.shown_title,
                "declared_km": bike_pass.declared_km,
                "frame_number": bike.frame_number,
                "with_cellar": bike_pass.with_cellar,
                "has_cellar": _has_cellar(bike),
                "token": bike_pass.token,
                "published_at": bike_pass.published_at,
                "handover": (
                    {"secret": secret, "until": bike_pass.handover_until}
                    if secret
                    else None
                ),
                "handed_over_at": bike_pass.handed_over_at,
                # Genau das, was der Käufer sieht, nur ohne Cache.
                "sheet": pass_sheet(bike, bike_pass),
            }
        )


class BikePassView(BikePassMixin, APIView):
    """
    GET   /api/maintenance/bikes/{bike_id}/pass/ → Angaben, Link und Vorschau
    PATCH → Titel, Kilometerstand, Rahmennummer, „Keller gehört dazu"
    """

    def get(self, request, bike_id: int) -> Response:
        return self.respond(self.get_pass(request, bike_id))

    def patch(self, request, bike_id: int) -> Response:
        bike_pass = self.get_pass(request, bike_id)
        serializer = BikePassSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        # Der Pass hat keinen eigenen Namen: hier umbenannt heißt überall umbenannt.
        if title := data.pop("title", "").strip():
            bike_pass.bike.name = title
            bike_pass.bike.save(update_fields=["name", "updated_at"])
        if "frame_number" in data:
            bike_pass.bike.frame_number = "".join(data.pop("frame_number").split())
            bike_pass.bike.save(update_fields=["frame_number", "updated_at"])
        if "declared_km" in data and data["declared_km"] != bike_pass.declared_km:
            known = data["declared_km"] is not None
            bike_pass.declared_at = ride_clock_now().date() if known else None
        for name, value in data.items():
            setattr(bike_pass, name, value)
        bike_pass.save()
        return self.respond(bike_pass)


def _title_missing() -> Response:
    return Response(
        {
            "error": _("Trag zuerst Marke und Modell ein."),
            "code": "title_required",
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


class BikePassLinkView(BikePassMixin, APIView):
    """
    POST   /api/maintenance/bikes/{bike_id}/pass/link/ → Pass mit Link veröffentlichen
    DELETE → Link zurückziehen, auch eine offene Übergabe
    """

    def post(self, request, bike_id: int) -> Response:
        bike_pass = self.get_pass(request, bike_id)
        if not bike_pass.shown_title:
            return _title_missing()
        publish(bike_pass)
        return self.respond(bike_pass)

    def delete(self, request, bike_id: int) -> Response:
        bike_pass = self.get_pass(request, bike_id)
        withdraw(bike_pass)
        return self.respond(bike_pass)


class BikePassHandoverView(BikePassMixin, APIView):
    """
    POST   /api/maintenance/bikes/{bike_id}/pass/handover/ → Übergabe öffnen oder verlängern
    DELETE → Schlüssel verwerfen, der Pass bleibt lesbar
    """

    def post(self, request, bike_id: int) -> Response:
        bike_pass = self.get_pass(request, bike_id)
        if not bike_pass.shown_title:
            return _title_missing()
        open_handover(bike_pass)
        return self.respond(bike_pass)

    def delete(self, request, bike_id: int) -> Response:
        bike_pass = self.get_pass(request, bike_id)
        close_handover(bike_pass)
        return self.respond(bike_pass)


class PublicPassView(APIView):
    """
    GET /api/pass/{token}/ → der Pass, ohne Konto

    Nach der Übergabe bleibt nur, dass es sie gab: das Rad gehört dann jemand anderem.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "bike_pass"

    def get(self, request, token: str) -> Response:
        bike_pass = get_object_or_404(
            BikePass.objects.select_related("bike"), token=token
        )
        headers = {"X-Robots-Tag": "noindex", "Cache-Control": "no-store"}
        if bike_pass.handed_over_at:
            return Response(
                {
                    "state": "handed_over",
                    "handed_over_on": bike_pass.handed_over_at.date(),
                    "sheet": None,
                },
                headers=headers,
            )
        sheet = cache.get_or_set(
            f"bike-pass:{token}:{get_language()}:{bike_pass.updated_at.timestamp()}",
            lambda: pass_sheet(bike_pass.bike, bike_pass),
            SHEET_CACHE_SECONDS,
        )
        return Response(
            {
                "state": "open",
                "handover_open": bike_pass.handover_is_open,
                "sheet": sheet,
            },
            headers=headers,
        )


#: Ein 404 verriete, dass es den Link nicht gibt, die übrigen sind für den Käufer.
_CLAIM_ERRORS = {
    "pass_not_found": status.HTTP_404_NOT_FOUND,
    "already_handed_over": status.HTTP_409_CONFLICT,
    "handover_closed": status.HTTP_409_CONFLICT,
    "wrong_secret": status.HTTP_403_FORBIDDEN,
    "own_bike": status.HTTP_400_BAD_REQUEST,
}


def _claim_message(code: str) -> str:
    return {
        "already_handed_over": _("Dieses Rad wurde schon übernommen."),
        "own_bike": _("Das ist dein eigenes Rad."),
        "pass_not_found": _("Diesen Rad-Pass gibt es nicht mehr."),
    }.get(
        code,
        _("Der Link zur Übergabe gilt nicht mehr. Lass dir einen neuen schicken."),
    )


class ClaimPassView(APIView):
    """
    POST /api/pass/{token}/claim/ {secret} → Rad ins eigene Konto übernehmen
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "bike_claim"

    def post(self, request, token: str) -> Response:
        serializer = ClaimSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            bike = claim(
                token, serializer.validated_data["secret"], profile_for(request)
            )
        except HandoverError as error:
            return Response(
                {"error": _claim_message(error.code), "code": error.code},
                status=_CLAIM_ERRORS[error.code],
            )
        return Response(
            {"bike_id": bike.pk, "name": bike.name}, status=status.HTTP_201_CREATED
        )
