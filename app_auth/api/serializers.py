from rest_framework import serializers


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

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Mindestens eine Einstellung angeben.")
        return attrs
