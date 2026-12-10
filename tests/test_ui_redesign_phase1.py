"""Phase 1 UI redesign: regression tests for the P0/P1/P2 template + formatter fixes.

Browser checks (dashboard overlap at 390px, negative-minus placement) run
through the Playwright probe in the same file; the rest are Django-client
render assertions. PostgreSQL only; no existing test is touched.
"""
import pytest
from django.urls import reverse

from apps.core.listing import _AUDIT_SUBJECTS, audit_event_label
from apps.core.types import format_qty_milli, normalize_digits
from tests.test_phase5b_forms import _cash_env
from tests.test_ui1_ci_fixes import _login

BASE_DIR = __import__("pathlib").Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _plain_staticfiles(settings):
    """Pages render {% static %}; the clone has no collected manifest."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def _env(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    return biz, customer, service, cash, bank


def _get(client, name, **kwargs):
    resp = client.get(reverse(name, **kwargs) if kwargs else reverse(name))
    assert resp.status_code == 200, resp.content.decode()[:400]
    return resp.content.decode()


def _count_print_buttons(html: str) -> int:
    # Page-level «چاپ» in either form: the window.print() button
    # (data-hesabb-print) or the full-row print link (?print=1) from the
    # report filter bar (CodeRabbit review 1 on PR #5, Major).
    return html.count("data-hesabb-print") + html.count("print=1")


# --- P0: one page-level «چاپ» per page (audit §2.1 item 2) -----------------
@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name,query",
    [
        ("treasury:account_list", ""),
        ("treasury:account_list", "?pick=turnover"),
        ("reporting:parties", ""),
    ],
)
def test_single_page_print_button(client, manager_user, _env, url_name, query):
    html = client.get(reverse(url_name) + query).content.decode()
    assert _count_print_buttons(html) == 1


# --- P1: kardex picker row action + «عملیات» header -------------------------
@pytest.mark.django_db
def test_kardex_picker_has_row_action_and_operations_header(client, manager_user, _env):
    picker = client.get(reverse("inventory:item_list") + "?pick=kardex").content.decode()
    assert "مشاهده کاردکس" in picker
    items = _get(client, "inventory:item_list")
    assert ">عملیات<" in items


# --- P1: users page edit form opens only on click ---------------------------
@pytest.mark.django_db
def test_users_page_edit_opens_on_click_only(client, manager_user, _env):
    html = _get(client, "core:session_security")
    assert "ویرایش کاربر" in html
    assert 'x-show="editing"' in html
    # The only <details> left are the two collapsed sub-sections INSIDE the
    # edit form (permissions / limits) — none renders under a user before
    # «ویرایش کاربر» is clicked.
    assert html.index("<details") > html.index('x-show="editing"')


# --- P1: Persian file input on all three pages ------------------------------
@pytest.mark.django_db
@pytest.mark.parametrize("url_name", ["core:settings", "reporting:imports", "reporting:history_import"])
def test_persian_file_input(client, manager_user, _env, url_name):
    html = _get(client, url_name)
    assert "انتخاب فایل" in html
    assert "فایلی انتخاب نشده است" in html
    assert 'type="file"' in html


# --- P1: English literals gone ----------------------------------------------
@pytest.mark.django_db
def test_no_english_literals(client, manager_user, _env):
    assert "(Items)" not in _get(client, "reporting:imports")
    assert "(Lock Date)" not in _get(client, "ledger:fiscal_years")


# --- P1: raw audit label ------------------------------------------------------
def test_public_link_audit_label():
    assert _AUDIT_SUBJECTS["public_link"] == "لینک عمومی"
    assert audit_event_label("public_link_created") == "لینک عمومی: ایجاد شد"


# --- P2: negative quantities use the typographic minus (audit §2.1 item 5) ---
def test_negative_qty_uses_minus_sign():
    assert format_qty_milli(-2_000) == "−۲"
    assert format_qty_milli(-670_000) == "−۶۷۰"
    assert format_qty_milli(2_000) == "۲"
    # Round-trip: a displayed "−…" value pasted back into a form still parses.
    assert normalize_digits("−۵۰۰") == "-500"


# --- P2: filter chips wrap instead of scrolling off-screen -------------------
@pytest.mark.django_db
def test_filter_chips_wrap(client, manager_user, _env):
    html = _get(client, "inventory:item_list")
    assert "flex flex-wrap gap-2" in html


# --- P2: wider detail pages ----------------------------------------------------
@pytest.mark.django_db
def test_detail_pages_wide(client, manager_user, _env):
    biz, customer, service, _, _ = _env
    from apps.commerce.models import Invoice
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.core.types import jalali_to_gregorian

    # Fixed date inside the fixture's 1405 fiscal year: today_tehran() breaks
    # this test from 1406/01/01, when no open fiscal year matches the invoice
    # date (CodeRabbit review 3 on PR #5, Major).
    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/09/12"),
        party=customer,
        lines=[InvoiceLineInput(item=service, qty_milli=1_000, unit_price_rial=50_000)],
        actor=manager_user,
    )
    assert "max-w-5xl" in _get(client, "commerce:invoice_detail", args=[inv.id])


# --- P2: lock line shows the real state ---------------------------------------
@pytest.mark.django_db
def test_fiscal_years_lock_line(client, manager_user, _env):
    html = _get(client, "ledger:fiscal_years")
    assert "قفلی تنظیم نشده است" in html
    assert "قفل فعلی: —" not in html


# --- Font: preload in the app shell -------------------------------------------
@pytest.mark.django_db
def test_font_preload(client, manager_user, _env):
    html = _get(client, "core:dashboard")
    assert 'rel="preload" href="/static/fonts/vazirmatn/Vazirmatn-Regular.woff2" as="font" type="font/woff2" crossorigin' in html
    assert 'rel="preload" href="/static/fonts/vazirmatn/Vazirmatn-Bold.woff2" as="font" type="font/woff2" crossorigin' in html


# --- P2 (template-source): sticking fixes --------------------------------------
def test_sticking_fixes_in_templates():
    counts = (BASE_DIR / "templates/inventory/counts.html").read_text(encoding="utf-8")
    assert "کد {{ row.item.code|fa_digits }}" in counts
    transfers = (BASE_DIR / "templates/inventory/transfers.html").read_text(encoding="utf-8")
    assert "کد {{ row.item.code|fa_digits }}" in transfers
    warehouses = (BASE_DIR / "templates/inventory/warehouses.html").read_text(encoding="utf-8")
    assert "inline-flex items-center gap-1.5" in warehouses


# --- P0 (browser): dashboard overlap at 390px + minus placement --------------
@pytest.fixture
def _neg_stock(client, manager_user):
    from django.urls import reverse as _reverse

    from apps.inventory.models import Item

    biz, customer, *_rest = _cash_env(manager_user)
    _login(client, manager_user, biz)
    item = Item.objects.filter(business=biz, item_type=Item.TYPE_GOODS).order_by("code").first()
    biz.negative_inventory_policy = Item.NEG_ALLOW
    biz.save(update_fields=["negative_inventory_policy"])
    resp = client.post(
        _reverse("commerce:invoice_create"),
        {
            "invoice_type": "sales",
            "effective_date_jalali": "1405/09/12",
            "party_id": str(customer.id),
            "invoice_discount": "",
            "direct_cost": "",
            "description": "",
            "line_item": [str(item.id)],
            "line_expense_account": [""],
            "line_qty": ["2"],
            "line_price": ["۵۰٬۰۰۰"],
            "line_discount": [""],
            "line_description": ["شرح-1"],
            "confirm_warnings": "on",
            "action": "post",
        },
    )
    assert resp.status_code == 302, resp.content.decode()[:500]
    return biz


@pytest.mark.django_db
def test_dashboard_no_overlap_at_390px_and_minus_leading(live_server, client, manager_user, _neg_stock):
    """Browser probe via sync Playwright (no pytest-playwright fixture):
    the ``page`` fixture runs the test in an async context, so every
    Django ORM call in setup/teardown raises SynchronousOnlyOperation
    unless DJANGO_ALLOW_ASYNC_UNSAFE is set. sync_playwright() keeps
    the test synchronous, so it runs in the full loop and CI without
    the env var."""
    playwright_sync = pytest.importorskip("playwright.sync_api")
    sessionid = client.cookies["sessionid"].value
    host = live_server.url.split("://", 1)[1].split(":", 1)[0]
    errors = []
    with playwright_sync.sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context()
        context.add_cookies(
            [{"name": "sessionid", "value": sessionid, "domain": host, "path": "/"}]
        )
        page = context.new_page()
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(live_server.url + reverse("core:dashboard"), wait_until="networkidle")
        page.wait_for_timeout(500)
        measure = page.evaluate(
            """() => {
              const h = document.querySelector('header');
              const box = h ? h.getBoundingClientRect() : null;
              const labels = [...document.querySelectorAll('*')].filter(
                el => el.children.length === 0 && el.textContent.trim() === 'موجودی بانک و صندوق');
              const lab = labels[0] ? labels[0].getBoundingClientRect() : null;
              return {headerBottom: box ? box.bottom : null,
                      kpiTop: lab ? lab.top : null};
            }"""
        )
        assert measure["headerBottom"] is not None and measure["kpiTop"] is not None
        assert measure["kpiTop"] > measure["headerBottom"], measure
        assert errors == []

        # Negative stock cell: the minus must render before (right of) the digits.
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(live_server.url + reverse("inventory:item_list"), wait_until="networkidle")
        page.wait_for_timeout(500)
        cell = page.evaluate(
            """() => {
              const tds = [...document.querySelectorAll('td')];
              const cell = tds.find(td => /عدد/.test(td.textContent) && /[−-]/.test(td.textContent));
              if (!cell) return null;
              const range = document.createRange();
              const chars = [];
              for (const node of cell.childNodes) {
                if (node.nodeType !== 3) continue;
                for (let i = 0; i < node.textContent.length; i++) {
                  range.setStart(node, i); range.setEnd(node, i + 1);
                  const r = range.getBoundingClientRect();
                  if (r.width > 0) chars.push(node.textContent[i] + '@' + Math.round(r.x));
                }
              }
              return {text: cell.textContent.trim(), chars};
            }"""
        )
        assert cell is not None
        minus_x = next(int(c.split("@")[1]) for c in cell["chars"] if c.startswith(("−", "-")))
        digit_xs = [int(c.split("@")[1]) for c in cell["chars"] if c[0] in "۰۱۲۳۴۵۶۷۸۹"]
        assert digit_xs and minus_x > min(digit_xs), cell
        context.close()
        browser.close()
