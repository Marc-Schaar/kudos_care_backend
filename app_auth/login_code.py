"""
Anmelden mit einem Code statt mit dem Link aus der Mail.

Der Link öffnet sich dort, wo das Mail-Programm ihn öffnet: im Standardbrowser, in einer
eingebetteten Ansicht, auf einem anderen Gerät. Wer gerade am Lenker eine Fahrt speichern
will, ist dann im falschen Fenster angemeldet. Der Code aus derselben Mail meldet genau
das Fenster an, das ihn angefordert hat.

Sechs Ziffern allein wären zu raten. Deshalb gehören zur Anmeldung zwei Dinge: die Id der
Anfrage (kennt nur das anfordernde Gerät) und der Code (steht nur in der Mail). Je Anfrage
gibt es `MAX_ATTEMPTS` Versuche, je Konto `MAX_CODES_PER_HOUR` Codes. Die Zähler stehen in
der Datenbank, weil der Cache je Prozess eigene Werte hätte.
"""

import hashlib
import hmac
import secrets
from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from .account import (
    LOGIN_LINK_MAX_AGE,
    InvalidLink,
    LinkCheck,
    LinkRequest,
    account_state,
    confirm_link,
    make_link_token,
)
from .models import LoginCode

MAX_ATTEMPTS = 5
MAX_CODES_PER_HOUR = 6


def _hash(request_id: UUID, code: str) -> str:
    """Mit dem Server-Schlüssel, sonst wären sechs Ziffern aus dem Hash sofort geraten."""
    return hmac.new(
        settings.SECRET_KEY.encode(), f"{request_id}:{code}".encode(), hashlib.sha256
    ).hexdigest()


def issue_code(req: LinkRequest) -> tuple[UUID, str | None]:
    """
    Id der Anfrage und der Code für die Mail. Ohne Code (`None`), wenn das Konto in der
    letzten Stunde zu viele bekommen hat; der Link in der Mail geht dann trotzdem.
    """
    now = timezone.now()
    LoginCode.objects.filter(created_at__lt=now - timedelta(days=1)).delete()
    recent = req.profile.login_codes.filter(created_at__gte=now - timedelta(hours=1))
    request_id = uuid4()
    if recent.count() >= MAX_CODES_PER_HOUR:
        return request_id, None
    code = f"{secrets.randbelow(10**6):06d}"
    LoginCode.objects.create(
        id=request_id,
        profile=req.profile,
        purpose=req.purpose,
        email=req.email,
        code_hash=_hash(request_id, code),
        fingerprint=account_state(req.profile),
    )
    return request_id, code


def confirm_code(request_id: UUID, code: str) -> LinkCheck:
    """Prüft den Code und bestätigt wie der Link. `InvalidLink`, woran es auch liegt."""
    fresh = timezone.now() - timedelta(seconds=LOGIN_LINK_MAX_AGE)
    # Erst zählen, dann vergleichen: gleichzeitige Anfragen dürfen nicht mehr Versuche ergeben.
    counted = LoginCode.objects.filter(
        pk=request_id, attempts__lt=MAX_ATTEMPTS, created_at__gte=fresh
    ).update(attempts=F("attempts") + 1)
    if not counted:
        raise InvalidLink()
    entry = LoginCode.objects.select_related("profile__user").get(pk=request_id)
    profile = entry.profile
    if not hmac.compare_digest(entry.code_hash, _hash(request_id, code)):
        raise InvalidLink()
    if not profile.user.is_active or entry.fingerprint != account_state(profile):
        raise InvalidLink()
    check = confirm_link(make_link_token(profile, entry.purpose, entry.email))
    profile.login_codes.all().delete()
    return check
