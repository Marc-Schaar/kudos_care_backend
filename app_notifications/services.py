import logging
import re
from html import unescape

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.utils.translation import gettext as _

from app_auth.models import Profile
from core.region import reader

logger = logging.getLogger("my_app_debug")

# strip_tags() entfernt nur die Tags, nicht deren Inhalt — ohne diese Vorabreinigung
# landet das komplette Stylesheet im Plaintext-Teil der Mail.
_HEAD_BLOCK_RE = re.compile(
    r"<(style|script|head)\b.*?</\1>", re.IGNORECASE | re.DOTALL
)
_BLANK_LINES_RE = re.compile(r"\n\s*\n\s*\n+")


def html_to_plaintext(html: str) -> str:
    """
    Lesbarer Plaintext-Fallback: Stylesheet raus, Tags raus, HTML-Entities aufgeloest,
    Leerzeilen normalisiert.

    `strip_tags()` allein reicht nicht: es entfernt nur die Tags, nicht den Inhalt von
    <style>, und laesst Entities wie `&middot;` woertlich stehen.
    """
    without_head = _HEAD_BLOCK_RE.sub("", html)
    text = unescape(strip_tags(without_head))
    lines = [line.strip() for line in text.splitlines()]
    return _BLANK_LINES_RE.sub("\n\n", "\n".join(lines)).strip()


def send_templated_email(
    profile: Profile, subject: str, template_name: str, context: dict
) -> bool:
    """
    Rendert `template_name` (erwartet ein {% extends "emails/base_email.html" %}-Template)
    und verschickt es an profile.user.email. Faengt jeden Fehler ab und gibt False zurueck
    statt zu werfen — analog zu app_maintenance.api.ai_providers.BaseAIProvider.generate_text
    ("darf niemals ungefangen in den Request-/Task-Zyklus werfen"). Der Rueckgabewert steuert,
    ob die aufrufende Task Dedupe-Felder aktualisiert (nur bei erfolgreichem Versand — so holt
    der naechste Lauf einen fehlgeschlagenen Versand automatisch nach, statt ihn
    stillschweigend zu verlieren).

    Betreff und Zeilen sind schon in der Sprache des Empfaengers: der Aufrufer steht in
    `with reader(profile):` (core/region.py), und das Template uebersetzt sich darin.
    """
    if not profile.email_notifications_enabled:
        return False

    user = profile.user
    if user is None or not user.email:
        logger.info(
            "send_templated_email: Profil %s hat keine E-Mail-Adresse, ueberspringe.",
            profile.pk,
        )
        return False

    full_context = {**context, "frontend_url": settings.FRONTEND_URL}
    try:
        html_body = render_to_string(template_name, full_context)
        text_body = html_to_plaintext(html_body)
        message = EmailMultiAlternatives(
            subject=subject, body=text_body, to=[user.email]
        )
        message.attach_alternative(html_body, "text/html")
        message.send()
        return True
    except Exception:
        # Bewusst die Profil-Id statt der Adresse: Logdateien leben länger,
        # werden breiter gelesen und seltener gelöscht als die Datenbank —
        # personenbezogene Daten gehören dort nicht hinein.
        logger.exception(
            "E-Mail-Versand an Profil %s (Template %s) fehlgeschlagen.",
            profile.pk,
            template_name,
        )
        return False


def send_account_email(
    profile: Profile, to: str, subject: str, template_name: str, context: dict
) -> bool:
    """
    Konto-Mail (Anmelde- oder Bestätigungslink) an `to`.

    Anders als `send_templated_email` ohne Opt-out: wer Benachrichtigungen abschaltet,
    will sich trotzdem anmelden können. Die Adresse kommt explizit, weil ein
    Bestätigungslink an die neue Adresse geht, nicht an die bisherige. Geloggt wird
    wie dort nur die Profil-Id.

    Die Sprache ist die der Anfrage, aus der heraus sie verschickt wird: wer gerade den
    Link anfordert, liest die App in dieser Sprache.
    """
    full_context = {**context, "frontend_url": settings.FRONTEND_URL}
    try:
        html_body = render_to_string(template_name, full_context)
        message = EmailMultiAlternatives(
            subject=subject, body=html_to_plaintext(html_body), to=[to]
        )
        message.attach_alternative(html_body, "text/html")
        message.send()
        return True
    except Exception:
        logger.exception(
            "Konto-Mail an Profil %s (Template %s) fehlgeschlagen.",
            profile.pk,
            template_name,
        )
        return False


def send_disconnect_confirmation(profile: Profile, result) -> bool:
    """
    Schriftliche Bestätigung, dass die Strava-Daten gelöscht sind — Stravas API Policy
    verlangt sie. Unabhängig vom Opt-out, wie die Konto-Mails; ohne Adresse bleibt die
    Antwort der App die Bestätigung.
    """
    address = getattr(profile.user, "email", "") or ""
    if not address:
        return False
    with reader(profile):
        return send_account_email(
            profile,
            address,
            _("Strava ist von Kudos Care getrennt"),
            "emails/strava_disconnected.html",
            {"deleted_rides": result.deleted_rides, "kept_rides": result.kept_rides},
        )
