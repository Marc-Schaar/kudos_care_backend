"""
Wann die Startseite nach dem Wetter fragt.

„Nicht jetzt" gilt 30 Tage, dann fragt sie genau einmal wieder und danach nie mehr. Wer
zugestimmt und widerrufen hat, wird nicht noch einmal gefragt. Ob schon eine Fahrt da ist,
weiß die Startseite selbst.
"""

from datetime import timedelta

from django.utils import timezone

from app_auth.consent import has_weather_consent
from app_auth.models import Profile

ASK_AGAIN_AFTER = timedelta(days=30)
MAX_PROMPTS = 2


def should_ask_for_weather(profile: Profile) -> bool:
    if has_weather_consent(profile) or profile.weather_prompts_declined >= MAX_PROMPTS:
        return False
    declined_at = profile.weather_prompt_declined_at
    return declined_at is None or timezone.now() - declined_at >= ASK_AGAIN_AFTER


def decline_weather(profile: Profile) -> None:
    """Zweimal kurz hintereinander getippt (zwei Geräte) zählt als ein Nein."""
    if not should_ask_for_weather(profile):
        return
    profile.weather_prompts_declined += 1
    profile.weather_prompt_declined_at = timezone.now()
    profile.save(
        update_fields=["weather_prompts_declined", "weather_prompt_declined_at"]
    )


def stop_asking_for_weather(profile: Profile) -> None:
    profile.weather_prompts_declined = MAX_PROMPTS
    profile.save(update_fields=["weather_prompts_declined"])
