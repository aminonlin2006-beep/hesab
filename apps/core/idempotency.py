"""Concurrency-safe idempotency helper using savepoint INSERT + IntegrityError catch (Fix-13)."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.core.models import Business, IdempotencyKey


def acquire_idempotency_slot(
    business: Business,
    key: str | None,
    request_hash: str,
) -> tuple[IdempotencyKey | None, bool]:
    """Acquire an idempotency slot inside an active transaction.

    Returns (slot, is_duplicate):
    - If key is None/empty -> (None, False).
    - If newly inserted -> (slot, False).
    - If duplicate key with matching request_hash -> (existing_slot, True).
    - If duplicate key with different request_hash -> raises ValidationError.
    """
    clean_key = (key or "").strip() or None
    if clean_key is None:
        return None, False

    try:
        with transaction.atomic():
            slot = IdempotencyKey.objects.create(
                business=business,
                key=clean_key,
                request_hash=request_hash,
            )
            return slot, False
    except IntegrityError:
        existing = IdempotencyKey.objects.select_for_update().get(
            business=business,
            key=clean_key,
        )
        if existing.request_hash != request_hash:
            raise ValidationError("کلید یکتایی تکراری با محتوای متفاوت ارسال شده است.")
        return existing, True


def complete_idempotency_slot(
    slot: IdempotencyKey | None,
    result_type: str,
    result_id: int,
) -> None:
    """Record the resulting domain object id on an acquired IdempotencyKey."""
    if slot is None:
        return
    slot.result_type = result_type
    slot.result_id = result_id
    slot.save(update_fields=["result_type", "result_id"])
