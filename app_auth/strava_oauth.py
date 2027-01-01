"""
Strava-OAuth: Code gegen Tokens tauschen und die Verbindung an ein Profil hängen.

Zwei Wege führen hierher. Der **Strava-Login** (`login_with_strava`) findet das Konto
über die Strava-Athleten-Id oder legt eins an. Das **Verbinden** (`link_strava`) hängt
Strava an ein Konto, mit dem man schon eingeloggt ist — etwa eins, das per E-Mail
entstanden ist.

Ein Strava-Konto gehört höchstens einem Kudos-Konto. Ist es schon woanders verbunden,
wird abgelehnt statt zusammengeführt: eine Zusammenführung zweier Konten mit eigenen
Rädern und Teilen ist keine Entscheidung, die ein OAuth-Klick treffen sollte.
"""

from dataclasses import dataclass

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils.translation import gettext as _

from core.region import current_language

from .models import Profile, StravaConnection

STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"


class StravaOAuthError(Exception):
    def __init__(self, message: str, code: str, details=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details


class StravaAccountInUse(Exception):
    """Dieses Strava-Konto ist bereits mit einem anderen Kudos-Konto verbunden."""


class StravaAlreadyConnected(Exception):
    """Dieses Kudos-Konto hat schon ein (anderes) Strava-Konto."""


@dataclass
class StravaGrant:
    athlete_id: int
    athlete_data: dict
    tokens: dict


def exchange_code(code: str, scope: str) -> StravaGrant:
    granted_scopes = {s.strip() for s in scope.split(",") if s.strip()}
    if scope and "activity:read_all" not in granted_scopes:
        raise StravaOAuthError(
            _("Zugriff auf private Aktivitäten wurde nicht erlaubt."),
            "scope_insufficient",
        )
    try:
        response = requests.post(
            STRAVA_TOKEN_URL,
            data={
                "client_id": settings.STRAVA_CLIENT_ID,
                "client_secret": settings.STRAVA_CLIENT_SECRET,
                "code": code,
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        data = response.json()
    except (requests.exceptions.RequestException, ValueError) as exc:
        raise StravaOAuthError(
            _("Verbindungsfehler zur Strava API"), "strava_unreachable", str(exc)
        )
    if response.status_code != 200:
        raise StravaOAuthError(
            _("Strava-Token-Austausch fehlgeschlagen"), "token_exchange_failed", data
        )

    athlete_data = data.get("athlete") or {}
    athlete_id = athlete_data.get("id")
    if not athlete_id:
        raise StravaOAuthError(
            _("Strava hat keinen Athleten mitgeliefert."), "token_exchange_failed"
        )
    return StravaGrant(
        athlete_id=athlete_id,
        athlete_data=athlete_data,
        tokens={
            "access_token": data.get("access_token"),
            "refresh_token": data.get("refresh_token"),
            "expires_at": data.get("expires_at"),
            # Ein neuer Token trägt genau die Rechte dieser Anmeldung, auch wenn
            # vorher mehr erteilt waren (z.B. activity:write für den Radcomputer).
            "scope": ",".join(sorted(granted_scopes)),
        },
    )


def login_with_strava(grant: StravaGrant) -> tuple[Profile, bool]:
    """Das Profil zu diesem Strava-Konto, bei Bedarf neu angelegt: `(profile, created)`."""
    with transaction.atomic():
        connection = (
            StravaConnection.objects.select_for_update()
            .select_related("profile__user")
            .filter(athlete_id=grant.athlete_id)
            .first()
        )
        if connection is not None:
            _update_tokens(connection, grant.tokens)
            return connection.profile, False

        user, _ = get_user_model().objects.get_or_create(
            username=f"strava_{grant.athlete_id}"
        )
        profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": current_language()}
        )
        StravaConnection.objects.create(
            profile=profile, athlete_id=grant.athlete_id, **grant.tokens
        )
        return profile, True


def link_strava(profile: Profile, grant: StravaGrant) -> tuple[StravaConnection, bool]:
    """
    Verbindet Strava mit einem bestehenden Konto: `(connection, created)`.

    Dasselbe Strava-Konto noch einmal zu verbinden erneuert nur die Tokens (etwa nach
    dem Nachholen von `activity:write`).
    """
    with transaction.atomic():
        taken = (
            StravaConnection.objects.select_for_update()
            .filter(athlete_id=grant.athlete_id)
            .first()
        )
        if taken is not None and taken.profile_id != profile.pk:
            raise StravaAccountInUse()
        if taken is not None:
            _update_tokens(taken, grant.tokens)
            return taken, False

        current = StravaConnection.objects.filter(profile=profile).first()
        if current is not None:
            raise StravaAlreadyConnected()
        connection = StravaConnection.objects.create(
            profile=profile, athlete_id=grant.athlete_id, **grant.tokens
        )
        return connection, True


def _update_tokens(connection: StravaConnection, tokens: dict) -> None:
    for field, value in tokens.items():
        setattr(connection, field, value)
    connection.save(update_fields=list(tokens))
