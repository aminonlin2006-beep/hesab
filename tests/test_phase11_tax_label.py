"""Phase 11: VAT label, calculation, toggle, snapshot, returns, period report."""

import pytest
from django.urls import reverse

from apps.commerce.models import Invoice, VatParameter
from apps.commerce.services import (
    InvoiceLineInput,
    create_party,
    post_invoice,
    reverse_invoice,
)
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.reporting.tax_labels import tax_label_report

pytestmark = pytest.mark.django_db
D = jalali_to_gregorian


@pytest.fixture
def vat_env(business, manager_user):
    seed_default_coa(business, manager_user)
    fy = create_fiscal_year(
        business=business, actor=manager_user, name="۱۴۰۵",
        start_date=D("1405/01/01"), end_date=D("1405/12/29"),
    )
    ensure_default_warehouse(business)
    customer = create_party(business=business, name="مشتری", is_customer=True,
                            is_vendor=False, actor=manager_user)
    vendor = create_party(business=business, name="تأمین‌کننده", is_customer=False,
                          is_vendor=True, actor=manager_user)
    taxable = create_item(business=business, item_type=Item.TYPE_GOODS, code="TAX",
                          name="کالای مشمول", tax_label=Item.TAX_TAXABLE, actor=manager_user)
    exempt = create_item(business=business, item_type=Item.TYPE_GOODS, code="EXM",
                         name="کالای معاف", tax_label=Item.TAX_EXEMPT, actor=manager_user)
    unknown = create_item(business=business, item_type=Item.TYPE_GOODS, code="UNK",
                          name="کالای نامشخص", actor=manager_user)
    return {"fy": fy, "customer": customer, "vendor": vendor,
            "taxable": taxable, "exempt": exempt, "unknown": unknown}


def _buy(business, env, actor, item, qty, price, date="1405/01/10"):
    return post_invoice(
        business=business, invoice_type=Invoice.TYPE_PURCHASE, effective_date=D(date),
        party=env["vendor"],
        lines=[InvoiceLineInput(item=item, qty_milli=qty, unit_price_rial=price)],
        actor=actor,
    )


def _sell(business, env, actor, lines, date="1405/01/15"):
    return post_invoice(
        business=business, invoice_type=Invoice.TYPE_SALES, effective_date=D(date),
        party=env["customer"], lines=lines, actor=actor,
    )


def _je(inv):
    return {l.account.code: (l.debit, l.credit) for l in inv.journal_entry.lines.all()}


def test_default_label_unknown_and_switch_off_no_tax(business, manager_user, vat_env):
    assert vat_env["unknown"].tax_label == Item.TAX_UNKNOWN
    assert business.vat_enabled is False
    _buy(business, vat_env, manager_user, vat_env["taxable"], 10_000, 100_000)
    sale = _sell(business, vat_env, manager_user,
                 [InvoiceLineInput(item=vat_env["taxable"], qty_milli=5_000, unit_price_rial=200_000)])
    line = sale.lines.first()
    assert line.tax_label_snapshot == Item.TAX_TAXABLE
    assert (line.tax_rate_percent_snapshot, line.tax_amount_rial) == (0, 0)
    assert sale.tax_total_rial == 0
    assert sale.net_total_rial == 1_000_000
    assert "2104" not in _je(sale)


def test_switch_on_calculates_and_posts_vat_accounts(business, manager_user, vat_env):
    business.vat_enabled = True
    business.save(update_fields=["vat_enabled"])
    buy = _buy(business, vat_env, manager_user, vat_env["taxable"], 10_000, 100_000)
    assert buy.tax_total_rial == 100_000
    assert buy.net_total_rial == 1_100_000
    je = _je(buy)
    assert je["1108"] == (100_000, 0)   # input credit
    assert je["2101"] == (0, 1_100_000)  # payable incl. tax
    assert je["1106"] == (1_000_000, 0)  # stock stays tax-exclusive

    _buy(business, vat_env, manager_user, vat_env["exempt"], 10_000, 50_000)
    _buy(business, vat_env, manager_user, vat_env["unknown"], 10_000, 50_000)
    sale = _sell(business, vat_env, manager_user, [
        InvoiceLineInput(item=vat_env["taxable"], qty_milli=5_000, unit_price_rial=200_000),
        InvoiceLineInput(item=vat_env["exempt"], qty_milli=2_000, unit_price_rial=100_000),
        InvoiceLineInput(item=vat_env["unknown"], qty_milli=2_000, unit_price_rial=100_000),
    ])
    taxes = [ln.tax_amount_rial for ln in sale.lines.order_by("line_no")]
    assert taxes == [100_000, 0, 0]
    assert sale.tax_total_rial == 100_000
    assert sale.net_total_rial == 1_500_000
    je = _je(sale)
    assert je["2104"] == (0, 100_000)    # output tax
    assert je["1104"] == (1_500_000, 0)  # receivable incl. tax


def test_snapshot_survives_label_rate_and_switch_changes(business, manager_user, vat_env):
    business.vat_enabled = True
    business.save(update_fields=["vat_enabled"])
    _buy(business, vat_env, manager_user, vat_env["taxable"], 10_000, 100_000)
    sale = _sell(business, vat_env, manager_user,
                 [InvoiceLineInput(item=vat_env["taxable"], qty_milli=5_000, unit_price_rial=200_000)])
    # Change everything afterwards: label, rate, switch.
    item = vat_env["taxable"]
    item.tax_label = Item.TAX_EXEMPT
    item.save()
    VatParameter.objects.create(business=business, year=1405, rate_percent=20)
    business.vat_enabled = False
    business.save(update_fields=["vat_enabled"])

    line = sale.lines.first()
    line.refresh_from_db()
    assert (line.tax_label_snapshot, line.tax_rate_percent_snapshot, line.tax_amount_rial) == (
        Item.TAX_TAXABLE, 10, 100_000)
    report = tax_label_report(fiscal_year=vat_env["fy"])
    assert report["output_tax_rial"] == 100_000
    assert report["input_credit_rial"] == 100_000
    assert report["net_payable_rial"] == 0

    # New invoice while off: no tax even though rate parameter exists.
    sale2 = _sell(business, vat_env, manager_user,
                  [InvoiceLineInput(item=item, qty_milli=1_000, unit_price_rial=200_000)],
                  date="1405/01/20")
    assert sale2.tax_total_rial == 0


def test_returns_reverse_frozen_tax_even_after_switch_off(business, manager_user, vat_env):
    business.vat_enabled = True
    business.save(update_fields=["vat_enabled"])
    buy = _buy(business, vat_env, manager_user, vat_env["taxable"], 10_000, 100_000)
    sale = _sell(business, vat_env, manager_user,
                 [InvoiceLineInput(item=vat_env["taxable"], qty_milli=5_000, unit_price_rial=200_000)])
    business.vat_enabled = False
    business.save(update_fields=["vat_enabled"])

    sret = post_invoice(
        business=business, invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=D("1405/01/16"), party=vat_env["customer"],
        reference_invoice=sale,
        lines=[InvoiceLineInput(reference_line=sale.lines.first(), qty_milli=2_000)],
        actor=manager_user,
    )
    assert sret.tax_total_rial == 40_000
    assert sret.net_total_rial == 440_000
    je = _je(sret)
    assert je["2104"] == (40_000, 0)
    assert je["4103"] == (400_000, 0)
    assert je["1104"] == (0, 440_000)

    pret = post_invoice(
        business=business, invoice_type=Invoice.TYPE_PURCHASE_RETURN,
        effective_date=D("1405/01/17"), party=vat_env["vendor"],
        reference_invoice=buy,
        lines=[InvoiceLineInput(reference_line=buy.lines.first(), qty_milli=3_000)],
        actor=manager_user,
    )
    assert pret.tax_total_rial == 30_000
    je = _je(pret)
    assert je["1108"] == (0, 30_000)
    assert je["2101"] == (330_000, 0)

    report = tax_label_report(fiscal_year=vat_env["fy"])
    assert report["output_tax_rial"] == 60_000
    assert report["input_credit_rial"] == 70_000
    assert report["net_payable_rial"] == -10_000


def test_report_split_and_unknown_warning(business, manager_user, vat_env):
    business.vat_enabled = True
    business.save(update_fields=["vat_enabled"])
    for key in ("taxable", "exempt", "unknown"):
        _buy(business, vat_env, manager_user, vat_env[key], 10_000, 100_000)
    _sell(business, vat_env, manager_user, [
        InvoiceLineInput(item=vat_env["taxable"], qty_milli=5_000, unit_price_rial=200_000),
        InvoiceLineInput(item=vat_env["exempt"], qty_milli=5_000, unit_price_rial=100_000),
        InvoiceLineInput(item=vat_env["unknown"], qty_milli=5_000, unit_price_rial=100_000),
    ])
    report = tax_label_report(fiscal_year=vat_env["fy"])
    sales = {r["label"]: r for r in report["sales_rows"]}
    assert sales[Item.TAX_TAXABLE]["net_rial"] == 1_000_000
    assert sales[Item.TAX_EXEMPT]["net_rial"] == 500_000
    assert sales[Item.TAX_UNKNOWN]["net_rial"] == 500_000
    assert report["sales_total_rial"] == 2_000_000
    assert report["output_tax_rial"] == 100_000
    assert report["input_credit_rial"] == 100_000
    assert [r["code"] for r in report["unknown_items"]] == ["UNK"]
    assert [r["code"] for r in report["unknown_active_items"]] == ["UNK"]


def test_reverse_taxed_invoice_and_pages(business, manager_user, vat_env, client):
    business.vat_enabled = True
    business.save(update_fields=["vat_enabled"])
    _buy(business, vat_env, manager_user, vat_env["taxable"], 10_000, 100_000)
    sale = _sell(business, vat_env, manager_user,
                 [InvoiceLineInput(item=vat_env["taxable"], qty_milli=5_000, unit_price_rial=200_000)])
    reverse_invoice(invoice=sale, effective_date=D("1405/01/18"),
                    reason="اشتباه", actor=manager_user)
    report = tax_label_report(fiscal_year=vat_env["fy"])
    assert report["output_tax_rial"] == 0

    client.force_login(manager_user)
    session = client.session
    session["active_business_id"] = business.id
    session.save()
    for url in (reverse("reporting:tax_labels"), reverse("inventory:item_list"),
                reverse("commerce:invoice_detail", args=[sale.id])):
        resp = client.get(url)
        assert resp.status_code == 200, url
    assert "مالیات بر ارزش افزوده" in client.get(reverse("reporting:tax_labels")).content.decode()
    # Toggle off through settings; history stays readable.
    resp = client.post(reverse("core:settings_mode"), {"vat_enabled": ""})
    assert resp.status_code == 302
    business.refresh_from_db()
    assert business.vat_enabled is False
    assert client.get(reverse("reporting:tax_labels")).status_code == 200
