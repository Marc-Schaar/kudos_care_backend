"""
Die Wahoo Cloud API (https://cloud-api.wahooligan.com): Anmeldung per OAuth und Lesen.

**Tokens.** Ein Access-Token gilt zwei Stunden. Beim Erneuern gibt es ein neues Paar, und mit
der ersten Anfrage damit verfällt das alte. Zwei Worker, die gleichzeitig erneuern, sperrten
sich also gegenseitig aus: erneuert wird deshalb nur mit Sperre auf der Verbindung, und das
neue Paar ist gespeichert, bevor es jemand benutzt.

**Limits.** Wahoo zählt Anfragen je App, nicht je Nutzer (Sandbox 250 am Tag, freigegeben
5.000). Ist eins voll, sagt `X-RateLimit-Reset`, in wie vielen Sekunden es weitergeht:
`WahooBusy.retry_after`. Erneuern und Dateien laden zählen nicht mit.

Die Schlüssel gehen im Rumpf mit, nie in der Adresse: die stünde in Protokollen.
"""

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import requests
from django.conf import settings
from django.db import transaction

from app_radcomputer.crypto import InvalidToken

from .models import Tokens, WahooConnection

API = "https://api.wahooligan.com"
#: Wer man ist, die Trainings, und beides auch, wenn niemand in der App ist.
SCOPES = "user_read workouts_read offline_data"
TIMEOUT = 15
#: So lange vor Ablauf wird erneuert.
REFRESH_EARLY_S = 300
DEFAULT_WAIT_S = 300
MAX_FILE_BYTES = 25 * 1024 * 1024


class WahooError(Exception):
    """Oberklasse; `str(exc)` ist für Protokolle und enthält nie Tokens oder Adressen."""


class WahooUnreachable(WahooError):
    """Netzfehler, 5xx oder eine Antwort, die niemand versteht: später noch einmal."""


class WahooRefused(WahooError):
    """Wahoo nimmt den Code oder das Token nicht an: der Nutzer muss neu verbinden."""


class WahooNotFound(WahooError):
    pass


class WahooBusy(WahooError):
    def __init__(self, retry_after: int):
        super().__init__(f"Anfragelimit, weiter in {retry_after} s")
        self.retry_after = retry_after


@dataclass(frozen=True)
class WahooUser:
    id: int


def configured() -> bool:
    return bool(
        settings.WAHOO_CLIENT_ID
        and settings.WAHOO_CLIENT_SECRET
        and settings.WAHOO_WEBHOOK_TOKEN
    )


def redirect_uri() -> str:
    """Muss im Entwicklerportal Zeichen für Zeichen so eingetragen sein."""
    return f"{settings.FRONTEND_URL.rstrip('/')}/app/wahoo-callback"


def authorize_url(state: str) -> str:
    query = urlencode(
        {
            "client_id": settings.WAHOO_CLIENT_ID,
            "redirect_uri": redirect_uri(),
            "response_type": "code",
            "scope": SCOPES,
            "state": state,
        }
    )
    return f"{API}/oauth/authorize?{query}"


def exchange_code(code: str) -> Tokens:
    return _token_request(
        grant_type="authorization_code", code=code, redirect_uri=redirect_uri()
    )


def fetch_user(tokens: Tokens) -> WahooUser:
    payload = _read(_send("GET", "/v1/user", tokens["access"]))
    user_id = payload.get("id")
    if not isinstance(user_id, int):
        raise WahooUnreachable("Antwort ohne Nutzer-Id")
    return WahooUser(id=user_id)


def fetch_workouts(connection: WahooConnection, page: int, per_page: int) -> dict:
    """Neueste zuerst: `{"workouts": [...], "total": ...}`."""
    return _get(connection, "/v1/workouts", {"page": page, "per_page": per_page})


def fetch_workout(connection: WahooConnection, workout_id: int) -> dict:
    return _get(connection, f"/v1/workouts/{workout_id}")


def revoke(connection: WahooConnection) -> None:
    """Entzieht Kudos Care bei Wahoo den Zugriff."""
    _read(_send("DELETE", "/v1/permissions", access_token(connection)))


def download(url: str) -> bytes:
    """
    Die FIT-Datei eines Trainings. `url` kommt aus einer Antwort der API, nie aus dem
    Webhook: den kann jeder schicken, der das Token kennt.
    """
    if urlsplit(url).scheme != "https":
        raise WahooUnreachable("Datei ohne https")
    try:
        with requests.get(url, timeout=TIMEOUT, stream=True) as response:
            if response.status_code in (403, 404, 410):
                raise WahooNotFound("Datei fehlt")
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_content(64 * 1024):
                content += chunk
                if len(content) > MAX_FILE_BYTES:
                    raise WahooNotFound("Datei zu groß")
            return bytes(content)
    except requests.RequestException as exc:
        raise WahooUnreachable(type(exc).__name__) from None


def access_token(connection: WahooConnection, *, rejected: str | None = None) -> str:
    """
    Ein gültiges Access-Token. `rejected`: dieses hat Wahoo gerade abgelehnt, obwohl es
    noch gelten sollte. Steht inzwischen ein anderes da, hat es schon jemand erneuert.
    """
    refused: WahooRefused | None = None
    with transaction.atomic():
        fresh = WahooConnection.objects.select_for_update().get(pk=connection.pk)
        if fresh.needs_reconnect:
            raise WahooRefused("Verbindung abgelaufen")
        try:
            tokens = fresh.tokens
            still_good = tokens["expires_at"] > time.time() + REFRESH_EARLY_S
            if still_good and tokens["access"] != rejected:
                return tokens["access"]
            fresh.tokens = _token_request(
                grant_type="refresh_token", refresh_token=tokens["refresh"]
            )
        except InvalidToken:
            refused = WahooRefused("nicht mehr zu entschlüsseln")
            fresh.needs_reconnect = True
        except WahooRefused as exc:
            # Erst merken, dann werfen: eine Exception im Block nähme es wieder zurück.
            refused = exc
            fresh.needs_reconnect = True
        fresh.save(update_fields=["ciphertext", "needs_reconnect"])
    connection.needs_reconnect = fresh.needs_reconnect
    if refused is not None:
        raise refused
    return fresh.tokens["access"]


def _get(
    connection: WahooConnection, path: str, params: dict[str, Any] | None = None
) -> dict:
    token = access_token(connection)
    response = _send("GET", path, token, params)
    if response.status_code == 401:
        token = access_token(connection, rejected=token)
        response = _send("GET", path, token, params)
    try:
        return _read(response)
    except WahooRefused:
        # Selbst mit frischem Token nicht, oder ein Recht fehlt: nur neu verbinden hilft.
        WahooConnection.objects.filter(pk=connection.pk).update(needs_reconnect=True)
        connection.needs_reconnect = True
        raise


def _send(
    method: str, path: str, token: str, params: dict[str, Any] | None = None
) -> requests.Response:
    try:
        return requests.request(
            method,
            f"{API}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise WahooUnreachable(type(exc).__name__) from None


def _read(response: requests.Response) -> dict:
    status = response.status_code
    if status == 429:
        raise WahooBusy(_wait_seconds(response))
    if status in (401, 403):
        raise WahooRefused(f"HTTP {status}")
    if status == 404:
        raise WahooNotFound("HTTP 404")
    if status >= 400:
        raise WahooUnreachable(f"HTTP {status}")
    if not response.content:
        return {}
    try:
        payload = response.json()
    except ValueError:
        raise WahooUnreachable("kein JSON") from None
    return payload if isinstance(payload, dict) else {}


def _wait_seconds(response: requests.Response) -> int:
    try:
        seconds = int(response.headers.get("X-RateLimit-Reset", ""))
    except ValueError:
        return DEFAULT_WAIT_S
    return max(seconds, 1)


def _token_request(**fields: str) -> Tokens:
    try:
        response = requests.post(
            f"{API}/oauth/token",
            data={
                "client_id": settings.WAHOO_CLIENT_ID,
                "client_secret": settings.WAHOO_CLIENT_SECRET,
                **fields,
            },
            timeout=TIMEOUT,
        )
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise WahooUnreachable(type(exc).__name__) from None
    error = data.get("error") if isinstance(data, dict) else "unverständlich"
    if error == "invalid_grant":
        raise WahooRefused("invalid_grant")
    if error or response.status_code >= 400:
        # Auch `invalid_client`: dann stimmen unsere Schlüssel nicht, und neu zu
        # verbinden hülfe niemandem.
        raise WahooUnreachable(f"Token: HTTP {response.status_code} {error or ''}")
    try:
        return Tokens(
            access=data["access_token"],
            refresh=data["refresh_token"],
            expires_at=int(time.time()) + int(data["expires_in"]),
        )
    except (KeyError, TypeError, ValueError):
        raise WahooUnreachable("Token-Antwort unvollständig") from None
