"""Batch 5-B: received and issued cheques (چک دریافتی و پرداختی).

Accounts (created on first use, detail by person like 1104/2101):
  1109 «اسناد دریافتنی» — received cheques we still hold
  2106 «اسناد پرداختنی» — our cheques not yet paid by the bank

Posting rules (one ChequeEvent + one journal entry each, source_type "cheque_event"):
  P-27 receive            Dr 1109 (drawer)        / Cr 1104 (drawer)
  P-28 clear (received)   Dr 1101/1102 (box/bank) / Cr 1109 (drawer)      + cash movement in
  P-29 bounce / return    Dr 1104 (drawer)        / Cr 1109 (drawer)
  P-30 endorse            Dr 2101 (supplier)      / Cr 1109 (drawer)
  P-31 endorsed bounce    Dr 1104 (drawer)        / Cr 2101 (supplier)
  P-32 issue              Dr 2101 (payee)         / Cr 2106 (payee)
  P-33 pass (issued)      Dr 2106 (payee)         / Cr 1102 (bank)          + cash movement out
  P-34 bounce (issued)    Dr 2106 (payee)         / Cr 2101 (payee)

Settlement: a received cheque is a customer-side credit source ("cheque_in") while the drawer's
debt is reduced (in hand, cleared or endorsed). An issued cheque — or a received one endorsed to a
supplier — is a supplier-side source ("cheque_out"). When a cheque stops reducing the debt
(bounced, returned, deleted) its settlements are released automatically.
"""
from __future__ import annotations

import datetime
from types import SimpleNamespace
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.commerce.models import Party
from apps.core.locking import acquire_posting_locks
from apps.core.member_limits import check_financial_account_allowed
from apps.core.models import AuditEvent, Business, DocumentCounter, User
from apps.core.permissions import PERM_POST_DOCUMENT, PERM_REVERSE_DOCUMENT
from apps.core.services import record_audit_event, require_business_permission
from apps.core.types import format_jalali, normalize_digits, to_persian_digits
from apps.ledger.models import Account, FiscalYear
from apps.ledger.services import JournalLineInput, post_journal_entry, reverse_journal_entry, verify_source_parity
from apps.treasury.models import Allocation, CashMovement, Cheque, ChequeEvent, FinancialAccount

ACC_CHEQUES_RECEIVABLE = "1109"
ACC_CHEQUES_PAYABLE = "2106"
SOURCE_TYPE = "cheque_event"

C = Cheque
E = ChequeEvent

# Statuses in which the cheque still reduces the drawer's / payee's balance.
IN_SOURCE_STATUSES = {C.ST_IN_HAND, C.ST_CLEARED, C.ST_ENDORSED}
OUT_SOURCE_STATUSES_ISSUED = {C.ST_ISSUED, C.ST_PASSED}
PENDING_STATUSES = {C.ST_IN_HAND, C.ST_ISSUED}

# action -> {kind: {from_status: (event_type, to_status, rule)}}
TRANSITIONS: dict[str, dict[str, dict[str, tuple[str, str, str]]]] = {
    "clear": {
        C.KIND_RECEIVED: {C.ST_IN_HAND: (E.EV_CLEAR, C.ST_CLEARED, "P-28")},
        C.KIND_ISSUED: {C.ST_ISSUED: (E.EV_CLEAR, C.ST_PASSED, "P-33")},
    },
    "bounce": {
        C.KIND_RECEIVED: {
            C.ST_IN_HAND: (E.EV_BOUNCE, C.ST_BOUNCED, "P-29"),
            C.ST_ENDORSED: (E.EV_ENDORSED_BOUNCE, C.ST_BOUNCED, "P-31"),
        },
        C.KIND_ISSUED: {C.ST_ISSUED: (E.EV_BOUNCE, C.ST_BOUNCED, "P-34")},
    },
    "return": {C.KIND_RECEIVED: {C.ST_IN_HAND: (E.EV_RETURN, C.ST_RETURNED, "P-29")}},
    "endorse": {C.KIND_RECEIVED: {C.ST_IN_HAND: (E.EV_ENDORSE, C.ST_ENDORSED, "P-30")}},
}
ACTION_LABELS = {
    "clear": "وصول",
    "bounce": "برگشت خورد",
    "return": "عودت به صاحب چک",
    "endorse": "خرج چک",
}


# --------------------------------------------------------------------------- accounts
def ensure_cheque_accounts(business: Business) -> None:
    """Create 1109 / 2106 once (person detail, so manual entries cannot touch them)."""
    specs = (
        (ACC_CHEQUES_RECEIVABLE, "اسناد دریافتنی (چک‌های دریافتی)", "11", Account.BALANCE_DEBIT),
        (ACC_CHEQUES_PAYABLE, "اسناد پرداختنی (چک‌های پرداختی)", "21", Account.BALANCE_CREDIT),
    )
    for code, name, parent_code, normal in specs:
        acc = Account.objects.filter(business=business, code=code).first()
        if acc is None:
            parent = Account.objects.filter(business=business, code=parent_code).first()
            if parent is None:
                raise ValidationError("جدول حساب‌های این کسب‌وکار هنوز ساخته نشده است.")
            Account.objects.create(
                business=business,
                code=code,
                name=name,
                level=Account.LEVEL_SUBSIDIARY,
                parent=parent,
                normal_balance=normal,
                is_postable=True,
                control_dimension_type=Account.DIM_PARTY,
                is_system=True,
                is_active=True,
            )
        elif acc.control_dimension_type != Account.DIM_PARTY or not acc.is_postable or not acc.is_active:
            raise ValidationError(
                f"حساب {to_persian_digits(code)} پیش‌تر برای کار دیگری ساخته شده است؛ برای ثبت چک باید حساب اسناد باشد."
            )


# --------------------------------------------------------------------------- helpers
def _clean_serial(raw: str) -> str:
    serial = normalize_digits((raw or "").strip()).replace(" ", "")
    if not serial:
        raise ValidationError("شمارهٔ چک را بنویسید.")
    if len(serial) > 32:
        raise ValidationError("شمارهٔ چک بیش از اندازه بلند است.")
    return serial


def _clean_sayad(raw: str) -> str:
    sayad = normalize_digits((raw or "").strip()).replace(" ", "")
    if sayad and (len(sayad) != 16 or not sayad.isdigit()):
        raise ValidationError("شناسهٔ صیاد باید ۱۶ رقم باشد.")
    return sayad


def _open_fiscal_year(business: Business, day: datetime.date) -> FiscalYear:
    if business.lock_date is not None and day <= business.lock_date:
        raise ValidationError("این تاریخ در بازهٔ قفل‌شده است.")
    fy = FiscalYear.objects.filter(business=business, start_date__lte=day, end_date__gte=day).first()
    if fy is None or fy.status != FiscalYear.STATUS_OPEN:
        raise ValidationError("سال مالی باز برای این تاریخ پیدا نشد.")
    return fy


def _party(business: Business, ref) -> Party | None:
    if ref is None or ref == "":
        return None
    if isinstance(ref, Party):
        return ref if ref.business_id == business.id else None
    try:
        return Party.objects.filter(business=business, pk=int(ref)).first()
    except (TypeError, ValueError):
        return None


def _fa(business: Business, ref) -> FinancialAccount | None:
    if ref is None or ref == "":
        return None
    if isinstance(ref, FinancialAccount):
        return ref if ref.business_id == business.id else None
    try:
        return FinancialAccount.objects.filter(business=business, pk=int(ref)).first()
    except (TypeError, ValueError):
        return None


def _gl_for_fa(fa: FinancialAccount) -> tuple[str, str]:
    if fa.account_type == FinancialAccount.TYPE_CASH:
        return "1101", Account.DIM_CASH_ACCOUNT
    return "1102", Account.DIM_BANK_ACCOUNT


def _line(account: str, amount: int, *, debit: bool, desc: str, dim_type: str, dim_id: int, rule: str) -> JournalLineInput:
    return JournalLineInput(
        account=account,
        debit=amount if debit else 0,
        credit=0 if debit else amount,
        description=desc,
        dimension_type=dim_type,
        dimension_id=dim_id,
        rule_code=rule,
    )


def cheque_title(cheque: Cheque) -> str:
    return f"{cheque.get_kind_display()} {to_persian_digits(cheque.serial)}"


def _emit(signal_name: str, cheque: Cheque, party_id: int | None, actor, ip_address) -> None:
    from apps.core import events

    if not party_id:
        return
    doc = SimpleNamespace(pk=cheque.pk, business_id=cheque.business_id, party_id=party_id)
    events.emit_after_commit(getattr(events, signal_name), doc_type="cheque", doc=doc, actor=actor, ip_address=ip_address)


def _negative_guard(fa: FinancialAccount, day: datetime.date, amount: int, confirm_warnings: bool) -> bool:
    """True if the outflow makes the box/bank negative and the user confirmed it."""
    from apps.treasury.services import check_cash_outflow_balance

    chk = check_cash_outflow_balance(
        financial_account=fa, bucket=CashMovement.BUCKET_SETTLED, effective_date=day, outbound_amount=amount
    )
    if not chk["would_go_negative"]:
        return False
    msg = (
        f"ماندهٔ «{fa.name}» در تاریخ {format_jalali(chk['first_negative_date'])} منفی می‌شود "
        f"(کمترین مانده: {chk['min_eod_before']}، مبلغ: {amount})."
    )
    if fa.negative_balance_policy == FinancialAccount.NEG_BLOCK:
        raise ValidationError(msg)
    if not confirm_warnings:
        raise ValidationError(msg + " برای ثبت باید هشدار را تأیید کنید.")
    return True


# --------------------------------------------------------------------------- settlement sources
def source_total(cheque: Cheque, source_type: str) -> tuple[int, Party | None]:
    """(amount this cheque may settle on that side, the person of that side)."""
    if source_type == Allocation.SOURCE_CHEQUE_IN:
        if cheque.kind == C.KIND_RECEIVED and cheque.status in IN_SOURCE_STATUSES:
            return cheque.amount_rial, cheque.party
        return 0, cheque.party if cheque.kind == C.KIND_RECEIVED else None
    if source_type == Allocation.SOURCE_CHEQUE_OUT:
        if cheque.kind == C.KIND_ISSUED:
            return (cheque.amount_rial if cheque.status in OUT_SOURCE_STATUSES_ISSUED else 0), cheque.party
        if cheque.status == C.ST_ENDORSED:
            return cheque.amount_rial, cheque.endorsee
        return 0, cheque.endorsee
    return 0, None


def _used(business_id: int, source_type: str, cheque_id: int) -> int:
    return int(
        Allocation.objects.filter(
            business_id=business_id, source_type=source_type, source_id=cheque_id, status=Allocation.STATUS_ACTIVE
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )


def cheque_source_capacity(business: Business, source_type: str, cheque_id: int) -> tuple[int, Party, str]:
    cheque = Cheque.objects.select_related("party", "endorsee").filter(business=business, pk=cheque_id).first()
    if cheque is None:
        raise ValidationError("چک پیدا نشد.")
    total, party = source_total(cheque, source_type)
    if party is None:
        raise ValidationError("این چک برای تسویه با این شخص قابل استفاده نیست.")
    side = "customer" if source_type == Allocation.SOURCE_CHEQUE_IN else "vendor"
    return max(0, total - _used(business.id, source_type, cheque.id)), party, side


def cheque_source_party_id(business: Business, source_type: str, cheque_id: int) -> int | None:
    row = Cheque.objects.filter(business=business, pk=cheque_id).values("kind", "party_id", "endorsee_id").first()
    if row is None:
        return None
    if source_type == Allocation.SOURCE_CHEQUE_OUT and row["kind"] == C.KIND_RECEIVED:
        return row["endorsee_id"]
    return row["party_id"]


def list_cheque_credit_sources(business: Business, party: Party, side: str, *, up_to_date: Any = None) -> list[dict]:
    """Settlement sources of the person from cheques (same dict shape as allocations.list_party_credit_sources)."""
    if side == "customer":
        qs = Cheque.objects.filter(business=business, kind=C.KIND_RECEIVED, party=party, status__in=IN_SOURCE_STATUSES)
        source_type = Allocation.SOURCE_CHEQUE_IN
        side_label = "چک دریافتی"
    else:
        qs = Cheque.objects.filter(business=business).filter(
            Q(kind=C.KIND_ISSUED, party=party, status__in=OUT_SOURCE_STATUSES_ISSUED)
            | Q(kind=C.KIND_RECEIVED, endorsee=party, status=C.ST_ENDORSED)
        )
        source_type = Allocation.SOURCE_CHEQUE_OUT
        side_label = "چک پرداختی یا خرج‌شده"
    if up_to_date is not None:
        qs = qs.filter(issue_date__lte=up_to_date)
    out: list[dict] = []
    for ch in qs.select_related("party", "endorsee").order_by("issue_date", "id"):
        total, _p = source_total(ch, source_type)
        cap = max(0, total - _used(business.id, source_type, ch.id))
        if cap <= 0:
            continue
        label = cheque_title(ch)
        out.append({
            "effective_date": ch.issue_date,
            "source_type": source_type,
            "source_id": ch.id,
            "party": party,
            "side": side,
            "side_label": side_label,
            "doc_label": ch.get_kind_display(),
            "doc_number": ch.serial,
            "total_amount": ch.amount_rial,
            "allocated_amount": ch.amount_rial - cap,
            "remaining_capacity": cap,
            "label": label,
        })
    return out


def _release_dead_sources(cheque: Cheque, reason: str) -> None:
    """Release settlements of a side on which the cheque no longer settles anything."""
    now = timezone.now()
    for source_type in (Allocation.SOURCE_CHEQUE_IN, Allocation.SOURCE_CHEQUE_OUT):
        total, _p = source_total(cheque, source_type)
        used = _used(cheque.business_id, source_type, cheque.id)
        if used <= total:
            continue
        for alloc in Allocation.objects.filter(
            business_id=cheque.business_id, source_type=source_type, source_id=cheque.id, status=Allocation.STATUS_ACTIVE
        ).order_by("-id"):
            if used <= total:
                break
            alloc.status = Allocation.STATUS_RELEASED
            alloc.released_at = now
            alloc.release_reason = reason
            alloc.save(update_fields=["status", "released_at", "release_reason"])
            used -= alloc.amount_rial


# --------------------------------------------------------------------------- posting
def _event_lines(cheque: Cheque, event_type: str, rule: str, *, fa: FinancialAccount | None, endorsee: Party | None):
    """(journal lines, ar_party, ar_delta, ap_party, ap_delta, cash direction or '')"""
    a = cheque.amount_rial
    p = cheque.party
    desc = f"چک {cheque.serial} — {p.name}"
    party_dim = Account.DIM_PARTY
    if event_type == E.EV_RECEIVE:
        return ([_line(ACC_CHEQUES_RECEIVABLE, a, debit=True, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule),
                 _line("1104", a, debit=False, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule)],
                p, -a, None, 0, "")
    if event_type == E.EV_ISSUE:
        return ([_line("2101", a, debit=True, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule),
                 _line(ACC_CHEQUES_PAYABLE, a, debit=False, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule)],
                None, 0, p, -a, "")
    if event_type == E.EV_CLEAR and cheque.kind == C.KIND_RECEIVED:
        gl, dim = _gl_for_fa(fa)
        return ([_line(gl, a, debit=True, desc=desc, dim_type=dim, dim_id=fa.id, rule=rule),
                 _line(ACC_CHEQUES_RECEIVABLE, a, debit=False, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule)],
                None, 0, None, 0, CashMovement.DIR_IN)
    if event_type == E.EV_CLEAR:
        gl, dim = _gl_for_fa(fa)
        return ([_line(ACC_CHEQUES_PAYABLE, a, debit=True, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule),
                 _line(gl, a, debit=False, desc=desc, dim_type=dim, dim_id=fa.id, rule=rule)],
                None, 0, None, 0, CashMovement.DIR_OUT)
    if event_type in (E.EV_BOUNCE, E.EV_RETURN) and cheque.kind == C.KIND_RECEIVED:
        return ([_line("1104", a, debit=True, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule),
                 _line(ACC_CHEQUES_RECEIVABLE, a, debit=False, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule)],
                p, a, None, 0, "")
    if event_type == E.EV_BOUNCE:
        return ([_line(ACC_CHEQUES_PAYABLE, a, debit=True, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule),
                 _line("2101", a, debit=False, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule)],
                None, 0, p, a, "")
    if event_type == E.EV_ENDORSE:
        return ([_line("2101", a, debit=True, desc=f"{desc} — خرج نزد {endorsee.name}", dim_type=party_dim, dim_id=endorsee.id, rule=rule),
                 _line(ACC_CHEQUES_RECEIVABLE, a, debit=False, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule)],
                None, 0, endorsee, -a, "")
    if event_type == E.EV_ENDORSED_BOUNCE:
        e = cheque.endorsee
        return ([_line("1104", a, debit=True, desc=desc, dim_type=party_dim, dim_id=p.id, rule=rule),
                 _line("2101", a, debit=False, desc=f"{desc} — برگشت از {e.name}", dim_type=party_dim, dim_id=e.id, rule=rule)],
                p, a, e, a, "")
    raise ValidationError("رویداد چک نامعتبر است.")


def _post_event(
    *,
    cheque: Cheque,
    event_type: str,
    rule: str,
    to_status: str,
    effective_date: datetime.date,
    actor: User,
    fa: FinancialAccount | None = None,
    endorsee: Party | None = None,
    description: str = "",
    ip_address: str | None = None,
) -> ChequeEvent:
    """Inside an atomic block with locks held: event row, journal entry, cash movement, status."""
    business = cheque.business
    lines, ar_party, ar_delta, ap_party, ap_delta, cash_dir = _event_lines(
        cheque, event_type, rule, fa=fa, endorsee=endorsee
    )
    event = ChequeEvent.objects.create(
        business=business,
        cheque=cheque,
        event_type=event_type,
        effective_date=effective_date,
        from_status=cheque.status if event_type not in (E.EV_RECEIVE, E.EV_ISSUE) else "",
        to_status=to_status,
        financial_account=fa,
        ar_party=ar_party,
        ar_delta=ar_delta,
        ap_party=ap_party,
        ap_delta=ap_delta,
        status=E.STATUS_DRAFT,
        description=(description or "").strip()[:255],
        created_by=actor,
    )
    if cash_dir:
        CashMovement.objects.create(
            business=business,
            financial_account=fa,
            bucket=CashMovement.BUCKET_SETTLED,
            effective_date=effective_date,
            direction=cash_dir,
            amount_rial=cheque.amount_rial,
            method=CashMovement.METHOD_OTHER,
            source_type=SOURCE_TYPE,
            source_id=event.id,
            source_line_id=1,
        )
    label = dict(E.EVENT_CHOICES)[event_type]
    je = post_journal_entry(
        business=business,
        effective_date=effective_date,
        description=f"{label} — {cheque_title(cheque)} — {cheque.party.name}",
        lines=lines,
        actor=actor,
        source_type=SOURCE_TYPE,
        source_id=event.id,
        rule_code=rule,
        is_manual=False,
        ip_address=ip_address,
    )
    event.journal_entry = je
    event.status = E.STATUS_POSTED
    event.save(update_fields=["journal_entry", "status"])
    cheque.status = to_status
    update = ["status"]
    if event_type == E.EV_ENDORSE:
        cheque.endorsee = endorsee
        update.append("endorsee")
    if event_type == E.EV_CLEAR and cheque.kind == C.KIND_RECEIVED:
        cheque.financial_account = fa
        update.append("financial_account")
    cheque.save(update_fields=update)
    verify_source_parity(business, SOURCE_TYPE, event.id)
    return event


def register_cheque(
    *,
    business: Business,
    kind: str,
    party: Party | int,
    amount_rial: int,
    serial: str,
    due_date: datetime.date,
    effective_date: datetime.date,
    actor: User,
    sayad_id: str = "",
    bank_name: str = "",
    financial_account: FinancialAccount | int | None = None,
    description: str = "",
    idempotency_key: str | None = None,
    ip_address: str | None = None,
) -> Cheque:
    """Receive a customer's cheque (P-27) or issue one of ours (P-32)."""
    require_business_permission(
        actor, business, PERM_POST_DOCUMENT, resource_type="Cheque", ip_address=ip_address, action_label="register_cheque"
    )
    clean_idem = (idempotency_key or "").strip() or None
    if clean_idem:
        done = Cheque.objects.filter(business=business, idempotency_key=clean_idem).first()
        if done is not None:
            # Review 2026-12-13 (T-11): the same key with other content is an
            # error, not a silent «already done».
            party_id = party.pk if isinstance(party, Party) else party
            if (done.kind, done.party_id, done.amount_rial, done.serial.strip(), done.due_date) != (
                kind, party_id, amount_rial, (serial or "").strip(), due_date
            ):
                raise ValidationError("کلید یکتایی تکراری با محتوای متفاوت ارسال شده است.")
            return done
    try:
        if kind not in (C.KIND_RECEIVED, C.KIND_ISSUED):
            raise ValidationError("نوع چک نامعتبر است.")
        if isinstance(amount_rial, (float, bool)) or not isinstance(amount_rial, int):
            raise TypeError("amount_rial must be integer Rials")
        if amount_rial <= 0:
            raise ValidationError("مبلغ چک باید بیشتر از صفر باشد.")
        party_obj = _party(business, party)
        if party_obj is None or not party_obj.is_active:
            raise ValidationError("شخص را انتخاب کنید.")
        if kind == C.KIND_ISSUED and party_obj.is_system:
            raise ValidationError("برای چک پرداختی، شخص مشخصی را انتخاب کنید.")
        if not isinstance(due_date, datetime.date):
            raise ValidationError("تاریخ سررسید را بنویسید.")
        clean_serial = _clean_serial(serial)
        clean_sayad = _clean_sayad(sayad_id)
        fa = _fa(business, financial_account)
        if kind == C.KIND_ISSUED:
            if fa is None or not fa.is_active or fa.account_type != FinancialAccount.TYPE_BANK:
                raise ValidationError("حساب بانکی صاحب دسته‌چک را انتخاب کنید.")
            check_financial_account_allowed(actor, business, fa)
        else:
            fa = None
        fy = _open_fiscal_year(business, effective_date)
        ensure_cheque_accounts(business)

        with transaction.atomic():
            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=fy.id,
                financial_account_ids=[fa.id] if fa else [],
                party_ids=[party_obj.id],
            )
            cheque = Cheque.objects.create(
                business=business,
                fiscal_year=fy,
                kind=kind,
                number=None,
                serial=clean_serial,
                sayad_id=clean_sayad,
                bank_name=(bank_name or "").strip()[:80],
                issue_date=effective_date,
                due_date=due_date,
                amount_rial=amount_rial,
                party=party_obj,
                financial_account=fa,
                status=C.ST_IN_HAND if kind == C.KIND_RECEIVED else C.ST_ISSUED,
                description=(description or "").strip(),
                idempotency_key=clean_idem,
                created_by=actor,
            )
            from apps.commerce.services import mark_party_role

            mark_party_role(party_obj, customer=kind == C.KIND_RECEIVED, vendor=kind == C.KIND_ISSUED)
            if kind == C.KIND_RECEIVED:
                _post_event(cheque=cheque, event_type=E.EV_RECEIVE, rule="P-27", to_status=C.ST_IN_HAND,
                            effective_date=effective_date, actor=actor, description=description, ip_address=ip_address)
            else:
                _post_event(cheque=cheque, event_type=E.EV_ISSUE, rule="P-32", to_status=C.ST_ISSUED,
                            effective_date=effective_date, actor=actor, fa=fa, description=description,
                            ip_address=ip_address)
            cheque.number = DocumentCounter.next_number(business.id, f"cheque_{kind}", fy.id)
            cheque.save(update_fields=["number"])
            from apps.core.reminders import set_reminder

            set_reminder(business=business, doc_type="cheque", doc_id=cheque.id, due_date=due_date, days_before=2, actor=actor)
            record_audit_event(
                event_type="cheque_posted",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="Cheque",
                resource_id=str(cheque.pk),
                details={"kind": kind, "number": cheque.number, "serial": clean_serial, "amount_rial": amount_rial},
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(
            event_type="cheque_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="Cheque",
            details={"kind": kind, "error": str(exc)},
            ip_address=ip_address,
        )
        raise
    _emit("document_posted", cheque, cheque.party_id, actor, ip_address)
    return cheque


def allowed_actions(cheque: Cheque) -> list[str]:
    return [action for action, by_kind in TRANSITIONS.items() if cheque.status in by_kind.get(cheque.kind, {})]


def change_cheque_status(
    *,
    cheque: Cheque,
    action: str,
    effective_date: datetime.date,
    actor: User,
    financial_account: FinancialAccount | int | None = None,
    endorsee: Party | int | None = None,
    description: str = "",
    confirm_warnings: bool = False,
    ip_address: str | None = None,
) -> ChequeEvent:
    """Clear / bounce / return / endorse a cheque (P-28 … P-31, P-33, P-34)."""
    business = cheque.business
    require_business_permission(
        actor, business, PERM_POST_DOCUMENT, resource_type="Cheque", resource_id=str(cheque.pk),
        ip_address=ip_address, action_label=f"change_cheque_status:{action}",
    )
    try:
        by_kind = TRANSITIONS.get(action, {}).get(cheque.kind, {})
        if cheque.status not in by_kind:
            raise ValidationError("این کار برای چک در وضعیت فعلی ممکن نیست.")
        if effective_date < cheque.issue_date:
            raise ValidationError("تاریخ نمی‌تواند پیش از تاریخ ثبت چک باشد.")
        _open_fiscal_year(business, effective_date)
        fa = None
        endorsee_obj = None
        if action == "clear":
            fa = cheque.financial_account if cheque.kind == C.KIND_ISSUED else _fa(business, financial_account)
            if fa is None or not fa.is_active:
                raise ValidationError("حساب بانکی یا صندوقی را که چک به آن وصول شد انتخاب کنید.")
            if cheque.kind == C.KIND_ISSUED and fa.account_type != FinancialAccount.TYPE_BANK:
                raise ValidationError("چک پرداختی فقط از حساب بانکی پاس می‌شود.")
            check_financial_account_allowed(actor, business, fa)
        if action == "endorse":
            endorsee_obj = _party(business, endorsee)
            if endorsee_obj is None or not endorsee_obj.is_active or endorsee_obj.is_system:
                raise ValidationError("شخصی را که چک به او داده می‌شود انتخاب کنید.")
            if endorsee_obj.id == cheque.party_id:
                raise ValidationError("برای پس دادن چک به صاحبش «عودت به صاحب چک» را بزنید.")
        party_ids = {cheque.party_id}
        for pid in (cheque.endorsee_id, endorsee_obj.id if endorsee_obj else None):
            if pid:
                party_ids.add(pid)

        with transaction.atomic():
            acquire_posting_locks(
                business_id=business.id,
                financial_account_ids=[fa.id] if fa else [],
                party_ids=sorted(party_ids),
            )
            locked = Cheque.objects.select_for_update(of=("self",)).select_related("party", "endorsee", "financial_account", "business").get(pk=cheque.pk)
            by_kind = TRANSITIONS[action][locked.kind]
            if locked.status not in by_kind:
                raise ValidationError("وضعیت چک در این فاصله عوض شده است؛ صفحه را دوباره باز کنید.")
            event_type, to_status, rule = by_kind[locked.status]
            negative = False
            if fa is not None and locked.kind == C.KIND_ISSUED:
                fa = FinancialAccount.objects.get(pk=fa.pk)
                negative = _negative_guard(fa, effective_date, locked.amount_rial, confirm_warnings)
            if endorsee_obj is not None:
                from apps.commerce.services import mark_party_role

                mark_party_role(endorsee_obj, customer=False, vendor=True)
            event = _post_event(
                cheque=locked, event_type=event_type, rule=rule, to_status=to_status, effective_date=effective_date,
                actor=actor, fa=fa, endorsee=endorsee_obj, description=description, ip_address=ip_address,
            )
            _release_dead_sources(locked, f"{dict(E.EVENT_CHOICES)[event_type]} — {cheque_title(locked)}")
            if to_status not in PENDING_STATUSES:
                from apps.core.reminders import set_reminder

                set_reminder(business=business, doc_type="cheque", doc_id=locked.id, due_date=None)
            record_audit_event(
                event_type="cheque_status_changed",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="Cheque",
                resource_id=str(locked.pk),
                flags=["negative_cash"] if negative else [],
                details={"event": event_type, "to": to_status, "journal_number": event.journal_entry.number},
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(
            event_type="cheque_status_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="Cheque",
            resource_id=str(cheque.pk),
            details={"action": action, "error": str(exc)},
            ip_address=ip_address,
        )
        raise
    cheque.refresh_from_db()
    # Automatic settlement (if switched on) follows the people whose balance changed.
    if event.event_type in (E.EV_BOUNCE, E.EV_RETURN, E.EV_ENDORSED_BOUNCE):
        _emit("document_voided", cheque, cheque.party_id, actor, ip_address)
    if event.event_type == E.EV_ENDORSED_BOUNCE:
        _emit("document_voided", cheque, cheque.endorsee_id, actor, ip_address)
    if event.event_type == E.EV_ENDORSE:
        _emit("document_posted", cheque, cheque.endorsee_id, actor, ip_address)
    return event


def undo_last_cheque_event(
    *,
    cheque: Cheque,
    effective_date: datetime.date,
    reason: str,
    actor: User,
    confirm_warnings: bool = False,
    ip_address: str | None = None,
) -> Cheque:
    """«حذف آخرین تغییر»: reverse the latest event with its own date; the first one deletes the cheque."""
    business = cheque.business
    require_business_permission(
        actor, business, PERM_REVERSE_DOCUMENT, resource_type="Cheque", resource_id=str(cheque.pk),
        ip_address=ip_address, action_label="undo_cheque_event",
    )
    clean_reason = (reason or "").strip() or "حذف توسط کاربر"
    try:
        last = cheque.events.filter(status=E.STATUS_POSTED).order_by("-id").first()
        if last is None:
            raise ValidationError("تغییری برای حذف نمانده است.")
        if effective_date < last.effective_date:
            effective_date = last.effective_date
        if business.lock_date is not None and effective_date <= business.lock_date:
            raise ValidationError("این تاریخ در بازهٔ قفل‌شده است.")
        movements = list(CashMovement.objects.filter(business=business, source_type=SOURCE_TYPE, source_id=last.id))
        fa_ids = sorted({mv.financial_account_id for mv in movements})
        party_ids = sorted({pid for pid in (cheque.party_id, cheque.endorsee_id, last.ar_party_id, last.ap_party_id) if pid})

        with transaction.atomic():
            acquire_posting_locks(business_id=business.id, financial_account_ids=fa_ids, party_ids=party_ids)
            locked = Cheque.objects.select_for_update(of=("self",)).select_related("party", "endorsee", "business").get(pk=cheque.pk)
            event = ChequeEvent.objects.select_related("journal_entry").get(pk=last.pk)
            newest = locked.events.filter(status=E.STATUS_POSTED).order_by("-id").first()
            if newest is None or newest.pk != event.pk:
                raise ValidationError("چک در این فاصله تغییر کرده است؛ صفحه را دوباره باز کنید.")
            negative = False
            for mv in movements:
                opposite = CashMovement.DIR_OUT if mv.direction == CashMovement.DIR_IN else CashMovement.DIR_IN
                fa = FinancialAccount.objects.get(pk=mv.financial_account_id)
                if opposite == CashMovement.DIR_OUT:
                    negative = _negative_guard(fa, effective_date, mv.amount_rial, confirm_warnings) or negative
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=mv.bucket,
                    effective_date=effective_date,
                    direction=opposite,
                    amount_rial=mv.amount_rial,
                    method=mv.method,
                    source_type=f"{SOURCE_TYPE}_reversal",
                    source_id=event.id,
                    source_line_id=mv.id,
                )
            reverse_journal_entry(
                entry=event.journal_entry,
                effective_date=effective_date,
                reason=clean_reason,
                actor=actor,
                ip_address=ip_address,
                _domain_call=True,
            )
            event.status = E.STATUS_REVERSED
            event.reversal_date = effective_date
            event.save(update_fields=["status", "reversal_date"])
            update = ["status"]
            locked.status = event.from_status or C.ST_DELETED
            if event.event_type == E.EV_ENDORSE:
                locked.endorsee = None
                update.append("endorsee")
            if event.event_type == E.EV_CLEAR and locked.kind == C.KIND_RECEIVED:
                locked.financial_account = None
                update.append("financial_account")
            locked.save(update_fields=update)
            _release_dead_sources(locked, f"حذف {dict(E.EVENT_CHOICES)[event.event_type]} — {cheque_title(locked)}")
            from apps.core.reminders import set_reminder

            set_reminder(
                business=business, doc_type="cheque", doc_id=locked.id,
                due_date=locked.due_date if locked.status in PENDING_STATUSES else None, actor=actor,
            )
            verify_source_parity(business, SOURCE_TYPE, event.id)
            record_audit_event(
                event_type="cheque_reversed",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="Cheque",
                resource_id=str(locked.pk),
                flags=["negative_cash"] if negative else [],
                details={"event": event.event_type, "reason": clean_reason, "status": locked.status},
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(
            event_type="cheque_reverse_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="Cheque",
            resource_id=str(cheque.pk),
            details={"error": str(exc)},
            ip_address=ip_address,
        )
        raise
    cheque.refresh_from_db()
    for pid in party_ids:
        _emit("document_voided", cheque, pid, actor, ip_address)
    return cheque


# --------------------------------------------------------------------------- reports / checks
def _active_events_q(end: datetime.date | None) -> Q:
    if end is None:
        return Q(status=E.STATUS_POSTED)
    return Q(status=E.STATUS_POSTED, effective_date__lte=end) | Q(
        status=E.STATUS_REVERSED, effective_date__lte=end, reversal_date__gt=end
    )


def cheque_party_totals(business: Business, end: datetime.date | None = None) -> tuple[dict[int, int], dict[int, int]]:
    """Effect of cheques on each person's receivable (1104) and payable (2101), as of `end` (None = now)."""
    ar: dict[int, int] = {}
    ap: dict[int, int] = {}
    qs = ChequeEvent.objects.filter(_active_events_q(end), business=business)
    for row in qs.filter(ar_party__isnull=False).values("ar_party_id").annotate(t=Sum("ar_delta")):
        ar[row["ar_party_id"]] = ar.get(row["ar_party_id"], 0) + int(row["t"] or 0)
    for row in qs.filter(ap_party__isnull=False).values("ap_party_id").annotate(t=Sum("ap_delta")):
        ap[row["ap_party_id"]] = ap.get(row["ap_party_id"], 0) + int(row["t"] or 0)
    return ar, ap


def cheque_statement_events(business: Business, party: Party, up_to_date: datetime.date) -> list[dict]:
    """Rows for the person's statement (same shape as reporting.services._party_chronological_events)."""
    rows: list[dict] = []
    qs = (
        ChequeEvent.objects.filter(business=business, effective_date__lte=up_to_date)
        .filter(status__in=(E.STATUS_POSTED, E.STATUS_REVERSED))
        .filter(Q(ar_party=party) | Q(ap_party=party))
        .select_related("cheque")
        .order_by("effective_date", "id")
    )
    for ev in qs:
        ar = ev.ar_delta if ev.ar_party_id == party.id else 0
        ap = ev.ap_delta if ev.ap_party_id == party.id else 0
        if not ar and not ap:
            continue
        debit = max(0, ar) + max(0, -ap)
        credit = max(0, -ar) + max(0, ap)
        label = dict(E.EVENT_CHOICES)[ev.event_type]
        ch = ev.cheque
        base = {
            "sort_order": 5,
            "doc_id": ch.id,
            "doc_type": "cheque",
            "doc_number": str(ch.number or ch.id),
        }
        desc = f"{ch.get_kind_display()} {ch.serial} — سررسید {format_jalali(ch.due_date)}"
        rows.append({**base, "effective_date": ev.effective_date, "doc_label": label, "description": desc,
                     "ar_delta": ar, "ap_delta": ap, "debit": debit, "credit": credit})
        if ev.status == E.STATUS_REVERSED and ev.reversal_date is not None and ev.reversal_date <= up_to_date:
            rows.append({**base, "effective_date": ev.reversal_date, "doc_label": f"حذف {label}", "description": desc,
                         "ar_delta": -ar, "ap_delta": -ap, "debit": credit, "credit": debit})
    return rows


def cheque_gl_expectations(business: Business) -> dict[tuple[str, int], int]:
    """What 1109 / 2106 must hold per person right now (for check_integrity)."""
    out: dict[tuple[str, int], int] = {}
    for row in (
        Cheque.objects.filter(business=business, kind=C.KIND_RECEIVED, status=C.ST_IN_HAND)
        .values("party_id").annotate(t=Sum("amount_rial"))
    ):
        out[(ACC_CHEQUES_RECEIVABLE, row["party_id"])] = int(row["t"] or 0)
    for row in (
        Cheque.objects.filter(business=business, kind=C.KIND_ISSUED, status=C.ST_ISSUED)
        .values("party_id").annotate(t=Sum("amount_rial"))
    ):
        out[(ACC_CHEQUES_PAYABLE, row["party_id"])] = int(row["t"] or 0)
    return out


def source_capacity_cap(business: Business, source_type: str, cheque_id: int) -> int:
    """Upper bound of active settlements of a cheque source (for check_integrity Inv-7)."""
    cheque = Cheque.objects.filter(business=business, pk=cheque_id).first()
    if cheque is None:
        return 0
    return source_total(cheque, source_type)[0]
