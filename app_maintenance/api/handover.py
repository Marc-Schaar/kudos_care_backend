"""
Ein Rad übergeben: der Käufer bekommt es samt Geschichte in sein Konto.

**Zwei Schlüssel.** Der Link auf den Pass steht in der Anzeige, den kennt jeder. Übernehmen
kann nur, wer zusätzlich den Übergabe-Schlüssel hat: der Verkäufer zeigt ihn als QR-Code
oder schickt ihn. Er steht nicht in der Datenbank, sondern wird aus ihr und dem
Server-Schlüssel gerechnet (`handover_secret`), gilt `HANDOVER_DAYS` und genau einmal.

**Was mitgeht:** Rad, Baugruppen, Teile samt ausgemusterten, Prüfungen, Pflege. Eine Kopie,
denn die Fahrten bleiben beim Verkäufer, sie zeigen, wo er wohnt. Ihre km stecken danach als
Übertrag in den Teilen, wie beim Trennen von Strava (`ride_removal.py`): die Ampel steht
beim Käufer genau so wie vorher beim Verkäufer.

**Was nicht mitgeht:** Notizen, und jede Zahl, in der eine Fahrt von Strava oder Wahoo steckt
(`partner_policy.py`). Solche Teile kommen ohne km an (`Component.km_gap_at`) und stehen auf
„unbekannt", bis der Käufer sie einmal geprüft hat.

Die Einträge behalten den Tag, an dem sie gemacht wurden: daran hängt, ob sie im nächsten
Pass als gleich eingetragen gelten.
"""

import secrets
from collections.abc import Iterable
from datetime import timedelta
from typing import TypeVar

from django.db import models, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from app_auth.models import Profile
from app_dashboard.api.partner_policy import OwnRides

from ..measurement import MeasureKind
from ..models import (
    AssemblyStatus,
    AssemblyUsagePeriod,
    Bike,
    BikeAssembly,
    BikePass,
    Component,
    ComponentCheck,
    ComponentSlot,
    ComponentStatus,
    ComponentTemplate,
    ComponentUsagePeriod,
    MaintenanceInterval,
    MaintenanceLog,
)
from .services import WeatherWearService
from .usage import RideLedger, component_km, interval_km_since_done, ride_clock_now

HANDOVER_DAYS = 7

M = TypeVar("M", bound=models.Model)


class HandoverError(Exception):
    """`code` geht an den Client, der daraus den Satz macht."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ── Schlüssel ────────────────────────────────────────────────────────────────────


def publish(bike_pass: BikePass) -> None:
    """Den Pass lesbar machen. Nach einer Übergabe oder einem Widerruf mit neuem Link."""
    if bike_pass.token and not bike_pass.handed_over_at:
        return
    bike_pass.token = secrets.token_urlsafe(16)
    bike_pass.published_at = timezone.now()
    bike_pass.handed_over_at = None
    bike_pass.save()


def withdraw(bike_pass: BikePass) -> None:
    bike_pass.token = None
    bike_pass.published_at = None
    close_handover(bike_pass)


def open_handover(bike_pass: BikePass) -> None:
    """Ein offener Schlüssel bleibt gültig: er kann schon verschickt sein."""
    publish(bike_pass)
    if not bike_pass.handover_is_open:
        bike_pass.handover_nonce = secrets.token_hex(16)
    bike_pass.handover_until = timezone.now() + timedelta(days=HANDOVER_DAYS)
    bike_pass.save()


def close_handover(bike_pass: BikePass) -> None:
    bike_pass.handover_nonce = ""
    bike_pass.handover_until = None
    bike_pass.save()


def handover_secret(bike_pass: BikePass) -> str | None:
    if not bike_pass.handover_is_open:
        return None
    return salted_hmac(
        "app_maintenance.handover",
        f"{bike_pass.token}:{bike_pass.handover_nonce}",
        algorithm="sha256",
    ).hexdigest()[:32]


# ── Übernehmen ───────────────────────────────────────────────────────────────────


def claim(token: str, secret: str, buyer: Profile) -> Bike:
    """Übernimmt das Rad ins Konto des Käufers. Der Schlüssel ist danach verbraucht."""
    with transaction.atomic():
        bike_pass = (
            BikePass.objects.select_for_update(of=("self",))
            .select_related("bike")
            .filter(token=token)
            .first()
        )
        if bike_pass is None:
            raise HandoverError("pass_not_found")
        if bike_pass.handed_over_at:
            raise HandoverError("already_handed_over")
        expected = handover_secret(bike_pass)
        if expected is None:
            raise HandoverError("handover_closed")
        if not constant_time_compare(expected, secret):
            raise HandoverError("wrong_secret")
        if bike_pass.bike.athlete_id == buyer.pk:
            raise HandoverError("own_bike")

        taken = copy_bike(bike_pass, buyer)

        seller_bike = bike_pass.bike
        seller_bike.retired = True
        seller_bike.save(update_fields=["retired", "updated_at"])
        bike_pass.handed_over_at = timezone.now()
        close_handover(bike_pass)
    return taken


def copy_bike(bike_pass: BikePass, buyer: Profile) -> Bike:
    source = bike_pass.bike
    # Die Wetter-km auf den neuesten Stand, bevor sie als Übertrag feststehen.
    WeatherWearService.recompute_bike(source)
    return _Copy(source, bike_pass, buyer).run()


class _Copy:
    """
    Kopiert ein Rad Ebene für Ebene. `bulk_create` statt `save()`: das Speichern eines Teils
    oder einer Baugruppe legte sonst selbst einen Nutzungszeitraum an.
    """

    def __init__(self, source: Bike, bike_pass: BikePass, buyer: Profile):
        self.source = source
        self.bike_pass = bike_pass
        self.buyer = buyer
        self.now = ride_clock_now()
        self.own = OwnRides(source)
        self.ledger = RideLedger.for_bike(source.pk)

    def run(self) -> Bike:
        self.bike = Bike.objects.create(
            athlete=self.buyer,
            name=self.bike_pass.shown_title or self.source.get_bike_type_display(),
            bike_type=self.source.bike_type,
            weight_kg=self.source.weight_kg,
            front_brake=self.source.front_brake,
            rear_brake=self.source.rear_brake,
            frame_number=self.source.frame_number,
            handovers=[*self.source.handovers, self.now.date().isoformat()],
        )
        self.templates: dict[int, int] = {}
        assemblies = self._assemblies()
        slots = self._slots(assemblies)
        components = self._components(slots)
        self._links(assemblies, components)
        self._intervals(assemblies)
        return self.bike

    def _insert(self, rows: list[tuple[M, M]]) -> dict[int, M]:
        """
        Legt die Kopien an und gibt alte Id → Kopie zurück. `created_at` setzt Django beim
        Anlegen selbst, deshalb ein zweiter Schritt.
        """
        if not rows:
            return {}
        model = type(rows[0][0])
        manager = model._default_manager
        manager.bulk_create([new for _, new in rows])
        if any(field.name == "created_at" for field in model._meta.concrete_fields):
            for old, new in rows:
                new.created_at = old.created_at
            manager.bulk_update([new for _, new in rows], ["created_at"])
        return {old.pk: new for old, new in rows}

    def _assemblies(self) -> dict[int, BikeAssembly]:
        wanted = [AssemblyStatus.ACTIVE, AssemblyStatus.RETIRED]
        if self.bike_pass.with_cellar:
            wanted.append(AssemblyStatus.PARKED)
        olds = list(
            BikeAssembly.objects.filter(
                bike=self.source, status__in=wanted
            ).prefetch_related("periods", "linked_assemblies", "linked_components")
        )
        copies = self._insert(
            [
                (
                    old,
                    BikeAssembly(
                        bike=self.bike,
                        group_id=old.group_id,
                        name=old.name,
                        installed_at=old.installed_at,
                        retired_at=old.retired_at,
                        status=old.status,
                    ),
                )
                for old in olds
            ]
        )
        self._insert(
            [
                (
                    period,
                    AssemblyUsagePeriod(
                        assembly=copies[old.pk],
                        started_at=period.started_at,
                        ended_at=period.ended_at,
                    ),
                )
                for old in olds
                for period in old.periods.all()
            ]
        )
        self.old_assemblies = olds
        return copies

    def _template(self, template: ComponentTemplate) -> int:
        """Eine eigene Vorlage des Verkäufers bekommt der Käufer als eigene."""
        if template.owner_id is None:
            return template.pk
        if template.pk not in self.templates:
            copy = ComponentTemplate.objects.get(pk=template.pk)
            copy.pk = None
            copy.owner = self.buyer
            copy.notes = ""
            copy.save()
            self.templates[template.pk] = copy.pk
        return self.templates[template.pk]

    def _slots(self, assemblies: dict[int, BikeAssembly]) -> dict[int, ComponentSlot]:
        olds = ComponentSlot.objects.filter(bike=self.source).select_related("template")
        return self._insert(
            [
                (
                    old,
                    ComponentSlot(
                        bike=self.bike,
                        assembly=(
                            assemblies[old.assembly_id] if old.assembly_id else None
                        ),
                        template_id=self._template(old.template),
                        custom_name=old.custom_name,
                    ),
                )
                for old in olds
                if old.assembly_id is None or old.assembly_id in assemblies
            ]
        )

    def _components(self, slots: dict[int, ComponentSlot]) -> dict[int, Component]:
        olds = [
            component
            for component in Component.objects.filter(slot__in=list(slots))
            .select_related("slot__template")
            .prefetch_related("periods", "checks")
            .order_by("id")
            if self.bike_pass.with_cellar or component.status != ComponentStatus.SPARE
        ]
        known = {old.pk: self.own.knows_part(old) for old in olds}
        copies = self._insert(
            [(old, self._component(old, slots, known[old.pk])) for old in olds]
        )
        self._insert(
            [
                (
                    period,
                    ComponentUsagePeriod(
                        component=copies[old.pk],
                        started_at=period.started_at,
                        ended_at=period.ended_at,
                    ),
                )
                for old in olds
                for period in old.periods.all()
            ]
        )
        self._insert(
            [
                (check, self._check(check, old, copies[old.pk], known[old.pk]))
                for old in olds
                for check in old.checks.all()
            ]
        )
        return copies

    def _component(
        self, old: Component, slots: dict[int, ComponentSlot], known: bool
    ) -> Component:
        new = Component(
            slot=slots[old.slot_id],
            brand=old.brand,
            model_name=old.model_name,
            status=old.status,
            installed_at=old.installed_at,
            retired_at=old.retired_at,
            custom_warn_days=old.custom_warn_days,
        )
        if not known:
            new.km_gap_at = self.now
            return new
        ridden = component_km(old, self.ledger)
        new.prior_km = round((old.prior_km or 0.0) + ridden, 1) or None
        new.prior_weather_km = old.weather_wear_km or None
        new.weather_wear_km = old.weather_wear_km
        new.custom_warn_km = old.custom_warn_km
        new.km_gap_at = old.km_gap_at
        return new

    def _check(
        self, old: ComponentCheck, part: Component, copy: Component, known: bool
    ) -> ComponentCheck:
        new = ComponentCheck(
            component=copy,
            checked_at=old.checked_at,
            baseline_at=old.baseline_at,
            condition_pct=old.condition_pct,
            measure_kind=old.measure_kind,
            measure_value=old.measure_value,
            snooze_km=old.snooze_km,
            snooze_days=old.snooze_days,
        )
        if not known:
            if old.measure_kind == MeasureKind.CHAIN_WEAR and not old.measure_value:
                new.condition_pct = None  # aus den km gerechnet, siehe measurement.py
            return new
        since = component_km(part, self.ledger, old.baseline_moment())
        new.carried_km = round((old.carried_km or 0.0) + since, 1)
        if part.weather_wear_km is not None:
            new.checked_at_weather_wear_km = old.checked_at_weather_wear_km
            new.carried_weather_km = round(
                part.weather_wear_km - (old.checked_at_weather_wear_km or 0.0), 1
            )
        return new

    def _links(
        self, assemblies: dict[int, BikeAssembly], components: dict[int, Component]
    ) -> None:
        for old in self.old_assemblies:
            new = assemblies[old.pk]
            new.linked_assemblies.set(_mapped(old.linked_assemblies.all(), assemblies))
            new.linked_components.set(_mapped(old.linked_components.all(), components))

    def _intervals(self, assemblies: dict[int, BikeAssembly]) -> None:
        olds = [
            interval
            for interval in MaintenanceInterval.objects.filter(bike=self.source)
            .select_related("template", "assembly__group")
            .prefetch_related("assembly__periods", "logs")
            if interval.assembly_id is None or interval.assembly_id in assemblies
        ]
        copies = self._insert([(old, self._interval(old, assemblies)) for old in olds])
        self._insert(
            [
                (
                    log,
                    MaintenanceLog(
                        interval=copies[old.pk],
                        done_at=log.done_at,
                        previous_done_at=log.previous_done_at,
                        previous_baseline_at=log.previous_baseline_at,
                    ),
                )
                for old in olds
                for log in old.logs.all()
            ]
        )

    def _interval(
        self, old: MaintenanceInterval, assemblies: dict[int, BikeAssembly]
    ) -> MaintenanceInterval:
        new = MaintenanceInterval(
            bike=self.bike,
            assembly=assemblies[old.assembly_id] if old.assembly_id else None,
            template_id=self._template(old.template) if old.template else None,
            kind=old.kind,
            label=old.label,
            interval_km=old.interval_km,
            interval_days=old.interval_days,
            last_done_at=old.last_done_at,
            km_baseline_at=old.km_baseline_at,
        )
        if not self.own.knows_interval(old):
            new.km_gap_at = self.now
            return new
        new.carried_km = interval_km_since_done(old, self.ledger)
        new.carried_km_baseline = old.km_baseline()
        new.km_gap_at = old.km_gap_at
        return new


def _mapped(olds: Iterable[models.Model], copies: dict[int, M]) -> list[M]:
    return [copies[old.pk] for old in olds if old.pk in copies]
