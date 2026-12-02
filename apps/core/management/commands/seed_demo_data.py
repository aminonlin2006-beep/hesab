"""Create a repeatable, entirely synthetic Persian Hesabb demonstration dataset."""

from __future__ import annotations

from datetime import date

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.commerce.models import Invoice
from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
from apps.core.models import Business, BusinessMembership, Role
from apps.core.permissions import ROLE_ACCOUNTANT, ROLE_MANAGER, ROLE_OPERATOR
from apps.inventory.models import Item
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.models import Account, FiscalYear
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.treasury.models import FinancialAccount, OpeningBatchLine
from apps.treasury.services import (
    OpeningLineInput,
    create_financial_account,
    post_opening_balance,
    post_cash_sale_invoice,
)
import jdatetime


BUSINESS_CODE = "demo-kasbokar"
DEMO_CREDENTIALS = {
    "hesabb_demo_manager": "Demo-1405-Manager!",
    "hesabb_demo_accountant": "Demo-1405-Accountant!",
    "hesabb_demo_operator": "Demo-1405-Operator!",
}


class Command(BaseCommand):
    help = "Create/update synthetic Persian demo data and sample posted accounting documents."

    @transaction.atomic
    def handle(self, *args, **options):
        User = get_user_model()
        roles = Role.ensure_defaults()
        business, _ = Business.objects.get_or_create(
            code=BUSINESS_CODE,
            defaults={"name": "فروشگاه آزمایشی آفتاب (دادهٔ ساختگی)", "is_active": True},
        )
        business.name = "فروشگاه آزمایشی آفتاب (دادهٔ ساختگی)"
        business.is_active = True
        business.save(update_fields=["name", "is_active", "updated_at"])

        users = {}
        for username, password in DEMO_CREDENTIALS.items():
            user, created = User.objects.get_or_create(
                username=username,
                defaults={"display_name": username.replace("_", " ").title(), "is_active": True},
            )
            if created or not user.check_password(password):
                user.set_password(password)
                user.save(update_fields=["password"])
            users[username] = user
        role_map = {
            "hesabb_demo_manager": ROLE_MANAGER,
            "hesabb_demo_accountant": ROLE_ACCOUNTANT,
            "hesabb_demo_operator": ROLE_OPERATOR,
        }
        for username, role_code in role_map.items():
            BusinessMembership.objects.update_or_create(
                business=business,
                user=users[username],
                defaults={"role": roles[role_code], "is_active": True},
            )

        seed_default_coa(business)
        fy_start = jdatetime.date(1405, 1, 1).togregorian()
        fy_end = jdatetime.date(1405, 12, 29).togregorian()
        fiscal_year = FiscalYear.objects.filter(business=business, name="۱۴۰۵").first()
        if fiscal_year is None:
            fiscal_year = create_fiscal_year(
                business=business, name="۱۴۰۵", start_date=fy_start,
                end_date=fy_end, actor=users["hesabb_demo_manager"],
            )
        cash_account = FinancialAccount.objects.filter(business=business, name="صندوق آزمایشی").first()
        if cash_account is None:
            cash_account = create_financial_account(
                business=business, account_type=FinancialAccount.TYPE_CASH,
                name="صندوق آزمایشی", actor=users["hesabb_demo_manager"],
            )
        bank_account = FinancialAccount.objects.filter(business=business, name="بانک آزمایشی").first()
        if bank_account is None:
            bank_account = create_financial_account(
                business=business, account_type=FinancialAccount.TYPE_BANK,
                name="بانک آزمایشی", account_number="0000000000",
                actor=users["hesabb_demo_manager"],
            )
        warehouse = ensure_default_warehouse(business)
        customer = create_party(
            business=business,
            name="مشتری ساختگی نمونه",
            actor=users["hesabb_demo_manager"],
            phone="09120000000",
            group_name="نمونه آزمایشی",
        ) if not business.parties.filter(name="مشتری ساختگی نمونه").exists() else business.parties.get(name="مشتری ساختگی نمونه")
        vendor = create_party(
            business=business,
            name="فروشنده ساختگی نمونه",
            actor=users["hesabb_demo_manager"],
            is_customer=False,
            is_vendor=True,
            phone="09120000001",
            group_name="نمونه آزمایشی",
        ) if not business.parties.filter(name="فروشنده ساختگی نمونه").exists() else business.parties.get(name="فروشنده ساختگی نمونه")
        revenue = Account.objects.get(business=business, code="4101")
        item = Item.objects.filter(business=business, code="DEMO-001").first()
        if item is None:
            item = create_item(
                business=business, item_type=Item.TYPE_GOODS, code="DEMO-001",
                name="دفتر یادداشت ساختگی", actor=users["hesabb_demo_manager"],
                base_unit="عدد", is_integer_only=True, default_sale_price=150000,
                revenue_account=revenue,
            )
        demo_manager = users["hesabb_demo_manager"]
        demo_date = max(fy_start, min(date.today(), fy_end))
        if not business.opening_batches.filter(status="posted").exists():
            post_opening_balance(
                business=business,
                effective_date=fy_start,
                actor=demo_manager,
                description="افتتاحیهٔ ساختگی برای نمایش سامانه",
                lines=[
                    OpeningLineInput(
                        line_kind=OpeningBatchLine.KIND_CASH_BANK,
                        direction=OpeningBatchLine.DIR_DEBIT,
                        amount_rial=5000000,
                        financial_account=cash_account,
                        description="موجودی آغازین ساختگی صندوق",
                    ),
                    OpeningLineInput(
                        line_kind=OpeningBatchLine.KIND_CASH_BANK,
                        direction=OpeningBatchLine.DIR_DEBIT,
                        amount_rial=10000000,
                        financial_account=bank_account,
                        description="موجودی آغازین ساختگی بانک",
                    ),
                    OpeningLineInput(
                        line_kind=OpeningBatchLine.KIND_INVENTORY,
                        direction=OpeningBatchLine.DIR_DEBIT,
                        amount_rial=2000000,
                        item=item,
                        warehouse=warehouse,
                        qty_milli=20000,
                        description="موجودی آغازین ساختگی کالا",
                    ),
                ],
            )
        if not business.invoices.filter(description="فروش نقدی آزمایشی Stage 8").exists():
            post_cash_sale_invoice(
                business=business,
                effective_date=demo_date,
                party=customer,
                lines=[InvoiceLineInput(item=item, qty_milli=1000, unit_price_rial=150000)],
                financial_account=cash_account,
                actor=demo_manager,
                description="فروش نقدی آزمایشی Stage 8",
                idempotency_key="stage8-demo-cash-sale-v1",
            )
        if not business.invoices.filter(description="خرید آزمایشی ساختگی Stage 8").exists():
            post_invoice(
                business=business, invoice_type=Invoice.TYPE_PURCHASE,
                effective_date=demo_date, party=vendor,
                lines=[InvoiceLineInput(item=item, qty_milli=1000, unit_price_rial=100000)],
                actor=users["hesabb_demo_accountant"],
                description="خرید آزمایشی ساختگی Stage 8",
                idempotency_key="stage8-demo-purchase-v1",
            )

        self.stdout.write(self.style.SUCCESS("Synthetic Stage 8 demo data is ready."))
        self.stdout.write(f"business={business.name} ({business.code})")
        self.stdout.write(f"fiscal_year={fiscal_year.name}; effective_date={demo_date.isoformat()}")
        self.stdout.write(f"customer={customer.name}; vendor={vendor.name}; item={item.name}")
        for username, password in DEMO_CREDENTIALS.items():
            self.stdout.write(f"demo_login={username} password={password}")
