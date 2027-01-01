from django.urls import path

from .views import PushDeviceView

urlpatterns = [
    path("push/", PushDeviceView.as_view(), name="push-device"),
]
