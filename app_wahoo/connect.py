"""
Wahoo verbinden und trennen.

**Verbinden** beginnt und endet in derselben Sitzung. `begin()` merkt sich dort einen
Zufallswert, den Wahoo mit dem Code zurückgeben soll. Ohne diese Bindung könnte jemand einer
angemeldeten Person einen Link mit **seinem** Code unterschieben, und seine Fahrten landeten
in ihrem Konto. Wahoos Dokumentation nennt `state` nicht. Fehlt er in der Rückleitung,
zählt deshalb, dass diese Sitzung gerade selbst angefangen hat; ein falscher zählt nie.

**Trennen.** Das API Agreement (§8) verlangt, die Daten eines Nutzers zu löschen, sobald er
den Zugriff entzieht, „unless otherwise required by … agreement with the applicable user to
retain such data“. Also entscheidet er selbst: behalten oder löschen. Behaltene Fahrten
tragen weiter `source=wahoo`, für sie gilt weiter, was `partner_policy.py` verbietet.
"""

import logging
import secrets
import time
import uuid

from django.contrib.sessions.backends.base import SessionBase
from django.db import transaction
from django.utils.crypto import constant_time_compare

from app_auth.models import Profile
from app_dashboard.api.ride_removal import remove_rides
from app_dashboard.models import RideSource
from app_maintenance.models import Bike

from . import client
from .models import WahooConnection

logger = logging.getLogger("my_app_debug")

SESSION_KEY = "wahoo_oauth"
MAX_AGE_S = 15 * 60


class WrongState(Exception):
    """Diese Sitzung hat das Verbinden nicht angefangen, oder vor zu langer Zeit."""


class AccountInUse(Exception):
    """Dieses Wahoo-Konto gehört schon zu einem anderen Kudos-Konto."""


class OtherAccountConnected(Exception):
    """Dieses Kudos-Konto ist schon mit einem anderen Wahoo-Konto verbunden."""


def connection_of(profile: Profile) -> WahooConnection | None:
    return (
        WahooConnection.objects.select_related("bike").filter(profile=profile).first()
    )


def begin(session: SessionBase) -> str:
    """Merkt sich den Anfang und gibt die Adresse zurück, unter der Wahoo fragt."""
    state = secrets.token_urlsafe(24)
    session[SESSION_KEY] = {"state": state, "at": int(time.time())}
    return client.authorize_url(state)


def finish(
    session: SessionBase, profile: Profile, *, code: str, state: str
) -> WahooConnection:
    begun = session.pop(SESSION_KEY, None)
    if not begun or time.time() - begun["at"] > MAX_AGE_S:
        raise WrongState()
    if state and not constant_time_compare(state, begun["state"]):
        raise WrongState()

    tokens = client.exchange_code(code)
    user = client.fetch_user(tokens)
    with transaction.atomic():
        Profile.objects.select_for_update().filter(pk=profile.pk).first()
        connection = WahooConnection.objects.filter(wahoo_user_id=user.id).first()
        if connection is not None and connection.profile_id != profile.pk:
            raise AccountInUse()
        if connection is None:
            if WahooConnection.objects.filter(profile=profile).exists():
                raise OtherAccountConnected()
            connection = WahooConnection(
                profile=profile, wahoo_user_id=user.id, bike=_only_bike(profile)
            )
        connection.tokens = tokens
        connection.needs_reconnect = False
        connection.save()
    return connection


def _only_bike(profile: Profile) -> Bike | None:
    """Mit einem Rad ist klar, womit jemand fährt, mit mehreren fragt die App."""
    bikes = list(Bike.objects.filter(athlete=profile, retired=False)[:2])
    return bikes[0] if len(bikes) == 1 else None


def disconnect(profile: Profile, *, delete_rides: bool) -> int:
    """
    Trennt Wahoo und gibt zurück, wie viele Fahrten gelöscht sind. Geht auch ohne
    Verbindung: dann verschwinden die Fahrten, die beim Trennen geblieben sind.
    """
    revoke_quietly(profile)
    with transaction.atomic():
        WahooConnection.objects.filter(profile=profile).delete()
        removed = remove_rides(profile, RideSource.WAHOO) if delete_rides else 0
    logger.info("Wahoo von Profil %s getrennt, %s Fahrten weg.", profile.pk, removed)
    return removed


def revoke_quietly(profile: Profile) -> None:
    """Auch bei Wahoo abmelden. Klappt es nicht, wird hier trotzdem getrennt."""
    connection = WahooConnection.objects.filter(profile=profile).first()
    if connection is None or connection.needs_reconnect:
        return
    try:
        client.revoke(connection)
    except client.WahooError as exc:
        logger.warning("Wahoo-Widerruf für Profil %s: %s", profile.pk, exc)


def remember_deleted(profile: Profile, external_id: uuid.UUID | None) -> None:
    """Eine hier gelöschte Fahrt soll nicht mit den alten Fahrten zurückkommen."""
    if external_id is None:
        return
    with transaction.atomic():
        connection = (
            WahooConnection.objects.select_for_update().filter(profile=profile).first()
        )
        if connection is not None and str(external_id) not in connection.deleted_rides:
            connection.deleted_rides.append(str(external_id))
            connection.save(update_fields=["deleted_rides"])
