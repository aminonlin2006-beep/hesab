# Hesabb Project Rules & Constraints

- **Single Source of Truth:** `docs/hesabb-accounting-architecture-v4.md` is the authoritative specification for architecture, chart of accounts, posting rules (`P-01` to `P-36`; `P-26` retired), data model, and numeric acceptance tests (`T-01` to `T-25`).
- **Zero Financial Guessing:** Never invent or assume accounting rules. If a rule is not explicitly defined in the spec, stop and ask.
- **Tech Stack:** Python 3.12, Django, PostgreSQL 16 (native on Ubuntu 24.04 VPS with 1GB RAM / 20GB disk, no Docker, no Node.js). Frontend: Django Templates + HTMX + Alpine.js + Tailwind CSS Standalone CLI (Persian RTL PWA).
- **Modular Monolith:** All domain code lives under `apps/`: 6 core apps (`core`, `ledger`, `inventory`, `commerce`, `treasury`, `reporting`) plus 4 module apps switched on per business (`payroll`, `production`, `workmgmt`, `assistant`).
- **One-Way Dependency Graph:** `core -> ledger -> inventory -> commerce -> treasury -> reporting`; module apps depend on these and nothing in the core apps imports a module app at module level (lazy `django.apps.get_model` only). No circular imports and no reverse ForeignKeys across apps.
- **Database & Django Safety:**
  - Set `AUTH_USER_MODEL = 'core.User'` before the first migration.
  - Set `ATOMIC_REQUESTS = False` so rejected-attempt `AuditEvent` logs survive rollbacks.
  - Use `on_delete=models.PROTECT` on all financial ForeignKeys.
  - Store money as `BIGINT` (integer Rials) and quantities as `BIGINT` (`qty_milli` = thousandths of base unit). Never use `float`.
- **TDD Workflow:** Write `pytest` tests on PostgreSQL matching Section 18 scenarios first, then implement until all tests pass and `python manage.py makemigrations --check --dry-run` is clean.
- **Stage Discipline:** Stop after each stage, report `pytest` results, and wait for user confirmation before starting the next stage.
- **Cold‑Start Reading Order for AI Agents:** `README.md` → `AGENTS.md` → `docs/CODEBASE_MAP.md` → `docs/hesabb-accounting-architecture-v4.md` (→ `docs/REVIEW_PROTOCOL.md` for reviews). The same order is used in `docs/CODEBASE_MAP.md`.
- **Project Status (2026-12-14):** Stages 0‑8 complete and extended since (cheques, multi-warehouse, attachments, Excel/history import, payroll, production, work management, assistant, review rounds 2026-12-13/14). About 700 tests; GitHub Actions on `main` is the source of the exact count (`pytest --collect-only -q`). Running tests needs PostgreSQL 16 with `btree_gist` available and `collectstatic` done first. Deployment assets (systemd, nginx, logrotate, backup/restore drill) installed on the VPS.
- **Agents other than Claude (Gemini etc.):** also read and obey `GEMINI.md` — branch `dev` only, protected files, tests via GitHub Actions (`.github/workflows/tests.yml`). It overrides this file where they differ.
