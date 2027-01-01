from datetime import date
from typing import TYPE_CHECKING

from django.db import models

from app_auth.models import Profile

# Was schon gemeldet wurde, steht am Teil, am Intervall und am Rad selbst
# (`last_warn_notified_status`, `predicted_unsafe_notified_for_date`), nicht hier.


class PushSubscription(models.Model):
    """
    Ein Browser, der Nachrichten von Kudos Care annimmt (Web Push). `endpoint` ist die
    Adresse beim Push-Dienst des Browserherstellers, die beiden Schlüssel verschlüsseln die
    Nachricht für genau dieses Gerät: der Dienst dazwischen kann sie nicht lesen.

    Meldet sich auf dem Gerät ein anderes Konto an, wandert die Zeile mit.
    """

    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="push_subscriptions"
    )
    endpoint = models.URLField(max_length=1000, unique=True)
    p256dh = models.CharField(max_length=120)
    auth = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)

    if TYPE_CHECKING:
        profile_id: int

    def __str__(self):
        return f"Gerät {self.pk} von Profil {self.profile_id}"


class PushKey(models.Model):
    """
    Das Schlüsselpaar, mit dem sich der Server bei den Push-Diensten ausweist (VAPID).

    Entsteht beim ersten Gebrauch und liegt verschlüsselt hier, damit beim Ausrollen nichts
    einzurichten ist. Geht es verloren, gelten alle Anmeldungen der Geräte nicht mehr.
    """

    ciphertext = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "Push-Schlüssel"


class NoticeState(models.Model):
    """
    Wann dieses Profil zuletzt eine Nachricht bekam. Die Grenze „höchstens eine am Tag" gilt
    über alle Wege und Anlässe zusammen; der Tag ist der am Ort des Nutzers.
    """

    profile = models.OneToOneField(
        Profile, on_delete=models.CASCADE, related_name="notice_state"
    )
    sent_on = models.DateField(null=True, blank=True)
    #: Der Morgen ist durchgesehen, auch wenn es nichts zu sagen gab.
    checked_on = models.DateField(null=True, blank=True)
    ride_tip_on = models.DateField(null=True, blank=True)

    def __str__(self):
        return f"Nachrichten an Profil {self.pk}"

    def claim(self, day: date) -> bool:
        """
        Belegt die eine Nachricht des Tages. Nur einer bekommt den Zuschlag, auch wenn der
        Morgenlauf und die Prüfung nach einer Fahrt gleichzeitig laufen.
        """
        free = NoticeState.objects.filter(pk=self.pk).exclude(sent_on=day)
        return free.update(sent_on=day) == 1

    def release(self) -> None:
        """Der Versand ist gescheitert: der vorige Stand gilt wieder."""
        NoticeState.objects.filter(pk=self.pk).update(sent_on=self.sent_on)
