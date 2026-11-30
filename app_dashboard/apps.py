from django.apps import AppConfig


class AppDashboardConfig(AppConfig):
    name = "app_dashboard"

    def ready(self):
        from . import signals  # noqa: F401
