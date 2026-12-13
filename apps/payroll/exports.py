"""Legal payroll exports (phase 7): insurance DSK files + internal tax report.

Physical DSK structure is certain from the official ListDisk v6.5 sample
headers (dBase III, codepage byte 0x7E = Windows-1256, KAR 25 fields/311-byte
records, WOR 29 fields/469-byte records, all numerics 0 decimals). The
samples are empty (0 records), so record-filling behaviour (blank vs zero,
alignment, DSW_SPOUSE string format, DSK_RATE/PRATE/BIMH/KIND values, MAZ
composition) is NOT verified; see docs/payroll-legal-exports.md. Nothing here
is "ready to submit" until a real test upload with the employer login passes.

The salary-tax WP/WH format seen in research is only a tampered secondary
copy of the 1404 budget booklet, not an official current source, so no legal
salary-tax file is built; only an internal CSV report is produced. Building
one is gated on an official current sample/guide plus a test upload.
"""

from __future__ import annotations

import csv
import datetime
import io
import struct
from dataclasses import dataclass

from django.core.exceptions import ValidationError

from apps.core.types import gregorian_to_jalali
from apps.reporting.exporters import sanitize_spreadsheet_cell as _safe
from apps.payroll.models import Employee, PayrollRun, Payslip, WorkshopProfile

# (name, type, length) in exact sample-header order; decimals are all 0.
KAR_FIELDS = [
    ("DSK_ID", "C", 10), ("DSK_NAME", "C", 30), ("DSK_FARM", "C", 30),
    ("DSK_ADRS", "C", 40), ("DSK_KIND", "N", 1), ("DSK_YY", "N", 2),
    ("DSK_MM", "N", 2), ("DSK_LISTNO", "C", 12), ("DSK_DISC", "C", 30),
    ("DSK_NUM", "N", 5), ("DSK_TDD", "N", 6), ("DSK_TROOZ", "N", 12),
    ("DSK_TMAH", "N", 12), ("DSK_TMAZ", "N", 12), ("DSK_TMASH", "N", 12),
    ("DSK_TTOTL", "N", 12), ("DSK_TBIME", "N", 12), ("DSK_TKOSO", "N", 12),
    ("DSK_BIC", "N", 12), ("DSK_RATE", "N", 5), ("DSK_PRATE", "N", 2),
    ("DSK_BIMH", "N", 12), ("MON_PYM", "C", 3), ("DSK_INC", "N", 12),
    ("DSK_SPOUSE", "N", 12),
]
WOR_FIELDS = [
    ("DSW_ID", "C", 10), ("DSW_YY", "N", 2), ("DSW_MM", "N", 2),
    ("DSW_LISTNO", "C", 12), ("DSW_ID1", "C", 8), ("DSW_FNAME", "C", 60),
    ("DSW_LNAME", "C", 60), ("DSW_DNAME", "C", 60), ("DSW_IDNO", "C", 15),
    ("DSW_IDPLC", "C", 30), ("DSW_IDATE", "C", 8), ("DSW_BDATE", "C", 8),
    ("DSW_SEX", "C", 3), ("DSW_NAT", "C", 10), ("DSW_OCP", "C", 50),
    ("DSW_SDATE", "C", 8), ("DSW_EDATE", "C", 8), ("DSW_DD", "N", 2),
    ("DSW_ROOZ", "N", 12), ("DSW_MAH", "N", 12), ("DSW_MAZ", "N", 12),
    ("DSW_MASH", "N", 12), ("DSW_TOTL", "N", 12), ("DSW_BIME", "N", 12),
    ("DSW_PRATE", "N", 2), ("DSW_JOB", "C", 6), ("PER_NATCOD", "C", 10),
    ("DSW_INC", "N", 12), ("DSW_SPOUSE", "C", 10),
]

DEFAULT_JOB_CODE = "024032"  # secondary source: simple (non-hard) job code
CODEPAGE_BYTE = 0x7E  # Windows-1256


@dataclass
class DskExport:
    kar_bytes: bytes
    wor_bytes: bytes
    warnings: list[str]


def _encode_char(value: str, length: int, field: str, warnings: list[str]) -> bytes:
    text = (value or "").strip()
    # ZWNJ and combining marks (e.g. hamza above heh) have no cp1256 byte;
    # behaviour in ListDisk is unverified, so ZWNJ becomes space, marks drop.
    text = text.replace("\u200c", " ")
    text = "".join(ch for ch in text if not ("\u064b" <= ch <= "\u0655" or ch == "\u0640"))
    try:
        raw = text.encode("cp1256")
    except UnicodeEncodeError:
        raw = text.encode("cp1256", errors="replace")
        warnings.append(f"فیلد {field}: نویسه‌ای خارج از Windows-1256 با «؟» جایگزین شد.")
    if len(raw) > length:
        warnings.append(f"فیلد {field}: متن بلندتر از {length} بایت بریده شد.")
        raw = raw[:length]
    return raw.ljust(length, b" ")


def _encode_num(value: int, length: int, field: str) -> bytes:
    text = str(int(value))
    if len(text) > length:
        raise ValidationError(f"مقدار فیلد {field} از طول مجاز ({length}) بیشتر است: {text}")
    return text.rjust(length, " ").encode("ascii")


def write_dbf(fields: list[tuple[str, str, int]], records: list[dict],
              *, today: datetime.date | None = None,
              warnings: list[str] | None = None) -> bytes:
    """Write a dBase III file exactly in the official sample's physical shape."""
    warnings = warnings if warnings is not None else []
    today = today or datetime.date.today()
    header_len = 32 + 32 * len(fields) + 1
    record_len = 1 + sum(length for _, _, length in fields)
    header = bytearray(32)
    header[0] = 0x03  # dBase III, no memo
    header[1] = today.year - 1900
    header[2] = today.month
    header[3] = today.day
    struct.pack_into("<I", header, 4, len(records))
    struct.pack_into("<H", header, 8, header_len)
    struct.pack_into("<H", header, 10, record_len)
    header[29] = CODEPAGE_BYTE
    out = bytearray(header)
    for name, ftype, length in fields:
        desc = bytearray(32)
        raw_name = name.encode("ascii")
        desc[: len(raw_name)] = raw_name
        desc[11] = ord(ftype)
        desc[16] = length
        desc[17] = 0  # decimals
        out += desc
    out.append(0x0D)
    for record in records:
        out.append(0x20)  # not deleted
        for name, ftype, length in fields:
            value = record.get(name, "" if ftype == "C" else 0)
            if ftype == "C":
                out += _encode_char(str(value), length, name, warnings)
            else:
                out += _encode_num(int(value), length, name)
    out.append(0x1A)  # EOF
    return bytes(out)


def _jalali_yyyymmdd(value: datetime.date | None) -> str:
    if value is None:
        return ""
    j = gregorian_to_jalali(value)
    return f"{j.year:04d}{j.month:02d}{j.day:02d}"


def _paid_days(slip: Payslip) -> int:
    """Days the wage and the insurance are paid for: worked + paid leave (art. 64).

    Review 2026-12-13: DSW_DD used days_worked only, so with paid leave the
    file showed fewer days than the payslip paid and insured.
    """
    return slip.days_worked + slip.paid_leave_days


def _daily_wage(slip: Payslip) -> int:
    days = _paid_days(slip)
    if days == 0:
        return 0
    if slip.employee.wage_type == Employee.WAGE_LABOUR:
        return slip.run.parameter.min_daily_wage_rial
    # Agreed wage: daily equivalent of the prorated monthly base (unverified).
    return round(slip.base_wage_rial / days)


def _seniority_daily(slip: Payslip) -> int:
    if slip.employee.wage_type == Employee.WAGE_LABOUR and slip.employee.seniority_eligible:
        return slip.run.parameter.seniority_daily_rial
    return 0


def wor_record(run: PayrollRun, profile: WorkshopProfile, slip: Payslip) -> dict:
    emp = slip.employee
    rooz = _daily_wage(slip)
    inc = _seniority_daily(slip)
    # Official formula: DSW_MAH = (DSW_ROOZ + DSW_INC) * DSW_DD.
    days = _paid_days(slip)
    mah = (rooz + inc) * days
    # MAZ composition is unverified; spouse is reported separately and the
    # official note puts it inside MASH/TOTL, so MAZ excludes it here.
    # Housing enters MAZ/MASH only through its insurable part and the
    # consumables allowance is not insurable, so both non-insurable parts
    # sit in TOTL only (like the child allowance). With default parameters
    # (insurable = paid housing, consumables = 0) this is unchanged.
    # Review 2026-12-13: overtime, night, holiday and shift premiums are
    # insurable (the payslip's insurance base and DSW_BIME include them), so
    # they belong in MAZ too; before, MASH lacked them while BIME had them.
    maz = (
        slip.housing_insurable_rial + slip.bon_rial + slip.extra_allowances_rial
        + slip.overtime_rial + slip.night_rial + slip.holiday_rial + slip.shift_rial
    )
    mash = mah + maz + slip.married_rial
    totl = (
        mash
        + slip.child_rial
        + slip.consumable_allowance_rial
        + (slip.housing_rial - slip.housing_insurable_rial)
    )
    return {
        "DSW_ID": profile.workshop_code,
        "DSW_YY": run.year % 100,
        "DSW_MM": run.month,
        "DSW_LISTNO": profile.list_number or "01",
        "DSW_ID1": emp.insurance_number,
        "DSW_FNAME": emp.first_name,
        "DSW_LNAME": emp.last_name,
        "DSW_DNAME": emp.father_name,
        "DSW_IDNO": emp.id_number,
        "DSW_IDPLC": emp.id_place,
        "DSW_IDATE": _jalali_yyyymmdd(emp.id_issue_date),
        "DSW_BDATE": _jalali_yyyymmdd(emp.birth_date),
        "DSW_SEX": emp.sex,
        "DSW_NAT": emp.nationality,
        "DSW_OCP": emp.job_title,
        "DSW_SDATE": _jalali_yyyymmdd(emp.start_date),
        "DSW_EDATE": _jalali_yyyymmdd(emp.end_date),
        "DSW_DD": days,
        "DSW_ROOZ": rooz,
        "DSW_MAH": mah,
        "DSW_MAZ": maz,
        "DSW_MASH": mash,
        "DSW_TOTL": totl,
        "DSW_BIME": slip.employee_insurance_rial,
        "DSW_PRATE": profile.dsk_prate,
        "DSW_JOB": emp.job_code or DEFAULT_JOB_CODE,
        "PER_NATCOD": emp.national_code,
        "DSW_INC": inc,
        # Character field in the sample; plain ASCII digits, format unverified.
        "DSW_SPOUSE": str(slip.married_rial),
    }


def kar_record(run: PayrollRun, profile: WorkshopProfile,
               slips: list[Payslip], wor_records: list[dict]) -> dict:
    param = run.parameter
    rate = profile.dsk_rate or (
        param.employee_insurance_percent
        + param.employer_insurance_percent
        + param.unemployment_percent
    )
    return {
        "DSK_ID": profile.workshop_code,
        "DSK_NAME": profile.workshop_name or run.business.name,
        "DSK_FARM": profile.employer_name,
        "DSK_ADRS": profile.address,
        "DSK_KIND": profile.dsk_kind,
        "DSK_YY": run.year % 100,
        "DSK_MM": run.month,
        "DSK_LISTNO": profile.list_number or "01",
        "DSK_DISC": profile.list_description,
        "DSK_NUM": len(wor_records),
        "DSK_TDD": sum(r["DSW_DD"] for r in wor_records),
        "DSK_TROOZ": sum(r["DSW_ROOZ"] for r in wor_records),
        "DSK_TMAH": sum(r["DSW_MAH"] for r in wor_records),
        "DSK_TMAZ": sum(r["DSW_MAZ"] for r in wor_records),
        "DSK_TMASH": sum(r["DSW_MASH"] for r in wor_records),
        "DSK_TTOTL": sum(r["DSW_TOTL"] for r in wor_records),
        "DSK_TBIME": sum(r["DSW_BIME"] for r in wor_records),
        "DSK_TKOSO": sum(s.employer_insurance_rial for s in slips),
        "DSK_BIC": sum(s.unemployment_rial for s in slips),
        "DSK_RATE": rate,
        "DSK_PRATE": profile.dsk_prate,
        "DSK_BIMH": profile.dsk_bimh,
        "MON_PYM": profile.mon_pym or "000",
        # Official: DSK_INC = SUM[DSW_INC * DSW_DD]; DSK_SPOUSE = SUM[DSW_SPOUSE].
        "DSK_INC": sum(r["DSW_INC"] * r["DSW_DD"] for r in wor_records),
        "DSK_SPOUSE": sum(s.married_rial for s in slips),
    }


def dsk_problems(run: PayrollRun, profile: WorkshopProfile | None,
                 slips: list[Payslip]) -> list[str]:
    """Missing identity data that must be fixed before a DSK export."""
    problems: list[str] = []
    if run.status == PayrollRun.STATUS_REVERSED:
        problems.append("لیست برگشت‌خورده خروجی قانونی ندارد.")
    if run.kind != PayrollRun.KIND_MONTHLY:
        problems.append("خروجی قانونی بیمه فقط برای لیست ماهانه است، نه عیدی.")
    if profile is None:
        problems.append("پروفایل کارگاه ثبت نشده است.")
        return problems
    if not profile.workshop_code:
        problems.append("کد کارگاه در پروفایل کارگاه خالی است.")
    elif not (
        profile.workshop_code.isascii()
        and profile.workshop_code.isdigit()
        and len(profile.workshop_code) == 10
    ):
        # Official guide: the workshop code is 10 digits (DSK_ID/DSW_ID C10).
        problems.append("کد کارگاه باید ۱۰ رقم باشد.")
    if not slips:
        problems.append("در این لیست کارمند بیمه‌شده‌ای نیست.")
    for slip in slips:
        emp = slip.employee
        missing = [
            label for label, value in [
                ("شمارهٔ بیمه", emp.insurance_number),
                ("کد ملی", emp.national_code),
                ("نام پدر", emp.father_name),
                ("جنسیت", emp.sex),
            ] if not value
        ]
        if missing:
            problems.append(f"{emp.full_name}: {'، '.join(missing)} ثبت نشده است.")
        # Official ListDisk guide: insurance number is entered as its first
        # 8 digits (the software adds the two leading zeros itself).
        if emp.insurance_number and not (
            emp.insurance_number.isdigit() and len(emp.insurance_number) == 8
        ):
            problems.append(
                f"{emp.full_name}: شمارهٔ بیمه باید ۸ رقم باشد (بدون دو صفر اول)."
            )
        if emp.national_code and not (
            emp.national_code.isdigit() and len(emp.national_code) == 10
        ):
            problems.append(f"{emp.full_name}: کد ملی باید ۱۰ رقم باشد.")
    return problems


def insured_slips(run: PayrollRun) -> list[Payslip]:
    return [
        slip for slip in run.payslips.select_related("employee", "run", "run__parameter")
        if slip.employee.is_insured
    ]


def build_dsk_export(run: PayrollRun) -> DskExport:
    profile = WorkshopProfile.objects.filter(business=run.business).first()
    slips = insured_slips(run)
    problems = dsk_problems(run, profile, slips)
    if problems:
        raise ValidationError(problems)
    assert profile is not None
    warnings: list[str] = [
        "خروجی تأییدنشده است: نمونهٔ رسمی خالی بود و بارگذاری آزمایشی انجام نشده؛ "
        "پیش از ارسال واقعی با ورود کارفرما تست شود.",
    ]
    wor_records = [wor_record(run, profile, slip) for slip in slips]
    kar = kar_record(run, profile, slips, wor_records)
    return DskExport(
        kar_bytes=write_dbf(KAR_FIELDS, [kar], warnings=warnings),
        wor_bytes=write_dbf(WOR_FIELDS, wor_records, warnings=warnings),
        warnings=warnings,
    )


def build_tax_report_csv(run: PayrollRun) -> bytes:
    """Internal salary-tax report (NOT a legal submission file).

    The research establishes the Article 86 list content (name/address,
    taxable/exempt, employee insurance, tax per person and monthly total)
    but no file format; guessing one would be wrong.
    """
    if run.status == PayrollRun.STATUS_REVERSED:
        raise ValidationError("لیست برگشت‌خورده گزارش مالیات ندارد.")
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "گزارش داخلی مالیات حقوق — فایل قانونی ارسال نیست",
        f"سال {run.year}", f"ماه {run.month}", _safe(run.business.name),
    ])
    writer.writerow([
        "نام و نام خانوادگی", "کد ملی", "ناخالص (ریال)", "پایهٔ مشمول (ریال)",
        "بیمهٔ سهم کارگر (ریال)", "مالیات حقوق (ریال)", "خالص (ریال)",
    ])
    totals = [0, 0, 0, 0, 0]
    for slip in run.payslips.select_related("employee"):
        row = [
            slip.gross_rial, slip.tax_base_rial, slip.employee_insurance_rial,
            slip.tax_rial, slip.net_rial,
        ]
        totals = [t + v for t, v in zip(totals, row)]
        writer.writerow([_safe(slip.employee.full_name), _safe(slip.employee.national_code), *row])
    writer.writerow(["جمع ماه", "", *totals])
    return buffer.getvalue().encode("utf-8-sig")
