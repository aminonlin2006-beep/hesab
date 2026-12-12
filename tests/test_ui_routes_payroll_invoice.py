"""UI-route tests: payroll list registration/finalising and sales invoice form.

Written by Papi against base c13b403 (Drive next archive
hesab-base-c13b403.tar.gz). These cover the two form POST paths end to end
through the Django test client, which the service-level payroll tests and
the existing invoice-form tests do not cover together:

1. POST payroll:run_list builds the monthly payroll run (draft) and
   redirects to its detail page.
2. POST payroll:run_detail with action=post finalises that run and creates
   a balanced journal entry.
3. POST commerce:invoice_create with action=post creates a posted sales
   invoice from the form, with line, totals and journal entry.
"""

import datetime

import pytest
from django.urls import reverse

from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.payroll.models import Employee, PayrollRun
from tests.test_phase5b_forms import _cash_env
from tests.test_section12b import _form

pytestmark = pytest.mark.django_db


@pytest.fixture
def payroll_business(business, manager_user):
    seed_default_coa(business)
    create_fiscal_year(
        business=business, actor=manager_user, name="۱۴۰۵",
        start_date=datetime.date(2026, 3, 21), end_date=datetime.date(2027, 3, 20),
    )
    return business


def _login(client, user, business):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = business.pk
    session.save()


def test_payroll_list_created_and_finalised_via_ui(client, payroll_business, manager_user):
    Employee.objects.create(
        business=payroll_business, first_name="علی", last_name="کارگر",
    )
    _login(client, manager_user, payroll_business)

    # 1. Register the monthly payroll list from the run-list form.
    response = client.post(reverse("payroll:run_list"), {
        "year": "1405",
        "month": "9",
        "days_in_month": "30",
        "effective_date": "1405/09/30",
    })
    run = PayrollRun.objects.get(business=payroll_business, year=1405, month=9)
    assert response.status_code == 302
    assert response["Location"] == reverse("payroll:run_detail", args=[run.pk])
    assert run.status == PayrollRun.STATUS_DRAFT
    assert run.payslips.count() == 1
    slip = run.payslips.get()
    # Minimum-wage insured employee, 30/30 days (see test_payroll_core).
    assert slip.gross_rial == 218_255_500
    assert slip.net_rial == 218_255_500 - 15_277_885

    # The detail page renders the draft before finalising.
    detail = client.get(reverse("payroll:run_detail", args=[run.pk]))
    assert detail.status_code == 200

    # 2. Finalise (ثبت قطعی) from the detail form.
    response = client.post(
        reverse("payroll:run_detail", args=[run.pk]), {"action": "post"},
    )
    assert response.status_code == 302
    assert response["Location"] == reverse("payroll:run_detail", args=[run.pk])
    run.refresh_from_db()
    assert run.status == PayrollRun.STATUS_POSTED
    assert run.journal_entry_id is not None
    lines = list(run.journal_entry.lines.all())
    assert lines
    assert sum(line.debit for line in lines) == sum(line.credit for line in lines)


def test_sales_invoice_created_from_form_via_ui(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    # The sales form itself opens.
    form_page = client.get(reverse("commerce:invoice_create"), {"type": "sales"})
    assert form_page.status_code == 200

    # Register a sales invoice from the form (2 x 50,000 tomans = 1,000,000 rials).
    response = client.post(
        reverse("commerce:invoice_create"),
        _form(customer, [(service, "2", "۵۰٬۰۰۰", "")], action="post"),
    )
    invoice = Invoice.objects.get(business=biz, invoice_type="sales")
    assert response.status_code == 302
    assert invoice.status == Invoice.STATUS_POSTED
    assert invoice.party_id == customer.id
    assert invoice.lines.count() == 1
    assert invoice.gross_total_rial == 1_000_000
    assert invoice.net_total_rial == 1_000_000 + invoice.tax_total_rial
    assert invoice.journal_entry_id is not None
    lines = list(invoice.journal_entry.lines.all())
    assert lines
    assert sum(line.debit for line in lines) == sum(line.credit for line in lines)
