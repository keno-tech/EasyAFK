"""Production by default. Only manage.py opts into the local development profile."""
import os
from pathlib import Path
from urllib.parse import urlsplit

import dj_database_url
from django.core.exceptions import ImproperlyConfigured
from django.core.management.utils import get_random_secret_key

BASE_DIR = Path(__file__).resolve().parent.parent
env = os.environ
DEVELOPMENT = env.get("EASYAFK_ENV") == "development"
DEBUG = DEVELOPMENT


def required(name, dev_default=""):
    value = env.get(name, dev_default if DEVELOPMENT else "")
    if not value and not DEVELOPMENT:
        raise ImproperlyConfigured(f"Set {name} before running in production")
    return value


def local_key():
    path = BASE_DIR / ".dev-key"
    if not path.exists():
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
            out.write(get_random_secret_key())
    return path.read_text().strip()


SECRET_KEY = required("DJANGO_SECRET_KEY") or local_key()
LICENSE_SECRET = required("LICENSE_SECRET") or SECRET_KEY
SITE_URL = required("SITE_URL", "http://127.0.0.1:8000").rstrip("/")
site = urlsplit(SITE_URL)
if not site.hostname or site.username or site.password or site.path or site.query or site.fragment:
    raise ImproperlyConfigured("SITE_URL must be an origin without a path or credentials")
if DEVELOPMENT:
    ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
    if site.hostname not in ("localhost", "127.0.0.1", "::1") or site.scheme not in ("http", "https"):
        raise ImproperlyConfigured("Development is loopback only")
else:
    if site.scheme != "https" or len(SECRET_KEY) < 50 or len(LICENSE_SECRET) < 50 or SECRET_KEY == LICENSE_SECRET:
        raise ImproperlyConfigured("Use HTTPS and two distinct secrets of at least 50 characters")
    ALLOWED_HOSTS = [site.hostname]
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    if env.get("TRUST_PROXY") == "1":
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
INSTALLED_APPS = [
    "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
    "django.contrib.messages", "django.contrib.staticfiles", "accounts", "billing",
    "operations", "support", "preferences",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    *([] if DEVELOPMENT else ["whitenoise.middleware.WhiteNoiseMiddleware"]),
    "config.middleware.safety",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
        "accounts.context.site",
    ]},
}]
LANGUAGES = [("en", "English"), ("th", "ไทย")]
LANGUAGE_CODE = "en"
LANGUAGE_COOKIE_SECURE = not DEVELOPMENT
LANGUAGE_COOKIE_SAMESITE = "Lax"
TIME_ZONE = "UTC"
USE_TZ = True
LOGIN_URL = "/login/"
LOGOUT_REDIRECT_URL = "/"
SESSION_COOKIE_AGE = 7 * 86400
SESSION_COOKIE_HTTPONLY = CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SECURE_REFERRER_POLICY = "same-origin"
DATA_UPLOAD_MAX_MEMORY_SIZE = 512 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 32
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATABASES = {"default": dj_database_url.parse(
    required("DATABASE_URL", f"sqlite:///{(BASE_DIR / 'db.sqlite3').as_posix()}"),
    conn_max_age=60, conn_health_checks=True,
)}
if DATABASES["default"]["ENGINE"].endswith("sqlite3"):
    if not DEVELOPMENT:
        raise ImproperlyConfigured("Use PostgreSQL for production row locking")
    DATABASES["default"]["OPTIONS"] = {"transaction_mode": "IMMEDIATE"}
elif not DATABASES["default"]["ENGINE"].endswith("postgresql"):
    raise ImproperlyConfigured("Expected PostgreSQL")
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
DOWNLOAD_DIR = BASE_DIR / "downloads"
if not DEVELOPMENT:
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
    }
EMAIL_BACKEND = ("django.core.mail.backends.console.EmailBackend" if DEVELOPMENT and not env.get("EMAIL_HOST")
                 else "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = required("EMAIL_HOST")
EMAIL_PORT = int(env.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = True
EMAIL_HOST_USER = required("EMAIL_HOST_USER")
EMAIL_HOST_PASSWORD = required("EMAIL_HOST_PASSWORD")
EMAIL_TIMEOUT = 10
DEFAULT_FROM_EMAIL = required("DEFAULT_FROM_EMAIL", "EasyAFK <noreply@localhost>")
SUPPORT_EMAIL = required("SUPPORT_EMAIL", "support@localhost")
STRIPE_SECRET_KEY = required("STRIPE_SECRET_KEY")
PUBLIC_STOREFRONT = not DEVELOPMENT and STRIPE_SECRET_KEY.startswith(("sk_live_", "rk_live_"))
STRIPE_WEBHOOK_SECRET = required("STRIPE_WEBHOOK_SECRET")
STRIPE_PRICE_USD = required("STRIPE_PRICE_USD")
# Pause new sessions independently of access, renewals and cancellation.
CHECKOUT_PAUSED = env.get("CHECKOUT_PAUSED", "0") != "0"
CODE_SIGNING_THUMBPRINT = env.get("CODE_SIGNING_THUMBPRINT", "").strip().lower()
LOCAL_DEMO = (DEVELOPMENT and env.get("EASYAFK_LOCAL_DEMO") == "1"
              and DATABASES["default"]["ENGINE"].endswith("sqlite3")
              and not EMAIL_HOST and not STRIPE_SECRET_KEY and not STRIPE_WEBHOOK_SECRET)
if DEVELOPMENT and STRIPE_SECRET_KEY.startswith(("sk_live_", "rk_live_")):
    raise ImproperlyConfigured("Never use live billing keys in development")
PRICE_USD_CENTS = 999
TRIAL_DAYS = int(env.get("TRIAL_DAYS", "7"))
DEVICE_LIMIT = int(env.get("DEVICE_LIMIT", "3"))
if min(DEVICE_LIMIT, TRIAL_DAYS) < 1 or TRIAL_DAYS > 730:
    raise ImproperlyConfigured("Check the configured plan, trial and device limit")
