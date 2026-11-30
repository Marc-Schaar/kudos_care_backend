"""
Migrationen `0011`/`0012`: aus `StravaProfile` werden `Profile` + `StravaConnection`.

Gespielt wird gegen das echte Schema: zurück auf den Stand davor, Altdaten anlegen,
vorwärts migrieren. Geprüft wird, was in Produktion nicht schiefgehen darf: kein Token
geht verloren, Räder und Fahrten hängen weiter am selben Konto, und ein Altprofil ohne
`User` bleibt erreichbar.
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

BEFORE = [
    ("app_auth", "0010_stravaprofile_route_weather_consent_at"),
    ("app_dashboard", "0009_ride_wear_impact_generated_at_and_more"),
    ("app_maintenance", "0028_raise_brake_rain_sensitivity"),
    ("app_radcomputer", "0002_ride_layout_settings"),
]


def _migrate(targets):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(targets)
    return executor.loader.project_state(targets).apps


def _latest():
    executor = MigrationExecutor(connection)
    return executor.loader.graph.leaf_nodes()


class ProfileMigrationTests(TransactionTestCase):
    def tearDown(self):
        # Andere Tests erwarten das aktuelle Schema.
        _migrate(_latest())

    def test_strava_fields_move_to_connection_and_links_survive(self):
        old = _migrate(BEFORE)
        User = old.get_model("auth", "User")
        StravaProfile = old.get_model("app_auth", "StravaProfile")
        Bike = old.get_model("app_maintenance", "Bike")
        Ride = old.get_model("app_dashboard", "Ride")

        user = User.objects.create(username="strava_4711")
        with_user = StravaProfile.objects.create(
            user=user,
            strava_athlete_id=4711,
            access_token="acc",
            refresh_token="ref",
            expires_at=123,
            scope="activity:read_all,activity:write",
            sync_status="success",
            last_sync_count=9,
            weather_consent_at="2026-01-01T00:00:00Z",
        )
        orphan = StravaProfile.objects.create(
            user=None,
            strava_athlete_id=815,
            access_token="a2",
            refresh_token="r2",
            expires_at=1,
        )
        bike = Bike.objects.create(athlete=with_user, name="Renner")
        Ride.objects.create(
            strava_id=99, name="Runde", athlete=with_user, bike=bike, distance=1000
        )

        new = _migrate(_latest())
        Profile = new.get_model("app_auth", "Profile")
        StravaConnection = new.get_model("app_auth", "StravaConnection")
        Ride = new.get_model("app_dashboard", "Ride")
        Bike = new.get_model("app_maintenance", "Bike")

        profile = Profile.objects.get(pk=with_user.pk)
        self.assertEqual(profile.user_id, user.pk)
        self.assertIsNotNone(profile.weather_consent_at)
        strava = StravaConnection.objects.get(profile=profile)
        self.assertEqual(strava.athlete_id, 4711)
        self.assertEqual(
            (strava.access_token, strava.refresh_token, strava.expires_at),
            ("acc", "ref", 123),
        )
        self.assertEqual(strava.scope, "activity:read_all,activity:write")
        self.assertEqual((strava.sync_status, strava.last_sync_count), ("success", 9))

        # Dieselben Zeilen, dieselben FKs.
        self.assertEqual(Bike.objects.get(pk=bike.pk).athlete_id, profile.pk)
        ride = Ride.objects.get(strava_id=99)
        self.assertEqual(ride.athlete_id, profile.pk)
        self.assertEqual(ride.source, "strava")

        # Ohne User wäre das Profil nach dem Umbau unerreichbar.
        orphan_profile = Profile.objects.get(pk=orphan.pk)
        self.assertEqual(orphan_profile.user.username, "strava_815")
        self.assertEqual(
            StravaConnection.objects.get(profile=orphan_profile).athlete_id, 815
        )

    def test_migration_can_be_reversed(self):
        old = _migrate(BEFORE)
        User = old.get_model("auth", "User")
        StravaProfile = old.get_model("app_auth", "StravaProfile")
        StravaProfile.objects.create(
            user=User.objects.create(username="u"),
            strava_athlete_id=31,
            access_token="acc",
            refresh_token="ref",
            expires_at=5,
        )

        _migrate(_latest())
        old = _migrate(BEFORE)

        restored = old.get_model("app_auth", "StravaProfile").objects.get()
        self.assertEqual(
            (restored.strava_athlete_id, restored.access_token, restored.expires_at),
            (31, "acc", 5),
        )
