"""Phase 20: AI purchase/expense/image drafts, consent, errors, toggle."""

import datetime

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from apps.assistant.models import AiDraft
from apps.assistant.services import (
    AiUnavailable,
    confirm_draft,
    create_draft,
    create_draft_from_image,
)
from apps.commerce.models import Invoice
from apps.commerce.services import create_party
from apps.core.types import today_tehran
from apps.inventory.models import Item
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.treasury.models import CashTransaction

pytestmark = pytest.mark.django_db

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def ai_env(business, manager_user):
    seed_default_coa(business, manager_user)
    today = today_tehran()
    create_fiscal_year(
        business=business, actor=manager_user, name="سال جاری",
        start_date=today - datetime.timedelta(days=180),
        end_date=today + datetime.timedelta(days=180),
    )
    ensure_default_warehouse(business)
    vendor = create_party(
        business=business, name="آقای احمدی", is_customer=False,
        is_vendor=True, actor=manager_user,
    )
    item = create_item(
        business=business, item_type=Item.TYPE_GOODS, code="SEEDLING",
        name="نهال گلدانی", actor=manager_user,
    )
    return {"vendor": vendor, "item": item}


def _enable(business):
    business.ai_assistant_enabled = True
    business.save(update_fields=["ai_assistant_enabled"])


def _png(text: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(
        "invoice.png", PNG_MAGIC + text.encode(), content_type="image/png"
    )


@override_settings(HESABB_AI_FAKE=True, HESABB_AI_API_KEY="")
def test_purchase_draft_then_confirm_creates_draft_purchase_invoice(
    business, manager_user, ai_env
):
    _enable(business)
    draft = create_draft(
        business=business, actor=manager_user, kind=AiDraft.KIND_PURCHASE,
        text="خرید از آقای احمدی، نهال گلدانی ۵ عدد هر عدد ۸۰۰۰۰",
        consent=True,
    )
    assert draft.kind == AiDraft.KIND_PURCHASE
    assert Invoice.objects.count() == 0
    invoice = confirm_draft(
        draft=draft, actor=manager_user,
        party_id=ai_env["vendor"].pk, lines=draft.parsed["lines"],
    )
    assert invoice.invoice_type == Invoice.TYPE_PURCHASE
    assert invoice.status == Invoice.STATUS_DRAFT
    assert invoice.net_total_rial == 400_000


@override_settings(HESABB_AI_FAKE=True, HESABB_AI_API_KEY="")
def test_expense_draft_then_confirm_creates_draft_cash_transaction(
    business, manager_user, ai_env
):
    _enable(business)
    draft = create_draft(
        business=business, actor=manager_user, kind=AiDraft.KIND_EXPENSE,
        text="هزینه اجاره ۵۰۰۰۰۰۰", consent=True,
    )
    assert draft.parsed["account_name"] == "اجاره"
    assert draft.parsed["amount_rial"] == 5_000_000
    assert CashTransaction.objects.count() == 0
    tx = confirm_draft(
        draft=draft, actor=manager_user,
        amount_rial=draft.parsed["amount_rial"],
        account_id=draft.parsed["account_id"],
        description=draft.parsed["description"],
    )
    assert tx.status == CashTransaction.STATUS_DRAFT
    assert tx.tx_type == CashTransaction.TX_EXPENSE_ACCRUED
    assert tx.amount_rial == 5_000_000
    assert tx.journal_entry_id is None
    draft.refresh_from_db()
    assert draft.cash_transaction_id == tx.pk


@override_settings(HESABB_AI_FAKE=True, HESABB_AI_API_KEY="")
def test_image_draft_deleted_unless_kept(business, manager_user, ai_env, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    _enable(business)
    draft = create_draft_from_image(
        business=business, actor=manager_user, kind=AiDraft.KIND_PURCHASE,
        upload=_png("خرید از آقای احمدی، نهال گلدانی ۲ عدد هر عدد ۷۰۰۰۰"),
        consent=True,
    )
    assert draft.parsed["lines"][0]["qty_milli"] == 2_000
    assert not draft.image  # processed in memory, never stored
    assert list(tmp_path.rglob("*")) == []
    kept = create_draft_from_image(
        business=business, actor=manager_user, kind=AiDraft.KIND_PURCHASE,
        upload=_png("خرید از آقای احمدی، نهال گلدانی ۱ عدد هر عدد ۷۰۰۰۰"),
        consent=True, keep_image=True,
    )
    assert kept.image
    assert kept.image.storage.exists(kept.image.name)


@override_settings(HESABB_AI_FAKE=True, HESABB_AI_API_KEY="")
def test_image_validation_and_consent(business, manager_user, ai_env):
    _enable(business)
    with pytest.raises(ValidationError):
        create_draft_from_image(
            business=business, actor=manager_user,
            upload=_png("متن"), consent=False,
        )
    bad = SimpleUploadedFile("x.png", b"not-an-image", content_type="image/png")
    with pytest.raises(ValidationError):
        create_draft_from_image(
            business=business, actor=manager_user, upload=bad, consent=True,
        )
    big = SimpleUploadedFile(
        "x.png", PNG_MAGIC + b"0" * (5 * 1024 * 1024), content_type="image/png"
    )
    with pytest.raises(ValidationError):
        create_draft_from_image(
            business=business, actor=manager_user, upload=big, consent=True,
        )
    assert AiDraft.objects.count() == 0


@override_settings(HESABB_AI_FAKE=False, HESABB_AI_API_KEY="")
def test_toggle_off_and_no_key(business, manager_user, ai_env):
    with pytest.raises(ValidationError):
        create_draft(
            business=business, actor=manager_user, kind=AiDraft.KIND_PURCHASE,
            text="خرید", consent=True,
        )
    _enable(business)
    with pytest.raises(AiUnavailable):
        create_draft(
            business=business, actor=manager_user, kind=AiDraft.KIND_EXPENSE,
            text="هزینه اجاره ۱۰۰۰", consent=True,
        )
    assert AiDraft.objects.count() == 0


@override_settings(HESABB_AI_FAKE=False, HESABB_AI_API_KEY="test-key-not-real")
def test_provider_error_image_and_key_never_echoed(
    business, manager_user, ai_env, monkeypatch
):
    _enable(business)

    def _fail(*args, **kwargs):
        raise OSError("network down")

    monkeypatch.setattr("apps.assistant.services.urllib.request.urlopen", _fail)
    with pytest.raises(Exception) as excinfo:
        create_draft_from_image(
            business=business, actor=manager_user,
            upload=_png("فاکتور"), consent=True,
        )
    assert "test-key-not-real" not in str(excinfo.value)
    assert AiDraft.objects.count() == 0


@override_settings(HESABB_AI_FAKE=True, HESABB_AI_API_KEY="")
def test_ui_purchase_and_expense_flow(client, business, manager_user, ai_env):
    _enable(business)
    client.force_login(manager_user)
    session = client.session
    session["active_business_id"] = business.id
    session.save()
    resp = client.get(reverse("assistant:draft_create"))
    body = resp.content.decode()
    assert "پیش‌فاکتور خرید" in body
    assert "پس از پردازش حذف می‌شود" in body
    resp = client.post(
        reverse("assistant:draft_create"),
        {"kind": "expense", "text": "هزینه اجاره ۳۰۰۰۰۰۰", "consent": "on"},
    )
    draft = AiDraft.objects.get()
    assert resp.status_code == 302
    resp = client.get(reverse("assistant:draft_detail", args=[draft.pk]))
    assert resp.status_code == 200
    assert "ثبت قطعی با خودتان است" in resp.content.decode()
