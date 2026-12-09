"""CodeRabbit review 3, trimmed scope (PR #4, gem/print-live-search).

Amin's decision 2026-12-09 15:18: ONLY item R3-10 is fixed in this round;
R3-1..R3-9 and R3-11 are deferred to the project's final stages (list:
~/workspace/hesab-print-live-search-deferred.md).

R3-10 (architecture, Minor): a Treasury form opened for one business can
create a party in another business after a session-wide business switch —
the form did not send its origin business, so Commerce resolved the replay
key against whichever business was active when the POST arrived. Fix: the
form sends the business that rendered it (``businessId``), and the server
rejects a mismatch before creating anything.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _invoice_env
from tests.test_ui1_ci_fixes import _login

JS = Path(__file__).resolve().parent.parent / "static" / "js" / "hesabb_forms.js"
TEMPLATES = Path(__file__).resolve().parent.parent / "templates"


@pytest.mark.django_db
def test_quick_create_rejects_other_business(client, manager_user):
    from apps.commerce.models import Party
    from apps.core.models import Business, BusinessMembership, Role
    from apps.core.permissions import ROLE_MANAGER

    biz, customer, items = _invoice_env(manager_user)
    other = Business.objects.create(name="فروشگاه دوم", code="second-biz")
    BusinessMembership.objects.create(
        business=other, user=manager_user, role=Role.objects.get(code=ROLE_MANAGER), is_active=True
    )
    _login(client, manager_user, biz)
    url = reverse("commerce:party_quick_create")

    # The form was rendered for biz; the session has since moved to other.
    resp = client.post(url, {"name": "شخص اشتباه", "business_id": str(other.id)})
    assert resp.status_code == 400, resp.content.decode("utf-8")[:500]
    assert "تازه‌کنید" in resp.json()["error"]
    assert not Party.objects.filter(business=biz, name="شخص اشتباه").exists()
    assert not Party.objects.filter(business=other, name="شخص اشتباه").exists()

    # Matching origin business: created in biz.
    resp = client.post(url, {"name": "شخص درست", "business_id": str(biz.id)})
    assert resp.status_code == 200, resp.content.decode("utf-8")[:500]
    assert Party.objects.filter(business=biz, name="شخص درست").exists()

    # No business_id (older client): previous session behaviour is kept.
    resp = client.post(url, {"name": "شخص قدیمی"})
    assert resp.status_code == 200, resp.content.decode("utf-8")[:500]
    assert Party.objects.filter(business=biz, name="شخص قدیمی").exists()


def test_quick_create_calls_send_origin_business():
    js = JS.read_text(encoding="utf-8")
    # All four party quick-create calls send the rendering business.
    assert js.count("business_id: cfg.businessId") == 4
    # The derived factories (party adjustment, multi-pay) pass it through.
    assert js.count("quickPartyUrl: cfg.quickPartyUrl, businessId: cfg.businessId });") == 2
    for template in (
        "commerce/invoice_form.html",
        "treasury/tx_form.html",
        "treasury/cheque_form.html",
        "treasury/multi_pay_form.html",
        "treasury/party_adjustment_form.html",
    ):
        html = (TEMPLATES / template).read_text(encoding="utf-8")
        assert "businessId: {{ active_business.id }}" in html, template
