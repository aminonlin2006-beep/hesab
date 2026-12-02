"""PostgreSQL settings for Hesabb (primary environment & pytest target)."""

import os
import sys

from .base import *  # noqa: F401, F403

_raw_hosts = os.environ.get("DJANGO_ALLOWED_HOSTS", "194.60.231.142,127.0.0.1,localhost")
ALLOWED_HOSTS = sorted(set([h.strip() for h in _raw_hosts.split(",") if h.strip()] + ["194.60.231.142", "127.0.0.1"]))

HESABB_SECURE_SSL = os.environ.get("HESABB_SECURE_SSL", "false").strip().lower() in {"1", "true", "yes", "on"}
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "same-origin"
SECURE_SSL_REDIRECT = HESABB_SECURE_SSL
SESSION_COOKIE_SECURE = HESABB_SECURE_SSL
CSRF_COOKIE_SECURE = HESABB_SECURE_SSL

_is_migrate = len(sys.argv) > 1 and sys.argv[1] in ("migrate", "makemigrations")
_db_user = (
    os.environ.get("DB_MIGRATOR_USER")
    if (_is_migrate and os.environ.get("DB_MIGRATOR_USER"))
    else os.environ.get("DB_USER", "hesabb")
)
_db_password = (
    os.environ.get("DB_MIGRATOR_PASSWORD")
    if (_is_migrate and os.environ.get("DB_MIGRATOR_USER"))
    else os.environ.get("DB_PASSWORD", "")
)

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("DB_NAME", "hesabb_dev"),
        "USER": _db_user,
        "PASSWORD": _db_password,
        "HOST": os.environ.get("DB_HOST", "127.0.0.1"),
        "PORT": os.environ.get("DB_PORT", "5432"),
        "ATOMIC_REQUESTS": False,
        "CONN_MAX_AGE": 60,
    }
}
