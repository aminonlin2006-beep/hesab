"""Phase 2: Persian text layer + design unification (B-04/B-07/B-08/B-13)."""

from pathlib import Path

from apps.core.services import setting_display

BASE = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (BASE / rel).read_text(encoding="utf-8")


def test_setting_history_labels_are_persian():
    label, old = setting_display("negative_inventory_policy", "block")
    _, new = setting_display("negative_inventory_policy", "allow")
    assert label == "سیاست موجودی منفی"
    assert (old, new) == ("مسدود", "مجاز")
    assert setting_display("lock_date", None)[1] == "—"
    assert setting_display("operator_discount_cap_pct", 10)[1] == "۱۰"


def test_no_english_or_internal_leaks_in_report_templates():
    party = _read("templates/reporting/party_reports.html")
    inv = _read("templates/reporting/inventory_reports.html")
    assert "Open Invoices" not in party
    assert "rebuild_stock_balance" not in inv


def test_single_h1_in_base_shell():
    base = _read("templates/base.html")
    assert base.count("<h1") == 0  # page_header owns the single h1


def test_toast_numbers_use_persian_digits():
    views = _read("apps/commerce/views.py")
    assert "فاکتور شماره {inv.number}" not in views
    assert "to_persian_digits(inv.number)" in views
