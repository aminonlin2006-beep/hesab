"""Design audit F2 — single brand accent for all sections.

Decided 2026-12-10: every navigation section and quick action uses one
brand accent (brand-600 #4F46E5 + tint #E0E7FF + dark #4338CA). Section
identity lives in the icon + label, not in a per-section colour. This
test locks the triple in: a new section or quick action must reuse the
same triple, never add its own colour.
"""

from __future__ import annotations

from apps.core.navigation import (
    NAV_SECTIONS,
    QUICK_ACTIONS,
    QUICK_SHEET_ACTIONS,
)


def test_single_brand_accent_for_all_sections():
    for sec in NAV_SECTIONS:
        assert (sec["color"], sec["tint"], sec["dark"]) == (
            "#4F46E5",
            "#E0E7FF",
            "#4338CA",
        ), sec["id"]
    for action in [*QUICK_ACTIONS, *QUICK_SHEET_ACTIONS]:
        assert (action["color"], action["tint"]) == ("#4F46E5", "#E0E7FF"), action["label"]
