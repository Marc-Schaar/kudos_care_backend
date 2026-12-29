import time

from django.core.management.base import BaseCommand

from app_dashboard.api.services import WeatherService
from app_dashboard.api.wind import (
    average_headwind,
    compute_ride_wind,
    get_filtered_weather,
)
from app_dashboard.models import Ride


class Command(BaseCommand):
    help = (
        "Berechnet weather_data (Gegenwind-Zeitverlauf, Durchschnitt und die neu "
        "mitgespeicherte Windrichtung) fuer bereits importierte Fahrten neu, auf Basis "
        "der gespeicherten GPS-Streams. Noetig, weil aeltere Fahrten mit einer einzigen "
        "Start-Ziel-Gerade statt abschnittsweise berechnet wurden — und weil ohne "
        "wind_direction_10m in weather_data die Karte nur den groben Fallback zeigt."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Nur anzeigen, welche Fahrten aktualisiert wuerden, ohne zu speichern.",
        )
        parser.add_argument(
            "--pause",
            type=float,
            default=0.0,
            help="Sekunden Pause je Fahrt, um die Limits von Open-Meteo einzuhalten.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        pause = options["pause"]

        # Auch Fahrten ohne GPS-Stream: ihr Wetter (Regen, Temperatur) hängt nicht am
        # Stream, und es lag bis zum Zeitzonen-Fix ebenso daneben wie bei allen anderen
        # (siehe WeatherService.get_historical_weather). Der Wind fällt für sie auf die
        # Start-Ziel-Gerade zurück, wie beim Import.
        rides = Ride.objects.filter(
            start_latlng__isnull=False,
            indoor="",
            athlete__weather_consent_at__isnull=False,
        ).select_related("streams", "athlete")

        updated = 0
        skipped = 0

        for ride in rides:
            if not ride.start_date:
                skipped += 1
                continue

            lat = ride.start_latlng.coords[1]
            lon = ride.start_latlng.coords[0]
            start_date = ride.start_date.strftime("%Y-%m-%d")

            weather_info = WeatherService.get_historical_weather(lat, lon, start_date)
            if not weather_info:
                skipped += 1
                self.stdout.write(
                    f"Ride {ride.id}: keine Wetterdaten erhalten, uebersprungen."
                )
                continue

            stream = getattr(ride, "streams", None)
            stream_data = (
                {
                    "latlng": {"data": stream.latlngs},
                    "time": {"data": stream.time_series},
                }
                if stream
                else {}
            )

            segments, _wind_source = compute_ride_wind(
                ride, (weather_info or {}).get("hourly") or {}, stream_data
            )
            avg_headwind = average_headwind(segments)
            new_weather_data = {
                **get_filtered_weather(ride, weather_info, segments),
                "avg_headwind": avg_headwind,
            }

            old_avg = (ride.weather_data or {}).get("avg_headwind")

            if dry_run:
                self.stdout.write(
                    f"[dry-run] Ride {ride.id} ({ride.name}): "
                    f"avg_headwind {old_avg} -> {avg_headwind}"
                )
            else:
                # Scheitert der Abruf, bleibt ein schon gespeicherter Wert erhalten.
                ride_rain = WeatherService.get_ride_rain(
                    ride, lat, lon, stream_data
                ) or (ride.weather_data or {}).get("ride_rain")
                if ride_rain:
                    new_weather_data["ride_rain"] = ride_rain
                ride.weather_data = new_weather_data
                ride.save(update_fields=["weather_data"])
                # RideStream.avg_headwind spiegelt denselben Wert und lief bisher
                # beim Backfill auseinander — hier mitziehen.
                if stream:
                    stream.avg_headwind = avg_headwind
                    stream.save(update_fields=["avg_headwind"])
                self.stdout.write(
                    f"Ride {ride.id} ({ride.name}): avg_headwind {old_avg} -> {avg_headwind}"
                )

            updated += 1
            if pause:
                time.sleep(pause)

        self.stdout.write(
            self.style.SUCCESS(
                f"{updated} Fahrten aktualisiert, {skipped} uebersprungen."
            )
        )
