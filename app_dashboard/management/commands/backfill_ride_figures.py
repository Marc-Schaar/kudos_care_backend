"""
Fahrzeit, Höhenmeter und Leistung für vorhandene eigene Fahrten nachholen
(`api/ride_figures.py`): aus der gespeicherten Originaldatei, sonst aus den Messreihen am
`RideStream`. Kein Aufruf nach außen, füllt nur leere Felder.

Fahrten aus Strava bekommen die Werte beim nächsten „Mit Strava abgleichen“, von Hand
eingetragene haben keine.

    python manage.py backfill_ride_figures [--athlete PROFIL_ID] [--dry-run]
"""

from django.core.management.base import BaseCommand
from django.db.models import Q

from app_dashboard.api.ride_figures import FIELDS, measure
from app_dashboard.api.ride_files import RideFileError, parse_ride_file
from app_dashboard.models import Ride, RideSource


class Command(BaseCommand):
    help = "Holt Fahrzeit, Höhenmeter und Leistung für vorhandene eigene Fahrten nach."

    def add_arguments(self, parser):
        parser.add_argument("--athlete", type=int, default=None)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        rides = (
            Ride.objects.exclude(source__in=[RideSource.STRAVA, RideSource.MANUAL])
            .filter(
                Q(moving_time__isnull=True)
                | Q(ascent_m__isnull=True)
                | Q(avg_watts__isnull=True)
            )
            .select_related("streams")
            .order_by("pk")
        )
        if options["athlete"]:
            rides = rides.filter(athlete_id=options["athlete"])

        updated = unchanged = failed = 0
        for ride in rides.iterator(chunk_size=50):
            try:
                figures = self._figures(ride)
            except (RideFileError, OSError) as exc:
                self.stderr.write(f"Fahrt {ride.pk}: {type(exc).__name__}")
                failed += 1
                continue
            missing = {
                key: figures[key]
                for key in FIELDS
                if figures.get(key) is not None and getattr(ride, key) is None
            }
            if not missing:
                unchanged += 1
                continue
            updated += 1
            if options["dry_run"]:
                self.stdout.write(f"Fahrt {ride.pk}: {missing}")
            else:
                Ride.objects.filter(pk=ride.pk).update(**missing)

        verb = "würden ergänzt" if options["dry_run"] else "ergänzt"
        self.stdout.write(
            f"{updated} {verb}, {unchanged} ohne neue Werte, {failed} fehlgeschlagen."
        )

    def _figures(self, ride: Ride) -> dict:
        if ride.source_file:
            with ride.source_file.open("rb") as handle:
                return parse_ride_file(handle.read(), ride.source_file.name).figures
        stream = getattr(ride, "streams", None)
        if stream is None or not stream.time_series:
            return {}
        return measure(
            stream.time_series,
            distance=stream.distance,
            velocity=stream.velocity,
            altitude=stream.altitude,
            watts=stream.watts,
        )
