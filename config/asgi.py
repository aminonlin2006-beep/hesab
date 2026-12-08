"""ASGI config for Hesabb."""
import os
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.postgres")

# Error tracking (GlitchTip, Sentry-compatible). No-op when SENTRY_DSN is
# unset or sentry-sdk is not installed — see config/error_tracking.py.
from config.error_tracking import init_error_tracking

init_error_tracking()

application = get_asgi_application()
