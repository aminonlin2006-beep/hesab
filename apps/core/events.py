"""Document events (batch 3): one place where every module hears about posted / deleted documents.

Services do not know who listens. After the database transaction commits, a signal is sent with
plain ids, so a slow or broken listener can never undo or block a posting. Listeners today:
treasury auto-settlement. Tomorrow: CRM timeline, tax (مودیان) queue, webhooks, the assistant.

    from apps.core.events import document_posted
    document_posted.connect(my_handler, dispatch_uid="crm_timeline")

    def my_handler(sender, *, doc_type, doc_id, business_id, party_id, actor_id, ip_address, **kw): ...
"""
from __future__ import annotations

import functools
import logging
from typing import Any, Callable

from django.db import transaction
from django.dispatch import Signal

logger = logging.getLogger(__name__)

document_posted = Signal()  # a document became final (new, edited copy, restored copy)
document_voided = Signal()  # a document was deleted (reversed with its own date)


def _payload(doc_type: str, doc: Any, actor: Any, ip_address: str | None) -> dict[str, Any] | None:
    doc_id = getattr(doc, "pk", None)
    business_id = getattr(doc, "business_id", None)
    if not doc_id or not business_id:
        return None
    return {
        "doc_type": doc_type,
        "doc_id": doc_id,
        "business_id": business_id,
        "party_id": getattr(doc, "party_id", None),
        "actor_id": getattr(actor, "pk", None),
        "ip_address": ip_address,
    }


def emit_after_commit(signal: Signal, *, doc_type: str, doc: Any, actor: Any = None, ip_address: str | None = None) -> None:
    payload = _payload(doc_type, doc, actor, ip_address)
    if payload is None:
        return

    def _send() -> None:
        for receiver, result in signal.send_robust(sender=doc_type, **payload):
            if isinstance(result, Exception):
                logger.error("document event receiver %r failed: %r", receiver, result)

    transaction.on_commit(_send)


def emits(signal: Signal, doc_type: str, doc_kwarg: str | None = None) -> Callable:
    """Wrap a posting/reversing service so it announces the document after commit.

    doc_kwarg: name of the keyword argument holding the document (reverse services);
    when None the service's return value is the document (post services).
    """

    def deco(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            result = fn(*args, **kwargs)
            try:
                doc = kwargs.get(doc_kwarg) if doc_kwarg else result
                emit_after_commit(
                    signal,
                    doc_type=doc_type,
                    doc=doc,
                    actor=kwargs.get("actor"),
                    ip_address=kwargs.get("ip_address"),
                )
            except Exception:  # never let an announcement break a posting
                logger.exception("could not schedule %s event", doc_type)
            return result

        wrapper.__wrapped_by_events__ = True  # type: ignore[attr-defined]
        return wrapper

    return deco
