"""
Rendert alle E-Mail-Templates mit Beispieldaten in HTML-Dateien, auf Wunsch in einer
anderen Sprache und mit anderen Einheiten (`--language en --units us`).

Damit laesst sich das Mail-Design im Browser pruefen, ohne echte Mails zu verschicken
oder erst passende Warn-Zustaende in der DB herzustellen. Beruehrt weder DB noch
SMTP — reines Template-Rendering.
"""

import datetime
import webbrowser
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.core.management.base import BaseCommand
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.translation import gettext as _

from app_maintenance.catalog import catalog_label
from app_notifications.presentation import (
    group_predictions,
    group_warnings,
    prediction_subject,
    warning_headline,
    warning_subject,
)
from app_notifications.services import html_to_plaintext
from core.region import Units, measured_in

DEFAULT_OUTPUT_DIR = "email_previews"


def _part(label: str) -> SimpleNamespace:
    return SimpleNamespace(label=label)


def _wear(used: float, limit: float, unit: str, status: str, weather=False) -> dict:
    return {
        "warn_status_overall": status,
        "wear_basis": {
            "used": used,
            "limit": limit,
            "unit": unit,
            "weather": weather,
            "since_check": False,
        },
    }


def _sample_context() -> dict:
    """
    Beispieldaten in derselben Form, die `app_notifications.tasks` übergibt, und durch
    dieselben Helfer aus `presentation.py` geschickt — sonst prüft die Vorschau ein
    anderes Layout als das, das verschickt wird. SimpleNamespace statt Models, weil die
    Templates per Attribut zugreifen.
    """
    gravel = SimpleNamespace(id=1, name="Gravel Bike")
    road = SimpleNamespace(id=2, name="Renner")
    today = datetime.date.today()

    warnings = [
        {
            "bike": gravel,
            "slot": SimpleNamespace(
                display_name=catalog_label("Bremsbeläge Scheibe vorne")
            ),
            "component": _part("SwissStop Exotherm2"),
            "wear": _wear(1712, 2000, "km", "warn", weather=True),
        },
        {
            "bike": gravel,
            "slot": SimpleNamespace(display_name=catalog_label("Kette")),
            "component": _part("Shimano CN-M8100"),
            "wear": _wear(3312, 3000, "km", "critical", weather=True),
        },
        {
            "bike": road,
            "slot": SimpleNamespace(
                display_name=catalog_label("Tubeless Dichtmilch hinten")
            ),
            "component": _part(""),
            "wear": _wear(143, 120, "days", "critical"),
        },
    ]

    predicted = today + datetime.timedelta(days=4)
    predictions = [
        {
            "bike": gravel,
            "predicted_date": predicted,
            "predicted_km": 54.6,
            "weather": {
                "condition": _("Regen"),
                "temp_min": 4.2,
                "temp_max": 9.6,
                "precipitation_mm": 3.4,
                "precipitation_probability": 70,
                "wind_kmh": 24.0,
                "gusts_kmh": 46.0,
                "wind_from": _("West"),
                "wear": {
                    "driver": "rain",
                    "text": _("{when} {wears} etwa {pct} % schneller.").format(
                        when=_("Bei Nässe"), wears=_("verschleißt der Antrieb"), pct=45
                    )
                    + " "
                    + _("Die Kette danach reinigen und ölen."),
                },
            },
            "components": [
                {
                    "slot": SimpleNamespace(
                        display_name=catalog_label("Reifen hinten")
                    ),
                    "component": _part("Schwalbe G-One RS"),
                    "wear": _wear(734, 730, "days", "critical"),
                }
            ],
        }
    ]

    warning_groups = group_warnings(warnings)
    prediction_groups = group_predictions(predictions)
    return {
        "welcome.html": (_("Willkommen bei Kudos Care"), {"strava_connected": False}),
        "verify_email.html": (
            _("Konto bei Kudos Care anlegen"),
            {
                "new_account": True,
                "link_url": "https://example.com/login/link?token=x",
                "code": "482 913",
            },
        ),
        "strava_disconnected.html": (
            _("Strava ist von Kudos Care getrennt"),
            {"deleted_rides": 214, "kept_rides": 3},
        ),
        "login_link.html": (
            _("Dein Anmeldelink für Kudos Care"),
            {
                "reset": False,
                "link_url": "https://example.com/login/link?token=x",
                "code": "482 913",
            },
        ),
        "component_warnings.html": (
            warning_subject(warning_groups),
            {
                "groups": warning_groups,
                "headline": warning_headline(warning_groups),
                "immediate": True,
                "predicted": prediction_groups,
            },
        ),
        "bike_unsafe_predictions.html": (
            prediction_subject(prediction_groups),
            {"groups": prediction_groups},
        ),
    }


class Command(BaseCommand):
    help = (
        "Rendert alle E-Mail-Templates mit Beispieldaten als HTML-Dateien, um das "
        "Design ohne echten Versand pruefen zu koennen."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--out",
            default=DEFAULT_OUTPUT_DIR,
            help=f"Zielverzeichnis (Default: {DEFAULT_OUTPUT_DIR}/).",
        )
        parser.add_argument(
            "--open",
            action="store_true",
            help="Erzeugte Dateien anschliessend im Standard-Browser oeffnen.",
        )
        parser.add_argument(
            "--text",
            action="store_true",
            help=(
                "Zusaetzlich den Plaintext-Fallback als .txt schreiben (das, was Clients "
                "ohne HTML-Darstellung zu sehen bekommen)."
            ),
        )

        parser.add_argument(
            "--language",
            default=settings.LANGUAGE_CODE,
            choices=[code for code, _name in settings.LANGUAGES],
            help="Sprache der Mails.",
        )
        parser.add_argument(
            "--units",
            default=Units.METRIC,
            choices=Units.values,
            help="Einheiten der Mails.",
        )

    def handle(self, *args, **options):
        with (
            translation.override(options["language"]),
            measured_in(options["units"]),
        ):
            self._write(options)

    def _write(self, options: dict) -> None:
        out_dir = Path(options["out"])
        out_dir.mkdir(parents=True, exist_ok=True)

        for template_name, (subject, context) in _sample_context().items():
            full_context = {**context, "frontend_url": settings.FRONTEND_URL}
            html = render_to_string(f"emails/{template_name}", full_context)

            target = out_dir / template_name
            target.write_text(html, encoding="utf-8")
            self.stdout.write(f"{target}  Betreff: {subject}")

            if options["text"]:
                # Bewusst als Datei statt auf stdout: die Windows-Konsole kann die
                # verwendeten Sonderzeichen nicht ausgeben und wirft UnicodeEncodeError.
                text_target = target.with_suffix(".txt")
                text_target.write_text(html_to_plaintext(html), encoding="utf-8")
                self.stdout.write(f"{text_target}")

            if options["open"]:
                webbrowser.open(target.resolve().as_uri())

        self.stdout.write(self.style.SUCCESS(f"Previews in {out_dir}/ geschrieben."))
