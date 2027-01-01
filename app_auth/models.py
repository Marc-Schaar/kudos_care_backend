import uuid
from typing import TYPE_CHECKING

from django.contrib.auth.models import User
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from core.region import Units


class Profile(models.Model):
    """
    Das Nutzerprofil von Kudos Care, unabhängig davon, ob Strava verbunden ist.

    Bis Migration `0011` hieß das Model `StravaProfile` und trug die Strava-Zugangsdaten
    selbst; ohne Strava gab es kein Konto. Die Zugangsdaten liegen seither in der
    optionalen `StravaConnection`. Bikes, Fahrten und alles Weitere hängen am Profil
    (FK-Name `athlete` aus historischen Gründen), das Profil hängt am Django-`User`.
    """

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")

    # Die bestätigte Login-Adresse, kleingeschrieben. Getrennt von `User.email` (an die
    # gehen die Benachrichtigungen), weil die erst nach einem Klick auf den
    # Bestätigungslink zur Anmeldung taugt — sonst trüge jemand eine fremde Adresse
    # ein und bekäme deren Magic Link. Eindeutig, damit eine Adresse genau ein Konto
    # öffnet. NULL = noch keine bestätigte Adresse (z. B. Strava-Konten von vorher).
    verified_email = models.EmailField(null=True, blank=True, unique=True)

    # Benachrichtigungen (siehe app_notifications) — Kill-Switch fuer alle automatischen
    # E-Mails. Vom Nutzer selbst ueber das Usermenue schaltbar
    # (PATCH /api/strava/me/, app_auth/api/views.py::CurrentUserView) und zusaetzlich
    # im Admin.
    email_notifications_enabled = models.BooleanField(
        default=True,
        help_text="Kill-Switch fuer Warn-/Vorhersage-/Willkommens-E-Mails.",
    )
    welcome_email_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "Zeitpunkt des letzten Versands der Willkommens-E-Mail — automatisch gesetzt bei "
            "Erstanmeldung, erneut auslösbar über die Admin-Action 'Willkommens-E-Mail senden'."
        ),
    )

    # Einwilligungen in die Weitergabe an Dritte (siehe app_auth/consent.py). Der Zeitpunkt
    # statt eines Flags, weil er der Nachweis ist. NULL heißt: keine Einwilligung.
    weather_consent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Einwilligung: Startkoordinaten und Datum von Fahrten an Open-Meteo.",
    )
    route_weather_consent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Einwilligung: gerundete Streckenpunkte von Fahrten an Open-Meteo.",
    )
    ai_consent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Einwilligung: Fahrt-, Rad- und Teileangaben an Gemini oder Groq.",
    )
    calibration_consent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "Einwilligung: Prüfungen und Fahrten verbessern die Verschleiß-Rechnung für "
            "alle. Verlässt den Server nicht."
        ),
    )

    # Die Wetterfrage auf der Startseite (app_auth/weather_prompt.py).
    weather_prompts_declined = models.PositiveSmallIntegerField(default=0)
    weather_prompt_declined_at = models.DateTimeField(null=True, blank=True)
    # Gesetzt, solange das Wetter alter Fahrten nachgeholt wird; Sperre und
    # Lebenszeichen zugleich (app_dashboard/api/weather_backfill.py).
    weather_backfill_at = models.DateTimeField(null=True, blank=True, editable=False)

    # Sprache und Einheiten für alles, was ohne Anfrage entsteht, vor allem Mails
    # (core/region.py). Die App meldet beides, sobald es von hier abweicht.
    language = models.CharField(max_length=2, default="de")
    units = models.CharField(max_length=6, choices=Units.choices, default=Units.METRIC)

    # Wann beim Nutzer Morgen ist, für die Nachricht am Tag (app_notifications/daily.py).
    timezone = models.CharField(max_length=64, default="Europe/Berlin")
    # „Heute lohnt es sich": kommt nur als Nachricht auf ein angemeldetes Gerät, nie als Mail.
    ride_tips_enabled = models.BooleanField(default=True)

    # In der App erfasste Fahrten automatisch zu Strava hochladen, sobald Strava
    # verbunden ist. Je Fahrt abwählbar (`upload_to_strava` beim Import).
    auto_upload_to_strava = models.BooleanField(default=True)

    # Fahrergewicht für die Aero-Auswertung (app_dashboard/api/aero.py). Freiwillig und
    # gesundheitsnah: nie in Logs, nie an die KI ohne KI-Einwilligung. Für den Vergleich
    # zweier Sitzpositionen kürzt es sich heraus; es zählt erst für den absoluten CdA.
    rider_weight_kg = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(30), MaxValueValidator(250)],
    )

    if TYPE_CHECKING:
        id: int
        strava: "StravaConnection"

    @property
    def strava_connection(self) -> "StravaConnection | None":
        """Die Strava-Verbindung oder `None` — ohne Exception wie beim Reverse-1:1."""
        try:
            return self.strava
        except StravaConnection.DoesNotExist:
            return None

    @property
    def has_strava(self) -> bool:
        return self.strava_connection is not None

    def __str__(self):
        return f"Profil {self.pk}"


class StravaConnection(models.Model):
    """
    Optionale Verbindung eines Profils zu Strava: Zugangsdaten und Stand des Imports.

    Fehlt sie, funktioniert die App trotzdem; Fahrten kommen dann aus dem Radcomputer,
    aus Dateien oder werden von Hand eingetragen. Ein Strava-Konto gehört höchstens einem
    Profil (`athlete_id` ist eindeutig).
    """

    SYNC_STATUS_CHOICES = [
        ("idle", "idle"),
        ("running", "running"),
        ("success", "success"),
        ("error", "error"),
        ("cancelled", "cancelled"),
    ]

    profile = models.OneToOneField(
        Profile, on_delete=models.CASCADE, related_name="strava"
    )
    athlete_id = models.BigIntegerField(unique=True)
    connected_at = models.DateTimeField(auto_now_add=True)

    access_token = models.CharField(max_length=255)
    refresh_token = models.CharField(max_length=255)
    expires_at = models.IntegerField()
    # Von Strava erteilte Rechte der letzten Anmeldung, kommagetrennt. Leer bei Profilen
    # von vor diesem Feld: dann ist nur der Kudos-Standard (activity:read_all) sicher.
    scope = models.CharField(max_length=255, blank=True, default="")

    sync_status = models.CharField(
        max_length=10, choices=SYNC_STATUS_CHOICES, default="idle"
    )
    sync_started_at = models.DateTimeField(null=True, blank=True)
    sync_finished_at = models.DateTimeField(null=True, blank=True)
    sync_error = models.CharField(max_length=255, blank=True, default="")
    last_sync_count = models.IntegerField(null=True, blank=True)
    sync_task_id = models.CharField(max_length=255, blank=True, default="")
    sync_progress_current = models.IntegerField(null=True, blank=True)
    sync_progress_total = models.IntegerField(null=True, blank=True)

    if TYPE_CHECKING:
        id: int
        profile_id: int

    def has_scope(self, name: str) -> bool:
        return name in {s.strip() for s in self.scope.split(",")}

    def __str__(self):
        return f"Strava ID: {self.athlete_id}"


class LoginCode(models.Model):
    """
    Der sechsstellige Code neben dem Link in der Mail (`app_auth/login_code.py`).

    Die Id geht an das Gerät, das die Mail angefordert hat, der Code nur ins Postfach: erst
    beides zusammen meldet an. Gespeichert ist nur der Hash, und nur für Minuten.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="login_codes"
    )
    purpose = models.CharField(max_length=10)
    email = models.EmailField()
    code_hash = models.CharField(max_length=64)
    # Stand des Kontos beim Ausstellen: nach jeder Anmeldung passt er nicht mehr.
    fingerprint = models.CharField(max_length=64)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Anmeldecode für Profil {self.profile_id}"
