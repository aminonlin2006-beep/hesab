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
    """Return whether this username/IP pair has five recent failures without success."""
    normalized = normalize_login_username(username)
    if not normalized:
        return False
    since = timezone.now() - LOCKOUT_WINDOW
    events = AuditEvent.objects.filter(
        event_type__in=("login_failed", "login"),
        created_at__gte=since,
        details__username_normalized=normalized,
    )
    if ip_address:
        events = events.filter(ip_address=ip_address)
    else:
        events = events.filter(ip_address__isnull=True)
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
