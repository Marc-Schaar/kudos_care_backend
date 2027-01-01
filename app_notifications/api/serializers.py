from django.utils.translation import gettext as _
from rest_framework import serializers

from ..web_push import is_push_service, parse_device_key, unb64

AUTH_BYTES = 16


class PushKeysSerializer(serializers.Serializer):
    p256dh = serializers.CharField(max_length=120)
    auth = serializers.CharField(max_length=40)

    def validate_p256dh(self, value: str) -> str:
        try:
            parse_device_key(value)
        except ValueError as exc:
            raise serializers.ValidationError(_("Ungültiger Schlüssel.")) from exc
        return value

    def validate_auth(self, value: str) -> str:
        try:
            valid = len(unb64(value)) == AUTH_BYTES
        except ValueError:
            valid = False
        if not valid:
            raise serializers.ValidationError(_("Ungültiger Schlüssel."))
        return value


class PushDeviceSerializer(serializers.Serializer):
    """Was `PushSubscription.toJSON()` im Browser liefert."""

    endpoint = serializers.URLField(max_length=1000)
    keys = PushKeysSerializer()

    def validate_endpoint(self, value: str) -> str:
        if not is_push_service(value):
            raise serializers.ValidationError(
                _("Dieser Browser wird für Nachrichten nicht unterstützt.")
            )
        return value


class PushEndpointSerializer(serializers.Serializer):
    endpoint = serializers.CharField(max_length=1000)
