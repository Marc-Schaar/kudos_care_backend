from zoneinfo import available_timezones

from django.conf import settings
from django.utils.translation import gettext as _
from rest_framework import serializers

from core.region import Units


class StravaAuthSerializer(serializers.Serializer):
    code = serializers.CharField(required=True, write_only=True)
    scope = serializers.CharField(required=False, allow_blank=True, write_only=True)
    weather_consent = serializers.BooleanField(required=False, default=False)


class UserSettingsSerializer(serializers.Serializer):
    """
    Body fuer PATCH /api/strava/me/ — die im Frontend aenderbaren Nutzer-Einstellungen.

    `email` liegt am Django-`User`, `email_notifications_enabled` am `Profile`;
    die View schreibt beides. Leerer String ist erlaubt und bedeutet "E-Mail entfernen"
    — dann verschickt `app_notifications.services.send_templated_email()` nichts mehr.
    """

    email = serializers.EmailField(required=False, allow_blank=True)
    email_notifications_enabled = serializers.BooleanField(required=False)
    weather_consent = serializers.BooleanField(required=False)
    route_weather_consent = serializers.BooleanField(required=False)
    # „Nicht jetzt" auf der Karte der Startseite; `false` bewirkt nichts.
    weather_prompt_declined = serializers.BooleanField(required=False)
    ai_consent = serializers.BooleanField(required=False)
    calibration_consent = serializers.BooleanField(required=False)
    auto_upload_to_strava = serializers.BooleanField(required=False)
    # Für die Aero-Auswertung; null löscht es wieder.
    rider_weight_kg = serializers.FloatField(
        required=False, allow_null=True, min_value=30, max_value=250
    )

    language = serializers.ChoiceField(choices=settings.LANGUAGES, required=False)
    units = serializers.ChoiceField(choices=Units.choices, required=False)
    timezone = serializers.CharField(max_length=64, required=False)
    ride_tips_enabled = serializers.BooleanField(required=False)

    def validate_timezone(self, value):
        if value not in available_timezones():
            raise serializers.ValidationError(_("Diese Zeitzone kennen wir nicht."))
        return value

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(_("Mindestens eine Einstellung angeben."))
        return attrs
