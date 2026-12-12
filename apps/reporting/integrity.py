"""Financial invariant checker & per-source parity assertions (Fix-00)."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import Q, Sum

from apps.commerce.models import Invoice, OpeningPartyBalance, Party
from apps.core.models import Business
from apps.inventory.models import Item, StockBalance, StockMovement, Warehouse
from apps.inventory.services import rebuild_stock_balance
from apps.ledger.models import Account, JournalEntry, JournalLine
from apps.treasury.models import (
    Allocation,
    CashMovement,
    CashTransaction,
    FinancialAccount,
    PartyAdjustment,
)

FINALIZED_STATUSES = (JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED)


def _canonical_source(source_type: str, source_id: int) -> tuple[str, int]:
    """Normalize primary & reversal source_type pairs to a single logical source key."""
    if source_type.startswith("invoice_") and source_type.endswith("_reversal"):
        return source_type[: -len("_reversal")], source_id
    if source_type == "opening_batch_reversal":
        return "opening_batch", source_id
    if source_type == "stock_count_reversal":
        return "stock_count", source_id
    if source_type == "production_order_reversal":
        return "production_order", source_id
    if source_type == "payroll_payment_reversal":
        return "payroll_payment", source_id
    if source_type == "cheque_event_reversal":
        return "cheque_event", source_id
    if source_type in ("cash_tx", "cash_tx_reversal") or source_type.startswith("cash_tx_"):
        return "cash_tx", source_id
    if source_type.startswith("stock_transfer"):
        # Batch 5-C3: the out side, the in side and their reversals are one transfer slip.
        return "stock_transfer", source_id
    return source_type, source_id


def _je_source_filter(canonical_type: str, source_id: int) -> Q:
    if canonical_type == "cash_tx":
        return Q(journal_entry__source_type__startswith="cash_tx_", journal_entry__source_id=source_id)
    return Q(journal_entry__source_type=canonical_type, journal_entry__source_id=source_id)


def _sm_source_filter(canonical_type: str, source_id: int) -> Q:
    if canonical_type == "stock_transfer":
        return Q(source_type__startswith="stock_transfer", source_id=source_id)
    return Q(
        source_type__in=(canonical_type, f"{canonical_type}_reversal"),
        source_id=source_id,
    )


def _cm_source_filter(canonical_type: str, source_id: int) -> Q:
    if canonical_type == "cash_tx":
        return Q(source_type__in=("cash_tx", "cash_tx_reversal"), source_id=source_id)
    return Q(source_type__in=(canonical_type, f"{canonical_type}_reversal"), source_id=source_id)


def assert_source_parity(
    source_type: str,
    source_id: int,
    *,
    business: Business | None = None,
) -> None:
    """Invariant 5: Verify 1106/1101/1102/1103 JournalLine sums equal StockMovement/CashMovement for source."""
    if not source_type or source_id is None:
        return

    canon_type, canon_id = _canonical_source(source_type, source_id)
    biz_filter = Q(business=business) if business is not None else Q()
    je_biz_filter = Q(journal_entry__business=business) if business is not None else Q()

    # 1. Inventory (1106) parity per item
    gl_1106: dict[int | None, int] = defaultdict(int)
    for row in (
        JournalLine.objects.filter(
            je_biz_filter,
            _je_source_filter(canon_type, canon_id),
            journal_entry__status__in=FINALIZED_STATUSES,
            account__code="1106",
        )
        .values("dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    ):
        gl_1106[row["dimension_id"]] += int(row["d"] or 0) - int(row["c"] or 0)

    mv_1106: dict[int | None, int] = defaultdict(int)
    for row in (
        StockMovement.objects.filter(biz_filter, _sm_source_filter(canon_type, canon_id))
        .values("item_id", "direction")
        .annotate(v=Sum("value_rial"))
    ):
        val = int(row["v"] or 0)
        mv_1106[row["item_id"]] += val if row["direction"] == StockMovement.DIR_IN else -val

    all_items = set(gl_1106.keys()) | set(mv_1106.keys())
    for item_id in all_items:
        if gl_1106.get(item_id, 0) != mv_1106.get(item_id, 0):
            raise ValidationError(
                f"عدم انطباق مبدأ {canon_type}#{canon_id} روی موجودی کالای {item_id}: "
                f"دفتر کل={gl_1106.get(item_id, 0)}، حرکت انبار={mv_1106.get(item_id, 0)}"
            )

    # 2. Cash/Bank/In-Transit (1101/1102/1103) parity per financial_account & bucket
    gl_cash: dict[tuple[str, int | None], int] = defaultdict(int)
    for row in (
        JournalLine.objects.filter(
            je_biz_filter,
            _je_source_filter(canon_type, canon_id),
            journal_entry__status__in=FINALIZED_STATUSES,
            account__code__in=("1101", "1102", "1103"),
        )
        .values("account__code", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    ):
        bucket = (
            CashMovement.BUCKET_IN_TRANSIT
            if row["account__code"] == "1103"
            else CashMovement.BUCKET_SETTLED
        )
        gl_cash[(bucket, row["dimension_id"])] += int(row["d"] or 0) - int(row["c"] or 0)

    mv_cash: dict[tuple[str, int | None], int] = defaultdict(int)
    for row in (
        CashMovement.objects.filter(biz_filter, _cm_source_filter(canon_type, canon_id))
        .values("bucket", "financial_account_id", "direction")
        .annotate(v=Sum("amount_rial"))
    ):
        val = int(row["v"] or 0)
        mv_cash[(row["bucket"], row["financial_account_id"])] += (
            val if row["direction"] == CashMovement.DIR_IN else -val
        )

    for key in set(gl_cash.keys()) | set(mv_cash.keys()):
        if gl_cash.get(key, 0) != mv_cash.get(key, 0):
            raise ValidationError(
                f"عدم انطباق مبدأ {canon_type}#{canon_id} روی وجه {key}: "
                f"دفتر کل={gl_cash.get(key, 0)}، گردش وجه={mv_cash.get(key, 0)}"
            )


def check_integrity(business: Business) -> list[str]:
    """Check all 7 Fix-00 financial invariants for a Business; returns [] when healthy."""
    errors: list[str] = []

    # Invariant 1: Every posted/reversed JournalEntry is balanced (debit == credit > 0)
    entries = list(
        JournalEntry.objects.filter(business=business, status__in=FINALIZED_STATUSES).order_by("id")
    )
    line_sums = {
        row["journal_entry_id"]: (int(row["d"] or 0), int(row["c"] or 0))
        for row in JournalLine.objects.filter(journal_entry__business=business)
        .values("journal_entry_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    }
    for je in entries:
        d, c = line_sums.get(je.id, (0, 0))
        if d <= 0 or d != c:
            errors.append(
                f"[Inv-1] سند #{je.id} (شماره {je.number}) نامتوازن است: بد={d}، بس={c}"
            )

    # Non-P-20 GL lines (note: P-18 has rule_code='P-18', P-20 has rule_code='P-20' / source_type='fiscal_year_open')
    non_p20_lines = JournalLine.objects.filter(
        journal_entry__business=business,
        journal_entry__status__in=FINALIZED_STATUSES,
    ).exclude(journal_entry__rule_code="P-20")

    # Invariant 2: Per-item 1106 GL (non-P-20) == StockMovement == StockBalance.value_rial
    gl_item_map: dict[int, int] = defaultdict(int)
    for row in (
        non_p20_lines.filter(account__code="1106")
        .values("dimension_type", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    ):
        net = int(row["d"] or 0) - int(row["c"] or 0)
        if row["dimension_type"] != Account.DIM_ITEM or row["dimension_id"] is None:
            if net != 0:
                errors.append(f"[Inv-2] ردیف 1106 بدون تفصیلی کالا با مانده {net}")
        else:
            gl_item_map[row["dimension_id"]] += net

    mv_item_map: dict[int, int] = defaultdict(int)
    for row in (
        StockMovement.objects.filter(business=business)
        .values("item_id", "direction")
        .annotate(v=Sum("value_rial"))
    ):
        v = int(row["v"] or 0)
        mv_item_map[row["item_id"]] += v if row["direction"] == StockMovement.DIR_IN else -v

    bal_item_map: dict[int, int] = defaultdict(int)
    for row in (
        StockBalance.objects.filter(business=business)
        .values("item_id")
        .annotate(v=Sum("value_rial"))
    ):
        bal_item_map[row["item_id"]] = int(row["v"] or 0)

    goods_ids = set(
        Item.objects.filter(business=business, item_type=Item.TYPE_GOODS).values_list("id", flat=True)
    )
    for item_id in sorted(goods_ids | set(gl_item_map.keys()) | set(mv_item_map.keys()) | set(bal_item_map.keys())):
        gl_v = gl_item_map.get(item_id, 0)
        mv_v = mv_item_map.get(item_id, 0)
        bal_v = bal_item_map.get(item_id, 0)
        if not (gl_v == mv_v == bal_v):
            errors.append(
                f"[Inv-2] عدم انطباق موجودی کالای #{item_id}: کل(1106)={gl_v}، حرکت={mv_v}، مانده={bal_v}"
            )

    # Invariant 3: Per-FinancialAccount 1101/1102/1103 GL (non-P-20) == CashMovement
    gl_fa_settled: dict[int, int] = defaultdict(int)
    for row in (
        non_p20_lines.filter(account__code__in=("1101", "1102"))
        .values("dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    ):
        if row["dimension_id"] is not None:
            gl_fa_settled[row["dimension_id"]] += int(row["d"] or 0) - int(row["c"] or 0)

    gl_fa_transit: dict[int, int] = defaultdict(int)
    for row in (
        non_p20_lines.filter(account__code="1103")
        .values("dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    ):
        if row["dimension_id"] is not None:
            gl_fa_transit[row["dimension_id"]] += int(row["d"] or 0) - int(row["c"] or 0)

    mv_fa_settled: dict[int, int] = defaultdict(int)
    mv_fa_transit: dict[int, int] = defaultdict(int)
    for row in (
        CashMovement.objects.filter(business=business)
        .values("financial_account_id", "bucket", "direction")
        .annotate(v=Sum("amount_rial"))
    ):
        v = int(row["v"] or 0)
        signed_v = v if row["direction"] == CashMovement.DIR_IN else -v
        if row["bucket"] == CashMovement.BUCKET_IN_TRANSIT:
            mv_fa_transit[row["financial_account_id"]] += signed_v
        else:
            mv_fa_settled[row["financial_account_id"]] += signed_v

    fa_ids = set(FinancialAccount.objects.filter(business=business).values_list("id", flat=True))
    for fid in sorted(fa_ids | set(gl_fa_settled.keys()) | set(gl_fa_transit.keys())):
        if gl_fa_settled.get(fid, 0) != mv_fa_settled.get(fid, 0):
            errors.append(
                f"[Inv-3] عدم انطباق حساب مالی #{fid} (قطعی): کل={gl_fa_settled.get(fid, 0)}، گردش={mv_fa_settled.get(fid, 0)}"
            )
        if gl_fa_transit.get(fid, 0) != mv_fa_transit.get(fid, 0):
            errors.append(
                f"[Inv-3] عدم انطباق حساب مالی #{fid} (در راه): کل={gl_fa_transit.get(fid, 0)}، گردش={mv_fa_transit.get(fid, 0)}"
            )

    # Invariant 4: Per-Party 1104/2101 GL (non-P-20) == document subledger balances
    gl_ar: dict[int, int] = defaultdict(int)
    for row in (
        non_p20_lines.filter(account__code="1104")
        .values("dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    ):
        if row["dimension_id"] is not None:
            gl_ar[row["dimension_id"]] += int(row["d"] or 0) - int(row["c"] or 0)

    gl_ap: dict[int, int] = defaultdict(int)
    for row in (
        non_p20_lines.filter(account__code="2101")
        .values("dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    ):
        if row["dimension_id"] is not None:
            gl_ap[row["dimension_id"]] += int(row["c"] or 0) - int(row["d"] or 0)

    doc_ar: dict[int, int] = defaultdict(int)
    doc_ap: dict[int, int] = defaultdict(int)
    for opb in OpeningPartyBalance.objects.filter(
        business=business, status=OpeningPartyBalance.STATUS_POSTED
    ):
        if opb.account_code == OpeningPartyBalance.ACC_AR:
            doc_ar[opb.party_id] += (
                opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_DEBIT else -opb.amount_rial
            )
        else:
            doc_ap[opb.party_id] += (
                opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_CREDIT else -opb.amount_rial
            )

    for row in (
        Invoice.objects.filter(business=business, status=Invoice.STATUS_POSTED)
        .values("party_id", "invoice_type")
        .annotate(total=Sum("net_total_rial"))
    ):
        amt = int(row["total"] or 0)
        t = row["invoice_type"]
        if t == Invoice.TYPE_SALES:
            doc_ar[row["party_id"]] += amt
        elif t == Invoice.TYPE_SALES_RETURN:
            doc_ar[row["party_id"]] -= amt
        elif t == Invoice.TYPE_PURCHASE:
            doc_ap[row["party_id"]] += amt
        elif t == Invoice.TYPE_PURCHASE_RETURN:
            doc_ap[row["party_id"]] -= amt

    for row in (
        CashTransaction.objects.filter(
            business=business,
            status=CashTransaction.STATUS_POSTED,
            party__isnull=False,
        )
        .values("party_id", "tx_type")
        .annotate(total=Sum("amount_rial"))
    ):
        amt = int(row["total"] or 0)
        t = row["tx_type"]
        if t == CashTransaction.TX_RECEIPT:
            doc_ar[row["party_id"]] -= amt
        elif t == CashTransaction.TX_CUSTOMER_REFUND:
            doc_ar[row["party_id"]] += amt
        elif t == CashTransaction.TX_PAYMENT:
            doc_ap[row["party_id"]] -= amt
        elif t in (CashTransaction.TX_VENDOR_REFUND, CashTransaction.TX_EXPENSE_ACCRUED):
            doc_ap[row["party_id"]] += amt

    for adj in PartyAdjustment.objects.filter(
        business=business, status=PartyAdjustment.STATUS_POSTED
    ):
        delta = adj.amount_rial if adj.direction == PartyAdjustment.DIR_INCREASE else -adj.amount_rial
        if adj.account_code == PartyAdjustment.ACCOUNT_AR:
            doc_ar[adj.party_id] += delta
        else:
            doc_ap[adj.party_id] += delta

    # Batch 5-B: cheques change the person's balance through their events.
    from apps.treasury.cheques import cheque_party_totals

    chq_ar, chq_ap = cheque_party_totals(business)
    for pid, delta in chq_ar.items():
        doc_ar[pid] += delta
    for pid, delta in chq_ap.items():
        doc_ap[pid] += delta

    party_ids = set(Party.objects.filter(business=business).values_list("id", flat=True))
    for pid in sorted(party_ids | set(gl_ar.keys()) | set(gl_ap.keys())):
        if gl_ar.get(pid, 0) != doc_ar.get(pid, 0):
            errors.append(
                f"[Inv-4] عدم انطباق طرف‌حساب #{pid} (۱۱۰۴): کل={gl_ar.get(pid, 0)}، اسناد={doc_ar.get(pid, 0)}"
            )
        if gl_ap.get(pid, 0) != doc_ap.get(pid, 0):
            errors.append(
                f"[Inv-4] عدم انطباق طرف‌حساب #{pid} (۲۱۰۱): کل={gl_ap.get(pid, 0)}، اسناد={doc_ap.get(pid, 0)}"
            )

    # Invariant 5: Per-source parity across all logical sources
    sources: set[tuple[str, int]] = set()
    for st, sid in JournalEntry.objects.filter(
        business=business,
        status__in=FINALIZED_STATUSES,
        source_id__isnull=False,
    ).exclude(source_type="").exclude(rule_code="P-20").values_list("source_type", "source_id"):
        sources.add(_canonical_source(st, sid))
    for st, sid in StockMovement.objects.filter(business=business).values_list("source_type", "source_id"):
        sources.add(_canonical_source(st, sid))
    for st, sid in CashMovement.objects.filter(business=business).values_list("source_type", "source_id"):
        sources.add(_canonical_source(st, sid))

    for canon_type, canon_id in sorted(sources):
        try:
            assert_source_parity(canon_type, canon_id, business=business)
        except ValidationError as exc:
            errors.append(f"[Inv-5] {exc.message if hasattr(exc, 'message') else exc}")

    # Invariant 6: rebuild_stock_balance == StockBalance
    pairs = set(
        StockBalance.objects.filter(business=business).values_list("item_id", "warehouse_id")
    ) | set(
        StockMovement.objects.filter(business=business).values_list("item_id", "warehouse_id")
    )
    items_by_id = {it.id: it for it in Item.objects.filter(business=business)}
    wh_by_id = {wh.id: wh for wh in Warehouse.objects.filter(business=business)}
    for iid, wid in sorted(pairs):
        it = items_by_id.get(iid)
        wh = wh_by_id.get(wid)
        if it and wh:
            res = rebuild_stock_balance(business=business, item=it, warehouse=wh)
            if res["qty_diff"] != 0 or res["value_diff"] != 0:
                errors.append(
                    f"[Inv-6] اختلاف rebuild_stock_balance برای کالا #{iid} انبار #{wid}: qty_diff={res['qty_diff']}، value_diff={res['value_diff']}"
                )

    # Invariant 7: Active Allocation bounds per source and target
    src_sums: dict[tuple[str, int], int] = defaultdict(int)
    tgt_sums: dict[tuple[str, int], int] = defaultdict(int)
    for row in (
        Allocation.objects.filter(business=business, status=Allocation.STATUS_ACTIVE)
        .values("source_type", "source_id")
        .annotate(total=Sum("amount_rial"))
    ):
        src_sums[(row["source_type"], row["source_id"])] = int(row["total"] or 0)

    for row in (
        Allocation.objects.filter(business=business, status=Allocation.STATUS_ACTIVE)
        .values("target_type", "target_id")
        .annotate(total=Sum("amount_rial"))
    ):
        tgt_sums[(row["target_type"], row["target_id"])] = int(row["total"] or 0)

    for (stype, sid), total in src_sums.items():
        if stype == Allocation.SOURCE_CASH_TX:
            tx = CashTransaction.objects.filter(business=business, pk=sid).first()
            cap = tx.amount_rial if (tx and tx.status == CashTransaction.STATUS_POSTED) else 0
        elif stype == Allocation.SOURCE_RETURN_CREDIT:
            inv = Invoice.objects.filter(business=business, pk=sid).first()
            cap = inv.net_total_rial if (inv and inv.status == Invoice.STATUS_POSTED) else 0
        elif stype == Allocation.SOURCE_OPENING_BALANCE_CREDIT:
            opb = OpeningPartyBalance.objects.filter(business=business, pk=sid).first()
            cap = opb.amount_rial if (opb and opb.status == OpeningPartyBalance.STATUS_POSTED) else 0
        elif stype == Allocation.SOURCE_PARTY_ADJUSTMENT:
            adj = PartyAdjustment.objects.filter(business=business, pk=sid).first()
            cap = adj.amount_rial if (adj and adj.status == PartyAdjustment.STATUS_POSTED) else 0
        elif stype in (Allocation.SOURCE_CHEQUE_IN, Allocation.SOURCE_CHEQUE_OUT):
            from apps.treasury.cheques import source_capacity_cap

            cap = source_capacity_cap(business, stype, sid)
        else:
            cap = 0
        if total > cap:
            errors.append(f"[Inv-7] جمع تخصیص مبدأ {stype}#{sid} ({total}) از سقف ({cap}) بیشتر است.")

    for (ttype, tid), total in tgt_sums.items():
        if ttype == Allocation.TARGET_INVOICE:
            inv = Invoice.objects.filter(business=business, pk=tid).first()
            cap = inv.net_total_rial if (inv and inv.status == Invoice.STATUS_POSTED) else 0
        elif ttype == Allocation.TARGET_OPENING_BALANCE:
            opb = OpeningPartyBalance.objects.filter(business=business, pk=tid).first()
            cap = opb.amount_rial if (opb and opb.status == OpeningPartyBalance.STATUS_POSTED) else 0
        elif ttype in (Allocation.TARGET_REFUND, Allocation.TARGET_ACCRUED_EXPENSE):
            tx = CashTransaction.objects.filter(business=business, pk=tid).first()
            cap = tx.amount_rial if (tx and tx.status == CashTransaction.STATUS_POSTED) else 0
        elif ttype == Allocation.TARGET_PARTY_ADJUSTMENT:
            adj = PartyAdjustment.objects.filter(business=business, pk=tid).first()
            cap = adj.amount_rial if (adj and adj.status == PartyAdjustment.STATUS_POSTED) else 0
        else:
            cap = 0
        if total > cap:
            errors.append(f"[Inv-7] جمع تخصیص مقصد {ttype}#{tid} ({total}) از سقف ({cap}) بیشتر است.")

    # Invariant 8: Per-party open targets - unused credit sources == GL balance (1104/2101, non-P-20)
    from apps.treasury.allocations import list_party_credit_sources, list_party_open_targets

    for p in Party.objects.filter(business=business).order_by("id"):
        for side, acc_label, gl_bal in (
            ("customer", "۱۱۰۴", gl_ar.get(p.id, 0)),
            ("vendor", "۲۱۰۱", gl_ap.get(p.id, 0)),
        ):
            open_sum = sum(t["open_balance"] for t in list_party_open_targets(business, p, side))
            unused_sum = sum(
                s["remaining_capacity"] for s in list_party_credit_sources(business, p, side)
            )
            if open_sum - unused_sum != gl_bal:
                errors.append(
                    f"[Inv-8] عدم انطباق اقلام باز/علی‌الحساب طرف‌حساب #{p.id} ({acc_label}): "
                    f"اقلام باز={open_sum}، منابع={unused_sum}، کل={gl_bal}"
                )

    # Invariant 9 (batch 5-B): 1109 / 2106 per person == cheques still in hand / not yet paid
    from apps.treasury.cheques import ACC_CHEQUES_PAYABLE, ACC_CHEQUES_RECEIVABLE, cheque_gl_expectations

    gl_chq: dict[tuple[str, int], int] = defaultdict(int)
    for row in (
        non_p20_lines.filter(account__code__in=(ACC_CHEQUES_RECEIVABLE, ACC_CHEQUES_PAYABLE))
        .values("account__code", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    ):
        net = int(row["d"] or 0) - int(row["c"] or 0)
        if row["account__code"] == ACC_CHEQUES_PAYABLE:
            net = -net
        gl_chq[(row["account__code"], row["dimension_id"])] += net
    expected_chq = cheque_gl_expectations(business)
    for key in sorted(set(gl_chq) | set(expected_chq), key=lambda k: (k[0], k[1] or 0)):
        if gl_chq.get(key, 0) != expected_chq.get(key, 0):
            errors.append(
                f"[Inv-9] عدم انطباق چک‌های حساب {key[0]} شخص #{key[1]}: کل={gl_chq.get(key, 0)}، چک‌ها={expected_chq.get(key, 0)}"
            )

    return errors
