"""Database-backed login throttling and Django database-session revocation."""

from __future__ import annotations

from datetime import timedelta

from django.contrib.sessions.models import Session
from django.utils import timezone

from apps.core.models import AuditEvent, User
from apps.core.services import record_audit_event

LOCKOUT_LIMIT = 5
LOCKOUT_WINDOW = timedelta(minutes=15)


def normalize_login_username(value: str) -> str:
    return (value or "").strip().casefold()


def login_is_locked(username: str, ip_address: str | None) -> bool:
    """Return whether this username has five recent failures without success.

    Failures are counted per username across all IPs: the bucket key is
    the casefolded username (``normalize_login_username``), and the window
    is the most recent 15 minutes. Five failures in that window lock the
    account for 15 minutes; a successful login resets the counter (the
    success event breaks the failure chain, so later failures count from
    zero). The previous per-(username, IP) keying never tripped for
    sources behind a rotating-IP egress (each attempt arrived from a new
    IP), so a distributed guessing attack could try indefinitely. The IP
    is still recorded on every audit event; only the lockout decision
    ignores it.

    Locked-login rejection (as implemented in ``core:login``): while the
    account is locked the view returns an unbound form plus a
    ``lockout_message`` context variable WITHOUT validating the bound
    form — even a correct password is rejected and only the lock message
    is shown. The attempt that reaches the fifth failure is different:
    it is validated normally (and fails), then the lock message is added
    to the bound form's errors alongside the invalid-login error.

    Casefold note: the bucket key is the casefolded username, so two
    usernames differing only by case would share one bucket. That cannot
    happen for real accounts: the only production creation path
    (``apps/core/users.py:create_member``) sets the username to the
    normalized mobile number (``normalize_mobile`` — exactly 11 ASCII
    digits, ``09\\d{9}``), and ``casefold()`` is the identity on digits.
    The only other creation site is the demo seed command with three
    fixed lowercase names. The throttle key is therefore aligned with
    the identity Django authenticates for every real account.

    Trade-off: five failed attempts for one username — even from different
    IPs — lock the account for 15 minutes, so an attacker can deliberately
    lock a real user's account for a short time. For a small app with a
    handful of users this is the right trade: the lock is only 15 minutes
    and a successful login resets the counter.
    """
    normalized = normalize_login_username(username)
    if not normalized:
        return False
    since = timezone.now() - LOCKOUT_WINDOW
    events = AuditEvent.objects.filter(
        event_type__in=("login_failed", "login"),
        created_at__gte=since,
        details__username_normalized=normalized,
    )
    recent = list(events.order_by("-created_at", "-id").values_list("event_type", flat=True)[:LOCKOUT_LIMIT + 1])
    failures = 0
    for event_type in recent:
        if event_type == "login":
            break
        if event_type in {"login_failed", "login_locked"}:
            failures += 1
        if failures >= LOCKOUT_LIMIT:
            return True
    return False


def audit_login_failure(username: str, ip_address: str | None, *, locked: bool = False) -> None:
    """Persist a password-free rejection record for a failed or locked login."""
    normalized = normalize_login_username(username)
    record_audit_event(
        event_type="login_locked" if locked else "login_failed",
        status=AuditEvent.STATUS_REJECTED,
        details={
            "username": (username or "").strip()[:150],
            "username_normalized": normalized[:150],
            "lockout_minutes": int(LOCKOUT_WINDOW.total_seconds() // 60) if locked else None,
        },
        ip_address=ip_address,
    )


def audit_login_success(user: User, ip_address: str | None) -> None:
    record_audit_event(
        event_type="login",
        status=AuditEvent.STATUS_SUCCESS,
        actor=user,
        resource_type="User",
        resource_id=str(user.pk),
        details={"username": user.username, "username_normalized": normalize_login_username(user.username)},
        ip_address=ip_address,
    )


def revoke_user_sessions(user: User) -> int:
    """Delete all non-expired database sessions belonging to the given user."""
    user_id = str(user.pk)
    session_ids = []
    for session in Session.objects.filter(expire_date__gt=timezone.now()).iterator():
        try:
            if session.get_decoded().get("_auth_user_id") == user_id:
                session_ids.append(session.session_key)
        except (ValueError, TypeError):
            continue
    if session_ids:
        Session.objects.filter(session_key__in=session_ids).delete()
    return len(session_ids)
