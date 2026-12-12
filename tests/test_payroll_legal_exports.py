"""Phase 7 legal exports: DSK byte structure/values, internal tax report, UI.

Physical structure is asserted against the official ListDisk v6.5 sample
headers (KAR 25 fields/311-byte records/833-byte header, WOR 29/469/961,
dBase III 0x03, codepage byte 0x7E). Record-filling semantics that the empty
samples cannot prove are documented in docs/payroll-legal-exports.md.
"""

import datetime
import struct

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from apps.payroll.exports import (
    KAR_FIELDS,
    WOR_FIELDS,
    build_dsk_export,
    build_tax_report_csv,
)
from apps.payroll.models import Employee, WorkshopProfile
from apps.payroll.services import build_run

pytestmark = pytest.mark.django_db


def _parse_dbf(raw: bytes):
    assert raw[0] == 0x03  # dBase III
    assert raw[29] == 0x7E  # Windows-1256
    count = struct.unpack_from("<I", raw, 4)[0]
    header_len = struct.unpack_from("<H", raw, 8)[0]
    record_len = struct.unpack_from("<H", raw, 10)[0]
    fields = []
    offset = 32
    while raw[offset] != 0x0D:
        desc = raw[offset:offset + 32]
        name = desc[:11].split(b"\x00")[0].decode("ascii")
        fields.append((name, chr(desc[11]), desc[16], desc[17]))
        offset += 32
    assert header_len == offset + 1
    assert record_len == 1 + sum(f[2] for f in fields)
    assert len(raw) == header_len + count * record_len + 1
    assert raw[-1] == 0x1A  # EOF
    records = []
    for i in range(count):
        start = header_len + i * record_len
        assert raw[start] == 0x20  # not deleted
        pos = start + 1
        record = {}
        for name, ftype, length, _decimals in fields:
            chunk = raw[pos:pos + length]
            pos += length
            record[name] = (
                chunk.decode("cp1256").strip()
                if ftype == "C"
                else int(chunk.decode("ascii").strip() or 0)
            )
        records.append(record)
    return fields, records


def _employee(business, **kw):
    defaults = dict(
        first_name="علی", last_name="کارگر", father_name="حسن",
        national_code="0012345678", insurance_number="12345678",
        id_number="1234", id_place="تهران", sex=Employee.SEX_MALE,
        birth_date=datetime.date(1990, 3, 21),
        start_date=datetime.date(2024, 3, 20),
        job_title="کارگر گلخانه",
    )
    defaults.update(kw)
    return Employee.objects.create(business=business, **defaults)


@pytest.fixture
def export_run(business, manager_user):
    WorkshopProfile.objects.create(
        business=business, workshop_code="1234567890",
        workshop_name="گلخانهٔ نمونه", employer_name="کارفرمای نمونه",
        address="تهران", list_number="1",
    )
    _employee(business)  # single, minimum wage
    _employee(
        business, first_name="رضا", national_code="0012345679",
        insurance_number="12345679", is_married=True, eligible_children=1,
        seniority_eligible=True,
    )
    _employee(
        business, first_name="موقت", is_insured=False, is_temporary=True,
        wage_type=Employee.WAGE_AGREED, agreed_monthly_rial=200_000_000,
        national_code="", insurance_number="", father_name="", sex="",
    )
    return build_run(
        business=business, actor=manager_user, year=1405, month=9,
        days_in_month=30, effective_date=datetime.date(2026, 12, 21),
    )


def test_dsk_structure_matches_official_sample_headers(export_run):
    export = build_dsk_export(export_run)
    kar_fields, kar_records = _parse_dbf(export.kar_bytes)
    wor_fields, wor_records = _parse_dbf(export.wor_bytes)
    assert [(n, t, l) for n, t, l, _ in kar_fields] == KAR_FIELDS
    assert [(n, t, l) for n, t, l, _ in wor_fields] == WOR_FIELDS
    assert all(decimals == 0 for *_rest, decimals in kar_fields + wor_fields)
    assert len(export.kar_bytes) == 833 + 311 + 1
    # Only the 2 insured employees; the uninsured temporary is excluded.
    assert len(wor_records) == 2
    assert len(export.wor_bytes) == 961 + 2 * 469 + 1
    assert len(kar_records) == 1
    assert export.warnings  # unverified warning is always present


def test_dsk_values_match_research_examples_and_totals(export_run):
    export = build_dsk_export(export_run)
    _kf, kar = _parse_dbf(export.kar_bytes)
    _wf, wor = _parse_dbf(export.wor_bytes)
    kar = kar[0]
    by_insurance = {r["DSW_ID1"]: r for r in wor}
    single = by_insurance["12345678"]
    married = by_insurance["12345679"]

    # Research example 1: single minimum wage, 30 days.
    assert single["DSW_ROOZ"] == 5_541_850
    assert single["DSW_INC"] == 0
    assert single["DSW_MAH"] == (5_541_850 + 0) * 30
    assert single["DSW_MAZ"] == 52_000_000  # housing + bon
    assert single["DSW_MASH"] == 218_255_500
    assert single["DSW_TOTL"] == 218_255_500
    assert single["DSW_BIME"] == 15_277_885
    assert single["DSW_SPOUSE"] == "0"
    assert single["DSW_SEX"] == "مرد"
    assert single["DSW_BDATE"] == "13690101"  # Jalali, no slashes
    assert single["PER_NATCOD"] == "0012345678"
    assert single["DSW_JOB"] == "024032"

    # Research example 2: married, one child, seniority.
    assert married["DSW_INC"] == 166_667
    # Official formula, incl. the known 10-Rial daily/monthly seniority gap.
    assert married["DSW_MAH"] == (5_541_850 + 166_667) * 30
    assert married["DSW_SPOUSE"] == "5000000"
    assert married["DSW_MASH"] == married["DSW_MAH"] + 52_000_000 + 5_000_000
    assert married["DSW_TOTL"] == married["DSW_MASH"] + 16_625_550
    assert married["DSW_BIME"] == 15_977_885

    # KAR totals reconcile with WOR rows (zero discrepancy).
    assert kar["DSK_ID"] == "1234567890"
    # Combining hamza has no Windows-1256 byte and is dropped.
    assert kar["DSK_NAME"] == "گلخانه نمونه"
    assert kar["DSK_YY"] == 5 and kar["DSK_MM"] == 9
    assert kar["DSK_NUM"] == 2
    assert kar["DSK_TDD"] == 60
    assert kar["DSK_TMAH"] == sum(r["DSW_MAH"] for r in wor)
    assert kar["DSK_TMASH"] == sum(r["DSW_MASH"] for r in wor)
    assert kar["DSK_TTOTL"] == sum(r["DSW_TOTL"] for r in wor)
    assert kar["DSK_TBIME"] == sum(r["DSW_BIME"] for r in wor)
    assert kar["DSK_INC"] == 166_667 * 30
    assert kar["DSK_SPOUSE"] == 5_000_000
    assert kar["DSK_TKOSO"] > 0 and kar["DSK_BIC"] > 0
    assert kar["MON_PYM"] == "000"


def test_dsk_missing_identity_blocks_export(business, manager_user):
    _employee(business, insurance_number="", national_code="")
    run = build_run(
        business=business, actor=manager_user, year=1405, month=9,
        days_in_month=30, effective_date=datetime.date(2026, 12, 21),
    )
    with pytest.raises(ValidationError) as exc:
        build_dsk_export(run)
    messages = " ".join(exc.value.messages)
    assert "پروفایل کارگاه" in messages


def test_tax_report_is_internal_and_includes_everyone(export_run):
    raw = build_tax_report_csv(export_run)
    text = raw.decode("utf-8-sig")
    assert "فایل قانونی ارسال نیست" in text
    assert "علی کارگر" in text
    assert "موقت کارگر" in text  # uninsured still in the Article 86 list
    assert "جمع ماه" in text
    # Both insured minimum-wage slips and the agreed temporary pay no tax.
    assert ",0," in text


def test_export_downloads_and_workshop_page(client, export_run, manager_user):
    client.force_login(manager_user)
    session = client.session
    session["active_business_id"] = export_run.business.pk
    session.save()
    for kind, filename in [
        ("dsk-kar", "DSKKAR00.DBF"),
        ("dsk-wor", "DSKWOR00.DBF"),
        ("tax-report", "salary-tax-report-1405-09.csv"),
    ]:
        response = client.get(reverse("payroll:run_export", args=[export_run.pk, kind]))
        assert response.status_code == 200, kind
        assert filename in response["Content-Disposition"]
    detail = client.get(reverse("payroll:run_detail", args=[export_run.pk]))
    assert "تأییدنشده" in detail.content.decode()
    assert client.get(reverse("payroll:workshop_profile")).status_code == 200


def test_list_number_defaults_to_01_per_official_guide(export_run):
    profile = WorkshopProfile.objects.get(business=export_run.business)
    profile.list_number = ""
    profile.save(update_fields=["list_number"])
    export = build_dsk_export(export_run)
    _fields, kar_records = _parse_dbf(export.kar_bytes)
    _fields, wor_records = _parse_dbf(export.wor_bytes)
    assert kar_records[0]["DSK_LISTNO"] == "01"
    assert all(r["DSW_LISTNO"] == "01" for r in wor_records)


def test_workshop_code_must_be_ten_digits(export_run):
    profile = WorkshopProfile.objects.get(business=export_run.business)
    for bad_code in ("12345", "123456789a", "۱۲۳۴۵۶۷۸۹۰"):
        profile.workshop_code = bad_code
        profile.save(update_fields=["workshop_code"])
        with pytest.raises(ValidationError, match="۱۰ رقم"):
            build_dsk_export(export_run)
    profile.workshop_code = "1234567890"
    profile.save(update_fields=["workshop_code"])
    assert build_dsk_export(export_run).kar_bytes


def test_dsk_maz_uses_insurable_housing_and_excludes_consumable(export_run):
    slip = export_run.payslips.filter(employee__insurance_number="12345678").get()
    slip.housing_insurable_rial = 9_000_000
    slip.consumable_allowance_rial = 30_000_000
    slip.save(update_fields=["housing_insurable_rial", "consumable_allowance_rial"])
    export = build_dsk_export(export_run)
    _fields, wor = _parse_dbf(export.wor_bytes)
    single = {r["DSW_ID1"]: r for r in wor}["12345678"]
    # MAZ/MASH carry only insurable housing + bon; the non-insurable parts
    # (21M housing remainder + 30M consumables) sit in TOTL only.
    assert single["DSW_MAZ"] == 9_000_000 + 22_000_000
    assert single["DSW_MASH"] == single["DSW_MAH"] + 31_000_000
    assert single["DSW_TOTL"] == single["DSW_MASH"] + 51_000_000


def test_insurance_number_must_be_eight_digits(export_run):
    emp = Employee.objects.filter(business=export_run.business, is_insured=True).first()
    # Field is max_length=8, so a 10-digit value cannot even be stored;
    # a short value exercises the same export validation.
    emp.insurance_number = "1234567"
    emp.save(update_fields=["insurance_number"])
    with pytest.raises(ValidationError, match="۸ رقم"):
        build_dsk_export(export_run)
