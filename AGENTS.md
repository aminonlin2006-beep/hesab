# Hesabb Project Rules & Constraints

- **Single Source of Truth:** `docs/hesabb-accounting-architecture-v4.md` is the authoritative specification for architecture, chart of accounts, posting rules (`P-01` to `P-25`), data model, and numeric acceptance tests (`T-01` to `T-25`).
- **Zero Financial Guessing:** Never invent or assume accounting rules. If a rule is not explicitly defined in the spec, stop and ask.
- **Tech Stack:** Python 3.12, Django, PostgreSQL 16 (native on Ubuntu 24.04 VPS with 1GB RAM / 20GB disk, no Docker, no Node.js). Frontend: Django Templates + HTMX + Alpine.js + Tailwind CSS Standalone CLI (Persian RTL PWA).
- **Strict 6-App Modular Monolith:** All domain code lives under `apps/` in strictly 6 Django apps: `core`, `ledger`, `inventory`, `commerce`, `treasury`, `reporting`.
- **One-Way Dependency Graph:** `core -> ledger -> inventory -> commerce -> treasury -> reporting`. No circular imports and no reverse ForeignKeys across apps.
- **Database & Django Safety:**
  - Set `AUTH_USER_MODEL = 'core.User'` before the first migration.
  - Set `ATOMIC_REQUESTS = False` so rejected-attempt `AuditEvent` logs survive rollbacks.
  - Use `on_delete=models.PROTECT` on all financial ForeignKeys.
  - Store money as `BIGINT` (integer Rials) and quantities as `BIGINT` (`qty_milli` = thousandths of base unit). Never use `float`.
- **TDD Workflow:** Write `pytest` tests on PostgreSQL matching Section 18 scenarios first, then implement until all tests pass and `python manage.py makemigrations --check --dry-run` is clean.
- **Stage Discipline:** Stop after each stage, report `pytest` results, and wait for user confirmation before starting the next stage.
- **Cold‑Start Reading Order for AI Agents:** `README.md` → `AGENTS.md` → `docs/CODEBASE_MAP.md` → `docs/hesabb-accounting-architecture-v4.md`. Always begin here for any new AI coding agent joining the project.
- **Project Status (as of this writing):** Stages 0‑8 complete and extended since (cheques, multi-warehouse, attachments, Excel/history import, simple mode, UI rounds). Test suite on `main`: 580 collected, 576 passed, 4 skipped (verified 2026-12-12). Running tests needs PostgreSQL 16 with `btree_gist` available and `collectstatic` done first. Deployment assets (systemd, nginx, logrotate, backup/restore drill) installed on the VPS at `<VPS_IP>`.
- **Agents other than Claude (Gemini etc.):** also read and obey `GEMINI.md` — branch `dev` only, protected files, tests via GitHub Actions (`.github/workflows/tests.yml`). It overrides this file where they differ.
