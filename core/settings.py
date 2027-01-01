import base64
import hashlib
import os
from pathlib import Path

from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

load_dotenv()
if os.name == "nt":
    qgis_bin_path = r"C:\Program Files\QGIS 3.44.10\bin"

    os.environ["PATH"] = qgis_bin_path + os.pathsep + os.environ["PATH"]

    GDAL_LIBRARY_PATH = os.path.join(qgis_bin_path, "gdal312.dll")
    GEOS_LIBRARY_PATH = os.path.join(qgis_bin_path, "geos_c.dll")

STRAVA_CLIENT_ID = os.environ.get("STRAVA_CLIENT_ID")
STRAVA_CLIENT_SECRET = os.environ.get("STRAVA_CLIENT_SECRET")
STRAVA_VERIFY_TOKEN = os.environ.get("STRAVA_VERIFY_TOKEN")

# Wahoo (app_wahoo): Schlüssel aus dem Entwicklerportal, das Webhook-Token legt man dort
# selbst fest. Fehlt eins davon, zeigt die App Wahoo gar nicht erst an.
WAHOO_CLIENT_ID = os.environ.get("WAHOO_CLIENT_ID", "")
WAHOO_CLIENT_SECRET = os.environ.get("WAHOO_CLIENT_SECRET", "")
WAHOO_WEBHOOK_TOKEN = os.environ.get("WAHOO_WEBHOOK_TOKEN", "")

# Kudos Pro (app_billing). Solange BILLING_ENFORCED aus ist, hat jeder Pro.
BILLING_ENFORCED = os.environ.get("BILLING_ENFORCED", "False").lower() == "true"
PADDLE_ENV = os.environ.get("PADDLE_ENV", "sandbox")  # "sandbox" | "production"
PADDLE_CLIENT_TOKEN = os.environ.get("PADDLE_CLIENT_TOKEN", "")
PADDLE_PRICE_MONTHLY = os.environ.get("PADDLE_PRICE_MONTHLY", "")
PADDLE_PRICE_YEARLY = os.environ.get("PADDLE_PRICE_YEARLY", "")
PADDLE_WEBHOOK_SECRET = os.environ.get("PADDLE_WEBHOOK_SECRET", "")
PADDLE_API_KEY = os.environ.get("PADDLE_API_KEY", "")

AI_PROVIDER = os.environ.get("AI_PROVIDER", "gemini")  # "gemini" | "groq"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
# gemini-2.0-flash-lite wurde von Google abgeschaltet (HTTP 404 "no longer
# available", Google verweist selbst auf den Nachfolger) — nicht an einem
# ungueltigen Key gelegen, siehe `manage.py ai_diagnose`.
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
# llama-3.3-70b-versatile ist aus Groqs Modell-Katalog verschwunden (HTTP 404
# "does not exist"). gpt-oss-20b bestaetigt per Diagnose: Freitext- und
# JSON-Modus laufen sauber innerhalb der bestehenden Token-Budgets (AI_MAX_
# OUTPUT_TOKENS=300 in ai_providers.py), inkl. seines Reasoning-Overheads.
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b")

# Laesst Kudo (app_maintenance/api/bike_assistant.py) Produktdaten per
# Google-Search-Grounding nachschlagen, statt sie aus dem Modellwissen zu
# beantworten. Default aus: Grounding haengt an einem eigenen Kontingent, und ein
# Key ohne dieses Kontingent antwortet darauf mit HTTP 429, waehrend derselbe
# Aufruf ohne Werkzeug 200 liefert (nachgemessen auf dem aktuellen Key, ueber drei
# Modelle hinweg). Der Code faengt das ab und weicht auf reines Modellwissen aus —
# eingeschaltet zahlt man dafuer aber jedes Mal einen vergeblichen Anlauf.
# Auf einem Key mit Grounding-Kontingent: AI_GROUNDING_ENABLED=True.
AI_GROUNDING_ENABLED = os.environ.get("AI_GROUNDING_ENABLED", "False") == "True"

# E-Mail-Versand (Benachrichtigungen, siehe app_notifications). Default = Brevo SMTP-Relay,
# aber vollstaendig env-gesteuert: ein spaeterer Wechsel auf einen eigenen Mailserver aendert
# nur .env-Werte, keinen Code.
EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend"
)
EMAIL_HOST = os.environ.get("EMAIL_HOST", "smtp-relay.brevo.com")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", 587))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "True") == "True"
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER)
# Konto-Mails (Anmeldelink) gehen synchron im Request raus. Ohne Timeout blockierte ein
# hängender SMTP-Server den Login unbegrenzt.
EMAIL_TIMEOUT = int(os.environ.get("EMAIL_TIMEOUT", 10))

BASE_DIR = Path(__file__).resolve().parent.parent


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.0/howto/deployment/checklist/

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY")

DEBUG = os.environ.get("DEBUG", "True") == "True"

ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "localhost").split(",")

# Basis-URL des Frontends fuer Links in E-Mails (z.B. "Zum Bike" in Warn-Mails).
#
# Ohne gesetzten Wert griff hier frueher stillschweigend "http://localhost:3000".
# In Produktion hiess das: jede verschickte Mail verlinkte auf den Rechner des
# Empfaengers. Aufgefallen ist es erst an echten Mails. Zwei Konsequenzen:
#
# * Der Entwicklungs-Default zeigt jetzt auf 4200 — dort laeuft `ng serve`,
#   3000 war ohnehin nie richtig.
# * Ohne DEBUG ist der Wert Pflicht. Ein Startfehler ist deutlich billiger als
#   Mails mit toten Links, die niemand bemerkt.
FRONTEND_URL = os.environ.get("FRONTEND_URL", "")
if not FRONTEND_URL:
    if DEBUG:
        FRONTEND_URL = "http://localhost:4200"
    else:
        raise ImproperlyConfigured(
            "FRONTEND_URL fehlt. Die Links in den Benachrichtigungs-Mails brauchen "
            "die oeffentliche Adresse des Frontends (z.B. https://example.com)."
        )

# Schluessel fuer verschluesselt gespeicherte Daten (app_radcomputer/crypto.py, z.B.
# gespeicherte Orte). Kommagetrennte Fernet-Schluessel: der erste verschluesselt, alle
# entschluesseln (Rotation). Erzeugen mit
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Geht der Schluessel verloren, sind die Daten weg — er gehoert ins Backup der .env.
# Ohne DEBUG Pflicht; lokal wird einer aus dem SECRET_KEY abgeleitet.
FIELD_ENCRYPTION_KEYS = [
    k.strip()
    for k in os.environ.get("FIELD_ENCRYPTION_KEYS", "").split(",")
    if k.strip()
]
if not FIELD_ENCRYPTION_KEYS:
    if DEBUG:
        FIELD_ENCRYPTION_KEYS = [
            base64.urlsafe_b64encode(
                hashlib.sha256(
                    f"kudos-field-encryption:{SECRET_KEY or 'dev'}".encode()
                ).digest()
            ).decode()
        ]
    else:
        raise ImproperlyConfigured(
            "FIELD_ENCRYPTION_KEYS fehlt. Gespeicherte Orte im Radcomputer werden "
            "damit verschluesselt."
        )

CORS_ALLOWED_ORIGINS = os.environ.get(
    "CORS_ALLOWED_ORIGINS", "http://localhost:3000"
).split(",")

CORS_ALLOW_CREDENTIALS = True

CSRF_TRUSTED_ORIGINS = os.environ.get(
    "CSRF_TRUSTED_ORIGINS", "http://localhost:3000"
).split(",")

CSRF_COOKIE_HTTPONLY = False
CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SAMESITE = "Lax"

# Nur über HTTPS senden, wenn nicht im lokalen Dev-Modus – iOS/Safari (insb.
# Standalone-PWAs via "Zum Home-Bildschirm hinzufügen") verwirft nicht-Secure
# Cookies bei HTTPS-Origins teils sofort beim Neustart der App.
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG

# "Eingeloggt bleiben": Session überlebt Browser-/App-Neustart (Default eh
# False, hier explizit) und lebt lange; SAVE_EVERY_REQUEST lässt die
# Ablaufzeit bei Aktivität mitwandern statt starr 90 Tage ab Login abzulaufen.
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_COOKIE_AGE = 60 * 60 * 24 * 90  # 90 Tage
SESSION_SAVE_EVERY_REQUEST = True

CORS_ALLOW_HEADERS = [
    "accept",
    "authorization",
    "content-type",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
    "x-kudos-client",
    "x-kudos-session",
]
# Die Store-App liest ihren Sitzungsschlüssel aus der Antwort (app_auth/app_session.py).
CORS_EXPOSE_HEADERS = ["x-kudos-session"]

# Application definition

INSTALLED_APPS = [
    "corsheaders",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.gis",
    "rest_framework",
    "app_auth",
    "app_dashboard",
    "app_strava_webhook",
    "app_maintenance",
    "app_notifications",
    "app_radcomputer",
    "app_billing",
    "app_wahoo",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Wie Djangos SessionMiddleware, zusätzlich die Session der Store-App im Header
    # (app_auth/app_session.py).
    "app_auth.app_session.AppSessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "core.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "core.wsgi.application"


# Database
# https://docs.djangoproject.com/en/6.0/ref/settings/#databases

DATABASES = {
    "default": {
        "ENGINE": "django.contrib.gis.db.backends.postgis",
        "NAME": os.environ.get("DB_NAME"),
        "USER": os.environ.get("DB_USER"),
        "PASSWORD": os.environ.get("DB_PASSWORD"),
        "HOST": os.environ.get("DB_HOST", "localhost"),
        "PORT": os.environ.get("DB_PORT", "5432"),
    }
}

# Password validation
# https://docs.djangoproject.com/en/6.0/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# Internationalization
# https://docs.djangoproject.com/en/6.0/topics/i18n/

# Die Texte stehen auf Deutsch im Code (Quellsprache), Englisch und Italienisch kommen aus
# locale/ (gebaut mit tools/i18n/texts.py). Welche Sprache gilt, sagt `Accept-Language`;
# die App schickt dort die Sprache ihrer Oberfläche, nicht die des Browsers.
LANGUAGE_CODE = "de"
LANGUAGES = [("de", "Deutsch"), ("en", "English"), ("it", "Italiano")]
LOCALE_PATHS = [BASE_DIR / "locale"]

TIME_ZONE = "UTC"

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.0/howto/static-files/

STATIC_URL = "static/"
STATIC_ROOT = os.path.join(BASE_DIR, "static")

# Originaldateien selbst erfasster Fahrten (GPX/TCX/FIT, siehe app_dashboard.models
# `Ride.source_file`). Bewusst kein MEDIA_ROOT: das Verzeichnis darf nie öffentlich
# ausgeliefert werden, die Dateien enthalten den vollen GPS-Track. Gehört ins Backup.
RIDE_FILES_ROOT = os.getenv("RIDE_FILES_ROOT", os.path.join(BASE_DIR, "ride_files"))

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        # Wie SessionAuthentication; Sessions aus dem App-Header ohne CSRF-Prüfung.
        "app_auth.app_session.AppSessionAuthentication",
    ],
    # Nur einzelne Endpoints drosseln, vor allem die Anmeldung (ScopedRateThrottle, siehe
    # app_auth/api/account_views.py): Passwort-Raten und Mail-Bombing über
    # „Link schicken". Der Zähler liegt im Default-Cache.
    "DEFAULT_THROTTLE_RATES": {
        "auth_login": os.getenv("THROTTLE_AUTH_LOGIN", "10/min"),
        "auth_email": os.getenv("THROTTLE_AUTH_EMAIL", "5/min"),
        "data_export": os.getenv("THROTTLE_DATA_EXPORT", "10/hour"),
        "guest_wind": os.getenv("THROTTLE_GUEST_WIND", "60/hour"),
        # Der Radcomputer schickt alle 15 s, dazu kurz nacheinander Start, Pause und Ende.
        "live_position": os.getenv("THROTTLE_LIVE_POSITION", "30/min"),
        # Je Adresse: eine Familie hinter demselben Router sieht zusammen zu.
        "live_watch": os.getenv("THROTTLE_LIVE_WATCH", "60/min"),
        "bike_pass": os.getenv("THROTTLE_BIKE_PASS", "60/min"),
        "bike_claim": os.getenv("THROTTLE_BIKE_CLAIM", "10/min"),
    },
}


CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/0")
# Sicherheitsnetz gegen hängende Tasks (z.B. durch Requests ohne Timeout):
# Soft-Limit wirft SoftTimeLimitExceeded (Task kann sauber aufräumen),
# Hard-Limit killt den Worker-Kindprozess danach unbedingt.
CELERY_TASK_SOFT_TIME_LIMIT = int(os.getenv("CELERY_TASK_SOFT_TIME_LIMIT", 480))
CELERY_TASK_TIME_LIMIT = int(os.getenv("CELERY_TASK_TIME_LIMIT", 600))

# Die Nachricht am Morgen (app_notifications/daily.py): ab dieser Stunde **beim Nutzer**.
# Der Lauf geht deshalb jede Stunde los und nimmt die, bei denen gerade Morgen ist.
# Benoetigt einen laufenden "celery -A core beat"-Prozess zusaetzlich zum Worker.
MAINTENANCE_EMAIL_CHECK_HOUR = int(os.getenv("MAINTENANCE_EMAIL_CHECK_HOUR", 7))
CELERY_BEAT_SCHEDULE = {
    "send-morning-notices": {
        "task": "app_notifications.tasks.send_morning_notices",
        "schedule": crontab(minute=5),
    },
    "forget-live-shares": {
        "task": "app_radcomputer.tasks.forget_live_shares",
        "schedule": crontab(minute=35),
    },
}

STRAVA_SYNC_PAGE_SIZE = int(os.getenv("STRAVA_SYNC_PAGE_SIZE", 50))


LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "file": {
            "level": "DEBUG",
            "class": "logging.FileHandler",
            "filename": os.path.join(BASE_DIR, "debug.log"),
        },
    },
    "loggers": {
        "my_app_debug": {
            "handlers": ["file"],
            "level": "DEBUG",
            "propagate": False,
        },
        "django.db.backends": {
            "level": "INFO",
            "handlers": ["file"],
        },
    },
}
