"""Canonical source_type constants shared across inventory, commerce, and treasury (Fix-03)."""

from __future__ import annotations

SRC_OPENING_BATCH = "opening_batch"
SRC_OPENING_BATCH_REVERSAL = "opening_batch_reversal"

SRC_STOCK_COUNT = "stock_count"
SRC_STOCK_COUNT_REVERSAL = "stock_count_reversal"

SRC_INVOICE_SALES = "invoice_sales"
SRC_INVOICE_SALES_REVERSAL = "invoice_sales_reversal"
SRC_INVOICE_PURCHASE = "invoice_purchase"
SRC_INVOICE_PURCHASE_REVERSAL = "invoice_purchase_reversal"
SRC_INVOICE_SALES_RETURN = "invoice_sales_return"
SRC_INVOICE_SALES_RETURN_REVERSAL = "invoice_sales_return_reversal"
SRC_INVOICE_PURCHASE_RETURN = "invoice_purchase_return"
SRC_INVOICE_PURCHASE_RETURN_REVERSAL = "invoice_purchase_return_reversal"

SRC_STOCK_TRANSFER_OUT = "stock_transfer_out"
SRC_STOCK_TRANSFER_IN = "stock_transfer_in"

SRC_CASH_TX = "cash_tx"
SRC_CASH_TX_REVERSAL = "cash_tx_reversal"

# Normal outbound movements that never alter moving weighted average (Fix-03).
# Batch 5-C3: a transfer out also leaves at the average, so it does not change it either.
NORMAL_OUTBOUND_SOURCE_TYPES: frozenset[str] = frozenset(
    {SRC_INVOICE_SALES, SRC_STOCK_COUNT, SRC_STOCK_TRANSFER_OUT}
)
