import time
from unittest.mock import Mock, patch

import requests
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APITestCase

from app_auth.testing import make_profile
from app_radcomputer.models import RadcomputerSettings, SavedPlace


def login_as(client, user, athlete_id: int) -> None:
    client.force_login(user)
    session = client.session
    session.save()


def fake(status=200, json=None, content=b""):
    res = Mock()
    res.status_code = status
    res.json.return_value = json if json is not None else {}
    res.content = content
    return res


class RadcomputerTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create(username="strava_4711")
        self.profile = make_profile(
            user=self.user,
            strava_athlete_id=4711,
            access_token="acc-1",
            refresh_token="ref-1",
            expires_at=int(time.time()) + 3600,
            scope="activity:read_all,activity:write,profile:read_all,read_all",
        )
        self.client.force_login(self.user)
        session = self.client.session
        session.save()

    def test_requires_login(self):
        self.client.logout()
        self.assertIn(
            self.client.get("/api/radcomputer/routes/").status_code, (401, 403)
        )

    @patch("app_auth.api.utils.requests.post")
    @patch("app_auth.api.utils.requests.request")
    def test_401_triggers_one_forced_refresh(self, request, post):
        post.return_value = fake(
            json={
                "access_token": "acc-2",
                "refresh_token": "ref-2",
                "expires_at": int(time.time()) + 3600,
            }
        )
        request.side_effect = [fake(401), fake(json=[])]
        res = self.client.get("/api/radcomputer/routes/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            request.call_args.kwargs["headers"]["Authorization"], "Bearer acc-2"
        )

    @patch("app_auth.api.utils.requests.post")
    def test_revoked_access_asks_to_log_in_again(self, post):
        post.return_value = Mock(
            raise_for_status=Mock(side_effect=__import__("requests").HTTPError("400"))
        )
        self.profile.strava.expires_at = 0
        self.profile.strava.save()
        self.assertEqual(self.client.get("/api/radcomputer/routes/").status_code, 401)

    @patch("app_auth.api.utils.requests.request")
    def test_routes_rides_first_with_string_ids(self, request):
        request.return_value = fake(
            json=[
                {"id": 1, "id_str": "3344556677889900112", "name": "Lauf", "type": 2},
                {
                    "id": 2,
                    "id_str": "3344556677889900113",
                    "name": "Runde",
                    "type": 1,
                    "distance": 42000,
                    "map": {"summary_polyline": "_p~iF~ps|U_ulLnnqC"},
                },
            ]
        )
        res = self.client.get("/api/radcomputer/routes/")
        self.assertEqual([r["name"] for r in res.data["routes"]], ["Runde", "Lauf"])
        self.assertEqual(res.data["routes"][0]["id"], "3344556677889900113")
        # Umriss für die Liste; ohne `map` bleibt das Feld leer statt zu fehlen
        self.assertEqual(res.data["routes"][0]["polyline"], "_p~iF~ps|U_ulLnnqC")
        self.assertEqual(res.data["routes"][1]["polyline"], "")
        self.assertIn("/athletes/4711/routes", request.call_args.args[1])

    @patch("app_auth.api.utils.requests.request", return_value=fake(content=b"<gpx/>"))
    def test_route_gpx(self, request):
        res = self.client.get("/api/radcomputer/routes/3344556677889900113/gpx/")
        self.assertEqual(res.content, b"<gpx/>")
        self.assertTrue(
            request.call_args.args[1].endswith("/routes/3344556677889900113/export_gpx")
        )

    def test_route_gpx_rejects_non_numeric_id(self):
        self.assertEqual(
            self.client.get("/api/radcomputer/routes/abc/gpx/").status_code, 400
        )

    def test_me_reports_radcomputer_permissions(self):
        res = self.client.get("/api/strava/me/")
        self.assertTrue(res.data["can_upload"])
        self.assertTrue(res.data["private_routes"])


class RadcomputerSettingsTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create(username="strava_4711")
        self.profile = make_profile(
            user=self.user,
            strava_athlete_id=4711,
            access_token="a",
            refresh_token="r",
            expires_at=0,
        )
        login_as(self.client, self.user, 4711)

    def test_get_without_stored_settings_returns_defaults(self):
        res = self.client.get("/api/radcomputer/settings/")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.data["stored"])
        self.assertEqual(res.data["ftp"], 200)
        self.assertEqual(res.data["theme"], "night")
        self.assertFalse(RadcomputerSettings.objects.exists())

    def test_put_creates_then_partial_update_keeps_other_fields(self):
        res = self.client.put(
            "/api/radcomputer/settings/",
            {"ftp": 250, "theme": "day"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["stored"])
        res = self.client.put(
            "/api/radcomputer/settings/", {"audio": "beep"}, format="json"
        )
        stored = RadcomputerSettings.objects.get(profile=self.profile)
        self.assertEqual((stored.ftp, stored.theme, stored.audio), (250, "day", "beep"))
        self.assertTrue(self.client.get("/api/radcomputer/settings/").data["stored"])

    def test_rejects_out_of_range_and_unknown_choice(self):
        for body in ({"ftp": 5000}, {"auto_pause_kmh": 0}, {"theme": "pink"}):
            res = self.client.put("/api/radcomputer/settings/", body, format="json")
            self.assertEqual(res.status_code, 400, body)

    def test_requires_login(self):
        self.client.logout()
        self.assertIn(
            self.client.get("/api/radcomputer/settings/").status_code, (401, 403)
        )


class SavedPlaceTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create(username="strava_4711")
        self.profile = make_profile(
            user=self.user,
            strava_athlete_id=4711,
            access_token="a",
            refresh_token="r",
            expires_at=0,
        )
        login_as(self.client, self.user, 4711)

    def add(self, name="Zuhause", lat=52.5163, lon=13.3777):
        return self.client.post(
            "/api/radcomputer/places/",
            {"name": name, "lat": lat, "lon": lon},
            format="json",
        )

    def test_place_is_stored_encrypted_and_listed_in_plaintext(self):
        res = self.add()
        self.assertEqual(res.status_code, 201)
        raw = SavedPlace.objects.get().ciphertext
        # Weder Name noch Koordinaten dürfen im Klartext in der Datenbank stehen.
        for plain in ("Zuhause", "52.5163", "13.3777"):
            self.assertNotIn(plain, raw)
        listed = self.client.get("/api/radcomputer/places/").data
        self.assertEqual(
            listed,
            [{"id": res.data["id"], "name": "Zuhause", "lat": 52.5163, "lon": 13.3777}],
        )

    def test_same_name_replaces_existing_place(self):
        first = self.add(lat=50, lon=8)
        second = self.add(lat=51, lon=9)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.data["id"], second.data["id"])
        self.assertEqual(SavedPlace.objects.count(), 1)
        self.assertEqual(SavedPlace.objects.get().data["lat"], 51)

    def test_delete_and_athlete_scoping(self):
        other_user = User.objects.create(username="strava_9")
        other = make_profile(
            user=other_user,
            strava_athlete_id=9,
            access_token="a",
            refresh_token="r",
            expires_at=0,
        )
        foreign = SavedPlace(profile=other)
        foreign.data = {"name": "Fremd", "lat": 1, "lon": 2}
        foreign.save()

        self.assertEqual(self.client.get("/api/radcomputer/places/").data, [])
        res = self.client.delete(f"/api/radcomputer/places/{foreign.id}/")
        self.assertEqual(res.status_code, 404)
        self.assertTrue(SavedPlace.objects.filter(id=foreign.id).exists())

        own = self.add().data["id"]
        self.assertEqual(
            self.client.delete(f"/api/radcomputer/places/{own}/").status_code, 204
        )
        self.assertFalse(SavedPlace.objects.filter(id=own).exists())

    def test_rejects_invalid_coordinates(self):
        self.assertEqual(self.add(lat=91).status_code, 400)
        self.assertEqual(self.add(name="").status_code, 400)

    def test_undecryptable_entry_is_skipped_not_fatal(self):
        self.add()
        broken = SavedPlace.objects.create(profile=self.profile, ciphertext="kaputt")
        with self.assertLogs("my_app_debug", level="ERROR") as logs:
            listed = self.client.get("/api/radcomputer/places/").data
        self.assertEqual([p["name"] for p in listed], ["Zuhause"])
        self.assertIn(str(broken.id), logs.output[0])

    def test_account_deletion_removes_places_and_settings(self):
        self.add()
        self.client.put("/api/radcomputer/settings/", {"ftp": 300}, format="json")
        res = self.client.delete("/api/strava/me/?confirm=true")
        self.assertIn(res.status_code, (200, 204))
        self.assertFalse(SavedPlace.objects.exists())
        self.assertFalse(RadcomputerSettings.objects.exists())


WIND_URL = "/api/radcomputer/wind/"


def open_meteo(current: dict | None = None, status: int = 200) -> Mock:
    res = Mock()
    res.status_code = status
    res.json.return_value = {
        "current": (
            current
            if current is not None
            else {
                "time": "2026-11-15T10:45",
                "wind_speed_10m": 18.4,
                "wind_direction_10m": 250,
                "wind_gusts_10m": 33.1,
                "temperature_2m": 7.5,
                "precipitation": 0.4,
            }
        )
    }
    if status >= 400:
        res.raise_for_status.side_effect = requests.HTTPError(str(status))
    else:
        res.raise_for_status.return_value = None
    return res


@patch("app_radcomputer.views.requests.get")
class WindTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create(username="strava_4711")
        self.profile = make_profile(
            user=self.user,
            strava_athlete_id=4711,
            access_token="acc-1",
            refresh_token="ref-1",
            expires_at=int(time.time()) + 3600,
            weather_consent_at=timezone.now(),
        )
        login_as(self.client, self.user, 4711)

    def wind(self, lat="51.23456", lon="6.78912"):
        return self.client.get(WIND_URL, {"lat": lat, "lon": lon})

    def test_returns_current_wind(self, get):
        get.return_value = open_meteo()
        res = self.wind()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.data,
            {
                "speed_kmh": 18.4,
                "gusts_kmh": 33.1,
                "temperature_c": 7.5,
                "precipitation_mm": 0.4,
                "direction_deg": 250.0,
                "observed_at": "2026-11-15T10:45Z",
                "lat": 51.23,
                "lon": 6.79,
            },
        )

    def test_sends_only_rounded_coordinates(self, get):
        get.return_value = open_meteo()
        self.wind()
        params = get.call_args.kwargs["params"]
        self.assertEqual((params["latitude"], params["longitude"]), (51.23, 6.79))
        self.assertEqual(params["wind_speed_unit"], "kmh")

    def test_without_consent_nothing_leaves_the_server(self, get):
        self.profile.weather_consent_at = None
        self.profile.save()
        res = self.wind()
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["code"], "weather_consent_required")
        get.assert_not_called()

    def test_nearby_positions_share_the_cache(self, get):
        get.return_value = open_meteo()
        self.wind(lat="51.2341", lon="6.7901")
        res = self.wind(lat="51.2349", lon="6.7898")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(get.call_count, 1)

    def test_rejects_missing_or_invalid_coordinates(self, get):
        for lat, lon in (("", "6.7"), ("abc", "6.7"), ("91", "6.7"), ("51", "181")):
            with self.subTest(lat=lat, lon=lon):
                self.assertEqual(self.wind(lat=lat, lon=lon).status_code, 400)
        self.assertEqual(self.client.get(WIND_URL).status_code, 400)
        get.assert_not_called()

    def test_open_meteo_failure_is_502_and_not_cached(self, get):
        get.side_effect = requests.ConnectionError("down")
        self.assertEqual(self.wind().status_code, 502)
        get.side_effect = None
        get.return_value = open_meteo()
        self.assertEqual(self.wind().status_code, 200)

    def test_http_error_and_missing_values_are_502(self, get):
        get.return_value = open_meteo(status=500)
        self.assertEqual(self.wind().status_code, 502)
        get.return_value = open_meteo(current={"time": "2026-11-15T10:45"})
        self.assertEqual(self.wind().status_code, 502)

    def test_missing_gusts_are_null(self, get):
        get.return_value = open_meteo(
            current={"wind_speed_10m": 5, "wind_direction_10m": 360}
        )
        res = self.wind()
        self.assertIsNone(res.data["gusts_kmh"])
        self.assertIsNone(res.data["observed_at"])
        self.assertEqual(res.data["direction_deg"], 0.0)

    def test_guest_needs_to_agree_first(self, get):
        self.client.logout()
        res = self.wind()
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["code"], "weather_consent_required")
        get.assert_not_called()

    def test_guest_who_agreed_gets_wind(self, get):
        get.return_value = open_meteo()
        self.client.logout()
        res = self.client.get(
            WIND_URL, {"lat": "51.23456", "lon": "6.78912", "consent": "1"}
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["speed_kmh"], 18.4)

    def test_consent_parameter_does_not_overrule_the_account(self, get):
        self.profile.weather_consent_at = None
        self.profile.save()
        res = self.client.get(WIND_URL, {"lat": "51.2", "lon": "6.7", "consent": "1"})
        self.assertEqual(res.status_code, 403)
        get.assert_not_called()


class RadcomputerLayoutSettingsTests(APITestCase):
    """Kartenstil und frei belegbare Datenseiten."""

    def setUp(self):
        self.user = User.objects.create(username="strava_4712")
        self.profile = make_profile(
            user=self.user,
            strava_athlete_id=4712,
            access_token="a",
            refresh_token="r",
            expires_at=0,
        )
        login_as(self.client, self.user, 4712)

    def put(self, body):
        return self.client.put("/api/radcomputer/settings/", body, format="json")

    def test_defaults_to_cycling_map_and_client_layout(self):
        res = self.client.get("/api/radcomputer/settings/")
        self.assertEqual(res.data["map_style"], "cyclosm")
        self.assertEqual(res.data["data_pages"], [])

    def test_stores_pages_and_trims_names(self):
        pages = [
            {"name": " Tempo ", "fields": ["speed", "power3s", "hr"]},
            {"name": "Klingel", "fields": ["bell"]},
        ]
        res = self.put({"data_pages": pages, "map_style": "topo"})
        self.assertEqual(res.status_code, 200)
        stored = RadcomputerSettings.objects.get(profile=self.profile)
        self.assertEqual(stored.map_style, "topo")
        self.assertEqual(
            stored.data_pages[0], {"name": "Tempo", "fields": pages[0]["fields"]}
        )

    def test_bell_sound_defaults_to_classic_and_can_be_chosen(self):
        self.assertEqual(
            self.client.get("/api/radcomputer/settings/").data["bell_sound"], "classic"
        )
        for sound in ("ice_cream", "horn", "ding_dong"):
            self.assertEqual(self.put({"bell_sound": sound}).status_code, 200)
        stored = RadcomputerSettings.objects.get(profile=self.profile)
        self.assertEqual(stored.bell_sound, "ding_dong")
        self.assertEqual(self.put({"bell_sound": "hupe"}).status_code, 400)

    def test_unknown_field_keys_pass_so_new_client_fields_need_no_backend(self):
        res = self.put({"data_pages": [{"name": "Neu", "fields": ["somethingNew2"]}]})
        self.assertEqual(res.status_code, 200)

    def test_rejects_malformed_layouts(self):
        too_many_pages = [{"name": f"S{i}", "fields": ["speed"]} for i in range(9)]
        bad = [
            {"data_pages": "speed"},
            {"data_pages": too_many_pages},
            {"data_pages": [{"name": "Leer", "fields": []}]},
            {"data_pages": [{"name": "Viel", "fields": ["speed"] * 9}]},
            {"data_pages": [{"name": "", "fields": ["speed"]}]},
            {"data_pages": [{"name": "x" * 21, "fields": ["speed"]}]},
            {"data_pages": [{"name": "Böse", "fields": ["<script>"]}]},
            {"data_pages": [{"name": "Zahl", "fields": [3]}]},
            {"map_style": "satellite"},
        ]
        for body in bad:
            self.assertEqual(self.put(body).status_code, 400, body)


class SavedWorkoutTests(APITestCase):
    """Einmal geladene Trainings bleiben im Konto."""

    URL = "/api/radcomputer/workouts/"

    def setUp(self):
        self.profile = make_profile(email="rolle@example.com")
        self.client.force_authenticate(self.profile.user)

    def save(self, file_name="sweetspot.zwo", **extra):
        body = {"name": "Sweetspot", "file_name": file_name, "content": "<workout/>\n"}
        return self.client.post(self.URL, {**body, **extra}, format="json")

    def test_saves_the_file_unchanged_and_lists_it(self):
        self.assertEqual(self.save().status_code, 201)
        listed = self.client.get(self.URL).data
        self.assertEqual([w["name"] for w in listed], ["Sweetspot"])
        self.assertEqual(listed[0]["content"], "<workout/>\n")

    def test_same_file_is_replaced_and_moves_to_the_top(self):
        self.save("a.zwo")
        self.save("b.erg")
        self.assertEqual(self.save("a.zwo", name="Neu").status_code, 200)
        listed = self.client.get(self.URL).data
        self.assertEqual([w["file_name"] for w in listed], ["a.zwo", "b.erg"])
        self.assertEqual(listed[0]["name"], "Neu")

    def test_rejects_other_files_and_huge_ones(self):
        self.assertEqual(self.save("training.fit").status_code, 400)
        self.assertEqual(self.save(content="x" * 100_001).status_code, 400)

    def test_limit_applies_only_to_new_files(self):
        with patch("app_radcomputer.views.MAX_WORKOUTS", 1):
            self.assertEqual(self.save("a.zwo").status_code, 201)
            self.assertEqual(self.save("b.zwo").status_code, 400)
            self.assertEqual(self.save("a.zwo").status_code, 200)

    def test_belongs_to_its_owner(self):
        workout_id = self.save().data["id"]
        other = make_profile(email="fremd@example.com")
        self.client.force_authenticate(other.user)
        self.assertEqual(self.client.get(self.URL).data, [])
        url = f"{self.URL}{workout_id}/"
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.client.force_authenticate(self.profile.user)
        self.assertEqual(self.client.delete(url).status_code, 204)

    def test_needs_a_login(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(self.URL).status_code, 403)

    def test_trainer_mount_is_a_setting(self):
        url = "/api/radcomputer/settings/"
        self.assertEqual(self.client.get(url).data["trainer_mount"], "direct")
        res = self.client.put(url, {"trainer_mount": "wheel_on"}, format="json")
        self.assertEqual(res.status_code, 200)
        res = self.client.put(url, {"trainer_mount": "wand"}, format="json")
        self.assertEqual(res.status_code, 400)
