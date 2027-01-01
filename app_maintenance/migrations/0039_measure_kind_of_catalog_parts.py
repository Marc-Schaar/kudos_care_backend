"""Kette mit der Lehre, Scheibenbeläge in mm; alles andere bleibt bei den Stufen."""

from django.db import migrations

MEASURE_KINDS = {
    "Kette": "chain_wear",
    "Bremsbeläge Scheibe vorne": "pad_mm",
    "Bremsbeläge Scheibe hinten": "pad_mm",
}


def set_measure_kinds(apps, schema_editor):
    Template = apps.get_model("app_maintenance", "ComponentTemplate")
    for name, kind in MEASURE_KINDS.items():
        Template.objects.filter(owner__isnull=True, name=name).update(measure_kind=kind)


class Migration(migrations.Migration):

    dependencies = [("app_maintenance", "0038_measured_checks_and_calibration")]

    operations = [migrations.RunPython(set_measure_kinds, migrations.RunPython.noop)]
