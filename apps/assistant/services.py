"""AI draft services (phases 19-20).

Privacy boundary (docs/ai-assistant-decision.md):
* The assistant only drafts; posting is always the user's own step.
* The module switch defaults OFF.
* The provider API key comes only from the server environment
  (``HESABB_AI_API_KEY``); it is never stored in the database, code,
  reports or logs, and error messages never echo it.
* No free-provider key chaining is built. Without a key (and without the
  explicit fake gateway used by tests) the feature reports a clear
  "not configured" message and selling is unaffected.
* The only data sent out is the text/image the user supplied plus the
  names of this business's parties/items/expense accounts, and only
  after the user's explicit consent checkbox; the UI states this
  before sending. Invoice images are processed in memory and deleted
  (never stored) unless the user explicitly chooses to keep them.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction

from apps.assistant.models import AiDraft
from apps.commerce.models import Invoice, Party
from apps.commerce.services import InvoiceLineInput, create_draft_invoice
from apps.core.modules import module_enabled
from apps.core.permissions import PERM_POST_DOCUMENT
from apps.core.services import require_business_permission
from apps.core.types import today_tehran, loose_milli
from apps.inventory.models import Item
from apps.ledger.models import Account, FiscalYear
from apps.treasury.models import CashTransaction, FinancialAccount

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

MAX_IMAGE_BYTES = 5 * 1024 * 1024
_IMAGE_TYPES = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/webp": (b"RIFF",),
}


class AiUnavailable(Exception):
    """No provider configured (no key, fake gateway off)."""


class AiProviderError(Exception):
    """Provider call failed; message never contains the key or payload."""


def _norm(text: str) -> str:
    return (text or "").translate(_DIGITS).replace("‌", " ").strip()


def _numbers(text: str) -> list[int]:
    return [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", _norm(text))]


def validate_image(upload) -> tuple[bytes, str]:
    """Size/type/magic-byte gate for invoice images; returns (bytes, mime)."""
    if upload is None:
        raise ValidationError("تصویر فاکتور را انتخاب کنید.")
    if upload.size > MAX_IMAGE_BYTES:
        raise ValidationError("حجم تصویر نباید بیشتر از ۵ مگابایت باشد.")
    mime = (getattr(upload, "content_type", "") or "").lower()
    if mime not in _IMAGE_TYPES:
        raise ValidationError("فقط تصویر JPEG یا PNG یا WebP پذیرفته می‌شود.")
    data = upload.read()
    if len(data) > MAX_IMAGE_BYTES:
        raise ValidationError("حجم تصویر نباید بیشتر از ۵ مگابایت باشد.")
    if not any(data.startswith(magic) for magic in _IMAGE_TYPES[mime]):
        raise ValidationError("فایل انتخاب‌شده تصویر معتبر نیست.")
    if mime == "image/webp" and data[8:12] != b"WEBP":
        raise ValidationError("فایل انتخاب‌شده تصویر معتبر نیست.")
    return data, mime


class FakeGateway:
    """Deterministic offline gateway for tests; no network, no key."""

    name = "fake"

    def parse(self, text, party_names, item_names, kind="sales", account_names=()):
        body = _norm(text)
        party_name = next((p for p in party_names if _norm(p) and _norm(p) in body), "")
        if kind == AiDraft.KIND_EXPENSE:
            account_name = next(
                (a for a in account_names if _norm(a) and _norm(a) in body), ""
            )
            nums = _numbers(body)
            return {
                "party_name": party_name,
                "account_name": account_name,
                "amount_rial": nums[-1] if nums else 0,
                "description": text.strip(),
                "lines": [],
            }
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

    def parse_image(self, data, mime, party_names, item_names, kind="purchase",
                    account_names=()):
        # Fake gateway cannot OCR; tests embed the invoice text in the
        # image bytes and it is parsed with the same deterministic rules.
        text = data.decode("utf-8", errors="ignore")
        return self.parse(text, party_names, item_names, kind, account_names)


class HttpGateway:
    """OpenAI-compatible chat endpoint with the user's own key.

    The key is read from settings (environment) at call time and only
    ever placed in the Authorization header of this one request.
    """

    name = "http"

    def _call(self, messages) -> dict[str, Any]:
        payload = json.dumps(
            {
                "model": settings.HESABB_AI_MODEL,
                "messages": messages,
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
            with urllib.request.urlopen(request, timeout=60) as response:
                data = json.loads(response.read().decode())
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise AiProviderError(
                "ارائه‌دهندهٔ هوش مصنوعی پاسخ نداد؛ فروش و ثبت دستی بدون تغییر ادامه دارد."
            ) from exc
        try:
            content = data["choices"][0]["message"]["content"]
            return json.loads(content)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise AiProviderError(
                "پاسخ ارائه‌دهندهٔ هوش مصنوعی قابل خواندن نبود؛ پیش‌نویسی ساخته نشد."
            ) from exc

    @staticmethod
    def _shape(parsed: dict, kind: str) -> dict[str, Any]:
        try:
            if kind == AiDraft.KIND_EXPENSE:
                return {
                    "party_name": str(parsed.get("party_name", "")),
                    "account_name": str(parsed.get("account_name", "")),
                    "amount_rial": int(parsed.get("amount_rial", 0)),
                    "description": str(parsed.get("description", "")),
                    "lines": [],
                }
            lines = [
                {
                    "item_name": str(line.get("item_name", "")),
                    "qty_milli": loose_milli(line.get("qty", 0)),
                    "unit_price_rial": int(line.get("unit_price_rial", 0)),
                }
                for line in parsed.get("lines", [])
            ]
            return {"party_name": str(parsed.get("party_name", "")), "lines": lines}
        except (TypeError, ValueError) as exc:
            raise AiProviderError(
                "پاسخ ارائه‌دهندهٔ هوش مصنوعی قابل خواندن نبود؛ پیش‌نویسی ساخته نشد."
            ) from exc

    @staticmethod
    def _prompt(kind, party_names, item_names, account_names) -> str:
        if kind == AiDraft.KIND_EXPENSE:
            return (
                "از متن فارسی زیر پیش‌نویس هزینه استخراج کن و فقط JSON برگردان با شکل "
                '{"party_name": "...", "account_name": "...", "amount_rial": 0, '
                '"description": "..."}. نام شخص و حساب هزینه را فقط از فهرست‌ها انتخاب کن. '
                f"اشخاص: {party_names} حساب‌های هزینه: {list(account_names)}"
            )
        label = "خرید" if kind == AiDraft.KIND_PURCHASE else "فروش"
        return (
            f"از ورودی زیر پیش‌فاکتور {label} استخراج کن و فقط JSON برگردان با شکل "
            '{"party_name": "...", "lines": [{"item_name": "...", "qty": 1, '
            '"unit_price_rial": 0}]}. نام شخص و کالا را فقط از فهرست‌ها انتخاب کن. '
            f"اشخاص: {party_names} کالاها: {item_names}"
        )

    def parse(self, text, party_names, item_names, kind="sales", account_names=()):
        prompt = self._prompt(kind, party_names, item_names, account_names)
        parsed = self._call(
            [{"role": "user", "content": f"{prompt} متن: {text}"}]
        )
        return self._shape(parsed, kind)

    def parse_image(self, data, mime, party_names, item_names, kind="purchase",
                    account_names=()):
        prompt = self._prompt(kind, party_names, item_names, account_names)
        encoded = base64.b64encode(data).decode()
        parsed = self._call(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{encoded}"},
                        },
                    ],
                }
            ]
        )
        return self._shape(parsed, kind)


def get_gateway():
    if getattr(settings, "HESABB_AI_FAKE", False):
        return FakeGateway()
    if getattr(settings, "HESABB_AI_API_KEY", ""):
        return HttpGateway()
    return None


def provider_configured() -> bool:
    return get_gateway() is not None


def _expense_accounts(business):
    return list(
        Account.objects.filter(
            business=business, is_postable=True, is_active=True,
            code__startswith="61",
        ).order_by("code")
    )


def _guard(business, actor, consent: bool):
    if not module_enabled(business, "ai_assistant"):
        raise ValidationError("دستیار هوشمند خاموش است.")
    require_business_permission(
        actor, business, PERM_POST_DOCUMENT,
        resource_type="AiDraft", action_label="ai_draft_create",
    )
    if not consent:
        raise ValidationError(
            "برای ارسال به ارائه‌دهندهٔ هوش مصنوعی باید رضایت صریح بدهید."
        )
    gateway = get_gateway()
    if gateway is None:
        raise AiUnavailable(
            "کلید API دستیار تنظیم نشده است؛ مدیر سرور باید آن را در محیط سرور بگذارد. "
            "فروش و ثبت دستی بدون تغییر ادامه دارد."
        )
    return gateway


def _build_draft(*, business, actor, kind, raw, provider, source_text=""):
    parties = list(
        Party.objects.filter(business=business, is_active=True).order_by("name")
    )
    items = list(Item.objects.filter(business=business, is_active=True).order_by("name"))
    party = next((p for p in parties if p.name == raw.get("party_name")), None)
    parsed: dict[str, Any] = {
        "party_id": party.pk if party else None,
        "party_name": raw.get("party_name", ""),
        "lines": [],
    }
    if kind == AiDraft.KIND_EXPENSE:
        account = next(
            (a for a in _expense_accounts(business)
             if a.name == raw.get("account_name")),
            None,
        )
        parsed.update(
            {
                "account_id": account.pk if account else None,
                "account_name": raw.get("account_name", ""),
                "amount_rial": max(int(raw.get("amount_rial") or 0), 0),
                "description": raw.get("description", ""),
            }
        )
    else:
        lines = []
        for line in raw.get("lines", []):
            item = next((i for i in items if i.name == line.get("item_name")), None)
            price = int(line.get("unit_price_rial") or 0)
            if price <= 0 and item is not None:
                price = int(
                    item.default_purchase_price
                    if kind == AiDraft.KIND_PURCHASE
                    else item.default_sale_price or 0
                )
            lines.append(
                {
                    "item_id": item.pk if item else None,
                    "item_name": line.get("item_name", ""),
                    "qty_milli": max(int(line.get("qty_milli") or 0), 0),
                    "unit_price_rial": max(price, 0),
                }
            )
        parsed["lines"] = lines
    return AiDraft.objects.create(
        business=business,
        created_by=actor,
        kind=kind,
        source_text=source_text,
        parsed=parsed,
        provider=provider,
    )


def _names(business):
    parties = list(
        Party.objects.filter(business=business, is_active=True).order_by("name")
    )
    items = list(Item.objects.filter(business=business, is_active=True).order_by("name"))
    accounts = _expense_accounts(business)
    return (
        [p.name for p in parties],
        [i.name for i in items],
        [a.name for a in accounts],
    )


def create_draft(*, business, actor, text: str, consent: bool,
                 kind: str = AiDraft.KIND_SALES) -> AiDraft:
    if kind not in dict(AiDraft.KIND_CHOICES):
        raise ValidationError("نوع پیش‌نویس نامعتبر است.")
    gateway = _guard(business, actor, consent)
    text = (text or "").strip()
    if not text:
        raise ValidationError("متن پیش‌نویس را بنویسید.")
    party_names, item_names, account_names = _names(business)
    raw = gateway.parse(text, party_names, item_names, kind, account_names)
    return _build_draft(
        business=business, actor=actor, kind=kind, raw=raw,
        provider=gateway.name, source_text=text,
    )


def create_draft_from_image(*, business, actor, upload, consent: bool,
                            kind: str = AiDraft.KIND_PURCHASE,
                            keep_image: bool = False) -> AiDraft:
    """Invoice image -> draft. The image is deleted after processing
    (processed in memory, never stored) unless keep_image is chosen."""
    if kind not in (AiDraft.KIND_SALES, AiDraft.KIND_PURCHASE):
        raise ValidationError("تصویر فاکتور فقط برای پیش‌فاکتور فروش یا خرید است.")
    gateway = _guard(business, actor, consent)
    data, mime = validate_image(upload)
    party_names, item_names, account_names = _names(business)
    raw = gateway.parse_image(
        data, mime, party_names, item_names, kind, account_names
    )
    draft = _build_draft(
        business=business, actor=actor, kind=kind, raw=raw,
        provider=gateway.name, source_text="",
    )
    if keep_image:
        ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[mime]
        draft.image.save(f"invoice.{ext}", ContentFile(data), save=True)
    # Without keep_image nothing was written to storage: the bytes only
    # lived in memory for this call and are now dropped.
    return draft


@transaction.atomic
def confirm_draft(*, draft: AiDraft, actor, party_id: int = 0,
                  lines: list[dict] | None = None,
                  amount_rial: int = 0, account_id: int = 0,
                  financial_account_id: int = 0,
                  description: str = ""):
    """User-confirmed draft -> draft document via the existing path.

    Sales/purchase create a *draft* invoice; expense creates a *draft*
    cash transaction. Nothing is posted here; posting stays the user's
    own step.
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

    if locked.kind == AiDraft.KIND_EXPENSE:
        amount = int(amount_rial or 0)
        if amount <= 0:
            raise ValidationError("مبلغ هزینه باید مثبت باشد.")
        account = Account.objects.filter(
            business=business, pk=account_id, is_postable=True,
            is_active=True, code__startswith="61",
        ).first()
        if account is None:
            raise ValidationError("حساب هزینه را انتخاب کنید.")
        fa = None
        if financial_account_id:
            fa = FinancialAccount.objects.filter(
                business=business, pk=financial_account_id, is_active=True
            ).first()
            if fa is None:
                raise ValidationError("صندوق یا حساب بانکی پیدا نشد.")
        today = today_tehran()
        fy = FiscalYear.objects.filter(
            business=business, start_date__lte=today, end_date__gte=today
        ).first()
        if fy is None:
            raise ValidationError("سال مالی متناظر با امروز یافت نشد.")
        party = None
        if party_id:
            party = Party.objects.filter(
                business=business, pk=party_id, is_active=True
            ).first()
        tx = CashTransaction.objects.create(
            business=business,
            fiscal_year=fy,
            tx_type=(
                CashTransaction.TX_EXPENSE_CASH
                if fa is not None
                else CashTransaction.TX_EXPENSE_ACCRUED
            ),
            status=CashTransaction.STATUS_DRAFT,
            effective_date=today,
            amount_rial=amount,
            financial_account=fa,
            party=party,
            contra_account=account,
            description=(description or locked.parsed.get("description", "")).strip(),
            created_by=actor,
        )
        locked.status = AiDraft.STATUS_CONFIRMED
        locked.cash_transaction = tx
        locked.save(update_fields=["status", "cash_transaction", "updated_at"])
        return tx

    inputs = [
        InvoiceLineInput(
            item=int(line["item_id"]),
            qty_milli=int(line["qty_milli"]),
            unit_price_rial=int(line["unit_price_rial"]),
        )
        for line in (lines or [])
        if line.get("item_id") and int(line.get("qty_milli") or 0) > 0
    ]
    if not inputs:
        raise ValidationError("دست‌کم یک ردیف کالا با تعداد مثبت لازم است.")
    invoice = create_draft_invoice(
        business=business,
        invoice_type=(
            Invoice.TYPE_PURCHASE
            if locked.kind == AiDraft.KIND_PURCHASE
            else Invoice.TYPE_SALES
        ),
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
