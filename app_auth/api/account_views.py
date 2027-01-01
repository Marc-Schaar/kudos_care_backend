"""
Anmelden ohne Strava — Endpoints unter `/api/auth/`. Die Abläufe stehen in
`app_auth/account.py`, hier nur Request/Response.

    POST auth/email-link/          {email, purpose?: "login"|"reset", weather_consent?}
    POST auth/email-link/confirm/  {token}
    POST auth/email-code/          {request, code}
    POST auth/login/               {email, password}
    POST auth/password/            {password, current_password?}      (eingeloggt)
    POST auth/verify-email/                                            (eingeloggt)
"""

import hashlib
import logging
from urllib.parse import quote
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import login, update_session_auth_hash
from django.core.cache import cache
from django.utils.translation import gettext as _
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from app_auth.account import (
    EmailInUse,
    InvalidLink,
    LinkCheck,
    LinkPurpose,
    LinkRequest,
    PasswordRejected,
    authenticate_by_password,
    confirm_link,
    mark_email_login,
    request_email_link,
    request_verification,
    set_password,
)
from app_auth.login_code import confirm_code, issue_code
from app_auth.mixins import CsrfExemptSessionAuthentication
from app_auth.profiles import profile_for
from app_notifications.services import send_account_email
from app_notifications.tasks import send_welcome_email_task

logger = logging.getLogger("my_app_debug")

#: Höchstens so viele Links je Adresse in `PER_ADDRESS_WINDOW` Sekunden. Die
#: IP-Drossel allein hielte niemanden auf, der ein fremdes Postfach von vielen
#: Adressen aus zuschüttet.
PER_ADDRESS_LIMIT = 3
PER_ADDRESS_WINDOW = 15 * 60


def _address_budget_left(email: str) -> bool:
    key = "email-link:" + hashlib.sha256(email.encode()).hexdigest()
    sent = cache.get(key, 0)
    if sent >= PER_ADDRESS_LIMIT:
        return False
    cache.set(key, sent + 1, PER_ADDRESS_WINDOW)
    return True


def deliver_link(req: LinkRequest, code: str | None = None) -> bool:
    link_url = f"{settings.FRONTEND_URL}/app/login/link?token={quote(req.token)}"
    if req.purpose == LinkPurpose.VERIFY:
        subject = (
            _("Konto bei Kudos Care anlegen")
            if req.new_account
            else _("Adresse bestätigen")
        )
        template = "emails/verify_email.html"
    else:
        subject = (
            _("Neues Passwort festlegen")
            if req.purpose == LinkPurpose.RESET
            else _("Dein Anmeldelink für Kudos Care")
        )
        template = "emails/login_link.html"
    return send_account_email(
        req.profile,
        req.email,
        subject,
        template,
        {
            "link_url": link_url,
            "new_account": req.new_account,
            "reset": req.purpose == LinkPurpose.RESET,
            # „123 456“ liest sich leichter ab; die Eingabe nimmt beides.
            "code": f"{code[:3]} {code[3:]}" if code else "",
        },
    )


def _accepted(request_id) -> Response:
    return Response(
        {"status": "sent", "request": str(request_id)}, status=status.HTTP_202_ACCEPTED
    )


def _mail_unavailable() -> Response:
    return Response(
        {
            "error": _(
                "Die Mail konnte gerade nicht verschickt werden. Bitte versuch es "
                "gleich noch einmal."
            ),
            "code": "email_unavailable",
        },
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def _email_in_use() -> Response:
    return Response(
        {
            "error": _("Diese Adresse gehört schon zu einem anderen Konto."),
            "code": "email_in_use",
        },
        status=status.HTTP_409_CONFLICT,
    )


def _enter(request, check: LinkCheck) -> Response:
    """Meldet an, nachdem Link oder Code das Postfach belegt haben."""
    profile = check.profile
    user = profile.user
    # Neu ist ein Konto nur, wenn ein Bestätigungslink es zum ersten Mal öffnet —
    # ein Login-Link für ein bestätigtes Konto ohne bisherige Anmeldung ist es nicht.
    new_account = (
        check.purpose == LinkPurpose.VERIFY
        and user.last_login is None
        and not profile.has_strava
    )
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    mark_email_login(request.session)
    if new_account:
        send_welcome_email_task.delay(profile.pk)
    return Response(
        {
            "status": "success",
            "purpose": check.purpose,
            "new_account": new_account,
            "has_password": user.has_usable_password(),
        }
    )


class EmailLinkSerializer(serializers.Serializer):
    email = serializers.EmailField()
    purpose = serializers.ChoiceField(
        choices=[LinkPurpose.LOGIN, LinkPurpose.RESET], default=LinkPurpose.LOGIN
    )
    weather_consent = serializers.BooleanField(default=False)


class EmailLinkView(APIView):
    """
    Schickt einen Anmeldelink — oder, wenn es zur Adresse noch kein Konto gibt, einen
    Link, der es anlegt. Antwortet in beiden Fällen gleich (202), damit das Formular
    nicht verrät, welche Adressen ein Konto haben.

    `request` gehört zum Code in derselben Mail (`auth/email-code/`). Ging keine Mail
    hinaus, ist es eine Id, zu der kein Code passt.
    """

    permission_classes = [AllowAny]
    authentication_classes = [CsrfExemptSessionAuthentication]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth_email"

    def post(self, request):
        serializer = EmailLinkSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        if not _address_budget_left(data["email"].strip().lower()):
            return _accepted(uuid4())

        req = request_email_link(
            data["email"],
            wants_reset=data["purpose"] == LinkPurpose.RESET,
            weather_consent=data["weather_consent"],
        )
        request_id, code = issue_code(req)
        if not deliver_link(req, code):
            return _mail_unavailable()
        return _accepted(request_id)


class EmailLinkConfirmSerializer(serializers.Serializer):
    token = serializers.CharField()


class EmailLinkConfirmView(APIView):
    """
    Löst einen Link ein: bestätigt bei Bedarf die Adresse und meldet an.

    `purpose` sagt dem Client, was als Nächstes kommt (`reset` → Passwort festlegen),
    `new_account` begrüßt ein frisch angelegtes Konto.
    """

    permission_classes = [AllowAny]
    authentication_classes = [CsrfExemptSessionAuthentication]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth_login"

    def post(self, request):
        serializer = EmailLinkConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            check = confirm_link(serializer.validated_data["token"])
        except InvalidLink:
            return Response(
                {
                    "error": _(
                        "Der Link ist abgelaufen oder wurde schon benutzt. Fordere "
                        "einfach einen neuen an."
                    ),
                    "code": "link_invalid",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except EmailInUse:
            return _email_in_use()
        return _enter(request, check)


class EmailCodeSerializer(serializers.Serializer):
    request = serializers.UUIDField()
    code = serializers.CharField(max_length=12)

    def validate_code(self, value: str) -> str:
        return "".join(ch for ch in value if ch.isdigit())


class EmailCodeView(APIView):
    """
    Meldet mit dem Code aus der Mail an, in dem Fenster, das sie angefordert hat
    (`app_auth/login_code.py`). Antwort wie `EmailLinkConfirmView`.
    """

    permission_classes = [AllowAny]
    authentication_classes = [CsrfExemptSessionAuthentication]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth_login"

    def post(self, request):
        serializer = EmailCodeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            check = confirm_code(
                serializer.validated_data["request"], serializer.validated_data["code"]
            )
        except InvalidLink:
            return Response(
                {
                    "error": _("Der Code stimmt nicht oder ist abgelaufen."),
                    "code": "code_invalid",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except EmailInUse:
            return _email_in_use()
        return _enter(request, check)


class PasswordLoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(trim_whitespace=False)


class PasswordLoginView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [CsrfExemptSessionAuthentication]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth_login"

    def post(self, request):
        serializer = PasswordLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = authenticate_by_password(
            serializer.validated_data["email"], serializer.validated_data["password"]
        )
        if user is None:
            return Response(
                {
                    "error": _("Adresse oder Passwort stimmen nicht."),
                    "code": "invalid_credentials",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        return Response({"status": "success"})


class PasswordSerializer(serializers.Serializer):
    password = serializers.CharField(trim_whitespace=False)
    current_password = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False
    )


class PasswordView(APIView):
    """
    Passwort festlegen oder ändern. Das bisherige ist nötig, wenn es eins gibt — außer
    in den ersten 15 Minuten nach einer Anmeldung per Link („Passwort vergessen").
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth_login"

    def post(self, request):
        profile = profile_for(request)
        serializer = PasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if profile.verified_email is None:
            return Response(
                {
                    "error": _(
                        "Bestätige zuerst deine E-Mail-Adresse: mit ihr meldest du "
                        "dich zusammen mit dem Passwort an."
                    ),
                    "code": "email_not_verified",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            set_password(
                request.user,
                serializer.validated_data["password"],
                serializer.validated_data.get("current_password", ""),
                request.session,
            )
        except PasswordRejected as exc:
            return Response(
                {"error": " ".join(exc.messages), "code": exc.code},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Sonst wäre die eigene Session mit dem neuen Passwort-Hash ungültig.
        update_session_auth_hash(request, request.user)
        return Response({"status": "success", "has_password": True})


class VerifyEmailView(APIView):
    """Schickt einen Bestätigungslink an die eingetragene Adresse (z. B. für Strava-Konten)."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth_email"

    def post(self, request):
        profile = profile_for(request)
        req = request_verification(profile)
        if req is None:
            if not profile.user.email:
                return Response(
                    {
                        "error": _("Es ist keine Adresse eingetragen."),
                        "code": "no_email",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            return Response({"status": "already_verified"})
        if not deliver_link(req):
            return _mail_unavailable()
        return Response({"status": "sent"}, status=status.HTTP_202_ACCEPTED)
