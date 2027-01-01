from typing import TYPE_CHECKING, TypedDict

from django.db import models

from app_auth.models import Profile
from app_maintenance.models import Bike
from app_radcomputer.crypto import decrypt_json, encrypt_json


class Tokens(TypedDict):
    access: str
    refresh: str
    #: Unix-Zeit
    expires_at: int


class HistoryStatus(models.TextChoices):
    """Stand beim Holen der alten Fahrten (`history.py`). Leer = nie angestoßen."""

    RUNNING = "running", "läuft"
    DONE = "done", "fertig"
    FAILED = "failed", "abgebrochen"


class WahooConnection(models.Model):
    """
    Verbindung eines Profils zu Wahoo. Neue Fahrten meldet Wahoo von selbst (Webhook), sie
    landen auf `bike`. Ein Wahoo-Konto gehört höchstens einem Profil.
    """

    profile = models.OneToOneField(
        Profile, on_delete=models.CASCADE, related_name="wahoo"
    )
    wahoo_user_id = models.BigIntegerField(unique=True)
    connected_at = models.DateTimeField(auto_now_add=True)
    # `Tokens`, verschlüsselt: das Agreement verlangt es, und ein Datenbank-Backup soll
    # keinen Zugang zu fremden Konten enthalten.
    ciphertext = models.TextField(editable=False)
    # Wahoo nimmt das Refresh-Token nicht mehr an: dort widerrufen oder abgelaufen.
    needs_reconnect = models.BooleanField(default=False)

    bike = models.ForeignKey(
        Bike, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    last_ride_at = models.DateTimeField(null=True, blank=True)
    # `Ride.external_id` der Fahrten, die der Nutzer hier gelöscht hat: sie kämen mit den
    # alten Fahrten oder einer späteren Meldung sonst zurück.
    deleted_rides = models.JSONField(default=list, blank=True)

    history_status = models.CharField(
        max_length=10, choices=HistoryStatus.choices, blank=True, default=""
    )
    # Trainings aller Art laut Wahoo, davon durchgesehen, davon neu als Fahrt angelegt.
    history_total = models.PositiveIntegerField(default=0)
    history_seen = models.PositiveIntegerField(default=0)
    history_added = models.PositiveIntegerField(default=0)
    # Wahoo zählt Anfragen: ist die Stunde voll, geht es erst dann weiter.
    history_resume_at = models.DateTimeField(null=True, blank=True)
    # Lebenszeichen der laufenden Kette.
    history_beat_at = models.DateTimeField(null=True, blank=True)

    if TYPE_CHECKING:
        id: int
        profile_id: int
        bike_id: int | None

    @property
    def tokens(self) -> Tokens:
        return decrypt_json(self.ciphertext)

    @tokens.setter
    def tokens(self, value: Tokens) -> None:
        self.ciphertext = encrypt_json(value)

    def target_bike(self) -> Bike | None:
        """Das gewählte Rad, sofern es noch gefahren wird: es kann inzwischen verkauft sein."""
        bike = self.bike
        return bike if bike is not None and not bike.retired else None

    def __str__(self):
        return f"Wahoo {self.wahoo_user_id}"
