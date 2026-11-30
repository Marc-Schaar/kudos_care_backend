import time

import requests
from django.conf import settings

from app_auth.models import StravaConnection
from app_maintenance.models import Bike, BikeType


def sync_bikes_from_strava(athlete_data, profile):
    """
    Übernimmt die Räder aus Stravas Athletenprofil.

    Ein bekanntes Strava-Rad bleibt unverändert (auch sein in der App geänderter Name).
    Ein von Hand angelegtes Rad gleichen Namens ohne Strava-Id wird verknüpft statt
    verdoppelt — der Normalfall, wenn jemand erst ohne Strava loslegt und es später
    verbindet.
    """
    for bike_data in athlete_data.get("bikes", []):
        strava_bike_id = bike_data["id"]
        name = bike_data.get("name") or "Unbekanntes Rad"
        if Bike.objects.filter(strava_bike_id=strava_bike_id).exists():
            continue
        same_name = (
            Bike.objects.filter(
                athlete=profile, strava_bike_id__isnull=True, name__iexact=name
            )
            .order_by("pk")
            .first()
        )
        if same_name is not None:
            same_name.strava_bike_id = strava_bike_id
            same_name.save(update_fields=["strava_bike_id"])
            continue
        Bike.objects.create(
            strava_bike_id=strava_bike_id,
            athlete=profile,
            name=name,
            bike_type=BikeType.OTHER,
        )


def _connection(owner) -> StravaConnection:
    """Nimmt eine `StravaConnection` oder ein `Profile` mit Verbindung."""
    if isinstance(owner, StravaConnection):
        return owner
    connection = owner.strava_connection
    if connection is None:
        raise StravaNotConnected()
    return connection


class StravaNotConnected(Exception):
    """Das Profil hat kein Strava verbunden; ein Strava-Aufruf ist nicht möglich."""


def get_valid_access_token(owner, force=False):
    connection = _connection(owner)
    if force or connection.expires_at < time.time():
        response = requests.post(
            "https://www.strava.com/oauth/token",
            data={
                "client_id": settings.STRAVA_CLIENT_ID,
                "client_secret": settings.STRAVA_CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": connection.refresh_token,
            },
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
        connection.access_token = data["access_token"]
        connection.refresh_token = data["refresh_token"]
        connection.expires_at = data["expires_at"]
        connection.save(update_fields=["access_token", "refresh_token", "expires_at"])
    return connection.access_token


def strava_request(owner, method, url, timeout=10, **kwargs):
    """
    Request gegen die Strava-API. `owner` ist eine `StravaConnection` oder ein Profil
    mit Verbindung (sonst `StravaNotConnected`). Antwortet Strava trotz lokal noch
    gültigem expires_at mit 401 (Token wurde serverseitig invalidiert), wird der
    Access-Token einmalig zwangsweise neu geholt und der Request wiederholt.
    Dateien in `files` müssen dafür als Bytes vorliegen, nicht als Stream.
    """
    profile = _connection(owner)
    access_token = get_valid_access_token(profile)
    response = requests.request(
        method,
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=timeout,
        **kwargs,
    )

    if response.status_code == 401:
        access_token = get_valid_access_token(profile, force=True)
        response = requests.request(
            method,
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=timeout,
            **kwargs,
        )

    return response


def strava_get(profile, url, params=None, timeout=10):
    """GET-Request gegen die Strava-API, mit einmaligem Token-Refresh bei 401."""
    return strava_request(profile, "GET", url, params=params, timeout=timeout)
