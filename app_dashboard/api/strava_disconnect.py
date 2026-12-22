"""
Strava trennen: über die API bezogene Daten löschen, den Verschleiß-Stand behalten.

Stravas API Policy verlangt, beim Trennen alle über die API bezogenen Daten zu löschen
(und das schriftlich zu bestätigen). Das sind die Fahrten mit `source=strava`. Was der
Nutzer selbst erfasst hat — im Radcomputer, als Datei, von Hand — bleibt, auch wenn es
inzwischen auf Strava liegt; nur die Verknüpfung entfällt.

Die km jedes Teils werden aber live aus den Fahrten gezählt. Ohne Vorkehrung fielen
Kette und Reifen nach dem Trennen auf fast null zurück. Deshalb **vor** dem Löschen,
je Teil und Intervall, der Unterschied „alle Fahrten" gegen „ohne Strava-Fahrten":

- Gesamt-km → `Component.prior_km` (dieselbe Vorgeschichte wie bei einem gebraucht
  gekauften Teil),
- km seit der letzten Prüfung → `ComponentCheck.carried_km` (der Status rechnet ab
  der Prüfung; ohne Übertrag würde eine fällige Kette wieder grün),
- km seit der letzten Erledigung → `MaintenanceInterval.carried_km`,
- Wetter-km → `Component.prior_weather_km`, seit der Prüfung →
  `ComponentCheck.carried_weather_km`.

Teile mit solchen Überträgen tragen `has_strava_history`: die Zahlen stammen weiter aus
Strava-Daten und dürfen in keinen KI-Text (`strava_policy.py`).

Danach stehen Ampel, km und Wetter-Achse genau wie vorher. Was verloren geht, ist
gewollt: Karten, Verlauf, Jahresbilanz und Gesamt-km des Rads aus diesen Fahrten.
"""

import logging
from dataclasses import dataclass

import requests
from django.db import transaction

from app_auth.models import Profile, StravaConnection
from app_maintenance.api.services import WeatherWearService
from app_maintenance.api.usage import RideLedger, component_km, interval_km_since_done
from app_maintenance.models import Bike, Component, MaintenanceInterval

from ..models import Ride, RideSource, StravaUpload

logger = logging.getLogger("my_app_debug")

STRAVA_DEAUTHORIZE_URL = "https://www.strava.com/oauth/deauthorize"


@dataclass
class DisconnectResult:
    deleted_rides: int
    kept_rides: int


def _ledger(bike_id: int, *, without_strava: bool) -> RideLedger:
    rides = Ride.objects.filter(
        bike_id=bike_id, start_date__isnull=False, distance__isnull=False
    )
    if without_strava:
        rides = rides.exclude(source=RideSource.STRAVA)
    return RideLedger(
        (start, distance / 1000)
        for start, distance in rides.values_list("start_date", "distance")
    )


def freeze_wear_without_strava(profile: Profile) -> None:
    """Überträge bilden, als wären die Strava-Fahrten schon weg — siehe Moduldoku."""
    for bike in Bike.objects.filter(athlete=profile):
        if not Ride.objects.filter(bike=bike, source=RideSource.STRAVA).exists():
            continue
        everything = _ledger(bike.pk, without_strava=False)
        remaining = _ledger(bike.pk, without_strava=True)

        components = Component.objects.filter(slot__bike=bike).prefetch_related(
            "periods", "checks"
        )
        for component in components:
            lost = component_km(component, everything) - component_km(
                component, remaining
            )
            if lost > 0:
                component.prior_km = round((component.prior_km or 0.0) + lost, 1)
                component.has_strava_history = True
                component.save(update_fields=["prior_km", "has_strava_history"])
            latest_check = component.checks.first()
            if latest_check is not None:
                since = latest_check.baseline_moment()
                lost_since = component_km(component, everything, since) - component_km(
                    component, remaining, since
                )
                if lost_since > 0:
                    latest_check.carried_km = round(
                        (latest_check.carried_km or 0.0) + lost_since, 1
                    )
                    latest_check.save(update_fields=["carried_km"])

        intervals = (
            MaintenanceInterval.objects.filter(bike=bike)
            .select_related("assembly")
            .prefetch_related("assembly__periods")
        )
        for interval in intervals:
            lost = interval_km_since_done(
                interval, everything
            ) - interval_km_since_done(interval, remaining)
            if lost <= 0:
                continue
            baseline = interval.km_baseline()
            carried = (
                interval.carried_km_now()
            )  # Übertrag einer anderen Baseline verfällt
            interval.carried_km = round(carried + lost, 1)
            interval.carried_km_baseline = baseline
            interval.save(update_fields=["carried_km", "carried_km_baseline"])


def disconnect_strava(
    profile: Profile, *, revoke_at_strava: bool = True
) -> DisconnectResult:
    """
    Trennt Strava vom Konto. `revoke_at_strava=False`, wenn Strava selbst die Trennung
    gemeldet hat (Webhook nach Widerruf) — dann ist dort nichts mehr zu widerrufen.
    """
    connection = StravaConnection.objects.filter(profile=profile).first()
    if connection is not None and revoke_at_strava:
        _revoke(connection)

    bikes = list(Bike.objects.filter(athlete=profile))
    # Wetter-km erst vollständig, dann merken: die Differenz nach dem Löschen wird
    # Vorgeschichte (`prior_weather_km`), damit die Wetter-Achse stehen bleibt.
    for bike in bikes:
        WeatherWearService.recompute_bike(bike)
    weather_before = dict(
        Component.objects.filter(slot__bike__athlete=profile).values_list(
            "pk", "weather_wear_km"
        )
    )

    # Dasselbe seit der letzten Prüfung — daran hängt die Wetter-Ampel.
    since_check_before = {
        component.pk: component.weather_wear_km
        - (check.checked_at_weather_wear_km or 0.0)
        for component in Component.objects.filter(
            slot__bike__athlete=profile, weather_wear_km__isnull=False
        ).prefetch_related("checks")
        if (check := component.checks.first()) is not None
    }

    with transaction.atomic():
        Profile.objects.select_for_update().filter(pk=profile.pk).first()
        freeze_wear_without_strava(profile)

        strava_rides = Ride.objects.filter(athlete=profile, source=RideSource.STRAVA)
        deleted = strava_rides.count()
        strava_rides.delete()
        kept = Ride.objects.filter(athlete=profile, strava_id__isnull=False).update(
            strava_id=None
        )
        StravaUpload.objects.filter(ride__athlete=profile).delete()
        Bike.objects.filter(athlete=profile).update(strava_bike_id=None)
        StravaConnection.objects.filter(profile=profile).delete()

        for bike in bikes:
            WeatherWearService.recompute_bike(bike)
        for component in Component.objects.filter(slot__bike__athlete=profile):
            before = weather_before.get(component.pk)
            if before is None or component.weather_wear_km is None:
                continue
            lost = before - component.weather_wear_km
            if lost > 0.05:
                component.prior_weather_km = round(
                    (component.prior_weather_km or 0.0) + lost, 1
                )
                component.weather_wear_km = before
                component.save(update_fields=["prior_weather_km", "weather_wear_km"])
            if component.pk in since_check_before:
                _carry_weather_since_check(component, since_check_before[component.pk])

    logger.info(
        "Strava von Profil %s getrennt: %s Fahrten gelöscht, %s entknüpft.",
        profile.pk,
        deleted,
        kept,
    )
    return DisconnectResult(deleted_rides=deleted, kept_rides=kept)


def _carry_weather_since_check(component: Component, since_check_km: float) -> None:
    """Hält die Wetter-km seit der letzten Prüfung fest, wie sie vor dem Löschen waren."""
    check = component.checks.first()
    if check is None or component.weather_wear_km is None:
        return
    since = check.baseline_moment()
    ridden = sum(
        km
        for start, km in WeatherWearService.weighted_rides(component)
        if start >= since
    )
    check.carried_weather_km = round(max(since_check_km - ridden, 0.0), 1)
    check.checked_at_weather_wear_km = round(
        component.weather_wear_km - since_check_km, 1
    )
    check.save(update_fields=["carried_weather_km", "checked_at_weather_wear_km"])


def _revoke(connection: StravaConnection) -> None:
    """Widerruft den Zugriff auch bei Strava — sonst stünde die App dort weiter als erlaubt."""
    try:
        requests.post(
            STRAVA_DEAUTHORIZE_URL,
            data={"access_token": connection.access_token},
            timeout=10,
        )
    except requests.RequestException:
        # Lokal wird trotzdem getrennt; die Tokens sind danach weg.
        logger.warning(
            "Strava-Widerruf für Profil %s fehlgeschlagen.", connection.profile_id
        )
