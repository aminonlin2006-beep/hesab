# ADR 0002: One request-feedback mechanism for all async actions

Status: Accepted (2026-12-08)

## Context

Button feedback in the app was wired per mechanism, and each one could
fail silently:

- plain form submits: one global `submit` listener (busy label + disable).
- downloads (`data-download` forms/links): `downloadViaFetch` + a 10 s
  silent fallback + a 30 s watchdog + a window-focus fallback.
- htmx (`hx-get` preflight button, audit filter form): `htmx:beforeRequest`
  / `afterRequest` / `responseError` / `sendError` listeners.
- Alpine (`hesabbInvoiceForm`, `hesabbTxForm`): per-component `saving` /
  `loading` / `searching` flags with `finally`.
- raw `fetch()` at six call sites with no deadline at all.

The 2026-12-08 diagnosis (`~/workspace/download-toast-recheck-diagnosis-20261208.md`)
proved the failure mode: the «بررسی دوباره» `hx-get` never reached the
server, and htmx fired **no** event for it, so every restore path
(`afterRequest` / `responseError` / `sendError`) never ran and the button
stayed busy until a page reload. The vendored htmx 2.0.10 confirms it:
`issueRequest` calls `XMLHttpRequest.send()` outside any `try/catch`, and
`htmx:afterRequest` fires only from `onload` / `onerror` / `onabort` /
`ontimeout`. A round-4 plan answered this with a 30 s watchdog timer; the
owner rejected that as a patch on the defect and ordered the principled
solution instead.

## Decision

One request lifecycle for every async action, with settle guaranteed by
the frameworks' own deadlines — not by timers in our code:

1. **htmx: the framework owns the deadline and the pending state.**
   `<meta name="htmx-config" content='{"timeout": 30000}'>` gives every
   htmx request a 30 s deadline: a hung, dropped or never-responding
   request settles via `ontimeout`, which fires `htmx:afterRequest` and
   `htmx:timeout`, so the restore path always runs. The two `hx-*`
   elements declare `hx-indicator` (a spinner child that htmx's own CSS
   reveals while `.htmx-request` is present) and `hx-disabled-elt`
   (htmx disables and re-enables the element, tracked with its own
   `requestCount` and `data-disabled-by-htmx` markers). Our single
   global `htmx:beforeRequest` / `htmx:afterRequest` listeners stay as
   the label/disabled layer the existing tests pin; they skip the label
   swap where a declared indicator exists, so the framework's spinner
   shows instead of being destroyed by an `innerHTML` swap.
2. **fetch: one wrapper, one deadline.** Every `fetch()` call site goes
   through `hesabbFetch(url, opts)`, which sets `X-Requested-With` and
   aborts via `AbortController` after 30 s (60 s for downloads, whose
   files can be slow to generate). A fetch promise therefore always
   settles; callers keep their `try/finally` flag restore, which now
   cannot wait forever. The wrapper is the only place a raw `fetch(`
   appears.
3. **One toast, one error reporter.** `hesabbToast` is the only toast
   function and `reportError` (console + Sentry when wired) is the only
   log call. Every error path toasts except one deliberate exception:
   a download that answers 404 / HTML / network error restores silently
   (the round-1 tests pin that behaviour — an expired session redirects
   to the login page, which is itself the signal).
4. **Last resort for the one case no framework event covers.** If
   `XMLHttpRequest.send()` throws synchronously, htmx fires nothing and
   even its own indicator/disabled state sticks. A single global
   `window.onerror` handler restores exactly the elements our mechanism
   marked busy (`data-label` / `data-label-html`, `aria-busy`,
   `data-disabled-by-htmx`, `.htmx-request`), logs the failure and
   toasts the network error. It is event-driven, not a timer: it fires
   only on an uncaught exception, and only acts when a request is
   actually pending, so unrelated errors stay silent.

## What was removed, and what was kept

Removed: six raw `fetch()` call sites (now `hesabbFetch`); the need for
any new watchdog timer (none was added in this round; the round-4
watchdog code was discarded before it was ever committed).

Kept, because the protected round-1 tests pin them verbatim: the 10 s
silent download fallback, the 30 s download watchdog, the window-focus
download fallback, and the silent restore on download 404 / HTML /
network error. The download path's `downloadViaFetch` flow and the
sticky download toast are unchanged in behaviour.

Kept, because they are the single mechanism for their class, not
scattered handlers: the one global `submit` listener (plain forms
navigate away, so the page itself is the settle; `pageshow` restores
the cached busy state on back-navigation), and the Alpine reactive
` saving` / `loading` / `searching` flags, which are the declarative
Alpine-native equivalent of `hx-disabled-elt` and were already
`finally`-guarded. Their fetch calls now go through `hesabbFetch`,
which is where the guarantee lives.

## Consequences

- No async action can stick busy forever: htmx requests settle by
  deadline, fetch promises settle by abort, plain forms settle by
  navigation, and the synchronous-throw residual is restored by the
  global error handler.
- Every future `hx-*` element gets feedback for free (framework
  indicator + disabled + timeout + the global listeners); every future
  `fetch()` must go through `hesabbFetch` (a source test enforces
  that no other raw `fetch(` remains).
- Residual risk, stated honestly: a synchronous `send()` throw has no
  known trigger in this app (no thrower in our code, none known in
  Chrome for a fresh same-origin XHR) and is now instrumented
  (`window.onerror` → `reportError` → GlitchTip), so if it ever
  happens the stack is captured and a targeted fix becomes possible.

## Note (2026-12-08, round 5)

The `{# ... #}` comment first added above the `htmx-config` meta in
`base.html` leaked as visible text at the top of every page: Django's
`{# #}` is a **single-line** comment — the lexer does not match it
across newlines, so a multi-line `{# ... #}` renders literally, and
text inside `<head>` is moved by the HTML parser to the top of
`<body>`. Multi-line template notes must use
`{% comment %}...{% endcomment %}`; this one was removed instead,
because the meta tag is self-explanatory and this ADR is the record
of why the 30 s deadline exists. Pinned by
`tests/test_feedback_round5.py`.
