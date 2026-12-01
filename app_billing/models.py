"""
Kudos Pro: wer bis wann Pro hat. Woher, ist Nebensache — Web-Kauf, Store-Kauf oder
geschenkt (`grant`) gelten gleich. Gesetzt wird ein Entitlement nur serverseitig: per
Webhook der Kasse oder von Hand im Admin, nie vom Client.

Siehe `docs/plaene/monetarisierung.md` im Frontend, Abschnitt 4.
"""

from django.db import models
from django.utils import timezone

from app_auth.models import Profile


class EntitlementSource(models.TextChoices):
    WEB = "web", "Web (Paddle)"
    APPLE = "apple", "App Store"
    GOOGLE = "google", "Google Play"
    GRANT = "grant", "Geschenkt"


class EntitlementStatus(models.TextChoices):
    ACTIVE = "active", "aktiv"
    TRIALING = "trialing", "Testphase"
    PAST_DUE = "past_due", "Zahlung offen"
    PAUSED = "paused", "pausiert"
    CANCELED = "canceled", "gekündigt"


#: Mit diesen Status zählt ein Entitlement bis `expires_at`. `canceled` gehört dazu:
#: gekündigt heißt bei Paddle „läuft zum Ende der bezahlten Periode aus“.
COUNTING = {
    EntitlementStatus.ACTIVE,
    EntitlementStatus.TRIALING,
    EntitlementStatus.PAST_DUE,
    EntitlementStatus.CANCELED,
}


class EntitlementQuerySet(models.QuerySet):
    def valid(self, at=None):
        at = at or timezone.now()
        return self.filter(status__in=COUNTING).filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=at)
        )


class Entitlement(models.Model):
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="entitlements"
    )
    source = models.CharField(max_length=10, choices=EntitlementSource.choices)
    #: Kennung bei der Kasse (Paddle-Subscription `sub_…`), leer bei Geschenken.
    external_id = models.CharField(max_length=100, blank=True, default="")
    status = models.CharField(
        max_length=10,
        choices=EntitlementStatus.choices,
        default=EntitlementStatus.ACTIVE,
    )
    #: Ende der bezahlten Periode bzw. des Geschenks. Leer = unbefristet.
    expires_at = models.DateTimeField(null=True, blank=True)
    #: `monthly` | `yearly` | `grant` — nur zur Anzeige.
    plan = models.CharField(max_length=20, blank=True, default="")
    #: Paddles Link zum Kündigen bzw. Zahlungsmittel ändern, für die Konto-Seite.
    cancel_url = models.URLField(max_length=500, blank=True, default="")
    update_payment_url = models.URLField(max_length=500, blank=True, default="")
    note = models.CharField(max_length=200, blank=True, default="")
    #: Zeitpunkt des zuletzt angewandten Kassen-Ereignisses. Webhooks kommen nicht
    #: zwingend in Reihenfolge; ein älteres überschreibt kein neueres.
    last_event_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = EntitlementQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "external_id"],
                condition=~models.Q(external_id=""),
                name="uniq_entitlement_external_id",
            )
        ]
        indexes = [models.Index(fields=["profile", "expires_at"])]
        verbose_name = "Pro-Berechtigung"
        verbose_name_plural = "Pro-Berechtigungen"

    def __str__(self) -> str:
        return f"Pro {self.source} für Profil {self.profile_id}"
