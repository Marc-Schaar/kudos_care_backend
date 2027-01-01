"""
Web Push: eine Nachricht an die Geräte eines Nutzers, auch wenn die App zu ist.

Verschlüsselt nach RFC 8291 (`aes128gcm`, RFC 8188), ausgewiesen nach RFC 8292 (VAPID). Beides
sind ein paar Zeilen mit `cryptography`, das ohnehin da ist; die üblichen Pakete dafür bringen
einen zweiten HTTP-Client mit.

**Der Endpoint kommt vom Browser, also vom Nutzer.** Damit niemand den Server an beliebige
Adressen schickt, gelten nur die Dienste der Browserhersteller (`is_push_service`), und
Weiterleitungen werden nicht verfolgt.

Nie loggen: Endpoint (er ist die Adresse eines Geräts) und Inhalt.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from functools import lru_cache
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings

from app_auth.models import Profile
from app_radcomputer.crypto import decrypt_json, encrypt_json

from .models import PushKey, PushSubscription

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 8
#: Die Dienste nehmen höchstens 4096 Byte, verschlüsselt. Mehr liest ohnehin niemand.
MAX_BODY_CHARS = 400
RECORD_SIZE = 4096
TOKEN_SECONDS = 12 * 60 * 60

#: Chrome und Android, Firefox, Safari, Edge.
PUSH_HOSTS = ("fcm.googleapis.com",)
PUSH_DOMAINS = (".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")


@dataclass(frozen=True)
class PushMessage:
    title: str
    body: str
    #: Wohin ein Tipp führt, ab der Wurzel der App.
    path: str
    #: So lange versucht der Dienst es, wenn das Gerät aus ist.
    ttl_seconds: int = 12 * 60 * 60


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def is_push_service(endpoint: str) -> bool:
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "https"
        and port in (None, 443)
        and not parts.username
        and not parts.password
        and (host in PUSH_HOSTS or host.endswith(PUSH_DOMAINS))
    )


def public_bytes(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def parse_device_key(text: str) -> ec.EllipticCurvePublicKey:
    """Der Schlüssel des Geräts (`p256dh`). ValueError, wenn er keiner ist."""
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(text))


# ── Verschlüsselung (RFC 8291) ───────────────────────────────────────────────────────────


def _hmac(key: bytes, data: bytes) -> bytes:
    mac = hmac.HMAC(key, hashes.SHA256())
    mac.update(data)
    return mac.finalize()


def encrypt(
    plaintext: bytes,
    p256dh: str,
    auth: str,
    salt: bytes | None = None,
    sender: ec.EllipticCurvePrivateKey | None = None,
) -> bytes:
    """`salt` und `sender` nur für den Test mit den Werten aus dem RFC, sonst frisch."""
    salt = salt or os.urandom(16)
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    device = parse_device_key(p256dh)
    sender_public = public_bytes(sender.public_key())

    shared = sender.exchange(ec.ECDH(), device)
    info = b"WebPush: info\x00" + public_bytes(device) + sender_public
    secret = _hmac(_hmac(unb64(auth), shared), info + b"\x01")
    pseudo_random = _hmac(salt, secret)
    content_key = _hmac(pseudo_random, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(pseudo_random, b"Content-Encoding: nonce\x00\x01")[:12]

    # 0x02 markiert den letzten (hier: einzigen) Datensatz.
    sealed = AESGCM(content_key).encrypt(nonce, plaintext + b"\x02", None)
    header = salt + RECORD_SIZE.to_bytes(4) + bytes([len(sender_public)])
    return header + sender_public + sealed


# ── Ausweis des Servers (RFC 8292) ───────────────────────────────────────────────────────


@lru_cache(maxsize=1)
def _server_key(pk: int, ciphertext: str) -> ec.EllipticCurvePrivateKey:
    number = int(decrypt_json(ciphertext), 16)
    return ec.derive_private_key(number, ec.SECP256R1())


def server_key() -> ec.EllipticCurvePrivateKey:
    row = PushKey.objects.filter(pk=1).first()
    if row is None:
        fresh = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
        # Feste Id: legen zwei Anfragen gleichzeitig an, gewinnt die erste.
        row, _created = PushKey.objects.get_or_create(
            pk=1, defaults={"ciphertext": encrypt_json(f"{fresh:x}")}
        )
    return _server_key(row.pk, row.ciphertext)


def server_public_key() -> str:
    """Für `pushManager.subscribe({applicationServerKey})`."""
    return b64(public_bytes(server_key().public_key()))


def authorization(endpoint: str, now: float | None = None) -> str:
    parts = urlsplit(endpoint)
    claims = {
        "aud": f"{parts.scheme}://{parts.netloc}",
        "exp": int(now or time.time()) + TOKEN_SECONDS,
        # Wohin sich ein Dienst bei Ärger wendet. Die Seite, keine Adresse einer Person.
        "sub": settings.FRONTEND_URL,
    }
    header = {"typ": "JWT", "alg": "ES256"}
    signing_input = ".".join(
        b64(json.dumps(part, separators=(",", ":")).encode())
        for part in (header, claims)
    )
    key = server_key()
    der = key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    signature = b64(r.to_bytes(32) + s.to_bytes(32))
    public = b64(public_bytes(key.public_key()))
    return f"vapid t={signing_input}.{signature}, k={public}"


# ── Versand ──────────────────────────────────────────────────────────────────────────────


def _payload(message: PushMessage) -> bytes:
    data = asdict(message)
    del data["ttl_seconds"]
    if len(message.body) > MAX_BODY_CHARS:
        data["body"] = message.body[: MAX_BODY_CHARS - 1].rstrip() + "…"
    return json.dumps(data, ensure_ascii=False).encode()


def _send(subscription: PushSubscription, message: PushMessage) -> bool:
    try:
        res = requests.post(
            subscription.endpoint,
            data=encrypt(_payload(message), subscription.p256dh, subscription.auth),
            headers={
                "Authorization": authorization(subscription.endpoint),
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
                "TTL": str(message.ttl_seconds),
                "Urgency": "normal",
                # Liegt noch eine ältere beim Dienst, ersetzt diese sie.
                "Topic": "kudos-daily",
            },
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except (requests.RequestException, ValueError) as exc:
        logger.warning(
            "Push an Gerät %s gescheitert: %s", subscription.pk, type(exc).__name__
        )
        return False
    if res.status_code in (404, 410):
        # Abgemeldet oder App gelöscht: diese Adresse kommt nicht wieder.
        subscription.delete()
        return False
    if res.status_code >= 300:
        logger.warning(
            "Push an Gerät %s abgelehnt: HTTP %s", subscription.pk, res.status_code
        )
        return False
    return True


def send_push(profile: Profile, message: PushMessage) -> bool:
    """An alle Geräte des Nutzers. True, sobald ein Dienst sie angenommen hat."""
    sent = [_send(device, message) for device in profile.push_subscriptions.all()]
    return any(sent)
