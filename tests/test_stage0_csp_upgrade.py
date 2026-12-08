"""CodeRabbit PR #3 finding 1: upgrade-insecure-requests must only be sent
when HTTPS is configured (HESABB_SECURE_SSL). On an HTTP-only deployment
there is no HTTPS to upgrade to, and the directive would break every
same-origin subresource.

The directive dict is built at settings-module import time, so the test
reloads config.settings.postgres with the env var set/unset and inspects
the resulting dict (the live Django settings object is untouched — it
holds its own copies from the first import).
"""

import importlib
import os

import config.settings.postgres as pg

_POLICY_ATTRS = ("CONTENT_SECURITY_POLICY", "CONTENT_SECURITY_POLICY_REPORT_ONLY")


def _directives_for(secure_ssl_value):
    """Reload the postgres settings module with HESABB_SECURE_SSL set to
    the given value (None = unset) and return the CSP directives dict."""
    original = os.environ.get("HESABB_SECURE_SSL")
    try:
        if secure_ssl_value is None:
            os.environ.pop("HESABB_SECURE_SSL", None)
        else:
            os.environ["HESABB_SECURE_SSL"] = secure_ssl_value
        for attr in _POLICY_ATTRS:
            if hasattr(pg, attr):
                delattr(pg, attr)
        importlib.reload(pg)
        for attr in _POLICY_ATTRS:
            policy = getattr(pg, attr, None)
            if policy is not None:
                return dict(policy["DIRECTIVES"])
        raise AssertionError("no CSP policy dict on reloaded settings module")
    finally:
        if original is None:
            os.environ.pop("HESABB_SECURE_SSL", None)
        else:
            os.environ["HESABB_SECURE_SSL"] = original
        for attr in _POLICY_ATTRS:
            if hasattr(pg, attr):
                delattr(pg, attr)
        importlib.reload(pg)


def test_upgrade_insecure_requests_absent_without_https():
    directives = _directives_for(None)
    assert "upgrade-insecure-requests" not in directives
    # The other restrictions are untouched by the conditional.
    assert directives["default-src"] == ["'self'"]
    assert directives["object-src"] == ["'none'"]
    assert directives["frame-ancestors"] == ["'none'"]


def test_upgrade_insecure_requests_present_with_https():
    directives = _directives_for("1")
    assert directives.get("upgrade-insecure-requests") is True
