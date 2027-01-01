"""
Kennzeichnet Teile, deren km beim Trennen von Strava schon in `prior_km` übergegangen
sind (`Component.has_strava_history`, siehe `app_dashboard/api/strava_policy.py`).

Erkennbar ist das im Bestand nur an einer Prüfung mit `carried_km`: diesen Übertrag setzt
ausschließlich das Trennen. Ein getrenntes Teil ohne Prüfung sieht genauso aus wie ein
gebraucht gekauftes und bleibt deshalb ungekennzeichnet.
"""

from django.db import migrations


def flag(apps, schema_editor):
    Component = apps.get_model("app_maintenance", "Component")
    ComponentCheck = apps.get_model("app_maintenance", "ComponentCheck")
    carried = ComponentCheck.objects.filter(carried_km__gt=0).values("component_id")
    Component.objects.filter(pk__in=carried).update(has_strava_history=True)


class Migration(migrations.Migration):

    dependencies = [
        ("app_maintenance", "0034_strava_history_and_check_baselines"),
    ]

    operations = [migrations.RunPython(flag, migrations.RunPython.noop)]
