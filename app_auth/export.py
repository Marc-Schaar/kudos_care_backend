"""
Datenexport (Art. 20 DSGVO): alles, was zu einem Konto gespeichert ist, als eine JSON-Datei.

`GET /api/auth/export/` liefert die Datei als Download. Sie wird **gestreamt**, Fahrt für
Fahrt: mit GPS-Strecken und Rohdaten-Streams kommen schnell zweistellige Megabyte zusammen,
die nicht am Stück im Speicher liegen sollen.

Die Zeilen entstehen generisch aus den Model-Feldern (`_row()`), damit ein neues Feld ohne
Zutun im Export landet. Was nie hinein darf, steht deshalb in `NEVER_EXPORTED`: Zugangsdaten
(Tokens von Strava und Wahoo, Passwort-Hash), der interne Dateipfad der Originaldatei und der
Geheimtext der gespeicherten Orte (die stehen entschlüsselt dabei).

Strava-Daten gehen hier nur an den Nutzer, dem sie gehören. Das erlaubt Stravas API
Policy ausdrücklich (§2.3).
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterator
from urllib.parse import urlsplit
from uuid import UUID

from django.contrib.gis.geos import GEOSGeometry
from django.db import models
from django.utils import timezone

from app_auth.models import Profile

logger = logging.getLogger(__name__)

FORMAT = "kudos-care-export"
VERSION = 1

NEVER_EXPORTED = {
    "access_token",
    "refresh_token",
    "password",
    "ciphertext",
    "source_file",
}


def _value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, GEOSGeometry):
        return json.loads(value.geojson)
    return value


def _row(obj: models.Model, skip: tuple[str, ...] = ()) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for field in obj._meta.concrete_fields:
        if field.name in NEVER_EXPORTED or field.name in skip:
            continue
        key = field.attname if field.is_relation else field.name
        row[key] = _value(getattr(obj, field.attname))
    return row


def _rows(queryset, skip: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    return [_row(obj, skip) for obj in queryset]


def _places(profile: Profile) -> list[dict[str, Any]]:
    places = []
    for place in profile.saved_places.all():
        try:
            data = place.data
        except Exception:  # nicht entschlüsselbar: überspringen, wie die Orte-Liste
            logger.warning("Export: Ort %s nicht entschlüsselbar", place.pk)
            continue
        places.append({"id": place.pk, "created_at": _value(place.created_at), **data})
    return places


def _devices(profile: Profile) -> list[dict[str, Any]]:
    """
    Angemeldete Geräte. Die volle Adresse und die Schlüssel sind Zugangsdaten zum Gerät,
    deshalb nur, bei welchem Dienst es gemeldet ist.
    """
    return [
        {
            "service": urlsplit(device.endpoint).hostname,
            "created_at": _value(device.created_at),
        }
        for device in profile.push_subscriptions.all()
    ]


def account_data(profile: Profile) -> dict[str, Any]:
    """Alles außer den Fahrten — klein genug für einmal im Speicher."""
    from app_maintenance.models import (
        AssemblyUsagePeriod,
        Bike,
        BikeAssembly,
        BikePass,
        Component,
        ComponentCheck,
        ComponentSlot,
        ComponentTemplate,
        ComponentUsagePeriod,
        MaintenanceInterval,
        MaintenanceLog,
    )
    from app_radcomputer.models import LiveShare, RadcomputerSettings
    from app_wahoo.models import WahooConnection

    user = profile.user
    connection = profile.strava_connection
    assemblies = BikeAssembly.objects.filter(bike__athlete=profile).prefetch_related(
        "linked_assemblies", "linked_components"
    )
    radcomputer = RadcomputerSettings.objects.filter(profile=profile).first()
    wahoo = WahooConnection.objects.filter(profile=profile).first()

    return {
        "format": FORMAT,
        "version": VERSION,
        "exported_at": _value(timezone.now()),
        "account": {
            "username": user.username,
            "email": user.email,
            "date_joined": _value(user.date_joined),
            "last_login": _value(user.last_login),
            "profile": _row(profile, skip=("user",)),
        },
        "strava_connection": (
            _row(connection, skip=("profile",)) if connection is not None else None
        ),
        "wahoo_connection": (
            _row(wahoo, skip=("profile",)) if wahoo is not None else None
        ),
        "bikes": _rows(Bike.objects.filter(athlete=profile)),
        "bike_passes": _rows(
            BikePass.objects.filter(bike__athlete=profile), skip=("handover_nonce",)
        ),
        "assemblies": [
            {
                **_row(assembly),
                "linked_assembly_ids": [a.pk for a in assembly.linked_assemblies.all()],
                "linked_component_ids": [
                    c.pk for c in assembly.linked_components.all()
                ],
            }
            for assembly in assemblies
        ],
        "assembly_usage_periods": _rows(
            AssemblyUsagePeriod.objects.filter(assembly__bike__athlete=profile)
        ),
        "slots": _rows(ComponentSlot.objects.filter(bike__athlete=profile)),
        "components": _rows(Component.objects.filter(slot__bike__athlete=profile)),
        "component_usage_periods": _rows(
            ComponentUsagePeriod.objects.filter(component__slot__bike__athlete=profile)
        ),
        "component_checks": _rows(
            ComponentCheck.objects.filter(component__slot__bike__athlete=profile)
        ),
        "maintenance_intervals": _rows(
            MaintenanceInterval.objects.filter(bike__athlete=profile)
        ),
        "maintenance_logs": _rows(
            MaintenanceLog.objects.filter(interval__bike__athlete=profile)
        ),
        "own_templates": _rows(ComponentTemplate.objects.filter(owner=profile)),
        "radcomputer_settings": (
            _row(radcomputer, skip=("profile",)) if radcomputer is not None else None
        ),
        "saved_places": _places(profile),
        # Ohne Link und Standort: der Link ist ein Schlüssel, der Standort gilt nur unterwegs.
        "live_share": _rows(
            LiveShare.objects.filter(profile=profile),
            skip=("profile", "token", "ciphertext"),
        ),
        "message_devices": _devices(profile),
        "saved_workouts": _rows(profile.saved_workouts.all(), skip=("profile",)),
        "pro_entitlements": _rows(profile.entitlements.all(), skip=("profile",)),
    }


def _ride(ride) -> dict[str, Any]:
    row = _row(ride)
    stream = getattr(ride, "streams", None)
    row["stream"] = _row(stream, skip=("ride",)) if stream is not None else None
    upload = getattr(ride, "strava_upload", None)
    row["strava_upload"] = _row(upload, skip=("ride",)) if upload is not None else None
    return row


def export_chunks(profile: Profile) -> Iterator[str]:
    """Das JSON-Dokument in Stücken: erst das Konto, dann Fahrt für Fahrt."""
    from app_dashboard.models import Ride

    head = json.dumps(account_data(profile), ensure_ascii=False)
    yield head[:-1] + ', "rides": ['
    rides = (
        Ride.objects.filter(athlete=profile)
        .select_related("streams", "strava_upload")
        .order_by("start_date", "pk")
    )
    for index, ride in enumerate(rides.iterator(chunk_size=50)):
        yield ("," if index else "") + json.dumps(_ride(ride), ensure_ascii=False)
    yield "]}"
