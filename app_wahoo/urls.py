from django.urls import path

from . import views

urlpatterns = [
    path("", views.WahooView.as_view(), name="wahoo"),
    path("authorize/", views.WahooAuthorizeView.as_view(), name="wahoo-authorize"),
    path("connect/", views.WahooConnectView.as_view(), name="wahoo-connect"),
    path("history/", views.WahooHistoryView.as_view(), name="wahoo-history"),
    path("webhook/", views.WahooWebhookView.as_view(), name="wahoo-webhook"),
]
