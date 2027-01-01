"""
Standort teilen: die laufende Fahrt für jeden mit dem Link, ohne Konto.

Eine Position in Echtzeit ist das Heikelste, was diese App kennt. Deshalb:

- **Nur, solange gefahren wird.** Mit dem Ende der Fahrt sind Spur, Position und Strecke
  gelöscht, übrig bleibt „beendet um 16:38 Uhr, 42 km". Bricht die Verbindung für immer ab,
  räumt `forget()` nach `KEEP_HOURS` auf; die Seite zeigt schon vorher nichts mehr.
- **Nur verschlüsselt** (`LiveShare.ciphertext`) und nie im Log.
- **Ein Link, eine Fahrt**, außer man will ausdrücklich denselben für jede.
- **Der Start bleibt verborgen.** Um ihn herum schickt der Radcomputer keine Position
  (`near_start`), er ist meist die Haustür. Der Server erfährt sie also gar nicht erst.
- **Nichts aus Strava**: eine Route von dort schickt der Client nicht mit (`partner_policy.py`).

Der Lenker ist oft im Funkloch. Jede Nachricht nennt deshalb, ab welchem Punkt der Spur sie
erzählt, und jede Antwort, wie viele Punkte hier sind (`have`): was fehlt, kommt mit der
nächsten nach, doppelt Geschicktes schadet nicht.
"""

import secrets
from collections.abc import Sequence
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from app_auth.models import Profile

from .models import EMPTY_WHEREABOUTS, LiveShare

#: Ohne Nachricht vom Lenker ist die Fahrt so lange danach vergessen.
KEEP_HOURS = 12
#: Rund 400 km bei einem Punkt alle 50 m. Danach wandert nur noch die Position.
MAX_TRACK_POINTS = 8000
#: „Zuletzt angesehen" muss nicht auf die Sekunde stimmen.
WATCHED_EVERY = timedelta(seconds=45)

Point = Sequence[float]
State = LiveShare.State


class ShareGone(Exception):
    """Es wird nicht (mehr) geteilt: nie begonnen, woanders beendet, oder die Fahrt ist aus."""


def pack(points: Sequence[Point], last: Point | None = None) -> list[int]:
    """Punkte als flache Differenzen, `last` ist der Punkt davor."""
    out: list[int] = []
    lat, lon = (round(last[0] * 1e5), round(last[1] * 1e5)) if last else (0, 0)
    for point in points:
        next_lat, next_lon = round(point[0] * 1e5), round(point[1] * 1e5)
        out += (next_lat - lat, next_lon - lon)
        lat, lon = next_lat, next_lon
    return out


def unpack(packed: Sequence[int]) -> list[list[float]]:
    out: list[list[float]] = []
    lat = lon = 0
    for i in range(0, len(packed), 2):
        lat += packed[i]
        lon += packed[i + 1]
        out.append([lat / 1e5, lon / 1e5])
    return out


def open_share(profile: Profile, name: str, every_ride: bool) -> LiveShare:
    """
    Teilen beginnen oder Name und Dauer ändern. Der Link bleibt dabei, wer ihn hat, soll ihn
    nicht neu brauchen. Nur nach dem Ende einer einzelnen Fahrt gibt es einen neuen.
    """
    share = LiveShare.objects.filter(profile=profile).first()
    if share and is_over(share):
        share.delete()
        share = None
    share = share or LiveShare(profile=profile, token=secrets.token_urlsafe(16))
    share.name = name
    share.every_ride = every_ride
    share.save()
    return share


def is_over(share: LiveShare) -> bool:
    """Der Link galt für eine Fahrt, und die ist vorbei."""
    return share.state == State.FINISHED and not share.every_ride


def record(profile: Profile, data: dict) -> tuple[LiveShare, int, str]:
    """
    Eine Nachricht vom Lenker. Gibt zurück, wie viele Punkte der Spur und welche geplante
    Strecke jetzt hier sind, damit der Client weiß, was noch fehlt.
    """
    with transaction.atomic():
        share = LiveShare.objects.select_for_update().filter(profile=profile).first()
        if share is None:
            raise ShareGone
        same_ride = share.ride_id == data["ride_id"]
        late = bool(
            not same_ride and share.started_at and data["started_at"] < share.started_at
        )
        if late:
            # Nachzügler aus einem Funkloch: inzwischen läuft schon die nächste Fahrt.
            return share, 0, ""
        if is_over(share):
            if same_ride and data["state"] == State.FINISHED:
                return share, 0, ""
            raise ShareGone

        now = timezone.now()
        share.received_at = now
        if data["state"] == "discarded":
            _clear(share, State.WAITING)
            share.save()
            return share, 0, ""

        share.ride_id = data["ride_id"]
        share.started_at = data["started_at"]
        share.distance_m = data["distance_m"]
        share.moving_s = data["moving_s"]
        share.bike = data.get("bike")
        if data["state"] == State.FINISHED:
            share.state = State.FINISHED
            share.ended_at = data.get("ended_at") or now
            share.paused_since = None
            share.ciphertext = ""
            share.save()
            return share, 0, ""

        share.state = data["state"]
        share.ended_at = None
        share.paused_since = (
            data.get("paused_since") if share.state == State.PAUSED else None
        )
        place = dict(share.whereabouts if same_ride else EMPTY_WHEREABOUTS)
        have = _extend(place, data["from_index"], data["points"])
        if "route" in data:
            place["route_id"] = data["route_id"]
            place["route"] = pack(data["route"])
        elif not data["route_id"]:
            place["route_id"], place["route"] = "", []
        near_start = data["near_start"]
        place |= {
            "near_start": near_start,
            "here": None if near_start else data.get("here"),
            "heading": None if near_start else data.get("heading"),
            "fix_at": _iso(data.get("fix_at")),
            "remaining_m": data.get("remaining_m"),
            "eta": _iso(data.get("eta")),
        }
        share.whereabouts = place
        share.save()
        return share, have, place["route_id"]


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def _extend(place: dict, start: int, points: Sequence[Point]) -> int:
    """Hängt an, was neu ist. Klafft vor `start` eine Lücke, kommt erst die dran."""
    track = place["track"]
    have = len(track) // 2
    fresh = points[have - start :] if start <= have else []
    fresh = fresh[: MAX_TRACK_POINTS - have]
    if fresh:
        last = unpack(track)[-1] if track else None
        place["track"] = track + pack(fresh, last)
    return have + len(fresh)


def _clear(share: LiveShare, state: str) -> None:
    share.state = state
    share.ride_id = None
    share.bike = None
    share.started_at = share.paused_since = share.ended_at = None
    share.distance_m = share.moving_s = 0
    share.ciphertext = ""


def _expired(share: LiveShare, now: datetime) -> bool:
    seen = share.received_at or share.created_at
    return seen < now - timedelta(hours=KEEP_HOURS)


def watch(share: LiveShare, since: int, ride_id: str, route_id: str) -> dict:
    """
    Was die Zuschauer sehen. `since` und `route_id` sagen, was ihre Seite schon hat, sonst
    ginge alle paar Sekunden die ganze Spur noch einmal über die Leitung.
    """
    now = timezone.now()
    if not share.watched_at or share.watched_at < now - WATCHED_EVERY:
        LiveShare.objects.filter(pk=share.pk).update(watched_at=now)
    if _expired(share, now):
        _clear(share, State.WAITING)

    place = share.whereabouts
    bike = share.bike
    track = unpack(place["track"])
    known = since if str(share.ride_id) == ride_id and 0 <= since <= len(track) else 0
    answer = {
        "now": now,
        "name": share.name,
        "every_ride": share.every_ride,
        "state": share.state,
        "ride_id": share.ride_id,
        "bike": {"type": bike.bike_type, "brakes": bike.brakes} if bike else None,
        "started_at": share.started_at,
        "paused_since": share.paused_since,
        "ended_at": share.ended_at,
        "received_at": share.received_at if share.ride_id else None,
        "distance_m": share.distance_m,
        "moving_s": share.moving_s,
        "near_start": place["near_start"],
        "here": place["here"],
        "heading": place["heading"],
        "fix_at": place["fix_at"],
        "remaining_m": place["remaining_m"],
        "eta": place["eta"],
        "track_from": known,
        "track": track[known:],
        "route_id": place["route_id"],
    }
    if place["route_id"] != route_id:
        answer["route"] = unpack(place["route"])
    return answer


def forget() -> int:
    """
    Räumt auf, wovon seit `KEEP_HOURS` nichts kam: der Link für eine Fahrt verschwindet ganz,
    der dauerhafte wartet auf die nächste.
    """
    limit = timezone.now() - timedelta(hours=KEEP_HOURS)
    old = LiveShare.objects.filter(received_at__lt=limit) | LiveShare.objects.filter(
        received_at__isnull=True, created_at__lt=limit
    )
    gone, _ = old.filter(every_ride=False).delete()
    kept = 0
    for share in old.filter(every_ride=True).exclude(state=State.WAITING):
        _clear(share, State.WAITING)
        share.save()
        kept += 1
    return gone + kept
