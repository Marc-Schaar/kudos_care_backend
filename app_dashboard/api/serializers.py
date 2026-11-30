from rest_framework import serializers

from app_auth.models import StravaConnection

from ..models import Ride


class StravaAuthSerializer(serializers.Serializer):
    code = serializers.CharField(required=True, write_only=True)


class StravaSyncStatusSerializer(serializers.ModelSerializer[StravaConnection]):
    class Meta:
        model = StravaConnection
        fields = [
            "sync_status",
            "sync_started_at",
            "sync_finished_at",
            "sync_error",
            "last_sync_count",
            "sync_progress_current",
            "sync_progress_total",
        ]


class RideSerializer(serializers.ModelSerializer[Ride]):
    class Meta:
        model = Ride
        fields = "__all__"
