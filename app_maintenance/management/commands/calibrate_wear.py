from django.core.management.base import BaseCommand

from app_maintenance.api.calibration import CATEGORIES, calibrate
from app_maintenance.models import CalibrationStatus


class Command(BaseCommand):
    help = (
        "Schätzt das Regengewicht je Kategorie aus den Prüfungen der Nutzer, die "
        "zugestimmt haben. Speichert einen Kalibrierungslauf; am Verschleiß ändert sich "
        "erst etwas, wenn ein Vorschlag im Admin freigegeben wird."
    )

    def add_arguments(self, parser):
        parser.add_argument("--category", choices=[c.value for c in CATEGORIES])
        parser.add_argument(
            "--dry-run", action="store_true", help="Nur ausgeben, Lauf nicht speichern."
        )

    def handle(self, *args, **options):
        chosen = options["category"]
        for category in [chosen] if chosen else CATEGORIES:
            run = calibrate(category)
            if not options["dry_run"]:
                run.save()
            self.stdout.write(
                f"{run.get_category_display()}: {run.component_count} Teile, "
                f"{run.profile_count} Nutzer, {run.check_count} Prüfungen "
                f"({run.echoed_count} wiederholen die Zahl der App)"
            )
            if run.estimated_rain is not None:
                self.stdout.write(
                    f"  Regen: gültig {run.old_rain}, geschätzt {run.estimated_rain} "
                    f"±{run.std_error}, Vorschlag {run.proposed_rain}, "
                    f"Gewinn bei ungesehenen Nutzern {run.holdout_gain}"
                )
            if run.status == CalibrationStatus.DRAFT:
                self.stdout.write(
                    self.style.SUCCESS("  Vorschlag, Freigabe im Admin. Ampeln:")
                )
                for change, count in run.status_changes.items():
                    self.stdout.write(f"    {change}: {count}")
            else:
                self.stdout.write(f"  Kein Vorschlag: {'; '.join(run.blockers)}")
