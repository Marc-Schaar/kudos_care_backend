"""Die Originaldatei einer Fahrt verschwindet mit der Fahrt — auch beim Löschen des Kontos."""

from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import Ride


@receiver(post_delete, sender=Ride)
def delete_ride_file(sender, instance: Ride, **kwargs) -> None:
    if instance.source_file:
        instance.source_file.delete(save=False)
