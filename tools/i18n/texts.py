"""
Texte des Servers sammeln und die Sprachdateien bauen.

    python tools/i18n/texts.py           # sammelt, ergänzt texts.json, schreibt die .mo
    python tools/i18n/texts.py --check   # ändert nichts, Fehlercode 1 bei Lücken

Die Texte stehen auf Deutsch im Code. Gepflegt wird `locale/texts.json`: der deutsche Text
mit beiden Übersetzungen, wie im Frontend (`tools/i18n/`). Daraus entstehen
`locale/<sprache>/LC_MESSAGES/django.mo`, und die gehören ins Repository: gettext muss
weder hier noch auf dem Server installiert sein. Mehr dazu in `README.md` daneben.
"""

from __future__ import annotations

import ast
import json
import re
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEXTS = ROOT / "locale" / "texts.json"
LANGUAGES = ("en", "it")
#: Namen aus dem Teilekatalog stehen in der Datenbank, nicht im Code. Ob alle übersetzt
#: sind, prüft deshalb ein Test (`core/test_texts.py`) und nicht dieses Skript.
CATALOG = "Katalog"

SKIP_DIRS = {"migrations", "venv", "node_modules", "tools", "ride_files"}
PLURAL_FORMS = "nplurals=2; plural=(n != 1);"

# Funktion -> Stelle des Kontexts, des Textes und der Mehrzahl unter den Argumenten.
CALLS: dict[str, tuple[int | None, int, int | None]] = {
    "_": (None, 0, None),
    "_lazy": (None, 0, None),
    "gettext": (None, 0, None),
    "gettext_lazy": (None, 0, None),
    "gettext_noop": (None, 0, None),
    "ngettext": (None, 0, 1),
    "ngettext_lazy": (None, 0, 1),
    "pgettext": (0, 1, None),
    "pgettext_lazy": (0, 1, None),
    "npgettext": (0, 1, 2),
}
_PLACEHOLDER = re.compile(r"%\(\w+\)s|\{\w*(?:![rs])?(?::[^}]*)?\}|</?\w+[^>]*>")


@dataclass(frozen=True)
class Key:
    text: str
    plural: str | None = None
    context: str | None = None


@dataclass
class Found:
    places: list[str] = field(default_factory=list)


def _literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _keys_in(tree: ast.AST) -> list[tuple[Key, int]]:
    keys = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name not in CALLS:
            continue
        at_context, at_text, at_plural = CALLS[name]
        needed = [i for i in (at_context, at_text, at_plural) if i is not None]
        if len(node.args) <= max(needed):
            continue
        text = _literal(node.args[at_text])
        if text is None:
            # `pgettext(CATALOG, template.name)`: der Text steht in der Datenbank.
            continue
        keys.append(
            (
                Key(
                    text=text,
                    plural=(
                        None if at_plural is None else _literal(node.args[at_plural])
                    ),
                    context=(
                        None if at_context is None else _literal(node.args[at_context])
                    ),
                ),
                node.lineno,
            )
        )
    return keys


def _template_keys(source: str) -> list[Key]:
    """Djangos eigener Sammler macht aus einem Template Python-artige Aufrufe."""
    from django.utils.translation.template import templatize

    code = templatize(source)
    keys = []
    for match in re.finditer(r"(?<![\w.])(n?p?gettext|_)\(", code):
        end = match.end()
        while (end := code.find(")", end)) != -1:
            end += 1
            try:
                tree = ast.parse(code[match.start() : end].strip())
            except SyntaxError:
                continue
            keys += [key for key, _ in _keys_in(tree)]
            break
    return keys


def _sources(pattern: str):
    for path in sorted(ROOT.rglob(pattern)):
        parts = path.relative_to(ROOT).parts
        if SKIP_DIRS.intersection(parts) or any(p.startswith(".") for p in parts):
            continue
        yield path


def collect() -> dict[Key, Found]:
    found: dict[Key, Found] = {}
    for path in _sources("*.py"):
        if path.name.startswith("test"):
            continue
        source = path.read_text(encoding="utf-8")
        for key, line in _keys_in(ast.parse(source)):
            place = f"{path.relative_to(ROOT)}:{line}"
            found.setdefault(key, Found()).places.append(place)
    for path in _sources("*.html"):
        for key in _template_keys(path.read_text(encoding="utf-8")):
            found.setdefault(key, Found()).places.append(str(path.relative_to(ROOT)))
    return found


# --- texts.json -------------------------------------------------------------------------


def _key_of(entry: dict) -> Key:
    de = entry["de"]
    text, plural = de if isinstance(de, list) else (de, None)
    return Key(text=text, plural=plural, context=entry.get("context"))


def _blank(key: Key) -> dict:
    entry: dict = {"context": key.context} if key.context else {}
    entry["de"] = [key.text, key.plural] if key.plural is not None else key.text
    for language in LANGUAGES:
        entry[language] = ["", ""] if key.plural is not None else ""
    return entry


def read_texts() -> list[dict]:
    if not TEXTS.exists():
        return []
    return json.loads(TEXTS.read_text(encoding="utf-8"))


def _forms(value) -> list[str]:
    return value if isinstance(value, list) else [value]


def problems_of(entry: dict) -> list[str]:
    """Fehlende Übersetzungen und Platzhalter, die nicht zum deutschen Text passen."""
    problems = []
    wanted = set(_PLACEHOLDER.findall(" ".join(_forms(entry["de"]))))
    short = _forms(entry["de"])[0][:60]
    for language in LANGUAGES:
        forms = _forms(entry.get(language, ""))
        if len(forms) != len(_forms(entry["de"])) or not all(forms):
            problems.append(f"{language} fehlt: {short}")
            continue
        used = set(_PLACEHOLDER.findall(" ".join(forms)))
        if used != wanted:
            odd = ", ".join(sorted(used ^ wanted))
            problems.append(f"{language}, Platzhalter {odd}: {short}")
    return problems


# --- .mo --------------------------------------------------------------------------------


def _messages(entries: list[dict], language: str) -> dict[bytes, bytes]:
    header = (
        f"Language: {language}\n"
        "Content-Type: text/plain; charset=UTF-8\n"
        "Content-Transfer-Encoding: 8bit\n"
        f"Plural-Forms: {PLURAL_FORMS}\n"
    )
    messages = {b"": header.encode()}
    for entry in entries:
        forms = _forms(entry.get(language, ""))
        if not all(forms):
            continue
        key = _key_of(entry)
        msgid = key.text if key.plural is None else f"{key.text}\0{key.plural}"
        if key.context:
            msgid = f"{key.context}\x04{msgid}"
        messages[msgid.encode()] = "\0".join(forms).encode()
    return messages


def build_mo(entries: list[dict], language: str) -> bytes:
    """Das Binärformat von gettext, sortiert nach Schlüssel und ohne Hashtabelle."""
    messages = sorted(_messages(entries, language).items())
    ids = b"".join(key + b"\0" for key, _ in messages)
    strings = b"".join(value + b"\0" for _, value in messages)
    count = len(messages)
    head = 7 * 4
    ids_at = head + count * 16
    strings_at = ids_at + len(ids)

    key_table, value_table = [], []
    id_offset, string_offset = 0, 0
    for key, value in messages:
        key_table += [len(key), ids_at + id_offset]
        value_table += [len(value), strings_at + string_offset]
        id_offset += len(key) + 1
        string_offset += len(value) + 1
    return (
        struct.pack("<7I", 0x950412DE, 0, count, head, head + count * 8, 0, 0)
        + struct.pack(f"<{count * 2}I", *key_table)
        + struct.pack(f"<{count * 2}I", *value_table)
        + ids
        + strings
    )


def mo_path(language: str) -> Path:
    return ROOT / "locale" / language / "LC_MESSAGES" / "django.mo"


# --- Ablauf -----------------------------------------------------------------------------


def merged(found: dict[Key, Found], known: list[dict]) -> tuple[list[dict], list[str]]:
    """Alle Einträge in fester Reihenfolge und die Texte, die es im Code nicht mehr gibt."""
    by_key = {_key_of(entry): entry for entry in known}
    entries = [by_key.get(key) or _blank(key) for key in found]
    entries += [entry for entry in known if entry.get("context") == CATALOG]
    gone = [
        key.text
        for key, entry in by_key.items()
        if key not in found and entry.get("context") != CATALOG
    ]
    return entries, gone


def main(check: bool) -> int:
    import django
    from django.conf import settings

    if not settings.configured:
        settings.configure(USE_I18N=True, TEMPLATES=[])
        django.setup()

    entries, gone = merged(collect(), read_texts())
    problems = [line for entry in entries for line in problems_of(entry)]
    stale = [
        language
        for language in LANGUAGES
        if not mo_path(language).exists()
        or mo_path(language).read_bytes() != build_mo(entries, language)
    ]
    if not check:
        TEXTS.write_text(
            json.dumps(entries, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
        for language in LANGUAGES:
            mo_path(language).parent.mkdir(parents=True, exist_ok=True)
            mo_path(language).write_bytes(build_mo(entries, language))

    for line in problems:
        print("  ", line)
    for text in gone:
        print("   nicht mehr im Code:", text[:70])
    print(f"{len(entries)} Texte, {len(problems)} offen, {len(gone)} entfallen")
    if not check:
        return 0
    if stale:
        print("Sprachdateien sind nicht aktuell:", ", ".join(stale))
    return 1 if problems or gone or stale else 0


if __name__ == "__main__":
    sys.exit(main("--check" in sys.argv[1:]))
