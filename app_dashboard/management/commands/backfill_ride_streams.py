"""
Rohdaten für die Aero-Auswertung nachholen: Höhe, Leistung, Tempo, Distanz, Temperatur
an `RideStream` (siehe `api/aero.py`).

- Fahrten aus Radcomputer oder Datei: aus der gespeicherten Originaldatei neu gelesen,
  ohne einen einzigen Aufruf nach außen.
- Strava-Fahrten: Streams neu abgefragt. Strava erlaubt 100 Aufrufe je 15 Minuten und
  1000 am Tag, deshalb `--pause` (Vorgabe 10 s) und `--limit`.

Ohne `--all` nur Fahrten, deren Stream noch keine Höhe hat (also von vor diesen Feldern).
Danach rechnet die Aero-Auswertung beim nächsten Aufruf von selbst neu (Cache-Schlüssel).

    python manage.py backfill_ride_streams [--source file|strava] [--limit N]
                                           [--pause S] [--athlete PROFIL_ID] [--dry-run]
"""

import time

import requests
from django.core.management.base import BaseCommand

from app_dashboard.api.ride_files import RideFileError, parse_ride_file
from app_dashboard.api.services import StravaStreamService, raw_stream_fields
from app_dashboard.models import Ride, RideSource, RideStream


class Command(BaseCommand):
    help = "Holt Höhe, Leistung, Tempo und Temperatur für vorhandene Fahrten nach."

    def add_arguments(self, parser):
        parser.add_argument("--source", choices=["file", "strava"], default=None)
        parser.add_argument("--limit", type=int, default=None)
        parser.add_argument("--pause", type=float, default=10.0)
        parser.add_argument("--athlete", type=int, default=None)
        parser.add_argument("--all", action="store_true")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        rides = Ride.objects.select_related("streams", "athlete").order_by(
            "-start_date"
        )
        if options["athlete"]:
            rides = rides.filter(athlete_id=options["athlete"])
        if not options["all"]:
            rides = rides.exclude(streams__altitude__isnull=False)
        if options["source"] == "file":
            rides = (
                rides.exclude(source=RideSource.STRAVA)
                .filter(source_file__isnull=False)
                .exclude(source_file="")
            )
        elif options["source"] == "strava":
            rides = rides.filter(strava_id__isnull=False, source=RideSource.STRAVA)
        if options["limit"]:
            rides = rides[: options["limit"]]

        done = skipped = failed = 0
        for ride in rides:
            from_file = ride.source != RideSource.STRAVA and ride.source_file
            if options["dry_run"]:
                self.stdout.write(
                    f"Fahrt {ride.pk}: {'Datei' if from_file else 'Strava'}"
                )
                continue
            try:
                stream_data = (
                    self._from_file(ride) if from_file else self._from_strava(ride)
                )
            except (RideFileError, OSError, requests.RequestException) as exc:
                self.stderr.write(f"Fahrt {ride.pk}: {type(exc).__name__}")
                failed += 1
                continue
            if not stream_data or not stream_data.get("latlng"):
                skipped += 1
                continue
            fields = raw_stream_fields(stream_data)
            RideStream.objects.update_or_create(
                ride=ride,
                defaults={
                    "latlngs": stream_data["latlng"]["data"],
                    "time_series": stream_data.get("time", {}).get("data"),
                    **fields,
                },
            )
            done += 1
            if not from_file and options["pause"]:
                time.sleep(options["pause"])

        self.stdout.write(
            f"{done} aktualisiert, {skipped} ohne Stream, {failed} fehlgeschlagen."
        )

    def _from_file(self, ride):
        with ride.source_file.open("rb") as handle:
            content = handle.read()
        return parse_ride_file(content, ride.source_file.name).stream_data()

    def _from_strava(self, ride):
        if not ride.strava_id or not getattr(ride.athlete, "strava_connection", None):
            return None
        return StravaStreamService.fetch_activity_streams(ride.strava_id, ride.athlete)
