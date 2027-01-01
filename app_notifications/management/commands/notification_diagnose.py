"""
Warum kommt zu einem Rad keine Nachricht?

Geht dieselben Schritte wie der Durchgang am Morgen (`app_notifications/daily.py`), ohne
etwas zu verschicken oder zu speichern, und sagt je Profil und Rad, an welcher Stelle es
hängenbleibt: keine Adresse, abgeschaltet, nichts fällig, schon gemeldet (Dedupe), zu
wenig Fahrten für eine Vorhersage, Vorhersage schon für dieses Datum verschickt.

Gibt nie eine E-Mail-Adresse aus, nur Profil-Ids — das Log landet in GitHub Actions
(`.github/workflows/notification_diagnose.yml`).

    python manage.py notification_diagnose [--profile ID]
"""

from django.conf import settings
from django.core.management.base import BaseCommand

from app_auth.models import Profile
from app_dashboard.api.services import ride_rhythm
from app_maintenance.api.serializers import compute_wear
from app_maintenance.api.services import (
    _intervals_on_bike,
    get_new_component_warnings,
    get_predicted_unsafe_bikes,
    interval_due,
)
from app_maintenance.api.usage import RideLedger
from app_maintenance.models import Bike, ComponentSlot, WarnLevel
from app_notifications.models import NoticeState

ALERTING = (WarnLevel.WARN, WarnLevel.CRITICAL)


class Command(BaseCommand):
    help = "Zeigt je Profil und Rad, warum (keine) Wartungs-Mail verschickt würde."

    def add_arguments(self, parser):
        parser.add_argument("--profile", type=int, help="Nur dieses Profil.")

    def handle(self, *args, **options):
        out = self.stdout.write
        out(f"EMAIL_BACKEND: {settings.EMAIL_BACKEND}")
        out(f"EMAIL_HOST gesetzt: {bool(getattr(settings, 'EMAIL_HOST', ''))}")
        out(
            "Nachricht am Morgen ab (Ortszeit des Nutzers): "
            f"{settings.MAINTENANCE_EMAIL_CHECK_HOUR} Uhr"
        )
        self._celery(out)

        profiles = Profile.objects.select_related("user").order_by("id")
        if options.get("profile"):
            profiles = profiles.filter(pk=options["profile"])

        for profile in profiles:
            bikes = list(Bike.objects.filter(athlete=profile, retired=False))
            if not bikes:
                continue
            has_email = bool(profile.user and profile.user.email)
            out("")
            out(
                f"== Profil {profile.pk}: Adresse {'ja' if has_email else 'NEIN'}, "
                f"Benachrichtigungen {'an' if profile.email_notifications_enabled else 'AUS'}"
            )
            devices = profile.push_subscriptions.count()
            state = NoticeState.objects.filter(profile=profile).first()
            out(
                f"   Zeitzone {profile.timezone}, {devices} angemeldete Geräte, "
                f"letzte Nachricht: {state.sent_on if state else None}"
            )
            if not devices and not (has_email and profile.email_notifications_enabled):
                out("   -> bekommt gar keine Nachrichten.")

            warnings = get_new_component_warnings(profile)
            predictions = get_predicted_unsafe_bikes(profile)
            out(
                f"   Heute fällig zum Melden: {len(warnings)} Einträge; "
                f"Vorhersage-Mail für {len(predictions)} Rad/Räder."
            )
            for bike in bikes:
                self._bike(out, bike)

    def _celery(self, out):
        try:
            from core.celery import app

            registered = app.control.inspect(timeout=3).registered() or {}
        except Exception as exc:  # Broker nicht erreichbar etc.
            out(f"Celery: Worker nicht abfragbar ({type(exc).__name__}).")
            return
        if not registered:
            out("Celery: KEIN Worker antwortet — dann läuft auch kein Beat-Task.")
            return
        for worker, tasks in registered.items():
            ours = [t for t in tasks if t.startswith("app_notifications.")]
            out(
                f"Celery-Worker {worker}: {len(ours)} Benachrichtigungs-Tasks registriert."
            )
        out(
            "Hinweis: Ob Beat läuft, zeigt `supervisorctl status celery-beat` (siehe Workflow)."
        )

    def _bike(self, out, bike):
        ledger = RideLedger.for_bike(bike.pk)
        rhythm = ride_rhythm(bike)
        out(f"   -- Rad {bike.pk} „{bike.name}“")
        if rhythm is None:
            out("      Vorhersage: keine (zu wenig Fahrten mit diesem Rad).")
        else:
            predicted, km = rhythm.next_ride, rhythm.median_km
            note = (
                " — für diese Vorhersage schon verschickt"
                if bike.predicted_unsafe_notified_for_date == rhythm.next_ride_raw
                else ""
            )
            out(
                f"      Vorhersage: nächste Fahrt {predicted}, ~{round(km or 0)} km{note}."
            )

        rows = []
        slots = (
            ComponentSlot.objects.on_bike(bike)
            .select_related("template")
            .prefetch_related("components__periods", "components__checks")
        )
        for slot in slots:
            comp = slot.mounted_component
            if comp is None:
                continue
            status = compute_wear(comp, ledger)["warn_status_overall"]
            rows.append((slot.display_name, status, comp.last_warn_notified_status))
        for interval in _intervals_on_bike(bike):
            status = interval_due(interval, ledger)["status"]
            rows.append(
                (
                    f"{interval.label} (Pflege)",
                    status,
                    interval.last_warn_notified_status,
                )
            )

        if not rows:
            out("      Keine montierten Teile oder Intervalle.")
            return
        alerting = [r for r in rows if r[1] in ALERTING]
        out(f"      {len(rows)} Teile/Intervalle, davon {len(alerting)} warn/critical:")
        for name, status, notified in alerting:
            if status == notified:
                why = "schon gemeldet, keine neue Mail bis zur Prüfung/Erledigung"
            else:
                why = "würde gemeldet"
            out(f"        {status:8} {name}: {why}")
        unknown = sum(1 for r in rows if r[1] == WarnLevel.UNKNOWN)
        if unknown:
            out(
                f"      {unknown} ohne Datenbasis (unknown), z. B. Intervall nie erledigt."
            )
