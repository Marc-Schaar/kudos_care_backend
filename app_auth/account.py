"""
Konten ohne Strava: Anmeldung per E-Mail-Link oder Passwort.

**Ein Endpoint für Registrierung und Magic Link** (`request_email_link`): Wer seine
Adresse eingibt, bekommt einen Link. Gibt es zu der Adresse schon ein bestätigtes Konto,
meldet der Link dort an; sonst legt er eins an und bestätigt dabei die Adresse. Die
Antwort ist in beiden Fällen dieselbe, damit niemand über das Formular herausfindet,
welche Adressen ein Konto haben.

**Kein Passwort bei der Registrierung.** Sonst könnte jemand eine fremde Adresse mit
seinem eigenen Passwort registrieren; klickt die Inhaberin später den
Bestätigungslink, gehört das Konto beiden (Pre-Account-Hijacking). Ein Passwort lässt
sich nach dem ersten Login festlegen (`set_password`), und weil der Link eine frische
Anmeldung belegt, darf es dann ohne das alte gesetzt werden — das ist zugleich
„Passwort vergessen".

**Tokens sind signiert, nicht gespeichert** (`django.core.signing`), und trotzdem nur
einmal gültig: jeder Token trägt `last_login` und die bestätigte Adresse zum
Ausstellungszeitpunkt. Die erste Anmeldung ändert beides, danach passt der Token nicht
mehr.
"""

import hashlib
import logging
import time
from dataclasses import dataclass
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core import signing
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from core.region import current_language

from .models import Profile

logger = logging.getLogger("my_app_debug")

TOKEN_SALT = "kudos.email-link"
#: Ein Login-Link, den man in derselben Minute öffnet, in der man ihn anfordert.
LOGIN_LINK_MAX_AGE = 15 * 60
#: Bestätigung einer neuen Adresse darf liegen bleiben, bis man ins Postfach schaut.
VERIFY_LINK_MAX_AGE = 3 * 24 * 60 * 60
#: So lange nach einer Anmeldung per Link darf ein Passwort ohne das alte gesetzt werden.
RECENT_EMAIL_LOGIN_SECONDS = 15 * 60
SESSION_EMAIL_LOGIN_AT = "email_login_at"


class LinkPurpose:
    LOGIN = "login"
    VERIFY = "verify"
    RESET = "reset"


class InvalidLink(Exception):
    """Abgelaufen, schon benutzt, manipuliert oder das Konto gibt es nicht mehr."""


class EmailInUse(Exception):
    """Die Adresse ist bereits die bestätigte Adresse eines anderen Kontos."""


def normalize_email(address: str) -> str:
    return address.strip().lower()


def find_verified_profile(address: str) -> Profile | None:
    return (
        Profile.objects.select_related("user")
        .filter(verified_email=normalize_email(address))
        .first()
    )


# ── Tokens ──────────────────────────────────────────────────────────────────


def _fingerprint(profile: Profile) -> dict:
    """Ändert sich bei jeder Anmeldung und jeder Bestätigung — macht Tokens einmalig."""
    last_login = profile.user.last_login
    return {
        "l": last_login.isoformat() if last_login else "",
        "v": profile.verified_email or "",
    }


def account_state(profile: Profile) -> str:
    """Derselbe Stand als kurzer Wert, für den Code neben dem Link (`login_code.py`)."""
    state = _fingerprint(profile)
    return hashlib.sha256(f"{state['l']}|{state['v']}".encode()).hexdigest()


def make_link_token(profile: Profile, purpose: str, email: str = "") -> str:
    payload = {"p": profile.pk, "k": purpose, **_fingerprint(profile)}
    if purpose == LinkPurpose.VERIFY:
        payload["e"] = normalize_email(email)
    return signing.dumps(payload, salt=TOKEN_SALT)


@dataclass
class LinkCheck:
    profile: Profile
    purpose: str
    email: str


def check_link_token(token: str) -> LinkCheck:
    try:
        payload = signing.loads(token, salt=TOKEN_SALT, max_age=VERIFY_LINK_MAX_AGE)
    except signing.BadSignature:  # deckt SignatureExpired mit ab
        raise InvalidLink()

    purpose = payload.get("k")
    if purpose not in (LinkPurpose.LOGIN, LinkPurpose.VERIFY, LinkPurpose.RESET):
        raise InvalidLink()
    if purpose != LinkPurpose.VERIFY:
        # Login-Links sind kurzlebig; die lange Frist gilt nur fürs Bestätigen.
        try:
            signing.loads(token, salt=TOKEN_SALT, max_age=LOGIN_LINK_MAX_AGE)
        except signing.SignatureExpired:
            raise InvalidLink()

    profile = Profile.objects.select_related("user").filter(pk=payload.get("p")).first()
    if profile is None or not profile.user.is_active:
        raise InvalidLink()
    fingerprint = _fingerprint(profile)
    if payload.get("l") != fingerprint["l"] or payload.get("v") != fingerprint["v"]:
        raise InvalidLink()
    return LinkCheck(profile=profile, purpose=purpose, email=payload.get("e", ""))


# ── Abläufe ─────────────────────────────────────────────────────────────────


@dataclass
class LinkRequest:
    """Was `request_email_link` verschicken möchte — der Aufrufer stellt es zu."""

    profile: Profile
    purpose: str
    email: str
    token: str
    new_account: bool


def request_email_link(
    address: str, *, wants_reset: bool = False, weather_consent: bool = False
) -> LinkRequest:
    """
    Login-Link für ein bestätigtes Konto, sonst Bestätigungslink für ein neues.

    Ein noch unbestätigtes Konto zur selben Adresse wird wiederverwendet, statt bei
    jedem Klick auf „Link schicken" ein weiteres anzulegen.
    """
    email = normalize_email(address)
    existing = find_verified_profile(email)
    if existing is not None:
        purpose = LinkPurpose.RESET if wants_reset else LinkPurpose.LOGIN
        return LinkRequest(
            profile=existing,
            purpose=purpose,
            email=email,
            token=make_link_token(existing, purpose),
            new_account=False,
        )

    profile = _pending_profile(email, weather_consent=weather_consent)
    return LinkRequest(
        profile=profile,
        purpose=LinkPurpose.VERIFY,
        email=email,
        token=make_link_token(profile, LinkPurpose.VERIFY, email),
        new_account=True,
    )


def _pending_profile(email: str, *, weather_consent: bool) -> Profile:
    pending = (
        Profile.objects.select_related("user")
        .filter(
            verified_email__isnull=True,
            strava__isnull=True,
            user__last_login__isnull=True,
            user__email__iexact=email,
        )
        .first()
    )
    if pending is not None:
        return pending

    user = get_user_model().objects.create(
        username=f"email_{uuid4().hex[:16]}", email=email
    )
    user.set_unusable_password()
    user.save(update_fields=["password"])
    return Profile.objects.create(
        user=user,
        language=current_language(),
        weather_consent_at=timezone.now() if weather_consent else None,
    )


def request_verification(profile: Profile) -> LinkRequest | None:
    """Bestätigungslink für die aktuelle `User.email` — `None`, wenn nichts zu tun ist."""
    email = normalize_email(profile.user.email or "")
    if not email or email == profile.verified_email:
        return None
    return LinkRequest(
        profile=profile,
        purpose=LinkPurpose.VERIFY,
        email=email,
        token=make_link_token(profile, LinkPurpose.VERIFY, email),
        new_account=False,
    )


def confirm_link(token: str) -> LinkCheck:
    """
    Prüft den Link und bestätigt bei Bedarf die Adresse. Das Einloggen selbst macht die
    View (`login()` braucht den Request) — erst danach ist der Token verbraucht.
    """
    check = check_link_token(token)
    if check.purpose == LinkPurpose.VERIFY:
        profile = check.profile
        try:
            with transaction.atomic():
                profile.verified_email = check.email
                profile.save(update_fields=["verified_email"])
                user = profile.user
                if normalize_email(user.email or "") != check.email:
                    # Inzwischen eine andere Adresse eingetragen: bestätigt ist die
                    # aus dem Link, und dorthin gehen ab jetzt auch die Mails.
                    user.email = check.email
                    user.save(update_fields=["email"])
        except IntegrityError:
            raise EmailInUse()
    return check


def mark_email_login(session) -> None:
    session[SESSION_EMAIL_LOGIN_AT] = int(time.time())


def recently_logged_in_by_email(session) -> bool:
    at = session.get(SESSION_EMAIL_LOGIN_AT)
    return bool(at) and time.time() - at <= RECENT_EMAIL_LOGIN_SECONDS


class PasswordRejected(Exception):
    def __init__(self, messages: list[str], code: str):
        super().__init__(messages)
        self.messages = messages
        self.code = code


def set_password(user, new_password: str, current_password: str, session) -> None:
    """
    Setzt oder ändert das Passwort. Das bisherige ist nötig, wenn es eins gibt — außer
    direkt nach einer Anmeldung per Link, die beweist das Postfach.
    """
    if user.has_usable_password() and not recently_logged_in_by_email(session):
        if not current_password or not user.check_password(current_password):
            raise PasswordRejected(
                [_("Das bisherige Passwort stimmt nicht.")], "current_password_wrong"
            )
    try:
        validate_password(new_password, user)
    except Exception as exc:  # ValidationError aus den AUTH_PASSWORD_VALIDATORS
        raise PasswordRejected(list(getattr(exc, "messages", [str(exc)])), "weak")
    user.set_password(new_password)
    user.save(update_fields=["password"])


def authenticate_by_password(address: str, password: str):
    """Der User zu Adresse + Passwort, sonst `None` — ohne zu verraten, woran es lag."""
    profile = find_verified_profile(address)
    if profile is None:
        # Gleich viel Arbeit wie ein echter Vergleich, damit die Antwortzeit nichts
        # über die Existenz der Adresse verrät.
        get_user_model()().set_password(password)
        return None
    user = profile.user
    if not user.is_active or not user.check_password(password):
        return None
    return user
