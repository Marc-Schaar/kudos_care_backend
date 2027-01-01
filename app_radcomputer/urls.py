from django.urls import path

from . import live_views, views

urlpatterns = [
    path("routes/", views.RouteListView.as_view(), name="radcomputer-routes"),
    path(
        "routes/<str:route_id>/gpx/",
        views.RouteGpxView.as_view(),
        name="radcomputer-route-gpx",
    ),
    path("wind/", views.WindView.as_view(), name="radcomputer-wind"),
    path("live/", live_views.LiveShareView.as_view(), name="radcomputer-live"),
    path(
        "live/position/",
        live_views.LivePositionView.as_view(),
        name="radcomputer-live-position",
    ),
    path("settings/", views.SettingsView.as_view(), name="radcomputer-settings"),
    path("places/", views.SavedPlaceListView.as_view(), name="radcomputer-places"),
    path(
        "places/<int:place_id>/",
        views.SavedPlaceDetailView.as_view(),
        name="radcomputer-place-detail",
    ),
    path(
        "workouts/", views.SavedWorkoutListView.as_view(), name="radcomputer-workouts"
    ),
    path(
        "workouts/<int:workout_id>/",
        views.SavedWorkoutDetailView.as_view(),
        name="radcomputer-workout-detail",
    ),
]
