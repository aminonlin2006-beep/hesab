"""Phase 15: input-credit allocation (مادهٔ ۸ تبصره‌های ۲ و ۳).

Purely exempt seller: no deductible credit. Mixed: deductible share by
taxable sales ÷ total sales of the period. Purely taxable: full credit.
"""

import pytest
from django.urls import reverse

from apps.commerce.models import Invoice
from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.reporting.tax_labels import tax_label_report

pytestmark = pytest.mark.django_db
D = jalali_to_gregorian


@pytest.fixture
def credit_env(business, manager_user):
    business.vat_enabled = True
    business.save(update_fields=["vat_enabled"])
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
    # Stock both so sales never hit negative-stock policy.
    for item in (taxable, exempt):
        post_invoice(
            business=business, invoice_type=Invoice.TYPE_PURCHASE,
            effective_date=D("1405/01/05"), party=vendor,
            lines=[InvoiceLineInput(item=item, qty_milli=100_000, unit_price_rial=100_000)],
            actor=manager_user,
        )
    return {"fy": fy, "customer": customer, "vendor": vendor,
            "taxable": taxable, "exempt": exempt}


def _sell(business, env, actor, item, qty, price):
    return post_invoice(
        business=business, invoice_type=Invoice.TYPE_SALES, effective_date=D("1405/01/15"),
        party=env["customer"],
        lines=[InvoiceLineInput(item=item, qty_milli=qty, unit_price_rial=price)],
        actor=actor,
    )


def test_purely_exempt_seller_gets_no_deductible_credit(business, manager_user, credit_env):
    _sell(business, credit_env, manager_user, credit_env["exempt"], 5_000, 200_000)
    report = tax_label_report(fiscal_year=credit_env["fy"])
    # Purchase credit exists (taxable stock buy) but none is deductible.
    assert report["input_credit_rial"] == 1_000_000
    assert report["taxable_sales_share_bp"] == 0
    assert report["deductible_input_credit_rial"] == 0
    assert report["nondeductible_input_credit_rial"] == 1_000_000
    assert report["output_tax_rial"] == 0
    assert report["net_payable_rial"] == 0


def test_mixed_seller_deducts_taxable_share_only(business, manager_user, credit_env):
    _sell(business, credit_env, manager_user, credit_env["taxable"], 5_000, 200_000)
    _sell(business, credit_env, manager_user, credit_env["exempt"], 5_000, 200_000)
    report = tax_label_report(fiscal_year=credit_env["fy"])
    # Sales 1,000,000 taxable of 2,000,000 total -> half the credit.
    assert report["taxable_sales_share_bp"] == 5_000
    assert report["input_credit_rial"] == 1_000_000
    assert report["deductible_input_credit_rial"] == 500_000
    assert report["nondeductible_input_credit_rial"] == 500_000
    assert report["output_tax_rial"] == 100_000
    assert report["net_payable_rial"] == -400_000


def test_purely_taxable_seller_deducts_full_credit(business, manager_user, credit_env):
    _sell(business, credit_env, manager_user, credit_env["taxable"], 5_000, 200_000)
    report = tax_label_report(fiscal_year=credit_env["fy"])
    assert report["taxable_sales_share_bp"] == 10_000
    assert report["deductible_input_credit_rial"] == report["input_credit_rial"] == 1_000_000
    assert report["nondeductible_input_credit_rial"] == 0
    assert report["net_payable_rial"] == 100_000 - 1_000_000


def test_report_page_shows_allocation_method(business, manager_user, credit_env, client):
    _sell(business, credit_env, manager_user, credit_env["taxable"], 5_000, 200_000)
    _sell(business, credit_env, manager_user, credit_env["exempt"], 5_000, 200_000)
    client.force_login(manager_user)
    session = client.session
    session["active_business_id"] = business.id
    session.save()
    resp = client.get(reverse("reporting:tax_labels"))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "سهم قابل کسر اعتبار خرید" in body
    assert "اعتبار غیرقابل کسر" in body
    assert "تبصره‌های ۲ و ۳ مادهٔ ۸" in body
    assert "روش محاسباتی نسبت فروش مشمول به کل فروش دوره" in body
