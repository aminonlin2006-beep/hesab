"""Lockout must count failures per username across IPs (Stage 0 finding).

Proven 2026-12-08 on staging: 7 failed logins for one username from 7
different egress IPs recorded 7 login_failed events and 0 login_locked
events — the per-(username, IP) keying never tripped. After the fix, five
failures from five different IPs must lock the account.
"""

import json

import pytest
from django.urls import reverse

from apps.core.auth_security import login_is_locked
from apps.core.models import AuditEvent


def _passwords_in_audit_details(passwords):
    """Return the submitted passwords found in serialized audit details.

    A plain ``details__contains=<str>`` check on a JSONField is vacuous:
    PostgreSQL containment of a scalar against a JSON object is always
    false, so it would pass even if a password were stored. Serialize
    every event's details and search the text instead. (CodeRabbit PR #3,
    round 2.)
    """
    serialized = [
        json.dumps(event.details or {}, ensure_ascii=False)
        for event in AuditEvent.objects.all()
    ]
    return [pw for pw in passwords if any(pw in text for text in serialized)]


@pytest.mark.django_db(transaction=True)
def test_lockout_counts_failures_across_ips(client):
    passwords = [f"not-a-password-{n}" for n in range(5)] + ["another-never-log"]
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
    # No submitted password — including the blocked attempt's — may
    # appear anywhere in the audit details.
    assert _passwords_in_audit_details(passwords) == []


@pytest.mark.django_db(transaction=True)
def test_password_leak_check_detects_plaintext_password():
    """Positive control: the serialized check must flag a password stored
    under a non-redacted key, so the assertion above is not vacuous.
    (AuditEvent.save() redacts keys containing "password"/"secret"/"token"
    etc. — sanitize_audit_details — so the control deliberately uses a
    key the sanitizer does not touch; that is exactly the hole the check
    guards: a password smuggled in under an innocent-looking key.)"""
    AuditEvent.objects.create(
        event_type="login_failed",
        status=AuditEvent.STATUS_REJECTED,
        details={"username": "stage0-fake-user", "note": "not-a-password-0"},
    )
    assert _passwords_in_audit_details(["not-a-password-0"]) == ["not-a-password-0"]
    assert _passwords_in_audit_details(["never-submitted"]) == []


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
