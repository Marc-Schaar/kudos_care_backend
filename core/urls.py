from django.contrib import admin
from django.urls import include, path

from app_radcomputer.live_views import WatchLiveView

admin.site.site_header = "Kudos Care Administration"
admin.site.site_title = "Kudos Care Admin"
admin.site.index_title = "Verwaltung"

urlpatterns = [
    path("", include("app_strava_webhook.api.urls")),
    path("admin/", admin.site.urls),
    path("api/", include("app_auth.api.urls")),
    path("api/", include("app_dashboard.api.urls")),
    path("api/", include("app_maintenance.api.urls")),
    path("api/radcomputer/", include("app_radcomputer.urls")),
    path("api/live/<str:token>/", WatchLiveView.as_view(), name="live-watch"),
    path("api/billing/", include("app_billing.urls")),
    path("api/wahoo/", include("app_wahoo.urls")),
    path("api/notifications/", include("app_notifications.api.urls")),
]
