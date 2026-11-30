import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("app_auth", "0012_move_strava_fields"),
        ("app_radcomputer", "0002_ride_layout_settings"),
    ]

    operations = [
        # Nur der Migrationszustand: die Tabelle wurde in app_auth.0011 umbenannt, und
        # Postgres führt FK-Constraints bei einer Umbenennung von selbst mit. Als echte
        # AlterField scheitert der Rückweg an Djangos Auflösung des alten Model-Namens.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name="radcomputersettings",
                    name="profile",
                    field=models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="radcomputer_settings",
                        to="app_auth.profile",
                    ),
                ),
                migrations.AlterField(
                    model_name="savedplace",
                    name="profile",
                    field=models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="saved_places",
                        to="app_auth.profile",
                    ),
                ),
            ]
        ),
    ]
