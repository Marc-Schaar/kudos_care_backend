from django.conf import settings
from django.urls import path

from .account_views import (
    EmailCodeView,
    EmailLinkConfirmView,
    EmailLinkView,
    PasswordLoginView,
    PasswordView,
    VerifyEmailView,
)
from .views import (
    CurrentUserView,
    DataExportView,
    LogoutView,
    StravaAuthCallbackView,
    StravaConnectView,
)

urlpatterns = [
    path("auth/email-link/", EmailLinkView.as_view(), name="auth-email-link"),
    path(
        "auth/email-link/confirm/",
        EmailLinkConfirmView.as_view(),
        name="auth-email-link-confirm",
    ),
    path("auth/email-code/", EmailCodeView.as_view(), name="auth-email-code"),
    path("auth/login/", PasswordLoginView.as_view(), name="auth-login"),
    path("auth/password/", PasswordView.as_view(), name="auth-password"),
    path("auth/export/", DataExportView.as_view(), name="auth-export"),
    path("auth/verify-email/", VerifyEmailView.as_view(), name="auth-verify-email"),
    path("strava/auth/", StravaAuthCallbackView.as_view(), name="strava-auth"),
    path("strava/connect/", StravaConnectView.as_view(), name="strava-connect"),
    path("strava/me/", CurrentUserView.as_view(), name="strava-me"),
    path("strava/logout/", LogoutView.as_view(), name="logout"),
]

if settings.DEBUG:
    # Nur fuer lokale Entwicklung: Mock-Login ohne echten Strava-OAuth-Roundtrip
    # (siehe dev_views.py / app_auth/dev_auth.py / seed_dev_data-Command).
    from .dev_views import DevLoginView

    urlpatterns.append(path("dev/login/", DevLoginView.as_view(), name="dev-login"))
