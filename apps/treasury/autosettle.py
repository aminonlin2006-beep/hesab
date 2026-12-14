"""Automatic FIFO settlement (batch 3).

When a document of a person is posted or deleted, every unused credit of that person (receipts,
payments, return credits, opening balances, adjustments) is matched with that person's oldest open
invoices / balances — the same thing a user could do by hand on the settlement screen.
It only touches the settlement sub-ledger (Allocation); journal entries never change.

Runs after commit through apps.core.events, only for businesses with auto_settle on, and never
raises: a pair the rules refuse is skipped.
"""
from __future__ import annotations

import logging

from django.core.exceptions import PermissionDenied, ValidationError

logger = logging.getLogger(__name__)


def auto_settle_party(*, business, party, actor, ip_address: str | None = None) -> int:
    """Settle the person's open credits FIFO on both sides; returns the amount settled (rial)."""
    from apps.treasury.allocations import list_party_credit_sources, list_party_open_targets
    from apps.treasury.services import allocate_amount

    if party is None or getattr(party, "is_system", False):
        return 0
    settled = 0
    for side in ("customer", "vendor"):
        targets = [t for t in list_party_open_targets(business, party, side) if t["open_balance"] > 0]
        if not targets:
            continue
        for src in list_party_credit_sources(business, party, side):
            cap = int(src.get("remaining_capacity") or 0)
            for tgt in targets:
                if cap <= 0:
                    break
                if tgt["open_balance"] <= 0:
                    continue
                take = min(cap, tgt["open_balance"])
                try:
                    allocate_amount(
                        business=business,
                        source_type=src["source_type"],
                        source_id=src["source_id"],
                        target_type=tgt["target_type"],
                        target_id=tgt["target_id"],
                        amount_rial=take,
                        actor=actor,
                        ip_address=ip_address,
                    )
                except (ValidationError, PermissionDenied, ValueError) as exc:
                    logger.info("auto-settle skipped %s→%s: %s", src.get("source_id"), tgt.get("target_id"), exc)
                    continue
                cap -= take
                tgt["open_balance"] -= take
                settled += take
    return settled


def on_document_event(sender, *, business_id, party_id, actor_id, ip_address=None, **kwargs) -> None:
    from apps.commerce.models import Party
    from apps.core.models import Business, User

    if not party_id or not actor_id:
        return
    business = Business.objects.filter(pk=business_id, auto_settle=True).first()
    if business is None:
        return
    party = Party.objects.filter(pk=party_id, business_id=business_id).first()
    actor = User.objects.filter(pk=actor_id).first()
    if party is None or actor is None:
        return
    try:
        auto_settle_party(business=business, party=party, actor=actor, ip_address=ip_address)
    except Exception as exc:
        logger.exception("auto-settle failed for party %s", party_id)
        # Review 2026-12-14 (M-H36): leave a trace the manager sees in the
        # activity log instead of failing silently.
        try:
            from apps.core.models import AuditEvent
            from apps.core.services import record_audit_event

            record_audit_event(
                event_type="auto_settle_failed",
                status=AuditEvent.STATUS_REJECTED,
                business=business,
                actor=actor,
                resource_type="Party",
                resource_id=str(party_id),
                details={"message": f"تسویهٔ خودکار «{party.name}» انجام نشد؛ آن را دستی تسویه کنید.",
                         "error": str(exc)[:300]},
                ip_address=ip_address,
            )
        except Exception:
            logger.exception("could not record auto-settle failure")


def connect() -> None:
    from apps.core.events import document_posted, document_voided

    document_posted.connect(on_document_event, dispatch_uid="treasury_autosettle_posted")
    document_voided.connect(on_document_event, dispatch_uid="treasury_autosettle_voided")
