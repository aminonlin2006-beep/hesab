"""UI redesign phase 4 — final unification (audit §5, §5.3 step 4).

Non-protected items only: the semantic button palette (green create/submit,
purple global navigation, white-with-border view/search, red only for
danger), the unified «عملیات» column + link style, one summary-card style,
one entry-form width (~720px) + sticky submit on long forms, the Persian
font stack (verified, not edited — it lives in protected files), the
«پیش‌نویس (بدون شماره)» label, and pagination of the remaining long
reports. Kardex / account turnover / party statement stay unpaginated
(running balances); the parties-list loading is untouched (scoped out).
PostgreSQL only; no existing test is touched.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env, _invoice_env, _post_invoice
from tests.test_ui1_ci_fixes import _login

DATE = "1405/09/12"


def _assert_element(html, tag, label, *classes):
    """Assert <tag ...>…label</tag> exists and its class list has every class.

    Class order inside the attribute is irrelevant (Tailwind), so the
    classes are checked as a set, and inner markup (e.g. the htmx spinner
    inside the audit «فیلتر» button) is skipped without leaving the element.
    """
    pattern = (
        r"<" + tag + r"\b[^>]*class=\"([^\"]*)\"[^>]*>"
        r"(?:(?!</" + tag + r">)[\s\S])*?"
        + re.escape(label) + r"\s*</" + tag + ">"
    )
    m = re.search(pattern, html)
    assert m, f"{label!r} element not found"
    have = m.group(1).split()
    for cls in classes:
        assert cls in have, f"{cls} missing in {label!r}: {m.group(1)}"


@pytest.fixture(autouse=True)
def _plain_staticfiles(settings):
    """Pages render {% static %}; the clone has no collected manifest."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def _get(client, name, *args, **kwargs):
    query = kwargs.pop("query", "")
    resp = client.get(reverse(name, args=args) + query)
    assert resp.status_code == 200, resp.content.decode()[:600]
    return resp


def _env(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    return biz, customer, service, cash, bank


def _service_item(biz, actor, code):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    return create_item(
        business=biz, item_type=Item.TYPE_SERVICE, code=code,
        name=f"خدمت {code}", actor=actor,
    )


def _post_service_invoice(biz, actor, party, item, *, unit_price_rial=10000):
    """One posted 1-line sales invoice, service layer (fast bulk fixture)."""
    from apps.commerce.services import post_invoice
    from apps.core.types import jalali_to_gregorian

    return post_invoice(
        business=biz, actor=actor, invoice_type="sales",
        effective_date=jalali_to_gregorian(DATE), party=party,
        lines=[{"item": item, "qty_milli": 1000, "unit_price_rial": unit_price_rial}],
    )


def _post_many_service_invoices(biz, actor, party, item, count):
    return [
        _post_service_invoice(biz, actor, party, item) for _ in range(count)
    ]


# --- Button palette (§5.2) ---------------------------------------------------


@pytest.mark.django_db
def test_create_buttons_are_green_and_view_buttons_secondary(client, manager_user):
    _env(client, manager_user)
    sales = _get(client, "commerce:invoice_list", query="?type=sales").content.decode()
    _assert_element(sales, "a", "+ فاکتور فروش", "bg-emerald-700", "hover:bg-emerald-800", "text-white")
    _assert_element(sales, "a", "+ فروش نقدی", "border", "border-line", "bg-surface", "text-ink")
    purchase = _get(client, "commerce:invoice_list", query="?type=purchase").content.decode()
    _assert_element(purchase, "a", "+ فاکتور خرید", "border", "border-line", "bg-surface", "text-ink")
    txs = _get(client, "treasury:tx_list").content.decode()
    _assert_element(txs, "a", "+ دریافت", "bg-emerald-700", "hover:bg-emerald-800", "text-white")
    _assert_element(txs, "a", "+ پرداخت", "border", "border-line", "bg-surface", "text-ink")
    report = _get(client, "reporting:sales_purchase").content.decode()
    _assert_element(report, "button", "نمایش", "border", "border-line", "bg-surface", "text-ink")
    assert "background-color: {{ section.dark }}" not in report
    assert "background-color: {{ active_nav_section.dark" not in report
    client.logout()  # the login page redirects an authenticated user to "/"
    login = _get(client, "core:login").content.decode()
    _assert_element(login, "button", "ورود", "bg-emerald-700", "hover:bg-emerald-800", "text-white")


@pytest.mark.django_db
def test_global_navigation_stays_purple_and_danger_stays_red(client, manager_user):
    biz, customer, _service, _cash, _bank = _env(client, manager_user)
    dash = _get(client, "core:dashboard").content.decode()
    assert "ثبت سند جدید" in dash
    assert "bg-brand-600 hover:bg-brand-700" in dash  # header quick-add + bottom nav
    assert "space-y-2 print:hidden" in dash  # phase-2 dashboard.html line 53 kept
    from apps.commerce.models import Invoice

    _post_service_invoice(biz, manager_user, customer, _service)
    inv = Invoice.objects.filter(business=biz, status=Invoice.STATUS_POSTED).first()
    assert inv is not None
    detail = _get(client, "commerce:invoice_detail", inv.id).content.decode()
    assert "bg-[#B91C1C]" in detail  # reverse-panel «بله، حذف شود»
    assert "bg-[#B45309]" not in detail


@pytest.mark.django_db
def test_secondary_search_and_filter_buttons(client, manager_user):
    _env(client, manager_user)
    sales = _get(client, "commerce:invoice_list", query="?type=sales").content.decode()
    _assert_element(sales, "button", "جست‌وجو", "border", "border-line", "bg-surface", "text-ink")
    audit = _get(client, "core:audit_list").content.decode()
    _assert_element(audit, "button", "فیلتر", "border", "border-line", "bg-surface", "text-ink")


# --- Operations column (§5.2) -------------------------------------------------


@pytest.mark.django_db
def test_operations_column_header_and_link_style(client, manager_user):
    from apps.reporting.models import ImportBatch

    biz, _customer, _service, _cash, _bank = _env(client, manager_user)
    ImportBatch.objects.create(
        business=biz, import_type=ImportBatch.TYPE_PARTIES,
        file_name="test.xlsx", file_sha256="a" * 64, created_by=manager_user,
    )
    imports = _get(client, "reporting:imports").content.decode()
    assert ">عملیات<" in imports
    _assert_element(
        imports, "a", "پیش‌نمایش", "min-h-[40px]", "px-2.5", "rounded-field",
        "inline-flex", "items-center", "font-bold", "text-brand-700", "hover:bg-bg",
    )
    fiscal = _get(client, "ledger:fiscal_years").content.decode()
    assert ">عملیات<" in fiscal
    coa = _get(client, "ledger:coa_list").content.decode()
    assert ">عملیات<" in coa


# --- Summary cards (§5.2) -----------------------------------------------------


@pytest.mark.django_db
def test_report_summary_cards_match_dashboard_style(client, manager_user):
    biz, customer, service, _cash, _bank = _env(client, manager_user)
    dash = _get(client, "core:dashboard").content.decode()
    assert "border-t-4" in dash  # summary_card component (reference style)
    _post_service_invoice(biz, manager_user, customer, service)
    sales = _get(client, "reporting:sales_purchase").content.decode()
    assert "border-t-4" in sales
    assert "lg:text-[22px]" in sales
    assert "تومان" in sales
    profit = _get(client, "reporting:invoice_profit").content.decode()
    assert "border-t-4" in profit
    assert "lg:text-[22px]" in profit


@pytest.mark.django_db
def test_kardex_summary_cards_match_dashboard_style(client, manager_user):
    biz, _customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    kardex = _get(client, "inventory:item_kardex", items[0].id).content.decode()
    assert "border-t-4" in kardex
    assert "lg:text-[22px]" in kardex


# --- Forms (§5.2) --------------------------------------------------------------


@pytest.mark.django_db
def test_entry_forms_share_one_width_and_settings_has_sticky_submit(client, manager_user):
    _env(client, manager_user)
    for name, query in [
        ("treasury:tx_create", "?tx_type=receipt"),
        ("treasury:cheque_create", "?kind=received"),
        ("ledger:entry_create", ""),
        ("inventory:stock_count_list", ""),
    ]:
        html = _get(client, name, query=query).content.decode()
        assert "max-w-3xl mx-auto" in html, name
    settings = _get(client, "core:settings").content.decode()
    assert "max-w-3xl mx-auto" in settings
    assert "sticky" in settings and "bottom-[76px]" in settings  # sticky submit bar
    _assert_element(settings, "button", "ذخیره تنظیمات", "bg-emerald-700", "hover:bg-emerald-800", "text-white")


# --- Draft label (§5.2) --------------------------------------------------------


@pytest.mark.django_db
def test_draft_rows_explain_the_missing_number(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    _post_invoice(client, customer, items[:1], date=DATE, prices=["۱۰۰۰"], action="draft")
    dash = _get(client, "core:dashboard").content.decode()
    assert "پیش‌نویس" in dash
    assert "بدون شماره" in dash


# --- Font (§5.2 — verified, lives in protected files, not edited) -------------


def test_persian_font_stack_is_correct_in_compiled_css():
    css = Path("static/css/app.css").read_text()
    assert "Vazirmatn,Tahoma,sans-serif" in css
    assert "font-display:swap" in css


@pytest.mark.django_db
def test_font_is_preloaded_on_pages(client, manager_user):
    _env(client, manager_user)
    html = _get(client, "core:dashboard").content.decode()
    assert "Vazirmatn-Regular.woff2" in html
    assert "Vazirmatn-Bold.woff2" in html
    assert 'rel="preload"' in html


# --- Pagination (§5.2) ---------------------------------------------------------


@pytest.mark.django_db
def test_sales_report_invoice_table_is_paginated(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    service = _service_item(biz, manager_user, "PG-S")
    _post_many_service_invoices(biz, manager_user, customer, service, 55)
    page1 = _get(client, "reporting:sales_purchase").content.decode()
    assert "صفحهٔ ۱ از ۲" in page1
    assert "نمایش ۱ تا ۵۰ از ۵۵" in page1
    page2 = _get(client, "reporting:sales_purchase", query="?page=2").content.decode()
    assert "صفحهٔ ۲ از ۲" in page2
    assert "نمایش ۵۱ تا ۵۵ از ۵۵" in page2
    resp = _get(client, "reporting:sales_purchase", query="?export=xlsx")
    assert resp.status_code == 200


@pytest.mark.django_db
def test_sales_report_by_item_table_is_paginated(client, manager_user):
    biz, customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    services = [_service_item(biz, manager_user, f"BI-{i}") for i in range(1, 56)]
    _post_invoice(
        client, customer, services, date=DATE,
        prices=["۱۰۰۰"] * 55, qtys=["1"] * 55, action="post", invoice_type="sales",
    )
    page1 = _get(client, "reporting:sales_purchase").content.decode()
    assert "صفحهٔ ۱ از ۲" in page1  # by-item table (the invoice table has 1 row)
    page2 = _get(client, "reporting:sales_purchase", query="?page_item=2").content.decode()
    assert "صفحهٔ ۲ از ۲" in page2


@pytest.mark.django_db
def test_invoice_profit_table_is_paginated_and_footer_stays_full(client, manager_user):
    biz, customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    service = _service_item(biz, manager_user, "IP-S")
    _post_many_service_invoices(biz, manager_user, customer, service, 55)
    page1 = _get(client, "reporting:invoice_profit").content.decode()
    assert "صفحهٔ ۱ از ۲" in page1
    assert "نمایش ۱ تا ۵۰ از ۵۵" in page1
    # Footer totals still cover all 55 invoices (55 × ۱٬۰۰۰ تومان).
    assert "۵۵٬۰۰۰ تومان" in page1
    page2 = _get(client, "reporting:invoice_profit", query="?page=2").content.decode()
    assert "صفحهٔ ۲ از ۲" in page2
    assert "۵۵٬۰۰۰ تومان" in page2


@pytest.mark.django_db
def test_item_performance_tables_are_paginated(client, manager_user):
    biz, customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    services = [_service_item(biz, manager_user, f"TP-{i}") for i in range(1, 56)]
    _post_invoice(
        client, customer, services, date=DATE,
        prices=["۱۰۰۰"] * 55, qtys=["1"] * 55, action="post", invoice_type="sales",
    )
    page1 = _get(client, "reporting:item_performance").content.decode()
    assert "صفحهٔ ۱ از ۲" in page1
    page2 = _get(client, "reporting:item_performance", query="?page_top=2").content.decode()
    assert "صفحهٔ ۲ از ۲" in page2


@pytest.mark.django_db
def test_stagnant_items_table_is_paginated(client, manager_user):
    from apps.commerce.services import create_party, post_invoice
    from apps.core.types import jalali_to_gregorian

    biz, _customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    vendor = create_party(
        business=biz, name="فروشندهٔ انبار", is_vendor=True, actor=manager_user
    )
    goods = items  # 3 goods from _invoice_env
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    extra = [
        create_item(
            business=biz, item_type=Item.TYPE_GOODS, code=f"ST-{i}",
            name=f"کالای راکد {i}", actor=manager_user,
        )
        for i in range(1, 53)
    ]
    post_invoice(
        business=biz, actor=manager_user, invoice_type="purchase",
        effective_date=jalali_to_gregorian(DATE), party=vendor,
        lines=[
            {"item": it, "qty_milli": 1000, "unit_price_rial": 10000}
            for it in goods + extra
        ],
    )
    page1 = _get(client, "reporting:item_performance").content.decode()
    assert "صفحهٔ ۱ از ۲" in page1
    page2 = _get(client, "reporting:item_performance", query="?page_stagnant=2").content.decode()
    assert "صفحهٔ ۲ از ۲" in page2


@pytest.mark.django_db
def test_party_balances_open_and_aging_tables_are_paginated(client, manager_user):
    from apps.commerce.services import create_party

    biz, _customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    service = _service_item(biz, manager_user, "PB-S")
    parties = [
        create_party(
            business=biz, name=f"مشتری صفحه‌بندی {i}",
            is_customer=True, actor=manager_user,
        )
        for i in range(1, 56)
    ]
    for party in parties:
        _post_service_invoice(biz, manager_user, party, service)
    page1 = _get(client, "reporting:parties").content.decode()
    assert page1.count("صفحهٔ ۱ از ۲") == 3  # balances + open invoices + aging AR
    assert "نمایش ۱ تا ۵۰ از ۵۵" in page1


@pytest.mark.django_db
def test_party_statement_is_not_paginated_running_balance(client, manager_user):
    biz, customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    service = _service_item(biz, manager_user, "PS-S")
    _post_many_service_invoices(biz, manager_user, customer, service, 55)
    resp = _get(
        client, "reporting:parties",
        query=f"?section=statement&party_id={customer.id}",
    )
    html = resp.content.decode()
    assert "صفحهٔ" not in html  # no pagination nav on the statement view
    assert len(resp.context["statement"]["rows"]) == 55


# --- Print mode (?print=1 — CodeRabbit review 1 on PR #5, Major) --------------


@pytest.mark.django_db
def test_sales_report_print_mode_shows_all_rows(client, manager_user):
    """?print=1 renders every filtered row on one page, so the printed
    report matches its totals; display pagination is unchanged."""
    biz, customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    service = _service_item(biz, manager_user, "PR-S")
    _post_many_service_invoices(biz, manager_user, customer, service, 55)
    printed = _get(client, "reporting:sales_purchase", query="?print=1").content.decode()
    assert "صفحهٔ ۱ از ۲" not in printed
    assert "نمایش ۱ تا ۵۵ از ۵۵" in printed
    assert "data-hesabb-auto-print" in printed


@pytest.mark.django_db
def test_invoice_profit_print_mode_shows_all_rows(client, manager_user):
    biz, customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    service = _service_item(biz, manager_user, "PR-P")
    _post_many_service_invoices(biz, manager_user, customer, service, 55)
    printed = _get(client, "reporting:invoice_profit", query="?print=1").content.decode()
    assert "صفحهٔ ۱ از ۲" not in printed
    assert "نمایش ۱ تا ۵۵ از ۵۵" in printed
    assert "۵۵٬۰۰۰ تومان" in printed  # footer totals still cover all rows


@pytest.mark.django_db
def test_report_print_button_links_to_print_mode(client, manager_user):
    biz, _customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    html = _get(client, "reporting:sales_purchase").content.decode()
    assert re.search(r'href="[^"]*print=1"', html)
    assert "data-hesabb-print" not in html  # no in-place print on report pages


# --- Playwright probe (§5.3 step 4): before/after screenshots -----------------


@pytest.mark.django_db(transaction=True)
def test_probe_unified_pages_no_errors_no_overflow(live_server, client, manager_user):
    """Changed pages at 390px + 1280px: 0 console/page errors, 0 failed
    requests, 0 horizontal overflow; screenshots in probe/phase4-after/.

    Runs through sync_playwright() directly (no pytest-playwright
    ``page`` fixture): the fixture runs the test in an async context,
    so every Django ORM call in setup/teardown raises
    SynchronousOnlyOperation unless DJANGO_ALLOW_ASYNC_UNSAFE is set.
    The sync API keeps the test synchronous, so it runs in the full
    loop and CI without the env var."""
    playwright_sync = pytest.importorskip("playwright.sync_api")
    from django.urls import reverse

    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    service = _service_item(biz, manager_user, "PR-S")
    _post_service_invoice(biz, manager_user, customer, service)
    _post_invoice(client, customer, items[:1], date=DATE, prices=["۱۰۰۰"], action="draft")

    out_dir = Path.home() / "workspace" / "hesab-ui-redesign-work" / "probe" / "phase4-after"
    out_dir.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    failed: list[str] = []
    sessionid = client.cookies["sessionid"].value
    host = live_server.url.split("://", 1)[1].split(":", 1)[0]
    with playwright_sync.sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context()
        page = context.new_page()
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("response", lambda r: failed.append(f"{r.status} {r.url}") if r.status >= 400 else None)

        # Login page first (anonymous context, no session cookie yet).
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(live_server.url + reverse("core:login"), wait_until="networkidle")
        page.wait_for_timeout(500)
        page.screenshot(path=str(out_dir / "login-390.png"))
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(live_server.url + reverse("core:login"), wait_until="networkidle")
        page.wait_for_timeout(500)
        page.screenshot(path=str(out_dir / "login-1280.png"))

        context.add_cookies(
            [{"name": "sessionid", "value": sessionid, "domain": host, "path": "/"}]
        )
        pages = [
            ("dashboard", reverse("core:dashboard")),
            ("invoice-list", reverse("commerce:invoice_list") + "?type=sales"),
            ("sales-report", reverse("reporting:sales_purchase")),
            ("invoice-profit", reverse("reporting:invoice_profit")),
            ("item-performance", reverse("reporting:item_performance")),
            ("party-reports", reverse("reporting:parties")),
            ("settings", reverse("core:settings")),
            ("tx-list", reverse("treasury:tx_list")),
            ("imports", reverse("reporting:imports")),
            ("kardex", reverse("inventory:item_kardex", args=[items[0].id])),
        ]
        for slug, url in pages:
            for width, height in [(390, 844), (1280, 900)]:
                page.set_viewport_size({"width": width, "height": height})
                page.goto(live_server.url + url, wait_until="networkidle")
                page.wait_for_timeout(500)
                overflow = page.evaluate(
                    "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                assert overflow <= 0, f"{slug}@{width}px horizontal overflow: {overflow}px"
                page.screenshot(path=str(out_dir / f"{slug}-{width}.png"))
        context.close()
        browser.close()
    assert errors == [], errors
    assert failed == [], failed
