"""Single canonical lock planner (Fix-10) to prevent deadlocks across all posting services."""

from __future__ import annotations

from typing import Sequence

from django.apps import apps
from django.db import connection


def acquire_posting_locks(
    *,
    business_id: int,
    fiscal_year_id: int | None = None,
    stock_items: Sequence[tuple[int, int]] = (),
    financial_account_ids: Sequence[int] = (),
    party_ids: Sequence[int] = (),
    invoice_ids: Sequence[int] = (),
    cash_tx_ids: Sequence[int] = (),
    opening_balance_ids: Sequence[int] = (),
    opening_batch_ids: Sequence[int] = (),
    party_adjustment_ids: Sequence[int] = (),
    allocation_ids: Sequence[int] = (),
) -> None:
    """Acquire row locks in strict canonical order inside an active transaction:
    1. Business & FiscalYear (FOR SHARE on PostgreSQL)
    2. StockBalance ordered by (item_id, warehouse_id) (INSERT ON CONFLICT DO NOTHING, then FOR UPDATE)
    3. FinancialAccount ordered by id (FOR UPDATE)
    4. Party ordered by id (FOR UPDATE)
    5. Invoice / CashTransaction / OpeningPartyBalance / OpeningBatch / PartyAdjustment ordered by id (FOR UPDATE)
    6. Allocation ordered by id (FOR UPDATE)
    """
    is_pg = connection.vendor == "postgresql"

    # 1. Business & FiscalYear FOR SHARE
    if is_pg:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT id FROM core_business WHERE id = %s FOR SHARE",
                [business_id],
            )
            if fiscal_year_id is not None:
                cur.execute(
                    "SELECT id FROM ledger_fiscalyear WHERE id = %s FOR SHARE",
                    [fiscal_year_id],
                )

    # 2. StockBalance ordered by (item_id, warehouse_id)
    unique_stock = sorted(set(stock_items))
    if unique_stock:
        StockBalance = apps.get_model("inventory", "StockBalance")
        if is_pg:
            with connection.cursor() as cur:
                for item_id, wh_id in unique_stock:
                    cur.execute(
                        """
                        INSERT INTO inventory_stockbalance
                            (business_id, item_id, warehouse_id, qty_milli, value_rial,
                             last_purchase_unit_cost, uncovered_negative_qty_milli, uncovered_negative_value_rial)
                        VALUES (%s, %s, %s, 0, 0, 0, 0, 0)
                        ON CONFLICT (business_id, item_id, warehouse_id) DO NOTHING
                        """,
                        [business_id, item_id, wh_id],
                    )
                    cur.execute(
                        """
                        SELECT id FROM inventory_stockbalance
                        WHERE business_id = %s AND item_id = %s AND warehouse_id = %s
                        FOR UPDATE
                        """,
                        [business_id, item_id, wh_id],
                    )
        else:
            for item_id, wh_id in unique_stock:
                StockBalance.objects.get_or_create(
                    business_id=business_id,
                    item_id=item_id,
                    warehouse_id=wh_id,
                )
            list(
                StockBalance.objects.select_for_update()
                .filter(
                    business_id=business_id,
                    item_id__in=[i for i, _ in unique_stock],
                    warehouse_id__in=[w for _, w in unique_stock],
                )
                .order_by("item_id", "warehouse_id")
            )

    # 3. FinancialAccount ordered by id
    unique_fas = sorted({fid for fid in financial_account_ids if fid is not None})
    if unique_fas:
        FinancialAccount = apps.get_model("treasury", "FinancialAccount")
        list(
            FinancialAccount.objects.select_for_update()
            .filter(business_id=business_id, id__in=unique_fas)
            .order_by("id")
        )

    # 4. Party ordered by id
    unique_parties = sorted({pid for pid in party_ids if pid is not None})
    if unique_parties:
        Party = apps.get_model("commerce", "Party")
        list(
            Party.objects.select_for_update()
            .filter(business_id=business_id, id__in=unique_parties)
            .order_by("id")
        )

    # 5. Reference/target documents ordered by id
    unique_invs = sorted({iid for iid in invoice_ids if iid is not None})
    if unique_invs:
        Invoice = apps.get_model("commerce", "Invoice")
        list(
            Invoice.objects.select_for_update()
            .filter(business_id=business_id, id__in=unique_invs)
            .order_by("id")
        )

    unique_txs = sorted({tid for tid in cash_tx_ids if tid is not None})
    if unique_txs:
        CashTransaction = apps.get_model("treasury", "CashTransaction")
        list(
            CashTransaction.objects.select_for_update()
            .filter(business_id=business_id, id__in=unique_txs)
            .order_by("id")
        )

    unique_opbs = sorted({oid for oid in opening_balance_ids if oid is not None})
    if unique_opbs:
        OpeningPartyBalance = apps.get_model("commerce", "OpeningPartyBalance")
        list(
            OpeningPartyBalance.objects.select_for_update()
            .filter(business_id=business_id, id__in=unique_opbs)
            .order_by("id")
        )

    unique_batches = sorted({bid for bid in opening_batch_ids if bid is not None})
    if unique_batches:
        OpeningBatch = apps.get_model("treasury", "OpeningBatch")
        list(
            OpeningBatch.objects.select_for_update()
            .filter(business_id=business_id, id__in=unique_batches)
            .order_by("id")
        )

    unique_adjs = sorted({aid for aid in party_adjustment_ids if aid is not None})
    if unique_adjs:
        PartyAdjustment = apps.get_model("treasury", "PartyAdjustment")
        list(
            PartyAdjustment.objects.select_for_update()
            .filter(business_id=business_id, id__in=unique_adjs)
            .order_by("id")
        )

    # 6. Allocation ordered by id (last of all)
    unique_allocs = sorted({al_id for al_id in allocation_ids if al_id is not None})
    if unique_allocs:
        Allocation = apps.get_model("treasury", "Allocation")
        list(
            Allocation.objects.select_for_update()
            .filter(business_id=business_id, id__in=unique_allocs)
            .order_by("id")
        )
