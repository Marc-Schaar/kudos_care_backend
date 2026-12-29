from django.contrib import admin, messages

from .api import calibration
from .models import (
    Bike,
    BikeAssembly,
    CalibrationRun,
    Component,
    ComponentCheck,
    ComponentGroup,
    ComponentSlot,
    ComponentTemplate,
    ComponentUsagePeriod,
    MaintenanceInterval,
    MaintenanceLog,
    WeatherSensitivityCoefficient,
)


@admin.register(ComponentGroup)
class ComponentGroupAdmin(admin.ModelAdmin):
    list_display = ["name", "category", "sort_order", "recommended", "is_system"]
    list_filter = ["category", "recommended", "is_system"]
    search_fields = ["name"]


class AssemblySlotInline(admin.TabularInline):
    model = ComponentSlot
    extra = 0
    fields = ["template", "custom_name"]
    show_change_link = True


@admin.register(BikeAssembly)
class BikeAssemblyAdmin(admin.ModelAdmin):
    list_display = [
        "bike",
        "display_name",
        "group",
        "status",
        "installed_at",
        "retired_at",
    ]
    list_filter = ["status", "group", "bike__bike_type"]
    search_fields = ["name", "bike__name", "group__name"]
    raw_id_fields = ["bike"]
    inlines = [AssemblySlotInline]

    @admin.display(description="Anzeigename")
    def display_name(self, obj):
        return obj.display_name


class MaintenanceLogInline(admin.TabularInline):
    model = MaintenanceLog
    extra = 0
    fields = ["done_at", "note"]
    ordering = ["-done_at", "-id"]


@admin.register(MaintenanceInterval)
class MaintenanceIntervalAdmin(admin.ModelAdmin):
    list_display = [
        "bike",
        "label",
        "kind",
        "interval_km",
        "interval_days",
        "last_done_at",
    ]
    list_filter = ["kind", "bike__bike_type"]
    search_fields = ["label", "bike__name"]
    raw_id_fields = ["bike", "assembly", "template"]
    inlines = [MaintenanceLogInline]


@admin.register(Bike)
class BikeAdmin(admin.ModelAdmin):
    list_display = ["name", "bike_type", "athlete", "retired", "total_distance_km"]
    list_filter = ["bike_type", "retired"]
    search_fields = ["name", "strava_bike_id", "athlete__strava__athlete_id"]
    raw_id_fields = ["athlete"]
    readonly_fields = [
        "created_at",
        "updated_at",
        "condition_report",
        "condition_report_generated_at",
    ]

    @admin.display(description="Gesamt-km")
    def total_distance_km(self, obj):
        km = obj.total_distance_km
        return round(km, 1) if km is not None else None


@admin.register(ComponentTemplate)
class ComponentTemplateAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "category",
        "group",
        "maintenance_kind",
        "warn_km",
        "warn_days",
        "is_system",
    ]
    list_filter = [
        "category",
        "group",
        "maintenance_kind",
        "is_system",
        "supports_condition_estimate",
    ]
    search_fields = ["name"]


class ComponentInline(admin.TabularInline):
    model = Component
    extra = 0
    fields = [
        "brand",
        "model_name",
        "status",
        "installed_at",
        "prior_km",
    ]
    show_change_link = True


@admin.register(ComponentSlot)
class ComponentSlotAdmin(admin.ModelAdmin):
    list_display = ["bike", "display_name", "assembly", "mounted_component"]
    list_filter = ["bike__bike_type", "template__category"]
    search_fields = ["custom_name", "bike__name", "template__name"]
    raw_id_fields = ["bike", "assembly"]
    inlines = [ComponentInline]

    def display_name(self, obj):
        return obj.display_name


class ComponentUsagePeriodInline(admin.TabularInline):
    model = ComponentUsagePeriod
    extra = 0
    fields = ["started_at", "ended_at"]


class ComponentCheckInline(admin.TabularInline):
    model = ComponentCheck
    extra = 0
    fields = [
        "checked_at",
        "condition_pct",
        "snooze_km",
        "snooze_days",
        "note",
    ]
    ordering = ["-checked_at", "-id"]


@admin.register(Component)
class ComponentAdmin(admin.ModelAdmin):
    list_display = [
        "__str__",
        "installed_at",
        "status",
        "prior_km",
        "weather_wear_km",
    ]
    list_filter = ["status", "slot__bike__bike_type", "slot__template__category"]
    search_fields = ["brand", "model_name", "slot__bike__name", "slot__template__name"]
    raw_id_fields = ["slot"]
    inlines = [ComponentUsagePeriodInline, ComponentCheckInline]

    fieldsets = [
        (
            None,
            {
                "fields": [
                    "slot",
                    "brand",
                    "model_name",
                    "status",
                    "installed_at",
                    "retired_at",
                    "prior_km",
                    "notes",
                ]
            },
        ),
        (
            "Individuelle Lebensdauer",
            {"fields": ["custom_warn_km", "custom_warn_days"], "classes": ["collapse"]},
        ),
        (
            "Wetter-gewichteter Verschleiß (async berechnet)",
            {
                "fields": [
                    "weather_wear_km",
                    "weather_wear_ride_count",
                    "weather_wear_computed_at",
                    "weather_wear_explanation",
                    "weather_wear_explanation_generated_at",
                ],
                "classes": ["collapse"],
            },
        ),
        (
            "KI-Prüfanleitung (Cache)",
            {
                "fields": [
                    "check_instructions",
                    "check_instructions_status",
                    "check_instructions_generated_at",
                ],
                "classes": ["collapse"],
            },
        ),
    ]
    readonly_fields = [
        "weather_wear_km",
        "weather_wear_ride_count",
        "weather_wear_computed_at",
        "weather_wear_explanation_generated_at",
        "check_instructions_status",
        "check_instructions_generated_at",
    ]


@admin.register(ComponentCheck)
class ComponentCheckAdmin(admin.ModelAdmin):
    list_display = [
        "component",
        "checked_at",
        "condition_pct",
        "snooze_km",
        "snooze_days",
    ]
    list_filter = ["checked_at"]
    search_fields = [
        "component__brand",
        "component__model_name",
        "component__slot__bike__name",
    ]
    raw_id_fields = ["component"]
    readonly_fields = ["created_at"]


@admin.register(WeatherSensitivityCoefficient)
class WeatherSensitivityCoefficientAdmin(admin.ModelAdmin):
    list_display = [
        "category",
        "rain_sensitivity",
        "heat_sensitivity",
        "cold_sensitivity",
        "wind_sensitivity",
        "last_calibrated_at",
        "calibration_sample_count",
    ]
    list_filter = ["category"]
    readonly_fields = ["updated_at"]


@admin.register(CalibrationRun)
class CalibrationRunAdmin(admin.ModelAdmin):
    """Läufe entstehen nur über `manage.py calibrate_wear`; hier werden sie freigegeben."""

    list_display = [
        "category",
        "status",
        "old_rain",
        "estimated_rain",
        "std_error",
        "proposed_rain",
        "component_count",
        "profile_count",
        "created_at",
    ]
    list_filter = ["category", "status"]
    actions = ["apply_runs", "roll_back_runs"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return obj is None and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False

    def _each(self, request, queryset, action, done: str) -> None:
        for run in queryset:
            try:
                action(run)
            except calibration.CalibrationError as exc:
                self.message_user(request, f"{run}: {exc}", messages.ERROR)
            else:
                self.message_user(request, f"{run}: {done}", messages.SUCCESS)

    @admin.action(
        description="Vorschlag freigeben (gilt für alle Nutzer)",
        permissions=["change"],
    )
    def apply_runs(self, request, queryset):
        self._each(
            request,
            queryset,
            calibration.apply_run,
            "freigegeben, alle Räder werden neu gerechnet. Bitte wear-formula.ts im "
            "Frontend nachziehen.",
        )

    @admin.action(
        description="Freigabe zurücknehmen (altes Gewicht gilt wieder)",
        permissions=["change"],
    )
    def roll_back_runs(self, request, queryset):
        self._each(
            request,
            queryset,
            calibration.roll_back_run,
            "zurückgenommen, alle Räder werden neu gerechnet.",
        )
