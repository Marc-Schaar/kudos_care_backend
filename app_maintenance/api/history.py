"""
Der Verlauf eines Rads: was wann in der Werkstatt passiert ist, neueste zuerst.

Gebaut aus dem, was ohnehin gespeichert wird; ein eigenes Ereignis-Log gibt es nicht.
Bewusst **nicht** aus den `ComponentUsagePeriod`s eines Teils: die beginnen und enden
auch bei jedem Laufradwechsel (das Teil bleibt auf dem Laufrad, nur der Satz wechselt),
als "eingebaut/ausgebaut" stünden dann Ereignisse da, die nie stattgefunden haben.
Der Wechsel selbst steht einmal da, als Aufziehen/Abziehen des Satzes.

Die Einträge sind Daten, keine Sätze: wie "Kette geprüft, noch 70 %" formuliert wird,
entscheidet der Client.
"""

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

EventKind = Literal[
    "installed",  # Teil eingebaut (erster Einbau)
    "retired",  # Teil ausgemustert
    "checked",  # Teil geprüft und freigegeben
    "done",  # Pflege erledigt
    "mounted",  # Laufradsatz aufgezogen
    "parked",  # Laufradsatz abgezogen, liegt im Keller
    "assembly_retired",  # Baugruppe ausgemustert
]

#: Reihenfolge am selben Tag, neueste Handlung zuerst: wer an einem Tag einen Satz
#: aufzieht und dabei Teile einbaut, liest oben den Satz, darunter die Teile.
_SAME_DAY_ORDER: dict[str, int] = {
    "assembly_retired": 0,
    "retired": 1,
    "parked": 2,
    "mounted": 3,
    "installed": 4,
    "checked": 5,
    "done": 6,
}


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


def _day(moment: datetime) -> date:
    return (
        timezone.localtime(moment).date()
        if timezone.is_aware(moment)
        else moment.date()
    )


def _event(
    day: date,
    kind: EventKind,
    title: str,
    where: str = "",
    assembly_id: int | None = None,
    condition_pct: int | None = None,
    note: str = "",
) -> HistoryEvent:
    return {
        "date": day,
        "kind": kind,
        "title": title,
        "where": where,
        "assembly_id": assembly_id,
        "condition_pct": condition_pct,
        "note": note,
    }


def bike_history(bike: Bike) -> list[HistoryEvent]:
    """Alle Ereignisse eines Rads, neueste zuerst. Vier Queries, unabhängig von der Menge."""
    events: list[HistoryEvent] = []

    components = (
        Component.objects.filter(slot__bike=bike)
        .select_related("slot__template", "slot__assembly__group")
        .prefetch_related("checks")
    )
    for component in components:
        assembly = component.slot.assembly
        where = assembly.display_name if assembly else ""
        assembly_id = assembly.id if assembly else None
        if component.installed_at:
            events.append(
                _event(
                    component.installed_at,
                    "installed",
                    component.label,
                    where,
                    assembly_id,
                )
            )
        if component.retired_at:
            events.append(
                _event(
                    component.retired_at, "retired", component.label, where, assembly_id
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
                log.interval.label,
                assembly.display_name if assembly else "",
                assembly.id if assembly else None,
                note=log.note,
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

    # Zwei stabile Sortierungen: erst die Reihenfolge am selben Tag, dann das Datum.
    events.sort(key=lambda event: _SAME_DAY_ORDER[event["kind"]])
    events.sort(key=lambda event: event["date"], reverse=True)
    return events
