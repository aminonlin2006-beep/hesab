"""AI draft services (phase 19).

Privacy boundary (docs/ai-assistant-decision.md):
* The assistant only drafts; posting is always the user's own step.
* The module switch defaults OFF.
* The provider API key comes only from the server environment
  (``HESABB_AI_API_KEY``); it is never stored in the database, code,
  reports or logs, and error messages never echo it.
* No free-provider key chaining is built. Without a key (and without the
  explicit fake gateway used by tests) the feature reports a clear
  "not configured" message and selling is unaffected.
* The only data sent out is the text the user typed plus the names of
  this business's parties/items, and only after the user's explicit
  consent checkbox; the UI states this before sending.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction

from apps.assistant.models import AiDraft
from apps.commerce.models import Invoice, Party
from apps.commerce.services import InvoiceLineInput, create_draft_invoice
from apps.core.modules import module_enabled
from apps.core.permissions import PERM_POST_DOCUMENT
from apps.core.services import require_business_permission
from apps.core.types import today_tehran
from apps.inventory.models import Item

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


class AiUnavailable(Exception):
    """No provider configured (no key, fake gateway off)."""


class AiProviderError(Exception):
    """Provider call failed; message never contains the key or payload."""


def _norm(text: str) -> str:
    return (text or "").translate(_DIGITS).replace("‌", " ").strip()


def _numbers(text: str) -> list[int]:
    return [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", _norm(text))]


class FakeGateway:
    """Deterministic offline gateway for tests; no network, no key."""

    name = "fake"

    def parse(self, text: str, party_names: list[str], item_names: list[str]) -> dict[str, Any]:
        body = _norm(text)
        party_name = next((p for p in party_names if _norm(p) and _norm(p) in body), "")
        lines = []
        for item_name in item_names:
            if _norm(item_name) and _norm(item_name) in body:
                segment = body.split(_norm(item_name), 1)[1]
                nums = _numbers(segment)
                qty = nums[0] if nums else 1
                price = nums[1] if len(nums) > 1 else 0
                lines.append(
                    {"item_name": item_name, "qty_milli": qty * 1000,
                     "unit_price_rial": price}
                )
        return {"party_name": party_name, "lines": lines}


class HttpGateway:
    """OpenAI-compatible chat endpoint with the user's own key.

    The key is read from settings (environment) at call time and only
    ever placed in the Authorization header of this one request.
    """

    name = "http"

    def parse(self, text: str, party_names: list[str], item_names: list[str]) -> dict[str, Any]:
        prompt = (
            "از متن فارسی زیر پیش‌فاکتور فروش استخراج کن و فقط JSON برگردان با شکل "
            '{"party_name": "...", "lines": [{"item_name": "...", "qty": 1, '
            '"unit_price_rial": 0}]}. نام شخص و کالا را فقط از فهرست‌ها انتخاب کن. '
            f"اشخاص: {party_names} کالاها: {item_names} متن: {text}"
        )
        payload = json.dumps(
            {
                "model": settings.HESABB_AI_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
            }
        ).encode()
        request = urllib.request.Request(
            settings.HESABB_AI_BASE_URL.rstrip("/") + "/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {settings.HESABB_AI_API_KEY}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode())
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise AiProviderError(
                "ارائه‌دهندهٔ هوش مصنوعی پاسخ نداد؛ فروش و ثبت دستی بدون تغییر ادامه دارد."
            ) from exc
        try:
            content = data["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            lines = [
                {
                    "item_name": str(line.get("item_name", "")),
                    "qty_milli": int(round(float(line.get("qty", 0)) * 1000)),
                    "unit_price_rial": int(line.get("unit_price_rial", 0)),
                }
                for line in parsed.get("lines", [])
            ]
            return {"party_name": str(parsed.get("party_name", "")), "lines": lines}
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise AiProviderError(
                "پاسخ ارائه‌دهندهٔ هوش مصنوعی قابل خواندن نبود؛ پیش‌نویسی ساخته نشد."
            ) from exc


def get_gateway():
    if getattr(settings, "HESABB_AI_FAKE", False):
        return FakeGateway()
    if getattr(settings, "HESABB_AI_API_KEY", ""):
        return HttpGateway()
    return None


def provider_configured() -> bool:
    return get_gateway() is not None


def create_draft(*, business, actor, text: str, consent: bool) -> AiDraft:
    if not module_enabled(business, "ai_assistant"):
        raise ValidationError("دستیار هوشمند خاموش است.")
    require_business_permission(
        actor, business, PERM_POST_DOCUMENT,
        resource_type="AiDraft", action_label="ai_draft_create",
    )
    if not consent:
        raise ValidationError(
            "برای ارسال متن به ارائه‌دهندهٔ هوش مصنوعی باید رضایت صریح بدهید."
        )
    text = (text or "").strip()
    if not text:
        raise ValidationError("متن پیش‌فاکتور را بنویسید.")
    gateway = get_gateway()
    if gateway is None:
        raise AiUnavailable(
            "کلید API دستیار تنظیم نشده است؛ مدیر سرور باید آن را در محیط سرور بگذارد. "
            "فروش و ثبت دستی بدون تغییر ادامه دارد."
        )
    parties = list(
        Party.objects.filter(business=business, is_active=True).order_by("name")
    )
    items = list(Item.objects.filter(business=business, is_active=True).order_by("name"))
    raw = gateway.parse(text, [p.name for p in parties], [i.name for i in items])
    party = next((p for p in parties if p.name == raw.get("party_name")), None)
    lines = []
    for line in raw.get("lines", []):
        item = next((i for i in items if i.name == line.get("item_name")), None)
        price = int(line.get("unit_price_rial") or 0)
        if price <= 0 and item is not None:
            price = int(item.default_sale_price or 0)
        lines.append(
            {
                "item_id": item.pk if item else None,
                "item_name": line.get("item_name", ""),
                "qty_milli": max(int(line.get("qty_milli") or 0), 0),
                "unit_price_rial": max(price, 0),
            }
        )
    return AiDraft.objects.create(
        business=business,
        created_by=actor,
        source_text=text,
        parsed={
            "party_id": party.pk if party else None,
            "party_name": raw.get("party_name", ""),
            "lines": lines,
        },
        provider=gateway.name,
    )


@transaction.atomic
def confirm_draft(*, draft: AiDraft, actor, party_id: int, lines: list[dict]) -> Invoice:
    """User-confirmed draft -> draft sales invoice via the existing path.

    The invoice is NOT posted here; posting stays the user's own step.
    """
    business = draft.business
    if not module_enabled(business, "ai_assistant"):
        raise ValidationError("دستیار هوشمند خاموش است.")
    require_business_permission(
        actor, business, PERM_POST_DOCUMENT,
        resource_type="AiDraft", action_label="ai_draft_confirm",
    )
    locked = AiDraft.objects.select_for_update().get(pk=draft.pk)
    if locked.status != AiDraft.STATUS_DRAFT:
        raise ValidationError("این پیش‌نویس قبلاً تعیین تکلیف شده است.")
    inputs = [
        InvoiceLineInput(
            item=int(line["item_id"]),
            qty_milli=int(line["qty_milli"]),
            unit_price_rial=int(line["unit_price_rial"]),
        )
        for line in lines
        if line.get("item_id") and int(line.get("qty_milli") or 0) > 0
    ]
    if not inputs:
        raise ValidationError("دست‌کم یک ردیف کالا با تعداد مثبت لازم است.")
    invoice = create_draft_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=today_tehran(),
        party=int(party_id),
        lines=inputs,
        actor=actor,
        description="پیش‌نویس دستیار هوشمند",
    )
    locked.status = AiDraft.STATUS_CONFIRMED
    locked.invoice = invoice
    locked.save(update_fields=["status", "invoice", "updated_at"])
    return invoice


def discard_draft(*, draft: AiDraft, actor) -> None:
    require_business_permission(
        actor, draft.business, PERM_POST_DOCUMENT,
        resource_type="AiDraft", action_label="ai_draft_discard",
    )
    if draft.status == AiDraft.STATUS_DRAFT:
        draft.status = AiDraft.STATUS_DISCARDED
        draft.save(update_fields=["status", "updated_at"])
