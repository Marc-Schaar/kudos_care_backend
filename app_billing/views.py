import json
import logging

from django.conf import settings
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from app_auth.profiles import profile_for

from .entitlements import billing_enforced, current_entitlement, has_pro
from .paddle import apply_subscription_event, verify_signature

logger = logging.getLogger(__name__)


class BillingStatusView(APIView):
    """
    GET /api/billing/status/

    Pro-Status des Kontos und was der Client für den Checkout braucht (Paddle-Umgebung,
    öffentlicher Client-Token, Preis-Ids). Der Client-Token ist für den Browser gedacht
    und kein Geheimnis.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = profile_for(request)
        entitlement = current_entitlement(profile)
        return Response(
            {
                "pro": has_pro(profile),
                "enforced": billing_enforced(),
                "entitlement": (
                    {
                        "source": entitlement.source,
                        "status": entitlement.status,
                        "plan": entitlement.plan,
                        "expires_at": entitlement.expires_at,
                        "cancel_url": entitlement.cancel_url,
                        "update_payment_url": entitlement.update_payment_url,
                    }
                    if entitlement
                    else None
                ),
                "checkout": {
                    "environment": settings.PADDLE_ENV,
                    "client_token": settings.PADDLE_CLIENT_TOKEN,
                    "prices": {
                        "monthly": settings.PADDLE_PRICE_MONTHLY,
                        "yearly": settings.PADDLE_PRICE_YEARLY,
                    },
                    "available": bool(
                        settings.PADDLE_CLIENT_TOKEN
                        and settings.PADDLE_PRICE_MONTHLY
                        and settings.PADDLE_PRICE_YEARLY
                    ),
                },
                "profile_id": profile.pk,
            }
        )


class PaddleWebhookView(APIView):
    """
    POST /api/billing/paddle/webhook/

    Paddle meldet Abo-Änderungen. Ohne gültige Signatur 401, sonst immer 200 — auch für
    Ereignisse, die uns nicht interessieren, sonst wiederholt Paddle sie.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]

    def post(self, request):
        raw = request.body
        if not verify_signature(raw, request.headers.get("Paddle-Signature", "")):
            return Response(status=status.HTTP_401_UNAUTHORIZED)
        try:
            event = json.loads(raw)
        except ValueError:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        apply_subscription_event(event)
        return Response({"ok": True})
