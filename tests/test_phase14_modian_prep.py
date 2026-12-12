"""Phase 14: سامانهٔ مؤدیان preparation — toggle, queue, export, fake gateway.

No network, no official format guessed, selling never blocked.
"""

import json

import pytest
from django.urls import reverse

from apps.commerce.models import Invoice
from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.reporting.modian import (
    EXPORT_FORMAT_LABEL,
    FakeModianGateway,
    attempt_send,
    export_payload,
    retry_entry,
    sync_queue,
)
from apps.reporting.models import ModianQueueEntry

pytestmark = pytest.mark.django_db
D = jalali_to_gregorian


@pytest.fixture
def modian_env(business, manager_user):
    seed_default_coa(business, manager_user)
    fy = create_fiscal_year(
        business=business, actor=manager_user, name="۱۴۰۵",
        start_date=D("1405/01/01"), end_date=D("1405/12/29"),
    )
    ensure_default_warehouse(business)
    customer = create_party(business=business, name="مشتری", is_customer=True,
                            is_vendor=False, actor=manager_user)
    vendor = create_party(business=business, name="تأمین‌کننده", is_customer=False,
                          is_vendor=True, actor=manager_user)
    item = create_item(business=business, item_type=Item.TYPE_GOODS, code="G1",
                       name="کالا", tax_label=Item.TAX_TAXABLE, actor=manager_user)
    return {"fy": fy, "customer": customer, "vendor": vendor, "item": item}


def _buy(business, env, actor, qty=10_000, price=100_000):
    return post_invoice(
        business=business, invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=D("1405/01/10"), party=env["vendor"],
        lines=[InvoiceLineInput(item=env["item"], qty_milli=qty, unit_price_rial=price)],
        actor=actor,
    )


def _sell(business, env, actor, qty=5_000, price=200_000, date="1405/01/15"):
    return post_invoice(
        business=business, invoice_type=Invoice.TYPE_SALES,
        effective_date=D(date), party=env["customer"],
        lines=[InvoiceLineInput(item=env["item"], qty_milli=qty, unit_price_rial=price)],
        actor=actor,
    )


def test_switch_off_by_default_no_queue_and_sale_works(business, manager_user, modian_env):
    assert business.modian_enabled is False
    assert business.modian_certificate_declared is False
    _buy(business, modian_env, manager_user)
    sale = _sell(business, modian_env, manager_user)
    assert sale.status == Invoice.STATUS_POSTED
    assert sync_queue(business) == 0
    assert ModianQueueEntry.objects.count() == 0


def test_switch_on_without_certificate_queues_awaiting_and_sale_never_blocked(
    business, manager_user, modian_env
):
    business.modian_enabled = True
    business.save(update_fields=["modian_enabled"])
    _buy(business, modian_env, manager_user)
    sale = _sell(business, modian_env, manager_user)
    assert sale.status == Invoice.STATUS_POSTED
    assert sync_queue(business) == 1
    entry = ModianQueueEntry.objects.get()
    assert entry.invoice_id == sale.id
    assert entry.status == ModianQueueEntry.STATUS_AWAITING_CERTIFICATE
    assert entry.internal_id is not None
    # Idempotent: a second sync creates nothing; the purchase never queues.
    assert sync_queue(business) == 0
    assert ModianQueueEntry.objects.count() == 1
    # Attempting without a certificate keeps it waiting, no attempt counted.
    attempt_send(entry)
    entry.refresh_from_db()
    assert entry.status == ModianQueueEntry.STATUS_AWAITING_CERTIFICATE
    assert entry.attempts == 0
    # Declaring a certificate makes waiting entries ready on next sync.
    business.modian_certificate_declared = True
    business.save(update_fields=["modian_certificate_declared"])
    sync_queue(business)
    entry.refresh_from_db()
    assert entry.status == ModianQueueEntry.STATUS_READY


def test_fake_gateway_cycle_reject_retry_accept(business, manager_user, modian_env):
    business.modian_enabled = True
    business.modian_certificate_declared = True
    business.save(update_fields=["modian_enabled", "modian_certificate_declared"])
    _buy(business, modian_env, manager_user)
    _sell(business, modian_env, manager_user)
    sync_queue(business)
    entry = ModianQueueEntry.objects.get()
    assert entry.status == ModianQueueEntry.STATUS_READY

    attempt_send(entry, gateway=FakeModianGateway("reject"))
    entry.refresh_from_db()
    assert entry.status == ModianQueueEntry.STATUS_REJECTED
    assert entry.attempts == 1
    assert "آزمایشی" in entry.last_message

    retry_entry(entry)
    entry.refresh_from_db()
    assert entry.status == ModianQueueEntry.STATUS_READY

    attempt_send(entry, gateway=FakeModianGateway("accept"))
    entry.refresh_from_db()
    assert entry.status == ModianQueueEntry.STATUS_SENT
    assert entry.attempts == 2
    assert entry.gateway_ref.startswith("TEST-")
    assert entry.sent_at is not None
    # Sent is final in this phase; history is not rewritten.
    attempt_send(entry, gateway=FakeModianGateway("reject"))
    entry.refresh_from_db()
    assert entry.status == ModianQueueEntry.STATUS_SENT
    assert entry.attempts == 2


def test_export_is_labelled_unofficial_and_carries_invoice_data(
    business, manager_user, modian_env
):
    business.modian_enabled = True
    business.vat_enabled = True
    business.save(update_fields=["modian_enabled", "vat_enabled"])
    _buy(business, modian_env, manager_user)
    sale = _sell(business, modian_env, manager_user)
    sync_queue(business)
    payload = export_payload(business)
    assert payload["format_label"] == EXPORT_FORMAT_LABEL == "قالب رسمی تأییدنشده"
    assert len(payload["entries"]) == 1
    row = payload["entries"][0]
    assert row["status"] == ModianQueueEntry.STATUS_AWAITING_CERTIFICATE
    assert row["invoice"]["invoice_number"] == sale.number
    assert row["invoice"]["net_total_rial"] == sale.net_total_rial
    assert row["invoice"]["tax_total_rial"] == 100_000
    assert row["invoice"]["lines"][0]["tax_label"] == Item.TAX_TAXABLE
    json.dumps(payload, ensure_ascii=False)  # serialisable as-is


def test_queue_page_renders_syncs_and_exports(business, manager_user, modian_env, client):
    business.modian_enabled = True
    business.save(update_fields=["modian_enabled"])
    _buy(business, modian_env, manager_user)
    _sell(business, modian_env, manager_user)
    client.force_login(manager_user)
    session = client.session
    session["business_id"] = business.pk
    session.save()

    response = client.get(reverse("reporting:modian_queue"))
    assert response.status_code == 200
    body = response.content.decode()
    assert "صف سامانهٔ مؤدیان" in body
    assert "در انتظار گواهی" in body
    assert "ارسال واقعی انجام نمی‌شود" in body
    assert ModianQueueEntry.objects.count() == 1  # lazy sync on open

    response = client.post(
        reverse("reporting:modian_queue"), {"action": "export"}
    )
    assert response.status_code == 200
    data = json.loads(response.content.decode())
    assert data["format_label"] == "قالب رسمی تأییدنشده"
    assert len(data["entries"]) == 1

    # Turning the switch off stops new queueing; history stays.
    business.modian_enabled = False
    business.save(update_fields=["modian_enabled"])
    _sell(business, modian_env, manager_user, qty=1_000, date="1405/01/20")
    response = client.get(reverse("reporting:modian_queue"))
    assert response.status_code == 200
    assert "در تنظیمات خاموش است" in response.content.decode()
    assert ModianQueueEntry.objects.count() == 1


def test_snapshot_frozen_against_later_edits(business, manager_user, modian_env):
    from apps.commerce.models import VatParameter

    business.modian_enabled = True
    business.vat_enabled = True
    business.save(update_fields=["modian_enabled", "vat_enabled"])
    modian_env["customer"].phone = "09120000000"
    modian_env["customer"].save(update_fields=["phone"])
    _buy(business, modian_env, manager_user)
    _sell(business, modian_env, manager_user)
    sync_queue(business)
    before = export_payload(business)["entries"][0]

    # Later edits everywhere: item label, VAT rate, toggles, buyer identity.
    item = modian_env["item"]
    item.tax_label = Item.TAX_EXEMPT
    item.name = "نام تازه"
    item.save(update_fields=["tax_label", "name"])
    VatParameter.objects.update_or_create(
        business=business, year=1405, defaults={"rate_percent": 20}
    )
    business.vat_enabled = False
    business.save(update_fields=["vat_enabled"])
    customer = modian_env["customer"]
    customer.name = "خریدار تازه"
    customer.phone = "09999999999"
    customer.save(update_fields=["name", "phone"])

    after = export_payload(business)["entries"][0]
    assert after["invoice"] == before["invoice"]
    assert after["invoice"]["tax_total_rial"] == 100_000
    assert after["invoice"]["lines"][0]["tax_rate_percent"] == 10
    assert after["invoice"]["buyer"]["name"] == "مشتری"
    assert after["invoice"]["buyer"]["phone"] == "09120000000"


def test_reversed_invoice_cancelled_and_duplicate_send_blocked(
    business, manager_user, modian_env
):
    from apps.commerce.services import reverse_invoice

    business.modian_enabled = True
    business.modian_certificate_declared = True
    business.save(update_fields=["modian_enabled", "modian_certificate_declared"])
    _buy(business, modian_env, manager_user)
    sale = _sell(business, modian_env, manager_user)
    sync_queue(business)
    entry = ModianQueueEntry.objects.get()

    reverse_invoice(invoice=sale, effective_date=D("1405/01/18"),
                    reason="ابطال آزمایشی", actor=manager_user)
    sync_queue(business)
    entry.refresh_from_db()
    assert entry.status == ModianQueueEntry.STATUS_CANCELLED
    attempt_send(entry, gateway=FakeModianGateway("accept"))
    entry.refresh_from_db()
    assert entry.status == ModianQueueEntry.STATUS_CANCELLED
    assert entry.attempts == 0


def test_incomplete_buyer_and_period_and_internal_id_label(
    business, manager_user, modian_env
):
    business.modian_enabled = True
    business.save(update_fields=["modian_enabled"])
    _buy(business, modian_env, manager_user)
    # Invoice dated in Farvardin, queued "later": period stays Farvardin.
    _sell(business, modian_env, manager_user, date="1405/01/15")
    sync_queue(business)
    entry = ModianQueueEntry.objects.get()
    assert (entry.tax_period_year, entry.tax_period_month) == (1405, 1)
    assert entry.payload_snapshot["tax_period"]["jalali_quarter"] == 1
    # Customer has no phone: explicit warning, not silence.
    assert any("تلفن خریدار" in w for w in entry.buyer_warnings)
    row = export_payload(business)["entries"][0]
    assert row["buyer_warnings"] == entry.buyer_warnings
    assert row["internal_queue_id"] == str(entry.internal_id)
    assert "رسمی نیست" in row["internal_queue_id_note"]
    assert "internal_id" not in row
