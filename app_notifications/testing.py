"""Hilfen für Tests rund um die Nachricht am Morgen."""

from datetime import datetime, time
from zoneinfo import ZoneInfo

from app_maintenance.api.services import get_new_component_warnings

from .daily import DueNotice, run_morning
from .models import NoticeState

BERLIN = ZoneInfo("Europe/Berlin")


def at_nine(day=None) -> datetime:
    """9 Uhr in Berlin: Morgen an jedem Wochentag."""
    day = day or datetime.now(BERLIN).date()
    return datetime.combine(day, time(9), BERLIN)


def next_morning() -> int:
    """Ein neuer Morgen: niemand hatte heute schon eine Nachricht."""
    NoticeState.objects.update(sent_on=None, checked_on=None)
    return run_morning(at_nine())


def already_told(profile) -> None:
    """Was jetzt schon fällig ist, hat der Nutzer schon gehört."""
    DueNotice(get_new_component_warnings(profile), [], after_ride=False).mark_sent()
