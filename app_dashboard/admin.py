from django.contrib import admin
from django.contrib.gis.admin import GISModelAdmin

from .models import Ride, RideStream, StravaUpload


class RideStreamInline(admin.StackedInline):
    model = RideStream
    extra = 0
    fields = ["avg_headwind", "point_count"]
    readonly_fields = ["avg_headwind", "point_count"]

    @admin.display(description="Anzahl Punkte")
    def point_count(self, obj):
        if not obj or not obj.latlngs:
            return 0
        return len(obj.latlngs)


@admin.register(Ride)
class RideAdmin(GISModelAdmin):
    list_display = [
        "name",
        "athlete",
        "bike",
        "source",
        "start_date",
        "distance_km",
        "elapsed_time",
    ]
    list_filter = ["source", "bike__bike_type", "start_date"]
    search_fields = ["name", "strava_id", "athlete__strava__athlete_id"]
    date_hierarchy = "start_date"
    raw_id_fields = ["athlete", "bike"]
    # Die Originaldatei hat bewusst keine URL; das Datei-Widget des Admins würde sie
    # verlinken wollen. Ob es sie gibt, zeigt `has_source_file`.
    exclude = ["source_file"]
    readonly_fields = [
        "strava_id",
        "source",
        "external_id",
        "start_date_utc",
        "has_source_file",
        "created_at",
        "ai_summary",
        "ai_summary_generated_at",
    ]
    inlines = [RideStreamInline]

    @admin.display(description="Originaldatei", boolean=True)
    def has_source_file(self, obj):
        return bool(obj.source_file)

    @admin.display(description="Distanz (km)")
    def distance_km(self, obj):
        if obj.distance is None:
            return None
        return round(obj.distance / 1000, 1)


@admin.register(StravaUpload)
class StravaUploadAdmin(admin.ModelAdmin):
    """Hängende oder gescheiterte Uploads finden; angestoßen wird nur aus der App."""

    list_display = ["ride", "status", "upload_id", "attempts", "updated_at", "error"]
    list_filter = ["status"]
    readonly_fields = ["ride", "upload_id", "attempts", "created_at", "updated_at"]
