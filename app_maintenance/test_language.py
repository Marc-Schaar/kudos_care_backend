"""Katalognamen und KI-Texte in der Sprache der Anfrage, gespeichert bleibt Deutsch."""

from unittest.mock import patch

from django.utils import translation
from rest_framework import status

from app_maintenance.models import (
    BikeAssembly,
    Component,
    ComponentGroup,
    ComponentSlot,
    ComponentTemplate,
    MaintenanceInterval,
)
from app_maintenance.testing import MaintenanceTestCase

EN = {"Accept-Language": "en"}
GENERATE = "app_maintenance.api.views.generate_reviewed_text"


class CatalogNamesTests(MaintenanceTestCase):
    def setUp(self) -> None:
        super().setUp()
        # `LocaleMiddleware` stellt die Sprache um und nicht zurück: erst die nächste
        # Anfrage setzt sie neu, der nächste Test aber nicht.
        self.addCleanup(translation.deactivate)
        self.group = ComponentGroup.objects.get(name="Laufrad hinten")
        self.assembly = BikeAssembly.objects.create(
            bike=self.bike, group=self.group, installed_at=self.today()
        )
        self.slot = ComponentSlot.objects.create(
            bike=self.bike,
            assembly=self.assembly,
            template=ComponentTemplate.objects.catalog().get(name="Reifen hinten"),
        )
        Component.objects.create(slot=self.slot, installed_at=self.today())
        self.interval = MaintenanceInterval.objects.create(
            bike=self.bike,
            assembly=self.assembly,
            label="Tubeless Dichtmilch hinten",
            interval_days=120,
            last_done_at=self.today(),
        )

    def assemblies(self, **headers) -> dict:
        res = self.client.get(
            f"/api/maintenance/bikes/{self.bike.pk}/assemblies/", headers=headers
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return res.json()

    def test_names_follow_the_request(self) -> None:
        german, english = str(self.assemblies()), str(self.assemblies(**EN))
        for name in ("Laufrad hinten", "Reifen hinten", "Tubeless Dichtmilch hinten"):
            self.assertIn(name, german)
            self.assertNotIn(name, english)
        for name in ("Rear wheel", "Rear tire", "Rear tubeless sealant"):
            self.assertIn(name, english)

    def test_sending_the_translation_back_changes_nothing(self) -> None:
        """Das Blatt zum Umbenennen schickt das Feld mit, auch wenn es niemand anfasst."""
        res = self.client.patch(
            f"/api/maintenance/intervals/{self.interval.pk}/",
            {"label": "Rear tubeless sealant", "interval_days": 90},
            format="json",
            headers=EN,
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual(res.data["label"], "Rear tubeless sealant")
        self.interval.refresh_from_db()
        self.assertEqual(self.interval.label, "Tubeless Dichtmilch hinten")
        self.assertEqual(self.interval.interval_days, 90)

    def test_own_names_are_never_translated(self) -> None:
        self.client.patch(
            f"/api/maintenance/intervals/{self.interval.pk}/",
            {"label": "Milch"},
            format="json",
            headers=EN,
        )
        self.assertIn("Milch", str(self.assemblies(**EN)))

    def test_own_template_with_a_catalog_name_keeps_it(self) -> None:
        own = ComponentTemplate.objects.create(
            name="Kette",
            category="drivetrain",
            owner=self.profile,
        )
        with translation.override("en"):
            self.assertEqual(own.label, "Kette")

    def test_ai_text_is_written_again_in_the_new_language(self) -> None:
        self.profile.ai_consent_at = self._now
        self.profile.save(update_fields=["ai_consent_at"])
        url = f"/api/maintenance/bikes/{self.bike.pk}/condition-report/"

        with patch(GENERATE) as ask:
            ask.return_value = "Alles gut."
            self.assertFalse(self.client.get(url).data["cached"])
            self.assertTrue(self.client.get(url).data["cached"])

            ask.return_value = "All good."
            english = self.client.get(url, headers=EN).data
            self.assertFalse(english["cached"])
            self.assertEqual(english["report"], "All good.")
            self.assertIn("Englisch", str(ask.call_args))
