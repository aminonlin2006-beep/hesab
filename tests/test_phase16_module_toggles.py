"""Phase 16: payroll/production master switches (VAT/modian pattern, default on).

Off hides the section from the menu and closes its pages with a clear
message; past data, documents and financial reports stay untouched.
"""

import pytest
from django.urls import reverse

from apps.core.modules import module_enabled
from apps.core.navigation import assembled_sections
from apps.ledger.models import JournalEntry
from apps.payroll.models import Employee
from apps.production.models import BillOfMaterials

pytestmark = pytest.mark.django_db

PAYROLL_URLS = [
    "payroll:run_list", "payroll:employee_list", "payroll:employee_create",
    "payroll:workshop_profile", "payroll:parameters",
]
PRODUCTION_URLS = [
    "production:order_list", "production:order_create", "production:bom_list",
    "production:bom_create", "production:workstation_list", "production:mrp",
]


def _login(client, business, user):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = business.id
    session.save()


def _section_ids(business):
    return [sec["id"] for sec in assembled_sections(business)]


def test_switches_on_by_default_and_pages_open(client, business, manager_user):
    assert business.payroll_enabled is True
    assert business.production_enabled is True
    assert module_enabled(business, "payroll") is True
    assert module_enabled(business, "production") is True
    assert "payroll" in _section_ids(business)
    assert "production" in _section_ids(business)
    _login(client, business, manager_user)
    for name in PAYROLL_URLS + PRODUCTION_URLS:
        resp = client.get(reverse(name))
        assert resp.status_code == 200, name
        assert "خاموش است و صفحه‌هایش بسته‌اند" not in resp.content.decode(), name


def test_payroll_off_hides_menu_closes_pages_keeps_data(
    client, business, manager_user
):
    employee = Employee.objects.create(
        business=business, first_name="کارگر", last_name="نمونه"
    )
    entries_before = JournalEntry.objects.count()
    _login(client, business, manager_user)
    # Toggle off through settings (production stays on).
    resp = client.post(
        reverse("core:settings_mode"), {"module_production": "on"}
    )
    assert resp.status_code == 302
    business.refresh_from_db()
    assert business.payroll_enabled is False
    assert business.production_enabled is True
    assert module_enabled(business, "payroll") is False
    assert "payroll" not in _section_ids(business)
    assert "production" in _section_ids(business)
    for name in PAYROLL_URLS:
        resp = client.get(reverse(name))
        assert resp.status_code == 200, name
        assert "خاموش است و صفحه‌هایش بسته‌اند" in resp.content.decode(), name
    # POST while closed creates nothing.
    client.post(reverse("payroll:employee_create"), {
        "first_name": "تازه", "last_name": "کارگر",
    })
    assert Employee.objects.filter(business=business).count() == 1
    # Data and documents untouched; other pages still work.
    assert Employee.objects.get(pk=employee.pk).first_name == "کارگر"
    assert JournalEntry.objects.count() == entries_before
    assert client.get(reverse("production:order_list")).status_code == 200
    assert client.get(reverse("core:settings")).status_code == 200
    # Toggle back on: full return.
    client.post(reverse("core:settings_mode"), {
        "module_payroll": "on", "module_production": "on",
    })
    business.refresh_from_db()
    assert business.payroll_enabled is True
    assert "payroll" in _section_ids(business)
    resp = client.get(reverse("payroll:employee_list"))
    assert "کارگر" in resp.content.decode()


def test_production_off_hides_menu_closes_pages_keeps_data(
    client, business, manager_user
):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item
    from apps.ledger.services import seed_default_coa

    seed_default_coa(business, manager_user)
    item = create_item(
        business=business, item_type=Item.TYPE_GOODS, code="SAP",
        name="نهال", actor=manager_user,
    )
    bom = BillOfMaterials.objects.create(
        business=business, product=item, name="فرمول نهال",
        output_qty_milli=1000,
    )
    entries_before = JournalEntry.objects.count()
    _login(client, business, manager_user)
    resp = client.post(
        reverse("core:settings_mode"), {"module_payroll": "on"}
    )
    assert resp.status_code == 302
    business.refresh_from_db()
    assert business.production_enabled is False
    assert business.payroll_enabled is True
    assert "production" not in _section_ids(business)
    assert "payroll" in _section_ids(business)
    for name in PRODUCTION_URLS:
        resp = client.get(reverse(name))
        assert resp.status_code == 200, name
        assert "خاموش است و صفحه‌هایش بسته‌اند" in resp.content.decode(), name
    client.post(reverse("production:bom_create"), {"name": "فرمول تازه"})
    assert BillOfMaterials.objects.filter(business=business).count() == 1
    assert BillOfMaterials.objects.get(pk=bom.pk).name == "فرمول نهال"
    assert JournalEntry.objects.count() == entries_before
    assert client.get(reverse("payroll:run_list")).status_code == 200
    # Toggle back on: full return.
    client.post(reverse("core:settings_mode"), {
        "module_payroll": "on", "module_production": "on",
    })
    business.refresh_from_db()
    assert business.production_enabled is True
    resp = client.get(reverse("production:bom_list"))
    assert "فرمول نهال" in resp.content.decode()
