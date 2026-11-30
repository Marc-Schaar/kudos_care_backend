"""
Testaufbau für Konten — mit und ohne Strava.

`make_profile()` nimmt Profil- und Strava-Felder gemischt entgegen und verteilt sie auf
`Profile` und `StravaConnection`. Ohne `strava_athlete_id` entsteht ein Konto ohne
Strava, wie es jede Registrierung per E-Mail anlegt.
"""

from itertools import count

from django.contrib.auth import get_user_model

from .models import Profile, StravaConnection

_usernames = count(1)

CONNECTION_FIELDS = {
    "access_token",
    "refresh_token",
    "expires_at",
    "scope",
    "sync_status",
    "sync_started_at",
    "sync_finished_at",
    "sync_error",
    "last_sync_count",
    "sync_task_id",
    "sync_progress_current",
    "sync_progress_total",
}


def make_profile(
    user=None,
    *,
    strava_athlete_id: int | None = None,
    username: str | None = None,
    email: str = "",
    **fields,
) -> Profile:
    if user is None:
        user = get_user_model().objects.create_user(
            username=username or f"user{next(_usernames)}", email=email
        )
    connection_fields = {
        k: fields.pop(k) for k in list(fields) if k in CONNECTION_FIELDS
    }
    profile = Profile.objects.create(user=user, **fields)
    if strava_athlete_id is not None:
        StravaConnection.objects.create(
            profile=profile,
            athlete_id=strava_athlete_id,
            access_token=connection_fields.pop("access_token", "token"),
            refresh_token=connection_fields.pop("refresh_token", "refresh"),
            expires_at=connection_fields.pop("expires_at", 0),
            **connection_fields,
        )
    elif connection_fields:
        raise ValueError(
            f"Strava-Felder ohne strava_athlete_id: {sorted(connection_fields)}"
        )
    profile = Profile.objects.select_related("strava").get(pk=profile.pk)
    # Dasselbe User-Objekt wie beim Aufrufer: Tests ändern `self.user` und erwarten,
    # dass das Profil es sieht.
    profile.user = user
    return profile


def login(client, profile: Profile) -> None:
    client.force_login(profile.user)
