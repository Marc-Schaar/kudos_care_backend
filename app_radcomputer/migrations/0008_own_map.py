from django.db import migrations, models


def move_old_default(apps, schema_editor):
    """Wer die bisherige Vorgabe hatte, bekommt die neue.

    Ob jemand CyclOSM selbst gewählt oder nur nie umgestellt hat, steht nirgends. Für die
    meisten war es die Vorgabe, und zurück ist es ein Tipp.
    """
    settings = apps.get_model("app_radcomputer", "RadcomputerSettings")
    settings.objects.filter(map_style="cyclosm").update(map_style="kudos")


def back_to_old_default(apps, schema_editor):
    """Die alte Fassung kennt die eigene Karte nicht."""
    settings = apps.get_model("app_radcomputer", "RadcomputerSettings")
    settings.objects.filter(map_style="kudos").update(map_style="cyclosm")


class Migration(migrations.Migration):

    dependencies = [
        ("app_radcomputer", "0007_rollentrainer"),
    ]

    operations = [
        migrations.AlterField(
            model_name="radcomputersettings",
            name="map_style",
            field=models.CharField(
                choices=[
                    ("kudos", "Kudos"),
                    ("osm", "Osm"),
                    ("cyclosm", "Cyclosm"),
                    ("topo", "Topo"),
                ],
                default="kudos",
                max_length=10,
            ),
        ),
        migrations.RunPython(move_old_default, back_to_old_default),
    ]
