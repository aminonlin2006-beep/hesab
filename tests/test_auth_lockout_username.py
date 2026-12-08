"""Lockout must count failures per username across IPs (Stage 0 finding).

Proven 2026-12-08 on staging: 7 failed logins for one username from 7
different egress IPs recorded 7 login_failed events and 0 login_locked
events — the per-(username, IP) keying never tripped. After the fix, five
failures from five different IPs must lock the account.
"""

import pytest
from django.urls import reverse

from apps.core.auth_security import login_is_locked
from apps.core.models import AuditEvent


@pytest.mark.django_db(transaction=True)
def test_lockout_counts_failures_across_ips(client):
    for n in range(5):
        response = client.post(
            reverse("core:login"),
            {"username": "stage0-fake-user", "password": f"not-a-password-{n}"},
            REMOTE_ADDR=f"192.0.2.{10 + n}",
        )
        assert response.status_code == 200
    # Locked even when checked from a sixth, never-seen IP.
    assert login_is_locked("STAGE0-FAKE-USER", "192.0.2.99")
    assert AuditEvent.objects.filter(event_type="login_failed").count() == 5
    blocked = client.post(
        reverse("core:login"),
        {"username": "stage0-fake-user", "password": "another-never-log"},
        REMOTE_ADDR="192.0.2.99",
    )
    assert blocked.status_code == 200
    assert "تلاش‌های ورود بیش از حد" in blocked.content.decode()
    assert AuditEvent.objects.filter(event_type="login_locked").exists()
    assert not AuditEvent.objects.filter(details__contains="not-a-password").exists()


@pytest.mark.django_db(transaction=True)
def test_four_failures_across_ips_do_not_lock(client):
    for n in range(4):
        response = client.post(
            reverse("core:login"),
            {"username": "stage0-fake-user-2", "password": f"not-a-password-{n}"},
            REMOTE_ADDR=f"192.0.2.{20 + n}",
        )
        assert response.status_code == 200
    assert not login_is_locked("stage0-fake-user-2", "192.0.2.99")
