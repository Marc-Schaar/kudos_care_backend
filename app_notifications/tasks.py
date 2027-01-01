import logging

from celery import shared_task
from django.utils.translation import gettext as _

from core.region import reader

from .daily import after_ride_notice, run_morning
from .services import send_templated_email

logger = logging.getLogger("my_app_debug")


@shared_task
def send_welcome_email_task(profile_id: int):
    """
    Verschickt die Willkommens-E-Mail. Wird sowohl automatisch bei Erstanmeldung
    ausgeloest (siehe app_auth/api/views.py::StravaAuthCallbackView) als auch manuell
    ueber die Admin-Action "Willkommens-E-Mail senden" auf Profile.
    """
    from django.utils import timezone

    from app_auth.models import Profile

    try:
        profile = Profile.objects.select_related("user", "strava").get(pk=profile_id)
    except Profile.DoesNotExist:
        logger.warning(
            "send_welcome_email_task: Profil %s existiert nicht mehr.", profile_id
        )
        return f"Profil {profile_id} nicht gefunden."

    with reader(profile):
        sent = send_templated_email(
            profile,
            subject=_("Willkommen bei Kudos Care"),
            template_name="emails/welcome.html",
            context={"strava_connected": profile.has_strava},
        )
    if sent:
        profile.welcome_email_sent_at = timezone.now()
        profile.save(update_fields=["welcome_email_sent_at"])
    return f"Willkommens-Mail fuer Profil {profile_id}: {'gesendet' if sent else 'nicht gesendet'}."


@shared_task
def check_component_warnings_for_bike(bike_id: int):
    """
    Event-getriggerter Task: wird direkt nach jeder erfolgreichen
    recompute_weather_wear_for_bike-Ausfuehrung angestossen (siehe
    app_maintenance/api/tasks.py), meldet also unmittelbar nach einer Fahrt, wenn dieses
    eine Bike dadurch eine neu warn/critical gewordene Komponente hat. Hatte der Tag schon
    eine Nachricht, holt der nächste Morgen es nach (siehe daily.py).
    """
    from app_maintenance.models import Bike

    try:
        bike = Bike.objects.select_related("athlete__user").get(pk=bike_id)
    except Bike.DoesNotExist:
        logger.warning(
            "check_component_warnings_for_bike: Bike %s existiert nicht mehr.", bike_id
        )
        return f"Bike {bike_id} nicht gefunden."

    sent = after_ride_notice(bike)
    return f"Bike {bike_id}: Nachricht {'verschickt' if sent else 'nicht noetig'}."


@shared_task
def send_morning_notices():
    """
    Jede Stunde per Beat: die eine Nachricht des Tages für alle, bei denen gerade Morgen
    ist (siehe daily.py).
    """
    return f"{run_morning()} Nachricht(en) verschickt."
