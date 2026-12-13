"""Single source of truth for Hesabb navigation sections and quick actions (Phase 5)."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl

from django.urls import reverse

# Single brand accent (design audit F2, decided 2026-12-10): every section
# uses brand-600 + tint #E0E7FF + dark #4338CA. Section identity lives in
# the icon + label, not in a per-section colour. Keep the color/tint/dark
# keys so templates keep working through the same variables.
NAV_SECTIONS: list[dict[str, Any]] = [
    {
        "id": "sales",
        "label": "فروش",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "receipt",
        "items": [
            {"label": "فاکتور فروش", "url_name": "commerce:invoice_create", "query": "type=sales", "perm": "post_document", "icon": "doc"},
            {"label": "فروش نقدی", "url_name": "commerce:invoice_create", "query": "type=sales&mode=cash", "perm": "post_document", "icon": "cash"},
            {"label": "برگشت از فروش (انتخاب فاکتور)", "url_name": "commerce:invoice_list", "query": "type=sales&pick=return", "perm": "post_document", "icon": "ret"},
            {"label": "فهرست فاکتورهای فروش", "url_name": "commerce:invoice_list", "query": "type=sales", "perm": "view_reports", "icon": "list"},
            {"label": "بدهکاران", "url_name": "commerce:party_list", "query": "balance=debtor", "perm": "view_reports", "icon": "users"},
            {"label": "گزارش فروش ←", "url_name": "reporting:sales_purchase", "query": "kind=sales", "perm": "view_reports", "icon": "chart"},
        ],
    },
    {
        "id": "treasury",
        "label": "دریافت و پرداخت",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "swap",
        "items": [
            {"label": "دریافت", "url_name": "treasury:tx_create", "query": "tx_type=receipt", "perm": "post_document", "icon": "inArrow"},
            {"label": "پرداخت", "url_name": "treasury:tx_create", "query": "tx_type=payment", "perm": "post_document", "icon": "outArrow"},
            {"label": "دریافت ترکیبی", "url_name": "treasury:multi_pay", "query": "direction=in", "perm": "post_document", "icon": "inArrow"},
            {"label": "پرداخت ترکیبی", "url_name": "treasury:multi_pay", "query": "direction=out", "perm": "post_document", "icon": "outArrow"},
            {"label": "انتقال وجه", "url_name": "treasury:tx_create", "query": "tx_type=transfer", "perm": "post_document", "icon": "swap"},
            {"label": "برداشت و آوردهٔ مالک", "url_name": "treasury:tx_create", "query": "tx_type=owner_draw", "perm": "owner_equity", "icon": "users"},
            {"label": "سایر دریافت و پرداخت", "url_name": "treasury:tx_create", "query": "tx_type=free_cash_entry", "perm": "manual_journal", "icon": "doc", "advanced": True},
            {"label": "فهرست دریافت و پرداخت", "url_name": "treasury:tx_list", "query": "", "perm": "view_reports", "icon": "list"},
        ],
    },
    {
        "id": "stock",
        "label": "کالا و انبار",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "box",
        "items": [
            {"label": "کالاها و خدمات", "url_name": "inventory:item_list", "query": "", "perm": "view_reports", "icon": "box"},
            {"label": "موجودی کالا", "url_name": "reporting:inventory", "query": "", "perm": "view_reports", "icon": "list"},
            {"label": "کاردکس کالا", "url_name": "inventory:item_list", "query": "pick=kardex", "perm": "view_profit_cost", "icon": "doc"},
            {"label": "انبارگردانی", "url_name": "inventory:stock_count_list", "query": "", "perm": "post_stock_count", "icon": "check"},
            {"label": "انبارها", "url_name": "inventory:warehouse_list", "query": "", "perm": "view_reports", "icon": "home"},
            {"label": "انتقال بین انبارها", "url_name": "inventory:transfer_list", "query": "", "perm": "post_document", "icon": "swap"},
        ],
    },
    {
        "id": "people",
        "label": "اشخاص",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "users",
        "items": [
            {"label": "فهرست اشخاص", "url_name": "commerce:party_list", "query": "", "perm": "view_reports", "icon": "users"},
            {"label": "صورت‌حساب اشخاص", "url_name": "reporting:parties", "query": "section=statement", "perm": "view_reports", "icon": "doc"},
            {"label": "مانده و سررسید", "url_name": "reporting:parties", "query": "section=aging", "perm": "view_reports", "icon": "clock"},
            {"label": "اصلاح حساب اشخاص", "url_name": "treasury:party_adjustment_list", "query": "", "perm": "manual_journal", "icon": "calc"},
        ],
    },
    {
        "id": "bank",
        "label": "بانک و صندوق",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "bank",
        "items": [
            {"label": "حساب‌های بانکی", "url_name": "treasury:account_list", "query": "type=bank", "perm": "view_reports", "icon": "bank"},
            {"label": "صندوق‌ها", "url_name": "treasury:account_list", "query": "type=cash", "perm": "view_reports", "icon": "cash"},
            {"label": "گردش حساب", "url_name": "treasury:account_list", "query": "pick=turnover", "perm": "view_reports", "icon": "list"},
            {"label": "چک‌ها", "url_name": "treasury:cheque_list", "query": "", "perm": "view_reports", "icon": "doc"},
            {"label": "دریافت چک", "url_name": "treasury:cheque_create", "query": "kind=received", "perm": "post_document", "icon": "inArrow"},
            {"label": "صدور چک", "url_name": "treasury:cheque_create", "query": "kind=issued", "perm": "post_document", "icon": "outArrow"},
            {"label": "تسویهٔ روزانهٔ صندوق", "url_name": "treasury:cash_count_list", "query": "", "perm": "view_reports", "icon": "check"},
            {"label": "تنخواه‌ها", "url_name": "treasury:petty_cash", "query": "", "perm": "view_reports", "icon": "cash"},
            {"label": "واریز کارت‌خوان", "url_name": "treasury:tx_create", "query": "tx_type=pos_settlement", "perm": "post_document", "icon": "clock", "when": "pos_in_transit"},
        ],
    },
    {
        "id": "purchase",
        "label": "خرید و هزینه",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "cart",
        "items": [
            {"label": "فاکتور خرید", "url_name": "commerce:invoice_create", "query": "type=purchase", "perm": "post_document", "icon": "doc"},
            {"label": "ثبت هزینه", "url_name": "treasury:tx_create", "query": "tx_type=expense_cash", "perm": "post_document", "icon": "doc"},
            {"label": "درآمد متفرقه", "url_name": "treasury:tx_create", "query": "tx_type=other_income", "perm": "post_document", "icon": "inArrow"},
            {"label": "برگشت از خرید (انتخاب فاکتور)", "url_name": "commerce:invoice_list", "query": "type=purchase&pick=return", "perm": "post_document", "icon": "ret"},
            {"label": "فهرست فاکتورهای خرید", "url_name": "commerce:invoice_list", "query": "type=purchase", "perm": "view_reports", "icon": "list"},
            {"label": "بستانکاران", "url_name": "commerce:party_list", "query": "balance=creditor", "perm": "view_reports", "icon": "users"},
            {"label": "گزارش خرید ←", "url_name": "reporting:sales_purchase", "query": "kind=purchase", "perm": "view_reports", "icon": "chart"},
        ],
    },
    {
        "id": "reports",
        "label": "گزارش‌ها",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "chart",
        "items": [
            {"label": "سود و زیان", "url_name": "reporting:management", "query": "section=income", "perm": "view_profit_cost", "icon": "chart"},
            {"label": "ترازنامه", "url_name": "reporting:management", "query": "section=balance", "perm": "view_profit_cost", "icon": "calc"},
            {"label": "فروش و خرید", "url_name": "reporting:sales_purchase", "query": "", "perm": "view_reports", "icon": "receipt"},
            {"label": "سود هر فاکتور", "url_name": "reporting:invoice_profit", "query": "", "perm": "view_profit_cost", "icon": "chart"},
            {"label": "کالاهای پرفروش و راکد", "url_name": "reporting:item_performance", "query": "", "perm": "view_reports", "icon": "box"},
            {"label": "مالیات بر ارزش افزوده", "url_name": "reporting:tax_labels", "query": "", "perm": "view_reports", "icon": "calc", "when": "vat_enabled"},
            {"label": "صف سامانهٔ مؤدیان", "url_name": "reporting:modian_queue", "query": "", "perm": "view_reports", "icon": "list", "when": "modian_enabled"},
            {"label": "مقایسه با سال قبل", "url_name": "reporting:yoy_comparison", "query": "", "perm": "view_profit_cost", "icon": "chart"},
            {"label": "بانک و صندوق", "url_name": "reporting:cash_bank", "query": "", "perm": "view_reports", "icon": "bank"},
            {"label": "کنترل و تطبیق حساب‌ها", "url_name": "reporting:reconciliation", "query": "", "perm": "view_profit_cost", "icon": "check", "advanced": True},
            {"label": "حساب‌های خلاف ماهیت", "url_name": "reporting:contra_balances", "query": "", "perm": "view_profit_cost", "icon": "list", "advanced": True},
        ],
    },
    {
        "id": "accounting",
        "label": "حسابداری",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "book",
        "items": [
            {"label": "اسناد حسابداری", "url_name": "ledger:entry_list", "query": "", "perm": "view_profit_cost", "icon": "list"},
            {"label": "سند دستی", "url_name": "ledger:entry_create", "query": "", "perm": "manual_journal", "icon": "doc", "advanced": True},
            {"label": "دفتر روزنامه", "url_name": "ledger:report_journal", "query": "", "perm": "view_profit_cost", "icon": "book"},
            {"label": "دفتر کل", "url_name": "ledger:report_turnover", "query": "", "perm": "view_profit_cost", "icon": "book"},
            {"label": "تراز آزمایشی", "url_name": "ledger:report_trial_balance", "query": "", "perm": "view_profit_cost", "icon": "calc"},
            {"label": "جدول حساب‌ها", "url_name": "ledger:coa_list", "query": "", "perm": "view_profit_cost", "icon": "list"},
        ],
    },
    {
        "id": "tools",
        "label": "ابزارها",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "grid",
        "items": [
            {"label": "اطلاعات اول دوره", "url_name": "treasury:opening_balance", "query": "", "perm": "manual_journal", "icon": "doc"},
            {"label": "ورود اطلاعات از اکسل", "url_name": "reporting:imports", "query": "", "perm": "add_account", "icon": "upload"},
            {"label": "انتقال از برنامهٔ دیگر", "url_name": "reporting:history_import", "query": "", "perm": "manual_journal", "icon": "upload"},
            {"label": "پشتیبان‌گیری", "url_name": "reporting:portable_export", "query": "", "perm": "full_export", "icon": "shield"},
            {"label": "سوابق فعالیت کاربران", "url_name": "core:audit_list", "query": "", "perm": "manage_users", "icon": "list"},
        ],
    },
    {
        "id": "settings",
        "label": "تنظیمات",
        "color": "#4F46E5",
        "tint": "#E0E7FF",
        "dark": "#4338CA",
        "icon": "gear",
        "items": [
            {"label": "اطلاعات کسب‌وکار", "url_name": "core:settings", "query": "", "perm": "manage_settings", "icon": "gear"},
            {"label": "سال مالی و بستن حساب‌ها", "url_name": "ledger:fiscal_years", "query": "", "perm": "lock_and_close", "icon": "lock"},
            {"label": "کاربران و دسترسی‌ها", "url_name": "core:session_security", "query": "", "perm": "manage_users", "icon": "shield"},
        ],
    },
]

QUICK_ACTIONS: list[dict[str, str]] = [
    {"label": "فاکتور فروش", "url_name": "commerce:invoice_create", "query": "type=sales", "perm": "post_document", "icon": "receipt", "color": "#4F46E5", "tint": "#E0E7FF"},
    {"label": "فروش نقدی", "url_name": "commerce:invoice_create", "query": "type=sales&mode=cash", "perm": "post_document", "icon": "cash", "color": "#4F46E5", "tint": "#E0E7FF"},
    {"label": "دریافت", "url_name": "treasury:tx_create", "query": "tx_type=receipt", "perm": "post_document", "icon": "inArrow", "color": "#4F46E5", "tint": "#E0E7FF"},
    {"label": "پرداخت", "url_name": "treasury:tx_create", "query": "tx_type=payment", "perm": "post_document", "icon": "outArrow", "color": "#4F46E5", "tint": "#E0E7FF"},
    {"label": "ثبت هزینه", "url_name": "treasury:tx_create", "query": "tx_type=expense_cash", "perm": "post_document", "icon": "doc", "color": "#4F46E5", "tint": "#E0E7FF"},
]

QUICK_SHEET_ACTIONS: list[dict[str, str]] = [
    *QUICK_ACTIONS,
    {"label": "فاکتور خرید", "url_name": "commerce:invoice_create", "query": "type=purchase", "perm": "post_document", "icon": "cart", "color": "#4F46E5", "tint": "#E0E7FF"},
    {"label": "درآمد متفرقه", "url_name": "treasury:tx_create", "query": "tx_type=other_income", "perm": "post_document", "icon": "inArrow", "color": "#4F46E5", "tint": "#E0E7FF"},
    {"label": "انتقال وجه", "url_name": "treasury:tx_create", "query": "tx_type=transfer", "perm": "post_document", "icon": "swap", "color": "#4F46E5", "tint": "#E0E7FF"},
    {"label": "برگشت از فروش (انتخاب فاکتور)", "url_name": "commerce:invoice_list", "query": "type=sales&pick=return", "perm": "post_document", "icon": "ret", "color": "#4F46E5", "tint": "#E0E7FF"},
    {"label": "سند دستی", "url_name": "ledger:entry_create", "query": "", "perm": "manual_journal", "icon": "book", "color": "#4F46E5", "tint": "#E0E7FF", "advanced": True},
]


def _resolve_item_url(item: dict[str, Any]) -> str:
    base = reverse(item["url_name"])
    q = item.get("query") or ""
    return f"{base}?{q}" if q else base


def _item_match_score(item: dict[str, Any], current_view_name: str, current_query: Any) -> int:
    """-1 if the item does not describe the current page, else the number of matching query params."""
    if not current_view_name or item["url_name"] != current_view_name:
        return -1
    params = parse_qsl(item.get("query") or "")
    for key, value in params:
        if current_query is None or current_query.get(key) != value:
            return -1
    return len(params)


# Conditions an item can name in "when"; with no business (tests, previews) items are shown.
_WHEN = {
    "pos_in_transit": lambda b: getattr(b, "pos_settlement_account_code", "") == "1103",
    "vat_enabled": lambda b: bool(getattr(b, "vat_enabled", False)),
    "modian_enabled": lambda b: bool(getattr(b, "modian_enabled", False)),
}


def _allowed(entry: dict[str, Any], user_permissions: Any) -> bool:
    """An entry is shown when the user holds its "perm" or any of its optional "perm_any"."""
    if entry["perm"] in user_permissions:
        return True
    return any(p in user_permissions for p in entry.get("perm_any", ()))


def _visible(entry: dict[str, Any], business: Any) -> bool:
    if business is None:
        return True
    if entry.get("advanced") and getattr(business, "simple_mode", False):
        return False
    cond = entry.get("when")
    return not cond or _WHEN.get(cond, lambda b: True)(business)


def assembled_sections(business: Any = None) -> list[dict[str, Any]]:
    """Core sections plus every enabled module's sections and items (see apps.core.modules)."""
    from apps.core.modules import module_enabled, module_section, registered_modules

    sections = [{**sec, "items": list(sec["items"])} for sec in NAV_SECTIONS]
    by_id = {sec["id"]: sec for sec in sections}
    for spec in registered_modules():
        if not module_enabled(business, spec.id):
            continue
        for sec in spec.nav_sections:
            if sec["id"] not in by_id:
                new = {**sec, "items": list(sec.get("items", [])), "module": spec.id}
                # A module section may ask to sit right after a core
                # section ("after": "people"); otherwise it goes last.
                anchor = by_id.get(sec.get("after", ""))
                if anchor is not None:
                    sections.insert(sections.index(anchor) + 1, new)
                else:
                    sections.append(new)
                by_id[new["id"]] = new
        for item in spec.nav_items:
            target = module_section(business, spec.id, item.get("section", spec.id))
            if target not in by_id:
                new = {"id": target, "label": spec.label, "color": "#4F46E5", "tint": "#E0E7FF", "dark": "#4338CA", "icon": "list", "items": [], "module": spec.id}
                sections.append(new)
                by_id[target] = new
            by_id[target]["items"].append({**item, "module": spec.id})
    return sections


def assembled_quick_actions(business: Any = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from apps.core.modules import module_enabled, registered_modules

    extra = [q for spec in registered_modules() if module_enabled(business, spec.id) for q in spec.quick_actions]
    return list(QUICK_ACTIONS), [*QUICK_SHEET_ACTIONS, *extra]


def build_navigation_context(
    user_permissions: set[str], current_view_name: str = "", current_query: Any = None, business: Any = None
) -> dict[str, Any]:
    """Filter NAV_SECTIONS and quick actions by user_permissions.

    The active item is the visible item whose url_name equals the current view and
    whose query params are all present in the request, preferring the most specific
    one (e.g. ?type=sales&pick=return beats ?type=sales). Its label is the page title.
    """
    sections: list[dict[str, Any]] = []
    best: tuple[int, str, str] = (-1, "", "")  # (score, section id, item label)
    fallback_section_id = ""
    all_sections = assembled_sections(business)
    settings_url = reverse("core:settings")
    lock_note = "با خاموش‌کردن حالت ساده در تنظیمات فعال می‌شود"
    for sec in all_sections:
        if not _visible(sec, business):
            # Phase 3 (UI redesign §1.3): in simple mode an advanced
            # section stays visible greyed/locked (with its items, also
            # greyed) instead of vanishing without a trace; clicking
            # any of it goes to Settings, not nowhere. Permission
            # filtering still applies — a user without the permission
            # never sees the item, locked or not.
            is_locked = bool(
                business is not None
                and getattr(business, "simple_mode", False)
                and sec.get("advanced")
            )
            if not is_locked:
                continue
            locked_items = [
                {**item, "url": settings_url, "locked": True}
                for item in sec["items"]
                if _allowed(item, user_permissions)
            ]
            if locked_items:
                sections.append(
                    {
                        **sec,
                        "items": locked_items,
                        "item_count": len(locked_items),
                        "locked": True,
                        "lock_note": lock_note,
                        "lock_url": settings_url,
                    }
                )
            continue
        visible_items: list[dict[str, Any]] = []
        for item in sec["items"]:
            if _allowed(item, user_permissions) and item.get("advanced") and business is not None and getattr(business, "simple_mode", False):
                # Phase 5: advanced write actions stay visible greyed/locked
                # (clicking explains via Settings) instead of vanishing;
                # read-only ledger pages are not advanced and open normally.
                visible_items.append({**item, "url": settings_url, "locked": True, "lock_note": lock_note})
            elif _allowed(item, user_permissions) and _visible(item, business):
                resolved = {**item, "url": _resolve_item_url(item)}
                visible_items.append(resolved)
                if current_view_name and item["url_name"] == current_view_name and not fallback_section_id:
                    fallback_section_id = sec["id"]
                score = _item_match_score(item, current_view_name, current_query)
                if score > best[0]:
                    best = (score, sec["id"], item["label"])
        if visible_items:
            entry = {**sec, "items": visible_items, "item_count": len(visible_items)}
            if any(i.get("locked") for i in visible_items):
                entry["lock_note"] = lock_note
            sections.append(entry)
    active_section_id = best[1] or fallback_section_id

    row_actions, sheet_actions = assembled_quick_actions(business)
    quick_row = [
        {**q, "url": _resolve_item_url(q)}
        for q in row_actions
        if _allowed(q, user_permissions) and _visible(q, business)
    ]
    quick_sheet = [
        {**q, "url": _resolve_item_url(q)}
        for q in sheet_actions
        if _allowed(q, user_permissions) and _visible(q, business)
    ]
    return {
        "nav_sections": sections,
        "active_nav_section_id": active_section_id,
        "active_nav_section": next(
            (sec for sec in all_sections if sec["id"] == active_section_id),
            next(sec for sec in NAV_SECTIONS if sec["id"] == "reports"),
        ),
        "active_nav_item_label": best[2],
        "quick_actions": quick_row,
        "quick_sheet_actions": quick_sheet,
    }
