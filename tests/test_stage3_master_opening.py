"""PostgreSQL tests for Stage 3: Inventory, Commerce master data, Treasury, and P-18 (T-15)."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse

from apps.commerce.models import OpeningPartyBalance, Party
from apps.commerce.services import create_party, ensure_walkin_party
from apps.core.models import AuditEvent, SettingChange
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item, StockBalance, StockMovement, UnitConversion
from apps.inventory.services import (
    check_backdated_stock_floor,
    create_item,
    ensure_default_warehouse,
    rebuild_stock_balance,
    record_opening_stock_movement,
    update_item_negative_policy,
)
from apps.ledger.models import JournalEntry
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.reporting.reconciliation import control_reconciliation_report
from apps.treasury.models import CashMovement, FinancialAccount, OpeningBatch, OpeningBatchLine
from apps.treasury.services import (
    OpeningLineInput,
    create_financial_account,
    post_opening_balance,
    preview_opening_balance,
    reverse_opening_balance,
    update_financial_account_negative_policy,
)


@pytest.fixture
def stage3_env(db, business, manager_user):
    seed_default_coa(business, manager_user)
    fy = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    wh = ensure_default_warehouse(business)
    walkin = ensure_walkin_party(business)
    return {"fy": fy, "warehouse": wh, "walkin": walkin}


@pytest.mark.django_db
def test_item_creation_zero_stock_balance_and_revenue_account_validation(
    business, stage3_env, accountant_user
):
    goods = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="G-100",
        name="کالای آزمایشی",
        base_unit="عدد",
        default_sale_price=120_000,
        unit_conversions=[("کارتن", 12_000)],
        actor=accountant_user,
    )
    assert goods.revenue_account.code == "4101"
    bal = StockBalance.objects.get(
        business=business, item=goods, warehouse=stage3_env["warehouse"]
    )
    assert bal.qty_milli == 0
    assert bal.value_rial == 0
    assert UnitConversion.objects.get(item=goods, unit_name="کارتن").factor_milli == 12_000

    service = create_item(
        business=business,
        item_type=Item.TYPE_SERVICE,
        code="S-200",
        name="خدمات نصب",
        actor=accountant_user,
    )
    assert service.revenue_account.code == "4102"
    assert not StockBalance.objects.filter(business=business, item=service).exists()

    # Non-41xx/42xx revenue account rejected
    with pytest.raises(ValidationError):
        create_item(
            business=business,
            item_type=Item.TYPE_GOODS,
            code="G-BAD-REV",
            name="کالای نامعتبر",
            revenue_account="6101",
            actor=accountant_user,
        )

    with pytest.raises(ValidationError):
        create_item(
            business=business,
            item_type=Item.TYPE_SERVICE,
            code="S-BAD-REV",
            name="خدمت نامعتبر",
            revenue_account="1101",
            actor=accountant_user,
        )


@pytest.mark.django_db
def test_t15_opening_balance_exact_numbers_reconciliation_and_rebuild(
    business, stage3_env, manager_user, accountant_user
):
    """T-15: Cash 1M, Customer A Dr 300k, Vendor B Cr 500k, Item 10x50k (500k) -> 3101 Cr 1.3M."""
    fy = stage3_env["fy"]
    wh = stage3_env["warehouse"]

    cash_acc = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق مرکزی",
        actor=accountant_user,
    )
    customer_a = create_party(
        business=business,
        name="مشتری الف",
        is_customer=True,
        is_vendor=False,
        actor=accountant_user,
    )
    vendor_b = create_party(
        business=business,
        name="فروشنده ب",
        is_customer=False,
        is_vendor=True,
        actor=accountant_user,
    )
    item = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="ITM-01",
        name="کالای تستی",
        actor=accountant_user,
    )

    opening_date = jalali_to_gregorian("1405/01/05")
    lines = [
        OpeningLineInput(
            line_kind=OpeningBatchLine.KIND_CASH_BANK,
            financial_account=cash_acc,
            direction=OpeningBatchLine.DIR_DEBIT,
            amount_rial=1_000_000,
        ),
        OpeningLineInput(
            line_kind=OpeningBatchLine.KIND_PARTY,
            party=customer_a,
            party_account_code="1104",
            direction=OpeningBatchLine.DIR_DEBIT,
            amount_rial=300_000,
        ),
        OpeningLineInput(
            line_kind=OpeningBatchLine.KIND_PARTY,
            party=vendor_b,
            party_account_code="2101",
            direction=OpeningBatchLine.DIR_CREDIT,
            amount_rial=500_000,
        ),
        OpeningLineInput(
            line_kind=OpeningBatchLine.KIND_INVENTORY,
            item=item,
            warehouse=wh,
            qty_milli=10_000,
            direction=OpeningBatchLine.DIR_DEBIT,
            amount_rial=500_000,
        ),
    ]

    preview = preview_opening_balance(business=business, lines=lines)
    assert preview["total_debit"] == 1_800_000
    assert preview["total_credit"] == 500_000
    assert preview["balancing_direction"] == OpeningBatchLine.DIR_CREDIT
    assert preview["balancing_amount"] == 1_300_000

    batch = post_opening_balance(
        business=business,
        effective_date=opening_date,
        lines=lines,
        actor=manager_user,
    )
    assert batch.status == OpeningBatch.STATUS_POSTED
    je = batch.journal_entry
    assert je.status == JournalEntry.STATUS_POSTED
    assert je.entry_role == JournalEntry.ROLE_OPENING
    assert je.rule_code == "P-18"

    # Check 3101 credit 1,300,000 and total balance
    je_lines = {line.account.code: (line.debit, line.credit) for line in je.lines.all()}
    assert je_lines["1101"] == (1_000_000, 0)
    assert je_lines["1104"] == (300_000, 0)
    assert je_lines["2101"] == (0, 500_000)
    assert je_lines["1106"] == (500_000, 0)
    assert je_lines["3101"] == (0, 1_300_000)

    # Check subledger movements and opening party balances
    cm = CashMovement.objects.get(business=business, financial_account=cash_acc)
    assert (cm.method, cm.bucket, cm.direction, cm.amount_rial) == (
        CashMovement.METHOD_OPENING,
        CashMovement.BUCKET_SETTLED,
        CashMovement.DIR_IN,
        1_000_000,
    )
    sm = StockMovement.objects.get(business=business, item=item)
    assert (sm.movement_type, sm.direction, sm.qty_milli, sm.value_rial) == (
        StockMovement.TYPE_OPENING,
        StockMovement.DIR_IN,
        10_000,
        500_000,
    )
    bal = StockBalance.objects.get(business=business, item=item, warehouse=wh)
    assert (bal.qty_milli, bal.value_rial, bal.last_purchase_unit_cost) == (
        10_000,
        500_000,
        50_000,
    )

    opb_a = OpeningPartyBalance.objects.get(business=business, party=customer_a)
    assert (opb_a.account_code, opb_a.direction, opb_a.amount_rial, opb_a.status) == (
        "1104",
        "debit",
        300_000,
        "posted",
    )
    opb_b = OpeningPartyBalance.objects.get(business=business, party=vendor_b)
    assert (opb_b.account_code, opb_b.direction, opb_b.amount_rial, opb_b.status) == (
        "2101",
        "credit",
        500_000,
        "posted",
    )

    # Control reconciliation = 0 discrepancy on all accounts
    recon = control_reconciliation_report(fiscal_year=fy)
    assert recon["all_reconciled"] is True
    for r in recon["items"]:
        assert r.diff == 0

    # Rebuild stock balance = 0 diff
    rebuilt = rebuild_stock_balance(business=business, item=item, warehouse=wh)
    assert rebuilt["qty_diff"] == 0
    assert rebuilt["value_diff"] == 0
    assert rebuilt["stored_qty_milli"] == 10_000
    assert rebuilt["stored_value_rial"] == 500_000


@pytest.mark.django_db
def test_duplicate_opening_batch_rejected_reversal_and_repost(
    business, stage3_env, manager_user, accountant_user
):
    fy = stage3_env["fy"]
    wh = stage3_env["warehouse"]
    cash_acc = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق ۱",
        actor=accountant_user,
    )
    item = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="ITM-DUP",
        name="کالای اول",
        actor=accountant_user,
    )
    opening_date = jalali_to_gregorian("1405/01/05")

    batch1 = post_opening_balance(
        business=business,
        effective_date=opening_date,
        lines=[
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_CASH_BANK,
                financial_account=cash_acc,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=400_000,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_INVENTORY,
                item=item,
                warehouse=wh,
                qty_milli=2_000,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=200_000,
            ),
        ],
        actor=manager_user,
    )

    # Second posted OpeningBatch rejected
    with pytest.raises(ValidationError):
        post_opening_balance(
            business=business,
            effective_date=opening_date,
            lines=[
                OpeningLineInput(
                    line_kind=OpeningBatchLine.KIND_CASH_BANK,
                    financial_account=cash_acc,
                    direction=OpeningBatchLine.DIR_DEBIT,
                    amount_rial=100_000,
                )
            ],
            actor=manager_user,
        )

    # DB partial unique constraint also prevents a second status='posted' OpeningBatch
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            OpeningBatch.objects.create(
                business=business,
                fiscal_year=fy,
                effective_date=opening_date,
                status=OpeningBatch.STATUS_POSTED,
                created_by=manager_user,
            )

    # Reverse batch1
    reverse_opening_balance(
        batch=batch1,
        effective_date=opening_date,
        reason="اصلاح موجودی افتتاحیه",
        actor=manager_user,
    )
    batch1.refresh_from_db()
    assert batch1.status == OpeningBatch.STATUS_REVERSED
    bal = StockBalance.objects.get(business=business, item=item, warehouse=wh)
    assert (bal.qty_milli, bal.value_rial) == (0, 0)
    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True

    # Now a corrected OpeningBatch can be posted
    batch2 = post_opening_balance(
        business=business,
        effective_date=opening_date,
        lines=[
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_CASH_BANK,
                financial_account=cash_acc,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=750_000,
            )
        ],
        actor=manager_user,
    )
    assert batch2.status == OpeningBatch.STATUS_POSTED
    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True


@pytest.mark.django_db
def test_d08_backdated_stock_movement_before_opening_rejected(
    business, stage3_env, manager_user, accountant_user
):
    """D-08: Any stock movement dated strictly before an existing StockMovement (including opening) is rejected."""
    wh = stage3_env["warehouse"]
    item = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="ITM-FLOOR",
        name="کالای کف تاریخ",
        actor=accountant_user,
    )
    opening_date = jalali_to_gregorian("1405/01/10")

    post_opening_balance(
        business=business,
        effective_date=opening_date,
        lines=[
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_INVENTORY,
                item=item,
                warehouse=wh,
                qty_milli=5_000,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=250_000,
            )
        ],
        actor=manager_user,
    )

    with pytest.raises(ValidationError):
        check_backdated_stock_floor(
            business=business,
            item=item,
            effective_date=jalali_to_gregorian("1405/01/09"),
        )

    with pytest.raises(ValidationError):
        record_opening_stock_movement(
            business=business,
            item=item,
            warehouse=wh,
            effective_date=jalali_to_gregorian("1405/01/09"),
            qty_milli=1_000,
            value_rial=50_000,
            source_type="manual_test",
            source_id=1,
            source_line_id=1,
            movement_type=StockMovement.TYPE_PRIMARY,
        )

    # Same date or later date passes D-08 floor check
    check_backdated_stock_floor(business=business, item=item, effective_date=opening_date)
    check_backdated_stock_floor(
        business=business, item=item, effective_date=jalali_to_gregorian("1405/01/11")
    )


@pytest.mark.django_db
def test_policy_changes_require_manager_and_mandatory_reason(
    business, stage3_env, manager_user, accountant_user, operator_user
):
    item = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="ITM-POL",
        name="کالای سیاست",
        actor=accountant_user,
    )
    fa = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_BANK,
        name="بانک ملت",
        account_number="6104337788991234",
        actor=accountant_user,
    )

    # Account number masking
    assert fa.masked_account_number(can_view_full=False) == "************1234"
    assert fa.masked_account_number(can_view_full=True) == "6104337788991234"

    # Non-managers rejected (403 + AuditEvent)
    for bad_actor in (accountant_user, operator_user):
        with pytest.raises(PermissionDenied):
            update_item_negative_policy(
                item=item,
                negative_stock_policy=Item.NEG_ALLOW,
                reason="تغییر بدون مجوز",
                actor=bad_actor,
            )
        with pytest.raises(PermissionDenied):
            update_financial_account_negative_policy(
                financial_account=fa,
                negative_balance_policy=FinancialAccount.NEG_ALLOW_WITH_WARNING,
                reason="تغییر بدون مجوز",
                actor=bad_actor,
            )

    # Missing reason rejected
    with pytest.raises(ValidationError):
        update_item_negative_policy(
            item=item,
            negative_stock_policy=Item.NEG_ALLOW,
            reason="   ",
            actor=manager_user,
        )
    with pytest.raises(ValidationError):
        update_financial_account_negative_policy(
            financial_account=fa,
            negative_balance_policy=FinancialAccount.NEG_ALLOW_WITH_WARNING,
            reason="",
            actor=manager_user,
        )

    # Manager with reason succeeds and creates SettingChange + AuditEvent
    sc_item = update_item_negative_policy(
        item=item,
        negative_stock_policy=Item.NEG_ALLOW,
        reason="مجوز فروش پیش‌ازورود برای این کالا",
        actor=manager_user,
    )
    sc_fa = update_financial_account_negative_policy(
        financial_account=fa,
        negative_balance_policy=FinancialAccount.NEG_ALLOW_WITH_WARNING,
        reason="اعتبار تنخواه بانکی با هشدار",
        actor=manager_user,
    )
    assert sc_item.old_value == Item.NEG_INHERIT
    assert sc_item.new_value == Item.NEG_ALLOW
    assert sc_fa.old_value == FinancialAccount.NEG_BLOCK
    assert sc_fa.new_value == FinancialAccount.NEG_ALLOW_WITH_WARNING
    assert SettingChange.objects.filter(business=business).count() == 2
    assert AuditEvent.objects.filter(
        business=business,
        event_type__in=["item_policy_changed", "financial_account_policy_changed"],
        status=AuditEvent.STATUS_SUCCESS,
    ).count() == 2


@pytest.mark.django_db
def test_walkin_party_and_stage3_rtl_ui_views(client, business, stage3_env, manager_user):
    walkin = stage3_env["walkin"]
    assert walkin.name == "مشتری متفرقه"
    assert walkin.is_system is True
    with pytest.raises(ValidationError):
        walkin.delete()

    client.force_login(manager_user)
    for url_name in (
        "commerce:party_list",
        "inventory:item_list",
        "treasury:account_list",
        "treasury:opening_balance",
    ):
        resp = client.get(reverse(url_name))
        assert resp.status_code == 200
        assert 'dir="rtl"' in resp.content.decode("utf-8")

    # Create party, item, and bank account via POST
    assert client.post(
        reverse("commerce:party_list"),
        data={"action": "create", "name": "شرکت افق", "is_customer": "on", "phone": "۰۹۱۲۱۱۱۲۲۳۳"},
    ).status_code == 302
    assert Party.objects.filter(business=business, name="شرکت افق").exists()

    assert client.post(
        reverse("inventory:item_list"),
        data={
            "action": "create",
            "item_type": "goods",
            "code": "۹۰۰۱",
            "name": "کالای نمایشی",
            "base_unit": "عدد",
            "default_sale_price": "۵۰۰۰۰۰",
            "is_integer_only": "on",
        },
    ).status_code == 302
    assert Item.objects.filter(business=business, code="9001").exists()

    assert client.post(
        reverse("treasury:account_list"),
        data={"action": "create", "account_type": "cash", "name": "صندوق شعبه"},
    ).status_code == 302
    assert FinancialAccount.objects.filter(business=business, name="صندوق شعبه").exists()
