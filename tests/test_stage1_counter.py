"""PostgreSQL tests for DocumentCounter atomic ON CONFLICT DO UPDATE."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connections

from apps.core.models import Business, DocumentCounter


@pytest.mark.django_db
def test_document_counter_upsert_and_isolation(business):
    other_biz = Business.objects.create(name="کسب‌وکار دوم", code="second-biz")

    assert DocumentCounter.next_number(business.id, "sales_invoice", 1405) == 1
    assert DocumentCounter.next_number(business.id, "sales_invoice", 1405) == 2
    assert DocumentCounter.next_number(business.id, "sales_invoice", 1405) == 3

    # Independent doc_type, fiscal_year_id, and business
    assert DocumentCounter.next_number(business.id, "journal", 1405) == 1
    assert DocumentCounter.next_number(business.id, "sales_invoice", 1406) == 1
    assert DocumentCounter.next_number(other_biz.id, "sales_invoice", 1405) == 1


@pytest.mark.django_db(transaction=True)
def test_document_counter_concurrent_threads_no_duplicates():
    biz = Business.objects.create(name="تست همزمانی شمارنده", code="concurrent-counter")

    def worker(_):
        try:
            return DocumentCounter.next_number(biz.id, "journal", 1405)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=8) as pool:
        numbers = list(pool.map(worker, range(24)))

    assert sorted(numbers) == list(range(1, 25))
