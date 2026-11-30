"""
`StravaProfile` wird zu `Profile`, die Strava-Zugangsdaten bekommen ein eigenes Model.

Umbenennen statt neu anlegen: die FKs von Bike, Ride, Vorlagen, Radcomputer-Einstellungen
und Orten zeigen danach ohne Datenkopie auf dieselben Zeilen. Kopiert werden nur die
Strava-Felder, in `0012`.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    # Die Umbenennung muss nach jeder Migration laufen, die noch auf
    # `app_auth.stravaprofile` zeigt — auf einer frischen Datenbank (Tests) ordnet
    # Django sonst ein CreateModel mit dem alten Namen hinter die Umbenennung.
    dependencies = [
        ("app_auth", "0010_stravaprofile_route_weather_consent_at"),
        ("app_dashboard", "0009_ride_wear_impact_generated_at_and_more"),
        ("app_maintenance", "0028_raise_brake_rain_sensitivity"),
        ("app_radcomputer", "0002_ride_layout_settings"),
    ]

    operations = [
        migrations.RenameModel(old_name="StravaProfile", new_name="Profile"),
        migrations.CreateModel(
            name="StravaConnection",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("athlete_id", models.BigIntegerField(unique=True)),
                ("connected_at", models.DateTimeField(auto_now_add=True)),
                ("access_token", models.CharField(max_length=255)),
                ("refresh_token", models.CharField(max_length=255)),
                ("expires_at", models.IntegerField()),
                ("scope", models.CharField(blank=True, default="", max_length=255)),
                (
                    "sync_status",
                    models.CharField(
                        choices=[
                            ("idle", "idle"),
                            ("running", "running"),
                            ("success", "success"),
                            ("error", "error"),
                            ("cancelled", "cancelled"),
                        ],
                        default="idle",
                        max_length=10,
                    ),
                ),
                ("sync_started_at", models.DateTimeField(blank=True, null=True)),
                ("sync_finished_at", models.DateTimeField(blank=True, null=True)),
                (
                    "sync_error",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("last_sync_count", models.IntegerField(blank=True, null=True)),
                (
                    "sync_task_id",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("sync_progress_current", models.IntegerField(blank=True, null=True)),
                ("sync_progress_total", models.IntegerField(blank=True, null=True)),
                (
                    "profile",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="strava",
                        to="app_auth.profile",
                    ),
                ),
            ],
        ),
    ]
