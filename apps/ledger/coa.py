"""Section 6 default Chart of Accounts (Groups, Generals, Subsidiaries) and control rules."""

from __future__ import annotations

from dataclasses import dataclass

from apps.ledger.models import Account

# Section 6 reconciliation rule: direct manual posting (P-21) is forbidden on all control accounts.
CONTROL_ACCOUNT_CODES: frozenset[str] = frozenset(
    {"1101", "1102", "1103", "1104", "1106", "2101"}
)

# Income Summary (3104) is reserved exclusively for fiscal year closing (P-19).
CLOSING_ONLY_ACCOUNT_CODES: frozenset[str] = frozenset({"3104"})


@dataclass(frozen=True)
class COASeedSpec:
    code: str
    name: str
    level: int
    parent_code: str | None
    normal_balance: str
    control_dimension_type: str = Account.DIM_NONE
    is_active: bool = True


DEFAULT_COA_SPECS: tuple[COASeedSpec, ...] = (
    # Level 1: Groups
    COASeedSpec("1", "دارایی‌ها", 1, None, Account.BALANCE_DEBIT),
    COASeedSpec("2", "بدهی‌ها", 1, None, Account.BALANCE_CREDIT),
    COASeedSpec("3", "حقوق مالکانه", 1, None, Account.BALANCE_CREDIT),
    COASeedSpec("4", "درآمدها", 1, None, Account.BALANCE_CREDIT),
    COASeedSpec("5", "بهای تمام‌شده", 1, None, Account.BALANCE_DEBIT),
    COASeedSpec("6", "هزینه‌ها", 1, None, Account.BALANCE_DEBIT),
    # Level 2: Generals (Kol)
    COASeedSpec("11", "دارایی‌های جاری", 2, "1", Account.BALANCE_DEBIT),
    COASeedSpec("12", "دارایی‌های غیرجاری", 2, "1", Account.BALANCE_DEBIT),
    COASeedSpec("21", "بدهی‌های جاری", 2, "2", Account.BALANCE_CREDIT),
    COASeedSpec("31", "حقوق مالکانه", 2, "3", Account.BALANCE_CREDIT),
    COASeedSpec("41", "درآمدهای عملیاتی", 2, "4", Account.BALANCE_CREDIT),
    COASeedSpec("42", "سایر درآمدها", 2, "4", Account.BALANCE_CREDIT),
    COASeedSpec("51", "بهای تمام‌شده", 2, "5", Account.BALANCE_DEBIT),
    COASeedSpec("61", "هزینه‌ها", 2, "6", Account.BALANCE_DEBIT),
    # Level 3: Subsidiaries (Moein) - Section 6
    COASeedSpec("1101", "صندوق", 3, "11", Account.BALANCE_DEBIT, Account.DIM_CASH_ACCOUNT),
    COASeedSpec("1102", "بانک", 3, "11", Account.BALANCE_DEBIT, Account.DIM_BANK_ACCOUNT),
    COASeedSpec("1103", "وجوه در راه", 3, "11", Account.BALANCE_DEBIT, Account.DIM_BANK_ACCOUNT),
    COASeedSpec("1104", "حساب‌های دریافتنی تجاری", 3, "11", Account.BALANCE_DEBIT, Account.DIM_PARTY),
    COASeedSpec("1105", "سایر دریافتنی‌ها", 3, "11", Account.BALANCE_DEBIT),
    COASeedSpec("1106", "موجودی کالا", 3, "11", Account.BALANCE_DEBIT, Account.DIM_ITEM),
    COASeedSpec("1107", "پیش‌پرداخت هزینه‌ها", 3, "11", Account.BALANCE_DEBIT),
    COASeedSpec("1108", "اعتبار مالیات خرید (غیرفعال در نسخهٔ ۱)", 3, "11", Account.BALANCE_DEBIT, is_active=False),
    COASeedSpec("1201", "دارایی‌های ثابت", 3, "12", Account.BALANCE_DEBIT),
    COASeedSpec("1202", "استهلاک انباشته", 3, "12", Account.BALANCE_CREDIT),
    COASeedSpec("2101", "حساب‌های پرداختنی تجاری", 3, "21", Account.BALANCE_CREDIT, Account.DIM_PARTY),
    COASeedSpec("2102", "سایر پرداختنی‌ها", 3, "21", Account.BALANCE_CREDIT),
    COASeedSpec("2103", "هزینه‌های پرداختنی", 3, "21", Account.BALANCE_CREDIT),
    COASeedSpec("2104", "مالیات فروش (غیرفعال در نسخهٔ ۱)", 3, "21", Account.BALANCE_CREDIT, is_active=False),
    COASeedSpec("2105", "وام‌ها و تسهیلات", 3, "21", Account.BALANCE_CREDIT),
    COASeedSpec("3101", "سرمایه", 3, "31", Account.BALANCE_CREDIT),
    COASeedSpec("3102", "برداشت/آوردهٔ مالک (جاری مالک)", 3, "31", Account.BALANCE_DEBIT),
    COASeedSpec("3103", "سود و زیان انباشته", 3, "31", Account.BALANCE_CREDIT),
    COASeedSpec("3104", "خلاصهٔ سود و زیان (فقط سند بستن)", 3, "31", Account.BALANCE_CREDIT),
    COASeedSpec("4101", "فروش کالا", 3, "41", Account.BALANCE_CREDIT),
    COASeedSpec("4102", "درآمد خدمات", 3, "41", Account.BALANCE_CREDIT),
    COASeedSpec("4103", "برگشت از فروش و تخفیفات", 3, "41", Account.BALANCE_DEBIT),
    COASeedSpec("4201", "سایر درآمدها", 3, "42", Account.BALANCE_CREDIT),
    COASeedSpec("5101", "بهای تمام‌شدهٔ کالای فروش‌رفته", 3, "51", Account.BALANCE_DEBIT),
    COASeedSpec("5102", "کسری و اضافی انبار", 3, "51", Account.BALANCE_DEBIT),
    COASeedSpec("6101", "حقوق و دستمزد", 3, "61", Account.BALANCE_DEBIT),
    COASeedSpec("6102", "اجاره", 3, "61", Account.BALANCE_DEBIT),
    COASeedSpec("6103", "آب، برق، گاز و ارتباطات", 3, "61", Account.BALANCE_DEBIT),
    COASeedSpec("6104", "حمل‌ونقل و کرایه", 3, "61", Account.BALANCE_DEBIT),
    COASeedSpec("6105", "تعمیر و نگهداری", 3, "61", Account.BALANCE_DEBIT),
    COASeedSpec("6106", "کارمزد بانکی", 3, "61", Account.BALANCE_DEBIT),
    COASeedSpec("6107", "هزینه‌های اداری و عمومی", 3, "61", Account.BALANCE_DEBIT),
    COASeedSpec("6108", "سایر هزینه‌ها", 3, "61", Account.BALANCE_DEBIT),
)
