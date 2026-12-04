"""Batch 4-b: pre-invoice wording, share text, attachments, statement actions, dashboard debtors."""
from __future__ import annotations

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from tests.test_batch3 import _sale
from tests.test_phase5b_forms import _cash_env
from tests.test_section12b import _form

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


@pytest.mark.django_db
def test_pre_invoice_wording_print_and_list(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    client.force_login(manager_user)
    form = client.get(reverse("commerce:invoice_create"), {"type": "sales"}).content.decode()
    assert "ذخیره به‌عنوان پیش‌فاکتور" in form
    resp = client.post(reverse("commerce:invoice_create"), _form(customer, [(service, "1", "۵۰٬۰۰۰", "")], action="draft"))
    assert resp.status_code == 302
    draft = Invoice.objects.get(business=biz, status=Invoice.STATUS_DRAFT)
    detail = client.get(reverse("commerce:invoice_detail", args=[draft.id])).content.decode()
    assert "پیش‌فاکتور" in detail and "تبدیل پیش‌فاکتور به فاکتور قطعی" in detail and "ارسال" in detail
    assert "پیش‌فاکتور" in client.get(reverse("commerce:invoice_print", args=[draft.id])).content.decode()
    assert "پیش‌فاکتور" in client.get(reverse("commerce:invoice_list"), {"type": "sales"}).content.decode()


@pytest.mark.django_db
def test_share_text_and_statement_actions_and_dashboard(client, manager_user):
    from apps.commerce.previews import invoice_share_text, party_balance_share_text

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user, "1405/09/01", 1_000_000)
    text = invoice_share_text(inv, biz.display_currency)
    assert customer.name in text and "مبلغ قابل پرداخت" in text and "ماندهٔ حساب" in text and "خدمت نصب" in text
    assert "(بدهکار)" in party_balance_share_text(biz, customer, biz.display_currency)

    client.force_login(manager_user)
    detail = client.get(reverse("commerce:invoice_detail", args=[inv.id])).content.decode()
    assert "hesabbShare(this)" in detail and "data-share-text=" in detail
    page = client.get(reverse("reporting:parties"), {"section": "statement", "party_id": customer.id}).content.decode()
    assert f"tx_type=receipt&amp;party_id={customer.id}" in page and "ارسال مانده" in page
    dash = client.get(reverse("core:dashboard")).content.decode()
    assert "بیشترین طلب از اشخاص" in dash and customer.name in dash


@pytest.mark.django_db
def test_attachments_upload_view_delete(client, manager_user, settings, tmp_path):
    from apps.core.models import Attachment

    settings.MEDIA_ROOT = tmp_path
    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user, "1405/09/01", 1_000_000)
    client.force_login(manager_user)
    detail_url = reverse("commerce:invoice_detail", args=[inv.id])
    assert "+ افزودن عکس یا PDF" in client.get(detail_url).content.decode()

    resp = client.post(reverse("core:attachment_upload"), {
        "doc_type": "invoice", "doc_id": inv.id, "next": detail_url,
        "file": SimpleUploadedFile("factor.png", PNG, content_type="image/png"),
    })
    assert resp.status_code == 302 and resp["Location"] == detail_url
    att = Attachment.objects.get(business=biz, doc_type="invoice", doc_id=inv.id)
    assert att.original_name == "factor.png" and att.size == len(PNG)
    got = client.get(reverse("core:attachment_file", args=[att.id]))
    assert got.status_code == 200 and b"".join(got.streaming_content) == PNG
    assert reverse("core:attachment_file", args=[att.id]) in client.get(detail_url).content.decode()

    # wrong file type and unknown document are refused
    client.post(reverse("core:attachment_upload"), {
        "doc_type": "invoice", "doc_id": inv.id, "next": detail_url,
        "file": SimpleUploadedFile("x.exe", b"MZ", content_type="application/octet-stream"),
    })
    client.post(reverse("core:attachment_upload"), {
        "doc_type": "invoice", "doc_id": 999999, "next": detail_url,
        "file": SimpleUploadedFile("y.png", PNG, content_type="image/png"),
    })
    assert Attachment.objects.filter(business=biz).count() == 1

    resp = client.post(reverse("core:attachment_delete", args=[att.id]), {"next": detail_url})
    assert resp.status_code == 302 and not Attachment.objects.filter(business=biz).exists()
