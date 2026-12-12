"""Phase 8 production stage 1: BOM, P-36 balanced posting, waste, shortage, reversal."""

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item, StockBalance
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.production.models import BillOfMaterials, BomLine, ProductionOrder
from apps.production.services import consumption_qty_milli, post_order, reverse_order
from apps.treasury.models import OpeningBatchLine
from apps.treasury.services import OpeningLineInput, post_opening_balance

pytestmark = pytest.mark.django_db

DATE = jalali_to_gregorian("1405/09/21")


@pytest.fixture
def prod_env(business, manager_user):
    seed_default_coa(business, manager_user)
    create_fiscal_year(
        business=business, actor=manager_user, name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
    )
    wh = ensure_default_warehouse(business)
    seed = create_item(business=business, item_type=Item.TYPE_GOODS, code="SEED",
                       name="بذر", actor=manager_user)
    pot = create_item(business=business, item_type=Item.TYPE_GOODS, code="POT",
                      name="گلدان", actor=manager_user)
    sapling = create_item(business=business, item_type=Item.TYPE_GOODS, code="SAP",
                          name="نهال", actor=manager_user)
    # Opening stock: 100 seed @ 10,000 rial, 100 pots @ 20,000 rial.
    post_opening_balance(
        business=business,
        effective_date=jalali_to_gregorian("1405/01/10"),
        lines=[
            OpeningLineInput(line_kind=OpeningBatchLine.KIND_INVENTORY, item=seed,
                             warehouse=wh, qty_milli=100_000,
                             direction=OpeningBatchLine.DIR_DEBIT, amount_rial=1_000_000),
            OpeningLineInput(line_kind=OpeningBatchLine.KIND_INVENTORY, item=pot,
                             warehouse=wh, qty_milli=100_000,
                             direction=OpeningBatchLine.DIR_DEBIT, amount_rial=2_000_000),
        ],
        actor=manager_user,
    )
    bom = BillOfMaterials.objects.create(
        business=business, product=sapling, name="فرمول نهال", output_qty_milli=1000
    )
    BomLine.objects.create(bom=bom, material=seed, qty_milli=2000, waste_percent=10)
    BomLine.objects.create(bom=bom, material=pot, qty_milli=1000)
    return {"wh": wh, "seed": seed, "pot": pot, "sapling": sapling, "bom": bom}


def _order(business, env, **kw):
    defaults = dict(
        business=business, bom=env["bom"], warehouse=env["wh"], effective_date=DATE,
        planned_qty_milli=10_000, produced_qty_milli=10_000,
        labor_rial=500_000, overhead_rial=300_000,
    )
    defaults.update(kw)
    return ProductionOrder.objects.create(**defaults)


def _balance(env, item):
    return StockBalance.objects.get(item=item, warehouse=env["wh"])


def test_consumption_qty_includes_standard_waste(prod_env):
    line = prod_env["bom"].lines.get(material=prod_env["seed"])
    # 2 per sapling + 10% standard waste, for 10 saplings = 22.
    assert consumption_qty_milli(line, prod_env["bom"], 10_000) == 22_000


def test_post_order_costs_and_balances(business, manager_user, prod_env):
    order = _order(business, prod_env)
    entry = post_order(order=order, actor=manager_user)
    order.refresh_from_db()
    # Materials: 22 seed @10,000 + 10 pots @20,000 = 420,000.
    assert order.materials_cost_rial == 420_000
    assert order.total_cost_rial == 420_000 + 800_000
    assert order.product_cost_rial == 1_220_000
    assert order.unit_cost_rial == 122_000
    assert order.status == ProductionOrder.STATUS_POSTED
    lines = list(entry.lines.all())
    assert sum(ln.debit for ln in lines) == sum(ln.credit for ln in lines)
    by_code = {}
    for ln in lines:
        d, c = by_code.get(ln.account.code, (0, 0))
        by_code[ln.account.code] = (d + ln.debit, c + ln.credit)
    assert by_code["1109"] == (1_220_000, 1_220_000)  # WIP nets to zero
    assert by_code["2103"] == (0, 800_000)
    assert _balance(prod_env, prod_env["seed"]).qty_milli == 78_000
    assert _balance(prod_env, prod_env["pot"]).qty_milli == 90_000
    sap = _balance(prod_env, prod_env["sapling"])
    assert (sap.qty_milli, sap.value_rial) == (10_000, 1_220_000)


def test_abnormal_waste_expensed_not_in_product_cost(business, manager_user, prod_env):
    # 9 good + 1 abnormal waste: materials for 10, total 1,220,000,
    # waste share 122,000 to P&L, product keeps 1,098,000.
    order = _order(business, prod_env, produced_qty_milli=9_000, waste_qty_milli=1_000)
    entry = post_order(order=order, actor=manager_user)
    order.refresh_from_db()
    assert order.waste_cost_rial == 122_000
    assert order.product_cost_rial == 1_098_000
    assert order.unit_cost_rial == 122_000
    waste_lines = [ln for ln in entry.lines.all() if ln.account.code == "5102"]
    assert [(ln.debit, ln.credit) for ln in waste_lines] == [(122_000, 0)]
    sap = _balance(prod_env, prod_env["sapling"])
    assert (sap.qty_milli, sap.value_rial) == (9_000, 1_098_000)


def test_shortage_blocked_by_negative_policy(business, manager_user, prod_env):
    business.negative_inventory_policy = business.NEG_INV_BLOCK
    business.save(update_fields=["negative_inventory_policy"])
    order = _order(business, prod_env, produced_qty_milli=100_000)
    with pytest.raises(ValidationError):
        post_order(order=order, actor=manager_user)
    order.refresh_from_db()
    assert order.status == ProductionOrder.STATUS_DRAFT
    assert _balance(prod_env, prod_env["seed"]).qty_milli == 100_000


def test_shortage_allowed_policy_marks_provisional(business, manager_user, prod_env):
    business.negative_inventory_policy = business.NEG_INV_ALLOW
    business.save(update_fields=["negative_inventory_policy"])
    order = _order(business, prod_env, produced_qty_milli=60_000)
    post_order(order=order, actor=manager_user)
    order.refresh_from_db()
    assert order.is_provisional is True
    assert _balance(prod_env, prod_env["seed"]).qty_milli < 0


def test_reverse_order_restores_stock(business, manager_user, prod_env):
    order = _order(business, prod_env)
    post_order(order=order, actor=manager_user)
    reverse_order(order=order, actor=manager_user, effective_date=DATE,
                  reason="برگشت تست")
    order.refresh_from_db()
    assert order.status == ProductionOrder.STATUS_REVERSED
    assert _balance(prod_env, prod_env["seed"]).qty_milli == 100_000
    assert _balance(prod_env, prod_env["pot"]).qty_milli == 100_000
    sap = _balance(prod_env, prod_env["sapling"])
    assert (sap.qty_milli, sap.value_rial) == (0, 0)


def test_production_pages_open(client, manager_user, business, prod_env):
    from tests.test_ui1_ci_fixes import _login

    _login(client, manager_user, business)
    for name in ("production:order_list", "production:order_create",
                 "production:bom_list", "production:bom_create"):
        assert client.get(reverse(name)).status_code == 200, name
    order = _order(business, prod_env)
    resp = client.get(reverse("production:order_detail", args=[order.pk]))
    assert resp.status_code == 200
    assert "کارت تولید" in resp.content.decode()
