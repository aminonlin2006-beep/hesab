# ADR 0003: Strict nonce-based CSP (django-csp 4.0 + Alpine CSP build)

Status: Accepted (2026-12-08)

## Context

Stage 0 put HSTS + a lenient CSP on the server at nginx level
(`script-src 'self' 'unsafe-inline' 'unsafe-eval'`) because the app had
3 inline scripts, 12 inline handlers, and standard Alpine, which evaluates
expressions with `new Function`. That policy is enforced but gives no real
protection against script injection. The prepared draft
(`~/workspace/hesab-stage0/prepared-diffs.md`, section B) said: move the
inline scripts out, replace the handlers, and swap Alpine for the
`@alpinejs/csp` build **of the same version** (3.14.9).

## Decision

- Enforce the policy with `django-csp==4.0` (`CONTENT_SECURITY_POLICY` in
  `config/settings/postgres.py`, `csp` registered in `config/settings/base.py`):
  `default-src 'self'; script-src 'self' 'nonce-<per-request>';
  style-src 'self' 'unsafe-inline'; img-src/font-src/connect-src/
  worker-src/manifest-src 'self'; object-src 'none'; base-uri 'self';
  form-action 'self'; frame-ancestors 'none'; upgrade-insecure-requests`.
  `style-src` deliberately keeps `'unsafe-inline'` for the 99 `style=`
  attributes (moving them to CSS classes is a separate rewrite).
- `HESABB_CSP_REPORT_ONLY=1` sends the same policy as report-only
  (staging first phase); unset/0 enforces it.
- `/admin/` is excluded (`EXCLUDE_URL_PREFIXES`): Django's admin templates
  use inline scripts and break under the strict policy.
- The nginx CSP header is removed for staging only; live keeps the lenient
  nginx policy until this branch is merged and deployed there.

## The draft's "same version" instruction was wrong

Real-Chromium probes (`~/workspace/hesab-stage0/csp-probe-results.md`,
probe 6 in `/tmp/csp-probe/probe6.py`) proved it:

- `@alpinejs/csp@3.14.9` cannot run the app: only a bare identifier
  evaluates (1/12 probe cases passed; even `x-data="{ open: false }"`
  stayed empty; the standard 3.14.9 control passed 12/12).
- `@alpinejs/csp@3.17.6` (latest, AST evaluator; sha256 `4f1fac7f...892`,
  verified against the npm release) supports the app's expressions
  except the rewrite list below.

## What the CSP build cannot evaluate (proven)

- Window globals as bare identifiers (`window`, `document`, `JSON`,
  `Math`, `setTimeout`, and therefore any `window.*` factory call).
- `JSON.parse(document...)` inside an `x-data` argument or literal.
- Arrow functions, function expressions, shorthand methods in `x-data`
  literals, multi-statement handlers (`;`), the comma operator,
  optional chaining (`?.`), `typeof`.

## Rewrite list (all applied)

- All 6 `x-data` factories (`hesabbShell`, `hesabbInvoiceForm`,
  `hesabbTxForm`, `hesabbMultiPay`, `hesabbAdjForm`, `jdatePicker` — 8
  places) are registered with `Alpine.data` on `alpine:init`; the
  template calls are unchanged. Two more factories were added for
  literals that also used `JSON.parse`/shorthand methods:
  `hesabbJournalForm` (manual journal) and `hesabbOpeningForm`
  (opening balances). `hesabbReturnRow` carries the per-row stepper
  (the return form's scope is a small `{q, max}` component, not
  `hesabbTxForm`).
- `JSON.parse(document...)` moved out of `x-data` arguments into the
  factory bodies (`readJson` helper in `static/js/hesabb_forms.js`):
  invoice rows/meta, tx roles, multi-pay rows/cash/bank.
- 17 optional-chaining uses in attributes became ternaries
  (`meta[row.item] ? meta[row.item].code : ''`).
- 2 arrows became methods: flash-message auto-hide is the
  `hesabbFlash` component (auto `init()` + `setTimeout`), and the unit
  `<select>` `@change` is `unitChanged(row, $event)`.
- The bottom-nav multi-statement `@click` became the `goAllSections`
  method on `hesabbShell`.
- The inline `hesabbShell()` script in `base.html` moved to
  `static/js/hesabb_shell.js` (service-worker URL via `data-sw-url` on
  `<body>`; the quick-sheet flag is `quickItems.length` instead of
  `{% if quick_sheet_actions %}`).

## Load order (probe 7, 2026-12-08)

`hesabb_shell.js` must load **before** `lib/alpine.min.js`. Deferred
scripts run in document order and Alpine starts as soon as its own
script executes — it does not wait for `DOMContentLoaded`. Loading the
shell file after Alpine left `x-data="hesabbShell()"` failing with
"Undefined variable: hesabbShell" and the whole dashboard sheet dead,
while every other form worked (`hesabb_forms.js` already loaded before
Alpine). Moving the tag before Alpine fixed it; probe 7
(`tests/test_stage0_csp_browser.py`, mobile viewport 390×844) now
passes with zero console errors, zero page errors and zero failed
requests across login, dashboard, invoice form (addRow + date picker),
tx form, multi-pay, journal entry, opening balances and the return
form stepper.
- The 12 inline handlers became `data-hesabb-*` attributes with
  delegated listeners in `hesabb_forms.js` (share, print, back,
  confirm-delete, shrink-upload, fill-note).
- The 2 JSON data blocks in `multi_pay_form.html` stay as
  `<script type="application/json">` (data, not code — CSP does not
  apply) and are read by the factory.

## What the CSP build does evaluate (proven, no rewrite needed)

`.trim()`, `.includes()`, `.join()`, `.length`,
`.toLocaleString('fa-IR')`, computed access (`meta[row.item]`), ternaries,
`+`/`>`/`<`/`!`/`===`/`&&`/`||`, `$event`, `$nextTick(methodRef)`,
`Alpine.data` with nested object arguments, `init()` auto-run.

## Consequences

- Any new Alpine expression must avoid the list above; the real-browser
  regression test (`tests/test_stage0_csp_browser.py`) renders the main
  forms in Chromium and fails on console errors.
- `/admin/` has no CSP header at all (accepted: admin is staff-only and
  its templates are Django's own).
- `requirements.txt` and `config/settings/*` are protected files: the CI
  guard flags this branch by design; the guard text is reported verbatim
  with the CI result and the merge needs the owner's decision.
