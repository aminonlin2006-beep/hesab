"""Error tracking for Hesabb (GlitchTip, Sentry-compatible).

GlitchTip speaks the Sentry protocol, so the Sentry SDK is the client.
The DSN comes from the SENTRY_DSN environment variable and is NOT stored
in the repo. When it is unset (local dev, CI, and until GlitchTip is
installed on the VPS), this module is a no-op: the app runs exactly as
before and no data leaves the server.

Why GlitchTip and not Sentry Cloud (decision 2026-12-08, ADR 0001):
it runs on the same VPS as the app, needs no foreign account and no
international card, and keeps error data on hardware the owner controls.

Enable on the server by adding one line to the staging/production .env:
    SENTRY_DSN=https://<public-key>@<glitchtip-host>/<project-id>
and installing sentry-sdk (see docs/tooling/pending-owner-approval/
requirements.txt.diff). Optional extras:
    SENTRY_ENVIRONMENT=staging   (default: production)
    SENTRY_TRACES_SAMPLE_RATE=0.1  (default: 0 — errors only, no tracing)

JavaScript errors in the browser are NOT covered yet: that needs the DSN
in a template, which needs a settings change (guard-protected). It is
listed as a follow-up in docs/tooling/pending-owner-approval/README.md.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

_configured = False


def init_error_tracking() -> bool:
    """Initialise the Sentry SDK against the GlitchTip DSN, if configured.

    Returns True when error tracking is active, False when disabled
    (no DSN, or the SDK is not installed). Never raises: a broken error
    tracker must never break the app itself.
    """
    global _configured
    if _configured:
        return True

    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False

    try:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration
    except ImportError:
        logger.warning("SENTRY_DSN is set but sentry-sdk is not installed; error tracking is off.")
        return False

    try:
        traces_sample_rate = float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0") or 0)
    except ValueError:
        traces_sample_rate = 0.0

    try:
        sentry_sdk.init(
            dsn=dsn,
            environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
            integrations=[DjangoIntegration()],
            # Errors only by default; performance tracing stays off unless
            # the owner turns it on (it costs storage on the VPS).
            traces_sample_rate=max(0.0, min(1.0, traces_sample_rate)),
            # sentry-sdk 2+/3.x does not send PII by default; passwords,
            # session keys and CSRF tokens are never included.
        )
    except Exception:
        logger.exception("Failed to initialise error tracking; continuing without it.")
        return False

    _configured = True
    return True
