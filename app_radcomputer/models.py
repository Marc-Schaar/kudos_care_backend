from typing import TYPE_CHECKING, TypedDict

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from app_auth.models import Profile

from .crypto import InvalidToken, decrypt_json, encrypt_json


class RadcomputerSettings(models.Model):
    """
    Einstellungen des Radcomputers je Athlet. Vorher nur im localStorage — damit an jedes
    Gerät gebunden und nach dem Leeren des Browsers weg. Das Frontend hält weiter eine
    lokale Kopie, damit der Radcomputer ohne Netz mit den letzten Werten startet.
    """

    class Theme(models.TextChoices):
        NIGHT = "night"
        DAY = "day"

    class Audio(models.TextChoices):
        OFF = "off"
        BEEP = "beep"
        SPEECH = "speech"

    class RoutingProvider(models.TextChoices):
        BROUTER = "brouter"
        OSRM = "osrm"

    class RoutingProfile(models.TextChoices):
        TREKKING = "trekking"
        FASTBIKE = "fastbike"

    class BellSound(models.TextChoices):
        # Klänge der Klingel, im Frontend (`core/bell-sounds.ts`): Aufnahmen und erzeugte.
        CLASSIC = "classic"  # Fahrradklingel mit Daumenhebel
        SINGLE = "single"  # ein kräftiger Anschlag
        DING_DONG = "ding_dong"  # hoch, dann tief
        TRIPLE = "triple"  # drei schnelle Anschläge
        BRASS = "brass"  # tiefe Messingglocke, lang nachklingend
        RATTLE = "rattle"  # Drehklingel, schnelles Rasseln
        ICE_CREAM = "ice_cream"  # Melodie vom Eiswagen
        HORN = "horn"  # Ballhupe
        TRAM = "tram"  # Straßenbahnglocke
        TRUCK = "truck"  # Lkw-Horn
        STEAM = "steam"  # Dampfpfeife
        COWBELL = "cowbell"
        DUCK = "duck"  # Quietscheente
        LASER = "laser"

    class TrainerMount(models.TextChoices):
        # Wie das Rad auf der Rolle steht; geht je Fahrt als `Ride.indoor` mit.
        DIRECT = "direct"
        WHEEL_ON = "wheel_on"

    class MapStyle(models.TextChoices):
        # Die eigene Karte (zeichnet der Client, geht ohne Netz), OSM-Standard, CyclOSM
        # (Radwege, Belag, Radinfrastruktur), OpenTopoMap (Höhenlinien und Schummerung,
        # für Gravel/MTB). Alle ohne API-Schlüssel.
        KUDOS = "kudos"
        OSM = "osm"
        CYCLOSM = "cyclosm"
        TOPO = "topo"

    profile = models.OneToOneField(
        Profile, on_delete=models.CASCADE, related_name="radcomputer_settings"
    )
    theme = models.CharField(max_length=10, choices=Theme.choices, default=Theme.NIGHT)
    auto_pause = models.BooleanField(default=True)
    auto_pause_kmh = models.FloatField(
        default=3, validators=[MinValueValidator(0.5), MaxValueValidator(20)]
    )
    auto_pause_in_workout = models.BooleanField(default=True)
    ftp = models.PositiveSmallIntegerField(
        default=200, validators=[MinValueValidator(50), MaxValueValidator(600)]
    )
    audio = models.CharField(max_length=10, choices=Audio.choices, default=Audio.SPEECH)
    power_alerts = models.BooleanField(default=True)
    lap_announcements = models.BooleanField(default=True)
    map_tiles = models.BooleanField(default=True)
    heading_up = models.BooleanField(default=True)
    routing_provider = models.CharField(
        max_length=10, choices=RoutingProvider.choices, default=RoutingProvider.BROUTER
    )
    routing_profile = models.CharField(
        max_length=10, choices=RoutingProfile.choices, default=RoutingProfile.TREKKING
    )
    show_status_bar = models.BooleanField(default=True)
    show_controls = models.BooleanField(default=True)
    # Klingel in der Bedienleiste der Fahrt (sonst nur als Datenfeld und auf der Karte).
    bell_button = models.BooleanField(default=True)
    bell_sound = models.CharField(
        max_length=12, choices=BellSound.choices, default=BellSound.CLASSIC
    )
    map_style = models.CharField(
        max_length=10, choices=MapStyle.choices, default=MapStyle.KUDOS
    )
    # Eigene Belegung der Datenseiten: [{"name": "Fahrt", "fields": ["speed", ...]}].
    # Bewusst JSON statt Einzelfelder: Seitenzahl und Felder je Seite sind frei. Der
    # Serializer prüft nur die Form und das Schlüsselformat, nicht die Feldnamen —
    # der Client kennt die Felder und überspringt unbekannte, damit ein neues Feld
    # keine Backend-Änderung braucht. Leer = Standardbelegung des Clients.
    data_pages = models.JSONField(default=list, blank=True)
    # Sitzpositionen für die Positionstaste: [{"key": "hoods", "name": "Bremsgriffe"}],
    # höchstens vier, die erste ist die Grundposition. Schlüssel aus AERO_POSITION_KEYS
    # (serializers.py), Namen frei. Leer = Vorgabe des Clients.
    aero_positions = models.JSONField(default=list, blank=True)
    trainer_mount = models.CharField(
        max_length=10, choices=TrainerMount.choices, default=TrainerMount.DIRECT
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Radcomputer-Einstellungen"
        verbose_name_plural = "Radcomputer-Einstellungen"

    def __str__(self) -> str:
        return f"Radcomputer-Einstellungen {self.profile_id}"


class PlaceData(TypedDict):
    name: str
    lat: float
    lon: float


class SavedPlace(models.Model):
    """
    Festes Ziel im Routenplaner („Zuhause", „Arbeit").

    Name und Koordinaten liegen **nur verschlüsselt** in `ciphertext` (siehe `crypto.py`):
    ein Ort namens „Zuhause" ist die Wohnadresse. Deshalb gibt es auch keinen
    Unique-Constraint auf den Namen und keine Suche danach — beides ginge nur über den
    Klartext. Die Eindeutigkeit je Name stellt die View her (wenige Einträge je Athlet).
    """

    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="saved_places"
    )
    ciphertext = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    if TYPE_CHECKING:
        id: int

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = "Gespeicherter Ort"
        verbose_name_plural = "Gespeicherte Orte"

    @property
    def data(self) -> PlaceData:
        return decrypt_json(self.ciphertext)

    @data.setter
    def data(self, value: PlaceData) -> None:
        self.ciphertext = encrypt_json(
            {"name": value["name"], "lat": value["lat"], "lon": value["lon"]}
        )

    def __str__(self) -> str:
        # Bewusst ohne Namen: __str__ landet in Admin, Logs und Fehlermeldungen.
        return f"Ort {self.id}"


class SavedWorkout(models.Model):
    """
    Eine einmal geladene Trainingsdatei (ZWO, ERG, MRC), zum Wiederverwenden.

    Gespeichert wird die Datei selbst, nicht die berechneten Watt: die Vorgaben sind
    meist Anteile der FTP und sollen beim nächsten Mal mit der dann gültigen FTP
    gerechnet werden. Gelesen wird sie nur im Client (`workout-parsers.ts`).
    """

    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="saved_workouts"
    )
    name = models.CharField(max_length=120)
    file_name = models.CharField(max_length=160)
    content = models.TextField()
    updated_at = models.DateTimeField(auto_now=True)

    if TYPE_CHECKING:
        id: int

    class Meta:
        ordering = ["-updated_at", "-id"]
        verbose_name = "Gespeichertes Training"
        verbose_name_plural = "Gespeicherte Trainings"
        constraints = [
            models.UniqueConstraint(
                fields=["profile", "file_name"], name="uniq_workout_file_per_profile"
            )
        ]

    def __str__(self) -> str:
        return f"Training {self.id}"


class LiveShare(models.Model):
    """
    „Standort teilen": wer den Link hat, sieht ohne Konto, wo jemand gerade fährt.

    Eine Zeile gibt es nur, solange geteilt wird, höchstens eine je Profil: Beenden heißt
    löschen. Alles, was einen Ort verrät (Spur, Position, geplante Strecke), steht nur
    verschlüsselt in `ciphertext` und ist mit dem Ende der Fahrt weg. Regeln in `live.py`.
    """

    class State(models.TextChoices):
        WAITING = "waiting"  # Link ist da, die Fahrt noch nicht
        RIDING = "riding"
        PAUSED = "paused"
        FINISHED = "finished"

    profile = models.OneToOneField(
        Profile, on_delete=models.CASCADE, related_name="live_share"
    )
    token = models.CharField(max_length=32, unique=True)
    # Selbst eingetippt. Nie aus Strava übernehmen, die Seite sehen Dritte.
    name = models.CharField(max_length=40)
    # Derselbe Link zeigt jede Fahrt, sonst endet er mit der ersten.
    every_ride = models.BooleanField(default=False)

    state = models.CharField(max_length=8, choices=State.choices, default=State.WAITING)
    ride_id = models.UUIDField(null=True, blank=True)
    bike = models.ForeignKey(
        "app_maintenance.Bike",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    started_at = models.DateTimeField(null=True, blank=True)
    paused_since = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    distance_m = models.PositiveIntegerField(default=0)
    moving_s = models.PositiveIntegerField(default=0)
    ciphertext = models.TextField(blank=True)

    # Letzte Nachricht vom Lenker, und wann zuletzt jemand zugesehen hat.
    received_at = models.DateTimeField(null=True, blank=True)
    watched_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Geteilter Standort"
        verbose_name_plural = "Geteilte Standorte"

    @property
    def whereabouts(self) -> "Whereabouts":
        if not self.ciphertext:
            return EMPTY_WHEREABOUTS
        try:
            return decrypt_json(self.ciphertext)
        except InvalidToken:
            # Nach einem Schlüsselwechsel: die nächste Nachricht bringt alles von vorn.
            return EMPTY_WHEREABOUTS

    @whereabouts.setter
    def whereabouts(self, value: "Whereabouts") -> None:
        self.ciphertext = encrypt_json(value)

    def __str__(self) -> str:
        return f"Geteilter Standort {self.pk}"


class Whereabouts(TypedDict):
    """Was einen Ort verrät. Liegt nur verschlüsselt in der Datenbank."""

    # Flache Differenzen in 1e-5 Grad (rund 1 m), ein Drittel der Länge von Gradzahlen.
    track: list[int]
    here: list[float] | None
    heading: float | None
    fix_at: str | None
    near_start: bool
    route_id: str
    route: list[int]
    remaining_m: int | None
    eta: str | None


EMPTY_WHEREABOUTS: Whereabouts = {
    "track": [],
    "here": None,
    "heading": None,
    "fix_at": None,
    "near_start": False,
    "route_id": "",
    "route": [],
    "remaining_m": None,
    "eta": None,
}
