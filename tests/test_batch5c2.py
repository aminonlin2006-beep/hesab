"""Batch 5-C2 tests: last price lookup, business logo on print, public read-only links,
per-invoice profit, top-selling & stagnant items, and year-over-year comparison.
"""

from __future__ import annotations

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _login(client, user, biz):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()


def _add_member(biz, user, role_code: str):
    from apps.core.models import BusinessMembership, Role

    roles = Role.ensure_defaults()
    membership, _ = BusinessMembership.objects.update_or_create(
        business=biz, user=user, defaults={"role": roles[role_code], "is_active": True}
    )
    return membership


def _make_goods(biz, user, code: str, name: str):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    return create_item(business=biz, item_type=Item.TYPE_GOODS, code=code, name=name, actor=user)


def _post_inv(biz, inv_type: str, party, item, user, day: str, qty_milli: int, price_rial: int):
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.core.types import jalali_to_gregorian

    return post_invoice(
        business=biz,
        invoice_type=inv_type,
        effective_date=jalali_to_gregorian(day),
        party=party,
        lines=[InvoiceLineInput(item=item, qty_milli=qty_milli, unit_price_rial=price_rial)],
        actor=user,
    )


@pytest.mark.django_db
def test_last_price_endpoint_posted_only_and_permission(client, manager_user, operator_user):
    from apps.commerce.models import Invoice, InvoiceLine
    from apps.commerce.services import create_party
    from apps.core.permissions import ROLE_OPERATOR
    from apps.core.types import jalali_to_gregorian

    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    _add_member(biz, operator_user, ROLE_OPERATOR)
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ تست", is_vendor=True, actor=manager_user)
    goods = _make_goods(biz, manager_user, "G-LP1", "کالای قیمت")

    _post_inv(biz, Invoice.TYPE_PURCHASE, vendor, goods, manager_user, "1405/02/10", 10_000, 100_000)
    _post_inv(biz, Invoice.TYPE_SALES, customer, goods, manager_user, "1405/02/15", 2_000, 180_000)

    # Draft invoice with different price must be ignored
    fy = biz.fiscal_years.first()
    draft = Invoice.objects.create(
        business=biz,
        fiscal_year=fy,
        invoice_type=Invoice.TYPE_SALES,
        status=Invoice.STATUS_DRAFT,
        effective_date=jalali_to_gregorian("1405/02/20"),
        party=customer,
        created_by=manager_user,
    )
    InvoiceLine.objects.create(
        invoice=draft, line_no=1, item=goods, qty_milli=1_000, unit_price_rial=999_000
    )

    url = reverse("commerce:item_last_price")
    _login(client, manager_user, biz)
    resp = client.get(url, {"item_id": goods.id, "party_id": customer.id})
    assert resp.status_code == 200
    data = resp.json()
    assert data["last_sale"]["price_rial"] == 180_000
    assert "آخرین فروش به همین شخص" in data["last_sale_text"]
    assert data["last_purchase"]["price_rial"] == 100_000
    assert "آخرین خرید" in data["last_purchase_text"]

    # Operator lacks view_profit_cost -> must not receive purchase price
    _login(client, operator_user, biz)
    resp_op = client.get(url, {"item_id": goods.id, "party_id": customer.id})
    assert resp_op.status_code == 200
    data_op = resp_op.json()
    assert data_op["last_sale"]["price_rial"] == 180_000
    assert data_op["last_purchase"] is None
    assert data_op["last_purchase_text"] == ""


@pytest.mark.django_db
def test_business_logo_upload_and_print(client, manager_user, settings, tmp_path):
    from apps.commerce.models import Invoice

    settings.MEDIA_ROOT = tmp_path
    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    inv = _post_inv(biz, Invoice.TYPE_SALES, customer, service, manager_user, "1405/03/01", 1_000, 200_000)

    _login(client, manager_user, biz)
    upload = SimpleUploadedFile("logo.png", _TINY_PNG, content_type="image/png")
    resp = client.post(reverse("core:settings_logo"), {"logo": upload})
    assert resp.status_code == 302
    biz.refresh_from_db()
    assert bool(biz.logo)

    logo_url = reverse("core:business_logo")
    assert client.get(logo_url).status_code == 200

    inv_print = client.get(reverse("commerce:invoice_print", args=[inv.id]))
    assert inv_print.status_code == 200
    assert logo_url in inv_print.content.decode("utf-8")

    stmt_print = client.get(reverse("reporting:party_statement_print", args=[customer.id]))
    assert stmt_print.status_code == 200
    assert logo_url in stmt_print.content.decode("utf-8")

    # Removing logo works cleanly
    resp_del = client.post(reverse("core:settings_logo"), {"action": "remove"})
    assert resp_del.status_code == 302
    biz.refresh_from_db()
    assert not biz.logo
    assert client.get(logo_url).status_code == 404


@pytest.mark.django_db
def test_public_link_invoice_and_statement_and_revoke(client, manager_user):
    from apps.commerce.models import Invoice
    from apps.commerce.public_links import PublicLink

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    inv = _post_inv(biz, Invoice.TYPE_SALES, customer, service, manager_user, "1405/03/05", 1_000, 500_000)

    _login(client, manager_user, biz)
    resp = client.post(
        reverse("commerce:public_link_create"),
        {"kind": "invoice", "invoice_id": inv.id, "next": reverse("commerce:invoice_detail", args=[inv.id])},
    )
    assert resp.status_code == 302
    inv_link = PublicLink.objects.get(business=biz, kind=PublicLink.KIND_INVOICE, invoice=inv)

    # Unauthenticated visitor can view invoice with zero internal menus or links
    anon = client.__class__()
    pub_resp = anon.get(reverse("commerce:public_document", args=[inv_link.token]))
    assert pub_resp.status_code == 200
    html = pub_resp.content.decode("utf-8")
    assert customer.name in html
    assert 'id="hesabb-nav-sections"' not in html
    assert "<a " not in html

    # Revoke makes link return 404
    rev_resp = client.post(
        reverse("commerce:public_link_revoke", args=[inv_link.id]),
        {"next": reverse("commerce:invoice_detail", args=[inv.id])},
    )
    assert rev_resp.status_code == 302
    assert anon.get(reverse("commerce:public_document", args=[inv_link.token])).status_code == 404

    # Party statement public link
    fy = biz.fiscal_years.first()
    resp_st = client.post(
        reverse("commerce:public_link_create"),
        {"kind": "party_statement", "party_id": customer.id, "fiscal_year_id": fy.id, "next": "/"},
    )
    assert resp_st.status_code == 302
    st_link = PublicLink.objects.get(business=biz, kind=PublicLink.KIND_PARTY_STATEMENT, party=customer)
    st_resp = anon.get(reverse("commerce:public_document", args=[st_link.token]))
    assert st_resp.status_code == 200
    st_html = st_resp.content.decode("utf-8")
    assert customer.name in st_html
    assert 'id="hesabb-nav-sections"' not in st_html
    assert "<a " not in st_html


@pytest.mark.django_db
def test_invoice_profit_report_and_permission(client, manager_user, operator_user):
    from apps.commerce.models import Invoice
    from apps.commerce.services import create_party
    from apps.core.permissions import ROLE_OPERATOR
    from apps.reporting.invoice_profit import invoice_profit_report

    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    _add_member(biz, operator_user, ROLE_OPERATOR)
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ سود", is_vendor=True, actor=manager_user)
    goods = _make_goods(biz, manager_user, "G-PR1", "کالای سود")

    _post_inv(biz, Invoice.TYPE_PURCHASE, vendor, goods, manager_user, "1405/04/01", 10_000, 100_000)
    sale = _post_inv(biz, Invoice.TYPE_SALES, customer, goods, manager_user, "1405/04/05", 4_000, 250_000)

    fy = biz.fiscal_years.first()
    rep = invoice_profit_report(fiscal_year=fy)
    assert len(rep["rows"]) == 1
    row = rep["rows"][0]
    assert row["invoice_id"] == sale.id
    assert row["net_sales_rial"] == 1_000_000
    assert row["cogs_rial"] == 400_000
    assert row["profit_rial"] == 600_000
    assert rep["total_profit"] == 600_000

    _login(client, manager_user, biz)
    assert client.get(reverse("reporting:invoice_profit")).status_code == 200

    _login(client, operator_user, biz)
    assert client.get(reverse("reporting:invoice_profit")).status_code == 403


@pytest.mark.django_db
def test_item_performance_top_selling_and_stagnant(client, manager_user):
    from apps.commerce.models import Invoice
    from apps.commerce.services import create_party
    from apps.reporting.item_performance import item_performance_report

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ انبار", is_vendor=True, actor=manager_user)
    fast_item = _make_goods(biz, manager_user, "G-FAST", "کالای پرفروش")
    stagnant_item = _make_goods(biz, manager_user, "G-SLOW", "کالای راکد")

    _post_inv(biz, Invoice.TYPE_PURCHASE, vendor, fast_item, manager_user, "1405/05/01", 20_000, 50_000)
    _post_inv(biz, Invoice.TYPE_PURCHASE, vendor, stagnant_item, manager_user, "1405/05/01", 10_000, 80_000)

    # fast_item: higher qty (5), lower amount (500k); service: lower qty (1), higher amount (2M)
    _post_inv(biz, Invoice.TYPE_SALES, customer, fast_item, manager_user, "1405/05/10", 5_000, 100_000)
    _post_inv(biz, Invoice.TYPE_SALES, customer, service, manager_user, "1405/05/12", 1_000, 2_000_000)

    fy = biz.fiscal_years.first()
    rep_amt = item_performance_report(fiscal_year=fy, sort_by="amount")
    assert rep_amt["top_selling"][0]["item_id"] == service.id
    assert rep_amt["top_selling"][1]["item_id"] == fast_item.id

    rep_qty = item_performance_report(fiscal_year=fy, sort_by="qty")
    assert rep_qty["top_selling"][0]["item_id"] == fast_item.id

    stagnant_ids = [s["item_id"] for s in rep_amt["stagnant_items"]]
    assert stagnant_item.id in stagnant_ids
    assert fast_item.id not in stagnant_ids

    _login(client, manager_user, biz)
    resp = client.get(reverse("reporting:item_performance"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "کالای پرفروش" in html
    assert "کالای راکد" in html


@pytest.mark.django_db
def test_yoy_comparison_without_and_with_previous_fy(client, manager_user, operator_user):
    from apps.commerce.models import Invoice
    from apps.commerce.services import create_party
    from apps.core.permissions import ROLE_OPERATOR
    from apps.core.types import jalali_to_gregorian
    from apps.ledger.services import create_fiscal_year
    from apps.reporting.yoy_comparison import yoy_comparison_report

    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    _add_member(biz, operator_user, ROLE_OPERATOR)
    fy_curr = biz.fiscal_years.first()  # 1405

    # Without a previous fiscal year -> simple message
    rep_empty = yoy_comparison_report(fiscal_year=fy_curr)
    assert rep_empty["has_previous"] is False

    _login(client, manager_user, biz)
    resp_empty = client.get(reverse("reporting:yoy_comparison"))
    assert resp_empty.status_code == 200
    assert "سال مالی قبلی" in resp_empty.content.decode("utf-8")

    # Add previous fiscal year 1404 and post transactions in both years
    create_fiscal_year(
        business=biz,
        name="۱۴۰۴",
        start_date=jalali_to_gregorian("1404/01/01"),
        end_date=jalali_to_gregorian("1404/12/29"),
        actor=manager_user,
    )
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ مقایسه", is_vendor=True, actor=manager_user)
    goods = _make_goods(biz, manager_user, "G-YOY", "کالای مقایسه")

    _post_inv(biz, Invoice.TYPE_PURCHASE, vendor, goods, manager_user, "1404/02/01", 10_000, 100_000)
    _post_inv(biz, Invoice.TYPE_SALES, customer, goods, manager_user, "1404/02/10", 2_000, 200_000)
    _post_inv(biz, Invoice.TYPE_PURCHASE, vendor, goods, manager_user, "1405/02/01", 5_000, 120_000)
    _post_inv(biz, Invoice.TYPE_SALES, customer, goods, manager_user, "1405/02/10", 3_000, 300_000)

    rep = yoy_comparison_report(fiscal_year=fy_curr)
    assert rep["has_previous"] is True
    ordibehesht = rep["rows"][1]  # month 2
    assert ordibehesht["month"] == 2
    assert ordibehesht["prev_purchase"] == 1_000_000
    assert ordibehesht["prev_sales"] == 400_000
    assert ordibehesht["prev_profit"] == 200_000
    assert ordibehesht["curr_purchase"] == 600_000
    assert ordibehesht["curr_sales"] == 900_000

    # Operator lacks view_profit_cost -> 403
    _login(client, operator_user, biz)
    assert client.get(reverse("reporting:yoy_comparison")).status_code == 403
