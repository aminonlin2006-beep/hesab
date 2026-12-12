# Hesabb – AI Agent Quickstart

1. Read `AGENTS.md` first – it contains the project rules, cold‑start order, and current status.
2. Read `docs/CODEBASE_MAP.md` next – it gives the full annotated directory tree, app‑by‑app breakdown, posting‑rule map, PostgreSQL‑trigger map, URL/permission map, and the test-suite map.
3. Read `docs/hesabb-accounting-architecture-v4.md` for the authoritative accounting spec (P‑01 … P‑25, T‑01 … T‑25).
4. Full PostgreSQL suite on `main`: 580 collected, 576 passed, 4 skipped (2026-12-12). Tests need PostgreSQL 16 with `btree_gist` and a prior `collectstatic`. Any change must follow the safe‑change checklist in `AGENTS.md` and be reflected in `CODEBASE_MAP.md` and the spec.
