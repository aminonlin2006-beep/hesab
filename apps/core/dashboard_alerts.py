"""Phase 1 UI redesign: dashboard-alert dismissals.

Registry, signatures, lazy pruning and the dismiss endpoint for the alerts on
``templates/core/dashboard.html`` (design doc:
``dashboard-alerts-dismiss-design.md`` §4).

Rules (design §4.4): a dismissal stays valid only while the underlying
condition is unchanged. Aggregate alerts carry a ``signature`` — the sorted,
comma-joined ids of the current culprits. At every dashboard load
(``filter_visible_alerts``) a dismissal is dropped when the condition cleared
or its signature changed, so the alert comes back; per-entity rows
(``due_reminder``, ``low_stock_item``) need no signature — the entity key
itself is enough, and a dismissal whose entity is no longer visible is pruned.

No ``AuditEvent`` is recorded: dismissing is a personal UI preference, not a
financial action (design §4.6).
"""
from __future__ import annotations

import json

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_POST

from apps.core.context_processors import get_request_business
from apps.core.models import DashboardAlertDismissal
from apps.core.permissions import (
    ALL_PERMISSIONS,
    PERM_POST_DOCUMENT,
    PERM_VIEW_PROFIT_COST,
    PERM_VIEW_REPORTS,
)
from apps.core.services import get_dashboard_data

# alert_type -> {label, perms required to see it, aggregate?}.
# Future types (roadmap stage 4) are registered here so a new alert only needs
# a producer + a template include; the endpoint rejects them today because
# they are never currently visible.
ALERT_TYPES: dict[str, dict] = {
    "negative_cash": {
        "label": "هشدار ماندهٔ منفی وجه",
        "perms": (PERM_VIEW_REPORTS,),
        "aggregate": True,
    },
    "negative_stock": {
        "label": "هشدار موجودی منفی کالا",
        "perms": (PERM_VIEW_REPORTS,),
        "aggregate": True,
    },
    "provisional_cost": {
        "label": "هشدار بهای موقت",
        "perms": (PERM_VIEW_REPORTS, PERM_VIEW_PROFIT_COST),
        "aggregate": True,
    },
    "due_reminder": {
        "label": "یادآوری تسویه",
        "perms": (PERM_POST_DOCUMENT,),
        "aggregate": False,
    },
    "low_stock_item": {
        "label": "کالای رو به اتمام",
        "perms": (PERM_VIEW_REPORTS,),
        "aggregate": False,
    },
    "cheque_due": {"label": "سررسید چک", "perms": (PERM_VIEW_REPORTS,), "aggregate": False},
    "overdue_receivable": {
        "label": "طلب عقب‌افتاده",
        "perms": (PERM_VIEW_REPORTS,),
        "aggregate": False,
    },
    "bank_below_limit": {
        "label": "بانک زیر حد",
        "perms": (PERM_VIEW_REPORTS,),
        "aggregate": False,
    },
    "opening_not_posted": {
        "label": "افتتاحیهٔ ثبت‌نشده",
        "perms": (PERM_VIEW_REPORTS,),
        "aggregate": False,
    },
}

# Aggregate alert -> kpis keys: (active flag key, culprit-ids key).
_AGGREGATE_KPIS: dict[str, tuple[str, str]] = {
    "negative_cash": ("any_negative_cash", "negative_cash_account_ids"),
    "negative_stock": ("negative_stock_count", "negative_stock_balance_ids"),
    "provisional_cost": ("provisional_lines_count", "provisional_line_ids"),
}


def build_signature(ids) -> str:
    """Sorted comma-joined culprit ids — the aggregate-alert signature."""
    return ",".join(str(int(i)) for i in sorted(set(ids)))


def current_aggregate_signatures(kpis: dict | None) -> dict[str, str | None]:
    """Current signature per aggregate alert; ``None`` when the alert is off."""
    out: dict[str, str | None] = {}
    if not kpis:
        return {t: None for t in _AGGREGATE_KPIS}
    for alert_type, (flag_key, ids_key) in _AGGREGATE_KPIS.items():
        active = kpis.get(flag_key)
        out[alert_type] = build_signature(kpis.get(ids_key) or []) if active else None
    return out


def _visible_entity_keys(alert_type: str, *, due_reminders, low_stock) -> set[str]:
    if alert_type == "due_reminder":
        return {str(r["id"]) for r in due_reminders or []}
    if alert_type == "low_stock_item":
        return {str(r["id"]) for r in low_stock or []}
    return set()


def filter_visible_alerts(
    *,
    business,
    user,
    kpis: dict | None,
    due_reminders: list[dict] | None = None,
    low_stock: list[dict] | None = None,
) -> dict:
    """Hide dismissed dashboard alerts; prune stale dismissals (lazy, §4.4).

    Returns ``{"kpis": ..., "due_reminders": [...], "low_stock": [...]}`` with
    the dismissed alerts removed. ``kpis`` is a shallow copy: the aggregate
    flag/count keys of a hidden alert are set to a falsy value so the template
    guards (``{% if kpis.any_negative_cash %}`` …) skip the box.
    """
    due_reminders = list(due_reminders or [])
    low_stock = list(low_stock or [])
    kpis = dict(kpis) if kpis else None

    signatures = current_aggregate_signatures(kpis)
    dismissals = list(
        DashboardAlertDismissal.objects.filter(business=business, user=user)
    )
    by_key = {
        (d.alert_type, d.entity_key): d for d in dismissals
    }

    def prune(dismissal) -> None:
        dismissal.delete()

    # --- aggregate alerts -------------------------------------------------
    for alert_type, current in signatures.items():
        dismissal = by_key.get((alert_type, None))
        if current is None:
            # Condition cleared: the dismissal must not block a future return.
            if dismissal is not None:
                prune(dismissal)
            continue
        if dismissal is not None and dismissal.signature != current:
            # Culprits changed (new account went negative, …): show again.
            prune(dismissal)
            dismissal = None
        if dismissal is not None and kpis is not None:
            flag_key, _ = _AGGREGATE_KPIS[alert_type]
            # bool is an int subclass: check bool first so the flag stays a bool.
            kpis[flag_key] = False if isinstance(kpis.get(flag_key), bool) else 0

    # --- per-entity rows ---------------------------------------------------
    for alert_type, rows in (("due_reminder", due_reminders), ("low_stock_item", low_stock)):
        visible = _visible_entity_keys(alert_type, due_reminders=due_reminders, low_stock=low_stock)
        dismissed_keys = {
            d.entity_key
            for d in dismissals
            if d.alert_type == alert_type and d.entity_key in visible
        }
        if dismissed_keys:
            rows[:] = [r for r in rows if str(r["id"]) not in dismissed_keys]
        # Prune dismissals whose entity is no longer visible (resolved).
        for d in dismissals:
            if d.alert_type == alert_type and d.entity_key not in visible:
                prune(d)

    return {"kpis": kpis, "due_reminders": due_reminders, "low_stock": low_stock}


def _user_perms(request, membership) -> set[str]:
    if request.user.is_superuser and membership is None:
        return set(ALL_PERMISSIONS)
    return membership.effective_permissions() if membership else set()


def _error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({"ok": False, "error": message}, status=status)


@login_required
@require_POST
def dashboard_alert_dismiss_view(request: HttpRequest) -> HttpResponse:
    """POST /dashboard/alerts/dismiss/ — record one dismissal (design §4.6)."""
    business, membership = get_request_business(request)
    if business is None:
        return _error("کسب‌وکاری انتخاب نشده است.")
    perms = _user_perms(request, membership)

    # JSON body only: for form posts the CSRF middleware has already read the
    # stream, so request.body would raise RawPostDataException — request.POST
    # carries the fields there.
    body: dict = {}
    if request.content_type.startswith("application/json"):
        try:
            parsed = json.loads(request.body.decode("utf-8")) if request.body else {}
        except (ValueError, UnicodeDecodeError):
            parsed = {}
        if isinstance(parsed, dict):
            body = parsed
    # NB: {**request.POST} unpacks QueryDict values as LISTS — use .dict()
    # (last value per key) instead.
    data = request.POST.dict()
    data.update(body)
    alert_type = str(data.get("alert_type") or "").strip()
    entity_key = str(data.get("entity_key") or "").strip() or None
    signature = str(data.get("signature") or "").strip()

    spec = ALERT_TYPES.get(alert_type)
    if spec is None:
        return _error("نوع هشدار معتبر نیست.")
    if any(p not in perms for p in spec["perms"]):
        return _error("دسترسی لازم برای این هشدار را ندارید.", status=403)

    if spec["aggregate"]:
        if entity_key is not None:
            return _error("هشدار تجمیعی شناسهٔ موجودیت ندارد.")
        kpis = get_dashboard_data(business, request.user, perms).get("kpis")
        current = current_aggregate_signatures(kpis).get(alert_type)
        if current is None:
            return _error("این هشدار در حال حاضر نمایش داده نمی‌شود.")
        if signature and signature != current:
            return _error("وضعیت هشدار تغییر کرده است؛ صفحه را تازه کنید.")
        signature = current
    else:
        if not entity_key or not entity_key.isdigit():
            return _error("شناسهٔ مورد معتبر نیست.")
        if alert_type == "due_reminder":
            from apps.core.reminders import due_reminders
            from apps.core.types import today_tehran

            visible = {str(r["id"]) for r in due_reminders(business, today_tehran())}
        elif alert_type == "low_stock_item":
            from apps.inventory.low_stock import low_stock_items

            visible = {str(r["id"]) for r in low_stock_items(business)}
        else:
            # Registered future type with no producer yet: never visible.
            return _error("این هشدار در حال حاضر نمایش داده نمی‌شود.")
        if entity_key not in visible:
            return _error("این مورد در حال حاضر نمایش داده نمی‌شود.")

    DashboardAlertDismissal.objects.update_or_create(
        business=business,
        user=request.user,
        alert_type=alert_type,
        entity_key=entity_key,
        defaults={"signature": signature},
    )
    return JsonResponse({"ok": True})
