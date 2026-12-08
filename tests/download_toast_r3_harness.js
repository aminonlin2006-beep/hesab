// Minimal DOM stub that runs the REAL static/js/hesabb_forms.js in node and
// drives its download feedback paths. This is the regression test for the
// staging failure of 2026-12-08: clicking «خروجی اکسل» restored the button
// but never showed the «فایل دانلود شد.» toast, because the only toast call
// site was the window-focus handler and a download navigation does not blur
// the window in Chrome.
//
// Round 3 (2026-12-08): the fetch path worked and the toast was sticky,
// but the toast was wired AFTER a.click() on the blob link — and a.click()
// can throw in a real browser, which the outer catch swallowed silently.
// This harness is the round-3 copy: same stub, plus throw variants
// (link-ok-throw-click, link-ok-throw-createobjecturl) and htmx
// lifecycle scenarios (htmx-button-ok, htmx-button-error, htmx-form-ok).
//
// Usage: node tests/download_toast_r3_harness.js <scenario> [js-path]
//   scenarios: link-ok, link-404, link-html, link-error, form-ok,
//              focus-fallback, double-click, slow-fetch, link-ok-sticky,
//              double-download-late, link-ok-throw-click,
//              link-ok-throw-createobjecturl, htmx-button-ok,
//              htmx-button-error, htmx-form-ok
// Prints one JSON line:
//   {toasts, toastsVisible, fetchCalls, downloads, locationAssigns, busy,
//    labelRestored, prevented}
// `toasts` is every toast ever shown; `toastsVisible` is what is still in
// the DOM at the end; `locationAssigns` is every window.location.assign()
// call (the fallback navigation when the blob-link click throws).
// Exit 0 always (assertions live in tests/test_download_toast_round3.py).
'use strict';

const fs = require('fs');
const path = require('path');

const SCENARIO = process.argv[2];
const JS_PATH = process.argv[3] || path.join(__dirname, '..', 'static', 'js', 'hesabb_forms.js');

// ---------------------------------------------------------------- virtual clock
const timers = [];
let now = 0;
let timerSeq = 0;
function setTimeoutVirtual(fn, ms) {
  const id = ++timerSeq;
  timers.push({ id, fn, due: now + (ms || 0) });
  return id;
}
function advance(ms) {
  const target = now + ms;
  for (;;) {
    let next = null;
    for (const t of timers) {
      if (t.due <= target && (!next || t.due < next.due)) next = t;
    }
    if (!next) break;
    timers.splice(timers.indexOf(next), 1);
    now = next.due;
    next.fn();
  }
  now = target;
}

// hesabbToast dedupes with Date.now(): align it with the virtual clock so
// the 8s dedupe and the 4s dismiss share one timeline (in the browser both
// use the real clock; without this, two downloads 10s apart in virtual
// time would still be deduped by real time).
Date.now = () => now;

// ---------------------------------------------------------------- element stub
const byId = {};
const liveElements = [];
function matchesSelector(el, sel) {
  // Only the selectors hesabb_forms.js actually uses.
  const parts = sel.split(',').map((s) => s.trim());
  return parts.some((part) => {
    const tag = /^([a-z]+)/i.exec(part);
    if (tag && el.tagName !== tag[1].toUpperCase()) return false;
    if (part.includes('[data-download]') && !el.hasAttribute('data-download')) return false;
    if (part.includes('[aria-busy="true"]') && el.getAttribute('aria-busy') !== 'true') return false;
    if (part.includes('input[data-busy-hidden="1"]') && !el.hasAttribute('data-busy-hidden')) return false;
    if (part.includes('button[type="submit"]') && el.tagName !== 'BUTTON') return false;
    if (part.includes('button:not([type])') && el.tagName !== 'BUTTON') return false;
    if (part.includes('input[type="submit"]') && el.tagName !== 'INPUT') return false;
    return true;
  });
}

function makeElement(tag) {
  const attrs = {};
  const el = {
    tagName: (tag || 'DIV').toUpperCase(),
    children: [],
    style: {},
    parentNode: null,
    disabled: false,
    value: '',
    textContent: '',
    innerHTML: '',
    href: '',
    download: '',
    type: '',
    target: '',
    action: '',
    id: '',
    _listeners: {},
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    hasAttribute(k) { return k in attrs; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); },
    appendChild(c) {
      c.parentNode = this;
      this.children.push(c);
      if (c.id) byId[c.id] = c;
      return c;
    },
    removeChild(c) {
      const i = this.children.indexOf(c);
      if (i >= 0) this.children.splice(i, 1);
      c.parentNode = null;
      return c;
    },
    remove() { if (this.parentNode) this.parentNode.removeChild(this); },
    click() {
      // Round 3: a real browser can throw on a.click() for a blob link;
      // the JS must toast (before the click) and fall back to navigation.
      if (this.tagName === 'A' && globalThis.__throwAnchorClick) throw new Error('anchor click blocked');
      anchorClicks.push(this);
    },
    focus() {},
    select() {},
    querySelector(sel) {
      const all = this.querySelectorAll(sel);
      return all.length ? all[0] : null;
    },
    querySelectorAll(sel) {
      return this.children.filter((c) => matchesSelector(c, sel));
    },
    closest(sel) {
      if (sel === 'a[data-download]' && this.tagName === 'A' && this.hasAttribute('data-download')) return this;
      return null;
    },
  };
  liveElements.push(el);
  return el;
}

// ---------------------------------------------------------------- document/window
const docListeners = {};
const winListeners = {};
const locationAssigns = [];
const body = makeElement('body');
const documentStub = {
  body,
  addEventListener(t, fn) { (docListeners[t] = docListeners[t] || []).push(fn); },
  createElement(tag) { return makeElement(tag); },
  getElementById(id) { return byId[id] || null; },
  querySelectorAll(sel) {
    return liveElements.filter((el) => matchesSelector(el, sel) && el.parentNode);
  },
};
const windowStub = {
  addEventListener(t, fn) { (winListeners[t] = winListeners[t] || []).push(fn); },
  setTimeout: setTimeoutVirtual,
  location: {
    href: '',
    assign(u) { this.href = u; locationAssigns.push(u); },
  },
  getSelection() { return ''; },
};

global.document = documentStub;
global.window = windowStub;
// (Node 24 already provides a read-only global navigator; the JS only
// touches navigator inside hesabbShare, which these scenarios never call.)
// Node's FormData rejects a form argument; the browser's does not. The
// harness only needs the constructor to accept the argument.
global.FormData = class FormDataStub {
  constructor() { this._fields = []; }
  append(k, v) { this._fields.push([k, v]); }
};

// ---------------------------------------------------------------- fetch stub
const fetchCalls = [];
const anchorClicks = [];
let deferredResolve = null;
function fakeResponse(kind) {
  if (kind === 'ok-xlsx') {
    return {
      ok: true, status: 200,
      headers: { get: (k) => (k === 'content-type' ? 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' : (k === 'content-disposition' ? 'attachment; filename="sales_purchase.xlsx"' : null)) },
      blob: async () => new Blob(['fake-xlsx-bytes']),
    };
  }
  if (kind === 'ok-zip') {
    return {
      ok: true, status: 200,
      headers: { get: (k) => (k === 'content-type' ? 'application/zip' : (k === 'content-disposition' ? 'attachment; filename="hesabb-backup.zip"' : null)) },
      blob: async () => new Blob(['fake-zip-bytes']),
    };
  }
  if (kind === 'html') {
    return {
      ok: true, status: 200,
      headers: { get: (k) => (k === 'content-type' ? 'text/html; charset=utf-8' : null) },
      blob: async () => new Blob(['<html>login</html>']),
    };
  }
  if (kind === '404') {
    return {
      ok: false, status: 404,
      headers: { get: () => null },
      blob: async () => new Blob([]),
    };
  }
  throw new Error('unknown fake response kind: ' + kind);
}

global.fetch = function (url, opts) {
  fetchCalls.push({ url, method: (opts && opts.method) || 'GET' });
  if (SCENARIO === 'link-error') return Promise.reject(new Error('network down'));
  if (SCENARIO === 'slow-fetch') return new Promise((resolve) => { deferredResolve = () => resolve(fakeResponse('ok-xlsx')); });
  if (SCENARIO === 'form-ok') return Promise.resolve(fakeResponse('ok-zip'));
  if (SCENARIO === 'link-404') return Promise.resolve(fakeResponse('404'));
  if (SCENARIO === 'link-html') return Promise.resolve(fakeResponse('html'));
  if (SCENARIO === 'focus-fallback') return new Promise(() => {}); // never settles
  return Promise.resolve(fakeResponse('ok-xlsx'));
};

// ---------------------------------------------------------------- load the real JS
const src = fs.readFileSync(JS_PATH, 'utf-8');
eval(src); // eslint-disable-line no-eval

// ---------------------------------------------------------------- toast observation
const seenToastEls = new Set();
const toasts = [];
function collectToasts() {
  const root = documentStub.getElementById('hesabb-toast-root');
  if (!root) return;
  for (const toastEl of root.children) {
    if (seenToastEls.has(toastEl)) continue;
    seenToastEls.add(toastEl);
    const span = toastEl.children[0];
    toasts.push(span ? span.textContent : '');
  }
}
// Toasts still in the DOM right now (round 2: a sticky download toast must
// still be visible after a 15s wait; a replaced one must not stack).
function toastsVisible() {
  const root = documentStub.getElementById('hesabb-toast-root');
  if (!root) return [];
  return root.children.map((toastEl) => {
    const span = toastEl.children[0];
    return span ? span.textContent : '';
  });
}

function dispatchDoc(type, ev) {
  for (const fn of docListeners[type] || []) fn(ev);
}
function dispatchWin(type, ev) {
  for (const fn of winListeners[type] || []) fn(ev);
}
function fakeEvent(target) {
  const ev = {
    target,
    button: 0,
    ctrlKey: false, metaKey: false, shiftKey: false, altKey: false,
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
  };
  return ev;
}
const tick = () => new Promise((r) => setTimeout(r, 0));

async function main() {
  let link = null;
  let form = null;
  let button = null;
  let prevented = false;

  if (SCENARIO.startsWith('htmx-')) {
    // Round 3: htmx requests had no feedback at all — «بررسی دوباره»
    // was completely silent and the audit filter stuck busy after the
    // first filter. The JS now listens for htmx's lifecycle events.
    if (SCENARIO === 'htmx-button-ok' || SCENARIO === 'htmx-button-error') {
      button = makeElement('button');
      button.type = 'button';
      button.textContent = 'بررسی دوباره';
      button.innerHTML = 'بررسی دوباره';
      body.appendChild(button);
      dispatchDoc('htmx:beforeRequest', { detail: { elt: button }, target: button });
      await tick();
      const afterBeforeRequest = { disabled: button.disabled, busyLabel: button.innerHTML.includes('در حال بارگذاری') };
      if (SCENARIO === 'htmx-button-ok') {
        dispatchDoc('htmx:afterRequest', { detail: { elt: button }, target: button });
      } else {
        dispatchDoc('htmx:responseError', { detail: { elt: button }, target: button });
      }
      await tick();
      collectToasts();
      console.log(JSON.stringify({
        toasts, toastsVisible: toastsVisible(),
        afterBeforeRequest,
        disabled: button.disabled,
        labelRestored: button.innerHTML === 'بررسی دوباره',
        busy: button.getAttribute('aria-busy'),
        locationAssigns,
      }));
      return;
    }
    if (SCENARIO === 'htmx-form-ok') {
      // The audit filter: the submit handler busies the form, and
      // htmx:afterRequest must restore it (before round 3 nothing did).
      form = makeElement('form');
      form.setAttribute('method', 'get');
      button = makeElement('button');
      button.type = 'submit';
      button.textContent = 'فیلتر';
      button.innerHTML = 'فیلتر';
      form.appendChild(button);
      body.appendChild(form);
      const ev = fakeEvent(form);
      ev.submitter = button;
      dispatchDoc('submit', ev);
      await tick();
      const afterSubmit = { disabled: button.disabled, busy: form.getAttribute('aria-busy') };
      dispatchDoc('htmx:afterRequest', { detail: { elt: form }, target: form });
      await tick();
      collectToasts();
      console.log(JSON.stringify({
        toasts, toastsVisible: toastsVisible(),
        afterSubmit,
        disabled: button.disabled,
        labelRestored: button.innerHTML === 'فیلتر',
        busy: form.getAttribute('aria-busy'),
        locationAssigns,
      }));
      return;
    }
    throw new Error('unknown scenario: ' + SCENARIO);
  }

  if (SCENARIO.startsWith('link') || SCENARIO === 'focus-fallback' || SCENARIO === 'double-click' || SCENARIO === 'slow-fetch' || SCENARIO === 'double-download-late') {
    link = makeElement('a');
    link.setAttribute('data-download', '');
    link.href = 'https://example.test/reporting/sales-purchase/?export=xlsx';
    link.textContent = 'خروجی اکسل';
    link.innerHTML = 'خروجی اکسل';
    body.appendChild(link);
    // Round 3 throw variants: the blob-link click (or createObjectURL)
    // throws in the real browser; the toast must already have fired and
    // the fallback navigation must run.
    if (SCENARIO === 'link-ok-throw-click') globalThis.__throwAnchorClick = true;
    if (SCENARIO === 'link-ok-throw-createobjecturl') {
      URL.createObjectURL = () => { throw new Error('createObjectURL blocked'); };
    }
    const ev = fakeEvent(link);
    dispatchDoc('click', ev);
    prevented = ev.defaultPrevented;
    if (SCENARIO === 'double-click') {
      const ev2 = fakeEvent(link);
      dispatchDoc('click', ev2);
    }
  } else if (SCENARIO === 'form-ok') {
    form = makeElement('form');
    form.setAttribute('data-download', '');
    form.setAttribute('method', 'post');
    form.action = 'https://example.test/reporting/export/';
    button = makeElement('button');
    button.type = 'submit';
    button.textContent = 'دریافت فایل پشتیبان‌گیری کامل';
    button.innerHTML = 'دریافت فایل پشتیبان‌گیری کامل';
    form.appendChild(button);
    body.appendChild(form);
    const ev = fakeEvent(form);
    ev.submitter = button;
    dispatchDoc('submit', ev);
    prevented = ev.defaultPrevented;
  } else {
    throw new Error('unknown scenario: ' + SCENARIO);
  }

  await tick();
  await tick();
  collectToasts();

  if (SCENARIO === 'link-ok-sticky') {
    // Round 2: the download toast is sticky now — still on screen after
    // a 15s wait (the old 4s auto-dismiss was already gone by then).
    advance(15000);
    collectToasts();
  }

  if (SCENARIO === 'double-download-late') {
    // First download done; 10s later (past the 8s dedupe) a second
    // download fires a fresh toast that REPLACES the first one instead
    // of stacking next to it.
    advance(10000);
    collectToasts();
    const ev2 = fakeEvent(link);
    dispatchDoc('click', ev2);
    await tick();
    await tick();
    collectToasts();
  }

  if (SCENARIO === 'focus-fallback') {
    // No fetch resolution and no focus yet: nothing toasted, still busy.
    // A focus event (e.g. the download bypassed fetch) restores + toasts.
    dispatchWin('focus', {});
    await tick();
    collectToasts();
  }

  if (SCENARIO === 'slow-fetch') {
    // The 10s fallback fires first: restores silently, no toast yet.
    advance(10000);
    collectToasts();
    const afterFallback = { toasts: [...toasts], busy: link.getAttribute('aria-busy') };
    if (typeof deferredResolve !== 'function') {
      // Old code never fetches: nothing will ever arrive. Report the
      // state instead of crashing, so the harness doubles as the
      // reproduction of the original bug.
      console.log(JSON.stringify({
        toasts, toastsVisible: toastsVisible(), fetchCalls: fetchCalls.length, downloads: [],
        locationAssigns,
        busy: link.getAttribute('aria-busy'), labelRestored: link.innerHTML === 'خروجی اکسل',
        prevented, afterFallback, noFetchIssued: true,
      }));
      return;
    }
    // The file then arrives: the toast must still fire once.
    deferredResolve();
    await tick();
    await tick();
    collectToasts();
    console.log(JSON.stringify({
      toasts,
      toastsVisible: toastsVisible(),
      fetchCalls: fetchCalls.length,
      downloads: anchorClicks.map((a) => a.download),
      locationAssigns,
      busy: link.getAttribute('aria-busy'),
      labelRestored: link.innerHTML === 'خروجی اکسل',
      prevented,
      afterFallback,
    }));
    return;
  }

  console.log(JSON.stringify({
    toasts,
    toastsVisible: toastsVisible(),
    fetchCalls: fetchCalls.length,
    downloads: anchorClicks.map((a) => a.download),
    locationAssigns,
    busy: link ? link.getAttribute('aria-busy') : form.getAttribute('aria-busy'),
    labelRestored: link ? link.innerHTML === 'خروجی اکسل' : button.innerHTML === 'دریافت فایل پشتیبان‌گیری کامل',
    prevented,
  }));
}

main().catch((e) => { console.error(e); process.exit(1); });
