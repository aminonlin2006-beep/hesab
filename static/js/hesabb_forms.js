/* Hesabb form helpers (Phase 5b): Jalali date picker, party/item pickers, invoice form state.
   No money is calculated here: amounts and totals always come from the server preview.
   Jalali <-> Gregorian conversion follows jalaali-js (MIT, Behrang Noruzi Niya). */
(function () {
  'use strict';

  var NET_ERROR_MSG = 'اتصال برقرار نیست؛ دوباره امتحان کنید';

  // ------------------------------------------------------------------ Toast notifications
  // Same message shown at most once per 8s: fast typing / offline retries
  // used to stack identical network-error toasts.
  var lastToastText = '', lastToastAt = 0, lastToastEl = null;
  window.hesabbToast = function (text, kind, opts) {
    if (!text) return;
    var now = Date.now();
    if (String(text) === lastToastText && now - lastToastAt < 8000) return;
    var prevText = lastToastText;
    lastToastText = String(text);
    lastToastAt = now;
    var root = document.getElementById('hesabb-toast-root');
    if (!root) {
      root = document.createElement('div');
      root.id = 'hesabb-toast-root';
      document.body.appendChild(root);
    }
    // A still-visible toast with the same text is replaced instead of
    // stacked: a sticky toast would otherwise pile up on repeat actions.
    if (lastToastEl && lastToastEl.parentNode && String(text) === prevText) {
      lastToastEl.parentNode.removeChild(lastToastEl);
    }
    var k = kind || 'success';
    var cls = k === 'error'
      ? 'bg-[#FEE2E2] border-[#FECACA] text-[#991B1B]'
      : (k === 'warning'
        ? 'bg-[#FEF3C7] border-[#FDE68A] text-[#92400E]'
        : 'bg-[#DCFCE7] border-[#BBF7D0] text-[#166534]');
    var el = document.createElement('div');
    el.setAttribute('role', k === 'error' ? 'alert' : 'status');
    el.className = 'rounded-card px-4 py-2.5 text-[13.5px] font-medium border shadow-xl flex items-center justify-between gap-2 ' + cls;
    el.style.pointerEvents = 'auto';
    el.style.maxWidth = '28rem';
    el.style.width = '100%';
    var span = document.createElement('span');
    span.textContent = String(text);
    span.className = 'flex-1 min-w-0';
    var closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', 'بستن پیام');
    closeBtn.textContent = '×';
    closeBtn.className = 'w-11 h-11 rounded-field flex items-center justify-center shrink-0 text-[18px] font-bold';
    var removed = false;
    function dismiss() {
      if (removed) return;
      removed = true;
      if (el.parentNode) el.parentNode.removeChild(el);
    }
    closeBtn.addEventListener('click', dismiss);
    el.appendChild(span);
    el.appendChild(closeBtn);
    root.appendChild(el);
    lastToastEl = el;
    // Download confirmations stay until dismissed (opts.sticky): the toast
    // used to auto-dismiss after 4s, but the file arrives ~1s after the
    // click and the user looks back later — a 4s toast was already gone
    // (staging re-test 2026-12-08: clicked once, waited 15s, no toast
    // seen, although the file had arrived). Other toasts keep the 4s
    // auto-dismiss.
    if (!(opts && opts.sticky)) window.setTimeout(dismiss, 4000);
  };

  // ------------------------------------------------------------------ Global submit & download feedback
  var SPINNER_SVG =
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true" style="display:inline-block;vertical-align:middle;flex-shrink:0">' +
    '<circle cx="12" cy="12" r="9" opacity="0.25"></circle>' +
    '<path d="M12 3a9 9 0 0 1 9 9">' +
    '<animateTransform attributeName="transform" type="rotate" from="0 12 12" to="360 12 12" dur="0.8s" repeatCount="indefinite"/>' +
    '</path></svg>';

  function setBusyLabel(el, label) {
    if (el.tagName === 'INPUT') {
      if (!el.hasAttribute('data-label')) el.setAttribute('data-label', el.value);
      el.value = label;
    } else {
      if (!el.hasAttribute('data-label')) el.setAttribute('data-label', (el.textContent || '').trim());
      if (!el.hasAttribute('data-label-html')) el.setAttribute('data-label-html', el.innerHTML);
      el.innerHTML = '<span style="display:inline-flex;align-items:center;justify-content:center;gap:6px">' + SPINNER_SVG + '<span>' + label + '</span></span>';
    }
  }

  function restoreButton(btn) {
    if (!btn) return;
    if (btn.hasAttribute('data-busy-disabled')) {
      btn.disabled = false;
      btn.removeAttribute('data-busy-disabled');
    }
    if (btn.hasAttribute('data-label-html')) {
      btn.innerHTML = btn.getAttribute('data-label-html');
      btn.removeAttribute('data-label-html');
      btn.removeAttribute('data-label');
    } else if (btn.hasAttribute('data-label')) {
      if (btn.tagName === 'INPUT') btn.value = btn.getAttribute('data-label');
      else btn.textContent = btn.getAttribute('data-label');
      btn.removeAttribute('data-label');
    }
  }

  function restoreForm(form) {
    if (!form) return;
    form.removeAttribute('aria-busy');
    form.querySelectorAll('input[data-busy-hidden="1"]').forEach(function (inp) {
      if (inp.parentNode) inp.parentNode.removeChild(inp);
    });
    form.querySelectorAll('button, input[type="submit"]').forEach(restoreButton);
  }

  function restoreLink(link) {
    if (!link) return;
    link.removeAttribute('aria-busy');
    link.style.pointerEvents = '';
    link.style.opacity = '';
    if (link.hasAttribute('data-label-html')) {
      link.innerHTML = link.getAttribute('data-label-html');
      link.removeAttribute('data-label-html');
      link.removeAttribute('data-label');
    }
  }

  // Downloads: the browser gives no event when a file download finishes,
  // and — unlike the old assumption — navigating to an attachment does NOT
  // blur the window, so the focus handler below never fires for a
  // download in Chrome: the button just restored silently after the 10s
  // fallback (staging re-test 2026-12-08: clicked twice, restored, no
  // toast). Fetch the file instead: a 2xx non-HTML response proves the
  // server handed the file over, so toast once then. Anything else
  // (network error, error status, an HTML login/error page) restores
  // silently with no toast. The focus handler stays as a fallback for
  // any download that bypasses fetch (modified click, target=_blank).
  // Round 2 (2026-12-08): the fetch path worked — the toast fired — but
  // it auto-dismissed after 4s while the browser test looked back after
  // a 10–15s wait, so it was already gone (reproduced with the real page
  // HTML + real JS in jsdom: toast visible ~0.5–4.5s after the click,
  // gone by 5s). The download toast therefore stays until dismissed
  // (sticky), so it is still on screen whenever the user looks back.
  var DOWNLOAD_DONE_MSG = 'فایل دانلود شد.';
  var DOWNLOAD_ERROR_MSG = 'دانلود انجام نشد؛ دوباره تلاش کنید.';

  // Log a client-side failure for diagnosis (console + GlitchTip when
  // the Sentry-ready code is deployed). Never throws, never toasts by
  // itself: a 404 / login page / network error still restores silently,
  // as the round-1 tests pin — the log is the signal, not a toast.
  function reportError(err, stage) {
    try {
      if (window.console && console.error) console.error('hesabb: failed at ' + stage, err);
    } catch (e) { /* logging must never break the page */ }
    try {
      if (window.Sentry && window.Sentry.captureException) window.Sentry.captureException(err, { tags: { stage: stage } });
    } catch (e) { /* Sentry is optional */ }
  }

  // If the fetch never settles at all (hung connection), the 10s
  // fallback only restores the button and nothing ever reports back.
  // The watchdog below is the only voice that case has: after 30s, if
  // the download is still pending, restore and say so. (30s, not 10s:
  // the round-1 slow-fetch test pins that the 10s fallback is silent
  // and the toast still fires when a slow file finally arrives.)
  function downloadWatchdog(element, restore) {
    window.setTimeout(function () {
      if (element && element.hasAttribute && element.hasAttribute('data-download-pending')) {
        element.removeAttribute('data-download-pending');
        restore(element);
        window.hesabbToast(DOWNLOAD_ERROR_MSG, 'error');
      }
    }, 30000);
  }

  function downloadFilename(resp) {
    var cd = '';
    try { cd = resp.headers.get('content-disposition') || ''; } catch (e) { /* no headers */ }
    var m = /filename\*\s*=\s*UTF-8''([^;\s]+)/i.exec(cd);
    if (m) {
      try { return decodeURIComponent(m[1]); } catch (e) { /* fall through */ }
    }
    m = /filename\s*=\s*"([^"]*)"/i.exec(cd);
    if (m && m[1]) return m[1];
    m = /filename\s*=\s*([^;\s]+)/i.exec(cd);
    return m ? m[1] : '';
  }

  // ------------------------------------------------------------------
  // One fetch wrapper for every non-download fetch in the app.
  // `hesabbFetch` is the only place a raw fetch() is issued: it marks
  // the request as ours (X-Requested-With) and, critically, it gives
  // the request a deadline. A fetch() with no timeout can hang forever
  // (hung connection, dropped transport) and every caller below restores
  // its busy state only on settle — so a no-timeout fetch is an
  // un-stickable busy button. With AbortController the promise always
  // settles and the caller's finally always runs.
  //
  // Timeouts: 30 s for ordinary calls, 60 s for downloads (a report
  // export can take time to generate server-side). The per-call
  // `opts.timeoutMs` overrides; `opts.signal` is not supported —
  // callers do not own the signal here.
  var FETCH_TIMEOUT_MS = 30000;
  var DOWNLOAD_TIMEOUT_MS = 60000;

  function hesabbFetch(url, opts) {
    opts = opts || {};
    var timeoutMs = opts.timeoutMs;
    if (typeof timeoutMs !== 'number' || timeoutMs <= 0) timeoutMs = FETCH_TIMEOUT_MS;
    var headers = {};
    if (opts.headers) {
      for (var k in opts.headers) {
        if (Object.prototype.hasOwnProperty.call(opts.headers, k)) headers[k] = opts.headers[k];
      }
    }
    if (!headers['X-Requested-With']) headers['X-Requested-With'] = 'fetch';
    var controller = null;
    var timer = null;
    var signal;
    if (typeof AbortController === 'function') {
      try {
        controller = new AbortController();
        signal = controller.signal;
        timer = window.setTimeout(function () { controller.abort(); }, timeoutMs);
      } catch (e) { /* AbortController unavailable: proceed without a deadline */ }
    }
    var request = { credentials: opts.credentials || 'same-origin', headers: headers };
    if (opts.method) request.method = opts.method;
    if (opts.body) request.body = opts.body;
    if (signal) request.signal = signal;
    function clear() {
      // The round-3 test harness stubs `window` without clearTimeout;
      // guard it so a stubbed environment never throws here.
      if (timer != null) {
        try { if (typeof window.clearTimeout === 'function') window.clearTimeout(timer); } catch (e) { /* never break settle */ }
      }
    }
    return fetch(url, request).then(function (resp) { clear(); return resp; }, function (err) { clear(); throw err; });
  }

  // Shared JSON helpers on top of the single wrapper (ADR 0002): GET
  // lookups (pickers, global search) and POST quick-adds all go through
  // them, so no call site issues a raw request of its own. A non-OK
  // response yields null from the GET helper; the POST helper returns
  // the response so the caller can read the error body.
  async function hesabbGetJson(url, query, extra) {
    var resp = await hesabbFetch(url + '?q=' + encodeURIComponent(query || '') + (extra || ''));
    if (!resp.ok) return null;
    return resp.json();
  }

  async function hesabbPostJson(url, body, token) {
    return hesabbFetch(url, { method: 'POST', body: body, headers: { 'X-CSRFToken': token ? token.value : '' } });
  }

  // Fetch a download instead of navigating to it, so success is known:
  // file received -> trigger the browser download and toast once;
  // anything else -> restore silently, no toast. `restore` is the
  // form/link restore function; the 10s fallback may already have
  // restored the button, which is fine (restore is idempotent).
  function downloadViaFetch(url, req, element, restore) {
    var done = false;
    function finish(ok) {
      if (done) return;
      done = true;
      if (element) element.removeAttribute('data-download-pending');
      restore(element);
      if (ok) window.hesabbToast(DOWNLOAD_DONE_MSG, 'success', { sticky: true });
    }
    if (element) element.setAttribute('data-download-pending', '1');
    var opts = { credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } };
    if (req) {
      opts.method = req.method || 'POST';
      if (req.body) opts.body = req.body;
    }
    // Downloads get the longer deadline: the file is generated on the
    // server and can be slow. The 10 s silent fallback and the 30 s
    // watchdog below are pinned behaviour and still apply.
    opts.timeoutMs = DOWNLOAD_TIMEOUT_MS;
    hesabbFetch(url, opts).then(function (resp) {
      if (!resp.ok) { reportError(new Error('download HTTP ' + resp.status), 'download-fetch'); finish(false); return null; }
      var ct = '';
      try { ct = (resp.headers.get('content-type') || '').toLowerCase(); } catch (e) { /* no headers */ }
      // An expired session redirects to the login page and a server error
      // renders an HTML page: both come back 200 text/html, and neither
      // is a file, so neither may toast.
      if (ct.indexOf('text/html') !== -1) { finish(false); return null; }
      return resp.blob().then(function (blob) {
        // Round 3 (2026-12-08): the file has arrived — toast NOW,
        // before the browser download trigger. a.click() on a blob
        // link can throw in a real browser (diagnosed from the 20:04
        // staging re-test: fetch succeeded, no toast, button restored)
        // and the old code swallowed the throw in the outer catch, so
        // the toast — wired after the click — never fired.
        finish(true);
        var name = downloadFilename(resp) || 'download';
        var objUrl;
        try {
          objUrl = URL.createObjectURL(blob);
        } catch (e) {
          reportError(e, 'download-createObjectURL');
          // Plain navigation still downloads the file; the fetch
          // confirmation already toasted above.
          window.location.assign(url);
          return;
        }
        try {
          var a = document.createElement('a');
          a.href = objUrl;
          a.download = name;
          document.body.appendChild(a);
          a.click();
          a.remove();
          window.setTimeout(function () { URL.revokeObjectURL(objUrl); }, 1000);
        } catch (e) {
          reportError(e, 'download-anchorClick');
          window.location.assign(objUrl);
          window.setTimeout(function () { URL.revokeObjectURL(objUrl); }, 1000);
        }
      });
    }).catch(function (err) {
      // Network error, blob() failure, or anything else before the file
      // arrived: silent restore (a login page / 404 must not toast),
      // but logged — a silent failure with no signal is what hid the
      // round-2 cause for a whole day.
      reportError(err, 'download-fetch');
      finish(false);
    });
  }

  if (!window.hesabbSubmitGuard) {
    window.hesabbSubmitGuard = true;

    document.addEventListener('submit', function (e) {
      var form = e.target;
      if (!form || form.tagName !== 'FORM') return;
      if (e.defaultPrevented) return;
      if (form.hasAttribute('data-no-busy')) return;
      if (form.target && form.target !== '_self') return;
      if (form.getAttribute('aria-busy') === 'true') {
        e.preventDefault();
        return;
      }

      var isDownload = form.hasAttribute('data-download');
      var method = (form.getAttribute('method') || 'get').toLowerCase();
      var label = isDownload
        ? 'در حال آماده‌سازی فایل…'
        : (method === 'get' ? 'در حال بارگذاری…' : 'در حال ثبت…');

      // Without e.submitter (very old browsers) we cannot know which named button was clicked,
      // so we do not disable anything: a wrong action value would be worse than a double click.
      if (!e.submitter && form.querySelector('button[name], input[type="submit"][name]')) return;
      var submitter = e.submitter || form.querySelector('button[type="submit"], button:not([type]), input[type="submit"]');
      if (submitter && submitter.name) {
        var hidden = document.createElement('input');
        hidden.type = 'hidden';
        hidden.name = submitter.name;
        hidden.value = submitter.value || '';
        hidden.setAttribute('data-busy-hidden', '1');
        form.appendChild(hidden);
      }

      form.setAttribute('aria-busy', 'true');
      var buttons = form.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]');
      buttons.forEach(function (btn) {
        if (!btn.disabled) {
          btn.setAttribute('data-busy-disabled', '1');
          btn.disabled = true;
        }
      });

      if (submitter && !hasHtmxIndicator(submitter)) setBusyLabel(submitter, label);

      if (isDownload) {
        // Fetch the file instead of navigating: only a 2xx non-HTML
        // response proves the download really started (see
        // downloadViaFetch). The 10s fallback still restores the button
        // silently if the server is slow; the toast fires when the file
        // arrives, even after the fallback.
        e.preventDefault();
        downloadViaFetch(form.action, { method: method, body: new FormData(form) }, form, restoreForm);
        window.setTimeout(function () { restoreForm(form); }, 10000);
        downloadWatchdog(form, restoreForm);
      }
    }, false);

    document.addEventListener('click', function (e) {
      var link = e.target && e.target.closest ? e.target.closest('a[data-download]') : null;
      if (!link || e.defaultPrevented) return;
      // A modified click (new tab / window) or a targeted link is the
      // browser's own download flow: leave it alone instead of fetching
      // in this tab.
      if ((e.button !== undefined && e.button !== 0) || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      if (link.target && link.target !== '_self') return;
      if (link.getAttribute('aria-busy') === 'true') {
        e.preventDefault();
        return;
      }
      link.setAttribute('aria-busy', 'true');
      setBusyLabel(link, 'در حال آماده‌سازی فایل…');
      link.style.pointerEvents = 'none';
      link.style.opacity = '0.7';
      // Fetch the file instead of navigating: only a 2xx non-HTML
      // response proves the download really started (see
      // downloadViaFetch). The 10s fallback still restores the link
      // silently if the server is slow.
      e.preventDefault();
      downloadViaFetch(link.href, null, link, restoreLink);
      window.setTimeout(function () { restoreLink(link); }, 10000);
      downloadWatchdog(link, restoreLink);
    }, false);

    // Phase 1 UI redesign: dashboard-alert dismiss (delegated, no inline
    // onclick — strict CSP). Optimistic removal: the box disappears at once
    // and comes back with an error toast if the POST fails, so a failed
    // dismiss is never silent.
    document.addEventListener('click', function (e) {
      var btn = e.target && e.target.closest ? e.target.closest('[data-hesabb-dismiss-alert]') : null;
      if (!btn || e.defaultPrevented) return;
      if ((e.button !== undefined && e.button !== 0) || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      var box = btn.closest('[data-hesabb-alert-box]');
      if (!box) return;
      var url = btn.getAttribute('data-dismiss-url');
      if (!url) return;
      e.preventDefault();
      if (btn.getAttribute('aria-busy') === 'true') return;
      btn.setAttribute('aria-busy', 'true');
      var parent = box.parentNode;
      var next = box.nextSibling;
      var section = box.closest('[data-hesabb-alerts-section]');
      var sectionHidden = false;
      parent.removeChild(box);
      if (section && !section.querySelector('[data-hesabb-alert-box]')) {
        section.style.display = 'none';
        sectionHidden = true;
      }
      var token = document.querySelector('input[name=csrfmiddlewaretoken]');
      var body = new FormData();
      body.append('alert_type', btn.getAttribute('data-alert-type') || '');
      var entityKey = btn.getAttribute('data-entity-key');
      if (entityKey) body.append('entity_key', entityKey);
      var signature = btn.getAttribute('data-signature');
      if (signature) body.append('signature', signature);
      hesabbPostJson(url, body, token).then(function (resp) {
        if (!resp) throw new Error('no response');
        if (!resp.ok) {
          return resp.json().then(function (data) {
            throw new Error((data && data.error) || NET_ERROR_MSG);
          }, function () { throw new Error(NET_ERROR_MSG); });
        }
      }).catch(function (err) {
        // Restore the box (and its section) and say so — never silent.
        if (next) parent.insertBefore(box, next); else parent.appendChild(box);
        if (sectionHidden) section.style.display = '';
        window.hesabbToast(err && err.message ? err.message : NET_ERROR_MSG, 'error');
      }).finally(function () {
        btn.removeAttribute('aria-busy');
      });
    }, false);

    window.addEventListener('pageshow', function () {
      document.querySelectorAll('form[aria-busy="true"]').forEach(function (f) { f.removeAttribute('data-download-pending'); restoreForm(f); });
      document.querySelectorAll('a[data-download][aria-busy="true"]').forEach(function (l) { l.removeAttribute('data-download-pending'); restoreLink(l); });
    });

    // A download dialog takes focus away and returns it when dismissed;
    // restore the button then instead of waiting out the 10s fallback.
    // This is only a fallback now: downloads are fetched (see
    // downloadViaFetch), which toasts on a confirmed file response. The
    // focus path still toasts for any download that bypassed fetch
    // (modified click, target=_blank). Downloads have no Django-messages
    // banner, so this toast is the one feedback for the action, not a
    // duplicate.
    window.addEventListener('focus', function () {
      var restored = false;
      document.querySelectorAll('form[data-download][aria-busy="true"]').forEach(function (f) { f.removeAttribute('data-download-pending'); restoreForm(f); restored = true; });
      document.querySelectorAll('a[data-download][aria-busy="true"]').forEach(function (l) { l.removeAttribute('data-download-pending'); restoreLink(l); restored = true; });
      if (restored) window.hesabbToast(DOWNLOAD_DONE_MSG, 'success', { sticky: true });
    });

    // htmx requests have no feedback of their own: the submit handler
    // above only covers plain forms (and htmx intercepts the submit, so
    // for an hx-get form it may never even run), and an hx-get button
    // is not a form at all. The audit filter stayed busy with
    // «در حال بارگذاری…» after the first filter until a page reload,
    // and «بررسی دوباره» was completely silent (2026-12-08 audit).
    // htmx's own lifecycle events cover both — and any future hx-*
    // action — in one place.
    // True when the element declares an htmx indicator inside it
    // (hx-indicator spinner child). htmx's own CSS reveals that child
    // while the request runs; swapping the label over it would destroy
    // the spinner, so the label swap is skipped there and the
    // framework's visual is the feedback.
    function hasHtmxIndicator(elt) {
      try { return !!elt.querySelector('.htmx-indicator'); } catch (e) { return false; }
    }

    function htmxBusy(elt) {
      if (!elt) return;
      if (elt.tagName === 'FORM') {
        // The submit handler may already have busied this form (a plain
        // submit reaches it before htmx does); never double-apply.
        if (elt.getAttribute('aria-busy') === 'true') return;
        elt.setAttribute('aria-busy', 'true');
        elt.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]').forEach(function (btn) {
          if (!btn.disabled) { btn.setAttribute('data-busy-disabled', '1'); btn.disabled = true; }
        });
        var sub = elt.querySelector('button[type="submit"], button:not([type]), input[type="submit"]');
        if (sub && !hasHtmxIndicator(sub)) setBusyLabel(sub, 'در حال بارگذاری…');
        return;
      }
      if (elt.tagName === 'BUTTON' || (elt.tagName === 'INPUT' && elt.type === 'submit')) {
        if (elt.hasAttribute('data-label') || elt.hasAttribute('data-label-html')) return;
        if (!hasHtmxIndicator(elt)) setBusyLabel(elt, 'در حال بارگذاری…');
        if (!elt.disabled) { elt.setAttribute('data-busy-disabled', '1'); elt.disabled = true; }
        return;
      }
      if (elt.getAttribute('aria-busy') !== 'true') {
        elt.setAttribute('aria-busy', 'true');
        elt.style.pointerEvents = 'none';
        elt.style.opacity = '0.7';
      }
    }

    function htmxRestore(elt) {
      if (!elt) return;
      if (elt.tagName === 'FORM') { restoreForm(elt); return; }
      if (elt.tagName === 'BUTTON' || (elt.tagName === 'INPUT' && elt.type === 'submit')) { restoreButton(elt); return; }
      elt.removeAttribute('aria-busy');
      elt.style.pointerEvents = '';
      elt.style.opacity = '';
    }

    document.addEventListener('htmx:beforeRequest', function (e) {
      htmxBusy(e.detail && e.detail.elt);
    });
    document.addEventListener('htmx:afterRequest', function (e) {
      htmxRestore(e.detail && e.detail.elt);
    });
    // A failed htmx request used to fail silently (no toast, and the
    // button stayed busy until reload): restore and say so.
    function htmxFailed(e) {
      htmxRestore(e.detail && e.detail.elt);
      reportError(new Error('htmx request failed'), 'htmx');
      window.hesabbToast(NET_ERROR_MSG, 'error');
    }
    document.addEventListener('htmx:responseError', htmxFailed);
    document.addEventListener('htmx:sendError', htmxFailed);
    // htmx.config.timeout (30 s, set in base.html) settles a hung or
    // dropped request as a timeout — same restore + error toast as any
    // other failure. This is the guaranteed settle for htmx: no
    // request can stay pending forever.
    document.addEventListener('htmx:timeout', htmxFailed);

    // Last resort for the one case htmx fires no event for: if
    // XMLHttpRequest.send() throws synchronously, htmx never fires
    // afterRequest/responseError/sendError, so even htmx's own
    // indicator and disabled state would stick. A global error
    // handler — event-driven, not a timer — restores exactly the
    // elements this mechanism marked busy and reports the failure.
    // It acts only when something is actually pending, so unrelated
    // errors stay silent. Both hx actions are idempotent GETs, so a
    // restore on a false positive is harmless.
    window.addEventListener('error', function (event) {
      var restored = false;
      document.querySelectorAll('[data-label], [data-label-html]').forEach(function (el) {
        if (el.tagName === 'BUTTON' || (el.tagName === 'INPUT' && el.type === 'submit')) {
          restoreButton(el);
          restored = true;
        }
      });
      document.querySelectorAll('form[aria-busy="true"], a[data-download][aria-busy="true"]').forEach(function (el) {
        if (el.tagName === 'FORM') restoreForm(el); else restoreLink(el);
        restored = true;
      });
      document.querySelectorAll('.htmx-request').forEach(function (el) {
        if (el.classList) el.classList.remove('htmx-request');
        restored = true;
      });
      document.querySelectorAll('[data-disabled-by-htmx]').forEach(function (el) {
        el.removeAttribute('data-disabled-by-htmx');
        el.disabled = false;
        restored = true;
      });
      if (restored) {
        reportError((event && event.error) || new Error('uncaught error while a request was pending'), 'window-error');
        window.hesabbToast(NET_ERROR_MSG, 'error');
      }
    });
  }

  // ------------------------------------------------------------------ Jalali calendar
  var BREAKS = [-61, 9, 38, 199, 426, 686, 756, 818, 1111, 1181, 1210, 1635, 2060, 2097, 2192, 2262, 2324, 2394, 2456, 3178];
  function div(a, b) { return ~~(a / b); }
  function mod(a, b) { return a - ~~(a / b) * b; }
  function jalCal(jy) {
    var bl = BREAKS.length, gy = jy + 621, leapJ = -14, jp = BREAKS[0], jm, jump = 0, leap, leapG, march, n, i;
    for (i = 1; i < bl; i += 1) {
      jm = BREAKS[i]; jump = jm - jp;
      if (jy < jm) break;
      leapJ = leapJ + div(jump, 33) * 8 + div(mod(jump, 33), 4);
      jp = jm;
    }
    n = jy - jp;
    leapJ = leapJ + div(n, 33) * 8 + div(mod(n, 33) + 3, 4);
    if (mod(jump, 33) === 4 && jump - n === 4) leapJ += 1;
    leapG = div(gy, 4) - div((div(gy, 100) + 1) * 3, 4) - 150;
    march = 20 + leapJ - leapG;
    if (jump - n < 6) n = n - jump + div(jump + 4, 33) * 33;
    leap = mod(mod(n + 1, 33) - 1, 4);
    if (leap === -1) leap = 4;
    return { leap: leap, gy: gy, march: march };
  }
  function g2d(gy, gm, gd) {
    var d = div((gy + div(gm - 8, 6) + 100100) * 1461, 4) + div(153 * mod(gm + 9, 12) + 2, 5) + gd - 34840408;
    return d - div(div(gy + 100100 + div(gm - 8, 6), 100) * 3, 4) + 752;
  }
  function d2g(jdn) {
    var j = 4 * jdn + 139361631;
    j = j + div(div(4 * jdn + 183187720, 146097) * 3, 4) * 4 - 3908;
    var i = div(mod(j, 1461), 4) * 5 + 308;
    var gd = div(mod(i, 153), 5) + 1, gm = mod(div(i, 153), 12) + 1, gy = div(j, 1461) - 100100 + div(8 - gm, 6);
    return { gy: gy, gm: gm, gd: gd };
  }
  function j2d(jy, jm, jd) { var r = jalCal(jy); return g2d(r.gy, 3, r.march) + (jm - 1) * 31 - div(jm, 7) * (jm - 7) + jd - 1; }
  function d2j(jdn) {
    var g = d2g(jdn), jy = g.gy - 621, r = jalCal(jy), k = jdn - g2d(g.gy, 3, r.march), jm, jd;
    if (k >= 0) {
      if (k <= 185) { jm = 1 + div(k, 31); jd = mod(k, 31) + 1; return { jy: jy, jm: jm, jd: jd }; }
      k -= 186;
    } else {
      jy -= 1; k += 179; if (r.leap === 1) k += 1;
    }
    jm = 7 + div(k, 30); jd = mod(k, 30) + 1;
    return { jy: jy, jm: jm, jd: jd };
  }
  function monthLength(jy, jm) { return jm <= 6 ? 31 : jm <= 11 ? 30 : (jalCal(jy).leap === 0 ? 30 : 29); }

  var FA = '۰۱۲۳۴۵۶۷۸۹';
  function fa(v) { return String(v).replace(/[0-9]/g, function (d) { return FA[+d]; }); }
  function ascii(v) {
    return String(v || '').replace(/[۰-۹]/g, function (d) { return FA.indexOf(d); })
      .replace(/[٠-٩]/g, function (d) { return '٠١٢٣٤٥٦٧٨٩'.indexOf(d); }).replace(/٫/g, '.');
  }
  // Review 2 (architecture): a client-generated idempotency key for party
  // quick-create — stable per (name, phone) via ensureQuickKey, so retrying
  // the same logical create returns the already-created party instead of
  // a second one. crypto.randomUUID needs a secure context; the fallback
  // only runs on plain-http dev hosts.
  function newQuickKey() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
    return 'qk-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
  }
  function pad(n) { return n < 10 ? '0' + n : String(n); }
  var MONTHS = ['فروردین', 'اردیبهشت', 'خرداد', 'تیر', 'مرداد', 'شهریور', 'مهر', 'آبان', 'آذر', 'دی', 'بهمن', 'اسفند'];

  function todayJalali() {
    var now = new Date();
    return d2j(g2d(now.getFullYear(), now.getMonth() + 1, now.getDate()));
  }

  window.hesabbJalali = { toJalali: d2j, toJdn: j2d, gregorianToJdn: g2d, jdnToGregorian: d2g, monthLength: monthLength };

  window.jdatePicker = function (initial) {
    return {
      value: initial || '',
      open: false,
      viewY: 0,
      viewM: 0,
      weekdays: ['ش', 'ی', 'د', 'س', 'چ', 'پ', 'ج'],
      init() { this.syncView(); },
      parsed() {
        var m = /^(\d{4})[\/-](\d{1,2})[\/-](\d{1,2})$/.exec(ascii(this.value).trim());
        if (!m) return null;
        var y = +m[1], mo = +m[2], d = +m[3];
        if (mo < 1 || mo > 12 || d < 1 || d > monthLength(y, mo)) return null;
        return { jy: y, jm: mo, jd: d };
      },
      syncView() { var p = this.parsed() || todayJalali(); this.viewY = p.jy; this.viewM = p.jm; },
      toggle() { if (!this.open) this.syncView(); this.open = !this.open; },
      // Review 2026-12-13 (M-H67): the 30 day buttons are out of the Tab
      // order (the date is typed; days are for the mouse/finger) and the
      // calendar closes as soon as the keyboard leaves the date field.
      leave(e) {
        var next = e && e.relatedTarget;
        if (!next || !this.$root.contains(next)) this.open = false;
      },
      shift(delta) {
        var m = this.viewM + delta, y = this.viewY;
        if (m < 1) { m = 12; y -= 1; } if (m > 12) { m = 1; y += 1; }
        this.viewY = y; this.viewM = m;
      },
      title() { return MONTHS[this.viewM - 1] + ' ' + fa(this.viewY); },
      cells() {
        var first = j2d(this.viewY, this.viewM, 1), lead = (first + 2) % 7, out = [], i, sel = this.parsed(), t = todayJalali();
        for (i = 0; i < lead; i += 1) out.push({ key: 'b' + i, day: 0 });
        for (i = 1; i <= monthLength(this.viewY, this.viewM); i += 1) {
          out.push({
            key: 'd' + i, day: i, label: fa(i),
            selected: !!sel && sel.jy === this.viewY && sel.jm === this.viewM && sel.jd === i,
            today: t.jy === this.viewY && t.jm === this.viewM && t.jd === i
          });
        }
        return out;
      },
      pick(day) {
        this.value = fa(this.viewY + '/' + pad(this.viewM) + '/' + pad(day));
        this.open = false;
        var input = this.$refs.dateInput;
        if (input) { input.value = this.value; input.dispatchEvent(new Event('change', { bubbles: true })); }
      },
      today() { var t = todayJalali(); this.viewY = t.jy; this.viewM = t.jm; this.pick(t.jd); }
    };
  };

  // ------------------------------------------------------------------ CSP build: Alpine expressions cannot
  // call JSON.parse/document (probe 6: "Undefined variable"), so the
  // x-data factories read their json_script data here, in plain JS,
  // instead of receiving it through x-data arguments.
  function readJson(id) {
    var el = document.getElementById(id);
    if (!el) return null;
    try { return JSON.parse(el.textContent); } catch (e) { return null; }
  }

  // ------------------------------------------------------------------ invoice form
  // Review 1: blankRow used to carry two `more` keys — `more: false` for
  // the discount section and `more: 0` for the remaining-results count
  // (the last one won, so the count silently overwrote the toggle, and
  // lookup() then toggled the discount section open/closed). The count
  // is `remainingResults` now; `more` is only the discount toggle.
  function blankRow() { return { item: '', expense: '', unit: '', qty: '1', price: '', discount: '', description: '', more: false, q: '', results: [], open: false, up: false, active: -1, searching: false, total: 0, hasMore: false, remainingResults: 0, lastPrice: null }; }

  window.hesabbInvoiceForm = function (cfg) {
    var initRows = readJson('invoice-rows') || [];
    var initMeta = readJson('invoice-item-meta') || {};
    return {
      isPurchase: !!cfg.isPurchase,
      meta: initMeta,
      rows: initRows.map(function (r) {
        var row = Object.assign(blankRow(), r);
        row.more = !!(r.discount || r.description);
        row.q = (initMeta[r.item] && initMeta[r.item].name) || '';
        return row;
      }),
      party: { id: cfg.party ? String(cfg.party.id) : '', q: cfg.party ? cfg.party.name : '', results: [], open: false, up: false, active: -1, searching: false, total: 0, hasMore: false, remainingResults: 0 },
      saleMode: cfg.saleMode || 'credit',
      finAccount: cfg.finAccount ? String(cfg.finAccount) : '',
      onlyAccount() {
        // A single active cash box / bank account is chosen for the user.
        if (this.saleMode === 'cash') return cfg.cashOnly ? String(cfg.cashOnly) : '';
        if (this.saleMode === 'pos') return cfg.bankOnly ? String(cfg.bankOnly) : '';
        return '';
      },
      modeChanged() {
        this.finAccount = this.onlyAccount();
        if (this.saleMode !== 'credit' && !this.party.id && cfg.walkin) { this.pickParty(cfg.walkin); }
      },
      preview: { lines: [], totals: null, party_balance: '', errors: [] },
      seq: 0,
      searchSeq: 0,
      loading: false,
      saving: false,
      init() { var self = this; if (!this.finAccount) this.finAccount = this.onlyAccount();
        if (!this.party.id && window.matchMedia && window.matchMedia('(min-width: 1024px)').matches) {
          this.$nextTick(function () { var el = self.$refs.form && self.$refs.form.querySelector('input[placeholder="جست‌وجوی شخص با نام یا تلفن"]'); if (el) { self.quietFocus = true; el.focus(); } });
        } this.$nextTick(function () { self.refresh(); self.rows.forEach(function (r) { if (r.item) self.fetchLastPrice(r); }); }); },
      async fetchLastPrice(row) {
        if (!cfg.lastPriceUrl || !row || !row.item) { if (row) row.lastPrice = null; return; }
        try {
          var qs = '?item_id=' + encodeURIComponent(row.item) + (this.party.id ? '&party_id=' + encodeURIComponent(this.party.id) : '');
          var resp = await hesabbFetch(cfg.lastPriceUrl + qs);
          if (!resp.ok) return;
          row.lastPrice = await resp.json();
        } catch (e) { /* silent: last price is only a hint, not a user action */ }
      },
      async refresh() {
        var mine = ++this.seq;
        this.loading = true;
        try {
          var resp = await hesabbFetch(cfg.previewUrl, { method: 'POST', body: new FormData(this.$refs.form) });
          if (!resp.ok) {
            if (mine === this.seq) window.hesabbToast(NET_ERROR_MSG, 'error');
            return;
          }
          var json = await resp.json();
          if (mine === this.seq) this.preview = json;
        } catch (e) {
          if (mine === this.seq) window.hesabbToast(NET_ERROR_MSG, 'error');
        } finally {
          if (mine === this.seq) this.loading = false;
        }
      },
      async lookup(url, state, extra) {
        // B-02: sequence per combobox, not one shared counter — a party
        // search and an item search in flight together used to cancel
        // each other, so typed text intermittently produced no filtering
        // until an extra keystroke.
        var mine = state._seq = (state._seq || 0) + 1;
        this.loading = true;
        state.searching = true;
        // Open the dropdown now: the «در حال جست‌وجو…» empty state lives
        // inside it, and open was only set after results arrived — so on
        // a fresh search the indicator was never visible (staging re-test
        // 2026-12-08: never seen in snapshots or an 8s wait).
        state.open = true;
        try {
          var json = await hesabbGetJson(url, state.q, extra);
          if (!json) {
            if (mine === state._seq) window.hesabbToast(NET_ERROR_MSG, 'error');
            return;
          }
          if (mine !== state._seq) return;
          state.results = json.results || [];
          // Phase 4: the picker returns the total match count; the
          // templates show «…و N مورد دیگر» instead of silently capping.
          state.total = json.total || 0;
          state.hasMore = !!json.has_more;
          state.remainingResults = Math.max(0, (json.total || 0) - state.results.length);
          state.active = state.results.length ? 0 : -1;
          state.open = true;
        } catch (e) {
          // Keep the previous results: a failed search is not "nothing
          // found", and the toast already reports the connection failure.
          if (mine === state._seq) window.hesabbToast(NET_ERROR_MSG, 'error');
        } finally {
          if (mine === state._seq) { this.loading = false; state.searching = false; }
        }
      },
      // Phase 4 (mobile audit): the item combobox opened downward and was
      // clipped behind the fixed bottom nav / sticky action bar. Flip the
      // dropdown above the input when the space below (minus the mobile
      // chrome) cannot show a useful list and there is more room above.
      place(state, el) {
        if (!el || !el.getBoundingClientRect) { state.up = false; return; }
        var phone = window.innerWidth < 1024;
        // Review 2026-12-13: on a phone, bring the field near the top first so
        // the list has room to open downward instead of over the card title.
        if (phone && el.scrollIntoView && el.getBoundingClientRect().top > window.innerHeight * 0.45) {
          el.scrollIntoView({ block: 'start' });
          window.scrollBy(0, -12);
        }
        var rect = el.getBoundingClientRect();
        // Measure what really covers the bottom (sticky action bar, and the
        // bottom nav where it is still shown) instead of a fixed guess.
        var chrome = 16;
        if (phone) {
          var covers = document.querySelectorAll('.sticky.bottom-\\[76px\\], nav[aria-label="منوی اصلی"]');
          for (var i = 0; i < covers.length; i++) {
            var r = covers[i].getBoundingClientRect();
            if (r.height && getComputedStyle(covers[i]).display !== 'none') chrome = Math.max(chrome, window.innerHeight - r.top + 8);
          }
        }
        var below = window.innerHeight - rect.bottom - chrome;
        var above = rect.top - 12;
        state.up = below < 240 && above > below;
      },
      move(state, delta) {
        if (!state.results.length) return;
        state.open = true;
        state.active = (state.active + delta + state.results.length) % state.results.length;
      },
      // CSP Alpine allows one expression per handler, so focus does
      // place()+search() through these single-call wrappers.
      focusParty(el) {
        // The automatic cursor placed on page load must not drop the list
        // over the date and number fields before the user types anything.
        if (this.quietFocus) { this.quietFocus = false; return; }
        this.place(this.party, el); this.searchParty();
      },
      focusItem(row, el) { this.place(row, el); this.searchItem(row); },
      // ---- party
      searchParty() {
        if (this.party.id && this.party.q !== this.party.name) { this.party.id = ''; }
        this.lookup(cfg.partyUrl, this.party, '&role=' + (this.isPurchase ? 'vendor' : 'customer'));
      },
      pickParty(p) {
        if (!p) return;
        this.party.id = String(p.id); this.party.name = p.name; this.party.q = p.name; this.party.open = false;
        var self = this; this.$nextTick(function () { self.refresh(); self.rows.forEach(function (r) { if (r.item) self.fetchLastPrice(r); }); });
      },
      // ---- items
      searchItem(row) {
        if (row.item && row.q !== (this.meta[row.item] && this.meta[row.item].name)) { row.item = ''; }
        this.lookup(cfg.itemUrl, row, '&type=' + (this.isPurchase ? 'purchase' : 'sales'));
      },
      pickItem(row, it) {
        if (!it) return;
        this.meta[String(it.id)] = { name: it.name, code: it.code, unit: it.unit, stock: it.stock, units: it.units || [] };
        row.item = String(it.id); row.q = it.name; row.open = false; row.unit = '';
        if ((!row.price || cfg.lockPrice) && it.price) row.price = it.price;
        this.fetchLastPrice(row);
        var self = this; this.$nextTick(function () { self.refresh(); });
      },
      addRow() { this.rows.push(blankRow()); var self = this; this.$nextTick(function () { self.refresh(); }); },
      // ---- keyboard flow (review 2026-12-13): party -> item -> qty -> price -> next row
      focusField(idx, name) {
        var form = this.$refs.form; if (!form) return;
        var els = form.querySelectorAll('[name="' + name + '"]');
        if (els[idx]) { els[idx].focus(); if (els[idx].select) els[idx].select(); }
      },
      goItem(idx) {
        var form = this.$refs.form; if (!form) return;
        var els = form.querySelectorAll('input[role="combobox"][aria-label^="کالا یا خدمت ردیف"]');
        if (els[idx]) els[idx].focus();
      },
      // Ctrl/Cmd+Enter belongs to the form (continue to review), never to a
      // field: it must not pick a list item or add an empty row first.
      toggleDiscount(idx) {
        // Opening «تخفیف این قلم» puts the cursor in its box, so typing goes there.
        var row = this.rows[idx]; row.more = !row.more;
        if (row.more) { var self = this; this.$nextTick(function () { self.focusField(idx, 'line_discount'); }); }
      },
      isSubmitKey(e) { return !!(e && (e.ctrlKey || e.metaKey)); },
      qtyEnter(idx, e) { if (this.isSubmitKey(e)) return; this.focusField(idx, 'line_price'); },
      enterParty(e) {
        if (this.isSubmitKey(e)) return;
        var p = this.party.results[this.party.active] || (this.party.results.length ? this.party.results[0] : null);
        if (p) { this.pickParty(p); var self = this; this.$nextTick(function () { self.goItem(0); }); return; }
        if (this.canQuickParty()) this.quickParty();
      },
      enterItem(row, e) {
        if (this.isSubmitKey(e)) return;
        var it = row.results[row.active] || ((row.results || []).length ? row.results[0] : null);
        var idx = this.rows.indexOf(row), self = this;
        if (it) { this.pickItem(row, it); this.$nextTick(function () { self.focusField(idx, 'line_qty'); }); return; }
        if (this.canQuickItem(row)) this.quickItem(row);
      },
      nextRow(idx, e) {
        if (this.isSubmitKey(e)) return;
        var self = this;
        if (idx === this.rows.length - 1) {
          if (!this.rows[idx].item) return;
          this.addRow();
        }
        this.$nextTick(function () { self.goItem(idx + 1); });
      },
      blockEnter(e) {
        // A bare Enter in a text box must never submit the form (the first
        // submit button there is «پیش‌فاکتور»); fields that use Enter handle it.
        if (e && e.target && e.target.tagName === 'INPUT' && !e.ctrlKey && !e.metaKey) e.preventDefault();
      },
      submitReview() {
        var form = this.$refs.form; if (!form) return;
        var btn = form.querySelector('button[type="submit"][value="review"]');
        if (btn) btn.click(); else form.requestSubmit ? form.requestSubmit() : form.submit();
      },
      removeRow(i) {
        if (this.rows.length > 1) this.rows.splice(i, 1); else this.rows[0] = blankRow();
        var self = this; this.$nextTick(function () { self.refresh(); });
      },
      step(row, d) {
        var n = ascii(row.qty), v = /^\d+(\.\d{1,3})?$/.test(n) ? Number(n) : 0;
        row.qty = fa(Math.max(0, Math.round((v + d) * 1000) / 1000));
        var self = this; this.$nextTick(function () { self.refresh(); });
      },
      // ---- quick add (section 12-B): define a missing person or item without leaving the invoice
      quickError: '',
      // Review 2 (architecture): idempotency key for party quick-create,
      // stable per (name, phone) so retrying the same logical create
      // returns the already-created party instead of a second one.
      quickKey: '', quickKeyFor: '',
      ensureQuickKey(name, phone) {
        var content = (name || '') + '\u001f' + (phone || '');
        if (this.quickKeyFor !== content) { this.quickKey = newQuickKey(); this.quickKeyFor = content; }
        return this.quickKey;
      },
      async quickPost(url, data) {
        var body = new FormData();
        Object.keys(data).forEach(function (k) { body.append(k, data[k]); });
        var token = this.$refs.form.querySelector('[name=csrfmiddlewaretoken]');
        var resp;
        try {
          resp = await hesabbPostJson(url, body, token);
        } catch (e) {
          throw new Error(NET_ERROR_MSG);
        }
        var json = {};
        try { json = await resp.json(); } catch (e) { /* not json */ }
        if (!resp.ok) throw new Error(json.error || 'ثبت انجام نشد.');
        return json;
      },
      canQuickParty() {
        var q = (this.party.q || '').trim();
        if (!cfg.quickPartyUrl || this.party.id || q.length < 2) return false;
        return !this.party.results.some(function (p) { return p.name === q; });
      },
      async quickParty() {
        if (this.saving) return;
        this.quickError = '';
        var name = (this.party.q || '').trim();
        this.saving = true;
        try {
          var created = await this.quickPost(cfg.quickPartyUrl, { name: name, request_key: this.ensureQuickKey(name, ''), business_id: cfg.businessId });
          // Review 1: apply only if the user still wants this party — if
          // they picked another party or typed a different name while the
          // request was in flight, the response must not overwrite it.
          if (this.party.q.trim() === name && !this.party.id) this.pickParty(created);
        }
        catch (e) { this.quickError = e.message; window.hesabbToast(e.message, 'error'); }
        finally { this.saving = false; }
      },
      // batch 3: a permanent «+ شخص جدید» with a mini form (name + mobile)
      newParty: { open: false, name: '', phone: '' },
      openNewParty() {
        this.newParty.name = this.party.id ? '' : (this.party.q || '').trim();
        this.newParty.phone = ''; this.newParty.open = true; this.party.open = false;
        var self = this; this.$nextTick(function () { if (self.$refs.newPartyName) self.$refs.newPartyName.focus(); });
      },
      async saveNewParty() {
        if (this.saving) return;
        this.quickError = '';
        var name = (this.newParty.name || '').trim();
        if (name.length < 2) { this.quickError = 'نام شخص را بنویسید.'; return; }
        var phone = (this.newParty.phone || '').trim();
        // Review 2: capture the selection when the request starts — reject
        // the response only if the selection CHANGED while it was pending.
        // A party already selected when the mini-form opened (and still
        // selected) must not block applying the new one.
        var initialPartyId = this.party.id;
        this.saving = true;
        try {
          var created = await this.quickPost(cfg.quickPartyUrl, { name: name, phone: phone, request_key: this.ensureQuickKey(name, phone), business_id: cfg.businessId });
          // Review 1: apply only if the mini-form is still open with the
          // same name and no other party was picked meanwhile.
          if (this.newParty.open && (this.newParty.name || '').trim() === name && this.party.id === initialPartyId) {
            this.pickParty(created);
            this.newParty.open = false;
          }
        } catch (e) { this.quickError = e.message; window.hesabbToast(e.message, 'error'); }
        finally { this.saving = false; }
      },
      // batch 3: «+ کالای جدید» under every row while no item is picked
      canAddItem(row) { return !!cfg.quickItemUrl && !row.item; },
      addItemFromRow(row) {
        if ((row.q || '').trim().length >= 2) { this.quickItem(row); return; }
        this.quickError = 'نام کالای جدید را در همین ردیف بنویسید و دوباره «+ کالای جدید» را بزنید.';
      },
      canQuickItem(row) {
        var q = (row.q || '').trim();
        if (!cfg.quickItemUrl || row.item || q.length < 2) return false;
        return !(row.results || []).some(function (it) { return it.name === q; });
      },
      async quickItem(row) {
        if (this.saving) return;
        this.quickError = '';
        var name = (row.q || '').trim();
        var isPurchase = this.isPurchase;
        this.saving = true;
        try {
          var created = await this.quickPost(cfg.quickItemUrl, { name: name, type: isPurchase ? 'purchase' : 'sales' });
          // Review 1: same guard as quickParty — apply only if the row
          // still wants this item (same text, no item picked, same type).
          if (this.isPurchase === isPurchase && (row.q || '').trim() === name && !row.item) this.pickItem(row, created);
        }
        catch (e) { this.quickError = e.message; window.hesabbToast(e.message, 'error'); }
        finally { this.saving = false; }
      },
      units(row) { var m = row.item && this.meta[row.item]; return (m && m.units) || []; },
      unitLabel(row) { var m = row.item && this.meta[row.item]; return m ? (row.unit || m.unit) : ''; },
      // CSP: the unit <select> used a two-statement @change with an arrow
      // function — both are unparseable in the CSP build, so it is a method.
      unitChanged(row, event) {
        row.unit = event.target.value;
        var self = this;
        this.$nextTick(function () { self.refresh(); });
      },
      // B-01: line net computed locally on input so the row total never
      // waits for blur/debounce/server round-trip; the server preview
      // remains authoritative for invoice totals and errors.
      rowNet(row) {
        function num(v) {
          var s = ascii(v).replace(/[٬,\s]/g, '');
          return /^\d+(\.\d{1,3})?$/.test(s) ? Number(s) : null;
        }
        var qty = num(row.qty), price = num(row.price), disc = num(row.discount) || 0;
        if (qty === null || price === null || (!row.item && !row.expense)) return '';
        var net = Math.round(qty * price) - disc;
        return fa(net.toLocaleString('en-US')).replace(/,/g, '٬') + ' ' + (cfg.unitLabel || '');
      },
      count() { return fa(this.rows.length); },
      fa: fa
    };
  };

  // ------------------------------------------------------------------ «دریافت و پرداخت» forms
  window.hesabbTxForm = function (cfg) {
    return {
      txType: cfg.txType,
      // CSP: tx_form used to pass roles as JSON.parse(document...) in the
      // x-data argument; the factory reads the json_script itself now.
      // Forms that pass roles inline (cheque_form, cheque_detail) win.
      roles: cfg.roles || readJson('tx-roles') || {},
      party: { id: cfg.party ? String(cfg.party.id) : '', name: cfg.party ? cfg.party.name : '', q: cfg.party ? cfg.party.name : '', results: [], open: false, active: -1, searching: false, total: 0, hasMore: false, remainingResults: 0 },
      searchSeq: 0,
      loading: false,
      // Phase 4: quick-add, ported from the invoice form. The form IS the
      // x-data root here, so the CSRF token comes from this.$el (the
      // invoice form uses this.$refs.form, which does not exist here).
      quickError: '',
      // Review 2 (architecture): idempotency key for party quick-create,
      // stable per (name, phone) — see ensureQuickKey in the invoice form.
      quickKey: '', quickKeyFor: '',
      ensureQuickKey(name, phone) {
        var content = (name || '') + '\u001f' + (phone || '');
        if (this.quickKeyFor !== content) { this.quickKey = newQuickKey(); this.quickKeyFor = content; }
        return this.quickKey;
      },
      saving: false,
      role() { return this.roles[this.txType] || ''; },
      needsParty() { return !!this.role(); },
      typeChanged() { this.party.id = ''; this.party.name = ''; this.party.q = ''; this.party.results = []; },
      async searchParty() {
        if (this.party.id && this.party.q !== this.party.name) { this.party.id = ''; }
        var mine = ++this.searchSeq, state = this.party;
        this.loading = true;
        // Phase 4: open the dropdown now so the «در حال جست‌وجو…» empty
        // state is visible (same fix the invoice form already had).
        state.searching = true;
        state.open = true;
        try {
          var resp = await hesabbFetch(cfg.partyUrl + '?role=' + this.role() + '&q=' + encodeURIComponent(state.q || ''));
          if (!resp.ok) {
            if (mine === this.searchSeq) window.hesabbToast(NET_ERROR_MSG, 'error');
            return;
          }
          var json = await resp.json();
          if (mine !== this.searchSeq) return;
          state.results = json.results || []; state.active = state.results.length ? 0 : -1; state.open = true;
          state.total = json.total || 0;
          state.hasMore = !!json.has_more;
          state.remainingResults = Math.max(0, (json.total || 0) - state.results.length);
        } catch (e) {
          state.results = [];
          if (mine === state._seq) window.hesabbToast(NET_ERROR_MSG, 'error');
        } finally {
          if (mine === state._seq) { this.loading = false; state.searching = false; }
        }
      },
      move(delta) {
        var st = this.party; if (!st.results.length) return;
        st.open = true; st.active = (st.active + delta + st.results.length) % st.results.length;
      },
      pickParty(p) { if (!p) return; this.party.id = String(p.id); this.party.name = p.name; this.party.q = p.name; this.party.open = false; },
      // ---- quick add (phase 4; same shape as the invoice form)
      async quickPost(url, data) {
        var body = new FormData();
        Object.keys(data).forEach(function (k) { body.append(k, data[k]); });
        // Do NOT read the token via this.$el: Alpine's $el is the element
        // the directive that invoked the method sits on (the quick-add
        // button), not the <form>, so the lookup returned null and every
        // quick-create POST went out with an empty X-CSRFToken header and
        // 403'd in a real browser (proven by the review-1 browser probe).
        // The page has exactly one csrfmiddlewaretoken input (this form),
        // and all {% csrf_token %} inputs on a page carry the same value.
        var token = (typeof document !== 'undefined')
          ? document.querySelector('input[name=csrfmiddlewaretoken]') : null;
        var resp;
        try {
          resp = await hesabbPostJson(url, body, token);
        } catch (e) {
          throw new Error(NET_ERROR_MSG);
        }
        var json = {};
        try { json = await resp.json(); } catch (e) { /* not json */ }
        if (!resp.ok) throw new Error(json.error || 'ثبت انجام نشد.');
        return json;
      },
      canQuickParty() {
        var q = (this.party.q || '').trim();
        if (!cfg.quickPartyUrl || this.party.id || q.length < 2) return false;
        return !this.party.results.some(function (p) { return p.name === q; });
      },
      async quickParty() {
        if (this.saving) return;
        this.quickError = '';
        var name = (this.party.q || '').trim();
        var txType = this.txType;
        this.saving = true;
        try {
          var created = await this.quickPost(cfg.quickPartyUrl, { name: name, request_key: this.ensureQuickKey(name, ''), business_id: cfg.businessId });
          // Review 1: apply only if the user still wants this party — same
          // type, same text, no other party picked while the request was
          // in flight.
          if (this.txType === txType && this.party.q.trim() === name && !this.party.id) this.pickParty(created);
        }
        catch (e) { this.quickError = e.message; window.hesabbToast(e.message, 'error'); }
        finally { this.saving = false; }
      },
      newParty: { open: false, name: '', phone: '' },
      openNewParty() {
        this.newParty.name = this.party.id ? '' : (this.party.q || '').trim();
        this.newParty.phone = ''; this.newParty.open = true; this.party.open = false;
        var self = this; this.$nextTick(function () { if (self.$refs.newPartyName) self.$refs.newPartyName.focus(); });
      },
      async saveNewParty() {
        if (this.saving) return;
        this.quickError = '';
        var name = (this.newParty.name || '').trim();
        if (name.length < 2) { this.quickError = 'نام شخص را بنویسید.'; return; }
        var phone = (this.newParty.phone || '').trim();
        var txType = this.txType;
        // Review 2: capture the selection when the request starts — reject
        // the response only if the selection CHANGED while it was pending.
        var initialPartyId = this.party.id;
        this.saving = true;
        try {
          var created = await this.quickPost(cfg.quickPartyUrl, { name: name, phone: phone, request_key: this.ensureQuickKey(name, phone), business_id: cfg.businessId });
          // Review 1: apply only if the mini-form is still open with the
          // same name, the type did not change, and no other party was
          // picked meanwhile.
          if (this.txType === txType && this.newParty.open && (this.newParty.name || '').trim() === name && this.party.id === initialPartyId) {
            this.pickParty(created);
            this.newParty.open = false;
          }
        } catch (e) { this.quickError = e.message; window.hesabbToast(e.message, 'error'); }
        finally { this.saving = false; }
      },
      fa: fa
    };
  };

  // ------------------------------------------------------------------ «اصلاح حساب اشخاص»
  window.hesabbAdjForm = function (cfg) {
    // Section 12-3: no customer/vendor side; the server picks 1104 or 2101 from «بدهکار/بستانکار».
    var base = window.hesabbTxForm({ txType: 'adj', roles: { adj: 'all' }, party: cfg.party, partyUrl: cfg.partyUrl, quickPartyUrl: cfg.quickPartyUrl, businessId: cfg.businessId });
    base.effect = cfg.effect || 'credit';
    return base;
  };

  // ------------------------------------------------------------------ batch 5-B: «دریافت / پرداخت ترکیبی»
  // Several rows (cash, card, transfer, cheque); amounts are only typed here, totals come from the server.
  window.hesabbMultiPay = function (cfg) {
    var base = window.hesabbTxForm({ txType: 'mp', roles: { mp: 'all' }, party: cfg.party, partyUrl: cfg.partyUrl, quickPartyUrl: cfg.quickPartyUrl, businessId: cfg.businessId });
    var seq = 0;
    function mk(r) {
      r = r || {};
      seq += 1;
      return { key: seq, method: r.method || 'cash', fa: r.fa || '', amount: r.amount || '', serial: r.serial || '',
               sayad: r.sayad || '', bank: r.bank || '', due: r.due || '' };
    }
    base.direction = cfg.direction;
    // CSP: rows/cash/bank used to arrive as JSON.parse(document...) in the
    // x-data argument; the factory reads the json_script blocks itself now.
    base.cashAccounts = readJson('mp-cash') || [];
    base.bankAccounts = readJson('mp-bank') || [];
    var initRows = readJson('mp-rows');
    base.rows = (initRows && initRows.length ? initRows : [{}]).map(mk);
    base.add = function () { this.rows.push(mk({})); };
    base.remove = function (i) { if (this.rows.length > 1) this.rows.splice(i, 1); };
    base.needsAccount = function (r) { return r.method !== 'cheque' || this.direction === 'out'; };
    base.accountsFor = function (r) { return r.method === 'cash' ? this.cashAccounts : this.bankAccounts; };
    return base;
  };

  // ------------------------------------------------------------------ manual journal entry (CSP: the
  // x-data literal used JSON.parse(document...) plus shorthand methods —
  // both unparseable in the CSP build — so it is a factory now).
  window.hesabbJournalForm = function () {
    var accounts = (readJson('journal-accounts') || []).map(function (a) {
      return { code: a.code, name: a.name, label: fa(a.code) + ' — ' + a.name, key: ascii(a.code) + ' ' + a.name };
    });
    function labelOf(code) {
      for (var i = 0; i < accounts.length; i += 1) if (accounts[i].code === code) return accounts[i].label;
      return code || '';
    }
    function prep(r) {
      r.q = r.q !== undefined ? r.q : labelOf(r.account); r.res = []; r.act = 0; r.open = false; return r;
    }
    return {
      rows: (readJson('journal-rows') || []).map(prep),
      add() { this.rows.push(prep({ account: '', debit: '', credit: '', description: '' })); },
      remove(i) { if (this.rows.length > 2) this.rows.splice(i, 1); },
      // Review 2026-12-13 (M-H70): searchable account box.
      accSearch(row) {
        var q = ascii(row.q || '').trim();
        if (row.account && row.q === labelOf(row.account)) q = '';
        if (row.account && q && row.q !== labelOf(row.account)) row.account = '';
        var out = [];
        for (var i = 0; i < accounts.length && out.length < 30; i += 1) {
          var a = accounts[i];
          if (!q || a.key.indexOf(q) !== -1 || a.code.indexOf(q) === 0) out.push(a);
        }
        row.res = out; row.act = 0; row.open = true;
      },
      accMove(row, d) {
        if (!row.open) { this.accSearch(row); return; }
        var n = row.res.length; if (!n) return;
        row.act = (row.act + d + n) % n;
      },
      accPick(row, a) { row.account = a.code; row.q = a.label; row.open = false; },
      accEnter(row, e) {
        if (e && (e.ctrlKey || e.metaKey)) return;
        var a = row.res[row.act]; if (row.open && a) this.accPick(row, a);
      },
      accBlur(row) {
        var self = this;
        setTimeout(function () {
          row.open = false;
          if (!row.account) { var exact = accounts.filter(function (a) { return a.code === ascii(row.q || '').trim(); })[0]; if (exact) self.accPick(row, exact); }
        }, 150);
      }
    };
  };

  // ------------------------------------------------------------------ opening balances (same CSP reason as above)
  window.hesabbOpeningForm = function () {
    return {
      rows: readJson('opening-rows') || [],
      add() { this.rows.push({ kind: 'cash_bank', target: '', party_mode: 'ar', direction: 'debit', qty: '', amount: '', description: '' }); },
      remove(i) { if (this.rows.length > 1) this.rows.splice(i, 1); }
    };
  };

  // ------------------------------------------------------------------ invoice return rows (CSP: the per-row
  // stepper cannot call the window.hesabbQtyStep global from an Alpine
  // expression — it lives on this small component instead).
  window.hesabbReturnRow = function (qty, remainingMilli) {
    return {
      q: qty || '',
      max: (typeof remainingMilli === 'number' ? remainingMilli : 0) / 1000,
      step(d) { this.q = window.hesabbQtyStep(this.q, d, this.max); },
      all() { this.q = window.hesabbQtyStep(0, this.max, this.max); }
    };
  };

  // ------------------------------------------------------------------ quantity stepper (returns, stock count)
  window.hesabbQtyStep = function (value, delta, max) {
    var n = ascii(value), v = /^\d+(\.\d{1,3})?$/.test(n) ? Number(n) : 0;
    v = Math.max(0, Math.round((v + delta) * 1000) / 1000);
    if (typeof max === 'number' && v > max) v = max;
    return fa(v);
  };

  // ------------------------------------------------------------------ global header search (phase 6):
  // one query across parties, items, invoices, cheques and financial
  // accounts; grouped dropdown, keyboard navigation across groups,
  // Enter goes to the active (first) result, Escape closes.
  window.hesabbGlobalSearch = function (cfg) {
    return {
      // Review 2: each instance (desktop + mobile) owns a unique list id so
      // aria-controls/activedescendant point at its own dropdown. The
      // counter lives on window so a second load of this file cannot reuse
      // an id an earlier instance already owns.
      listId: 'hesabb-global-search-' + (window.__hesabbGsSeq = (window.__hesabbGsSeq || 0) + 1),
      q: '', groups: [], total: 0, open: false, activeG: 0, activeI: 0, searching: false, seq: 0,
      // Review 2: advance the generation immediately on every keystroke so
      // an in-flight response for the previous query can never land after
      // the query changed; only sending the new request stays debounced
      // (search() below).
      bump() { this.seq++; this.searching = true; },
      activeOptionId() {
        var f = this.flat();
        if (!this.open || !f.length) return null;
        return this.listId + '-' + this.activeG + '-' + this.activeI;
      },
      async search() {
        var query = (this.q || '').trim();
        // Review 1: invalidate any in-flight response FIRST — a pending
        // «ab» response must not reopen the dropdown under a cleared query.
        // A one-digit query is a valid invoice number (the server answers
        // with the invoice group only), so it goes through; anything else
        // shorter than 2 characters closes the dropdown.
        var mine = ++this.seq;
        if (query.length < 2 && !(query.length === 1 && /^\d$/.test(ascii(query)))) {
          this.groups = []; this.total = 0; this.open = false; this.searching = false; return;
        }
        this.searching = true;
        this.open = true;
        try {
          var json = await hesabbGetJson(cfg.url, query);
          if (!json) return;
          if (mine !== this.seq) return;
          this.groups = json.groups || [];
          this.total = json.total || 0;
          this.activeG = 0; this.activeI = 0;
          this.open = true;
        } catch (e) { /* keep the previous results: a failed search is not "nothing found" */ }
        finally { if (mine === this.seq) this.searching = false; }
      },
      flat() {
        var out = [];
        for (var g = 0; g < this.groups.length; g++) {
          for (var i = 0; i < this.groups[g].items.length; i++) out.push({ g: g, i: i, item: this.groups[g].items[i] });
        }
        return out;
      },
      move(delta) {
        var f = this.flat();
        if (!f.length) return;
        var pos = 0, found = false;
        for (var k = 0; k < f.length; k++) { if (f[k].g === this.activeG && f[k].i === this.activeI) { pos = k; found = true; break; } }
        if (!found) pos = -1;
        pos = (pos + delta + f.length) % f.length;
        this.activeG = f[pos].g; this.activeI = f[pos].i;
        this.open = true;
      },
      go(item) { if (item && item.url) window.location.href = item.url; },
      goActive() {
        var f = this.flat();
        if (!f.length) return;
        var pos = 0;
        for (var k = 0; k < f.length; k++) { if (f[k].g === this.activeG && f[k].i === this.activeI) { pos = k; break; } }
        this.go(f[pos].item);
      },
      fa: fa
    };
  };

  // ------------------------------------------------------------------ generic filter picker (phase 6):
  // the report filter bar's party/account <select>s are comboboxes now.
  // The hidden input keeps its value until the user picks a row (like a
  // <select>, the selection never changes on typing alone).
  window.hesabbFilterPicker = function (cfg) {
    return {
      q: cfg.label || '',
      // Review 1: the display label («1101 — صندوق») is not the search
      // query — keep it apart, so opening the picker with a selection
      // does not search the combined label (which finds nothing).
      label: cfg.label || '',
      value: cfg.value || '',
      // Review 2: unique list id (the party and account pickers share the
      // page) for aria-controls/activedescendant.
      listId: cfg.listId || '',
      results: [], open: false, active: -1, searching: false, total: 0, hasMore: false, remainingResults: 0, seq: 0,
      // Review 2: when the user leaves the input with unconfirmed text,
      // restore the selected label (or clear the text when nothing is
      // selected) so the displayed text never disagrees with the value
      // that will be submitted.
      restoreLabel() { this.q = this.value ? this.label : ''; },
      activeOptionId() {
        if (!this.open || !this.results.length || this.active < 0) return null;
        return this.listId + '-' + this.active;
      },
      async search() {
        var mine = ++this.seq;
        this.searching = true;
        this.open = true;
        try {
          // While the text is still the untouched selected label, fetch
          // with an empty query (the endpoint returns the valid options /
          // the selected account) instead of searching the label itself.
          var query = (this.value && this.q === this.label) ? '' : this.q;
          var json = await hesabbGetJson(cfg.url, query, cfg.extra);
          if (!json) return;
          if (mine !== this.seq) return;
          this.results = json.results || [];
          this.total = json.total || 0;
          this.hasMore = !!json.has_more;
          this.remainingResults = Math.max(0, (json.total || 0) - this.results.length);
          this.active = this.results.length ? 0 : -1;
          this.open = true;
        } catch (e) { /* keep the previous results */ }
        finally { if (mine === this.seq) this.searching = false; }
      },
      move(delta) {
        if (!this.results.length) return;
        this.open = true;
        this.active = (this.active + delta + this.results.length) % this.results.length;
      },
      pick(r) {
        if (!r) return;
        this.value = String(r.id);
        this.q = r.label || r.name;
        this.label = r.label || r.name;
        this.open = false;
      },
      fa: fa
    };
  };

  // ------------------------------------------------------------------ client-side row filter (phase 5:
  // counts/transfers filter same-page rows). The query and the row text
  // are both normalised through ascii() so Persian digits match the
  // Latin digits the server renders (and vice versa).
  window.hesabbClientFilter = function () {
    return {
      q: '',
      matches(text) {
        var q = ascii(this.q || '').trim().toLowerCase();
        if (!q) return true;
        return ascii(String(text || '')).toLowerCase().indexOf(q) !== -1;
      }
    };
  };

  // ------------------------------------------------------------------ report rows open their document (section 12-1)
  if (!window.hesabbRowLinks) window.hesabbRowLinks = document.addEventListener('click', function (e) {
    var tr = e.target.closest && e.target.closest('tr[data-href]');
    if (!tr || e.target.closest('a,button,input,select,label,summary')) return;
    if (window.getSelection && String(window.getSelection()).length) return;
    window.location.href = tr.getAttribute('data-href');
  }) || true;

  // ------------------------------------------------------------------ CSP build: Alpine expressions cannot
  // resolve window globals (probe 6: "Undefined variable"), so every
  // x-data factory is registered here and called by name in templates.
  // Registered once, on alpine:init (this file also loads non-deferred
  // inside some templates, so the guard keeps a second run harmless).
  if (!window.hesabbAlpineRegistered) {
    window.hesabbAlpineRegistered = true;
    document.addEventListener('alpine:init', function () {
      if (!window.Alpine) return;
      window.Alpine.data('jdatePicker', window.jdatePicker);
      window.Alpine.data('hesabbInvoiceForm', window.hesabbInvoiceForm);
      window.Alpine.data('hesabbTxForm', window.hesabbTxForm);
      window.Alpine.data('hesabbAdjForm', window.hesabbAdjForm);
      window.Alpine.data('hesabbMultiPay', window.hesabbMultiPay);
      window.Alpine.data('hesabbJournalForm', window.hesabbJournalForm);
      window.Alpine.data('hesabbOpeningForm', window.hesabbOpeningForm);
      window.Alpine.data('hesabbReturnRow', window.hesabbReturnRow);
      window.Alpine.data('hesabbClientFilter', window.hesabbClientFilter);
      window.Alpine.data('hesabbGlobalSearch', window.hesabbGlobalSearch);
      window.Alpine.data('hesabbFilterPicker', window.hesabbFilterPicker);
    });
  }

  // ------------------------------------------------------------------ former inline handlers (CSP: no
  // onclick/onsubmit/onchange attributes). One delegated listener per
  // event, driven by data-* attributes set in the templates.
  if (!window.hesabbInlineHandlers) {
    window.hesabbInlineHandlers = true;
    document.addEventListener('click', function (e) {
      var el = e.target.closest && e.target.closest('[data-hesabb-share]');
      if (el) { window.hesabbShare(el); return; }
      el = e.target.closest && e.target.closest('[data-hesabb-print]');
      if (el) { window.print(); return; }
      el = e.target.closest && e.target.closest('[data-hesabb-back]');
      if (el) {
        if (document.referrer && document.referrer.indexOf(location.host) !== -1 && history.length > 1) {
          e.preventDefault();
          history.back();
        }
        return;
      }
      el = e.target.closest && e.target.closest('[data-hesabb-fill-note]');
      if (el) {
        var label = el.closest('label');
        var ta = label && label.querySelector('textarea');
        if (ta) ta.value = el.textContent;
      }
    });
    // The confirm listener runs in the CAPTURE phase so it fires before
    // the submit busy guard above (same target, bubble phase): on
    // cancellation preventDefault() makes the guard return early via its
    // defaultPrevented check, so the button is never disabled and the
    // form never sticks busy. Accepted confirmations continue to the
    // guard as before. (CodeRabbit PR #3: the bubble-phase order left a
    // cancelled delete with a disabled button until reload.)
    document.addEventListener('submit', function (e) {
      var form = e.target && e.target.closest ? e.target.closest('form[data-hesabb-confirm]') : null;
      if (form && !window.confirm(form.getAttribute('data-hesabb-confirm'))) e.preventDefault();
    }, true);
    document.addEventListener('change', function (e) {
      var input = e.target && e.target.closest ? e.target.closest('[data-hesabb-shrink]') : null;
      if (input) window.hesabbShrinkUpload(input);
    });
  }

  // UI redesign phase 2 (§4.2): the combined receipt/payment preview
  // posts action=review with ?print=1 and lands on the review page with
  // data-hesabb-auto-print — open the print dialog once the page (and
  // its fonts) is ready. Only that marker triggers it; every other
  // review page is unaffected. The typeof guard keeps this boot code
  // harmless where document.querySelector is unavailable (the minimal
  // fake-DOM harnesses for the download-toast tests only provide
  // querySelectorAll): in a real browser querySelector always exists,
  // so the feature is unchanged there.
  if (!window.hesabbAutoPrint && typeof document.querySelector === 'function' && document.querySelector('[data-hesabb-auto-print]')) {
    window.hesabbAutoPrint = true;
    var doAutoPrint = function () { window.print(); };
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(function () { setTimeout(doAutoPrint, 50); });
    } else if (document.readyState === 'complete') {
      setTimeout(doAutoPrint, 50);
    } else {
      window.addEventListener('load', function () { setTimeout(doAutoPrint, 50); });
    }
  }
})();

// ------------------------------------------------------------------ batch 4: attachments + sharing
// Photos are resized on the phone (longest side 1600px, JPEG) before upload, then the form is sent.
window.hesabbShrinkUpload = function (input) {
  var file = input.files && input.files[0];
  if (!file) return;
  var form = input.form;
  if (!/^image\/(jpeg|png|webp)$/.test(file.type) || typeof DataTransfer === 'undefined') { form.submit(); return; }
  var img = new Image();
  var url = URL.createObjectURL(file);
  img.onload = function () {
    var scale = Math.min(1, 1600 / Math.max(img.width, img.height));
    var canvas = document.createElement('canvas');
    canvas.width = Math.round(img.width * scale); canvas.height = Math.round(img.height * scale);
    canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
    URL.revokeObjectURL(url);
    canvas.toBlob(function (blob) {
      if (blob && blob.size < file.size) {
        var dt = new DataTransfer();
        dt.items.add(new File([blob], file.name.replace(/\.[^.]+$/, '') + '.jpg', { type: 'image/jpeg' }));
        input.files = dt.files;
      }
      form.submit();
    }, 'image/jpeg', 0.8);
  };
  img.onerror = function () { URL.revokeObjectURL(url); form.submit(); };
  img.src = url;
};

// «ارسال»: the phone's share sheet (WhatsApp, Bale, Telegram, SMS…); on desktop or on error, copy to clipboard.
// On plain HTTP neither navigator.share nor navigator.clipboard exists, so the
// last resort is an in-page dialog with the text selectable: window.prompt is
// auto-dismissed by automated browsers and is poor UX on desktop too, which
// made the share buttons look dead on staging.
window.hesabbShare = function (button) {
  var text = button.getAttribute('data-share-text') || '';
  var title = button.getAttribute('data-share-title') || 'اشتراک‌گذاری';
  function copyText() {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        window.hesabbToast('متن کپی شد؛ در پیام‌رسان بچسبانید.', 'success');
      }).catch(function () {
        showShareDialog(text, title);
      });
    } else {
      showShareDialog(text, title);
    }
  }
  if (navigator.share) {
    navigator.share({ title: title, text: text }).catch(function (err) {
      if (err && err.name === 'AbortError') return;
      copyText();
    });
    return;
  }
  copyText();
};

// In-page share dialog (HTTP fallback): shows the text in a selectable box
// with a copy button. Copying uses textarea.select() + execCommand('copy'),
// which works without a secure context. One dialog at a time; closes on
// «بستن», backdrop click or Escape. A successful copy toasts (one feedback).
function showShareDialog(text, title) {
  closeShareDialog();
  var overlay = document.createElement('div');
  overlay.id = 'hesabb-share-dialog';
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', title);
  overlay.style.cssText = 'position:fixed;inset:0;z-index:60;display:flex;align-items:flex-end;justify-content:center;background:rgba(15,23,42,0.45);padding:16px;';
  var box = document.createElement('div');
  box.style.cssText = 'background:#fff;border-radius:14px;padding:16px;width:100%;max-width:28rem;box-shadow:0 10px 30px rgba(15,23,42,0.25);display:flex;flex-direction:column;gap:10px;';
  var heading = document.createElement('div');
  heading.textContent = title;
  heading.style.cssText = 'font-weight:800;font-size:15px;color:#0f172a;';
  var area = document.createElement('textarea');
  area.readOnly = true;
  area.value = text;
  area.rows = 6;
  area.dir = 'auto';
  area.setAttribute('aria-label', 'متن قابل اشتراک‌گذاری');
  area.style.cssText = 'width:100%;border:1.5px solid #cbd5e1;border-radius:10px;padding:10px;font-size:13.5px;line-height:1.7;color:#0f172a;background:#f8fafc;resize:vertical;';
  var hint = document.createElement('div');
  hint.textContent = 'متن را انتخاب و کپی کنید، یا دکمهٔ «کپی متن» را بزنید.';
  hint.style.cssText = 'font-size:12.5px;color:#64748b;';
  var actions = document.createElement('div');
  actions.style.cssText = 'display:flex;gap:8px;justify-content:flex-start;';
  var copyBtn = document.createElement('button');
  copyBtn.type = 'button';
  copyBtn.textContent = 'کپی متن';
  copyBtn.style.cssText = 'min-height:44px;padding:0 16px;border-radius:10px;background:#4f46e5;color:#fff;font-weight:700;font-size:14px;border:0;cursor:pointer;';
  var closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.textContent = 'بستن';
  closeBtn.style.cssText = 'min-height:44px;padding:0 16px;border-radius:10px;border:1.5px solid #cbd5e1;background:#fff;font-weight:700;font-size:14px;color:#334155;cursor:pointer;';
  copyBtn.addEventListener('click', function () {
    area.focus();
    area.select();
    var copied = false;
    try { copied = document.execCommand('copy'); } catch (e) { copied = false; }
    if (copied) {
      window.hesabbToast('متن کپی شد؛ در پیام‌رسان بچسبانید.', 'success');
      closeShareDialog();
    } else {
      hint.textContent = 'کپی خودکار نشد؛ متن انتخاب شده است — با Ctrl+C کپی کنید.';
    }
  });
  closeBtn.addEventListener('click', closeShareDialog);
  overlay.addEventListener('click', function (e) { if (e.target === overlay) closeShareDialog(); });
  actions.appendChild(copyBtn);
  actions.appendChild(closeBtn);
  box.appendChild(heading);
  box.appendChild(area);
  box.appendChild(hint);
  box.appendChild(actions);
  overlay.appendChild(box);
  document.body.appendChild(overlay);
  area.focus();
  area.select();
}

function closeShareDialog() {
  var old = document.getElementById('hesabb-share-dialog');
  if (old && old.parentNode) old.parentNode.removeChild(old);
}

document.addEventListener('keydown', function (e) {
  if (e.key === 'Escape') closeShareDialog();
});
