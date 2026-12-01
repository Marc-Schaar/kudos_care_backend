from django.contrib import admin

from .models import Entitlement


@admin.register(Entitlement)
class EntitlementAdmin(admin.ModelAdmin):
    """Zum Verschenken (`source=grant`) und Nachsehen. Keine Adressen, nur Profil-Ids."""

    list_display = (
        "profile_id",
        "source",
        "status",
        "plan",
        "expires_at",
        "updated_at",
    )
    list_filter = ("source", "status", "plan")
    search_fields = ("external_id", "profile__id")
    raw_id_fields = ("profile",)
    readonly_fields = ("created_at", "updated_at", "last_event_at")
