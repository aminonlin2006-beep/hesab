"""Review 2026-12-13: regression tests for the UI/keyboard fixes of that review."""

from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _invoice_env, _preview
from tests.test_phase8_production import prod_env  # noqa: F401  (fixture)
from tests.test_phase10_payroll_complete import payroll_business  # noqa: F401  (fixture)


@pytest.mark.django_db
def test_party_list_shows_no_customer_vendor_role(client, manager_user):
    from apps.commerce.services import create_party

    biz, customer, _items = _invoice_env(manager_user)
    create_party(business=biz, name="شخص دوطرفه", is_customer=True, is_vendor=True, phone="09120000000", actor=manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:party_list")).content.decode()
    assert "شخص دوطرفه" in html
    assert "مشتری و تأمین‌کننده" not in html
    assert "تأمین‌کننده ·" not in html


@pytest.mark.django_db
def test_receipt_and_payment_titles_have_no_role(client, manager_user):
    from apps.treasury.models import CashTransaction

    labels = dict(CashTransaction.TX_TYPE_CHOICES) if hasattr(CashTransaction, "TX_TYPE_CHOICES") else dict(
        CashTransaction._meta.get_field("tx_type").choices
    )
    assert labels["receipt"] == "دریافت"
    assert labels["payment"] == "پرداخت"


@pytest.mark.django_db
def test_cash_sale_title_and_single_cash_box_preselected(client, manager_user):
    from apps.treasury.models import FinancialAccount
    from apps.treasury.services import create_financial_account

    biz, _customer, _items = _invoice_env(manager_user)
    FinancialAccount.objects.filter(business=biz, account_type=FinancialAccount.TYPE_CASH).update(is_active=False)
    cash = create_financial_account(business=biz, account_type=FinancialAccount.TYPE_CASH, name="تنها صندوق", actor=manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_create"), {"type": "sales", "mode": "cash"}).content.decode()
    assert "<title>فروش نقدی" in html
    assert f"cashOnly: '{cash.id}'" in html


@pytest.mark.django_db
def test_live_preview_reports_missing_stock_before_review(client, manager_user):
    _biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    data = _preview(client, customer, items[:1], prices=["۱۰٬۰۰۰"], qtys=["5"]).json()
    assert any("کافی نیست" in e for e in data["errors"]), data


@pytest.mark.django_db
def test_manager_sees_todays_work_and_work_section_after_people(manager_user):
    from apps.core.models import BusinessMembership
    from apps.core.navigation import assembled_sections, build_navigation_context

    biz = BusinessMembership.objects.get(user=manager_user).business
    biz.work_management_enabled = True
    biz.save(update_fields=["work_management_enabled"])
    ids = [s["id"] for s in assembled_sections(biz)]
    assert ids.index("work_management") == ids.index("people") + 1
    nav = build_navigation_context({"manage_settings", "view_reports"}, business=biz)
    work = next(s for s in nav["nav_sections"] if s["id"] == "work_management")
    assert any(i["label"] == "کارهای امروز" for i in work["items"])


@pytest.mark.django_db
def test_module_sections_have_their_own_icons(manager_user):
    from apps.core.models import BusinessMembership
    from apps.core.navigation import assembled_sections

    biz = BusinessMembership.objects.get(user=manager_user).business
    for field in ("payroll_enabled", "production_enabled", "work_management_enabled", "ai_assistant_enabled"):
        setattr(biz, field, True)
    biz.save()
    icons = {s["id"]: s["icon"] for s in assembled_sections(biz)}
    assert icons["payroll"] == "wallet"
    assert icons["production"] == "factory"
    assert icons["work_management"] == "clipboard"
    assert icons["ai_assistant"] == "sparkle"


@pytest.mark.django_db
def test_invoice_form_keyboard_hooks_present(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_create"), {"type": "sales"}).content.decode()
    assert 'enterParty($event)' in html and 'enterItem(row, $event)' in html
    assert '@keydown.enter="blockEnter"' in html
    assert 'submitReview()' in html
    assert 'tabindex="-1" @click="step(row, -1)"' in html


@pytest.mark.django_db
def test_journal_form_enter_defaults_to_review(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("ledger:entry_create")).content.decode()
    form_start = html.index('hesabbJournalForm()')
    first_submit = html.index('type="submit"', form_start)
    assert 'value="review"' in html[first_submit:first_submit + 80]


@pytest.mark.django_db
def test_desktop_tiles_show_four_options_and_a_more_button(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("core:dashboard")).content.decode()
    start = html.index('id="section-sales"')
    tile = html[start:html.index('id="section-', start + 10)]
    assert tile.count('x-show="all"') >= 1
    assert "همه (" in tile


# --------------------------------------------------------------------------- Muse review, critical findings


@pytest.mark.django_db
def test_production_wip_uses_1110_so_cheques_keep_1109(business, manager_user, prod_env):  # noqa: F811
    from apps.ledger.models import Account
    from apps.production.services import post_order
    from apps.treasury.cheques import ensure_cheque_accounts
    from tests.test_phase8_production import _order

    post_order(order=_order(business, prod_env), actor=manager_user)
    assert Account.objects.filter(business=business, code="1110", name="کالای در جریان ساخت").exists()
    ensure_cheque_accounts(business)  # used to raise «حساب ۱۱۰۹ پیش‌تر برای کار دیگری ساخته شده است»
    acc = Account.objects.get(business=business, code="1109")
    assert acc.control_dimension_type == Account.DIM_PARTY


@pytest.mark.django_db
def test_wip_migration_renumbers_production_made_1109(business, manager_user):
    import importlib

    from django.apps import apps as global_apps

    from apps.ledger.models import Account
    from apps.ledger.services import create_subsidiary_account, seed_default_coa

    seed_default_coa(business, manager_user)
    create_subsidiary_account(business=business, parent_code="11", code="1109", name="کالای در جریان ساخت",
                              normal_balance=Account.BALANCE_DEBIT, actor=manager_user)
    mig = importlib.import_module("apps.production.migrations.0003_wip_account_1110")
    mig.forwards(global_apps, None)
    assert Account.objects.get(business=business, name="کالای در جریان ساخت").code == "1110"
    assert not Account.objects.filter(business=business, code="1109").exists()


@pytest.mark.django_db
def test_cash_sale_same_key_different_lines_is_rejected(manager_user):
    from django.core.exceptions import ValidationError

    from apps.commerce.models import Invoice
    from apps.commerce.services import InvoiceLineInput
    from apps.inventory.models import Item
    from apps.inventory.services import create_item
    from apps.treasury.services import post_cash_sale_invoice
    from tests.test_phase5b_forms import _cash_env

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    other = create_item(business=biz, item_type=Item.TYPE_SERVICE, code="SRV-2", name="خدمت دیگر", actor=manager_user)
    from apps.core.types import jalali_to_gregorian
    day = jalali_to_gregorian("1405/09/12")
    kw = dict(business=biz, effective_date=day, party=customer, financial_account=cash,
              actor=manager_user, idempotency_key="same-key-1")
    post_cash_sale_invoice(lines=[InvoiceLineInput(item=service, qty_milli=1000, unit_price_rial=100_000)], **kw)
    # Exactly the same request again = the same invoice (idempotent)...
    post_cash_sale_invoice(lines=[InvoiceLineInput(item=service, qty_milli=1000, unit_price_rial=100_000)], **kw)
    assert Invoice.objects.filter(business=biz, invoice_type="sales", status="posted").count() == 1
    # ...but the same key with other goods/prices must be refused, not silently mapped.
    with pytest.raises(ValidationError):
        post_cash_sale_invoice(lines=[InvoiceLineInput(item=other, qty_milli=1000, unit_price_rial=200_000)], **kw)


@pytest.mark.django_db
def test_payroll_payment_obeys_negative_balance_policy(payroll_business, manager_user):  # noqa: F811
    import datetime

    from django.core.exceptions import ValidationError

    from apps.payroll.services import pay_run_obligation, run_remaining
    from apps.treasury.models import FinancialAccount
    from tests.test_phase10_payroll_complete import _posted_monthly

    run = _posted_monthly(payroll_business, manager_user)
    assert run_remaining(run, "net") > 0
    blocked = FinancialAccount.objects.create(business=payroll_business, account_type=FinancialAccount.TYPE_BANK,
                                              name="بانک خالی", negative_balance_policy=FinancialAccount.NEG_BLOCK)
    with pytest.raises(ValidationError):
        pay_run_obligation(run=run, actor=manager_user, kind="net", financial_account=blocked,
                           effective_date=datetime.date(2026, 12, 22))
    warn = FinancialAccount.objects.create(business=payroll_business, account_type=FinancialAccount.TYPE_BANK,
                                           name="بانک با هشدار",
                                           negative_balance_policy=FinancialAccount.NEG_ALLOW_WITH_WARNING)
    with pytest.raises(ValidationError):
        pay_run_obligation(run=run, actor=manager_user, kind="net", financial_account=warn,
                           effective_date=datetime.date(2026, 12, 22))
    pay_run_obligation(run=run, actor=manager_user, kind="net", financial_account=warn,
                       effective_date=datetime.date(2026, 12, 22), confirm_warnings=True)
    assert run_remaining(run, "net") == 0


# --------------------------------------------------------------------------- reviews of Muse + Gemini (batch 4)


@pytest.mark.django_db
def test_audit_log_needs_manage_users(client, operator_user, accountant_user, manager_user):
    for user, code in ((operator_user, 403), (accountant_user, 403), (manager_user, 200)):
        client.force_login(user)
        assert client.get(reverse("core:audit_list")).status_code == code, user.username


@pytest.mark.django_db
def test_assistant_pages_need_post_document(client, viewer_user, manager_user):
    from apps.core.models import BusinessMembership

    biz = BusinessMembership.objects.get(user=manager_user).business
    biz.ai_assistant_enabled = True
    biz.save(update_fields=["ai_assistant_enabled"])
    client.force_login(viewer_user)
    assert client.get(reverse("assistant:draft_list")).status_code == 403


def test_loose_milli_rounds_and_reads_persian_digits():
    from apps.core.types import loose_milli

    assert loose_milli("0.29") == 290
    assert loose_milli("۲٫۵") == 2500
    assert loose_milli(1.005) == 1005
    assert loose_milli("") == 0 and loose_milli(None) == 0
    with pytest.raises(ValueError):
        loose_milli("abc")


def test_eid_excess_is_taxed_once_from_the_ten_percent_band():
    from apps.payroll.models import DEFAULT_TAX_BRACKETS
    from apps.payroll.services import eid_excess_tax

    # Eid 498,766,500 (90-day cap) minus the 400,000,000 exemption = 98,766,500 taxed at 10%.
    assert eid_excess_tax(98_766_500, DEFAULT_TAX_BRACKETS) == 9_876_650
    assert eid_excess_tax(0, DEFAULT_TAX_BRACKETS) == 0
    # 450M above the exemption: 400M at 10% + 50M at 15%.
    assert eid_excess_tax(450_000_000, DEFAULT_TAX_BRACKETS) == 40_000_000 + 7_500_000


@pytest.mark.django_db
def test_vat_rate_is_only_defaulted_for_1405(business):
    import datetime

    from django.core.exceptions import ValidationError

    from apps.commerce.services import vat_rate_percent

    assert vat_rate_percent(business, datetime.date(2026, 12, 13)) == 10  # 1405
    with pytest.raises(ValidationError):
        vat_rate_percent(business, datetime.date(2027, 6, 1))  # 1406, no parameter


@pytest.mark.django_db
def test_payroll_parameters_of_another_year_are_not_made_from_1405(payroll_business):  # noqa: F811
    from django.core.exceptions import ValidationError

    from apps.payroll.services import get_or_create_parameter

    assert get_or_create_parameter(payroll_business, 1405).year == 1405
    with pytest.raises(ValidationError):
        get_or_create_parameter(payroll_business, 1406)
    assert get_or_create_parameter(payroll_business, 1406, allow_defaults=True).year == 1406


@pytest.mark.django_db
def test_payroll_tax_csv_neutralises_formulas(payroll_business, manager_user):  # noqa: F811
    from apps.payroll.exports import build_tax_report_csv
    from apps.payroll.models import Employee
    from tests.test_phase10_payroll_complete import _posted_monthly

    run = _posted_monthly(payroll_business, manager_user)
    Employee.objects.filter(business=payroll_business).update(first_name="=CMD()", last_name="x")
    text = build_tax_report_csv(run).decode("utf-8-sig")
    assert "\\n=CMD" not in text.replace("\\r", "") and "'=CMD" in text


@pytest.mark.django_db
def test_dsk_counts_paid_leave_days_and_insurable_premiums(payroll_business, manager_user):  # noqa: F811
    from apps.payroll.exports import wor_record
    from apps.payroll.models import WorkshopProfile
    from tests.test_phase10_payroll_complete import _posted_monthly

    run = _posted_monthly(payroll_business, manager_user)
    slip = run.payslips.get()
    slip.days_worked, slip.paid_leave_days, slip.overtime_rial = 24, 6, 1_000_000
    profile = WorkshopProfile(business=payroll_business, workshop_code="1234567890")
    rec = wor_record(run, profile, slip)
    assert rec["DSW_DD"] == 30
    assert rec["DSW_MAZ"] >= 1_000_000
    assert rec["DSW_MASH"] == rec["DSW_MAH"] + rec["DSW_MAZ"] + slip.married_rial


@pytest.mark.django_db
def test_cheque_same_key_other_amount_is_rejected(manager_user):
    import datetime

    from django.core.exceptions import ValidationError

    from apps.treasury.cheques import register_cheque
    from tests.test_phase5b_forms import _cash_env

    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    kw = dict(business=biz, kind="received", party=customer, serial="123", actor=manager_user,
              due_date=datetime.date(2026, 12, 30), effective_date=datetime.date(2026, 12, 13),
              idempotency_key="chq-key")
    first = register_cheque(amount_rial=1_000_000, **kw)
    assert register_cheque(amount_rial=1_000_000, **kw).pk == first.pk
    with pytest.raises(ValidationError):
        register_cheque(amount_rial=2_000_000, **kw)


@pytest.mark.django_db
def test_party_adjustment_refuses_a_detail_account_as_contra(manager_user):
    import datetime

    from django.core.exceptions import ValidationError

    from apps.treasury.cheques import ensure_cheque_accounts
    from apps.treasury.services import post_party_adjustment
    from tests.test_phase5b_forms import _cash_env

    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    ensure_cheque_accounts(biz)
    with pytest.raises(ValidationError) as exc:
        post_party_adjustment(business=biz, party=customer, direction="increase", amount_rial=10_000,
                              contra_account="1109", effective_date=datetime.date(2026, 12, 13),
                              actor=manager_user, description="آزمون")
    assert "تفصیلی" in str(exc.value)


from tests.test_stage7_closing import s7_env  # noqa: E402,F401  (fixture)


@pytest.mark.django_db
def test_reopen_refuses_when_a_later_manual_lock_exists(s7_env):  # noqa: F811
    from django.core.exceptions import ValidationError

    from apps.core.types import jalali_to_gregorian
    from apps.reporting.closing import close_fiscal_year, reopen_fiscal_year

    biz, fy1, mgr = s7_env["business"], s7_env["fy1"], s7_env["manager"]
    close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
    biz.refresh_from_db()
    biz.lock_date = jalali_to_gregorian("1405/02/31")  # the manager locked spring 1405 by hand
    biz.save(update_fields=["lock_date"])
    with pytest.raises(ValidationError) as exc:
        reopen_fiscal_year(business=biz, fiscal_year=fy1, reason="اصلاح", actor=mgr)
    assert "قفل دستی" in str(exc.value)
    biz.refresh_from_db()
    assert biz.lock_date == jalali_to_gregorian("1405/02/31")


@pytest.mark.django_db
def test_return_with_discount_sent_twice_returns_the_same_document(manager_user):
    from apps.commerce.models import Invoice
    from apps.commerce.services import InvoiceLineInput as L
    from apps.commerce.services import post_invoice
    from apps.core.types import jalali_to_gregorian
    from tests.test_phase5b_forms import _invoice_env

    biz, customer, items = _invoice_env(manager_user)
    day = jalali_to_gregorian("1405/09/12")
    post_invoice(business=biz, actor=manager_user, invoice_type="purchase", effective_date=day, party=customer,
                 lines=[L(item=items[0], qty_milli=200_000, unit_price_rial=100_000)], idempotency_key="p1")
    sale = post_invoice(business=biz, actor=manager_user, invoice_type="sales", effective_date=day, party=customer,
                        lines=[L(item=items[0], qty_milli=120_000, unit_price_rial=200_000, line_discount_rial=100_000)],
                        idempotency_key="s1")
    ref = sale.lines.get()
    kw = dict(business=biz, actor=manager_user, invoice_type="sales_return", effective_date=day, party=customer,
              reference_invoice=sale, idempotency_key="r1",
              lines=[L(item=items[0], qty_milli=20_000, unit_price_rial=200_000, reference_line=ref)])
    first = post_invoice(**kw)
    again = post_invoice(**kw)
    assert again.pk == first.pk
    assert Invoice.objects.filter(business=biz, invoice_type="sales_return").count() == 1


# --------------------------------------------------------------------------- batch 5 (owner decisions 2026-12-13)


def test_money_not_a_whole_toman_shows_rounded_toman_and_exact_rial():
    from apps.core.templatetags.hesabb_tags import fa_amount_main, fa_money, fa_rial_exact

    assert fa_money(9_916_667) == "۹۹۱٬۶۶۷ تومان (۹٬۹۱۶٬۶۶۷ ریال)"
    assert fa_money(9_916_664) == "۹۹۱٬۶۶۶ تومان (۹٬۹۱۶٬۶۶۴ ریال)"
    assert fa_money(1_000) == "۱۰۰ تومان"
    assert fa_amount_main(9_916_667) == "۹۹۱٬۶۶۷"
    assert fa_rial_exact(9_916_667) == "۹٬۹۱۶٬۶۶۷ ریال"
    assert fa_rial_exact(1_000) == "" and fa_rial_exact(9_916_667, "rial") == ""


@pytest.mark.django_db
def test_simple_mode_is_gone(client, manager_user):
    from apps.core.models import Business

    assert "simple_mode" not in {f.name for f in Business._meta.get_fields()}
    _invoice_env(manager_user)
    client.force_login(manager_user)
    assert "حالت ساده" not in client.get(reverse("core:settings")).content.decode()


@pytest.mark.django_db
def test_payroll_forms_take_toman_and_store_rial(payroll_business, manager_user):  # noqa: F811
    from apps.payroll.views import EmployeeForm

    form = EmployeeForm(
        data={"first_name": "مینا", "last_name": "کاری", "wage_type": "agreed", "nationality": "ایرانی",
              "sex": "زن", "agreed_monthly_rial": "۱۲٬۰۰۰٬۰۰۰", "extra_allowances_monthly_rial": "۰",
              "other_deductions_monthly_rial": "", "eligible_children": "0",
              "opening_leave_balance_days_milli": "0", "is_active": "on", "tax_applies": "on"},
        unit="toman",
    )
    form.is_valid()
    assert form.cleaned_data.get("agreed_monthly_rial") == 120_000_000, form.errors
    assert "تومان" in str(form.fields["agreed_monthly_rial"].label)
    assert "rounded-field" in form.fields["first_name"].widget.attrs["class"]


@pytest.mark.django_db
def test_manual_entry_uses_a_searchable_account_box(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("ledger:entry_create")).content.decode()
    assert 'id="journal-accounts"' in html and 'role="combobox"' in html
    assert '<select name="line_account"' not in html


@pytest.mark.django_db
def test_calendar_days_are_out_of_the_tab_order(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("ledger:entry_create")).content.decode()
    assert 'tabindex="-1" @click="c.day && pick(c.day)"' in html and '@focusout="leave($event)"' in html


@pytest.mark.django_db
def test_payment_review_says_it_becomes_a_refund(client, manager_user):
    from tests.test_batch3 import _cash_env as _b3_cash_env
    from tests.test_batch3 import _receipt

    biz, customer, _service, cash, _bank = _b3_cash_env(manager_user)
    _receipt(biz, customer, cash, manager_user, "1405/09/01", 1_000_000)
    client.force_login(manager_user)
    html = client.post(reverse("treasury:tx_create"), {
        "tx_type": "payment", "effective_date_jalali": "1405/09/02", "amount": "۵۰٬۰۰۰", "method": "cash",
        "financial_account_id": str(cash.id), "party_id": str(customer.id), "description": "", "action": "review",
    }).content.decode()
    assert "«استرداد وجه» ثبت می‌شود" in html


# --------------------------------------------------------------------------- batch 6 (hardening, 2026-12-14)


@pytest.mark.django_db
def test_control_account_detail_must_exist_in_this_business(s7_env):  # noqa: F811
    from django.core.exceptions import ValidationError

    from apps.core.types import jalali_to_gregorian
    from apps.ledger.models import Account
    from apps.ledger.services import JournalLineInput, post_journal_entry

    biz, mgr = s7_env["business"], s7_env["manager"]
    with pytest.raises(ValidationError) as exc:
        post_journal_entry(
            business=biz, effective_date=jalali_to_gregorian("1405/02/01"), description="آزمون",
            lines=[
                JournalLineInput("1104", debit=1000, dimension_type=Account.DIM_PARTY, dimension_id=987654),
                JournalLineInput("4101", credit=1000),
            ],
            actor=mgr, source_type="test", source_id=1, rule_code="P-01", is_manual=False,
        )
    assert "پیدا نشد" in str(exc.value)


@pytest.mark.django_db
def test_closing_names_an_inactive_account_that_still_has_a_balance(s7_env):  # noqa: F811
    from apps.core.types import jalali_to_gregorian
    from apps.ledger.models import Account
    from apps.ledger.services import JournalLineInput, post_journal_entry
    from apps.reporting.closing import preview_close_fiscal_year

    biz, fy1, mgr = s7_env["business"], s7_env["fy1"], s7_env["manager"]
    acc = Account.objects.get(business=biz, code="6102")
    post_journal_entry(
        business=biz, effective_date=jalali_to_gregorian("1404/06/01"), description="هزینه",
        lines=[JournalLineInput(acc.code, debit=5000), JournalLineInput("3101", credit=5000)],
        actor=mgr,
    )
    Account.objects.filter(pk=acc.pk).update(is_active=False)
    checklist = preview_close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
    assert any(a["code"] == acc.code for a in checklist["inactive_with_balance"])
    assert any("غیرفعال" in r for r in checklist["blocking_reasons"])


@pytest.mark.django_db
def test_backdated_floor_only_looks_at_the_same_warehouse(s7_env):  # noqa: F811
    import datetime

    from django.core.exceptions import ValidationError

    from apps.inventory.models import StockMovement, Warehouse
    from apps.inventory.services import check_backdated_stock_floor

    biz = s7_env["business"]
    mv = StockMovement.objects.filter(business=biz).order_by("-effective_date").first()
    if mv is None:
        pytest.skip("no stock movement in this env")
    other = Warehouse.objects.create(business=biz, name="انبار دوم", is_active=True, is_default=False)
    early = mv.effective_date - datetime.timedelta(days=1)
    with pytest.raises(ValidationError):
        check_backdated_stock_floor(business=biz, item=mv.item, effective_date=early, warehouse_id=mv.warehouse_id)
    check_backdated_stock_floor(business=biz, item=mv.item, effective_date=early, warehouse_id=other.id)


def test_round5_browser_test_has_no_machine_path():
    import pathlib

    src = pathlib.Path(__file__).with_name("test_feedback_round5_browser.py").read_text(encoding="utf-8")
    assert "hesab-test-venv" not in src and "ci-pass" not in src


def test_project_docs_match_the_code():
    """Review 2026-12-14 (M-H31..M-H37): docs name every posting rule the code
    uses, the module apps, and one reading order."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[1]
    code_rules = set()
    for f in (root / "apps").rglob("*.py"):
        code_rules |= set(re.findall(r'"(P-\d\d)"', f.read_text(encoding="utf-8")))
    spec = (root / "docs" / "hesabb-accounting-architecture-v4.md").read_text(encoding="utf-8")
    missing = sorted(r for r in code_rules if f"| {r} |" not in spec)
    assert not missing, missing
    agents = (root / "AGENTS.md").read_text(encoding="utf-8")
    cmap = (root / "docs" / "CODEBASE_MAP.md").read_text(encoding="utf-8")
    for app in ("payroll", "production", "workmgmt", "assistant"):
        assert app in agents and app in cmap
    order = "`README.md` → `AGENTS.md` →"
    assert order in agents and order in cmap
    assert "hesabb.migrating" not in cmap.split("Maintenance bypass")[0]


@pytest.mark.django_db
def test_business_menu_says_it_can_also_create(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("core:dashboard"), follow=True).content.decode()
    assert "کسب‌وکارها: تغییر یا ساختن" in html
    page = client.get(reverse("core:business_select")).content.decode()
    assert 'name="action" value="create"' in page


# --------------------------------------------------------------------------- Gemini review of batch 6 (G-1..G-5)


@pytest.mark.django_db
def test_resolve_item_reads_the_row_not_a_stale_object(manager_user):
    from apps.commerce.services import _resolve_item
    from apps.inventory.models import Item

    biz, _customer, items = _invoice_env(manager_user)
    stale = Item.objects.get(pk=items[0].pk)
    Item.objects.filter(pk=stale.pk).update(name="نام تازه")
    assert _resolve_item(biz, stale).name == "نام تازه"


@pytest.mark.django_db
def test_payroll_payment_refused_when_the_list_was_reversed_meanwhile(payroll_business, manager_user):  # noqa: F811
    import datetime

    from django.core.exceptions import ValidationError

    from apps.payroll.models import PayrollRun
    from apps.payroll.services import pay_run_obligation
    from apps.treasury.models import FinancialAccount
    from tests.test_phase10_payroll_complete import _posted_monthly

    run = _posted_monthly(payroll_business, manager_user)
    stale = PayrollRun.objects.get(pk=run.pk)
    PayrollRun.objects.filter(pk=run.pk).update(status=PayrollRun.STATUS_REVERSED)
    bank = FinancialAccount.objects.create(business=payroll_business, account_type=FinancialAccount.TYPE_BANK,
                                           name="بانک", negative_balance_policy=FinancialAccount.NEG_ALLOW_WITH_WARNING)
    with pytest.raises(ValidationError):
        pay_run_obligation(run=stale, actor=manager_user, kind="net", financial_account=bank,
                           effective_date=datetime.date(2026, 12, 22), confirm_warnings=True)


@pytest.mark.django_db
def test_closing_sees_details_that_cancel_out_on_an_inactive_account(s7_env):  # noqa: F811
    from apps.core.types import jalali_to_gregorian
    from apps.ledger.models import Account
    from apps.ledger.services import JournalLineInput, post_journal_entry
    from apps.reporting.closing import preview_close_fiscal_year

    biz, fy1, mgr = s7_env["business"], s7_env["fy1"], s7_env["manager"]
    a, b = s7_env["customer"], s7_env.get("vendor") or s7_env["customer"]
    if a.pk == b.pk:
        from apps.commerce.services import create_party

        b = create_party(business=biz, name="شخص دوم", is_customer=True, actor=mgr)
    post_journal_entry(
        business=biz, effective_date=jalali_to_gregorian("1404/06/02"), description="جابه‌جایی",
        lines=[
            JournalLineInput("1107", debit=1000, dimension_type=Account.DIM_PARTY, dimension_id=a.pk),
            JournalLineInput("1107", credit=1000, dimension_type=Account.DIM_PARTY, dimension_id=b.pk),
        ],
        actor=mgr, source_type="test", source_id=2, rule_code="P-24", is_manual=False,
    )
    Account.objects.filter(business=biz, code="1107").update(is_active=False)
    checklist = preview_close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
    assert any(x["code"] == "1107" for x in checklist["inactive_with_balance"])


@pytest.mark.django_db
def test_auto_settle_failure_is_logged_and_shown(client, manager_user, monkeypatch):
    from apps.core.models import AuditEvent
    from apps.treasury import autosettle

    biz, customer, _items = _invoice_env(manager_user)
    biz.auto_settle = True
    biz.save(update_fields=["auto_settle"])

    def boom(**kwargs):
        raise RuntimeError("آزمایش")

    monkeypatch.setattr(autosettle, "auto_settle_party", boom)
    autosettle.on_document_event(None, business_id=biz.id, party_id=customer.id, actor_id=manager_user.id)
    ev = AuditEvent.objects.get(business=biz, event_type="auto_settle_failed")
    assert customer.name in ev.details["message"]
    client.force_login(manager_user)
    html = client.get(reverse("core:audit_list")).content.decode()
    assert "تسویهٔ خودکار انجام نشد" in html and customer.name in html


@pytest.mark.django_db
def test_provisional_settlement_filter_is_per_warehouse(manager_user):
    from apps.commerce.services import _same_warehouse_q
    from apps.inventory.models import Warehouse
    from apps.inventory.services import ensure_default_warehouse

    biz, _customer, _items = _invoice_env(manager_user)
    main = ensure_default_warehouse(biz)
    other = Warehouse.objects.create(business=biz, name="انبار دوم", is_active=True, is_default=False)
    assert "isnull" in str(_same_warehouse_q(biz, main.id))
    assert "isnull" not in str(_same_warehouse_q(biz, other.id))
