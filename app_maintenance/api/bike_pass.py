"""
Der Rad-Pass: was ein Käufer über ein Rad wissen will, aus den Wartungsdaten gebaut.

Gelesen wird er ohne Konto, von jedem mit dem Link. Deshalb gilt strenger als sonst:

- **Keine Person.** Weder Name des Verkäufers noch Notizen, Fahrten, Orte oder Uhrzeiten.
  Die Rahmennummer nur mit ihren letzten vier Zeichen.
- **Nichts aus Strava oder Wahoo** (`partner_policy.py`, „An Dritte"). Die km und die Ampel eines Teils
  stehen nur da, wenn in seinen Zeiten am Rad keine Fahrt von dort liegt. Sonst bleibt, was
  der Besitzer selbst weiß: Teil, Datum, Messwert der letzten Prüfung. Den Kilometerstand
  des Rads kann der Verkäufer von Hand angeben, er heißt dann auch so.
- **Nur behaupten, was belegt ist.** `km` ist `None` statt 0, wenn es unbekannt ist, und
  jeder Eintrag sagt, ob er gleich oder später gemacht wurde (`history.on_time`).
"""

from datetime import date
from typing import TypedDict

from django.utils import timezone

from app_dashboard.api.partner_policy import OwnRides
from app_dashboard.api.road_wetness import ride_wetness
from app_dashboard.models import PARTNER_SOURCES, Ride

from ..measurement import MeasureKind
from ..models import (
    Bike,
    BikeAssembly,
    BikePass,
    Component,
    ComponentCheck,
    ComponentSlot,
    ComponentStatus,
    MaintenanceInterval,
)
from .history import bike_history, on_time
from .serializers import compute_wear
from .usage import RideLedger, component_km, ride_clock_now

#: Darunter sagt „davon nass" nichts über das Rad, sondern über fehlende Wetterdaten.
MIN_WEATHER_SHARE = 0.8


class Segment(TypedDict):
    """Ein Teil in seinem Platz, von wann bis wann. `end` None = noch da."""

    product: str
    start: date
    end: date | None
    km: float | None


def pass_sheet(bike: Bike, bike_pass: BikePass) -> dict:
    """Alles, was auf dem Pass steht. Die Zahl der Queries hängt nicht an den Teilen."""
    own = OwnRides(bike)
    ledger = RideLedger.for_bike(bike.pk)
    with_cellar = bike_pass.with_cellar
    all_assemblies = list(
        BikeAssembly.objects.filter(bike=bike)
        .select_related("group")
        .order_by("group__sort_order", "group__name", "id")
    )
    assemblies = [
        assembly
        for assembly in all_assemblies
        if assembly.is_active or (with_cellar and assembly.is_parked)
    ]
    place_of = _places_of(all_assemblies)
    # Laufende Nummern statt Ids: der Pass verrät nicht, wie groß die Datenbank ist.
    keys = {a.pk: f"p{number}" for number, a in enumerate(assemblies, start=1)}
    keys[None] = "rest"
    slots = list(
        ComponentSlot.objects.filter(bike=bike)
        .select_related("template", "assembly__group")
        .prefetch_related("components__periods", "components__checks")
    )
    intervals = list(
        MaintenanceInterval.objects.filter(bike=bike)
        .select_related("template", "assembly__group")
        .prefetch_related("assembly__periods", "logs")
    )

    def same_spot(slot: ComponentSlot) -> list[ComponentSlot]:
        """Derselbe Platz samt dem der ausgemusterten Baugruppen davor."""
        return [
            other
            for other in slots
            if other.template_id == slot.template_id
            and place_of.get(other.assembly_id) == place_of.get(slot.assembly_id)
        ]

    def place(assembly: BikeAssembly | None) -> dict:
        assembly_id = assembly.pk if assembly else None
        key = keys[assembly_id]
        parts = [
            part
            for slot in slots
            if slot.assembly_id == assembly_id
            and (part := _part(slot, same_spot(slot), own, ledger, with_cellar))
            is not None
        ]
        care = [
            _care(interval, own, ledger)
            for interval in intervals
            if interval.assembly_id == assembly_id
        ]
        return {
            "key": key,
            # Für Fremde zählt, wo es sitzt. Der eigene Name („Alu vorne“) steht daneben.
            "title": assembly.group.label if assembly else "",
            "label": _own_name(assembly),
            "category": assembly.group.category if assembly else "other",
            "position": assembly.group.position if assembly else "",
            "in_cellar": bool(assembly and assembly.is_parked),
            "parts": [
                {"key": f"{key}-{n}", **part} for n, part in enumerate(parts, start=1)
            ],
            "care": [
                {"key": f"{key}-c{n}", **row} for n, row in enumerate(care, start=1)
            ],
        }

    places = [place(assembly) for assembly in assemblies]
    places.append(place(None))
    places = [p for p in places if p["parts"] or p["care"]]

    events = _events(
        bike, own, {old: keys[new] for old, new in place_of.items() if new in keys}
    )
    dated = [event for event in events if event["on_time"] is not None]
    return {
        "title": bike_pass.shown_title,
        "bike_type": bike.bike_type,
        "bike_type_display": bike.get_bike_type_display(),
        "brakes": bike.brakes,
        "frame_number_end": bike.frame_number[-4:],
        "as_of": ride_clock_now().date(),
        "since": min(
            [event["date"] for event in events] or [_local_day(bike.created_at)]
        ),
        "kept_since": _local_day(bike.created_at),
        "declared_km": bike_pass.declared_km,
        "declared_at": bike_pass.declared_at,
        "recorded": _recorded(bike),
        #: Es gibt Fahrten, die hier nicht mitzählen dürfen. Nennt weder Zahl noch km.
        "incomplete": not own.only_own,
        "places": places,
        "events": events,
        "entries": {
            "total": len(dated),
            "on_time": sum(1 for event in dated if event["on_time"]),
        },
        "handovers": bike.handovers,
    }


def _places_of(assemblies: list[BikeAssembly]) -> dict[int | None, int | None]:
    """
    Zu welchem Platz am Rad gehört was in einer Baugruppe geschah? Ein ausgemustertes
    Laufrad zählt zu dem, das seinen Platz übernommen hat: für den Käufer ist beides
    „Laufrad hinten". Hat ihn keins übernommen, steht es beim Rad selbst (`None`).
    """
    active = {a.group_id: a.pk for a in assemblies if a.is_active}
    return {
        None: None,
        **{a.pk: active.get(a.group_id) if a.is_retired else a.pk for a in assemblies},
    }


def _own_name(assembly: BikeAssembly | None) -> str:
    if assembly is None or assembly.display_name == assembly.group.label:
        return ""
    return assembly.display_name


def _local_day(moment) -> date:
    return timezone.localtime(moment).date()


# ── Teile ────────────────────────────────────────────────────────────────────────


def _part(
    slot: ComponentSlot,
    spot: list[ComponentSlot],
    own: OwnRides,
    ledger: RideLedger,
    with_cellar: bool,
) -> dict | None:
    mounted = slot.mounted_component
    spares = [
        component
        for component in slot.components.all()
        if with_cellar and component.status == ComponentStatus.SPARE
    ]
    if mounted is None and not spares:
        return None
    return {
        "name": slot.display_name,
        "category": slot.template.category,
        "position": slot.template.position,
        "mounted": _state(mounted, own, ledger) if mounted else None,
        "spares": [_state(component, own, ledger) for component in spares],
        "segments": _segments(spot, own, ledger, with_cellar),
        "checks": [
            {"date": check.checked_at, **_reading(check)}
            for other in spot
            for component in other.components.all()
            for check in component.checks.all()
        ],
    }


def _product(component: Component) -> str:
    return f"{component.brand} {component.model_name}".strip()


def _state(component: Component, own: OwnRides, ledger: RideLedger) -> dict:
    """Ein Teil, wie es heute ist. Dieselbe Rechnung wie in der App (`compute_wear`)."""
    knows = own.knows_part(component)
    if not knows:
        # Nur im Speicher: rechnet den Status so, als wären die km unbekannt.
        component.km_gap_at = ride_clock_now()
    wear = compute_wear(component, ledger)
    check = component.checks.first()
    return {
        "product": _product(component),
        "since": component.installed_at,
        "status": wear["warn_status_overall"],
        "km": None if wear["km_gap"] else wear["wear_km"],
        "basis": wear["wear_basis"],
        "last_check": {"date": check.checked_at, **_reading(check)} if check else None,
    }


def _reading(check: ComponentCheck) -> dict:
    """
    Was bei einer Prüfung wirklich gemessen wurde. „Kettenlehre unter 0,5" ergibt zwar
    ein Prozent, aber aus den km der App gerechnet, nicht aus der Messung.
    """
    derived = check.measure_kind == MeasureKind.CHAIN_WEAR and not check.measure_value
    return {
        "measure_kind": check.measure_kind,
        "measure_value": check.measure_value,
        "condition_pct": None if derived else check.condition_pct,
        "on_time": on_time(check.checked_at, check.created_at),
    }


def _segments(
    spot: list[ComponentSlot], own: OwnRides, ledger: RideLedger, with_cellar: bool
) -> list[Segment]:
    """
    Welches Teil wann in diesem Platz war, ältestes zuerst. Die Zeiträume eines Teils enden
    auch, wenn nur das Laufrad in den Keller geht; solange danach kein anderes Teil kam,
    ist es hier derselbe Abschnitt.
    """
    components = [
        component
        for slot in spot
        for component in slot.components.all()
        if with_cellar or component.status != ComponentStatus.SPARE
    ]
    runs: list[tuple[Component, date, date | None]] = []
    periods = sorted(
        (
            (period, component)
            for component in components
            for period in component.periods.all()
        ),
        key=lambda pair: (pair[0].started_at, pair[0].pk),
    )
    for period, component in periods:
        end = period.ended_at.date() if period.ended_at else None
        if runs and runs[-1][0] is component:
            runs[-1] = (component, runs[-1][1], end)
        else:
            runs.append((component, period.started_at.date(), end))

    seen: set[int] = set()
    segments: list[Segment] = []
    for index, (component, start, end) in enumerate(runs):
        last = index == len(runs) - 1
        known = component.km_gap_at is None and own.knows_part(component)
        km = None
        if known and component.pk not in seen:
            # Die km gehören dem Teil, nicht dem Abschnitt: sie stehen einmal.
            km = round(component_km(component, ledger) + (component.prior_km or 0.0), 1)
        seen.add(component.pk)
        segments.append(
            {
                "product": _product(component),
                "start": start,
                "end": None if last and component.is_mounted else end,
                "km": km,
            }
        )
    return segments


# ── Pflege ───────────────────────────────────────────────────────────────────────


def _care(interval: MaintenanceInterval, own: OwnRides, ledger: RideLedger) -> dict:
    if not own.knows_interval(interval):
        interval.km_gap_at = ride_clock_now()  # nur im Speicher, siehe `_state`
    return {
        "name": interval.display_label,
        "status": interval.status(ledger),
        "last_done": interval.last_done_at,
        "interval_km": interval.interval_km,
        "interval_days": interval.interval_days,
        "km_since": (
            None if interval.km_is_unknown() else interval.km_since_done(ledger)
        ),
        "done": [
            {"date": log.done_at, "on_time": on_time(log.done_at, log.created_at)}
            for log in interval.logs.all()
        ],
    }


# ── Verlauf und Kilometer ────────────────────────────────────────────────────────


def _events(bike: Bike, own: OwnRides, place_of: dict[int | None, str]) -> list[dict]:
    """
    Der Verlauf ohne Notizen: die schreibt man für sich, nicht für Fremde. Was zu einem
    Satz gehört, der nicht mitverkauft wird, fehlt (`place_of`).
    """
    events = []
    for event in bike_history(bike, may_show_km=own.knows_part):
        if event["assembly_id"] not in place_of:
            continue
        events.append(
            {
                "date": event["date"],
                "kind": event["kind"],
                "place": (
                    None
                    if event["kind"] == "handed_over"
                    else place_of[event["assembly_id"]]
                ),
                "title": event["title"],
                "where": event["where"],
                "part": event["part"],
                "product": event["product"],
                "km": event["km"],
                "replaces": event["replaces"],
                "on_time": event["on_time"],
            }
        )
    return events


def _recorded(bike: Bike) -> dict | None:
    """
    Gefahrene km aus eigenen Aufzeichnungen und wie viel davon nass war. Ohne Datum und
    Anzahl der Fahrten: daraus ließe sich ablesen, wann jemand unterwegs war.
    """
    rides = Ride.objects.filter(bike=bike, distance__gt=0).exclude(
        source__in=PARTNER_SOURCES
    )
    total = wet = with_weather = 0.0
    for ride in rides.only(
        "distance", "weather_data", "start_date", "elapsed_time", "indoor"
    ).iterator(chunk_size=200):
        km = ride.distance / 1000
        total += km
        if ride.indoor:
            with_weather += km  # auf der Rolle bleibt es trocken
            continue
        wetness = ride_wetness(ride.weather_data, ride.start_date, ride.elapsed_time)
        if wetness is not None:
            with_weather += km
            wet += km * wetness["wet_share"]
    if not total:
        return None
    knows_weather = with_weather >= total * MIN_WEATHER_SHARE
    return {
        "km": round(total),
        "wet_km": round(wet) if knows_weather else None,
    }
