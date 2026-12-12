"""Phase 19: AI assistant draft-only, toggle, consent, fake gateway, errors."""

import datetime

import pytest
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse

from apps.assistant.models import AiDraft
from apps.assistant.services import AiUnavailable, confirm_draft, create_draft
from apps.commerce.models import Invoice
from apps.commerce.services import create_party
from apps.core.modules import module_enabled
from apps.core.navigation import assembled_sections
from apps.core.types import today_tehran
from apps.inventory.models import Item
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.services import create_fiscal_year, seed_default_coa

pytestmark = pytest.mark.django_db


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
    customer = create_party(
        business=business, name="آقای احمدی", is_customer=True,
        is_vendor=False, actor=manager_user,
    )
    item = create_item(
        business=business, item_type=Item.TYPE_GOODS, code="SEEDLING",
        name="نهال گلدانی", actor=manager_user,
    )
    return {"customer": customer, "item": item}


def _enable(business):
    business.ai_assistant_enabled = True
    business.save(update_fields=["ai_assistant_enabled"])


def _login(client, business, user):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = business.id
    session.save()


def test_toggle_off_by_default_closes_pages_and_menu(client, business, manager_user, ai_env):
    assert business.ai_assistant_enabled is False
    assert module_enabled(business, "ai_assistant") is False
    assert "ai_assistant" not in [s["id"] for s in assembled_sections(business)]
    _login(client, business, manager_user)
    resp = client.get(reverse("assistant:draft_create"))
    assert resp.status_code == 200
    assert "خاموش است و صفحه‌هایش بسته‌اند" in resp.content.decode()
    with pytest.raises(ValidationError):
        create_draft(business=business, actor=manager_user, text="متن", consent=True)


@override_settings(HESABB_AI_FAKE=True, HESABB_AI_API_KEY="")
def test_fake_gateway_draft_then_user_confirm_creates_draft_invoice(
    business, manager_user, ai_env
):
    _enable(business)
    draft = create_draft(
        business=business, actor=manager_user,
        text="فروش به آقای احمدی، نهال گلدانی ۱۰ عدد هر عدد ۱۲۰۰۰۰",
        consent=True,
    )
    assert draft.provider == "fake"
    assert draft.parsed["party_id"] == ai_env["customer"].pk
    assert draft.parsed["lines"] == [
        {"item_id": ai_env["item"].pk, "item_name": "نهال گلدانی",
         "qty_milli": 10_000, "unit_price_rial": 120_000}
    ]
    # Nothing is posted by the assistant.
    assert Invoice.objects.count() == 0
    invoice = confirm_draft(
        draft=draft, actor=manager_user,
        party_id=ai_env["customer"].pk, lines=draft.parsed["lines"],
    )
    assert invoice.status == Invoice.STATUS_DRAFT
    assert invoice.net_total_rial == 1_200_000
    draft.refresh_from_db()
    assert draft.status == AiDraft.STATUS_CONFIRMED
    assert draft.invoice_id == invoice.pk
    with pytest.raises(ValidationError):
        confirm_draft(
            draft=draft, actor=manager_user,
            party_id=ai_env["customer"].pk, lines=draft.parsed["lines"],
        )


@override_settings(HESABB_AI_FAKE=True, HESABB_AI_API_KEY="")
def test_consent_is_required(business, manager_user, ai_env):
    _enable(business)
    with pytest.raises(ValidationError):
        create_draft(
            business=business, actor=manager_user,
            text="فروش به آقای احمدی", consent=False,
        )
    assert AiDraft.objects.count() == 0


@override_settings(HESABB_AI_FAKE=False, HESABB_AI_API_KEY="")
def test_no_key_clear_message_and_no_draft(business, manager_user, ai_env):
    _enable(business)
    with pytest.raises(AiUnavailable):
        create_draft(
            business=business, actor=manager_user,
            text="فروش به آقای احمدی، نهال گلدانی ۲ عدد", consent=True,
        )
    assert AiDraft.objects.count() == 0


@override_settings(HESABB_AI_FAKE=False, HESABB_AI_API_KEY="test-key-not-real")
def test_provider_error_is_clear_and_key_never_echoed(
    business, manager_user, ai_env, monkeypatch
):
    _enable(business)

    def _fail(*args, **kwargs):
        raise OSError("network down")

    monkeypatch.setattr("apps.assistant.services.urllib.request.urlopen", _fail)
    with pytest.raises(Exception) as excinfo:
        create_draft(
            business=business, actor=manager_user,
            text="فروش به آقای احمدی، نهال گلدانی ۲ عدد", consent=True,
        )
    assert "test-key-not-real" not in str(excinfo.value)
    assert AiDraft.objects.count() == 0


@override_settings(HESABB_AI_FAKE=True, HESABB_AI_API_KEY="")
def test_ui_flow_shows_what_is_sent(client, business, manager_user, ai_env):
    _enable(business)
    _login(client, business, manager_user)
    resp = client.get(reverse("assistant:draft_create"))
    body = resp.content.decode()
    assert "چه چیزی فرستاده می‌شود" in body
    assert "رضایت می‌دهم" in body
    resp = client.post(
        reverse("assistant:draft_create"),
        {"text": "فروش به آقای احمدی، نهال گلدانی ۳ عدد هر عدد ۵۰۰۰۰",
         "consent": "on"},
    )
    draft = AiDraft.objects.get()
    assert resp.status_code == 302
    resp = client.get(reverse("assistant:draft_detail", args=[draft.pk]))
    assert resp.status_code == 200
    assert "ثبت قطعی با خودتان است" in resp.content.decode()
