"""
Was mit Fahrten von Strava und Wahoo nicht geht: keine KI, und nichts davon an Dritte.

**Strava.** Die API Policy (gültig ab 1. Juni 2026, §5.3) verbietet, Strava-Daten „directly
or indirectly“ in den Betrieb einer KI-Anwendung zu geben, ausdrücklich auch als
„ingestion into a context window“, und erstreckt das auf alles daraus Abgeleitete „in any
form“. Eine Einwilligung des Nutzers ändert daran nichts. Betroffen sind damit nicht nur
Fahrten aus Strava, sondern auch die Zahlen, die aus ihnen entstehen: die km und der
Wetter-Verschleiß eines Teils, sein Status, der Zustand eines Rads. **An Dritte** darf gar
nichts davon (§2.3, §5.10, §6.2): „displayed or disclosed … only to that user“, auch dann
nicht, wenn der Nutzer selbst auf „Teilen“ drückt.

**Wahoo.** Das API Agreement (gelesen am 01.01.2027) nennt KI nicht, verbietet aber in §6,
Wahoo Data an Dritte zu geben, „even if your Developer Applications' users consents“, und in
§7 das Zusammenfassen über Nutzer hinweg. Ein KI-Anbieter ist so ein Dritter, und der
Rad-Pass ist öffentlich. Also gilt dasselbe wie bei Strava, mit zwei Unterschieden:

- das Bild der Fahrt (`ride_picture.py`) entsteht im Browser des Besitzers; was er damit tut,
  entscheidet er selbst (§7 erlaubt das mit „prior express consent of that user“). Stravas
  Regeln lassen auch das nicht zu, daher `strava_sharing_response()` nur dort;
- das Wetter am Startpunkt braucht wie bei jeder Fahrt die Einwilligung des Nutzers und
  steht in der Datenschutzerklärung. Diese beiden Wege nennt §6 als Ausnahme.

Partnerdaten sind, was über die API kam, also Fahrten aus `PARTNER_SOURCES`. Eine im
Radcomputer aufgezeichnete Fahrt bleibt eigene Datenlage, auch wenn sie danach zu Strava
hochgeladen wurde (`strava_id` gesetzt): ihre Werte stammen nicht von Strava.

Trennt jemand die Verbindung, sind die Fahrten weg, ihre km stecken aber in `prior_km` der
Teile. Das ist weiter Abgeleitetes: `Component.has_partner_history` hält die Sperre.

Wer etwas öffentlich macht (Rad-Pass, geteilte Bilder), fragt deshalb `OwnRides`, welche
Zahlen ohne Partnerdaten auskommen, und lässt die übrigen weg.

Die Prüfung steht **vor** dem Cache: ein gespeicherter KI-Text zu solchen Daten ist selbst
abgeleitet und wird nicht mehr ausgeliefert. Migration `app_maintenance/0033` hat die
vorhandenen gelöscht.

Die Codes heißen weiter `strava_…`: die Store-Apps, die schon draußen sind, kennen sie so.
"""

from __future__ import annotations

from bisect import bisect_left
from typing import TYPE_CHECKING, Iterable

from django.db.models import Q
from django.utils.translation import gettext_lazy
from rest_framework import status
from rest_framework.response import Response

from app_dashboard.models import PARTNER_SOURCES, Ride

if TYPE_CHECKING:
    from app_maintenance.models import Bike, Component, MaintenanceInterval

NO_AI_CODE = "strava_data_no_ai"

NO_AI_MESSAGE = gettext_lazy(
    "Zu Fahrten, die über Strava oder Wahoo kommen, erlauben deren Regeln keine KI-Texte. "
    "Die berechneten Zahlen bleiben."
)

STRAVA_SHARING_CODE = "strava_data_private"

STRAVA_SHARING_MESSAGE = gettext_lazy(
    "Diese Fahrt kommt von Strava. Stravas Regeln erlauben nicht, sie von hier aus mit "
    "anderen zu teilen."
)

Window = tuple  # (start | None, end | None), wie in app_maintenance/api/usage.py


def no_ai_response() -> Response:
    return Response(
        {"error": NO_AI_MESSAGE, "code": NO_AI_CODE},
        status=status.HTTP_403_FORBIDDEN,
    )


def strava_sharing_response() -> Response:
    """Nichts aus Strava geht an andere, auch nicht mit Einwilligung (API Policy §5.10)."""
    return Response(
        {"error": STRAVA_SHARING_MESSAGE, "code": STRAVA_SHARING_CODE},
        status=status.HTTP_403_FORBIDDEN,
    )


def ride_from_partner(ride: Ride) -> bool:
    return ride.source in PARTNER_SOURCES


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


def partner_rides_in(bike_id: int, windows: Iterable[Window]) -> bool:
    """Liegt in einem der Zeiträume eine Fahrt von Strava oder Wahoo auf diesem Rad?"""
    window_q = _windows_q(windows)
    if window_q is None:
        return False
    return (
        Ride.objects.filter(bike_id=bike_id, source__in=PARTNER_SOURCES)
        .filter(window_q)
        .exists()
    )


def component_has_partner_data(component: "Component") -> bool:
    from app_maintenance.api.usage import component_windows

    return component.has_partner_history or partner_rides_in(
        component.slot.bike_id, component_windows(component)
    )


def components_have_partner_data(
    bike: "Bike", components: Iterable["Component"]
) -> bool:
    """Für Berichte über mehrere Teile: eine Query für alle Zeiträume zusammen."""
    from app_maintenance.api.usage import component_windows

    windows: list[Window] = []
    for component in components:
        if component.has_partner_history:
            return True
        windows.extend(component_windows(component))
    return partner_rides_in(bike.pk, windows)


class OwnRides:
    """
    Welche km eines Rads ohne Fahrten von Strava und Wahoo zustande kamen, also auch andere
    sehen dürfen. Eine Query je Rad, danach O(log n) je Teil.
    """

    def __init__(self, bike: "Bike"):
        from app_maintenance.models import Component

        self._partner_starts = list(
            Ride.objects.filter(
                bike=bike, source__in=PARTNER_SOURCES, start_date__isnull=False
            )
            .order_by("start_date")
            .values_list("start_date", flat=True)
        )
        #: Nach dem Trennen stecken die km in Überträgen, auch denen der Intervalle.
        self._has_history = Component.objects.filter(
            slot__bike=bike, has_partner_history=True
        ).exists()

    @property
    def only_own(self) -> bool:
        return not self._partner_starts and not self._has_history

    def free_of_partners(self, windows: Iterable[Window]) -> bool:
        for start, end in windows:
            low = 0 if start is None else bisect_left(self._partner_starts, start)
            high = (
                len(self._partner_starts)
                if end is None
                else bisect_left(self._partner_starts, end)
            )
            if high > low:
                return False
        return True

    def knows_part(self, component: "Component") -> bool:
        from app_maintenance.api.usage import component_windows

        return not component.has_partner_history and self.free_of_partners(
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
        return self.free_of_partners(clip_windows(windows, interval.km_baseline()))
