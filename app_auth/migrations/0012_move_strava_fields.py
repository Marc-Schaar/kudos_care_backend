"""
Strava-Felder vom Profil in die `StravaConnection` kopieren und am Profil entfernen.

Jedes bisherige Profil war ein Strava-Konto, bekommt also genau eine Verbindung.
Profile ohne `User` (Altbestand, `user` war nullable) bekommen den User, den der
Login ohnehin angelegt hätte (`strava_<athlete_id>`), sonst wären sie nach dieser
Migration unerreichbar — das Profil wird ab jetzt über `request.user` gefunden.

Rückwärts lauffähig: die Felder kommen zuerst nullable zurück, werden aus der
Verbindung befüllt und erst danach wieder Pflicht.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

STRAVA_FIELDS = [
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
]


def _check_constraints_now(schema_editor) -> None:
    """
    Postgres prüft FKs erst am Ende der Transaktion. Steht danach noch ein ALTER TABLE
    auf derselben Tabelle an, scheitert es an diesen ausstehenden Prüfungen („pending
    trigger events") — hier, sobald ein Altprofil ohne User einen bekommt.
    """
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def copy_to_connection(apps, schema_editor):
    Profile = apps.get_model("app_auth", "Profile")
    StravaConnection = apps.get_model("app_auth", "StravaConnection")
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))

    for profile in Profile.objects.all().iterator():
        if profile.user_id is None:
            user, _ = User.objects.get_or_create(
                username=f"strava_{profile.strava_athlete_id}"
            )
            profile.user = user
            profile.save(update_fields=["user"])
        StravaConnection.objects.create(
            profile=profile,
            athlete_id=profile.strava_athlete_id,
            **{field: getattr(profile, field) for field in STRAVA_FIELDS},
        )
    _check_constraints_now(schema_editor)


def copy_back(apps, schema_editor):
    Profile = apps.get_model("app_auth", "Profile")
    StravaConnection = apps.get_model("app_auth", "StravaConnection")

    for connection in StravaConnection.objects.all().iterator():
        Profile.objects.filter(pk=connection.profile_id).update(
            strava_athlete_id=connection.athlete_id,
            **{field: getattr(connection, field) for field in STRAVA_FIELDS},
        )
    # Ein Profil ohne Strava hat im alten Schema keinen Platz. Löschen hieße, Konten samt
    # Rädern und Fahrten wegzuwerfen — der Rückweg bricht deshalb lieber ab.
    without_strava = Profile.objects.filter(strava_athlete_id__isnull=True).count()
    if without_strava:
        raise RuntimeError(
            f"{without_strava} Profil(e) ohne Strava: das alte Schema kann sie nicht "
            "abbilden. Rückweg abgebrochen, statt ihre Daten zu löschen."
        )
    _check_constraints_now(schema_editor)


class Migration(migrations.Migration):

    dependencies = [
        ("app_auth", "0011_profile_and_strava_connection"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # Erst nullable, damit der Rückweg die Spalten befüllen kann, bevor sie wieder
        # Pflicht werden.
        migrations.AlterField(
            model_name="profile",
            name="strava_athlete_id",
            field=models.IntegerField(null=True, unique=True),
        ),
        migrations.AlterField(
            model_name="profile",
            name="access_token",
            field=models.CharField(max_length=255, null=True),
        ),
        migrations.AlterField(
            model_name="profile",
            name="refresh_token",
            field=models.CharField(max_length=255, null=True),
        ),
        migrations.AlterField(
            model_name="profile",
            name="expires_at",
            field=models.IntegerField(null=True),
        ),
        migrations.RunPython(copy_to_connection, copy_back),
        *[
            migrations.RemoveField(model_name="profile", name=field)
            for field in ["strava_athlete_id", *STRAVA_FIELDS]
        ],
        migrations.AlterField(
            model_name="profile",
            name="user",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="profile",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
