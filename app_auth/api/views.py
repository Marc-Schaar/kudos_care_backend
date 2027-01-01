import logging

from django.contrib.auth import login, logout
from django.db import transaction
from django.http import StreamingHttpResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from app_auth.account import normalize_email, request_verification
from app_auth.consent import (
    has_ai_consent,
    has_calibration_consent,
    has_route_weather_consent,
    has_weather_consent,
)
from app_auth.export import export_chunks
from app_auth.mixins import CsrfExemptSessionAuthentication
from app_auth.models import Profile
from app_auth.profiles import profile_for, profile_or_none
from app_auth.strava_oauth import (
    StravaAccountInUse,
    StravaAlreadyConnected,
    StravaOAuthError,
    exchange_code,
    link_strava,
    login_with_strava,
)
from app_auth.weather_prompt import (
    decline_weather,
    should_ask_for_weather,
    stop_asking_for_weather,
)
from app_billing.entitlements import has_pro
from app_billing.paddle import cancel_web_subscriptions
from app_dashboard.api.weather_backfill import start_weather_backfill
from app_notifications.tasks import send_welcome_email_task
from app_wahoo.connect import revoke_quietly

from .account_views import deliver_link
from .serializers import StravaAuthSerializer, UserSettingsSerializer
from .utils import sync_bikes_from_strava

logger = logging.getLogger("my_app_debug")


def strava_oauth_error_response(exc: StravaOAuthError) -> Response:
    body = {"error": exc.message, "code": exc.code}
    if exc.details is not None:
        body["details"] = exc.details
    http_status = (
        status.HTTP_502_BAD_GATEWAY
        if exc.code == "strava_unreachable"
        else status.HTTP_400_BAD_REQUEST
    )
    return Response(body, status=http_status)


class StravaAuthCallbackView(APIView):
    """
    POST /api/strava/auth/ {code, scope, weather_consent} — Anmelden mit Strava.

    Findet das Konto über die Strava-Athleten-Id oder legt eins an. Strava an ein
    bestehendes Konto hängen macht `StravaConnectView`.
    """

    permission_classes = [AllowAny]
    authentication_classes = [CsrfExemptSessionAuthentication]

    def post(self, request, *args, **kwargs):
        serializer = StravaAuthSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            grant = exchange_code(
                serializer.validated_data["code"],
                serializer.validated_data.get("scope", ""),
            )
        except StravaOAuthError as exc:
            return strava_oauth_error_response(exc)

        profile, created = login_with_strava(grant)
        if created:
            sync_bikes_from_strava(grant.athlete_data, profile)
            send_welcome_email_task.delay(profile.id)

        # Nur setzen, nie zurücknehmen: wer sich erneut anmeldet und das Kästchen nicht
        # ankreuzt, widerruft damit nichts. Das geht im Benutzermenü.
        if (
            serializer.validated_data["weather_consent"]
            and not profile.weather_consent_at
        ):
            profile.weather_consent_at = timezone.now()
            profile.save(update_fields=["weather_consent_at"])
            start_weather_backfill(profile)

        login(request, profile.user)

        return Response(
            {
                "status": "success",
                "message": _("Erfolgreich mit Strava verbunden!"),
                "athlete": {
                    "id": grant.athlete_id,
                    "firstname": grant.athlete_data.get("firstname", ""),
                    "lastname": grant.athlete_data.get("lastname", ""),
                },
            },
            status=status.HTTP_200_OK,
        )


class StravaConnectView(APIView):
    """
    POST /api/strava/connect/ {code, scope} — Strava mit dem eingeloggten Konto verbinden.

    409 `strava_account_in_use`, wenn dieses Strava-Konto schon zu einem anderen
    Kudos-Konto gehört; 409 `strava_already_connected`, wenn dieses Konto bereits ein
    anderes Strava-Konto hat (erst trennen). Dasselbe Strava-Konto erneut zu verbinden
    erneuert nur die Rechte.

    Die Räder bei Strava werden übernommen; ein gleichnamiges, von Hand angelegtes Rad
    wird dabei verknüpft statt verdoppelt. Die Fahrten holt danach der Sync
    (`POST /api/strava/sync/`), dessen Abgleich lokale Fahrten wiedererkennt.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        profile = profile_for(request)
        serializer = StravaAuthSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            grant = exchange_code(
                serializer.validated_data["code"],
                serializer.validated_data.get("scope", ""),
            )
        except StravaOAuthError as exc:
            return strava_oauth_error_response(exc)

        try:
            connection, created = link_strava(profile, grant)
        except StravaAccountInUse:
            return Response(
                {
                    "error": _(
                        "Dieses Strava-Konto ist schon mit einem anderen "
                        "Kudos-Care-Konto verbunden."
                    ),
                    "code": "strava_account_in_use",
                },
                status=status.HTTP_409_CONFLICT,
            )
        except StravaAlreadyConnected:
            return Response(
                {
                    "error": _(
                        "Dein Konto ist schon mit einem anderen Strava-Konto "
                        "verbunden. Trenne es zuerst."
                    ),
                    "code": "strava_already_connected",
                },
                status=status.HTTP_409_CONFLICT,
            )

        if created:
            sync_bikes_from_strava(grant.athlete_data, profile)
        profile.refresh_from_db()
        return Response(
            {
                "status": "connected",
                "created": created,
                "athlete_id": connection.athlete_id,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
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
            # Womit die App Einstellungen auf dem Gerät einem Konto zuordnet.
            "profile_id": profile.pk,
            "athlete_id": strava.athlete_id if strava else None,
            "strava_connected": strava is not None,
            "email": email,
            # Mit dieser Adresse kann man sich anmelden (Link oder Passwort).
            "login_email": profile.verified_email or "",
            "email_verified": bool(email)
            and normalize_email(email) == profile.verified_email,
            "has_password": profile.user.has_usable_password(),
            "email_notifications_enabled": profile.email_notifications_enabled,
            "auto_upload_to_strava": profile.auto_upload_to_strava,
            "rider_weight_kg": profile.rider_weight_kg,
            "needs_email": not email,
            "weather_consent": has_weather_consent(profile),
            "route_weather_consent": has_route_weather_consent(profile),
            "ask_for_weather": should_ask_for_weather(profile),
            # Das Wetter alter Fahrten wird gerade nachgeholt.
            "weather_backfill_running": profile.weather_backfill_at is not None,
            "ai_consent": has_ai_consent(profile),
            "calibration_consent": has_calibration_consent(profile),
            # Radcomputer: Upload zu Strava und private Routen brauchen eigene Rechte,
            # die erst auf Wunsch erteilt werden (siehe app_radcomputer).
            "can_upload": bool(strava and strava.has_scope("activity:write")),
            "private_routes": bool(strava and strava.has_scope("read_all")),
            # Kudos Pro (app_billing). Ohne BILLING_ENFORCED immer true.
            "pro": has_pro(profile),
            # Für Mails. Die App vergleicht beides mit ihrer Oberfläche und meldet, was
            # abweicht.
            "language": profile.language,
            "units": profile.units,
            "timezone": profile.timezone,
            "ride_tips_enabled": profile.ride_tips_enabled,
        }

    @method_decorator(ensure_csrf_cookie)
    def get(self, request):
        profile = self._profile(request)
        if profile is None:
            return Response(
                {"error": _("Nicht eingeloggt")}, status=status.HTTP_401_UNAUTHORIZED
            )
        return Response(self._payload(profile))

    def patch(self, request):
        profile = self._profile(request)
        if profile is None:
            return Response(
                {"error": _("Nicht eingeloggt")}, status=status.HTTP_401_UNAUTHORIZED
            )

        serializer = UserSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)

        # Die Strecken-Einwilligung baut auf der Wetter-Einwilligung auf.
        weather_stays_on = data.get("weather_consent", has_weather_consent(profile))
        if data.get("route_weather_consent") and not weather_stays_on:
            return Response(
                {
                    "error": _("Dafür muss zuerst das Wetter eingeschaltet sein."),
                    "code": "weather_consent_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not weather_stays_on:
            data["route_weather_consent"] = False

        user = profile.user
        had_email = bool(user and user.email)

        email_changed = "email" in data and data["email"] != user.email
        if "email" in data:
            user.email = data["email"]
            user.save(update_fields=["email"])

        if "auto_upload_to_strava" in data:
            profile.auto_upload_to_strava = data["auto_upload_to_strava"]
            profile.save(update_fields=["auto_upload_to_strava"])

        if plain := data.keys() & {
            "language",
            "units",
            "timezone",
            "ride_tips_enabled",
        }:
            for field in plain:
                setattr(profile, field, data[field])
            profile.save(update_fields=sorted(plain))

        if "rider_weight_kg" in data:
            profile.rider_weight_kg = data["rider_weight_kg"]
            profile.save(update_fields=["rider_weight_kg"])

        if "email_notifications_enabled" in data:
            profile.email_notifications_enabled = data["email_notifications_enabled"]
            profile.save(update_fields=["email_notifications_enabled"])

        had_weather = has_weather_consent(profile)
        for key, field in (
            ("weather_consent", "weather_consent_at"),
            ("route_weather_consent", "route_weather_consent_at"),
            ("ai_consent", "ai_consent_at"),
            ("calibration_consent", "calibration_consent_at"),
        ):
            if key not in data:
                continue
            # Eine wiederholte Zustimmung lässt den ursprünglichen Zeitpunkt stehen.
            if data[key] and getattr(profile, field) is None:
                setattr(profile, field, timezone.now())
            elif not data[key]:
                setattr(profile, field, None)
            profile.save(update_fields=[field])

        if has_weather_consent(profile) and not had_weather:
            start_weather_backfill(profile)
        elif had_weather and not has_weather_consent(profile):
            stop_asking_for_weather(profile)
        if data.get("weather_prompt_declined"):
            decline_weather(profile)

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

        # Eine neue Adresse taugt erst nach dem Klick auf den Link zur Anmeldung. Ein
        # Versandfehler lässt die Änderung trotzdem stehen; der Client bietet
        # „Link erneut schicken" (POST auth/verify-email/).
        if email_changed and user.email:
            verification = request_verification(profile)
            if verification is not None:
                deliver_link(verification)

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
                {"error": _("Nicht eingeloggt")}, status=status.HTTP_401_UNAUTHORIZED
            )

        if request.query_params.get("confirm") != "true":
            return Response(
                {
                    "error": _(
                        "Löschen muss bestätigt werden (?confirm=true). Alle "
                        "Fahrten, Bikes und Komponenten werden dabei entfernt."
                    ),
                    "code": "confirmation_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Ein laufendes Web-Abo erst kündigen, sonst zahlte man ohne Konto weiter.
        if not cancel_web_subscriptions(profile):
            return Response(
                {
                    "error": _(
                        "Dein Pro-Abo ließ sich gerade nicht kündigen, deshalb ist "
                        "das Konto noch da. Bitte versuch es später noch einmal."
                    ),
                    "code": "subscription_cancel_failed",
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        user = profile.user
        profile_id = profile.pk

        revoke_quietly(profile)
        with transaction.atomic():
            user.delete()

        logout(request)
        request.session.flush()
        # Bewusst nur die Profil-Id, keine Adresse — Logs leben länger und
        # sind breiter zugänglich als die Datenbank.
        logger.info("Konto %s auf Wunsch gelöscht.", profile_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class DataExportView(APIView):
    """
    GET /api/auth/export/

    Alle Daten des Kontos als JSON-Download (Art. 20 DSGVO), gestreamt — siehe
    `app_auth/export.py`. Gedrosselt, weil der Export je Fahrt die Rohdaten liest.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "data_export"

    def get(self, request):
        profile = profile_for(request)
        filename = f"kudos-care-export-{timezone.localdate().isoformat()}.json"
        response = StreamingHttpResponse(
            export_chunks(profile), content_type="application/json; charset=utf-8"
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store"
        return response
