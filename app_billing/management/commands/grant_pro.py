"""
Pro verschenken — zum Verkaufsstart an alle Bestandsnutzer, sonst an einzelne Profile.

    python manage.py grant_pro --existing [--days 365] [--dry-run]
    python manage.py grant_pro --profile 12 --profile 15 --days 90 --note "Tester"

Bewusst ein Befehl statt einer Migration: das Geschenkjahr soll ab dem Verkaufsstart
zählen (wenn `BILLING_ENFORCED` eingeschaltet wird), nicht ab dem Deploy des Codes.
Wiederholbar: wer schon ein gültiges Geschenk hat, bekommt kein zweites.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from app_auth.models import Profile
from app_billing.models import Entitlement, EntitlementSource


class Command(BaseCommand):
    help = "Schenkt Profilen Kudos Pro für eine Anzahl Tage."

    def add_arguments(self, parser):
        parser.add_argument("--existing", action="store_true")
        parser.add_argument("--profile", type=int, action="append", default=[])
        parser.add_argument("--days", type=int, default=365)
        parser.add_argument("--note", default="Bestandsnutzer: ein Jahr Pro zum Start")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        if not options["existing"] and not options["profile"]:
            raise CommandError("--existing oder --profile angeben")
        if options["days"] < 1:
            raise CommandError("--days muss positiv sein")

        profiles = Profile.objects.all()
        if not options["existing"]:
            profiles = profiles.filter(pk__in=options["profile"])
        already = set(
            Entitlement.objects.valid()
            .filter(source=EntitlementSource.GRANT)
            .values_list("profile_id", flat=True)
        )
        targets = [
            pk for pk in profiles.values_list("pk", flat=True) if pk not in already
        ]

        if options["dry_run"]:
            self.stdout.write(f"{len(targets)} Profile bekämen Pro (Probelauf).")
            return
        until = timezone.now() + timedelta(days=options["days"])
        Entitlement.objects.bulk_create(
            Entitlement(
                profile_id=pk,
                source=EntitlementSource.GRANT,
                plan="grant",
                expires_at=until,
                note=options["note"][:200],
            )
            for pk in targets
        )
        self.stdout.write(
            f"{len(targets)} Profile haben Pro bis {until:%d.%m.%Y}, "
            f"{len(already)} hatten schon ein Geschenk."
        )
