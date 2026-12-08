"""End-to-end fixtures (Playwright, real Chromium).

These fixtures live here — not in tests/conftest.py — because the e2e
suite is a separate pytest run (`pytest e2e/`) and must not be collected
by the main suite (`pytest`, testpaths=tests).

The browser talks to pytest-django's live_server over real HTTP, so the
tests exercise the real stack: templates, HTMX/Alpine JS, static files.
Database access uses transaction=True: the live server runs in its own
thread and cannot see data created inside a test transaction.
"""

import pytest
from playwright.sync_api import Browser, Page, sync_playwright

E2E_USERNAME = "e2e_mgr"
E2E_PASSWORD = "StrongPass123!"


@pytest.fixture
def _playwright_browser():
    """One Chromium per test (fresh browser, fresh page).

    Deliberately NOT session-scoped: Playwright's sync API runs an
    asyncio event loop in the main thread, and Django refuses database
    access from a thread with a running loop (SynchronousOnlyOperation).
    pytest sets up session-scoped fixtures before the test database is
    created, so a session browser breaks django_db_setup. A function
    browser starts after the database exists; launching Chromium costs
    ~1s per test, which is fine for a smoke suite.
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


@pytest.fixture
def page(_playwright_browser: Browser):
    context = _playwright_browser.new_context(
        viewport={"width": 1280, "height": 800},
        locale="fa-IR",
    )
    pg = context.new_page()
    yield pg
    context.close()


@pytest.fixture
def e2e_business(transactional_db):
    """One business + one manager user, the same shape as tests/conftest.py."""
    from apps.core.models import Business, BusinessMembership, Role, User
    from apps.core.permissions import ROLE_MANAGER

    roles = Role.ensure_defaults()
    business = Business.objects.create(name="فروشگاه تست ای۲ای", code="e2e-sample")
    user = User.objects.create_user(
        username=E2E_USERNAME, password=E2E_PASSWORD, display_name=E2E_USERNAME
    )
    BusinessMembership.objects.create(
        business=business, user=user, role=roles[ROLE_MANAGER], is_active=True
    )
    return business


@pytest.fixture
def logged_in_page(e2e_business, page: Page, live_server):
    """A page already logged in as the manager, on the dashboard.

    Parameter order matters: e2e_business FIRST. Playwright's sync API
    runs an asyncio event loop in the main thread, and Django refuses
    database access from a thread with a running loop, so the test data
    must exist before the browser starts.
    """
    page.goto(live_server.url + "/login/")
    page.fill('input[name="username"]', E2E_USERNAME)
    page.fill('input[name="password"]', E2E_PASSWORD)
    page.click('button[type="submit"]')
    page.wait_for_url(live_server.url + "/")
    return page
