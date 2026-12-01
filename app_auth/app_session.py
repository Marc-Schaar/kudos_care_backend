"""
Anmeldung für die Store-App: dieselbe Django-Session, aber im Header statt im Cookie.

Die App (Capacitor) lädt ihre Seiten von `https://localhost`, die API liegt auf einer
anderen Domain. Cookies über diese Grenze hinweg blockiert iOS ganz und Android je nach
Einstellung, und das CSRF-Cookie wäre per `document.cookie` ohnehin nicht lesbar. Statt
eines zweiten Anmeldesystems (eigene Tokens) trägt die App deshalb den Sitzungsschlüssel
selbst:

- Anfrage mit `X-Kudos-Client: app` → die Session kommt aus `X-Kudos-Session` (leer beim
  ersten Aufruf), es wird **kein** Cookie gesetzt.
- Antwort → `X-Kudos-Session` mit dem aktuellen Schlüssel. Er ändert sich bei der Anmeldung
  (`login()` wechselt ihn) und beim Passwortwechsel; leer heißt abgemeldet. Die App
  übernimmt ihn aus jeder Antwort.

Alles, was an der Session hängt, funktioniert dadurch unverändert: `login()`/`logout()`,
„Passwort ohne das alte setzen“ in den 15 Minuten nach einem Link (`mark_email_login`),
Ablauf nach `SESSION_COOKIE_AGE`.

CSRF: ein Header wird nie automatisch mitgeschickt, deshalb braucht diese Anmeldung keinen
CSRF-Schutz (`AppSessionAuthentication`). Der Browser-Weg bleibt beim Cookie samt CSRF.
"""

from __future__ import annotations

from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import SuspiciousOperation
from rest_framework.authentication import SessionAuthentication

CLIENT_HEADER = "X-Kudos-Client"
SESSION_HEADER = "X-Kudos-Session"
APP_CLIENT = "app"


def is_app_request(request) -> bool:
    return request.headers.get(CLIENT_HEADER) == APP_CLIENT


class AppSessionMiddleware(SessionMiddleware):
    """Ersetzt `django.contrib.sessions.middleware.SessionMiddleware`."""

    def process_request(self, request):
        if not is_app_request(request):
            return super().process_request(request)
        request.kudos_app_session = True
        key = request.headers.get(SESSION_HEADER) or None
        request.session = self.SessionStore(key)

    def process_response(self, request, response):
        if not getattr(request, "kudos_app_session", False):
            return super().process_response(request, response)
        try:
            session = request.session
            empty = session.is_empty()
        except AttributeError:
            return response
        if empty:
            response[SESSION_HEADER] = ""
            return response
        if session.modified and response.status_code < 500:
            try:
                session.save()
            except Exception as exc:  # gelöscht während der Anfrage (Logout parallel)
                raise SuspiciousOperation(
                    "Sitzung wurde während der Anfrage beendet"
                ) from exc
        response[SESSION_HEADER] = session.session_key or ""
        return response


class AppSessionAuthentication(SessionAuthentication):
    """Session-Auth ohne CSRF-Prüfung, aber nur für Sessions aus dem App-Header."""

    def enforce_csrf(self, request):
        if getattr(request._request, "kudos_app_session", False):
            return
        return super().enforce_csrf(request)
