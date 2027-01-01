from celery import shared_task

from .live import forget


# Auf oberster Ebene, weil Celery Beat sie beim Namen ruft (wie app_notifications/tasks.py).
@shared_task
def forget_live_shares() -> str:
    """Jede Stunde: Standorte vergessen, von denen nichts mehr kommt."""
    return f"{forget()} geteilte(r) Standort(e) aufgeräumt."
