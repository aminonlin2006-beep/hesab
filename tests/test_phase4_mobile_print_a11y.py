"""Phase 4: mobile, print, accessibility (mobile audit 2026-12-12).

The three main mobile findings were: report/cash tables overflowing with
no scroll cue or sticky column, the invoice item combobox clipped behind
the bottom navigation, and the sticky invoice action bar covering item
rows. These are CSS/JS/template behaviours, so the regression tests pin
the shipped rules and markup (same style as the phase-2 text tests).
"""

from pathlib import Path

BASE = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (BASE / rel).read_text(encoding="utf-8")


def test_responsive_layer_is_loaded_after_compiled_css():
    for tpl in ("templates/base.html", "templates/print/base_print.html"):
        html = _read(tpl)
        assert "css/responsive.css" in html
        assert html.index("css/app.css") < html.index("css/responsive.css")


def test_wide_tables_have_scroll_cue_and_sticky_first_column():
    css = _read("static/css/responsive.css")
    assert ".overflow-x-auto:has(> table)" in css
    assert "scrollbar-width: thin" in css
    assert ".report-table thead th:first-child" in css
    assert "position: sticky" in css
    assert "inset-inline-start: 0" in css


def test_combobox_can_flip_above_bottom_navigation():
    js = _read("static/js/hesabb_forms.js")
    assert "place(state, el)" in js
    assert "state.up = below < 240" in js
    form = _read("templates/commerce/invoice_form.html")
    assert "focusItem(row, $event.target)" in form
    assert "focusParty($event.target)" in form
    assert form.count("dropdown-up") >= 4  # party + item, list + empty state
    assert ".dropdown-up" in _read("static/css/responsive.css")


def test_print_preview_left_the_sticky_invoice_bar():
    form = _read("templates/commerce/invoice_form.html")
    sticky = form.index('class="sticky lg:static bottom-[76px]')
    preview = form.index('value="preview_print"')
    # The preview button comes after the sticky bar's closing markup and
    # no longer spans its grid, so the bar stays one row tall on phones.
    assert sticky < preview
    assert 'value="preview_print" class="col-span-2' not in form
    css = _read("static/css/responsive.css")
    assert "scroll-padding-bottom: 168px" in css


def test_touch_targets_and_contrast_rules():
    css = _read("static/css/responsive.css")
    assert 'nav[aria-label="صفحه‌بندی"] a' in css
    assert "min-height: 44px" in css
    assert 'nav[aria-label="منوی اصلی"] span' in css
    assert "white-space: nowrap" in css  # «همه بخش‌ها» no longer clips
    assert "::placeholder" in css
    assert "prefers-reduced-motion" in css
    form = _read("templates/commerce/invoice_form.html")
    assert "min-h-[36px]" not in form
    assert "w-9 h-9" not in form


def test_print_totals_aligned_and_mobile_rules_do_not_leak_to_paper():
    for tpl in (
        "templates/commerce/invoice_print.html",
        "templates/commerce/invoice_preview_print.html",
    ):
        assert "invoice-totals" in _read(tpl)
    css = _read("static/css/print.css")
    assert ".invoice-totals > div" in css
    assert "grid-template-columns: 1fr auto" in css
    # Sticky/max-content mobile table rules reset for A4.
    assert "min-width: 0 !important" in css
    assert "position: static !important" in css
