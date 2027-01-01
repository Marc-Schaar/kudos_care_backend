from django.db import transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from app_auth.profiles import profile_for

from ..models import PushSubscription
from ..web_push import server_public_key
from .serializers import PushDeviceSerializer, PushEndpointSerializer

#: Mehr Geräte hat niemand in der Hand; die ältesten Anmeldungen sind tot.
MAX_DEVICES = 10


class PushDeviceView(APIView):
    """
    Nachrichten auf dem Gerät (Web Push).

    GET    /api/notifications/push/ — der öffentliche Schlüssel für die Anmeldung im Browser.
    POST   /api/notifications/push/ — dieses Gerät anmelden (`PushSubscription.toJSON()`).
    DELETE /api/notifications/push/ — dieses Gerät abmelden, `{"endpoint": …}`.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile_for(request)
        return Response({"public_key": server_public_key()})

    def post(self, request):
        profile = profile_for(request)
        serializer = PushDeviceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            # Derselbe Browser mit einem anderen Konto: die Nachrichten gehören jetzt dem.
            PushSubscription.objects.update_or_create(
                endpoint=data["endpoint"],
                defaults={"profile": profile, **data["keys"]},
            )
            kept = profile.push_subscriptions.order_by("-created_at").values("pk")
            profile.push_subscriptions.exclude(pk__in=kept[:MAX_DEVICES]).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request):
        profile = profile_for(request)
        serializer = PushEndpointSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile.push_subscriptions.filter(
            endpoint=serializer.validated_data["endpoint"]
        ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
