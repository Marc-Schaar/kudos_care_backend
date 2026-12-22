"""
Sagt dem Katalog, welches Bremsteil zu welcher Bremse gehört. Vorher hing das am Radtyp:
ein Zeitfahrrad bekam gar keine Beläge angeboten, ein Rennrad nie eine Scheibe.
"""

from django.db import migrations

DISC = ["disc", "disc_cable"]
BRAKE_TYPES = {
    "Bremsbeläge Scheibe vorne": DISC,
    "Bremsbeläge Scheibe hinten": DISC,
    "Bremsscheibe vorne": DISC,
    "Bremsscheibe hinten": DISC,
    "Bremsbeläge Felge vorne": ["rim"],
    "Bremsbeläge Felge hinten": ["rim", "rim_bb"],
    "Bremsflüssigkeit (DOT/Mineral)": ["disc"],
    "Bremszug vorne": ["disc_cable", "rim"],
    "Bremszug hinten": ["disc_cable", "rim", "rim_bb"],
}


def set_brake_types(apps, schema_editor):
    Template = apps.get_model("app_maintenance", "ComponentTemplate")
    for name, brake_types in BRAKE_TYPES.items():
        Template.objects.filter(owner__isnull=True, name=name).update(
            brake_types=brake_types
        )


class Migration(migrations.Migration):

    dependencies = [("app_maintenance", "0036_brake_types")]

    operations = [migrations.RunPython(set_brake_types, migrations.RunPython.noop)]
