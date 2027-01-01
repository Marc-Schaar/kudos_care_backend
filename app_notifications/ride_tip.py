"""
„Heute lohnt es sich": ob es heute früh etwas zu sagen gibt, und in welchen Worten.

Die Nachricht soll einen guten Tag nicht verpassen lassen, nicht zum Fahren drängen. Deshalb
kommt sie nur bei gutem Wetter, nur wenn der Nutzer nach seinem eigenen Abstand wieder dran ist
(oder danach länger nichts Gutes kommt), und nach einem Hinweis ohne Fahrt ist erst einmal Ruhe.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta

from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop

from app_auth.models import Profile
from app_dashboard.api.ride_window import Outlook, RideWindow, ride_window
from core.region import clock_span, temperature

from .models import NoticeState
from .web_push import PushMessage

MIN_RIDES = 3
#: Wer so lange nicht gefahren ist, macht Pause. Daran erinnert man niemanden.
DORMANT_DAYS = 30
#: Ab diesem Anteil des üblichen Abstands ist man wieder dran.
RHYTHM_SHARE = 0.75
#: Pause nach einem Hinweis, auf den keine Fahrt folgte.
QUIET_DAYS = 3
#: Ab diesem Wind lohnt es sich, erst dagegen zu fahren.
WIND_MATTERS_KMH = 12
#: Darüber ist „trocken" zu viel versprochen.
DRY_PROBABILITY = 25

_HEADINGS = [
    gettext_noop("Norden"),
    gettext_noop("Nordosten"),
    gettext_noop("Osten"),
    gettext_noop("Südosten"),
    gettext_noop("Süden"),
    gettext_noop("Südwesten"),
    gettext_noop("Westen"),
    gettext_noop("Nordwesten"),
]


def is_worth_it(found: RideWindow, last_tip: date | None) -> bool:
    outlook = found.outlook
    if outlook is None or not outlook.is_today or outlook.window.level != "good":
        return False

    today = outlook.now.date()
    days = sorted({start.date() for start, _ in found.rides}, reverse=True)
    if len(days) < MIN_RIDES:
        return False
    since_last = (today - days[0]).days
    if since_last > DORMANT_DAYS:
        return False
    unanswered = last_tip is not None and days[0] < last_tip
    if unanswered and today < last_tip + timedelta(days=QUIET_DAYS):
        return False

    gaps = [(newer - older).days for newer, older in zip(days, days[1:])]
    due = since_last >= max(1, statistics.median(gaps) * RHYTHM_SHARE)
    return due or (outlook.last_chance and since_last >= 1)


def heading(direction_deg: float) -> str:
    """Wohin man fährt, um den Wind von vorn zu haben (270 -> „Westen")."""
    return _(_HEADINGS[round((direction_deg % 360) / 45) % 8])


def headline(outlook: Outlook) -> str:
    window = outlook.window
    return _("Gutes Radwetter {span}").format(
        span=clock_span(window.start.hour, window.end.hour or 24)
    )


def sentences(outlook: Outlook) -> list[str]:
    window = outlook.window.as_dict()
    low, high = (temperature(window[key]) for key in ("temp_min", "temp_max"))
    span = high
    if low != high:
        span = _("{low} bis {high}").format(low=low.split(" ")[0], high=high)
    span = span.replace("-", "−")
    dry = window["rain_mm"] == 0 and (window["rain_probability"] or 0) < DRY_PROBABILITY
    lines = [
        (_("Trocken, {span}.") if dry else _("Wohl trocken, {span}.")).format(span=span)
    ]
    if window["wind_deg"] is not None and window["wind_kmh"] >= WIND_MATTERS_KMH:
        lines.append(
            _(
                "Fahr zuerst nach {direction}, dann schiebt dich der Wind nach Hause."
            ).format(direction=heading(window["wind_deg"]))
        )
    if outlook.last_chance:
        lines.append(_("Die Tage danach werden schlechter."))
    return lines


def bike_sentence(profile: Profile) -> str:
    """Wie das Rad dasteht, mit dem zuletzt gefahren wurde. Nie „fahrbereit"."""
    from app_dashboard.models import Ride
    from app_maintenance.api.services import overdue_names

    ride = (
        Ride.objects.filter(athlete=profile, bike__retired=False)
        .select_related("bike")
        .order_by("-start_date")
        .first()
    )
    if ride is None or ride.bike is None:
        return ""
    names = overdue_names(ride.bike)
    if not names:
        return _("Am Rad ist nichts überfällig.")
    return _("Überfällig: {names}.").format(names=", ".join(names[:3]))


def ride_tip(
    profile: Profile, state: NoticeState, now: datetime
) -> tuple[PushMessage, str] | None:
    """
    Die Nachricht für heute früh und dazu ihr erster Satz, den eine fällige Wartung
    mitnimmt, damit es bei einer Nachricht bleibt. None, wenn es nichts zu sagen gibt.
    """
    if not profile.ride_tips_enabled:
        return None
    found = ride_window(profile, now=now)
    if found.outlook is None or not is_worth_it(found, state.ride_tip_on):
        return None
    title = headline(found.outlook)
    body = " ".join([*sentences(found.outlook), bike_sentence(profile)]).strip()
    left = found.outlook.window.end - found.outlook.now
    message = PushMessage(
        title=title,
        body=body,
        path="/app/dashboard",
        ttl_seconds=max(60, int(left.total_seconds())),
    )
    return message, f"{title}."
