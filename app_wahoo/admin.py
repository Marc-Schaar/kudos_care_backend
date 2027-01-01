from django.contrib import admin

from .models import WahooConnection


@admin.register(WahooConnection)
class WahooConnectionAdmin(admin.ModelAdmin):
    """Nur nachsehen, ob es läuft. Tokens stehen hier nicht."""

    list_display = (
        "profile_id",
        "connected_at",
        "needs_reconnect",
        "last_ride_at",
        "history_status",
        "history_seen",
        "history_total",
    )
    list_filter = ("needs_reconnect", "history_status")
    search_fields = ("profile__id", "wahoo_user_id")
    raw_id_fields = ("profile", "bike")
    readonly_fields = ("connected_at",)
