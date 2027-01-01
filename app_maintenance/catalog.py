"""
Namen aus dem Teilekatalog in der Sprache der Anfrage.

In der Datenbank stehen sie auf Deutsch, und dort bleiben sie: an ihnen hängen
Migrationen, Prompts und die Zuordnung der Pflege-Arten. Übersetzt wird erst, was der
Nutzer liest (`ComponentTemplate.label`, `BikeAssembly.display_name`, …). Die
Übersetzungen stehen wie alle anderen in `locale/texts.json`, mit dem Kontext `Katalog`.

Wer einen neuen Katalognamen anlegt, trägt ihn dort ein; `core/test_texts.py` prüft es.
"""

from django.utils.translation import pgettext

CATALOG = "Katalog"


def catalog_label(name: str) -> str:
    """Der Katalogname in der aktuellen Sprache; eigene Namen bleiben, wie sie sind."""
    return pgettext(CATALOG, name) if name else name


def stored_name(sent: str, original: str) -> str:
    """
    Was gespeichert wird, wenn die App einen Namen zurückschickt. Steht im Feld noch die
    Übersetzung des Katalognamens, hat ihn niemand geändert: sonst hieße die Kette nach
    einem Wechsel der Sprache für immer „Chain“.
    """
    return original if sent.strip() == catalog_label(original) else sent
