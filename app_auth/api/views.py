import logging

import requests
from django.conf import settings
from django.contrib.auth import get_user_model, login, logout
from django.db import transaction
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from app_auth.consent import (
    has_ai_consent,
    has_route_weather_consent,
    has_weather_consent,
)
from app_auth.mixins import CsrfExemptSessionAuthentication
from app_auth.models import Profile, StravaConnection
from app_auth.profiles import profile_or_none
from app_notifications.tasks import send_welcome_email_task

from .serializers import StravaAuthSerializer, UserSettingsSerializer
from .utils import sync_bikes_from_strava

logger = logging.getLogger("my_app_debug")


def connect_strava_login(athlete_id: int, tokens: dict) -> tuple[Profile, bool]:
    """
    Strava-Login: das Profil zu diesem Strava-Konto, bei Bedarf neu angelegt.

    Gibt `(profile, created)` zurück. Die Tokens der Verbindung werden bei jedem
    Login ersetzt.
    """
    with transaction.atomic():
        connection = (
            StravaConnection.objects.select_for_update()
            .select_related("profile__user")
            .filter(athlete_id=athlete_id)
            .first()
        )
        if connection is not None:
            for field, value in tokens.items():
                setattr(connection, field, value)
            connection.save(update_fields=list(tokens))
            return connection.profile, False

        user, _ = get_user_model().objects.get_or_create(
            username=f"strava_{athlete_id}"
        )
        profile, _ = Profile.objects.get_or_create(user=user)
        StravaConnection.objects.create(
            profile=profile, athlete_id=athlete_id, **tokens
        )
        return profile, True


class StravaAuthCallbackView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [CsrfExemptSessionAuthentication]

    def post(self, request, *args, **kwargs):
        serializer = StravaAuthSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        code = serializer.validated_data["code"]
        scope = serializer.validated_data.get("scope", "")
        granted_scopes = {s.strip() for s in scope.split(",") if s.strip()}

        if scope and "activity:read_all" not in granted_scopes:
            return Response(
                {
                    "error": "scope_insufficient",
                    "message": "Zugriff auf private Aktivitäten wurde nicht erlaubt.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        strava_url = "https://www.strava.com/oauth/token"
        payload = {
            "client_id": settings.STRAVA_CLIENT_ID,
            "client_secret": settings.STRAVA_CLIENT_SECRET,
            "code": code,
            "grant_type": "authorization_code",
        }

        try:
            response = requests.post(strava_url, data=payload)
            response_data = response.json()

            if response.status_code != 200:
                return Response(
                    {
                        "error": "Strava-Token-Austausch fehlgeschlagen",
                        "details": response_data,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            athlete_data = response_data.get("athlete", {})
            athlete_id = athlete_data.get("id")
            if not athlete_id:
                return Response(
                    {"error": "Strava hat keinen Athleten mitgeliefert."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            tokens = {
                "access_token": response_data.get("access_token"),
                "refresh_token": response_data.get("refresh_token"),
                "expires_at": response_data.get("expires_at"),
                # Ein neuer Token traegt genau die Rechte dieser Anmeldung, auch wenn
                # vorher mehr erteilt waren (z.B. activity:write fuer den Radcomputer).
                "scope": ",".join(sorted(granted_scopes)),
            }
            profile, created = connect_strava_login(athlete_id, tokens)

            if created:
                sync_bikes_from_strava(athlete_data, profile)
                send_welcome_email_task.delay(profile.id)

            # Nur setzen, nie zurücknehmen: wer sich erneut anmeldet und das Kästchen nicht
            # ankreuzt, widerruft damit nichts. Das geht im Benutzermenü.
            if (
                serializer.validated_data["weather_consent"]
                and not profile.weather_consent_at
            ):
                profile.weather_consent_at = timezone.now()
                profile.save(update_fields=["weather_consent_at"])

            login(request, profile.user)

            return Response(
                {
                    "status": "success",
                    "message": "Erfolgreich mit Strava verbunden!",
                    "athlete": {
                        "id": athlete_id,
                        "firstname": athlete_data.get("firstname", ""),
                        "lastname": athlete_data.get("lastname", ""),
                    },
                },
                status=status.HTTP_200_OK,
            )

        except requests.exceptions.RequestException as e:
            return Response(
                {"error": "Verbindungsfehler zur Strava API", "details": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class LogoutView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [CsrfExemptSessionAuthentication]

    def post(self, request):
        logout(request)
        request.session.flush()
        return Response({"message": "Erfolgreich ausgeloggt"})


class CurrentUserView(APIView):
    """
    GET    /api/strava/me/  — Session-Check plus die im Frontend anzeigbaren Einstellungen.
    PATCH  /api/strava/me/  — E-Mail und Benachrichtigungs-Schalter aendern.
    DELETE /api/strava/me/?confirm=true — Konto und alle Daten loeschen.

    Der echte Name bleibt bewusst aussen vor (wird nicht persistiert, siehe
    StravaAuthCallbackView). `needs_email` treibt den Dialog beim naechsten Login:
    ohne E-Mail-Adresse verschickt app_notifications gar nichts, der Nutzer merkt das
    aber nie von allein.
    """

    def _profile(self, request) -> Profile | None:
        return profile_or_none(request)

    def _payload(self, profile: Profile) -> dict:
        email = getattr(profile.user, "email", "") or ""
        strava = profile.strava_connection
        return {
            "athlete_id": strava.athlete_id if strava else None,
            "strava_connected": strava is not None,
            "email": email,
            "email_notifications_enabled": profile.email_notifications_enabled,
            "needs_email": not email,
            "weather_consent": has_weather_consent(profile),
            "route_weather_consent": has_route_weather_consent(profile),
            "ai_consent": has_ai_consent(profile),
            # Radcomputer: Upload zu Strava und private Routen brauchen eigene Rechte,
            # die erst auf Wunsch erteilt werden (siehe app_radcomputer).
            "can_upload": bool(strava and strava.has_scope("activity:write")),
            "private_routes": bool(strava and strava.has_scope("read_all")),
        }

    @method_decorator(ensure_csrf_cookie)
    def get(self, request):
        profile = self._profile(request)
        if profile is None:
            return Response(
                {"error": "Nicht eingeloggt"}, status=status.HTTP_401_UNAUTHORIZED
            )
        return Response(self._payload(profile))

    def patch(self, request):
        profile = self._profile(request)
        if profile is None:
            return Response(
                {"error": "Nicht eingeloggt"}, status=status.HTTP_401_UNAUTHORIZED
            )

        serializer = UserSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)

        # Die Strecken-Einwilligung baut auf der Wetter-Einwilligung auf.
        weather_stays_on = data.get("weather_consent", has_weather_consent(profile))
        if data.get("route_weather_consent") and not weather_stays_on:
            return Response(
                {
                    "error": "Dafür muss zuerst das Wetter eingeschaltet sein.",
                    "code": "weather_consent_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not weather_stays_on:
            data["route_weather_consent"] = False

        user = profile.user
        had_email = bool(user and user.email)

        if "email" in data and user is not None:
            user.email = data["email"]
            user.save(update_fields=["email"])

        if "email_notifications_enabled" in data:
            profile.email_notifications_enabled = data["email_notifications_enabled"]
            profile.save(update_fields=["email_notifications_enabled"])

        for key, field in (
            ("weather_consent", "weather_consent_at"),
            ("route_weather_consent", "route_weather_consent_at"),
            ("ai_consent", "ai_consent_at"),
        ):
            if key not in data:
                continue
            # Eine wiederholte Zustimmung lässt den ursprünglichen Zeitpunkt stehen.
            if data[key] and getattr(profile, field) is None:
                setattr(profile, field, timezone.now())
            elif not data[key]:
                setattr(profile, field, None)
            profile.save(update_fields=[field])

        # Bei Erstanmeldung ohne hinterlegte E-Mail lief die Willkommens-Mail ins
        # Leere (send_templated_email gibt dann still False zurueck). Sobald zum
        # ersten Mal eine Adresse da ist, holen wir sie nach.
        if (
            not had_email
            and user is not None
            and user.email
            and profile.welcome_email_sent_at is None
        ):
            send_welcome_email_task.delay(profile.id)

        profile.refresh_from_db()
        return Response(self._payload(profile))

    def delete(self, request):
        """
        Löscht das Konto samt aller Daten — Art. 17 DSGVO.

        Es reicht, den `User` zu löschen: `Profile` hängt per OneToOne-CASCADE
        daran, `StravaConnection`, `Bike` und `Ride` per CASCADE am Profil, und
        alles Weitere (Slots, Components, Nutzungszeiträume, Checks, Streams)
        wiederum daran.

        `?confirm=true` ist Pflicht. Ein versehentliches DELETE auf diese Route
        löscht jahrelange Fahrthistorie unwiederbringlich; eine Bestätigung nur
        im Client schützt nicht vor einem falsch abgesetzten Aufruf.
        """
        profile = self._profile(request)
        if profile is None:
            return Response(
                {"error": "Nicht eingeloggt"}, status=status.HTTP_401_UNAUTHORIZED
            )

        if request.query_params.get("confirm") != "true":
            return Response(
                {
                    "error": "Löschen muss bestätigt werden (?confirm=true). Alle "
                    "Fahrten, Bikes und Komponenten werden dabei entfernt.",
                    "code": "confirmation_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = profile.user
        profile_id = profile.pk

        with transaction.atomic():
            user.delete()

        logout(request)
        request.session.flush()
        # Bewusst nur die Profil-Id, keine Adresse — Logs leben länger und
        # sind breiter zugänglich als die Datenbank.
        logger.info("Konto %s auf Wunsch gelöscht.", profile_id)
        return Response(status=status.HTTP_204_NO_CONTENT)
