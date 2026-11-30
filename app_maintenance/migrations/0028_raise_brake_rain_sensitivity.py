from django.db import migrations

# Bremsbeläge verlieren bei Nässe und Schmutz ein Vielfaches ihres Materials, organische
# Beläge mitunter einen ganzen Satz auf einer schlammigen Fahrt. 0.55 lag weit darunter,
# und der Regenfaktor selbst war bis zur Umstellung auf Stufen/Straßennässe
# (app_dashboard/api/road_wetness.py) zu niedrig. Weiterhin ein Startwert, keine Messung.
OLD = 0.55
NEW = 0.90


def raise_brake_rain(apps, schema_editor):
    Coefficient = apps.get_model("app_maintenance", "WeatherSensitivityCoefficient")
    # Nur den Startwert ersetzen, eine Anpassung im Admin bleibt stehen.
    Coefficient.objects.filter(category="brakes", rain_sensitivity=OLD).update(
        rain_sensitivity=NEW
    )


def lower_brake_rain(apps, schema_editor):
    Coefficient = apps.get_model("app_maintenance", "WeatherSensitivityCoefficient")
    Coefficient.objects.filter(category="brakes", rain_sensitivity=NEW).update(
        rain_sensitivity=OLD
    )


class Migration(migrations.Migration):

    dependencies = [
        ("app_maintenance", "0027_merge_ungrouped_area_twins"),
    ]

    operations = [
        migrations.RunPython(raise_brake_rain, lower_brake_rain),
    ]
