"""Smoke tests: the flows that must always work, in a real browser.

These run against the live server + test database:
    pytest e2e/ -p no:cacheprovider
(see e2e/README.md; the main suite never collects this directory).

Deliberately small on purpose: the ui1 scenarios (share dialog, download
toast, combobox search) live on gem/ui1 and CANNOT be tested on main yet.
They get added here right after ui1 merges — see e2e/README.md.
"""

import pytest
from playwright.sync_api import Page, expect


@pytest.mark.django_db(transaction=True)
def test_login_page_renders(page: Page, live_server):
    page.goto(live_server.url + "/login/")
    expect(page.locator('input[name="username"]')).to_be_visible()
    expect(page.locator('input[name="password"]')).to_be_visible()
    expect(page.get_by_role("button", name="ورود")).to_be_visible()


@pytest.mark.django_db(transaction=True)
def test_login_and_dashboard(logged_in_page: Page, live_server, e2e_business):
    page = logged_in_page
    # Dashboard title is "پیشخوان | <business name>".
    expect(page).to_have_title(f"پیشخوان | {e2e_business.name}")
    # The login form is gone; the app shell is up.
    expect(page.locator('input[name="password"]')).to_have_count(0)


@pytest.mark.django_db(transaction=True)
def test_invoice_create_page_renders(logged_in_page: Page, live_server):
    page = logged_in_page
    page.goto(live_server.url + "/commerce/invoices/new/?type=sales")
    expect(page).to_have_title("فاکتور فروش جدید — حساب")
    expect(page.get_by_text("فاکتور فروش جدید", exact=True).first).to_be_visible()
