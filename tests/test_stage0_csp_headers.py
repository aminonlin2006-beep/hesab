"""Stage 0 hardening: strict nonce CSP headers (django-csp 4.0).

The login page must carry an enforcing Content-Security-Policy header with
no 'unsafe-inline'/'unsafe-eval' in script-src, and /admin/ must be excluded
(Django's admin templates use inline scripts and break under the strict
policy). The vendored Alpine must be the 3.17.6 CSP build — the 3.14.9 CSP
build cannot run the app (probe 6: 1/12 cases passed).
"""

import os

import pytest
from django.urls import reverse


def _script_src(header):
    for part in header.split(";"):
        if part.strip().startswith("script-src"):
            return part
    return ""


@pytest.mark.django_db
def test_login_page_carries_enforcing_csp_header(client):
    response = client.get(reverse("core:login"))
    assert response.status_code == 200
    assert "Content-Security-Policy" in response
    assert "Content-Security-Policy-Report-Only" not in response
    header = response["Content-Security-Policy"]
    assert "default-src 'self'" in header
    assert "script-src 'self'" in header
    script_src = _script_src(header)
    assert "unsafe-inline" not in script_src
    assert "unsafe-eval" not in script_src
    assert "style-src 'self' 'unsafe-inline'" in header
    assert "object-src 'none'" in header
    assert "frame-ancestors 'none'" in header
    # img-src allows blob: so hesabbShrinkUpload can decode the selected
    # photo from a blob: URL before resizing; without it the decoder takes
    # its error path and the original file is submitted (CodeRabbit PR #3,
    # round 2 — a photo that would have shrunk below the 8 MiB server
    # limit could then be rejected). The scheme must be BARE "blob:" —
    # a quoted "'blob:'" is an invalid source the browser ignores.
    assert "img-src 'self' blob:" in header
    # upgrade-insecure-requests is ABSENT by default: the test env is
    # HTTP-only (HESABB_SECURE_SSL unset) and the directive is only sent
    # when HTTPS is configured (CodeRabbit PR #3 finding 1); presence
    # with HESABB_SECURE_SSL=1 is covered by test_stage0_csp_upgrade.py.
    assert "upgrade-insecure-requests" not in header


@pytest.mark.django_db
def test_admin_is_excluded_from_csp(client):
    response = client.get("/admin/login/")
    assert response.status_code == 200
    assert "Content-Security-Policy" not in response
    assert "Content-Security-Policy-Report-Only" not in response


def test_vendored_alpine_is_the_csp_build():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(repo, "static", "lib", "alpine.min.js")
    with open(path, "rb") as f:
        data = f.read()
    # @alpinejs/csp@3.17.6 dist/cdn.min.js (sha256 4f1fac7f...892, verified
    # against the npm release 2026-12-08). The 3.14.9 CSP build cannot run
    # the app, and the standard 3.14.9 build is only 44,758 bytes.
    assert b"3.17.6" in data
    assert len(data) > 70000
