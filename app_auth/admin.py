from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import User

from .models import Profile, StravaConnection


def _mask(value: str) -> str:
    if not value:
        return "—"
    return f"…{value[-6:]}"


class StravaConnectionInline(admin.StackedInline):
    model = StravaConnection
    can_delete = False
    extra = 0
    fields = [
        "athlete_id",
        "connected_at",
        "scope",
        "access_token_preview",
        "refresh_token_preview",
        "expires_at",
        "sync_status",
        "sync_started_at",
        "sync_finished_at",
        "sync_error",
        "last_sync_count",
        "sync_task_id",
        "sync_progress_current",
        "sync_progress_total",
    ]
    readonly_fields = [
        "connected_at",
        "access_token_preview",
        "refresh_token_preview",
        "sync_started_at",
        "sync_finished_at",
        "sync_task_id",
        "sync_progress_current",
        "sync_progress_total",
    ]
    description = "Volle Token-Werte werden aus Sicherheitsgründen nicht angezeigt."

    @admin.display(description="Access Token")
    def access_token_preview(self, obj):
        return _mask(obj.access_token)

    @admin.display(description="Refresh Token")
    def refresh_token_preview(self, obj):
        return _mask(obj.refresh_token)


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "user",
        "strava_athlete",
        "email_notifications_enabled",
        "welcome_email_sent_at",
        "sync_status",
    ]
    list_filter = ["email_notifications_enabled", "strava__sync_status"]
    list_select_related = ["user", "strava"]
    # Bewusst NICHT nach user__email suchbar: eine Suche verrät die Adresse
    # auch dann, wenn sie nirgends angezeigt wird (Treffer = Adresse existiert).
    search_fields = ["strava__athlete_id", "user__username"]
    autocomplete_fields = ["user"]
    actions = ["send_welcome_email"]
    inlines = [StravaConnectionInline]

    fieldsets = [
        (None, {"fields": ["user"]}),
        (
            "Benachrichtigungen",
            {"fields": ["email_notifications_enabled", "welcome_email_sent_at"]},
        ),
        (
            "Einwilligungen",
            {
                "fields": [
                    "weather_consent_at",
                    "route_weather_consent_at",
                    "ai_consent_at",
                    "calibration_consent_at",
                ]
            },
        ),
    ]
    readonly_fields = ["welcome_email_sent_at"]

    @admin.display(description="Strava-Athlet", ordering="strava__athlete_id")
    def strava_athlete(self, obj):
        connection = obj.strava_connection
        return connection.athlete_id if connection else "—"

    @admin.display(description="Sync", ordering="strava__sync_status")
    def sync_status(self, obj):
        connection = obj.strava_connection
        return connection.sync_status if connection else "—"

    @admin.action(description="Willkommens-E-Mail senden")
    def send_welcome_email(self, request, queryset):
        from app_notifications.tasks import send_welcome_email_task

        eligible = queryset.filter(user__isnull=False).exclude(user__email="")
        skipped = queryset.count() - eligible.count()

        for profile in eligible:
            send_welcome_email_task.delay(profile.id)

        message = f"Willkommens-E-Mail für {eligible.count()} Profil(e) eingeplant."
        if skipped:
            message += (
                f" {skipped} Profil(e) übersprungen (keine E-Mail-Adresse hinterlegt)."
            )
        self.message_user(request, message)


# ── Django-User: Adresse aus dem Admin nehmen ────────────────────────────────
# Djangos eingebauter UserAdmin zeigt die E-Mail in der Liste, im Formular und
# in der Suche. Die App braucht sie ausschliesslich zum Versenden (siehe
# app_notifications/services.py) — im Admin hat sie nichts zu suchen. Der Wert
# bleibt in der Datenbank und wird weiter ueber `PATCH /api/strava/me/` gesetzt.
admin.site.unregister(User)


@admin.register(User)
class UserWithoutEmailAdmin(BaseUserAdmin):
    list_display = ["username", "is_staff", "is_active", "date_joined"]
    search_fields = ["username"]
    # `email` faellt sowohl aus der Anzeige als auch aus der Bearbeitung. Wer es
    # im Notfall braucht, kommt ueber die Shell dran — dort ist der Zugriff
    # nachvollziehbar und nicht beilaeufig.
    fieldsets = [
        (None, {"fields": ["username", "password"]}),
        ("Name", {"fields": ["first_name", "last_name"]}),
        (
            "Berechtigungen",
            {
                "fields": [
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                ]
            },
        ),
        ("Zeitstempel", {"fields": ["last_login", "date_joined"]}),
    ]
    add_fieldsets = [
        (
            None,
            {
                "classes": ["wide"],
                "fields": ["username", "password1", "password2"],
            },
        ),
    ]
