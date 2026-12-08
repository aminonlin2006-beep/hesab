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

# Stage 0 (hardening): strict nonce-based CSP via django-csp 4.0.
# No 'unsafe-inline'/'unsafe-eval' in script-src: all inline scripts were
# moved to external files and all Alpine expressions are CSP-build-safe
# (see docs/adr/0003-strict-csp.md). style-src keeps 'unsafe-inline' for
# the 99 style= attributes (a separate rewrite, not this change).
# /admin/ is excluded: Django's admin templates use inline scripts and
# would break under the strict policy (django-csp docs: EXCLUDE_URL_PREFIXES).
# HESABB_CSP_REPORT_ONLY=1 sends the policy as report-only (staging first
# phase); unset/0 enforces it.
from csp.constants import NONE, NONCE, SELF, UNSAFE_INLINE  # noqa: E402

_CSP_DIRECTIVES = {
    "default-src": [SELF],
    "script-src": [SELF, NONCE],
    "style-src": [SELF, UNSAFE_INLINE],
    "img-src": [SELF],
    "font-src": [SELF],
    "connect-src": [SELF],
    "worker-src": [SELF],
    "manifest-src": [SELF],
    "object-src": [NONE],
    "base-uri": [SELF],
    "form-action": [SELF],
    "frame-ancestors": [NONE],
}
# upgrade-insecure-requests only when HTTPS is configured (HESABB_SECURE_SSL):
# on an HTTP-only deployment there is no HTTPS to upgrade to, and the
# directive would break every same-origin subresource. (CodeRabbit PR #3.)
if HESABB_SECURE_SSL:
    _CSP_DIRECTIVES["upgrade-insecure-requests"] = True
_CSP_EXCLUDE_URL_PREFIXES = ["/admin"]
if os.environ.get("HESABB_CSP_REPORT_ONLY", "false").strip().lower() in {"1", "true", "yes", "on"}:
    CONTENT_SECURITY_POLICY_REPORT_ONLY = {
        "EXCLUDE_URL_PREFIXES": _CSP_EXCLUDE_URL_PREFIXES,
        "DIRECTIVES": _CSP_DIRECTIVES,
    }
else:
    CONTENT_SECURITY_POLICY = {
        "EXCLUDE_URL_PREFIXES": _CSP_EXCLUDE_URL_PREFIXES,
        "DIRECTIVES": _CSP_DIRECTIVES,
    }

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
