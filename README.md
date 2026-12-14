# Hesabb — General Ledger & Accounting Platform

**Status:** v1 – Stages 0‑8 complete and extended since (cheques, multi-warehouse, attachments, Excel/history import, simple mode, UI rounds). Test suite on `main`: 580 collected, 576 passed, 4 skipped (verified 2026-12-12, PostgreSQL 16).  
**Branch:** `main` (all changes committed to `/workspace`).

## Tech Stack
- **Framework:** Django 5.x + Python 3.12
- **Database:** PostgreSQL 16 (native on Ubuntu 24.04 VPS, 1 GB RAM / 20 GB disk, no Docker)
- **Frontend:** Django templates + HTMX (`2.0.10`, `static/lib/htmx.min.js`) + Alpine.js (`3.17.6`, `static/lib/alpine.min.js`) + Tailwind CSS Standalone CLI (`v4.3.5`) + Vazirmatn (`v33.003`, `static/fonts/vazirmatn/`) (Persian RTL PWA)
- **Server:** Gunicorn + Nginx (localhost‑bound Gunicorn, reverse‑proxy with security headers)
- **Background/Jobs:** None (sync‑commit pattern; concurrency tested via PostgreSQL triggers)
- **Backup/Restore:** Encrypted `pg_dump` → AES‑256‑CBC → 7‑day prune; isolated restore drill with `btree_gist` pre‑creation.

## Dependency Graph (one‑way only)
```
core  →  ledger  →  inventory  →  commerce  →  treasury  →  reporting
```
No circular imports, no reverse ForeignKeys across apps.

## Core Engineering Invariants
- **Money:** stored as `BIGINT` integer Rials; never `FLOAT`.
- **Quantities:** `qty_milli` = thousandths of base unit, also `BIGINT`.
- **Atomic requests:** `ATOMIC_REQUESTS = False` so rejected‑attempt `AuditEvent` logs survive rollbacks.
- **ForeignKey protection:** `on_delete=models.PROTECT` on all financial ForeignKeys.
- **Immutability:** PostgreSQL triggers in `apps/ledger/migrations/0002_postgresql_integrity_triggers.py` make posted/reversed `JournalEntry` rows immutable; draft rows remain deletable. Maintenance bypass via `SET LOCAL hesabb.migrating = on`.
- **Idempotency:** every posted document carries a `idempotency_key`; re‑running `seed_demo_data` never creates duplicates.

## Local Development (Alpine sandbox)
```bash
# 1. Ensure venv is active
python3 -m venv .venv && source .venv/bin/activate

# 2. Install deps
pip install -r requirements.txt

# 3. Prerequisites: PostgreSQL 16 with the btree_gist extension available
#    (CREATE EXTENSION btree_gist in the target DB / template1), then
#    apply migrations (DO THIS BEFORE any test run or seed) and collect
#    static files (some tests render pages that resolve static assets)
python manage.py makemigrations --noinput
python manage.py migrate --noinput
python manage.py collectstatic --noinput

# 4. Run the full test suite (creates a fresh test DB)
CI=1 python -m pytest -q

# 5. Tailwind build (one‑off or watch)
./bin/tailwindcss -i assets/css/input.css -o static/css/app.css --minify

# 6. Seed demo data (idempotent)
python manage.py seed_demo_data
```

## VPS Deployment (already configured)
- **Systemd:** `hesabb.service` – Gunicorn 2w2t on `127.0.0.1:8000`.
- **Nginx:** `sites-enabled/hesabb.conf` – reverse‑proxy, security headers, static alias, 10 MiB upload.
- **Logrotate:** `etc/logrotate.d/hesabb` – weekly, 7‑day keep, 20 MiB size threshold.
- **Cron:** `etc/cron.d/hesabb-backup` – daily 03:30 Tehran‑tz encrypted backup.
- **Backup key:** `/etc/hesabb/backup.key` (600 permissions, generated via `openssl rand -hex 32`).
- **`.env` variables** (never commit real values):
  - `DB_NAME=hesabb_dev`
  - `DB_USER=hesabb`
  - `DB_HOST=127.0.0.1`
  - `DB_PORT=5432`
  - `DB_PASSWORD=<set by operator>`
  - `SECRET_KEY=<django secret>`

## Documentation Index (inside `/workspace`)
| File | Purpose |
|------|---------|
| `README.md` | You are here – overview, stack, invariants, setup, deployment, this table. |
| `AGENTS.md` | AI‑agent rules, cold‑start reading order, safe‑change policies. |
| `CLAUDE.md` | Concise pointer: read `AGENTS.md` then `docs/CODEBASE_MAP.md`. |
| `docs/CODEBASE_MAP.md` | Full annotated directory tree, app‑by‑app breakdown, posting‑rule map, trigger map, URL/permission map, test-suite map, ops/runbook. |
| `docs/hesabb-accounting-architecture-v4.md` | Authoritative spec (P‑01 … P‑25, T‑01 … T‑25). |

## Running the Test Suite (with trigger changes)
When you add or modify the migration `apps/ledger/migrations/0002_postgresql_integrity_triggers.py`:
1. `python manage.py migrate ledger 0001` (roll back)
2. `python manage.py migrate ledger 0002` (re‑apply)
3. `CI=1 python -m pytest -q` – the full suite must pass (576 passed, 4 skipped on `main` as of 2026-12-12).
4. If a test that deletes a draft `JournalEntry` fails, the trigger now permits it; if a test that deletes a posted entry fails, the trigger correctly blocks it.

## Seed Data
```bash
python manage.py seed_demo_data
```
Fully idempotent – safe to run repeatedly. Creates demo business, fiscal year, COA, items, cash/bank accounts, opening batch, a cash sale invoice, and a purchase invoice using audited service entry points.

---

*For the full authoritative specification, see `docs/hesabb-accounting-architecture-v4.md`.  
For the AI‑agent roadmap, see `AGENTS.md`.   For the complete code‑base map, see `docs/CODEBASE_MAP.md`.*

## License

Hesab is licensed under the [Apache License 2.0](LICENSE).
