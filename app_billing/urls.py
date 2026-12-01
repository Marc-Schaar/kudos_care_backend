from django.urls import path

from . import views

urlpatterns = [
    path("status/", views.BillingStatusView.as_view(), name="billing-status"),
    path(
        "paddle/webhook/",
        views.PaddleWebhookView.as_view(),
        name="billing-paddle-webhook",
    ),
]
