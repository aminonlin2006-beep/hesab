"""UI redesign phase 2 — print (audit §4, §5.3 step 2).

A5 for receipt/payment (portrait) and cheque (landscape) print views;
«چاپ پیش‌نمایش» on the 12 entry forms (4 form templates) rendering the
filled form as a pre-invoice/pre-document without saving anything;
print standard (§4.3): 12mm margins, uniform header, «تهیه‌شده در» +
«صفحهٔ X از Y» footer, chrome hidden on paper; kardex print date
range (deferred R3-9, folded into this phase's kardex print work).
"""

from __future__ import annotations

import pytest
from django.contrib.staticfiles import finders
from django.urls import reverse

from tests.test_phase5b_forms import (
    _cash_env,
    _invoice_env,
    _post_cash,
    _post_invoice,
)
from tests.test_ui1_ci_fixes import _login


def _read_print_css() -> str:
    path = finders.find("css/print.css")
    assert path is not None, "print.css is not served by staticfiles"
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _posted_cash_sale(client, manager_user, env=None):
    """A posted cash sale: returns (biz, customer, service, cash, tx)."""
    from apps.treasury.models import CashTransaction

    biz, customer, service, cash, _bank = env or _cash_env(manager_user)
    _login(client, manager_user, biz)
    _post_cash(client, customer, service, mode="cash", account=cash, action="review")
    resp = _post_cash(client, customer, service, mode="cash", account=cash, action="post")
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    return biz, customer, service, cash, CashTransaction.objects.get(business=biz)


def _posted_cheque(client, manager_user, env=None):
    """A posted received cheque: returns (biz, customer, cheque)."""
    from apps.treasury.models import Cheque

    biz, customer, _service, _cash, _bank = env or _cash_env(manager_user)
    _login(client, manager_user, biz)
    data = {
        "kind": "received",
        "party_id": str(customer.id),
        "amount": "۱۰۰٬۰۰۰",
        "serial": "۵۵۵",
        "due_date_jalali": "1405/09/13",
        "effective_date_jalali": "1405/09/12",
        "bank_name": "ملت",
        "idempotency_key": "chq-print-1",
    }
    client.post(reverse("treasury:cheque_create"), {**data, "action": "review"})
    resp = client.post(reverse("treasury:cheque_create"), {**data, "action": "post"})
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    return biz, customer, Cheque.objects.get(business=biz)


def _cheque_preview_data(customer):
    return {
        "kind": "received",
        "party_id": str(customer.id),
        "amount": "۱۰۰٬۰۰۰",
        "serial": "۵۵۵",
        "due_date_jalali": "1405/09/13",
        "effective_date_jalali": "1405/09/12",
        "bank_name": "ملت",
        "idempotency_key": "chq-preview-1",
    }


def _tx_preview_data(customer, cash):
    return {
        "tx_type": "receipt",
        "effective_date_jalali": "1405/09/12",
        "amount": "۱۰۰٬۰۰۰",
        "fee": "",
        "method": "cash",
        "financial_account_id": str(cash.id),
        "party_id": str(customer.id),
        "description": "دریافت آزمایشی",
        "idempotency_key": "tx-preview-1",
        "action": "preview_print",
    }


# ------------------------------------------------------------------ A5 sizes

@pytest.mark.django_db
def test_tx_print_is_a5_portrait(client, manager_user):
    _biz, _customer, _service, _cash, tx = _posted_cash_sale(client, manager_user)
    html = client.get(reverse("treasury:tx_print", args=[tx.id])).content.decode("utf-8")
    assert "@page { size: A5;" in html
    assert "تهیه‌شده در" in html


@pytest.mark.django_db
def test_cheque_print_is_a5_landscape(client, manager_user):
    _biz, _customer, ch = _posted_cheque(client, manager_user)
    html = client.get(reverse("treasury:cheque_print", args=[ch.id])).content.decode("utf-8")
    assert "@page { size: A5 landscape;" in html
    assert "تهیه‌شده در" in html


@pytest.mark.django_db
def test_invoice_and_kardex_print_stay_a4(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    resp = _post_invoice(
        client, customer, [items[0]], date="1405/09/12", prices=["۱۰۰۰"], qtys=["10"],
        action="post", invoice_type="purchase",
    )
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    from apps.commerce.models import Invoice

    inv = Invoice.objects.get(business=biz)
    html = client.get(reverse("commerce:invoice_print", args=[inv.id])).content.decode("utf-8")
    assert "@page { size: A4;" in html
    assert "تهیه‌شده در" in html
    html = client.get(reverse("inventory:kardex_print", args=[items[0].id])).content.decode("utf-8")
    assert "@page { size: A4;" in html
    assert "بازهٔ تاریخ" not in html  # no range filtered: no range line


# ------------------------------------------------------------------ kardex date range (R3-9)

@pytest.mark.django_db
def test_kardex_print_shows_filtered_date_range(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    resp = _post_invoice(
        client, customer, [items[0]], date="1405/09/12", prices=["۱۰۰۰"], qtys=["10"],
        action="post", invoice_type="purchase",
    )
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    url = reverse("inventory:kardex_print", args=[items[0].id])
    html = client.get(f"{url}?date_from=1405/09/01&date_to=1405/09/30").content.decode("utf-8")
    assert "بازهٔ تاریخ" in html
    assert "۱۴۰۵/۰۹/۰۱" in html
    assert "۱۴۰۵/۰۹/۳۰" in html


# ------------------------------------------------------------------ print standard (§4.3)

def test_print_css_page_rule_and_footer():
    css = _read_print_css()
    assert "@page" in css
    assert "size: A4" in css
    assert "margin: 12mm" in css
    assert "counter(page, persian)" in css
    assert "counter(pages, persian)" in css
    assert "table-header-group" in css
    assert "break-inside: avoid" in css


@pytest.mark.django_db
def test_print_button_stamps_generated_at(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("core:dashboard")).content.decode("utf-8")
    assert "تهیه‌شده در" in html
    assert "print:hidden" in html


def test_chrome_hidden_on_paper_in_templates():
    import pathlib

    repo = pathlib.Path(finders.find("css/print.css")).parent.parent.parent
    base = (repo / "templates" / "base.html").read_text(encoding="utf-8")
    assert '<div class="space-y-2 mb-4 print:hidden">' in base
    dashboard = (repo / "templates" / "core" / "dashboard.html").read_text(encoding="utf-8")
    assert '<div class="space-y-2 print:hidden" data-hesabb-alerts-section>' in dashboard
    filters = (repo / "templates" / "components" / "list_filters.html").read_text(encoding="utf-8")
    assert "print:hidden" in filters.split("<form")[1].split(">")[0]


# ------------------------------------------------------------------ preview: invoice

@pytest.mark.django_db
def test_invoice_preview_print_renders_filled_form_without_saving(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    assert Invoice.objects.filter(business=biz).count() == 0
    resp = _post_invoice(
        client, customer, items[:1], date="1405/09/12", prices=["۱۰۰۰"], qtys=["2"],
        action="preview_print",
    )
    assert resp.status_code == 200, resp.content.decode("utf-8")[:1500]
    html = resp.content.decode("utf-8")
    assert "پیش‌فاکتور فاکتور فروش" in html
    assert "کالای فرم 1" in html
    assert customer.name in html
    assert "۲٬۰۰۰" in html  # 2 × 1000 toman, Persian digits
    assert "این سند پیش‌فاکتور است و هنوز ثبت نشده است" in html
    assert "بازگشت به فرم" in html
    assert "@page { size: A4;" in html
    assert Invoice.objects.filter(business=biz).count() == 0


@pytest.mark.django_db
def test_invoice_preview_print_never_prints_blank_form(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    resp = client.post(
        reverse("commerce:invoice_create"),
        {
            "invoice_type": "sales",
            "effective_date_jalali": "1405/09/12",
            "party_id": "",
            "line_item": [str(items[0].id)],
            "line_expense_account": [""],
            "line_qty": ["1"],
            "line_price": ["۱۰۰۰"],
            "line_discount": [""],
            "line_description": [""],
            "action": "preview_print",
        },
    )
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "پیش‌فاکتور فاکتور فروش" not in html  # the form re-rendered, with an error
    assert "شخص را انتخاب کنید" in html
    assert Invoice.objects.filter(business=biz).count() == 0


@pytest.mark.django_db
def test_invoice_preview_back_to_form_keeps_values(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    data = {
        "invoice_type": "sales",
        "effective_date_jalali": "1405/09/12",
        "party_id": str(customer.id),
        "invoice_discount": "",
        "direct_cost": "",
        "description": "",
        "line_item": [str(items[0].id)],
        "line_expense_account": [""],
        "line_qty": ["2"],
        "line_price": ["۱۰۰۰"],
        "line_discount": [""],
        "line_description": [""],
    }
    resp = client.post(reverse("commerce:invoice_create"), {**data, "action": "preview_print"})
    assert resp.status_code == 200
    assert "بازگشت به فرم" in resp.content.decode("utf-8")
    resp = client.post(reverse("commerce:invoice_create"), {**data, "action": "edit"})
    assert resp.status_code == 200
    assert "چاپ پیش‌نمایش" in resp.content.decode("utf-8")
    assert Invoice.objects.filter(business=biz).count() == 0


# ------------------------------------------------------------------ preview: receipt/payment

@pytest.mark.django_db
def test_tx_preview_print_renders_filled_form_without_saving(client, manager_user):
    from apps.treasury.models import CashTransaction

    biz, customer, _service, cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    assert CashTransaction.objects.filter(business=biz).count() == 0
    resp = client.post(reverse("treasury:tx_create"), _tx_preview_data(customer, cash))
    assert resp.status_code == 200, resp.content.decode("utf-8")[:1500]
    html = resp.content.decode("utf-8")
    assert "پیش‌نمایش دریافت" in html
    assert customer.name in html
    assert "۱۰۰٬۰۰۰" in html
    assert "دریافت آزمایشی" in html
    assert "این سند پیش‌نمایش است و هنوز ثبت نشده است" in html
    assert "@page { size: A5;" in html
    assert CashTransaction.objects.filter(business=biz).count() == 0


@pytest.mark.django_db
def test_tx_preview_print_never_prints_blank_form(client, manager_user):
    from apps.treasury.models import CashTransaction

    biz, customer, _service, cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    data = _tx_preview_data(customer, cash)
    data["amount"] = ""
    data["party_id"] = ""
    resp = client.post(reverse("treasury:tx_create"), data)
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "پیش‌نمایش دریافت" not in html
    assert "مبلغ را وارد کنید" in html
    assert CashTransaction.objects.filter(business=biz).count() == 0


# ------------------------------------------------------------------ preview: cheque

@pytest.mark.django_db
def test_cheque_preview_print_renders_filled_form_without_saving(client, manager_user):
    from apps.treasury.models import Cheque

    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    assert Cheque.objects.filter(business=biz).count() == 0
    resp = client.post(
        reverse("treasury:cheque_create"),
        {**_cheque_preview_data(customer), "action": "preview_print"},
    )
    assert resp.status_code == 200, resp.content.decode("utf-8")[:1500]
    html = resp.content.decode("utf-8")
    assert "پیش‌نمایش چک دریافتی" in html
    assert customer.name in html
    assert "۵۵۵" in html
    assert "ملت" in html
    assert "@page { size: A5 landscape;" in html
    assert Cheque.objects.filter(business=biz).count() == 0


@pytest.mark.django_db
def test_cheque_preview_print_never_prints_blank_form(client, manager_user):
    from apps.treasury.models import Cheque

    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    data = _cheque_preview_data(customer)
    data["amount"] = ""
    resp = client.post(reverse("treasury:cheque_create"), {**data, "action": "preview_print"})
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "پیش‌نمایش چک دریافتی" not in html
    assert "مبلغ چک را بنویسید" in html
    assert Cheque.objects.filter(business=biz).count() == 0


# ------------------------------------------------------------------ preview: combined (multi-pay)

@pytest.mark.django_db
def test_multi_pay_preview_prints_review_and_saves_nothing(client, manager_user):
    from apps.treasury.models import CashTransaction, Cheque

    biz, customer, _service, cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    data = {
        "direction": "in",
        "party_id": str(customer.id),
        "effective_date_jalali": "1405/09/12",
        "description": "",
        "row_method": ["cash"],
        "row_fa": [str(cash.id)],
        "row_amount": ["۵۰٬۰۰۰"],
        "row_serial": [""],
        "row_sayad": [""],
        "row_bank": [""],
        "row_due": [""],
        "action": "review",
    }
    resp = client.post(reverse("treasury:multi_pay") + "?print=1", data)
    assert resp.status_code == 200, resp.content.decode("utf-8")[:1500]
    html = resp.content.decode("utf-8")
    assert "data-hesabb-auto-print" in html  # the review page opens the print dialog
    assert "@page { size: A5;" in html
    assert customer.name in html
    assert "۵۰٬۰۰۰" in html
    assert CashTransaction.objects.filter(business=biz).count() == 0
    assert Cheque.objects.filter(business=biz).count() == 0


@pytest.mark.django_db
def test_multi_pay_review_without_print_flag_does_not_auto_print(client, manager_user):
    biz, customer, _service, cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    data = {
        "direction": "in",
        "party_id": str(customer.id),
        "effective_date_jalali": "1405/09/12",
        "description": "",
        "row_method": ["cash"],
        "row_fa": [str(cash.id)],
        "row_amount": ["۵۰٬۰۰۰"],
        "row_serial": [""],
        "row_sayad": [""],
        "row_bank": [""],
        "row_due": [""],
        "action": "review",
    }
    resp = client.post(reverse("treasury:multi_pay"), data)
    assert resp.status_code == 200
    assert "data-hesabb-auto-print" not in resp.content.decode("utf-8")


# ------------------------------------------------------------------ preview buttons on the forms

@pytest.mark.django_db
def test_preview_button_present_on_all_entry_forms(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    forms = [
        reverse("commerce:invoice_create") + "?type=sales",
        reverse("commerce:invoice_create") + "?type=purchase",
        reverse("commerce:invoice_create") + "?type=sales&mode=cash",
        reverse("treasury:tx_create") + "?tx_type=receipt",
        reverse("treasury:tx_create") + "?tx_type=payment",
        reverse("treasury:tx_create") + "?tx_type=transfer",
        reverse("treasury:tx_create") + "?tx_type=expense_cash",
        reverse("treasury:tx_create") + "?tx_type=owner_draw",
        reverse("treasury:multi_pay") + "?direction=in",
        reverse("treasury:multi_pay") + "?direction=out",
        reverse("treasury:cheque_create") + "?kind=received",
        reverse("treasury:cheque_create") + "?kind=issued",
    ]
    for url in forms:
        resp = client.get(url)
        assert resp.status_code == 200, url
        assert "چاپ پیش‌نمایش" in resp.content.decode("utf-8"), url


@pytest.mark.django_db
def test_review_action_bars_do_not_print(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    resp = _post_invoice(
        client, customer, items[:1], date="1405/09/12", prices=["۱۰۰۰"], qtys=["1"],
        action="review",
    )
    assert resp.status_code == 200
    assert "grid-cols-2 gap-2.5 print:hidden" in resp.content.decode("utf-8")


@pytest.mark.django_db
def test_wide_print_tables_scroll_on_narrow_screens(client, manager_user):
    """Probe finding: the kardex/turnover/statement print tables overflowed
    a 390px viewport (237/107/76px). The tables sit in an overflow-x-auto
    wrapper, which print.css already turns back to visible on paper."""
    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    resp = _post_invoice(
        client, customer, [items[0]], date="1405/09/12", prices=["۱۰۰۰"], qtys=["10"],
        action="post", invoice_type="purchase",
    )
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    from apps.treasury.models import FinancialAccount
    from apps.treasury.services import create_financial_account

    cash = create_financial_account(
        business=biz, account_type=FinancialAccount.TYPE_CASH, name="صندوق", actor=manager_user
    )
    for url in (
        reverse("inventory:kardex_print", args=[items[0].id]),
        reverse("treasury:account_turnover_print", args=[cash.id]),
        reverse("reporting:party_statement_print", args=[customer.id]),
    ):
        html = client.get(url).content.decode("utf-8")
        assert '<div class="overflow-x-auto">' in html, url


@pytest.mark.django_db
def test_petty_cash_print_shows_selected_range(client, manager_user):
    """CodeRabbit review 3 on PR #5, Major: the petty-cash filter form is
    print:hidden, so the printed report carried no date range at all — the
    figures could not be tied to a period. The range now renders in a
    print-only line outside the form."""
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(
        reverse("treasury:petty_cash") + "?date_from=1405/09/01&date_to=1405/09/12"
    ).content.decode("utf-8")
    assert "بازهٔ گزارش: از ۱۴۰۵/۰۹/۰۱ تا ۱۴۰۵/۰۹/۱۲" in html
    # The line is print-only (hidden on screen) and outside the hidden form.
    assert '<p class="print-only text-[13px] text-ink-soft">بازهٔ گزارش:' in html
