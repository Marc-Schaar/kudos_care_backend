"""Nachrichten aufs Gerät: Verschlüsselung, Ausweis, Anmeldung, Versand."""

import json
from unittest.mock import MagicMock, patch

import requests
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APITestCase

from app_auth.testing import make_profile
from app_notifications.models import PushKey, PushSubscription
from app_notifications.web_push import (
    PushMessage,
    authorization,
    b64,
    encrypt,
    is_push_service,
    public_bytes,
    send_push,
    server_public_key,
    unb64,
)

CHROME = "https://fcm.googleapis.com/fcm/send/abc"
DEVICE_KEY = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
DEVICE_AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
MESSAGE = PushMessage(title="Kette: 63 km drüber", body="Renner.", path="/app")


def device_json(endpoint=CHROME, p256dh=DEVICE_KEY, auth=DEVICE_AUTH):
    return {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}


class EncryptionTests(SimpleTestCase):
    def test_example_from_rfc_8291(self):
        """Anhang A: gleiche Schlüssel, gleiches Salz, Byte für Byte dasselbe Ergebnis."""
        sender = ec.derive_private_key(
            int.from_bytes(unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw")),
            ec.SECP256R1(),
        )
        body = encrypt(
            b"When I grow up, I want to be a watermelon",
            DEVICE_KEY,
            DEVICE_AUTH,
            salt=unb64("DGv6ra1nlYgDCS1FRnbzlw"),
            sender=sender,
        )
        self.assertEqual(
            b64(body),
            "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIg"
            "Dll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVB"
            "St2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN",
        )

    def test_only_the_push_services_of_the_browsers(self):
        for good in (
            CHROME,
            "https://updates.push.services.mozilla.com/wpush/v2/x",
            "https://web.push.apple.com/x",
            "https://db5p.notify.windows.com/w/?token=x",
        ):
            self.assertTrue(is_push_service(good), good)
        for bad in (
            "http://fcm.googleapis.com/x",
            "https://fcm.googleapis.com:8080/x",
            "https://fcm.googleapis.com@localhost/x",
            "https://fcm.googleapis.com.example.org/x",
            "https://evilpush.apple.com/x",
            "https://127.0.0.1/x",
            "https://[::1/x",
        ):
            self.assertFalse(is_push_service(bad), bad)


class ServerKeyTests(TestCase):
    def test_key_is_made_once_and_stored_encrypted(self):
        first = server_public_key()
        self.assertEqual(server_public_key(), first)
        self.assertEqual(len(unb64(first)), 65)
        self.assertNotIn(first, PushKey.objects.get().ciphertext)

    def test_token_is_signed_for_this_service(self):
        header = authorization(CHROME, now=1_000_000)
        token = header.removeprefix("vapid t=").split(", k=")[0]
        signing_input, signature = token.rsplit(".", 1)
        claims = json.loads(unb64(signing_input.split(".")[1]))
        self.assertEqual(claims["aud"], "https://fcm.googleapis.com")
        self.assertLessEqual(claims["exp"] - 1_000_000, 24 * 3600)

        raw = unb64(signature)
        der = encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
        key = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), unb64(server_public_key())
        )
        key.verify(der, signing_input.encode(), ec.ECDSA(hashes.SHA256()))


class SendPushTests(TestCase):
    def setUp(self):
        self.profile = make_profile(email="push@example.org")
        self.device = self.profile.push_subscriptions.create(
            endpoint=CHROME, p256dh=DEVICE_KEY, auth=DEVICE_AUTH
        )

    def post(self, status):
        return patch(
            "app_notifications.web_push.requests.post",
            return_value=MagicMock(status_code=status),
        )

    def test_accepted(self):
        with self.post(201) as post:
            self.assertTrue(send_push(self.profile, MESSAGE))
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertNotIn(b"Renner", post.call_args.kwargs["data"])

    def test_gone_device_is_forgotten(self):
        with self.post(410):
            self.assertFalse(send_push(self.profile, MESSAGE))
        self.assertFalse(PushSubscription.objects.exists())

    def test_trouble_keeps_the_device_and_logs_no_address(self):
        with patch(
            "app_notifications.web_push.requests.post",
            side_effect=requests.ConnectionError(CHROME),
        ):
            with self.assertLogs("app_notifications.web_push", "WARNING") as logs:
                self.assertFalse(send_push(self.profile, MESSAGE))
        self.assertTrue(PushSubscription.objects.exists())
        self.assertNotIn("googleapis", "".join(logs.output))

    def test_one_of_two_devices_is_enough(self):
        self.profile.push_subscriptions.create(
            endpoint=CHROME + "2", p256dh=DEVICE_KEY, auth=DEVICE_AUTH
        )
        answers = [MagicMock(status_code=410), MagicMock(status_code=201)]
        with patch("app_notifications.web_push.requests.post", side_effect=answers):
            self.assertTrue(send_push(self.profile, MESSAGE))


class PushDeviceViewTests(APITestCase):
    url = "/api/notifications/push/"

    def setUp(self):
        self.profile = make_profile(email="push@example.org")
        self.client.force_login(self.profile.user)

    def test_public_key_for_the_browser(self):
        self.assertEqual(
            self.client.get(self.url).data, {"public_key": server_public_key()}
        )

    def test_sign_up_twice_is_one_device(self):
        for _attempt in range(2):
            res = self.client.post(self.url, device_json(), format="json")
            self.assertEqual(res.status_code, 204)
        self.assertEqual(self.profile.push_subscriptions.count(), 1)

    def test_device_moves_to_the_account_that_signs_in(self):
        other = make_profile(email="vorher@example.org")
        other.push_subscriptions.create(
            endpoint=CHROME, p256dh=DEVICE_KEY, auth=DEVICE_AUTH
        )
        self.client.post(self.url, device_json(), format="json")
        self.assertEqual(PushSubscription.objects.get().profile, self.profile)

    def test_rejects_foreign_addresses_and_broken_keys(self):
        other_curve = b64(
            public_bytes(ec.generate_private_key(ec.SECP256K1()).public_key())
        )
        for body in (
            device_json(endpoint="https://localhost/x"),
            device_json(p256dh="AAAA"),
            device_json(p256dh=other_curve),
            device_json(auth="AAAA"),
            device_json(auth="ä"),
        ):
            res = self.client.post(self.url, body, format="json")
            self.assertEqual(res.status_code, 400, body)
        self.assertFalse(PushSubscription.objects.exists())

    def test_old_devices_make_room(self):
        for number in range(12):
            self.client.post(self.url, device_json(f"{CHROME}{number}"), format="json")
        endpoints = self.profile.push_subscriptions.values_list("endpoint", flat=True)
        self.assertEqual(len(endpoints), 10)
        self.assertIn(f"{CHROME}11", endpoints)
        self.assertNotIn(f"{CHROME}0", endpoints)

    def test_sign_off_only_touches_own_devices(self):
        other = make_profile(email="anderer@example.org")
        other.push_subscriptions.create(
            endpoint=CHROME, p256dh=DEVICE_KEY, auth=DEVICE_AUTH
        )
        self.client.delete(self.url, {"endpoint": CHROME}, format="json")
        self.assertEqual(other.push_subscriptions.count(), 1)

        self.client.force_login(other.user)
        self.client.delete(self.url, {"endpoint": CHROME}, format="json")
        self.assertEqual(other.push_subscriptions.count(), 0)

    def test_needs_an_account(self):
        self.client.logout()
        self.assertIn(self.client.get(self.url).status_code, (401, 403))
