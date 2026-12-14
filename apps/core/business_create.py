"""Phase 3 (B-06): create a business from the UI.

Any authenticated user may create a business and becomes its manager.
Bootstrap mirrors seed_demo_data: manager membership, default COA,
current Jalali fiscal year, default warehouse, walk-in party and a
cash box — so the new business is usable right away. Reached from
the user menu «کسب‌وکارها: تغییر یا ساختن» (core:business_select).
Local imports keep the app dependency graph intact (core is the base).
"""

from __future__ import annotations

import datetime
import re
import secrets

import jdatetime
from django.core.exceptions import ValidationError
from django.db import transaction

from apps.core.models import Business, BusinessMembership, Role
from apps.core.permissions import ROLE_MANAGER
from apps.core.services import record_audit_event
from apps.core.types import today_tehran


def _unique_code(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "business"
    code = base
    while Business.objects.filter(code=code).exists():
        code = f"{base}-{secrets.token_hex(3)}"
    return code


def create_business(*, actor, name: str, ip_address: str | None = None) -> Business:
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValidationError("نام کسب‌وکار الزامی است.")
    if len(clean_name) > 150:
        raise ValidationError("نام کسب‌وکار بیش از حد بلند است.")

    with transaction.atomic():
        business = Business.objects.create(
            name=clean_name,
            code=_unique_code(clean_name),
            is_active=True,
            auto_settle=True,
        )
        roles = Role.ensure_defaults()
        BusinessMembership.objects.create(
            business=business, user=actor, role=roles[ROLE_MANAGER], is_active=True
        )

        from apps.commerce.services import ensure_walkin_party
        from apps.inventory.services import ensure_default_warehouse
        from apps.ledger.services import create_fiscal_year, seed_default_coa
        from apps.treasury.models import FinancialAccount
        from apps.treasury.services import create_financial_account

        seed_default_coa(business, actor, ip_address=ip_address)
        today = today_tehran()
        jyear = jdatetime.date.fromgregorian(date=today).year
        fy_start = jdatetime.date(jyear, 1, 1).togregorian()
        fy_end = jdatetime.date(jyear + 1, 1, 1).togregorian() - datetime.timedelta(days=1)
        create_fiscal_year(
            business=business,
            name=str(jyear),
            start_date=fy_start,
            end_date=fy_end,
            actor=actor,
            ip_address=ip_address,
        )
        ensure_default_warehouse(business)
        ensure_walkin_party(business)
        create_financial_account(
            business=business,
            account_type=FinancialAccount.TYPE_CASH,
            name="صندوق نقدی",
            actor=actor,
            ip_address=ip_address,
        )
        record_audit_event(
            event_type="business_created",
            status="success",
            business=business,
            actor=actor,
            resource_type="Business",
            resource_id=str(business.pk),
            details={"name": business.name, "code": business.code},
            ip_address=ip_address,
        )
    return business
