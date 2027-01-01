"""
Jeder Text des Servers steht in drei Sprachen. Schlägt hier etwas fehl, hilft fast immer
`python tools/i18n/texts.py` und danach die offenen Zeilen in `locale/texts.json`.
"""

from django.test import SimpleTestCase, TestCase
from django.utils import translation

from app_maintenance.catalog import CATALOG, catalog_label
from app_maintenance.models import ComponentGroup, ComponentTemplate
from tools.i18n import texts


class TextsTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.entries, cls.gone = texts.merged(texts.collect(), texts.read_texts())

    def test_everything_is_translated(self) -> None:
        problems = [p for entry in self.entries for p in texts.problems_of(entry)]
        self.assertEqual(problems, [])

    def test_nothing_is_left_over(self) -> None:
        self.assertEqual(self.gone, [])

    def test_language_files_match_the_texts(self) -> None:
        for language in texts.LANGUAGES:
            with self.subTest(language):
                self.assertEqual(
                    texts.mo_path(language).read_bytes(),
                    texts.build_mo(self.entries, language),
                )

    def test_a_missing_placeholder_is_a_problem(self) -> None:
        entry = {"de": "noch {distance}", "en": "left", "it": "ancora {distance}"}
        self.assertEqual(
            texts.problems_of(entry), ["en, Platzhalter {distance}: noch {distance}"]
        )


class CatalogTests(TestCase):
    def test_every_catalog_name_and_note_is_translated(self) -> None:
        in_database = {
            text
            for rows in (ComponentGroup.objects, ComponentTemplate.objects.catalog())
            for row in rows.values_list("name", "notes")
            for text in row
            if text
        }
        translated = {
            entry["de"]
            for entry in texts.read_texts()
            if entry.get("context") == CATALOG
        }
        self.assertEqual(in_database - translated, set())
        self.assertEqual(translated - in_database, set())

    def test_names_follow_the_language(self) -> None:
        for language, name in (("de", "Kette"), ("en", "Chain"), ("it", "Catena")):
            with translation.override(language):
                self.assertEqual(catalog_label("Kette"), name)

    def test_own_names_stay(self) -> None:
        with translation.override("en"):
            self.assertEqual(catalog_label("Meine Zauberkette"), "Meine Zauberkette")
            self.assertEqual(catalog_label(""), "")
