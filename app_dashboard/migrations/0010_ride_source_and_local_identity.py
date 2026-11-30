"""
Fahrten ohne Strava: `strava_id` wird optional, dazu Herkunft, Client-Id und UTC-Start.

Jede bestehende Fahrt kam über die Strava-API (auch die im Radcomputer aufgezeichneten,
die erst zu Strava hochgeladen und von dort importiert wurden) und wird `strava`. Der
Model-Default ist `manual`; ohne diesen Schritt stünden sie beim Trennen nicht zum
Löschen an.
"""

import django.db.models.deletion
from django.db import migrations, models


def mark_existing_as_strava(apps, schema_editor):
    Ride = apps.get_model("app_dashboard", "Ride")
    Ride.objects.filter(strava_id__isnull=False).update(source="strava")


class Migration(migrations.Migration):

    dependencies = [
        ("app_auth", "0012_move_strava_fields"),
        ("app_dashboard", "0009_ride_wear_impact_generated_at_and_more"),
        ("app_maintenance", "0028_raise_brake_rain_sensitivity"),
    ]

    operations = [
        migrations.AddField(
            model_name="ride",
            name="external_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="ride",
            name="source",
            field=models.CharField(
                choices=[
                    ("strava", "Strava-Import"),
                    ("recorder", "Radcomputer"),
                    ("file", "Datei-Import"),
                    ("manual", "Manuell"),
                ],
                default="manual",
                max_length=10,
            ),
        ),
        migrations.RunPython(mark_existing_as_strava, migrations.RunPython.noop),
        migrations.AddField(
            model_name="ride",
            name="start_date_utc",
            field=models.DateTimeField(blank=True, null=True),
        ),
        # Nur der Migrationszustand: die Tabelle wurde in app_auth.0011 umbenannt, und
        # Postgres führt FK-Constraints bei einer Umbenennung von selbst mit. Als echte
        # AlterField scheitert der Rückweg an Djangos Auflösung des alten Model-Namens.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name="ride",
                    name="athlete",
                    field=models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="rides",
                        to="app_auth.profile",
                    ),
                ),
            ]
        ),
        migrations.AlterField(
            model_name="ride",
            name="strava_id",
            field=models.BigIntegerField(blank=True, null=True, unique=True),
        ),
        migrations.AddIndex(
            model_name="ride",
            index=models.Index(
                fields=["athlete", "start_date_utc"], name="ride_athlete_start_utc"
            ),
        ),
        migrations.AddConstraint(
            model_name="ride",
            constraint=models.UniqueConstraint(
                condition=models.Q(("external_id__isnull", False)),
                fields=("athlete", "external_id"),
                name="uniq_ride_external_id_per_athlete",
            ),
        ),
    ]
