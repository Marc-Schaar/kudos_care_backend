"""
Der Verlauf eines Rads: was wann in der Werkstatt passiert ist, neueste zuerst.

Gebaut aus dem, was ohnehin gespeichert wird; ein eigenes Ereignis-Log gibt es nicht.
Bewusst **nicht** aus den `ComponentUsagePeriod`s eines Teils: die beginnen und enden
auch bei jedem Laufradwechsel (das Teil bleibt auf dem Laufrad, nur der Satz wechselt),
als "eingebaut/ausgebaut" stünden dann Ereignisse da, die nie stattgefunden haben.
Der Wechsel selbst steht einmal da, als Aufziehen/Abziehen des Satzes.

Die Einträge sind Daten, keine Sätze: wie "Kette geprüft, noch 70 %" formuliert wird,
entscheidet der Client.

Ein Tausch ist **ein** Eintrag: ausgemustert und eingebaut am selben Tag im selben Platz
steht als "installed" mit `replaces`, das Ausmustern entfällt. Es bleibt bewusst bei
"installed" statt einer neuen Art, damit ein älterer Client den Eintrag weiter versteht.

`on_time` sagt, ob der Eintrag entstand, als es passierte, oder erst später aus dem
Gedächtnis. Im Rad-Pass (`api/bike_pass.py`) ist das der Unterschied zwischen einem
geführten und einem nachgereichten Wartungsheft.
"""

from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime
from typing import Literal, TypedDict

from django.utils import timezone

from ..models import (
    AssemblyStatus,
    Bike,
    BikeAssembly,
    Component,
    GroupKind,
    MaintenanceLog,
)
from .usage import RideLedger, component_km

EventKind = Literal[
    "installed",  # Teil eingebaut (erster Einbau)
    "retired",  # Teil ausgemustert
    "checked",  # Teil geprüft und freigegeben
    "done",  # Pflege erledigt
    "mounted",  # Laufradsatz aufgezogen
    "parked",  # Laufradsatz abgezogen, liegt im Keller
    "assembly_retired",  # Baugruppe ausgemustert
    "handed_over",  # Das Rad hat über den Rad-Pass den Besitzer gewechselt
]

#: So viele Tage nach dem Ereignis gilt ein Eintrag noch als gleich gemacht.
ON_TIME_DAYS = 2

#: Reihenfolge am selben Tag, neueste Handlung zuerst: wer an einem Tag einen Satz
#: aufzieht und dabei Teile einbaut, liest oben den Satz, darunter die Teile.
_SAME_DAY_ORDER: dict[str, int] = {
    "handed_over": -1,
    "assembly_retired": 0,
    "retired": 1,
    "parked": 2,
    "mounted": 3,
    "installed": 4,
    "checked": 5,
    "done": 6,
}


class ReplacedPart(TypedDict):
    """Das alte Teil bei einem Tausch und was es geschafft hat."""

    label: str
    #: Gefahrene km samt denen vor der Erfassung. None = unbekannt (`Component.km_gap_at`).
    km: float | None
    #: Dasselbe für das Teil, das davor in diesem Platz ausgemustert wurde.
    previous_km: float | None


class HistoryEvent(TypedDict):
    date: date
    kind: EventKind
    #: Das Ding, um das es geht: Teil, Pflege oder Baugruppe.
    title: str
    #: Wo es sitzt (Baugruppe), leer wenn das Ding selbst die Baugruppe ist.
    where: str
    assembly_id: int | None
    condition_pct: int | None
    note: str
    #: Der Platz ("Kette") und das Produkt darin ("KMC X11"), nur bei Teilen.
    part: str
    product: str
    #: Beim Ausmustern: was das Teil geschafft hat.
    km: float | None
    replaces: ReplacedPart | None
    #: Gleich eingetragen (siehe Moduldoku)? None = lässt sich nicht sagen.
    on_time: bool | None


def _day(moment: datetime) -> date:
    return (
        timezone.localtime(moment).date()
        if timezone.is_aware(moment)
        else moment.date()
    )


def on_time(day: date, created_at: datetime | None) -> bool | None:
    """
    In beide Richtungen: liegt das Datum deutlich nach dem Anlegen, wurde es später
    verschoben.
    """
    if created_at is None:
        return None
    return abs((_day(created_at) - day).days) <= ON_TIME_DAYS


def _event(
    day: date,
    kind: EventKind,
    title: str,
    where: str = "",
    assembly_id: int | None = None,
    condition_pct: int | None = None,
    note: str = "",
    component: Component | None = None,
    km: float | None = None,
    replaces: ReplacedPart | None = None,
    created_at: datetime | None = None,
) -> HistoryEvent:
    return {
        "date": day,
        "kind": kind,
        "title": title,
        "where": where,
        "assembly_id": assembly_id,
        "condition_pct": condition_pct,
        "note": note,
        "part": component.slot.display_name if component else "",
        "product": (
            f"{component.brand} {component.model_name}".strip() if component else ""
        ),
        "km": km,
        "replaces": replaces,
        "on_time": on_time(day, created_at),
    }


def _replacements(components: list[Component]) -> dict[int, Component]:
    """
    Neues Teil (Id) → altes Teil: am selben Tag im selben Platz ausgemustert und
    eingebaut. Wer an einem Tag zweimal tauscht (A → B → C), bekommt beide Paare in der
    Reihenfolge, in der die Teile angelegt wurden.
    """
    installed: dict[tuple[int, date], list[Component]] = defaultdict(list)
    for component in components:
        if component.installed_at:
            installed[component.slot_id, component.installed_at].append(component)

    pairs: dict[int, Component] = {}
    for old in components:
        if not old.retired_at:
            continue
        for new in installed[old.slot_id, old.retired_at]:
            if new.id > old.id and new.id not in pairs:
                pairs[new.id] = old
                break
    return pairs


def _previous_retired(components: list[Component]) -> dict[int, Component]:
    """Ausgemustertes Teil (Id) → das davor in demselben Platz ausgemusterte."""
    retired = sorted(
        (c for c in components if c.retired_at), key=lambda c: (c.retired_at, c.id)
    )
    last: dict[int, Component] = {}
    previous: dict[int, Component] = {}
    for component in retired:
        if component.slot_id in last:
            previous[component.id] = last[component.slot_id]
        last[component.slot_id] = component
    return previous


def bike_history(
    bike: Bike, may_show_km: Callable[[Component], bool] = lambda component: True
) -> list[HistoryEvent]:
    """
    Alle Ereignisse eines Rads, neueste zuerst. Die Zahl der Queries hängt nicht
    an der Menge. `may_show_km` lässt die km einzelner Teile weg (Rad-Pass).
    """
    events: list[HistoryEvent] = []

    components = list(
        Component.objects.filter(slot__bike=bike)
        .select_related("slot__template", "slot__assembly__group")
        .prefetch_related("checks", "periods")
        .order_by("id")
    )
    ledger = RideLedger.for_bike(bike.pk)

    def lifetime_km(component: Component) -> float | None:
        if component.km_gap_at is not None or not may_show_km(component):
            return None
        return round(component_km(component, ledger) + (component.prior_km or 0.0), 1)

    replaced_by = _replacements(components)
    replaced_ids = {old.id for old in replaced_by.values()}
    previous = _previous_retired(components)

    for component in components:
        assembly = component.slot.assembly
        where = assembly.display_name if assembly else ""
        assembly_id = assembly.id if assembly else None
        if component.installed_at:
            replaces: ReplacedPart | None = None
            if old := replaced_by.get(component.id):
                before = previous.get(old.id)
                replaces = {
                    "label": old.label,
                    "km": lifetime_km(old),
                    "previous_km": lifetime_km(before) if before else None,
                }
            events.append(
                _event(
                    component.installed_at,
                    "installed",
                    component.label,
                    where,
                    assembly_id,
                    component=component,
                    replaces=replaces,
                    created_at=component.created_at,
                )
            )
        if component.retired_at and component.id not in replaced_ids:
            events.append(
                _event(
                    component.retired_at,
                    "retired",
                    component.label,
                    where,
                    assembly_id,
                    component=component,
                    km=lifetime_km(component),
                )
            )
        for check in component.checks.all():
            events.append(
                _event(
                    check.checked_at,
                    "checked",
                    component.label,
                    where,
                    assembly_id,
                    condition_pct=check.condition_pct,
                    note=check.note,
                    component=component,
                    created_at=check.created_at,
                )
            )

    logs = MaintenanceLog.objects.filter(interval__bike=bike).select_related(
        "interval__assembly__group"
    )
    for log in logs:
        assembly = log.interval.assembly
        events.append(
            _event(
                log.done_at,
                "done",
                log.interval.display_label,
                assembly.display_name if assembly else "",
                assembly.id if assembly else None,
                note=log.note,
                created_at=log.created_at,
            )
        )

    assemblies = (
        BikeAssembly.objects.filter(bike=bike)
        .select_related("group")
        .prefetch_related("periods")
    )
    for assembly in assemblies:
        # Aufziehen/Abziehen nur bei echten Baugruppen (Laufradsätze). Ein Bereich wie
        # "Bremse hinten" hat zwar auch Zeiträume, aber man zieht ihn nicht am Stück ab.
        if assembly.group.kind == GroupKind.ASSEMBLY:
            for period in assembly.periods.all():
                events.append(
                    _event(
                        _day(period.started_at),
                        "mounted",
                        assembly.display_name,
                        assembly_id=assembly.id,
                        created_at=period.created_at,
                    )
                )
                ended = period.ended_at
                # Das Ende, an dem ausgemustert wurde, steht schon als "ausgemustert" da.
                if ended is None or (
                    assembly.status == AssemblyStatus.RETIRED
                    and assembly.retired_at == _day(ended)
                ):
                    continue
                events.append(
                    _event(
                        _day(ended),
                        "parked",
                        assembly.display_name,
                        assembly_id=assembly.id,
                    )
                )
        if assembly.status == AssemblyStatus.RETIRED and assembly.retired_at:
            events.append(
                _event(
                    assembly.retired_at,
                    "assembly_retired",
                    assembly.display_name,
                    assembly_id=assembly.id,
                )
            )

    for day in bike.handovers:
        events.append(_event(date.fromisoformat(day), "handed_over", ""))

    # Zwei stabile Sortierungen: erst die Reihenfolge am selben Tag, dann das Datum.
    events.sort(key=lambda event: _SAME_DAY_ORDER[event["kind"]])
    events.sort(key=lambda event: event["date"], reverse=True)
    return events
