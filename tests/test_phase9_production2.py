"""Phase 9 production stage 2: multi-level BOM, substitute, MRP, QC/WIP,
normal-capacity overhead absorption, variances, batch, station progress."""

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item, StockBalance
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.production.models import (
    BillOfMaterials,
    BomLine,
    OrderMaterialInput,
    ProductionOrder,
    WorkStation,
)
from apps.production.services import (
    generate_purchase_suggestions,
    mrp_plan,
    post_order,
    record_station_progress,
    reverse_order,
    validate_bom,
)
from apps.treasury.models import OpeningBatchLine
from apps.treasury.services import OpeningLineInput, post_opening_balance

pytestmark = pytest.mark.django_db

DATE = jalali_to_gregorian("1405/09/21")


@pytest.fixture
def env2(business, manager_user):
    seed_default_coa(business, manager_user)
    create_fiscal_year(
        business=business, actor=manager_user, name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
    )
    wh = ensure_default_warehouse(business)
    items = {}
    for code, name in [
        ("SEED", "بذر"), ("POT", "گلدان"), ("TRAY", "سینی"),
        ("SAP", "نهال"), ("PLANT", "گیاه نهایی"),
    ]:
        items[code] = create_item(
            business=business, item_type=Item.TYPE_GOODS, code=code,
            name=name, actor=manager_user,
        )
    items["SEED"].default_purchase_price = 10_000
    items["SEED"].save(update_fields=["default_purchase_price"])
    # Opening: 100 seed @10,000, 100 pots @20,000, 100 trays @5,000.
    post_opening_balance(
        business=business,
        effective_date=jalali_to_gregorian("1405/01/10"),
        lines=[
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_INVENTORY, item=items["SEED"],
                warehouse=wh, qty_milli=100_000,
                direction=OpeningBatchLine.DIR_DEBIT, amount_rial=1_000_000,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_INVENTORY, item=items["POT"],
                warehouse=wh, qty_milli=100_000,
                direction=OpeningBatchLine.DIR_DEBIT, amount_rial=2_000_000,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_INVENTORY, item=items["TRAY"],
                warehouse=wh, qty_milli=100_000,
                direction=OpeningBatchLine.DIR_DEBIT, amount_rial=500_000,
            ),
        ],
        actor=manager_user,
    )
    sap_bom = BillOfMaterials.objects.create(
        business=business, product=items["SAP"], name="فرمول نهال",
        output_qty_milli=1000,
    )
    BomLine.objects.create(bom=sap_bom, material=items["SEED"], qty_milli=2000,
                           waste_percent=10)
    pot_line = BomLine.objects.create(
        bom=sap_bom, material=items["POT"], qty_milli=1000,
        substitute=items["TRAY"], substitute_ratio_percent=50,
    )
    plant_bom = BillOfMaterials.objects.create(
        business=business, product=items["PLANT"], name="فرمول گیاه نهایی",
        output_qty_milli=1000,
    )
    BomLine.objects.create(bom=plant_bom, material=items["SAP"], qty_milli=1000)
    return {"wh": wh, "items": items, "sap_bom": sap_bom,
            "plant_bom": plant_bom, "pot_line": pot_line}


def _order(business, env2, bom_key="sap_bom", **kw):
    defaults = dict(
        business=business, bom=env2[bom_key], warehouse=env2["wh"],
        effective_date=DATE, planned_qty_milli=10_000,
        produced_qty_milli=10_000, labor_rial=500_000, overhead_rial=300_000,
    )
    defaults.update(kw)
    return ProductionOrder.objects.create(**defaults)


def _bal(env2, code):
    return StockBalance.objects.get(item=env2["items"][code], warehouse=env2["wh"])


def test_mrp_multi_level_netting_and_purchase_suggestion(business, manager_user, env2):
    # 60 final plants need 60 saplings (none in stock) -> seed 60*2*1.1=132
    # gross, 100 in stock, shortage 32; pots 60 gross, covered by stock.
    plan = mrp_plan(bom=env2["plant_bom"], planned_qty_milli=60_000,
                    warehouse=env2["wh"])
    by_code = {row["item"].code: row for row in plan}
    assert by_code["SAP"]["is_semi_finished"] is True
    assert by_code["SAP"]["net_qty_milli"] == 60_000
    assert by_code["SEED"]["gross_qty_milli"] == 132_000
    assert by_code["SEED"]["suggested_purchase_qty_milli"] == 32_000
    assert by_code["SEED"]["estimated_cost_rial"] == 320_000
    assert by_code["POT"]["suggested_purchase_qty_milli"] == 0
    suggestions = generate_purchase_suggestions(
        bom=env2["plant_bom"], planned_qty_milli=60_000,
        warehouse=env2["wh"], actor=manager_user,
    )
    assert [(s.material.code, s.shortage_qty_milli) for s in suggestions] == [
        ("SEED", 32_000)
    ]


def test_semi_finished_child_then_parent_order(business, manager_user, env2):
    child = _order(business, env2)
    post_order(order=child, actor=manager_user)
    child.refresh_from_db()
    assert child.product_cost_rial == 1_220_000  # stage-1 sapling numbers
    parent = _order(
        business, env2, bom_key="plant_bom", parent_order=child,
        labor_rial=100_000, overhead_rial=0, batch_code="BATCH-1",
    )
    entry = post_order(order=parent, actor=manager_user)
    parent.refresh_from_db()
    # 10 saplings @122,000 moving average + 100,000 labor.
    assert parent.materials_cost_rial == 1_220_000
    assert parent.total_cost_rial == 1_320_000
    assert parent.unit_cost_rial == 132_000
    assert parent.batch_code == "BATCH-1"
    assert parent.qc_status == "passed"
    lines = list(entry.lines.all())
    assert sum(ln.debit for ln in lines) == sum(ln.credit for ln in lines)
    assert _bal(env2, "SAP").qty_milli == 0
    assert _bal(env2, "PLANT").value_rial == 1_320_000


def test_qc_wip_overhead_absorption_and_variances(business, manager_user, env2):
    station = WorkStation.objects.create(
        business=business, name="گلخانه",
        normal_capacity_qty_milli=20_000, fixed_overhead_pool_rial=400_000,
    )
    order = _order(
        business, env2, produced_qty_milli=8_000, waste_qty_milli=1_000,
        qc_rejected_qty_milli=1_000, wip_qty_milli=2_000,
        wip_completion_percent=50, labor_rial=600_000,
        standard_labor_rial=500_000, overhead_rial=300_000,
        workstation=station, batch_code="QC-1",
    )
    entry = post_order(order=order, actor=manager_user)
    order.refresh_from_db()
    # Started 12: seed 27 @10,000 + pots 12 @20,000 = 510,000 materials.
    assert order.materials_cost_rial == 510_000
    # Equivalent units: 8 + 1 waste + 1 QC + 2*50% WIP = 11.
    assert order.equivalent_units_milli == 11_000
    # Absorbed overhead: 400,000 * 11/20 = 220,000; variance 80,000.
    assert order.overhead_absorbed_rial == 220_000
    assert order.overhead_variance_rial == 80_000
    assert order.labor_variance_rial == 100_000
    # Total 510,000 + 600,000 + 220,000 = 1,330,000 over 11 equivalent units.
    assert order.total_cost_rial == 1_330_000
    assert order.waste_cost_rial == 120_909
    assert order.qc_cost_rial == 120_909
    assert order.wip_cost_rial == 120_909
    assert order.product_cost_rial == 1_330_000 - 3 * 120_909
    assert order.qc_status == "partial"
    lines = list(entry.lines.all())
    assert sum(ln.debit for ln in lines) == sum(ln.credit for ln in lines)
    wip = [(ln.debit, ln.credit) for ln in lines if ln.account.code == "1109"]
    assert sum(d for d, _ in wip) - sum(c for _, c in wip) == order.wip_cost_rial
    # Station progress equivalent units: started 12 at 50% = 6.
    progress = record_station_progress(
        order=order, workstation=station, sequence=1, completion_percent=50
    )
    assert progress.equivalent_units_milli == 6_000
    # Reversal restores stock and reverses the whole journal incl. WIP share.
    reverse_order(order=order, actor=manager_user, effective_date=DATE,
                  reason="برگشت تست مرحله دوم")
    assert _bal(env2, "SEED").qty_milli == 100_000
    assert _bal(env2, "SAP").qty_milli == 0


def test_substitute_and_actual_consumption_variance(business, manager_user, env2):
    order = _order(business, env2, labor_rial=0, overhead_rial=0)
    # Pots replaced by trays at 50% ratio: standard 5 trays, actual 6 trays.
    OrderMaterialInput.objects.create(
        order=order, bom_line=env2["pot_line"], use_substitute=True,
        actual_qty_milli=6_000,
    )
    post_order(order=order, actor=manager_user)
    order.refresh_from_db()
    consumption = order.consumptions.get(material=env2["items"]["TRAY"])
    assert consumption.is_substitute is True
    assert consumption.standard_qty_milli == 5_000
    assert consumption.qty_milli == 6_000
    assert consumption.cost_rial == 30_000  # 6 trays @5,000
    assert consumption.variance_rial == 5_000  # 1 extra tray
    assert order.material_variance_rial == 5_000
    assert _bal(env2, "POT").qty_milli == 100_000  # pots untouched
    assert _bal(env2, "TRAY").qty_milli == 94_000


def test_multi_level_cycle_rejected(business, manager_user, env2):
    # Sapling BOM already uses seed/pot; make seed's BOM use sapling -> cycle
    # when validating the plant BOM through sapling -> seed -> sapling.
    seed_bom = BillOfMaterials.objects.create(
        business=business, product=env2["items"]["SEED"], output_qty_milli=1000
    )
    BomLine.objects.create(bom=seed_bom, material=env2["items"]["SAP"],
                           qty_milli=1000)
    with pytest.raises(ValidationError):
        validate_bom(env2["plant_bom"])


def test_stage2_pages_open(client, manager_user, business, env2):
    from tests.test_ui1_ci_fixes import _login

    _login(client, manager_user, business)
    for name in ("production:workstation_list", "production:mrp"):
        assert client.get(reverse(name)).status_code == 200, name
