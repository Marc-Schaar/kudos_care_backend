"""
Was mit Strava-Daten nicht geht: keine KI, und nichts davon an Dritte.

Stravas API Policy (gültig ab 1. Juni 2026, §5.3) verbietet, Strava-Daten „directly or
indirectly“ in den Betrieb einer KI-Anwendung zu geben, ausdrücklich auch als
„ingestion into a context window“, und erstreckt das auf alles daraus Abgeleitete „in any
form“. Eine Einwilligung des Nutzers ändert daran nichts. Betroffen sind damit nicht nur
Fahrten aus Strava, sondern auch die Zahlen, die aus ihnen entstehen: die km und der
Wetter-Verschleiß eines Teils, sein Status, der Zustand eines Rads.

Strava-Daten sind, was über die API kam, also Fahrten mit `source=strava`. Eine im
Radcomputer aufgezeichnete Fahrt bleibt eigene Datenlage, auch wenn sie danach zu Strava
hochgeladen wurde (`strava_id` gesetzt): ihre Werte stammen nicht von Strava.

Trennt jemand Strava, sind die Fahrten weg, ihre km stecken aber in `prior_km` der
Teile. Das ist weiter Abgeleitetes: `Component.has_strava_history` hält die Sperre.

**An Dritte** darf gar nichts davon (§2.3, §5.10, §6.2): „displayed or disclosed … only to
that user", ausdrücklich auch dann nicht, wenn der Nutzer zustimmt oder selbst auf
„Teilen" drückt. Wer etwas öffentlich macht (Rad-Pass, geteilte Bilder), fragt deshalb
`OwnRides`, welche Zahlen ohne Strava auskommen, und lässt die übrigen weg.

Die Prüfung steht **vor** dem Cache: ein gespeicherter KI-Text zu Strava-Daten ist selbst
abgeleitete Strava-Daten und wird nicht mehr ausgeliefert. Migration
`app_maintenance/0033` hat die vorhandenen gelöscht.
"""

from __future__ import annotations

from bisect import bisect_left
from typing import TYPE_CHECKING, Iterable

from django.db.models import Q
from django.utils.translation import gettext_lazy
from rest_framework import status
from rest_framework.response import Response

from app_dashboard.models import Ride, RideSource

if TYPE_CHECKING:
    from app_maintenance.models import Bike, Component, MaintenanceInterval

STRAVA_DATA_CODE = "strava_data_no_ai"

STRAVA_DATA_MESSAGE = gettext_lazy(
    "Stravas Regeln erlauben keine KI-Texte zu Daten aus Strava. Die berechneten Zahlen "
    "bleiben."
)

STRAVA_SHARING_CODE = "strava_data_private"

STRAVA_SHARING_MESSAGE = gettext_lazy(
    "Diese Fahrt kommt von Strava. Stravas Regeln erlauben nicht, sie von hier aus mit "
    "anderen zu teilen."
)

Window = tuple  # (start | None, end | None), wie in app_maintenance/api/usage.py


def strava_data_response() -> Response:
    return Response(
        {"error": STRAVA_DATA_MESSAGE, "code": STRAVA_DATA_CODE},
        status=status.HTTP_403_FORBIDDEN,
    )


def strava_sharing_response() -> Response:
    """Nichts aus Strava geht an andere, auch nicht mit Einwilligung (API Policy §5.10)."""
    return Response(
        {"error": STRAVA_SHARING_MESSAGE, "code": STRAVA_SHARING_CODE},
        status=status.HTTP_403_FORBIDDEN,
    )


def ride_has_strava_data(ride: Ride) -> bool:
    return ride.source == RideSource.STRAVA


def _windows_q(windows: Iterable[Window]) -> Q | None:
    combined: Q | None = None
    for start, end in windows:
        q = Q()
        if start is not None:
            q &= Q(start_date__gte=start)
        if end is not None:
            q &= Q(start_date__lt=end)
        combined = q if combined is None else combined | q
    return combined


def strava_rides_in(bike_id: int, windows: Iterable[Window]) -> bool:
    """Liegt in einem der Zeiträume eine Fahrt aus Strava auf diesem Rad?"""
    window_q = _windows_q(windows)
    if window_q is None:
        return False
    return (
        Ride.objects.filter(bike_id=bike_id, source=RideSource.STRAVA)
        .filter(window_q)
        .exists()
    )


def component_has_strava_data(component: "Component") -> bool:
    from app_maintenance.api.usage import component_windows

    return component.has_strava_history or strava_rides_in(
        component.slot.bike_id, component_windows(component)
    )


def components_have_strava_data(
    bike: "Bike", components: Iterable["Component"]
) -> bool:
    """Für Berichte über mehrere Teile: eine Query für alle Zeiträume zusammen."""
    from app_maintenance.api.usage import component_windows

    windows: list[Window] = []
    for component in components:
        if component.has_strava_history:
            return True
        windows.extend(component_windows(component))
    return strava_rides_in(bike.pk, windows)


class OwnRides:
    """
    Welche km eines Rads ohne Strava-Fahrten zustande kamen, also auch andere sehen
    dürfen. Eine Query je Rad, danach O(log n) je Teil.
    """

    def __init__(self, bike: "Bike"):
        from app_maintenance.models import Component

        self._strava_starts = list(
            Ride.objects.filter(
                bike=bike, source=RideSource.STRAVA, start_date__isnull=False
            )
            .order_by("start_date")
            .values_list("start_date", flat=True)
        )
        #: Nach „Strava trennen" stecken die km in Überträgen, auch denen der Intervalle.
        self._has_history = Component.objects.filter(
            slot__bike=bike, has_strava_history=True
        ).exists()

    @property
    def only_own(self) -> bool:
        return not self._strava_starts and not self._has_history

    def free_of_strava(self, windows: Iterable[Window]) -> bool:
        for start, end in windows:
            low = 0 if start is None else bisect_left(self._strava_starts, start)
            high = (
                len(self._strava_starts)
                if end is None
                else bisect_left(self._strava_starts, end)
            )
            if high > low:
                return False
        return True

    def knows_part(self, component: "Component") -> bool:
        from app_maintenance.api.usage import component_windows

        return not component.has_strava_history and self.free_of_strava(
            component_windows(component)
        )

    def knows_interval(self, interval: "MaintenanceInterval") -> bool:
        from app_maintenance.api.usage import assembly_windows, clip_windows

        if self._has_history and interval.carried_km_now():
            return False
        windows = (
            assembly_windows(interval.assembly)
            if interval.assembly is not None
            else [(None, None)]
        )
        return self.free_of_strava(clip_windows(windows, interval.km_baseline()))
