"""Tests for Fix-00 financial invariant checker (Inv-1..Inv-7), assert_source_parity rollback, and check_integrity."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, transaction

import apps.commerce.services as commerce_services
import apps.ledger.services as ledger_services
from apps.commerce.models import Invoice
from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
from apps.core.models import DocumentCounter
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item, StockBalance, StockMovement
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.models import JournalEntry, JournalLine
from apps.ledger.services import (
    JournalLineInput,
    create_fiscal_year,
    post_journal_entry,
    seed_default_coa,
    verify_source_parity,
)
from apps.reporting.integrity import assert_source_parity, check_integrity
from apps.treasury.models import Allocation, CashMovement, CashTransaction, FinancialAccount, OpeningBatchLine
from apps.treasury.services import (
    OpeningLineInput,
    create_financial_account,
    post_cash_transaction,
    post_opening_balance,
)


def _setup_basic_env(business, manager_user, accountant_user):
    seed_default_coa(business, manager_user)
    fy = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    wh = ensure_default_warehouse(business)
    cash_acc = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق اصلی",
        actor=accountant_user,
    )
    goods = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="901",
        name="کالای تست یکپارچگی",
        default_sale_price=200_000,
        actor=accountant_user,
    )
    cust1 = create_party(
        business=business,
        name="مشتری یکم",
        is_customer=True,
        is_vendor=False,
        actor=accountant_user,
    )
    cust2 = create_party(
        business=business,
        name="مشتری دوم",
        is_customer=True,
        is_vendor=False,
        actor=accountant_user,
    )
    post_opening_balance(
        business=business,
        effective_date=jalali_to_gregorian("1405/01/02"),
        lines=[
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_CASH_BANK,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=1_000_000,
                financial_account=cash_acc,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_INVENTORY,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=500_000,
                item=goods,
                warehouse=wh,
                qty_milli=5_000,
            ),
        ],
        actor=accountant_user,
    )
    return fy, wh, cash_acc, goods, cust1, cust2


@pytest.mark.django_db
def test_fix00_check_integrity_and_command_pass_on_clean_business(business, manager_user, accountant_user):
    _, _, _, goods, cust1, _ = _setup_basic_env(business, manager_user, accountant_user)
    inv = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=cust1,
        lines=[InvoiceLineInput(item=goods, qty_milli=2_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    assert check_integrity(business) == []
    assert_source_parity("invoice_sales", inv.id, business=business)
    call_command("check_integrity", business_id=business.id)


def _exec_as_migrator(sql: str, params=None) -> None:
    """Execute SQL connected as hesabb_migrator (used only by negative integrity tests)."""
    import os
    import psycopg
    from django.db import connection, connections

    connections.close_all()
    cfg = connection.settings_dict
    user = os.environ.get("DB_MIGRATOR_USER", "hesabb_migrator")
    password = os.environ.get("DB_MIGRATOR_PASSWORD", cfg.get("PASSWORD", ""))
    with psycopg.connect(
        dbname=cfg["NAME"],
        user=user,
        password=password,
        host=cfg.get("HOST") or "127.0.0.1",
        port=cfg.get("PORT") or 5432,
        autocommit=True,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)


@pytest.mark.django_db(transaction=True)
@pytest.mark.skip_integrity
def test_fix00_inv1_unbalanced_journal_entry(business, manager_user, accountant_user):
    fy, _, _, _, _, _ = _setup_basic_env(business, manager_user, accountant_user)
    je = post_journal_entry(
        business=business,
        effective_date=jalali_to_gregorian("1405/01/15"),
        description="سند سالم",
        lines=[
            JournalLineInput(account="6107", debit=100_000),
            JournalLineInput(account="2103", credit=100_000),
        ],
        actor=accountant_user,
        fiscal_year=fy,
        is_manual=True,
    )
    line = je.lines.filter(debit__gt=0).first()
    _exec_as_migrator("ALTER TABLE ledger_journalline DISABLE TRIGGER hesabb_journal_line_balanced")
    try:
        _exec_as_migrator("UPDATE ledger_journalline SET debit = debit + 1 WHERE id = %s", [line.id])
        errs = check_integrity(business)
        assert any("[Inv-1]" in e for e in errs)
        _exec_as_migrator("UPDATE ledger_journalline SET debit = debit - 1 WHERE id = %s", [line.id])
    finally:
        _exec_as_migrator("ALTER TABLE ledger_journalline ENABLE TRIGGER hesabb_journal_line_balanced")


@pytest.mark.django_db
@pytest.mark.skip_integrity
def test_fix00_inv2_inventory_gl_vs_stockbalance(business, manager_user, accountant_user):
    _, wh, _, goods, _, _ = _setup_basic_env(business, manager_user, accountant_user)
    StockBalance.objects.filter(business=business, item=goods, warehouse=wh).update(value_rial=999_999)
    errs = check_integrity(business)
    assert any("[Inv-2]" in e for e in errs)


@pytest.mark.django_db
@pytest.mark.skip_integrity
def test_fix00_inv3_extra_cash_movement_without_gl(business, manager_user, accountant_user):
    _, _, cash_acc, _, _, _ = _setup_basic_env(business, manager_user, accountant_user)
    CashMovement.objects.create(
        business=business,
        financial_account=cash_acc,
        bucket=CashMovement.BUCKET_SETTLED,
        effective_date=jalali_to_gregorian("1405/01/12"),
        direction=CashMovement.DIR_IN,
        amount_rial=50_000,
        method=CashMovement.METHOD_CASH,
        source_type="orphan_cash_test",
        source_id=777,
        source_line_id=1,
    )
    errs = check_integrity(business)
    assert any("[Inv-3]" in e for e in errs)


@pytest.mark.django_db(transaction=True)
@pytest.mark.skip_integrity
def test_fix00_inv4_party_dimension_mismatch_same_total(business, manager_user, accountant_user):
    _, _, _, goods, cust1, cust2 = _setup_basic_env(business, manager_user, accountant_user)
    inv = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=cust1,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    ar_line = inv.journal_entry.lines.filter(account__code="1104").first()
    _exec_as_migrator(
        "UPDATE ledger_journalline SET dimension_id = %s WHERE id = %s",
        [cust2.id, ar_line.id],
    )
    errs = check_integrity(business)
    assert any("[Inv-4]" in e for e in errs)


@pytest.mark.django_db
@pytest.mark.skip_integrity
def test_fix00_inv5_source_parity_extra_stock_movement(business, manager_user, accountant_user):
    _, wh, _, goods, cust1, _ = _setup_basic_env(business, manager_user, accountant_user)
    inv = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=cust1,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    StockMovement.objects.create(
        business=business,
        item=goods,
        warehouse=wh,
        effective_date=jalali_to_gregorian("1405/01/10"),
        movement_type=StockMovement.TYPE_PRIMARY,
        direction=StockMovement.DIR_OUT,
        qty_milli=1_000,
        value_rial=100_000,
        post_qty_milli=3_000,
        post_value_rial=300_000,
        is_provisional=False,
        source_type="invoice_sales",
        source_id=inv.id,
        source_line_id=99999,
    )
    errs = check_integrity(business)
    assert any("[Inv-5]" in e for e in errs)


@pytest.mark.django_db
@pytest.mark.skip_integrity
def test_fix00_inv6_rebuild_stock_balance_mismatch(business, manager_user, accountant_user):
    _, wh, _, goods, _, _ = _setup_basic_env(business, manager_user, accountant_user)
    StockBalance.objects.filter(business=business, item=goods, warehouse=wh).update(qty_milli=9_999)
    errs = check_integrity(business)
    assert any("[Inv-6]" in e for e in errs)


@pytest.mark.django_db
@pytest.mark.skip_integrity
def test_fix00_inv7_allocation_exceeds_source_capacity(business, manager_user, accountant_user):
    _, _, cash_acc, goods, cust1, _ = _setup_basic_env(business, manager_user, accountant_user)
    inv = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=cust1,
        lines=[InvoiceLineInput(item=goods, qty_milli=2_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    rcpt = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/01/11"),
        amount_rial=100_000,
        financial_account=cash_acc,
        method=CashTransaction.METHOD_CASH,
        party=cust1,
        actor=accountant_user,
    )
    Allocation.objects.create(
        business=business,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv.id,
        amount_rial=150_000,
        status=Allocation.STATUS_ACTIVE,
        created_by=accountant_user,
    )
    errs = check_integrity(business)
    assert any("[Inv-7]" in e for e in errs)


@pytest.mark.django_db
def test_fix00_verify_source_parity_unregistered_raises_runtime_error(monkeypatch, business):
    monkeypatch.setattr(ledger_services, "_SOURCE_PARITY_CHECKER", None)
    with pytest.raises(RuntimeError, match="not registered"):
        verify_source_parity(business, "invoice_sales", 1)


@pytest.mark.django_db
def test_fix00_assert_source_parity_rolls_back_post_invoice(
    monkeypatch, business, manager_user, accountant_user
):
    fy, wh, _, goods, cust1, _ = _setup_basic_env(business, manager_user, accountant_user)
    inv_count_before = Invoice.objects.filter(business=business).count()
    sm_count_before = StockMovement.objects.filter(business=business).count()
    je_count_before = JournalEntry.objects.filter(business=business).count()
    counter_before = dict(
        DocumentCounter.objects.filter(business=business).values_list("doc_type", "last_number")
    )

    orig_record_outbound = commerce_services.record_outbound_stock

    def tampered_outbound(*args, **kwargs):
        res = orig_record_outbound(*args, **kwargs)
        # Force a parity mismatch by adding an extra StockMovement row for the same source
        StockMovement.objects.create(
            business=business,
            item=goods,
            warehouse=wh,
            effective_date=kwargs["effective_date"],
            movement_type=StockMovement.TYPE_PRIMARY,
            direction=StockMovement.DIR_OUT,
            qty_milli=0,
            value_rial=1,
            post_qty_milli=res.movement.post_qty_milli,
            post_value_rial=res.movement.post_value_rial,
            is_provisional=False,
            source_type=kwargs["source_type"],
            source_id=kwargs["source_id"],
            source_line_id=999999,
        )
        return res

    monkeypatch.setattr(commerce_services, "record_outbound_stock", tampered_outbound)

    with pytest.raises(ValidationError, match="عدم انطباق مبدأ"):
        post_invoice(
            business=business,
            invoice_type=Invoice.TYPE_SALES,
            effective_date=jalali_to_gregorian("1405/01/10"),
            party=cust1,
            lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=200_000)],
            actor=accountant_user,
        )

    # Full atomic rollback: zero invoice, zero movement, zero journal entry, counters unchanged
    assert Invoice.objects.filter(business=business).count() == inv_count_before
    assert StockMovement.objects.filter(business=business).count() == sm_count_before
    assert JournalEntry.objects.filter(business=business).count() == je_count_before
    counter_after = dict(
        DocumentCounter.objects.filter(business=business).values_list("doc_type", "last_number")
    )
    assert counter_after == counter_before
