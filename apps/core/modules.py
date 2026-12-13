"""Module registry (batch 3): how a new part of Hesabb plugs in without touching the core.

A module (production, payroll, tax/مودیان, CRM, assistant, …) calls register_module() from its
AppConfig.ready() and declares:
  * nav_items   – menu items; each names the section it joins ("people", "treasury", …).
                  A missing section, or a section the owner picked in settings, is honoured, so
                  menus can be merged into an existing section or kept apart.
  * nav_sections – whole new sections (same shape as navigation.NAV_SECTIONS entries).
  * quick_actions – entries for the «+» sheet.
  * permissions – {code: Persian label}; they join role screens and permission checks.
  * doc_types   – [(source_type prefix, Persian label, detail url_name)] so reports link to and
                  name the module's documents (apps.core.doclinks).
Per business, Business.modules = {"crm": {"enabled": true, "section": "people"}} switches a module
off or moves its menu. (The old Business.simple_mode was removed on 2026-12-13.)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ModuleSpec:
    id: str
    label: str
    nav_items: list[dict[str, Any]] = field(default_factory=list)
    nav_sections: list[dict[str, Any]] = field(default_factory=list)
    quick_actions: list[dict[str, Any]] = field(default_factory=list)
    permissions: dict[str, str] = field(default_factory=dict)
    doc_types: list[tuple[str, str, str]] = field(default_factory=list)
    can_disable: bool = True


_REGISTRY: dict[str, ModuleSpec] = {}


def register_module(spec: ModuleSpec) -> ModuleSpec:
    from apps.core.doclinks import register_doc_type
    from apps.core.permissions import register_permission

    _REGISTRY[spec.id] = spec
    for code, label in spec.permissions.items():
        register_permission(code, label)
    for prefix, label, url_name in spec.doc_types:
        register_doc_type(prefix, label, url_name)
    return spec


def unregister_module(module_id: str) -> None:
    """Tests only."""
    _REGISTRY.pop(module_id, None)


def registered_modules() -> list[ModuleSpec]:
    return list(_REGISTRY.values())


def _conf(business: Any, module_id: str) -> dict[str, Any]:
    raw = getattr(business, "modules", None) or {}
    value = raw.get(module_id, {}) if isinstance(raw, dict) else {}
    if isinstance(value, bool):
        return {"enabled": value}
    return value if isinstance(value, dict) else {}


def module_enabled(business: Any, module_id: str) -> bool:
    if business is None:
        return True
    spec = _REGISTRY.get(module_id)
    if spec is not None and not spec.can_disable:
        return True
    # Phase 16: payroll/production have explicit Business fields (the
    # VAT/modian pattern); they win over the legacy modules JSON.
    field = f"{module_id}_enabled"
    if hasattr(business, field):
        return bool(getattr(business, field))
    return bool(_conf(business, module_id).get("enabled", True))


def module_section(business: Any, module_id: str, default: str) -> str:
    return str(_conf(business, module_id).get("section") or default) if business is not None else default


def module_disabled_response(request: Any, business: Any, module_id: str):
    """Closed-page response when a module switch is off (phase 16).

    Returns None while the module is on, so views do:
    ``closed = module_disabled_response(...); if closed: return closed``.
    Past data and documents are not touched; only the pages close.
    """
    if module_enabled(business, module_id):
        return None
    from django.shortcuts import render

    spec = _REGISTRY.get(module_id)
    label = spec.label if spec is not None else module_id
    return render(
        request,
        "core/module_disabled.html",
        {"business": business, "module_label": label},
    )
