"""PostgreSQL tests for Stage 2: FiscalYear, COA, JournalEntry (T-11..T-14), and Reports."""

import datetime

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse

from apps.core.models import AuditEvent, Business, DocumentCounter, SettingChange
from apps.core.types import jalali_to_gregorian
from apps.ledger.coa import CONTROL_ACCOUNT_CODES
from apps.ledger.models import Account, FiscalYear, JournalEntry, JournalLine
from apps.ledger.reports import (
    account_turnover_report,
    general_journal_report,
    trial_balance_report,
)
from apps.ledger.services import (
    JournalLineInput,
    create_draft_journal_entry,
    create_fiscal_year,
    create_subsidiary_account,
    deactivate_account,
    post_journal_entry,
    reverse_journal_entry,
    seed_default_coa,
    set_lock_date,
)


@pytest.fixture
def fy_1405(db, business, manager_user):
    return create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )


@pytest.fixture
def seeded_coa(db, business, manager_user):
    return seed_default_coa(business, manager_user)


@pytest.mark.django_db
def test_fiscal_year_exclusion_constraint_on_postgres(business, fy_1405, manager_user):
    # Overlapping via service raises ValidationError
    with pytest.raises(ValidationError):
        create_fiscal_year(
            business=business,
            name="همپوشان",
            start_date=jalali_to_gregorian("1405/12/29"),
            end_date=jalali_to_gregorian("1406/12/29"),
            actor=manager_user,
        )

    # Direct ORM insert triggers PostgreSQL ExclusionConstraint (IntegrityError)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            FiscalYear.objects.create(
                business=business,
                name="همپوشان مستقیم",
                start_date=jalali_to_gregorian("1405/06/01"),
                end_date=jalali_to_gregorian("1406/05/31"),
            )

    # Adjacent non-overlapping year succeeds
    fy_1406 = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۶",
        start_date=jalali_to_gregorian("1406/01/01"),
        end_date=jalali_to_gregorian("1406/12/29"),
        actor=manager_user,
    )
    assert fy_1406.id != fy_1405.id

    # Different business can have the same date range
    other_biz = Business.objects.create(name="شرکت دیگر", code="other-biz-fy")
    other_fy = FiscalYear.objects.create(
        business=other_biz,
        name="۱۴۰۵ شرکت دوم",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
    )
    assert other_fy.pk is not None


@pytest.mark.django_db
def test_coa_seeding_add_subsidiary_and_system_protection(
    business, seeded_coa, fy_1405, manager_user, accountant_user, operator_user
):
    assert Account.objects.filter(business=business, level=1).count() == 6
    assert Account.objects.filter(business=business, level=2).count() == 8
    assert Account.objects.filter(business=business, level=3).count() == 33
    # Phase 11: VAT accounts are active now.
    assert Account.objects.get(business=business, code="1108").is_active is True
    assert Account.objects.get(business=business, code="2104").is_active is True

    # Accountant can add a new subsidiary account; Operator cannot
    with pytest.raises(PermissionDenied):
        create_subsidiary_account(
            business=business,
            parent_code="61",
            code="6109",
            name="هزینه بسته‌بندی",
            normal_balance=Account.BALANCE_DEBIT,
            actor=operator_user,
        )

    custom_acc = create_subsidiary_account(
        business=business,
        parent_code="61",
        code="6109",
        name="هزینه بسته‌بندی",
        normal_balance=Account.BALANCE_DEBIT,
        actor=accountant_user,
    )
    assert custom_acc.is_system is False
    assert custom_acc.is_postable is True

    # System account cannot be deactivated or have its code changed
    sys_acc = Account.objects.get(business=business, code="6101")
    with pytest.raises(ValidationError):
        deactivate_account(account=sys_acc, actor=manager_user)

    sys_acc.code = "6199"
    with pytest.raises(ValidationError):
        sys_acc.save()

    # Post on custom_acc then ensure deletion is blocked (PROTECT / ValidationError)
    post_journal_entry(
        business=business,
        effective_date=jalali_to_gregorian("1405/02/10"),
        description="ثبت هزینه بسته‌بندی",
        lines=[
            JournalLineInput(account="6109", debit=500_000),
            JournalLineInput(account="2103", credit=500_000),
        ],
        actor=accountant_user,
    )
    with pytest.raises(ValidationError):
        custom_acc.delete()

    # Non-system account can be deactivated
    deactivate_account(account=custom_acc, actor=manager_user)
    custom_acc.refresh_from_db()
    assert custom_acc.is_active is False


@pytest.mark.django_db
def test_t11_idempotency(business, seeded_coa, fy_1405, accountant_user):
    """T-11: Duplicate idempotency_key with same payload returns existing; different payload errors."""
    eff_date = jalali_to_gregorian("1405/03/15")
    lines = [
        JournalLineInput(account="6102", debit=2_000_000, description="اجاره خرداد"),
        JournalLineInput(account="2103", credit=2_000_000),
    ]

    entry1 = post_journal_entry(
        business=business,
        effective_date=eff_date,
        description="ثبت اجاره",
        lines=lines,
        actor=accountant_user,
        idempotency_key="idem-rent-01",
    )
    entry2 = post_journal_entry(
        business=business,
        effective_date=eff_date,
        description="ثبت اجاره",
        lines=lines,
        actor=accountant_user,
        idempotency_key="idem-rent-01",
    )
    assert entry1.id == entry2.id
    assert entry1.number == entry2.number == 1
    assert JournalEntry.objects.filter(business=business).count() == 1

    # Different payload with same idempotency_key -> ValidationError
    with pytest.raises(ValidationError):
        post_journal_entry(
            business=business,
            effective_date=eff_date,
            description="ثبت اجاره",
            lines=[
                JournalLineInput(account="6102", debit=3_000_000),
                JournalLineInput(account="2103", credit=3_000_000),
            ],
            actor=accountant_user,
            idempotency_key="idem-rent-01",
        )
    assert AuditEvent.objects.filter(
        business=business,
        event_type="journal_idempotency_conflict",
        status=AuditEvent.STATUS_REJECTED,
    ).exists()


@pytest.mark.django_db
def test_t12_manual_journal_validation_and_control_accounts(
    business, seeded_coa, fy_1405, accountant_user
):
    """T-12: Unbalanced, zero-line, inactive/non-postable, and P-21 on control accounts rejected."""
    eff_date = jalali_to_gregorian("1405/04/01")

    # 1. Unbalanced entry rejected
    with pytest.raises(ValidationError):
        post_journal_entry(
            business=business,
            effective_date=eff_date,
            description="سند نامتوازن",
            lines=[
                JournalLineInput(account="6102", debit=1_000_000),
                JournalLineInput(account="2103", credit=900_000),
            ],
            actor=accountant_user,
        )

    # 2. Manual P-21 rejected on ALL control accounts (1101, 1102, 1103, 1104, 1106, 2101)
    assert CONTROL_ACCOUNT_CODES == {"1101", "1102", "1103", "1104", "1106", "2101"}
    for ctrl_code in sorted(CONTROL_ACCOUNT_CODES):
        acc = Account.objects.get(business=business, code=ctrl_code)
        with pytest.raises(ValidationError):
            post_journal_entry(
                business=business,
                effective_date=eff_date,
                description=f"تلاش دستی روی {ctrl_code}",
                lines=[
                    JournalLineInput(
                        account=ctrl_code,
                        debit=100_000,
                        dimension_type=acc.control_dimension_type,
                        dimension_id=1,
                    ),
                    JournalLineInput(account="3101", credit=100_000),
                ],
                actor=accountant_user,
            )

    # 3. Non-postable (level 2) and inactive account rejected
    with pytest.raises(ValidationError):
        post_journal_entry(
            business=business,
            effective_date=eff_date,
            description="حساب کل",
            lines=[
                JournalLineInput(account="61", debit=100_000),
                JournalLineInput(account="2103", credit=100_000),
            ],
            actor=accountant_user,
        )
    Account.objects.filter(business=business, code="6108").update(is_active=False)
    with pytest.raises(ValidationError):
        post_journal_entry(
            business=business,
            effective_date=eff_date,
            description="حساب غیرفعال",
            lines=[
                JournalLineInput(account="6108", debit=100_000),
                JournalLineInput(account="2103", credit=100_000),
            ],
            actor=accountant_user,
        )
    Account.objects.filter(business=business, code="6108").update(is_active=True)

    # 4. Zero-amount line rejected
    with pytest.raises(ValidationError):
        post_journal_entry(
            business=business,
            effective_date=eff_date,
            description="ردیف صفر",
            lines=[
                JournalLineInput(account="6102", debit=0, credit=0),
                JournalLineInput(account="2103", credit=100_000),
            ],
            actor=accountant_user,
        )

    # 5. Valid non-control P-21 entry accepted
    entry = post_journal_entry(
        business=business,
        effective_date=eff_date,
        description="ثبت دارایی ثابت با وام",
        lines=[
            JournalLineInput(account="1201", debit=10_000_000),
            JournalLineInput(account="2105", credit=10_000_000),
        ],
        actor=accountant_user,
    )
    assert entry.status == JournalEntry.STATUS_POSTED
    assert entry.number == 1

    # DB CheckConstraint on JournalLine prevents both sides positive or both zero
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            JournalLine.objects.create(
                journal_entry=entry,
                line_no=99,
                account=Account.objects.get(business=business, code="1201"),
                debit=100,
                credit=100,
            )


@pytest.mark.django_db
def test_t13_lock_date_enforcement(
    business, seeded_coa, fy_1405, manager_user, accountant_user
):
    """T-13: lock_date 1405/06/31 rejects 1405/06/31 and accepts 1405/07/01."""
    lock_dt = jalali_to_gregorian("1405/06/31")
    set_lock_date(
        business=business,
        lock_date=lock_dt,
        reason="بستن نیمه اول سال",
        actor=manager_user,
    )
    assert SettingChange.objects.filter(business=business, setting_key="lock_date").exists()

    # On lock_date (1405/06/31) -> rejected
    with pytest.raises(ValidationError):
        post_journal_entry(
            business=business,
            effective_date=jalali_to_gregorian("1405/06/31"),
            description="سند در تاریخ قفل",
            lines=[
                JournalLineInput(account="6107", debit=250_000),
                JournalLineInput(account="2103", credit=250_000),
            ],
            actor=accountant_user,
        )

    # Day after lock_date (1405/07/01) -> accepted
    ok_entry = post_journal_entry(
        business=business,
        effective_date=jalali_to_gregorian("1405/07/01"),
        description="سند اول مهر",
        lines=[
            JournalLineInput(account="6107", debit=250_000),
            JournalLineInput(account="2103", credit=250_000),
        ],
        actor=accountant_user,
    )
    assert ok_entry.status == JournalEntry.STATUS_POSTED


@pytest.mark.django_db
def test_t14_journal_reversal(
    business, seeded_coa, fy_1405, accountant_user, operator_user
):
    """T-14: Full reversal marks original reversed, swaps debit/credit, blocks double reversal & backdated reversal."""
    draft = create_draft_journal_entry(
        business=business,
        effective_date=jalali_to_gregorian("1405/05/10"),
        description="پیش‌نویس هزینه تبلیغات",
        lines=[
            JournalLineInput(account="6107", debit=1_500_000),
            JournalLineInput(account="2103", credit=1_500_000),
        ],
        actor=accountant_user,
    )
    assert draft.number is None

    # Cannot reverse a draft
    with pytest.raises(ValidationError):
        reverse_journal_entry(
            entry=draft,
            effective_date=jalali_to_gregorian("1405/05/11"),
            reason="پیش‌نویس است",
            actor=accountant_user,
        )

    orig = post_journal_entry(
        business=business,
        effective_date=jalali_to_gregorian("1405/05/10"),
        description="هزینه اداری مرداد",
        lines=[
            JournalLineInput(account="6107", debit=1_500_000),
            JournalLineInput(account="2103", credit=1_500_000),
        ],
        actor=accountant_user,
        draft_entry=draft,
    )
    assert orig.number == 1
    orig_lines_snapshot = list(orig.lines.values_list("account_id", "debit", "credit"))

    # Operator cannot reverse
    with pytest.raises(PermissionDenied):
        reverse_journal_entry(
            entry=orig,
            effective_date=jalali_to_gregorian("1405/05/12"),
            reason="تلاش اپراتور",
            actor=operator_user,
        )

    # Reversal before original effective_date rejected
    with pytest.raises(ValidationError):
        reverse_journal_entry(
            entry=orig,
            effective_date=jalali_to_gregorian("1405/05/09"),
            reason="تاریخ ماقبل",
            actor=accountant_user,
        )

    # Valid reversal
    rev = reverse_journal_entry(
        entry=orig,
        effective_date=jalali_to_gregorian("1405/05/12"),
        reason="اصلاح اشتباه ثبت",
        actor=accountant_user,
    )
    orig.refresh_from_db()
    assert orig.status == JournalEntry.STATUS_REVERSED
    assert orig.number == 1
    assert list(orig.lines.values_list("account_id", "debit", "credit")) == orig_lines_snapshot

    assert rev.status == JournalEntry.STATUS_POSTED
    assert rev.entry_role == JournalEntry.ROLE_REVERSAL
    assert rev.reversed_entry_id == orig.id
    assert rev.number == 2
    rev_lines = list(rev.lines.order_by("line_no"))
    assert (rev_lines[0].account.code, rev_lines[0].debit, rev_lines[0].credit) == ("6107", 0, 1_500_000)
    assert (rev_lines[1].account.code, rev_lines[1].debit, rev_lines[1].credit) == ("2103", 1_500_000, 0)

    # Double reversal rejected
    with pytest.raises(ValidationError):
        reverse_journal_entry(
            entry=orig,
            effective_date=jalali_to_gregorian("1405/05/13"),
            reason="تکرار معکوس",
            actor=accountant_user,
        )


@pytest.mark.django_db
def test_ledger_reports_and_ui_views(
    client, business, seeded_coa, fy_1405, manager_user, accountant_user
):
    # Create a draft (must be excluded from reports)
    create_draft_journal_entry(
        business=business,
        effective_date=jalali_to_gregorian("1405/02/01"),
        description="پیش‌نویس خارج از گزارش",
        lines=[
            JournalLineInput(account="6102", debit=999_000),
            JournalLineInput(account="2103", credit=999_000),
        ],
        actor=accountant_user,
    )

    # Entry 1 in Ordibehesht (before Tir)
    post_journal_entry(
        business=business,
        effective_date=jalali_to_gregorian("1405/02/05"),
        description="اجاره اردیبهشت",
        lines=[
            JournalLineInput(account="6102", debit=3_000_000),
            JournalLineInput(account="2103", credit=3_000_000),
        ],
        actor=accountant_user,
    )

    # Entry 2 + Reversal in Tir (nets to zero)
    e2 = post_journal_entry(
        business=business,
        effective_date=jalali_to_gregorian("1405/04/05"),
        description="هزینه اشتباهی تیر",
        lines=[
            JournalLineInput(account="6107", debit=1_000_000),
            JournalLineInput(account="2103", credit=1_000_000),
        ],
        actor=accountant_user,
    )
    reverse_journal_entry(
        entry=e2,
        effective_date=jalali_to_gregorian("1405/04/06"),
        reason="برگشت هزینه اشتباهی",
        actor=accountant_user,
    )

    # General Journal excludes draft
    gj = general_journal_report(fiscal_year=fy_1405)
    assert len(gj["entries"]) == 3
    assert gj["total_debit"] == gj["total_credit"] == 5_000_000

    # Account Turnover for 6102 starting 1405/04/01 -> opening 3_000_000, period 0
    acc_6102 = Account.objects.get(business=business, code="6102")
    turnover = account_turnover_report(
        fiscal_year=fy_1405,
        account=acc_6102,
        date_from=jalali_to_gregorian("1405/04/01"),
        date_to=jalali_to_gregorian("1405/04/31"),
    )
    assert turnover["opening_debit"] == 3_000_000
    assert turnover["period_debit"] == 0
    assert turnover["ending_debit"] == 3_000_000

    # Trial Balance at all 3 levels (6-column, 4-column, 2-column)
    for lvl in (1, 2, 3):
        tb = trial_balance_report(
            fiscal_year=fy_1405,
            level=lvl,
            columns=6,
            date_from=jalali_to_gregorian("1405/04/01"),
            date_to=jalali_to_gregorian("1405/04/31"),
        )
        assert tb["totals"]["opening_debit"] == tb["totals"]["opening_credit"] == 3_000_000
        assert tb["totals"]["period_debit"] == tb["totals"]["period_credit"] == 2_000_000
        assert tb["totals"]["ending_debit"] == tb["totals"]["ending_credit"] == 3_000_000

    # UI smoke checks
    client.force_login(manager_user)
    for url_name in (
        "ledger:coa_list",
        "ledger:fiscal_years",
        "ledger:entry_list",
        "ledger:entry_create",
        "ledger:report_journal",
        "ledger:report_turnover",
        "ledger:report_trial_balance",
    ):
        resp = client.get(reverse(url_name))
        assert resp.status_code == 200
        assert 'dir="rtl"' in resp.content.decode("utf-8")
