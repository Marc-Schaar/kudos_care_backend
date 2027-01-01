"""Maße, Zahlen und Datum in der Schreibweise des Lesers."""

from datetime import date

from django.test import SimpleTestCase
from django.utils import translation

from core.region import (
    Units,
    climb,
    current_language,
    current_units,
    days,
    distance,
    full_date,
    measured_in,
    rain,
    speed,
    temperature,
    weekday_and_date,
    written_for,
)


class MeasureTests(SimpleTestCase):
    def test_metric_numbers_follow_the_language(self) -> None:
        with translation.override("de"):
            self.assertEqual(distance(1063.4), "1.063 km")
            self.assertEqual(distance(40, 1), "40,0 km")
        with translation.override("en"):
            self.assertEqual(distance(1063.4), "1,063 km")
        with translation.override("it"):
            self.assertEqual(distance(1063.4), "1.063 km")

    def test_miles_come_with_feet_and_mph(self) -> None:
        with translation.override("en"), measured_in(Units.UK):
            self.assertEqual(distance(160.9344), "100 mi")
            self.assertEqual(speed(40), "25 mph")
            self.assertEqual(climb(1000), "3,281 ft")
            # Großbritannien misst Strecken in Meilen, Temperatur und Regen metrisch.
            self.assertEqual(temperature(10), "10 °C")
            self.assertEqual(rain(3.4), "3.4 mm")

    def test_only_the_us_reads_fahrenheit_and_inches(self) -> None:
        with translation.override("en"), measured_in(Units.US):
            self.assertEqual(temperature(10), "50 °F")
            self.assertEqual(rain(3.4), "0.13 in")

    def test_units_end_with_the_block(self) -> None:
        with measured_in(Units.US):
            self.assertEqual(current_units(), Units.US)
        self.assertEqual(current_units(), Units.METRIC)

    def test_one_day_is_not_plural(self) -> None:
        for language, one, two in (
            ("de", "1 Tag", "2 Tage"),
            ("en", "1 day", "2 days"),
            ("it", "1 giorno", "2 giorni"),
        ):
            with translation.override(language):
                self.assertEqual((days(1), days(2)), (one, two))


class DateTests(SimpleTestCase):
    day = date(2026, 11, 21)

    def test_weekday_and_date(self) -> None:
        with translation.override("de"):
            self.assertEqual(weekday_and_date(self.day), "Samstag, 21. November")
        with translation.override("it"):
            self.assertEqual(weekday_and_date(self.day), "sabato 21 novembre")
        with translation.override("en"):
            self.assertEqual(weekday_and_date(self.day), "Saturday, 21 November")
            with measured_in(Units.US):
                self.assertEqual(weekday_and_date(self.day), "Saturday, November 21")

    def test_full_date_never_leaves_the_order_open(self) -> None:
        with translation.override("en"):
            self.assertEqual(full_date(self.day), "21 November 2026")
            with measured_in(Units.US):
                self.assertEqual(full_date(self.day), "November 21, 2026")


class LanguageTests(SimpleTestCase):
    def test_a_region_does_not_make_a_new_language(self) -> None:
        with translation.override("en-gb"):
            self.assertEqual(current_language(), "en")

    def test_stored_ai_texts_know_language_and_units(self) -> None:
        with translation.override("en"), measured_in(Units.US):
            self.assertEqual(written_for(), "en-us")
