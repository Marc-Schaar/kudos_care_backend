"""
Kalibriert das **Regengewicht** einer Kategorie aus den Prüfungen der Nutzer.

Modell: verbraucht % = s × Σ km × Multiplikator(w) / Katalog-Lebensdauer. `w` ist das
gesuchte Regengewicht und gilt für alle, `s` das Tempo des einzelnen Teils (Fahrer,
Gelände, Marke) und streut um einen Mittelwert je Vorlage. Beides muss zusammen geschätzt
werden, sonst hält die Rechnung einen kräftigen Fahrer für schlechtes Wetter. `s` wird
herausintegriert, `w` auf einem Gitter abgesucht und zum gültigen Wert hingezogen.

Nur Regen: Hitze, Kälte und Wind wirken zu selten und zu schwach, um sie aus geschätzten
Zuständen abzulesen. Die Formel bleibt `WeatherWearCalculator`.

Wessen Daten zählen: nur Nutzer mit `calibration_consent_at`, und **keine Teile mit
Fahrten von Strava oder Wahoo** (`component_has_partner_data`). Gespeichert werden nur Summen.

Ein Lauf ändert nichts. Wirksam wird er mit `apply_run()` (Aktion im Admin), zurück geht
es mit `roll_back_run()`.
"""

from __future__ import annotations

import copy
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import numpy as np
from django.db import transaction
from django.utils import timezone

from app_dashboard.api.partner_policy import component_has_partner_data
from app_maintenance.models import (
    Bike,
    CalibrationRun,
    CalibrationStatus,
    Component,
    ComponentCategory,
    ComponentSlot,
    WarnLevel,
    WeatherSensitivityCoefficient,
)

from .life import LIFE_SPREAD, MEASURE_ERROR, MIN_EXPOSURE_PCT
from .serializers import compute_wear
from .services import (
    MAX_MULTIPLIER,
    WeatherWearCalculator,
    WeatherWearService,
    coefficient_for,
)
from .usage import RideLedger

CATEGORIES = (ComponentCategory.DRIVETRAIN, ComponentCategory.BRAKES)

# Wann ein Lauf ein Vorschlag werden darf. In der Simulation streut die Schätzung bei
# 300 Teilen noch um etwa ±0,2.
MIN_COMPONENTS = 300
MIN_PROFILES = 100
MAX_STD_ERROR = 0.2
MIN_HOLDOUT_GAIN = 2.0
MIN_CHANGE = 0.05
MAX_STEP = 0.2
# Damit einzelne Vielfahrer nicht alle anderen überstimmen.
MAX_PARTS_PER_PROFILE = 5
# Ohne Wetter rechnet eine Fahrt wie eine trockene; zu viele davon verfälschen.
MIN_WEATHER_COVERAGE = 0.95
ECHO_TOLERANCE_PCT = 2.0
# Wie weit die Daten das gültige Gewicht verschieben dürfen, ohne sehr viele zu sein.
PRIOR_SPREAD = 0.5
FOLDS = 5

RAIN_GRID = np.round(np.arange(0.0, 2.0001, 0.05), 2)
SPEED_GRID = np.exp(np.linspace(-1.2, 1.2, 49))


class CalibrationError(Exception):
    """Der Lauf lässt sich in diesem Zustand nicht freigeben oder zurücknehmen."""


@dataclass
class PartData:
    """Ein Teil mit seinen Fahrten und Prüfungen, auf das reduziert, was die Rechnung braucht."""

    profile_id: int
    template_id: int
    warn_km: float
    km: np.ndarray
    # Multiplikator ohne Regen, und Regenfaktor je Fahrt (road_wetness).
    base: np.ndarray
    rain: np.ndarray
    # Je Prüfung: wie viele Fahrten davor lagen, abgelesener Verbrauch, Messfehler.
    cutoffs: list[int] = field(default_factory=list)
    used: list[float] = field(default_factory=list)
    errors: list[float] = field(default_factory=list)
    echoed: int = 0


def _load_part(
    component: Component, coeff: WeatherSensitivityCoefficient
) -> PartData | None:
    checks = sorted(
        (c for c in component.checks.all() if c.consumed_pct is not None),
        key=lambda c: c.baseline_moment(),
    )
    if not checks or component_has_partner_data(component):
        return None

    # Regengewicht 1 liefert den nackten Regenfaktor. Der Tretlager-Aufschlag kommt
    # obendrauf und ist nicht das, was hier gesucht wird.
    probe = copy.copy(coeff)
    probe.rain_sensitivity = 1.0
    fixed_rain = (
        coefficient_for(component, coeff).rain_sensitivity - coeff.rain_sensitivity
    )

    starts, km, base, rain, known_km = [], [], [], [], 0.0
    for ride in WeatherWearService.rides_of(component).order_by("start_date"):
        detail = WeatherWearCalculator.ride_multiplier_detail(
            ride.weather_data, probe, ride.start_date, ride.elapsed_time
        )
        parts, seen = detail["contributions"], detail["conditions"]
        distance = ride.distance / 1000
        # Auf der Rolle gibt es kein Wetter, das ist also bekannt und nicht unbekannt.
        measured = (seen["precipitation"], seen["temperature"], seen["wind_speed"])
        if ride.indoor or None not in measured:
            known_km += distance
        starts.append(ride.start_date)
        km.append(distance)
        rain.append(parts["rain"])
        base.append(
            1.0
            + parts["heat"]
            + parts["cold"]
            + parts["wind"]
            + fixed_rain * parts["rain"]
        )
    if not km or known_km < MIN_WEATHER_COVERAGE * sum(km):
        return None

    template = component.slot.template
    data = PartData(
        profile_id=component.slot.bike.athlete_id,
        template_id=template.pk,
        warn_km=template.warn_km,
        km=np.array(km),
        base=np.array(base),
        rain=np.array(rain),
    )
    for check in checks:
        moment = check.baseline_moment()
        cutoff = sum(start < moment for start in starts)
        if data.km[:cutoff].sum() / data.warn_km * 100 < MIN_EXPOSURE_PCT:
            continue
        data.cutoffs.append(cutoff)
        data.used.append(check.consumed_pct)
        data.errors.append(MEASURE_ERROR[check.measure_kind])
        if (
            check.shown_wear_pct is not None
            and abs(check.shown_wear_pct - check.consumed_pct) <= ECHO_TOLERANCE_PCT
        ):
            data.echoed += 1
    return data if data.cutoffs else None


def collect_parts(coeff: WeatherSensitivityCoefficient) -> list[PartData]:
    components = (
        Component.objects.filter(
            slot__template__category=coeff.category,
            slot__template__is_system=True,
            slot__template__warn_km__gt=0,
            slot__bike__athlete__calibration_consent_at__isnull=False,
            checks__measure_kind__in=list(MEASURE_ERROR),
            # Unbekannte Vorgeschichte: dieselben km bedeuten dann etwas anderes.
            prior_km__isnull=True,
            prior_weather_km__isnull=True,
            km_gap_at__isnull=True,
        )
        .distinct()
        .select_related("slot__template", "slot__bike")
        .prefetch_related("checks", "periods")
        .order_by("-pk")
    )
    per_profile: Counter[int] = Counter()
    parts = []
    for component in components.iterator(chunk_size=200):
        athlete_id = component.slot.bike.athlete_id
        if per_profile[athlete_id] >= MAX_PARTS_PER_PROFILE:
            continue
        part = _load_part(component, coeff)
        if part is not None:
            per_profile[athlete_id] += 1
            parts.append(part)
    return parts


def log_likelihood(part: PartData, rain_grid: np.ndarray) -> np.ndarray:
    """Tabelle [Regengewicht, mittleres Tempo]: wie gut beides zu diesem Teil passt."""
    multiplier = np.clip(
        part.base + rain_grid[:, None] * part.rain, 1.0, MAX_MULTIPLIER
    )
    exposure = np.concatenate(
        [np.zeros((len(rain_grid), 1)), np.cumsum(part.km * multiplier, axis=1)], axis=1
    )
    error = np.array(part.errors)
    x = exposure[:, part.cutoffs] / part.warn_km * 100 / error
    y = np.array(part.used) / error
    xx, xy, yy = (x**2).sum(1)[:, None], (x @ y)[:, None], float(y @ y)

    mean = SPEED_GRID[None, :]
    variance = (LIFE_SPREAD * mean) ** 2
    residual = yy - 2 * mean * xy + mean**2 * xx
    projected = xy - mean * xx
    spread = 1 + variance * xx
    return -0.5 * (residual - variance * projected**2 / spread + np.log(spread))


@dataclass
class Fit:
    rain: float
    std_error: float
    holdout_gain: float


def fit_rain(parts: list[PartData], current: float) -> Fit:
    grid = np.unique(np.append(RAIN_GRID, current))
    prior = -0.5 * ((grid - current) / PRIOR_SPREAD) ** 2
    tables = [log_likelihood(part, grid) for part in parts]

    def by_template(selected: list[int]) -> dict[int, np.ndarray]:
        sums: dict[int, np.ndarray] = {}
        for i in selected:
            key = parts[i].template_id
            sums[key] = sums.get(key, 0) + tables[i]
        return sums

    def profile(sums: dict[int, np.ndarray]) -> np.ndarray:
        return prior + sum(table.max(axis=1) for table in sums.values())

    curve = profile(by_template(list(range(len(parts)))))
    weights = np.exp(curve - curve.max())
    # Das Gitter ist durch `current` nicht ganz gleichmäßig.
    weights *= np.gradient(grid)
    weights /= weights.sum()
    mean = float(weights @ grid)
    std_error = math.sqrt(float(weights @ (grid - mean) ** 2))

    # Geprüft wird an Nutzern, nicht an Teilen: zwei Ketten desselben Fahrers sind
    # keine unabhängige Bestätigung.
    folds: dict[int, list[int]] = defaultdict(list)
    order = {pk: i for i, pk in enumerate(sorted({p.profile_id for p in parts}))}
    for i, part in enumerate(parts):
        folds[order[part.profile_id] % FOLDS].append(i)
    now = int(np.argmin(np.abs(grid - current)))
    gain = 0.0
    for held_out in folds.values():
        skip = set(held_out)
        train = by_template([i for i in range(len(parts)) if i not in skip])
        if not train:
            continue
        best = int(profile(train).argmax())
        for i in held_out:
            sums = train.get(parts[i].template_id)
            if sums is None:
                continue
            gain += float(
                tables[i][best, sums[best].argmax()]
                - tables[i][now, sums[now].argmax()]
            )
    return Fit(rain=mean, std_error=std_error, holdout_gain=gain)


def calibrate(category: str) -> CalibrationRun:
    """Rechnet einen Lauf und gibt ihn **ungespeichert** zurück."""
    coeff = WeatherSensitivityCoefficient.objects.get(category=category)
    current = coeff.rain_sensitivity
    parts = collect_parts(coeff)
    run = CalibrationRun(
        category=category,
        status=CalibrationStatus.BLOCKED,
        old_rain=current,
        component_count=len(parts),
        profile_count=len({p.profile_id for p in parts}),
        check_count=sum(len(p.cutoffs) for p in parts),
        echoed_count=sum(p.echoed for p in parts),
    )
    blockers = []
    if run.component_count < MIN_COMPONENTS:
        blockers.append(f"{run.component_count} von {MIN_COMPONENTS} Teilen")
    if run.profile_count < MIN_PROFILES:
        blockers.append(f"{run.profile_count} von {MIN_PROFILES} Nutzern")
    if parts:
        fit = fit_rain(parts, current)
        step = min(max(fit.rain - current, -MAX_STEP), MAX_STEP)
        run.estimated_rain = round(fit.rain, 3)
        run.std_error = round(fit.std_error, 3)
        run.holdout_gain = round(fit.holdout_gain, 2)
        run.proposed_rain = round(current + step, 2)
        if fit.std_error > MAX_STD_ERROR:
            blockers.append(f"Unsicherheit ±{fit.std_error:.2f} über ±{MAX_STD_ERROR}")
        if abs(step) < MIN_CHANGE:
            blockers.append("kein nennenswerter Unterschied zum gültigen Gewicht")
        elif fit.holdout_gain < MIN_HOLDOUT_GAIN:
            blockers.append("sagt ungesehene Nutzer nicht besser voraus")
    run.blockers = blockers
    if not blockers:
        run.status = CalibrationStatus.DRAFT
        run.status_changes = preview_status_changes(coeff, run.proposed_rain)
    return run


def _overall(component: Component, ledger: RideLedger) -> str:
    return compute_wear(component, ledger)["warn_status_overall"]


def _mounted(bike: Bike, category: str) -> list[Component]:
    slots = (
        ComponentSlot.objects.on_bike(bike)
        .filter(template__category=category)
        .select_related("template", "bike")
        .prefetch_related("components__periods", "components__checks")
    )
    mounted = []
    for slot in slots:
        component = slot.mounted_component
        if component is not None:
            component.slot = slot
            mounted.append(component)
    return mounted


def preview_status_changes(
    coeff: WeatherSensitivityCoefficient, rain: float
) -> dict[str, int]:
    """Wie viele Ampeln mit dem neuen Gewicht umspringen. Schreibt nichts."""
    proposed = copy.copy(coeff)
    proposed.rain_sensitivity = rain
    changes: Counter[str] = Counter()
    bikes = Bike.objects.filter(slots__template__category=coeff.category).distinct()
    for bike in bikes.iterator():
        ledger = RideLedger.for_bike(bike.pk)
        for component in _mounted(bike, coeff.category):
            # Beide Seiten frisch gerechnet, sonst zählte ein veralteter Stand mit.
            WeatherWearService.project(component, coeff)
            before = _overall(component, ledger)
            WeatherWearService.project(component, proposed)
            after = _overall(component, ledger)
            if before != after:
                changes[f"{before} → {after}"] += 1
    return dict(changes)


def recompute_bike_quietly(bike: Bike, category: str) -> None:
    """Neu rechnen, ohne dass eine nur dadurch umgesprungene Ampel eine Mail auslöst."""
    alerting = (WarnLevel.WARN, WarnLevel.CRITICAL)
    with transaction.atomic():
        ledger = RideLedger.for_bike(bike.pk)
        before = {c.pk: _overall(c, ledger) for c in _mounted(bike, category)}
        WeatherWearService.recompute_bike(bike)
        for component in _mounted(bike, category):
            status = _overall(component, ledger)
            if status != before.get(component.pk):
                component.last_warn_notified_status = (
                    status if status in alerting else ""
                )
                component.save(update_fields=["last_warn_notified_status"])


def _switch(category: str, expected: float, **values) -> None:
    """Setzt das Gewicht, wenn noch das erwartete gilt, und stößt die Neuberechnung an."""
    from .tasks import recompute_after_calibration

    coeff = WeatherSensitivityCoefficient.objects.select_for_update().get(
        category=category
    )
    if not math.isclose(coeff.rain_sensitivity, expected, abs_tol=1e-6):
        raise CalibrationError(
            f"Inzwischen gilt {coeff.rain_sensitivity} statt {expected}."
        )
    for name, value in values.items():
        setattr(coeff, name, value)
    coeff.save()
    transaction.on_commit(lambda: recompute_after_calibration.delay(category))


@transaction.atomic
def apply_run(run: CalibrationRun) -> None:
    run = CalibrationRun.objects.select_for_update().get(pk=run.pk)
    if run.status != CalibrationStatus.DRAFT or run.proposed_rain is None:
        raise CalibrationError("Nur ein offener Vorschlag lässt sich freigeben.")
    coeff = WeatherSensitivityCoefficient.objects.get(category=run.category)
    run.previous_calibrated_at = coeff.last_calibrated_at
    run.previous_sample_count = coeff.calibration_sample_count
    now = timezone.now()
    _switch(
        run.category,
        run.old_rain,
        rain_sensitivity=run.proposed_rain,
        last_calibrated_at=now,
        calibration_sample_count=run.check_count,
    )
    run.status, run.applied_at = CalibrationStatus.APPLIED, now
    run.save()


@transaction.atomic
def roll_back_run(run: CalibrationRun) -> None:
    run = CalibrationRun.objects.select_for_update().get(pk=run.pk)
    if run.status != CalibrationStatus.APPLIED or run.proposed_rain is None:
        raise CalibrationError("Nur ein freigegebener Lauf lässt sich zurücknehmen.")
    _switch(
        run.category,
        run.proposed_rain,
        rain_sensitivity=run.old_rain,
        last_calibrated_at=run.previous_calibrated_at,
        calibration_sample_count=run.previous_sample_count,
    )
    run.status, run.rolled_back_at = CalibrationStatus.ROLLED_BACK, timezone.now()
    run.save()
