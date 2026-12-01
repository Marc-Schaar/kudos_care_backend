"""
Wer Kudos Care vor dem Start von Pro schon genutzt hat, bekommt Pro ein Jahr geschenkt
(`docs/plan-monetarisierung.md`, Abschnitt 3: etwas wegzunehmen, das jemand gerade
benutzt, kostet mehr Vertrauen, als das Abo einbringt). Läuft ab dem Deploy; solange
`BILLING_ENFORCED` aus ist, merkt niemand etwas davon.
"""

from datetime import timedelta

from django.db import migrations
from django.utils import timezone


def grant(apps, schema_editor):
    Profile = apps.get_model("app_auth", "Profile")
    Entitlement = apps.get_model("app_billing", "Entitlement")
    until = timezone.now() + timedelta(days=365)
    Entitlement.objects.bulk_create(
        Entitlement(
            profile_id=profile_id,
            source="grant",
            status="active",
            plan="grant",
            expires_at=until,
            note="Bestandsnutzer: ein Jahr Pro zum Start",
        )
        for profile_id in Profile.objects.values_list("pk", flat=True)
    )


class Migration(migrations.Migration):

    dependencies = [("app_billing", "0001_initial")]

    operations = [migrations.RunPython(grant, migrations.RunPython.noop)]
