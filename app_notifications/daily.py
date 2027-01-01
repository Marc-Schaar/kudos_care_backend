"""
Höchstens eine Nachricht am Tag, und nur wenn es etwas zu sagen gibt.

Anlässe sind: etwas ist neu fällig, etwas wird es mit der nächsten Fahrt (Pro), oder heute
lohnt sich eine Fahrt (`ride_tip.py`). Was am selben Morgen zusammenkommt, steht in **einer**
Nachricht. Sie geht an die angemeldeten Geräte (`web_push.py`); gibt es keine oder nimmt sie
keins an, als Mail. Den Fahrtipp allein gibt es nie als Mail.

Auch die Prüfung direkt nach einer Fahrt zählt mit. Ist die Nachricht des Tages schon weg, kommt
die Sache am nächsten Morgen: gemeldet gilt sie erst, wenn sie verschickt ist.

Konto-Mails (Anmeldung, Bestätigung, Willkommen) laufen nicht hierüber.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils import timezone

from app_auth.models import Profile
from app_maintenance.models import Bike
from core.region import reader

from .models import NoticeState
from .presentation import (
    BikeGroup,
    group_predictions,
    group_warnings,
    prediction_subject,
    warning_headline,
    warning_subject,
)
from .ride_tip import ride_tip
from .services import send_templated_email
from .web_push import PushMessage, send_push

logger = logging.getLogger("my_app_debug")

#: So viele Stunden lang holt ein späterer Lauf den Morgen nach, falls einer ausfiel.
CATCH_UP_HOURS = 4
#: Am Wochenende darf man länger schlafen.
WEEKEND_DELAY_HOURS = 1
#: Außerhalb dieser Stunden klingelt kein Telefon wegen einer Kette.
AWAKE_HOURS = (7, 21)


def local_time(profile: Profile, now: datetime) -> datetime:
    try:
        return now.astimezone(ZoneInfo(profile.timezone))
    except (ZoneInfoNotFoundError, ValueError):
        return now.astimezone(ZoneInfo("Europe/Berlin"))


def is_morning(local: datetime) -> bool:
    first = settings.MAINTENANCE_EMAIL_CHECK_HOUR
    if local.weekday() >= 5:
        first += WEEKEND_DELAY_HOURS
    return first <= local.hour < first + CATCH_UP_HOURS


def reachable() -> QuerySet[Profile]:
    """Alle, die überhaupt eine Nachricht bekommen können."""
    by_mail = Q(email_notifications_enabled=True) & ~Q(user__email="")
    return (
        Profile.objects.filter(Q(push_subscriptions__isnull=False) | by_mail)
        .select_related("user", "notice_state")
        .distinct()
    )


def notice_state(profile: Profile) -> NoticeState:
    return NoticeState.objects.get_or_create(profile=profile)[0]


@dataclass
class DueNotice:
    """Was fällig ist, als Nachricht und als Mail. Zu bauen in `with reader(profile):`."""

    warnings: list[dict]
    predictions: list[dict]
    after_ride: bool
    #: Der Satz vom guten Wetter, wenn beides auf denselben Morgen fällt.
    weather: str = ""
    warned: list[BikeGroup] = field(init=False)
    predicted: list[BikeGroup] = field(init=False)

    def __post_init__(self) -> None:
        self.warned = group_warnings(self.warnings)
        self.predicted = group_predictions(self.predictions)

    @property
    def subject(self) -> str:
        if self.warned:
            return warning_subject(self.warned)
        return prediction_subject(self.predicted)

    def as_push(self) -> PushMessage:
        groups = self.warned or self.predicted
        bikes = ", ".join(group.bike.name for group in groups)
        lines = [line for group in groups for line in group.lines]
        facts = [bikes]
        if self.warned and len(lines) > 1:
            facts.append(warning_headline(self.warned))
        elif self.predicted and not self.warned:
            # Der Betreff nennt nur die Zahl, hier steht, worum es geht.
            facts.append(", ".join(line.name for line in lines[:4]))
        body = ". ".join(facts) + "."
        return PushMessage(
            title=self.subject,
            body=f"{body} {self.weather}".strip(),
            path=f"/app/maintenance/bikes/{groups[0].bike.pk}/werkstatt",
        )

    def send_mail(self, profile: Profile) -> bool:
        if not self.warned:
            return send_templated_email(
                profile,
                subject=self.subject,
                template_name="emails/bike_unsafe_predictions.html",
                context={"groups": self.predicted},
            )
        return send_templated_email(
            profile,
            subject=self.subject,
            template_name="emails/component_warnings.html",
            context={
                "groups": self.warned,
                "headline": warning_headline(self.warned),
                "immediate": self.after_ride,
                "predicted": self.predicted,
            },
        )

    def mark_sent(self) -> None:
        for warning in self.warnings:
            if "interval" in warning:
                thing, status = warning["interval"], warning["due"]["status"]
            else:
                thing = warning["component"]
                status = warning["wear"]["warn_status_overall"]
            thing.last_warn_notified_status = status
            thing.save(update_fields=["last_warn_notified_status"])
        for prediction in self.predictions:
            bike = prediction["bike"]
            bike.predicted_unsafe_notified_for_date = prediction["dedupe_date"]
            bike.save(update_fields=["predicted_unsafe_notified_for_date"])


def _deliver(
    profile: Profile,
    state: NoticeState,
    today: date,
    due: DueNotice | None,
    tip: PushMessage | None,
    allow_push: bool,
) -> bool:
    """Verschickt genau eine Nachricht, oder keine, wenn der Tag schon eine hatte."""
    message = due.as_push() if due else tip
    if message is None or not state.claim(today):
        return False
    sent = allow_push and send_push(profile, message)
    if not sent and due:
        sent = due.send_mail(profile)
    if not sent:
        state.release()
        return False
    if due:
        due.mark_sent()
    return True


def morning_notice(profile: Profile, now: datetime | None = None) -> bool:
    """Der Durchgang am Morgen: Fälliges, Vorhersage und Fahrwetter zusammen."""
    from app_billing.entitlements import has_pro
    from app_maintenance.api.services import (
        get_new_component_warnings,
        get_predicted_unsafe_bikes,
    )

    now = now or timezone.now()
    today = local_time(profile, now).date()
    state = notice_state(profile)
    if state.sent_on == today:
        return False

    has_device = profile.push_subscriptions.exists()
    # Der Wetter-Satz entsteht schon in der Prognose, also gehört auch sie hinein.
    with reader(profile):
        warnings = get_new_component_warnings(profile)
        # Die Vorhersage ist Pro; die Warnung bei fälligen Teilen bleibt für alle.
        predictions = get_predicted_unsafe_bikes(profile) if has_pro(profile) else []
        tip = ride_tip(profile, state, now) if has_device else None
        due = None
        if warnings or predictions:
            due = DueNotice(
                warnings, predictions, after_ride=False, weather=tip[1] if tip else ""
            )
        sent = _deliver(
            profile, state, today, due, tip[0] if tip else None, allow_push=has_device
        )
    if sent and tip:
        NoticeState.objects.filter(pk=state.pk).update(ride_tip_on=today)
    return sent


def after_ride_notice(bike: Bike, now: datetime | None = None) -> bool:
    """Direkt nach einer Fahrt: nur dieses Rad, nur was gerade neu fällig wurde."""
    from app_maintenance.api.services import get_new_component_warnings

    now = now or timezone.now()
    profile = bike.athlete
    local = local_time(profile, now)
    state = notice_state(profile)
    if state.sent_on == local.date():
        return False
    has_device = profile.push_subscriptions.exists()
    if has_device and not AWAKE_HOURS[0] <= local.hour < AWAKE_HOURS[1]:
        # Ein Abgleich um Mitternacht weckt niemanden, der Morgen holt es nach.
        return False
    warnings = get_new_component_warnings(profile, bike=bike)
    if not warnings:
        return False
    with reader(profile):
        due = DueNotice(warnings, [], after_ride=True)
        return _deliver(
            profile, state, local.date(), due, tip=None, allow_push=has_device
        )


def run_morning(now: datetime | None = None) -> int:
    """
    Alle, bei denen gerade Morgen ist und die heute noch nicht dran waren. Läuft jede Stunde.
    Ein Fehler bei einem Profil hält die anderen nicht auf.
    """
    now = now or timezone.now()
    zones = [
        zone
        for zone in reachable().order_by().values_list("timezone", flat=True).distinct()
        if is_morning(local_time(Profile(timezone=zone), now))
    ]
    sent = 0
    for profile in reachable().filter(timezone__in=zones):
        today = local_time(profile, now).date()
        state = notice_state(profile)
        if state.checked_on == today:
            continue
        NoticeState.objects.filter(pk=state.pk).update(checked_on=today)
        try:
            sent += morning_notice(profile, now)
        except Exception:
            logger.exception("Nachricht am Morgen für Profil %s", profile.pk)
    return sent
