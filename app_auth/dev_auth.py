from django.contrib.auth import get_user_model

from app_auth.models import Profile

# Fester Benutzername des Dev-Mock-Logins. Geteilt zwischen DevLoginView
# (app_auth/api/dev_views.py) und dem seed_dev_data-Command (app_maintenance), damit
# beide denselben Fake-Nutzer treffen. Der Dev-Nutzer hat bewusst kein Strava: so
# zeigt die lokale App den Weg, den jedes neue Konto ohne Strava nimmt.
DEV_USERNAME = "dev_user"


def get_or_create_dev_profile() -> Profile:
    """Legt den festen Dev-Nutzer samt Profil an bzw. holt ihn."""
    user, _ = get_user_model().objects.get_or_create(username=DEV_USERNAME)
    profile, _ = Profile.objects.get_or_create(user=user)
    return profile
