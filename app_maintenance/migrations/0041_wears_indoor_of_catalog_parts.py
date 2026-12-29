"""
Welche Teile auf der Rolle verschleißen (`ComponentTemplate.wears_indoor`). Bremsen, Vorderrad
und Federung stehen dort still; was am Hinterrad sitzt, läuft nur auf der Reifenrolle mit.
Ändert an bestehenden Zahlen nichts: Fahrten sind erst seit `Ride.indoor` als Rolle markiert.
"""

from django.db import migrations
from django.db.models import Q

ON_REAR_WHEEL = ("Kassette", "Ritzel (Single Speed)")
#: Rahmenteile, die nur mit der Federung arbeiten.
SUSPENSION_BEARINGS = ("Hinterbaulager", "Umlenkrollen Hinterbau")


def set_wears_indoor(apps, schema_editor):
    templates = apps.get_model("app_maintenance", "ComponentTemplate").objects.all()
    catalog = templates.filter(owner__isnull=True)

    templates.filter(category="wheels").exclude(position="front").update(
        wears_indoor="wheel_on"
    )
    catalog.filter(name__in=ON_REAR_WHEEL).update(wears_indoor="wheel_on")
    templates.filter(
        Q(category__in=("brakes", "suspension"))
        | Q(category="wheels", position="front")
    ).update(wears_indoor="never")
    catalog.filter(name__in=SUSPENSION_BEARINGS).update(wears_indoor="never")


class Migration(migrations.Migration):

    dependencies = [("app_maintenance", "0040_wears_indoor")]

    operations = [migrations.RunPython(set_wears_indoor, migrations.RunPython.noop)]
