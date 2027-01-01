# Texte und Übersetzungen des Servers

Deutsch ist die Quellsprache und steht im Code, in den Mailvorlagen und im Teilekatalog.
Englisch und Italienisch stehen in `locale/texts.json`, je Text ein Eintrag mit `de`, `en` und
`it`. Daraus baut `texts.py` die `locale/<sprache>/LC_MESSAGES/django.mo`, die Django liest. Die
`.mo`-Dateien gehören ins Repository: gettext muss weder hier noch auf dem Server installiert sein.

## Neuer oder geänderter Text

1. Deutsch schreiben und markieren:
   - Python in einer Funktion: `_("Diese Fahrt ist schon da.")` mit `gettext as _`
   - Python auf Modulebene oder im Model: `_lazy("Rennrad")` mit `gettext_lazy as _lazy`
   - gespeichert und später gezeigt: `gettext_noop("Synchronisation fehlgeschlagen")`, übersetzt
     wird beim Ausgeben mit `_(wert)`
   - Mail: `{% translate "Anmelden" %}` oder `{% blocktranslate trimmed with … %}`
   - Mehrzahl: `ngettext("{n} Teil", "{n} Teile", n).format(n=n)`
2. `python tools/i18n/texts.py` trägt neue Texte in `texts.json` ein und nennt die offenen.
3. Dort `en` und `it` ausfüllen, Platzhalter wie `{n}` oder `%(bike)s` übernehmen.
4. `python tools/i18n/texts.py` noch einmal, bis „0 offen“ dasteht.

`--check` ändert nichts und schlägt fehl, wenn etwas fehlt. Dasselbe prüft `core/test_texts.py`.

## Teilekatalog

Namen und Hinweise aus `ComponentGroup`/`ComponentTemplate` stehen in der Datenbank. Ein neuer
Name kommt von Hand in `texts.json`, mit `"context": "Katalog"`. Der Test nennt, was fehlt.

## Stolperfallen

- **Nie in den Platz der Variablen formatieren:** `_(f"…{name}")` findet keine Übersetzung. Erst
  übersetzen, dann `.format(name=name)`.
- **Ein Satz bleibt ein Text**, die Reihenfolge ist in jeder Sprache anders.
- **`_` nicht als Wegwerfname** benutzen, wo Texte markiert sind: `a, _ = …` überschreibt gettext.
- **Mit dem deutschen Namen rechnen, den übersetzten zeigen.** Wer an `template.name` etwas erkennt,
  nimmt nie `label`.
- **Zahlen mit Einheit** kommen aus `core/region.py`, nie „km“ in den Text schreiben.

Wortliste und Ton stehen im Frontend (`tools/i18n/README.md` dort). Was Mail und App gemeinsam
sagen („noch 709 km“, „drüber“, „bald fällig“), heißt an beiden Stellen gleich.
