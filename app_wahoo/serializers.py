from rest_framework import serializers

from app_dashboard.models import Ride, RideSource
from app_maintenance.models import Bike

from .client import configured
from .history import current_status
from .models import WahooConnection


class WahooConnectSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=512)
    state = serializers.CharField(required=False, allow_blank=True, max_length=128)


class WahooBikeSerializer(serializers.Serializer):
    bike = serializers.PrimaryKeyRelatedField(
        queryset=Bike.objects.none(), allow_null=True
    )

    def __init__(self, *args, profile, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["bike"].queryset = Bike.objects.filter(
            athlete=profile, retired=False
        )


def wahoo_state(profile, connection: WahooConnection | None) -> dict:
    """Die Antwort aller `/api/wahoo/`-Endpoints: was die App auf einen Blick braucht."""
    bike = connection.target_bike() if connection else None
    return {
        "available": configured(),
        "connected": connection is not None,
        "needs_reconnect": connection.needs_reconnect if connection else False,
        "bike": bike.pk if bike else None,
        "last_ride_at": connection.last_ride_at if connection else None,
        # Auch ohne Verbindung: beim Trennen behaltene Fahrten.
        "rides": Ride.objects.filter(athlete=profile, source=RideSource.WAHOO).count(),
        "history": (
            {
                "status": current_status(connection),
                "total": connection.history_total,
                "seen": connection.history_seen,
                "added": connection.history_added,
                "resume_at": connection.history_resume_at,
            }
            if connection
            else None
        ),
    }
