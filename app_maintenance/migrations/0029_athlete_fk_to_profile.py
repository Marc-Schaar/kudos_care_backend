import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("app_auth", "0012_move_strava_fields"),
        ("app_maintenance", "0028_raise_brake_rain_sensitivity"),
    ]

    operations = [
        # Nur der Migrationszustand: die Tabelle wurde in app_auth.0011 umbenannt, und
        # Postgres führt FK-Constraints bei einer Umbenennung von selbst mit. Als echte
        # AlterField scheitert der Rückweg an Djangos Auflösung des alten Model-Namens.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name="bike",
                    name="athlete",
                    field=models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="bikes",
                        to="app_auth.profile",
                    ),
                ),
                migrations.AlterField(
                    model_name="componenttemplate",
                    name="owner",
                    field=models.ForeignKey(
                        blank=True,
                        help_text="Besitzer einer eigenen Vorlage. Leer = gemeinsamer Katalog.",
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="custom_templates",
                        to="app_auth.profile",
                    ),
                ),
            ]
        ),
    ]
