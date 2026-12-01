"""
Löscht gespeicherte KI-Texte, die aus Strava-Daten entstanden sind.

Stravas API Policy (§5.3, ab 1. Juni 2026) verbietet Strava-Daten in KI-Anwendungen und
zählt Abgeleitetes „in any form (including … model-output form)“ dazu. Die Texte selbst
sind also abgeleitete Strava-Daten. Siehe `app_dashboard/api/strava_policy.py`.

Bewusst grob: an Rädern mit irgendeiner Strava-Fahrt fallen alle Texte zu Rad und Teilen
weg. Wo die Endpoints feiner prüfen dürfen (Teil ohne Strava-Fahrt in seinen Zeiträumen),
entsteht der Text beim nächsten Aufruf neu.
"""

from django.db import migrations


def drop_texts(apps, schema_editor):
    Ride = apps.get_model("app_dashboard", "Ride")
    Bike = apps.get_model("app_maintenance", "Bike")
    Component = apps.get_model("app_maintenance", "Component")

    Ride.objects.filter(source="strava").update(
        ai_summary="",
        ai_summary_generated_at=None,
        wear_impact_summary="",
        wear_impact_generated_at=None,
    )

    bike_ids = (
        Ride.objects.filter(source="strava", bike__isnull=False)
        .values_list("bike_id", flat=True)
        .distinct()
    )
    Bike.objects.filter(pk__in=bike_ids).update(
        condition_report="", condition_report_generated_at=None
    )
    Component.objects.filter(slot__bike_id__in=bike_ids).update(
        weather_wear_explanation="",
        weather_wear_explanation_generated_at=None,
        check_instructions="",
        check_instructions_status="",
        check_instructions_generated_at=None,
    )


class Migration(migrations.Migration):

    dependencies = [
        ("app_maintenance", "0032_bike_weight"),
        # Fest gepinnt, nie __latest__ (siehe CLAUDE.md, Zyklus mit 0025).
        ("app_dashboard", "0013_aero_streams_positions"),
    ]

    operations = [migrations.RunPython(drop_texts, migrations.RunPython.noop)]
