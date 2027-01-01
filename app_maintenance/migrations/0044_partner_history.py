from django.db import migrations


class Migration(migrations.Migration):
    """Die Sperre gilt jetzt auch für Fahrten von Wahoo (app_dashboard/api/partner_policy.py)."""

    dependencies = [
        ("app_maintenance", "0043_bike_pass"),
    ]

    operations = [
        migrations.RenameField(
            model_name="component",
            old_name="has_strava_history",
            new_name="has_partner_history",
        ),
    ]
