from django.urls import path

from .views import (
    ActivityAeroHistoryView,
    ActivityAeroView,
    ActivityAfterRideView,
    ActivityDetailView,
    ActivityImportCheckView,
    ActivityImportView,
    ActivityListView,
    ActivityManualView,
    ActivityPictureView,
    ActivityStravaUploadView,
    ActivitySummaryView,
    ActivityWearImpactView,
    RideWindowView,
    StravaConnectionView,
    StravaSyncCancelView,
    StravaSyncStatusView,
    StravaSyncView,
)

urlpatterns = [
    path("strava/sync/", StravaSyncView.as_view()),
    path(
        "strava/connection/",
        StravaConnectionView.as_view(),
        name="strava-connection",
    ),
    path("strava/sync/cancel/", StravaSyncCancelView.as_view()),
    path("strava/sync-status/", StravaSyncStatusView.as_view()),
    path("ride-window/", RideWindowView.as_view(), name="ride-window"),
    path("activities/", ActivityListView.as_view(), name="activity-list"),
    path("activities/import/", ActivityImportView.as_view(), name="activity-import"),
    path(
        "activities/import/check/",
        ActivityImportCheckView.as_view(),
        name="activity-import-check",
    ),
    path("activities/manual/", ActivityManualView.as_view(), name="activity-manual"),
    path(
        "activities/aero-history/",
        ActivityAeroHistoryView.as_view(),
        name="activity-aero-history",
    ),
    path("activities/<int:id>/", ActivityDetailView.as_view(), name="activity-detail"),
    path(
        "activities/<int:id>/aero/",
        ActivityAeroView.as_view(),
        name="activity-aero",
    ),
    path(
        "activities/<int:id>/strava-upload/",
        ActivityStravaUploadView.as_view(),
        name="activity-strava-upload",
    ),
    path(
        "activities/<int:id>/summary/",
        ActivitySummaryView.as_view(),
        name="activity-summary",
    ),
    path(
        "activities/<int:id>/after-ride/",
        ActivityAfterRideView.as_view(),
        name="activity-after-ride",
    ),
    path(
        "activities/<int:id>/picture/",
        ActivityPictureView.as_view(),
        name="activity-picture",
    ),
    path(
        "activities/<int:id>/wear-impact/",
        ActivityWearImpactView.as_view(),
        name="activity-wear-impact",
    ),
]
