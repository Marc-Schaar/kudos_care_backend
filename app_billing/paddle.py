"""
Paddle Billing als Kasse im Web (Merchant of Record: Paddle verkauft im eigenen Namen und
kümmert sich um Umsatzsteuer, Rechnungen und Widerruf).

Der Ablauf: das Frontend öffnet Paddles Checkout mit `custom_data.profile_id`, Paddle
meldet jede Änderung des Abos per Webhook, `apply_subscription_event()` überträgt sie auf
ein `Entitlement`. Die Signatur jedes Webhooks wird geprüft (`verify_signature()`), sonst
könnte sich jeder Pro selbst schreiben.

Ohne `PADDLE_WEBHOOK_SECRET` wird jeder Webhook abgelehnt; ohne `PADDLE_API_KEY` kann
die Kontolöschung ein Abo nicht kündigen und loggt das.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from datetime import timedelta

import requests
from django.conf import settings
from django.db import transaction
from django.utils.dateparse import parse_datetime

from app_auth.models import Profile

from .models import Entitlement, EntitlementSource, EntitlementStatus

logger = logging.getLogger(__name__)

#: Wie alt ein signierter Webhook höchstens sein darf (Schutz vor Wiederholung).
SIGNATURE_MAX_AGE_S = 300
#: Bei offener Zahlung versucht Paddle es mehrfach; so lange bleibt Pro an.
PAST_DUE_GRACE = timedelta(days=7)

SUBSCRIPTION_EVENTS = {
    "subscription.created",
    "subscription.activated",
    "subscription.updated",
    "subscription.canceled",
    "subscription.past_due",
    "subscription.paused",
    "subscription.resumed",
    "subscription.trialing",
}


def api_base() -> str:
    return (
        "https://api.paddle.com"
        if settings.PADDLE_ENV == "production"
        else "https://sandbox-api.paddle.com"
    )


def verify_signature(raw_body: bytes, header: str, now: float | None = None) -> bool:
    secret = settings.PADDLE_WEBHOOK_SECRET
    if not secret or not header:
        return False
    parts = dict(part.split("=", 1) for part in header.split(";") if "=" in part)
    ts, signature = parts.get("ts"), parts.get("h1")
    if not ts or not signature or not ts.isdigit():
        return False
    if abs((now or time.time()) - int(ts)) > SIGNATURE_MAX_AGE_S:
        return False
    expected = hmac.new(
        secret.encode(), f"{ts}:".encode() + raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def _plan(data: dict) -> str:
    for item in data.get("items") or []:
        interval = ((item.get("price") or {}).get("billing_cycle") or {}).get(
            "interval"
        )
        if interval == "year":
            return "yearly"
        if interval == "month":
            return "monthly"
    return ""


def _expires_at(data: dict, status: str):
    scheduled = data.get("scheduled_change") or {}
    if scheduled.get("action") in ("cancel", "pause") and scheduled.get("effective_at"):
        return parse_datetime(scheduled["effective_at"])
    if status == EntitlementStatus.CANCELED:
        # Endgültig beendet: ab jetzt ohne Pro.
        return parse_datetime(data.get("canceled_at") or "") or parse_datetime(
            data.get("updated_at") or ""
        )
    period = data.get("current_billing_period") or {}
    ends = parse_datetime(period.get("ends_at") or "")
    if ends is not None and status == EntitlementStatus.PAST_DUE:
        ends += PAST_DUE_GRACE
    return ends


def apply_subscription_event(event: dict) -> Entitlement | None:
    """Überträgt ein `subscription.*`-Ereignis. `None`, wenn es nichts zuzuordnen gibt."""
    if event.get("event_type") not in SUBSCRIPTION_EVENTS:
        return None
    data = event.get("data") or {}
    subscription_id = data.get("id")
    occurred = parse_datetime(event.get("occurred_at") or "")
    if not subscription_id:
        return None

    with transaction.atomic():
        entitlement = (
            Entitlement.objects.select_for_update()
            .filter(source=EntitlementSource.WEB, external_id=subscription_id)
            .first()
        )
        if entitlement is None:
            profile_id = str((data.get("custom_data") or {}).get("profile_id") or "")
            profile = (
                Profile.objects.filter(pk=int(profile_id)).first()
                if profile_id.isdigit()
                else None
            )
            if profile is None:
                logger.warning("Paddle: Abo %s ohne bekanntes Profil", subscription_id)
                return None
            entitlement = Entitlement(
                profile=profile,
                source=EntitlementSource.WEB,
                external_id=subscription_id,
            )
        elif (
            occurred
            and entitlement.last_event_at
            and occurred < entitlement.last_event_at
        ):
            return entitlement  # veraltetes Ereignis

        status = data.get("status") or EntitlementStatus.ACTIVE
        if status not in EntitlementStatus.values:
            status = EntitlementStatus.CANCELED
        urls = data.get("management_urls") or {}
        entitlement.status = status
        entitlement.expires_at = _expires_at(data, status)
        entitlement.plan = _plan(data) or entitlement.plan
        entitlement.cancel_url = urls.get("cancel") or ""
        entitlement.update_payment_url = urls.get("update_payment_method") or ""
        entitlement.last_event_at = occurred or entitlement.last_event_at
        entitlement.save()
        return entitlement


def cancel_web_subscriptions(profile: Profile) -> bool:
    """
    Bei der Kontolöschung: laufende Web-Abos sofort kündigen, sonst zahlte man ohne
    Konto weiter. `False`, wenn eines nicht gekündigt werden konnte — dann bricht die
    Löschung ab, statt ein zahlendes Abo zu verwaisen.
    """
    ok = True
    subscriptions = Entitlement.objects.valid().filter(
        profile=profile, source=EntitlementSource.WEB
    )
    for entitlement in subscriptions:
        if not settings.PADDLE_API_KEY:
            logger.error(
                "Paddle: Abo von Profil %s nicht gekündigt, PADDLE_API_KEY fehlt",
                profile.pk,
            )
            ok = False
            continue
        try:
            response = requests.post(
                f"{api_base()}/subscriptions/{entitlement.external_id}/cancel",
                json={"effective_from": "immediately"},
                headers={"Authorization": f"Bearer {settings.PADDLE_API_KEY}"},
                timeout=10,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.error(
                "Paddle: Kündigung für Profil %s fehlgeschlagen: %s",
                profile.pk,
                type(exc).__name__,
            )
            ok = False
    return ok
