"""Server-side roles and fine-grained action permissions (Section 4.1)."""

from __future__ import annotations

ROLE_MANAGER = "manager"
ROLE_ACCOUNTANT = "accountant"
ROLE_OPERATOR = "operator"
ROLE_VIEWER = "viewer"

ROLE_LABELS: dict[str, str] = {
    ROLE_MANAGER: "مدیر",
    ROLE_ACCOUNTANT: "حسابدار",
    ROLE_OPERATOR: "اپراتور",
    ROLE_VIEWER: "فقط‌مشاهده",
}

PERM_VIEW_REPORTS = "view_reports"
PERM_POST_DOCUMENT = "post_document"
PERM_APPLY_DISCOUNT = "apply_discount"
PERM_MANUAL_JOURNAL = "manual_journal"
PERM_REVERSE_DOCUMENT = "reverse_document"
PERM_VIEW_PROFIT_COST = "view_profit_cost"
PERM_FULL_EXPORT = "full_export"
PERM_LOCK_AND_CLOSE = "lock_and_close"
PERM_CHANGE_NEGATIVE_POLICY = "change_negative_policy"
PERM_MANAGE_SETTINGS = "manage_settings"
PERM_MANAGE_USERS = "manage_users"
PERM_ADD_ACCOUNT = "add_account"
PERM_POST_STOCK_COUNT = "post_stock_count"
PERM_OWNER_EQUITY = "owner_equity"

ALL_PERMISSIONS: tuple[str, ...] = (
    PERM_VIEW_REPORTS,
    PERM_POST_DOCUMENT,
    PERM_APPLY_DISCOUNT,
    PERM_MANUAL_JOURNAL,
    PERM_REVERSE_DOCUMENT,
    PERM_VIEW_PROFIT_COST,
    PERM_FULL_EXPORT,
    PERM_LOCK_AND_CLOSE,
    PERM_CHANGE_NEGATIVE_POLICY,
    PERM_MANAGE_SETTINGS,
    PERM_MANAGE_USERS,
    PERM_ADD_ACCOUNT,
    PERM_POST_STOCK_COUNT,
    PERM_OWNER_EQUITY,
)

PERMISSION_LABELS: dict[str, str] = {
    PERM_VIEW_REPORTS: "مشاهده گزارش‌های مجاز",
    PERM_POST_DOCUMENT: "ثبت و قطعی‌سازی اسناد عملیاتی",
    PERM_APPLY_DISCOUNT: "اعمال تخفیف",
    PERM_MANUAL_JOURNAL: "ثبت سند دستی",
    PERM_REVERSE_DOCUMENT: "حذف اسناد ثبت‌شده",
    PERM_VIEW_PROFIT_COST: "مشاهده سود و بهای تمام‌شده",
    PERM_FULL_EXPORT: "خروجی کامل داده‌ها",
    PERM_LOCK_AND_CLOSE: "قفل تاریخ و بستن/بازکردن سال مالی",
    PERM_CHANGE_NEGATIVE_POLICY: "تغییر سیاست موجودی/مانده منفی",
    PERM_MANAGE_SETTINGS: "تغییر تنظیمات کسب‌وکار",
    PERM_MANAGE_USERS: "مدیریت کاربران و نقش‌ها",
    PERM_ADD_ACCOUNT: "افزودن حساب معین در کدینگ",
    PERM_POST_STOCK_COUNT: "ثبت شمارش و تعدیل انبار",
    PERM_OWNER_EQUITY: "برداشت و آورده مالک",
}

ROLE_DEFAULT_PERMISSIONS: dict[str, list[str]] = {
    ROLE_MANAGER: list(ALL_PERMISSIONS),
    ROLE_ACCOUNTANT: [
        PERM_VIEW_REPORTS,
        PERM_POST_DOCUMENT,
        PERM_APPLY_DISCOUNT,
        PERM_MANUAL_JOURNAL,
        PERM_REVERSE_DOCUMENT,
        PERM_VIEW_PROFIT_COST,
        PERM_FULL_EXPORT,
        PERM_ADD_ACCOUNT,
        PERM_POST_STOCK_COUNT,
    ],
    ROLE_OPERATOR: [
        PERM_VIEW_REPORTS,
        PERM_POST_DOCUMENT,
        PERM_APPLY_DISCOUNT,
    ],
    ROLE_VIEWER: [
        PERM_VIEW_REPORTS,
    ],
}


# ---------------------------------------------------------------- module permissions (batch 3)
# Future modules (production, payroll, tax, CRM, assistant…) add their own permissions here
# through apps.core.modules.register_module(); they then show up in role screens and checks.
EXTRA_PERMISSIONS: list[str] = []


def register_permission(code: str, label: str) -> None:
    """Add a module permission once (idempotent)."""
    if code not in ALL_PERMISSIONS and code not in EXTRA_PERMISSIONS:
        EXTRA_PERMISSIONS.append(code)
    PERMISSION_LABELS.setdefault(code, label)


def all_permissions() -> tuple[str, ...]:
    return ALL_PERMISSIONS + tuple(EXTRA_PERMISSIONS)
