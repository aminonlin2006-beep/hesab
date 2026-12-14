# Hesabb Codebase Map (Stages 0‑8 + cheques, multi-warehouse, payroll, production, work management, assistant)

> **Reading order for AI agents:** `README.md` → `AGENTS.md` → this file → `docs/hesabb-accounting-architecture-v4.md` → `docs/REVIEW_PROTOCOL.md` (reviews).

---

## Full Annotated Directory Tree (relevant files only)

```
workspace/
├─ manage.py                              Django CLI entry (23 lines)
├─ pytest.ini                             addopts = --reuse-db --strict-markers
├─ AGENTS.md                              AI‑agent rules & cold‑start order
├─ CLAUDE.md                              Concise pointer: read AGENTS.md then CODEBASE_MAP.md
├─ README.md                              Project overview, stack, invariants, setup
├─ docs/
│   ├─ hesabb-accounting-architecture-v4.md   ← authoritative spec (P‑01…P‑36, P‑26 retired; T‑01…T‑25)
│   ├─ REVIEW_PROTOCOL.md                  ← how a model/agent reviews the app
│   └─ *-decision.md                       ← payroll, production, work management, assistant, tax label, modian
├─ apps/
│   ├─ core/                              ← auth, permissions, users, businesses, settings, audit
│   │   ├─ models.py
│   │   │   • User(AbstractUser)          → display_name, AUTH_USER_MODEL
│   │   │   • Business                      → NEG_INV_BLOCK/ALLOW, POS_BANK/POSTAL/...
│   │   │   • Role                          → ensure_defaults()
│   │   │   • BusinessMembership
│   │   │   • AuditEvent                    → sanitize_audit_details(), SENSITIVE_AUDIT_KEY_FRAGMENTS
│   │   │   • DocumentCounter               → next_value() with atomic increment
│   │   │   • IdempotencyKey                → business, key, request_hash, result_type, result_id
│   │   ├─ locking.py                       → acquire_posting_locks() canonical lock planner (Fix-10)
│   │   ├─ idempotency.py                   → acquire_idempotency_slot(), complete_idempotency_slot() (Fix-13)
│   │   ├─ permissions.py
│   │   │   • ROLE_* (manager, accountant, operator, viewer)
│   │   │   • PERM_* (view_reports, post_document, apply_discount, manual_journal,
│   │   │       reverse_document, view_profit_cost, full_export, lock_and_close,
│   │   │       change_negative_policy, manage_settings, manage_users, add_account)
│   │   │   • ROLE_DEFAULT_PERMISSIONS
│   │   ├─ services.py                      → require_business_permission(), audit_login_failure(),
│   │       login_is_locked(), revoke_user_sessions()
│   │   ├─ urls.py                          → path("", views.dashboard_view, ...),
│   │       path("login/", views.login_view), path("logout/", views.logout_view),
│   │       path("sessions/revoke/", views.revoke_sessions_view), …
│   │   └─ views.py                         → login_view, dashboard_view, revoke_sessions_view,
│   │       session_security_view, business_select_view, …
│   ├─ ledger/                            ← fiscal years, accounts, journal entries/lines, triggers
│   │   ├─ models.py
│   │   │   • FiscalYear                  → business(PROTECT), name, start_date, end_date,
│   │   │       status(open/closed), closing_entry/journal_entry(PROTECT, related_name="+")
│   │   │   • Account                       → LEVEL_GROUP/ GENERAL/ SUBSIDIARY,
│   │   │       BALANCE_DEBIT/ CREDIT, code CharField(unique=True per business),
│   │   │       DIM_CASH_ACCOUNT, is_postable BooleanField(default=True)
│   │   │   • JournalEntry                  → business, fiscal_year, number, effective_date,
│   │       posted_at, description, status (draft/posted/reversed), created_by, posted_by,
│   │       idempotency_key, source_type, source_id, entry_role, rule_code,
│       generation, posting_rule_version, payload_hash, reversed_entry_id,
│       created_by_id, posted_by_id
│   │   │   • JournalLine                   → journal_entry, line_no, account(FK→Account),
│   │       debit BIGINT, credit BIGINT
│   │   │   • Control account codes: 1101‑1106, 2101 (cash, bank, …)
│   │   ├─ services.py                      → JournalLineInput, post_journal_entry(),
│   │       reverse_journal_entry(_domain_call), create_fiscal_year(), seed_default_coa()
│   │   ├─ migrations/
│   │   │   ├─ 0002_postgresql_integrity_triggers.py
│   │   │   │   • hesabb_reject_immutable_row() – trigger on ledger_journalline,
│   │   │   │     inventory_stockmovement, treasury_cashmovement, ledger_journalentry
│   │   │   │     – draft‑deletable, posted/reversed immutable
│   │   │   └─ 0003_fix14_hardening_triggers.py
│   │   │       • status documents, invoice lines, allocations; bypass only for
│   │   │         session_user = 'hesabb_migrator' (see «PostgreSQL Triggers»)
│   │   ├─ coa.py                           → CLOSING_ONLY_ACCOUNT_CODES, CONTROL_ACCOUNT_CODES
│   │   ├─ urls.py                          → path("journal-entries/", …), path("journal-lines/", …),
│   │       path("entries/<int:pk>/reverse/", …), …
│   │   └─ views.py                         → entry_form, entry_list, entry_reverse, …
│   ├─ inventory/                         ← items, stock movements, warehouses
│   │   ├─ source_types.py                  → SRC_* canonical source_type constants
│   │   ├─ models.py                        → Item, StockBalance, StockMovement(+post_uncovered_*),
│   │       StockCount, StockCountLine, Warehouse
│   │   ├─ services.py                      → create_item, ensure_default_warehouse(),
│   │       record_opening_stock_movement(), reverse_stock_movements_for_source(),
│   │       post_stock_count(), rebuild_stock_balance()
│   │   ├─ urls.py                          → path("items/", …), path("stock-movements/", …), …
│   │   └─ views.py                         → item_form, item_list, stock_movement_form, …
│   ├─ commerce/                          ← parties, invoices, payments
│   │   ├─ models.py                        → Invoice, InvoiceLine, Party, ProvisionalCostSettlement
│   │   │   • Invoice                       → business, fiscal_year, number, effective_date,
│   │       status (draft/posted), posted_at, description, source_type, source_id,
│       idempotency_key, cash_transaction, revenue_account
│   │   │   • InvoiceLine                   → invoice, line_no, account, item(FK→Item),
│   │       qty_milli, unit_price_rial, discount_percent
│   │   │   • Party                         → code, name, tax_id, address, is_customer, is_vendor (no role required since Fix-27; flags auto-filled by mark_party_role)
│   │   ├─ services.py                      → InvoiceLineInput, post_invoice(), create_party(),
│       post_purchase_invoice()
│   │   ├─ urls.py                          → path("invoices/", …), path("invoices/<int:pk>/", …),
│   │       path("invoices/<int:pk>/pay/", …), …
│   │   └─ views.py                         → invoice_form, invoice_list, invoice_pay, …
│   ├─ treasury/                          ← financial accounts, cash movements, allocations
│   │   ├─ models.py                        → FinancialAccount, CashMovement, CashTransaction,
│   │       OpeningBatch, OpeningBatchLine, Allocation, PartyAdjustment (P-25)
│   │   │   • FinancialAccount              → business, name, account_type (cash/bank),
│   │       account_number, currency, balance_rial, is_active
│   │   │   • CashMovement                  → financial_account, contra_account,
│   │       amount_rial, bucket (settled/pending), direction (debit/credit)
│   │   │   • CashTransaction               → tx_type (TX_PAYMENT/TX_RECEIPT),
│   │       effective_date, amount_rial, actor, financial_account, contra_account,
│       idempotency_key, confirm_warnings
│   │   │   • OpeningBatch                  → business, fiscal_year, effective_date,
│   │       lines (OpeningBatchLine), posted_at, description
│   │   │   • OpeningBatchLine              → line_kind, direction, amount_rial,
│   │       financial_account, party, item, warehouse, qty_milli, account, description
│   │   ├─ allocations.py                   → allocate_amount, release_allocation,
│   │       auto_allocate_return, list_party_credit_sources, get_invoice_open_balance,
│   │       get_source_remaining_capacity, get_party_unused_credit_1104/debit_2101
│   │   ├─ services.py                      → create_financial_account,
│       post_cash_transaction, post_opening_balance, post_cash_sale_invoice,
│       post_party_adjustment, reverse_party_adjustment, get_financial_account_balance, OpeningLineInput
│   │   ├─ urls.py                          → path("accounts/", …), path("cash-movements/", …),
│   │       path("transactions/", …), path("opening-batches/", …),
│   │       path("return-credit/<int:invoice_id>/allocate/", …)
│   │   └─ views.py                         → account_form, cash_movement_form, transaction_form, …
│   └─ reporting/                         ← reports, closings, reconciliations, exports
│       ├─ models.py                        → various report‑related models
│       ├─ services.py                      → reconciliation functions, closing checks
│       ├─ urls.py                          → report endpoints
│       └─ views.py                         → report handlers
└─ deploy/
    ├─ hesabb.service                     systemd unit for Gunicorn (2w2t, 127.0.0.1:8000)
    ├─ nginx-hesabb.conf                  reverse‑proxy with security headers,
    │   static alias, 10 MiB upload, cache
    ├─ logrotate-hesabb.conf              weekly rotation, 7‑day keep, 20 MiB size threshold
    ├─ backup.sh                          encrypted pg_dump → AES‑256‑CBC → 7‑day prune + optional rclone
    ├─ restore_test.sh                    isolated drill (temp DB, btree_gist pre‑creation,
    │   exact row‑count comparison, cleanup)
    └─ hesabb-backup.cron                 daily 03:30 Tehran‑tz encrypted backup

templates/
│   base.html                             dir="rtl", name="viewport", data‑attribute
│       logout form (data‑logout-url), HTMX/Alpine guards
│   commerce/invoice_form.html
│   treasury/opening.html
│   …
assets/css/input.css                     Tailwind v4 source (kept outside static/ so
│       ManifestStaticFilesStorage does not post-process @import "tailwindcss")

static/
│   sw.js                                 service worker: method≠GET guard,
│       STATIC_PREFIX check
│   app.css                               compiled output
│   lib/        (htmx, alpine; not "vendor/" because some git tools ignore that name)
│       alpine.min.js
│       htmx.min.js
```

---

## App‑by‑App Breakdown

### core
- **Models:** User, Business, Role, BusinessMembership, AuditEvent, DocumentCounter.
- **Key fields:** User.display_name; Business.NEG_INV_BLOCK/ALLOW, POS_BANK/POSTAL/ZONE/...
- **Services:** require_business_permission, audit_login_failure, login_is_locked, revoke_user_sessions.
- **Permissions:** ROLE_* + PERM_* as defined in permissions.py; ROLE_DEFAULT_PERMISSIONS table.
- **URLs:** dashboard, login, logout, sessions/revoke, sessions/security, businesses, settings, audit.
- **Views:** login, dashboard, revoke_sessions_view, business_select_view, settings_view.

### ledger
- **Models:** FiscalYear (with ExclusionConstraint non‑overlapping), Account (3‑level COA, balance debit/credit, is_postable), JournalEntry (status draft/posted/reversed, idempotency_key, source_*), JournalLine (line_no, debit/credit BIGINT).
- **Triggers:** `0002` (immutability + balance) and `0003` (Fix‑14: status documents, invoice lines, allocations; bypass only for `session_user = 'hesabb_migrator'`) – see the trigger table below.
- **Services:** JournalLineInput, post_journal_entry, reverse_journal_entry, create_fiscal_year, seed_default_coa.
- **COA codes:** 1101‑1106, 2101 control accounts; CLOSING_ONLY_ACCOUNT_CODES set.
- **URLs:** journal‑entries, journal‑lines, entry‑reverse.
- **Views:** entry_form, entry_list, entry_reverse.

### inventory
- **Models:** Item (code unique, item_type, name, base_unit, is_integer_only, default_sale_price, revenue_account), StockMovement, Warehouse.
- **Services:** create_item, ensure_default_warehouse, record_opening_stock_movement.
- **URLs:** items, stock‑movements.
- **Views:** item_form, item_list, stock_movement_form.

### commerce
- **Models:** Invoice, InvoiceLine, Party.
- **Batch 3 extension points:** `apps/core/modules.py` (register_module: menus/permissions/doc types/quick actions, per-business on/off and section merge), `apps/core/events.py` (document_posted / document_voided after commit), `apps/treasury/autosettle.py` (FIFO listener), `Business.auto_settle` / `modules` (simple mode was removed in review batch 5).
- **Services:** InvoiceLineInput, post_invoice, create_party, post_purchase_invoice.
- **URLs:** invoices, invoices‑pay.
- **Views:** invoice_form, invoice_list, invoice_pay.

### treasury
- **Models:** FinancialAccount (type cash/bank, account_number, balance_rial, is_active), CashMovement, CashTransaction, OpeningBatch, OpeningBatchLine.
- **Services:** create_financial_account, post_cash_transaction, post_opening_balance, post_cash_sale_invoice, get_financial_account_balance, OpeningLineInput.
- **URLs:** accounts, cash‑movements, transactions, opening‑batches.
- **Views:** account_form, cash_movement_form, transaction_form.

### reporting
- **Services:** `integrity.py` (`check_integrity`, `assert_source_parity`), `reconciliation.py`, `closing.py`, `services.py`, `exporters.py`, `importers.py`.
- **Commands:** `python manage.py check_integrity` (Fix‑00 invariant verifier).
- **URLs:** various report endpoints.
- **Views:** report handlers.

### Module apps (each depends on the six core apps, never the reverse; switched on per business in settings)
- **payroll** – employees, yearly parameters (`PayrollParameter`, 1405 defaults only for 1405), monthly/Eid/severance/leave-buyout runs, payments, DSK insurance and tax exports (`exports.py`). Rule P‑35. See `docs/payroll-decision.md`, `docs/payroll-legal-exports.md`.
- **production** – BOM, workstations, production orders, WIP on 1110. Rule P‑36. See `docs/production-decision.md`.
- **workmgmt** – locations, work types, daily plans, confirmed attendance feeding payroll, labour cost by location/type. See `docs/work-management-decision.md`.
- **assistant** – AI drafts that a user with `post_document` reviews and posts. See `docs/ai-assistant-decision.md`.

---

## Posting‑Rule (P‑xx) → Python Mapping

| Rule | Description | Python file | Service function |
|------|-------------|-------------|------------------|
| P‑01 | فروش نسیهٔ کالا | `apps/commerce/services.py` | `post_invoice` |
| P‑02 | فروش خدمت | `apps/commerce/services.py` | `post_invoice` |
| P‑03 | فروش نقدی/کارتی (فاکتور + دریافت + تخصیص در یک تراکنش) | `apps/treasury/services.py` | `post_cash_sale_invoice` |
| P‑04 | برگشت فروش | `apps/commerce/services.py` | `post_invoice` |
| P‑05 | خرید نسیهٔ کالا | `apps/commerce/services.py` | `post_invoice` |
| P‑06 | خرید خدمت/هزینه از فروشنده | `apps/commerce/services.py` | `post_invoice` |
| P‑07 | برگشت خرید (و بستن ماندهٔ ارزش به 5101) | `apps/commerce/services.py · apps/inventory/services.py` | `post_invoice · record_outbound_stock` |
| P‑08 … P‑14 | دریافت، پرداخت، هزینهٔ نقدی/پرداخت‌نشده، انتقال، واریز کارت‌خوان، برداشت/آوردهٔ مالک | `apps/treasury/services.py` | `post_cash_transaction` |
| P‑15 / P‑16 | کسری / اضافی شمارش | `apps/inventory/services.py` | `post_stock_count` |
| P‑17 | تعدیل بهای موجودی منفی (رکورد جدای `ProvisionalCostSettlement` به تفکیک انبار) | `apps/inventory/services.py · apps/commerce/services.py` | `record_inbound_stock · _apply_p17_to_provisional_sales_lines` |
| P‑18 | افتتاحیهٔ شروع کار | `apps/treasury/services.py` | `post_opening_balance` |
| P‑19 | بستن سال | `apps/ledger/services.py (فراخوان از apps/reporting/closing.py)` | `post_closing_entry_p19 · close_fiscal_year` |
| P‑20 | افتتاحیهٔ سال بعد | `apps/ledger/services.py` | `post_opening_carryforward_entry_p20` |
| P‑21 | سند دستی | `apps/ledger/services.py` | `create_draft_journal_entry · post_journal_entry (is_manual)` |
| P‑22 / P‑23 | استرداد وجه به مشتری / از فروشنده | `apps/treasury/services.py` | `post_cash_transaction (مسیر خودکار در apps/treasury/tx_forms.py:_auto_refund_type)` |
| P‑24 | سند وجه با حساب مقابل آزاد | `apps/treasury/services.py` | `post_cash_transaction` |
| P‑25 | اصلاح حساب اشخاص | `apps/treasury/services.py` | `post_party_adjustment` |
| P‑26 | تهاتر خودکار — **کنار گذاشته شد** (تصمیم مالک، Fix-28) | — | — |
| P‑27 / P‑32 | دریافت چک مشتری / صدور چک | `apps/treasury/cheques.py` | `register_cheque` |
| P‑28 … P‑31, P‑33, P‑34 | وصول، برگشت، عودت، خرج، برگشت خرج‌شده، پاس و برگشت چک صادره | `apps/treasury/cheques.py` | `change_cheque_status (جدول `TRANSITIONS`)` |
| P‑35 | لیست حقوق، عیدی، سنوات و بازخرید مرخصی | `apps/payroll/services.py` | `post_run · _post_settlement_run · pay_run_obligation` |
| P‑36 | کارت تولید (مواد، دستمزد، سربار، WIP روی 1110) | `apps/production/services.py` | `post_order` |

The rule code is stored on each `JournalLine.rule_code` / `JournalEntry.rule_code`; `grep -rn '"P-xx"' apps` finds every use. P‑27…P‑36 are specified in `docs/hesabb-accounting-architecture-v4.md` (rules table) and in `docs/payroll-decision.md` / `docs/production-decision.md`.

---

## PostgreSQL Triggers

| Migration | Table | Trigger | Rule |
|-----------|-------|---------|------|
| `ledger/0002` | `core_auditevent` | `hesabb_audit_immutable` | no UPDATE/DELETE |
| `ledger/0002` | `inventory_stockmovement` | `hesabb_stock_movement_immutable` | no UPDATE/DELETE |
| `ledger/0002` | `treasury_cashmovement` | `hesabb_cash_movement_immutable` | no UPDATE/DELETE |
| `ledger/0002` | `ledger_journalline` | `hesabb_journal_line_immutable` | only lines of a draft entry may change |
| `ledger/0002` | `ledger_journalentry` | `hesabb_journal_entry_immutable` | draft deletable; posted only → reversed |
| `ledger/0002` | `ledger_journalline` / `ledger_journalentry` | `hesabb_journal_line_balanced`, `hesabb_journal_entry_balanced` (CONSTRAINT, deferred) | a posted entry must balance |
| `ledger/0003` | `commerce_invoice`, `treasury_cashtransaction`, `treasury_openingbatch`, `commerce_openingpartybalance`, `treasury_partyadjustment` | `hesabb_*_immutable` (`hesabb_guard_status_doc`) | status documents: draft editable, posted only → reversed |
| `ledger/0003` | `commerce_invoiceline` | `hesabb_invoiceline_immutable` | lines of a posted invoice are immutable |
| `ledger/0003` | `treasury_allocation` | `hesabb_allocation_immutable` | only active → released |
| `treasury/0007` | `treasury_chequeevent` | `hesabb_chequeevent_immutable` (`hesabb_guard_status_doc`) | same status-document rule as above |

**Maintenance bypass (Fix‑14, `ledger/0003`):** the old `SET LOCAL hesabb.migrating` GUC is gone. The triggers let a row through only when `session_user = 'hesabb_migrator'` (the migration role, `DB_MIGRATOR_USER` in `config/settings/postgres.py`). The app role can never bypass them.

---

## URL Routes (selected)

| Path | View | Name | Permissions |
|------|------|------|-------------|
| `/` | `dashboard_view` | `dashboard` | – |
| `/login/` | `login_view` | `login` | – |
| `/logout/` | `logout_view` | `logout` | – |
| `/sessions/revoke/` | `revoke_sessions_view` | `revoke_sessions` | `PERM_MANAGE_USERS` |
| `/sessions/security/` | `session_security_view` | `session_security` | – |
| `/businesses/` | `business_select_view` | `business_select` | – |
| `/settings/` | `business_settings_view` | `business_settings` | – |
| `/audit/` | `audit_list_view` | `audit_list` | – |
| `/journal-entries/` | … | … | – |
| `/invoices/` | … | … | – |
| `/accounts/` | … | … | – |
| `/reports/pickers/search/` | `global_search_view` | `reporting:global_search` | `PERM_VIEW_REPORTS` — grouped `{groups, total}`; one-digit query answers the invoice group only; parties/items `has_more` is `total > 5` (display cap); account-number matching is restricted to the visible last-4 suffix without `PERM_VIEW_PROFIT_COST` (stored numbers are normalised with `translate`, so mixed Persian/ASCII digits match); item stock is limited to the member's allowed warehouses |
| `/reports/pickers/accounts/` | `account_search_view` | `reporting:account_search` | `PERM_VIEW_REPORTS` — `{results, total, has_more}`; detail (معین, level 3) accounts only, inactive included |
| `/reports/pickers/parties/` | `report_party_search_view` | `reporting:report_party_search` | `PERM_VIEW_REPORTS` — `{results, total, has_more}`; report-authorized party picker for viewer users (the commerce picker needs `PERM_POST_DOCUMENT`); inactive parties included, matching the report context |
| `/pickers/parties/new/` | `party_quick_create_view` | `commerce:party_quick_create` | `PERM_ADD_ACCOUNT` — creates a party from inside a form; optional `request_key` (client-generated, stable per name+phone) makes a retry return the already-created party instead of a second one (Fix-13 slot) |

---

## Test Suite Map (2026-12-14: about 700 tests in 90+ `tests/test_*.py` files; run `pytest --collect-only -q | tail -1` for the exact count)

The table below is the original stage map, not the full inventory: the suite has since grown to cover cheques, multi-warehouse, attachments, Excel/history import, payroll, production, work management, the assistant and the review rounds (`tests/test_review_2026*.py`). Prerequisites for a local run: PostgreSQL 16 with the `btree_gist` extension available and `python manage.py collectstatic --noinput` before pytest.

| Test file | Test name | What it covers |
|-----------|-----------|----------------|
| `tests/test_stage1_*.py` | t01‑t06 | Counter, permissions, UI flow, RTL, audit immutability |
| `tests/test_stage2_ledger.py` | t11‑t14 | Manual journal validation, control accounts, reversal, reports |
| `tests/test_stage3_master_opening.py` | d08‑t15 | Opening balance, idempotency, policy changes, walk‑in party |
| `tests/test_stage4_commerce_inventory.py` | t01‑t24 | Weighted avg, last‑unit sales, negative‑stock, discounts, concurrent last‑unit |
| `tests/test_stage5_treasury.py` | – | Cash transactions, overdraft prevention |
| `tests/test_stage6_*.py` | – | – |
| `tests/test_stage7_closing.py` | t23 | Fiscal‑year close, draft‑entry deletion via GUC bypass |
| `tests/test_stage8_hardening.py` | – | Raw‑SQL immutability, lockout after 5 failures, session revocation, PWA/rtl, concurrent counter/payment |
| `tests/test_fix00_integrity.py` | Fix‑00 | `check_integrity` (Inv‑1..Inv‑7), `assert_source_parity` rollback |
| `tests/test_phase1_fixes.py` | Fix‑01..06, Fix‑02b | Inventory integrity, reversals, weighted avg, provisional cost settlements |
| `tests/test_phase2_fixes.py` | Fix‑07..09, Fix‑09b | Return credit allocation, P‑22/P‑23/P‑11, P‑25, `list_party_open_targets`, Inv‑8 |
| `tests/test_phase3_fixes.py` | Fix‑10..15, Fix‑10b | Lock planner, post-lock checks, idempotency, DB triggers, cash window check |
| `tests/test_phase4_fixes.py` | Fix‑16..19, Fix‑17b | As-of-date `reversal_date`, detailed reconciliation, TB level 4 & P‑20/3103 virtual opening, ledger RBAC, operator restrictions |

(Each test maps to one or more `P‑xx` / `T‑xx` rules.)

---

## Operations & Deployment Runbook

| Artifact | Purpose | Key variables |
|----------|---------|---------------|
| `deploy/hesabb.service` | Systemd – Gunicorn 2w2t on 127.0.0.1:8000 | – |
| `deploy/nginx-hesabb.conf` | Nginx reverse‑proxy, security headers, static alias, 10 MiB upload | `server_name <VPS_IP>;` |
| `deploy/logrotate-hesabb.conf` | Weekly log rotation, 7‑day keep, 20 MiB threshold | – |
| `deploy/backup.sh` | Encrypted `pg_dump` → AES‑256‑CBC, 7‑day prune, optional rclone | `KEY_FILE=/etc/hesabb/backup.key` |
| `deploy/restore_test.sh` | Isolated restore drill (temp DB, `btree_gist` pre‑creation, row‑count compare) | `SUPER_USER=postgres` (or `<SECRET>` placeholder) |
| `deploy/hesabb-backup.cron` | Daily 03:30 Tehran‑tz backup | `CRON_TZ=Asia/Tehran` |
| `.env` (on VPS) | `DB_NAME=hesabb_dev`, `DB_USER=hesabb`, `DB_HOST=127.0.0.1`, `DB_PORT=5432`, `DB_PASSWORD=<set by operator>`, `SECRET_KEY=<django secret>` | Never commit real values |

**Backup‑restore notes:**  
- `backup.sh` produces `/var/backups/hesabb/hesabb-YYYYMMDDTHHMMSSZ.sql.gz.enc`.  
- `restore_test.sh` creates an isolated temp DB, pre‑creates `btree_gist`, restores the dump (with `CREATE EXTENSION` line stripped), then compares exact `pg_stat_user_tables` row counts against the source.  
- Cleanup removes the temp DB with `dropdb -U postgres -f`.

---

## Cold‑Start Reading Order for AI Agents

1. `README.md` – high‑level overview, stack, invariants, setup commands.  
2. `AGENTS.md` – project‑wide rules, safe‑change policies, what must not be guessed.  
3. `docs/CODEBASE_MAP.md` – this file – full annotated tree, app maps, trigger map, test map, runbook.  
4. `docs/hesabb-accounting-architecture-v4.md` – the authoritative spec (P‑01 … P‑36, P‑26 retired; T‑01 … T‑25).  
5. `docs/REVIEW_PROTOCOL.md` – only when reviewing.  

Any future change that touches a model, migration, service, view, or URL must follow the “safe‑change” checklist in `AGENTS.md` and be reflected in `CODEBASE_MAP.md` and the spec.

--- 

*End of CODEBASE_MAP.md*