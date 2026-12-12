"""Regression: leaked multi-line {# #} comments + invoice print on phones.

User screenshots from live aq13.ir (2026-12-12) showed, on list pages,
the English text «Sort control (list-print fix): a visible #}» with the
sort options rendered as a big open list, and the invoice print preview
with merged/overflowing table columns on mobile.

Root cause of the leak: Django's {# #} comment is single-line only.
A comment spanning lines is not a comment at all — its text renders,
and a literal <select> inside it opened a real select element that
swallowed the real sort control. The same pattern existed in
petty_cash.html. Earlier tests asserted on source text / status codes,
never on rendered list markup, and the visual audits predated the
list-print fix that introduced the comment; the print preview was only
checked at desktop width. These tests pin rendered output and the
phone-width print rules so neither can silently return.
"""

import re
from pathlib import Path
from types import SimpleNamespace as NS

from django.template.loader import render_to_string

BASE = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (BASE / rel).read_text(encoding="utf-8")


def test_no_multiline_hash_comments_in_any_template():
    """{# #} must open and close on one line; multi-line leaks as text."""
    offenders = []
    for tpl in sorted((BASE / "templates").rglob("*.html")):
        for lineno, line in enumerate(
            tpl.read_text(encoding="utf-8").splitlines(), 1
        ):
            # CSS id selectors inside <style> look like {#hesabb-...;
            # a Django comment is {# followed by whitespace.
            if re.search(r"\{#\s", line) and "#}" not in line:
                offenders.append(f"{tpl.relative_to(BASE)}:{lineno}")
    assert offenders == []


def test_list_filters_renders_compact_sort_select_without_leaked_text():
    html = render_to_string(
        "components/list_filters.html",
        {
            "search_placeholder": "جست‌وجو ب…",
            "query": "",
            "sort_options": [("new", "جدیدترین اول"), ("old", "قدیمی‌ترین اول")],
            "sort_current": "new",
            "chips": [],
            "hidden": [],
            "request": NS(path="/invoices/"),
        },
    )
    assert "Sort control" not in html
    assert "list-print" not in html
    assert "#}" not in html
    # Exactly one real select, and the options live inside it.
    assert html.count("<select") == 1
    select = re.search(r"<select.*?</select>", html, re.S).group(0)
    assert 'name="sort"' in select
    assert "جدیدترین اول" in select and "قدیمی‌ترین اول" in select
    assert "مرتب‌سازی:" in html


def test_invoice_print_phone_rules_wrap_instead_of_overflowing():
    css = _read("static/css/print.css")
    phone = re.search(
        r"@media screen and \(max-width: 640px\) \{(.*?)\n\}", css, re.S
    )
    assert phone, "phone-width screen rules for invoice print missing"
    block = phone.group(1)
    assert ".invoice-print-table" in block
    # Money cells may wrap on phones instead of overflowing the table.
    assert "white-space: normal" in block
    assert "overflow-wrap: anywhere" in block
    # All six columns get phone shares (headers must not merge).
    for col in range(1, 7):
        assert f"nth-child({col})" in block
    # Paper keeps the A4 layout: phone rules are screen-only.
    assert "@media print" in css
    assert "max-width: 702px" in css
