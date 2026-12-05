#!/usr/bin/env python3
"""Phase 5a UI screenshots with real checks (Fix-5a-b item 1).

Runs on the server, against the same nginx address a user opens, so CSS/JS are
served exactly as in the browser. Uses Chromium through the DevTools protocol
over a pipe (standard library only; no Playwright needed).

Every check must pass before its screenshot is written; on any failure the
script exits with status 1 and does not write that screenshot.

Usage (on the server, from the project root, with .env loaded):
    .venv/bin/python scripts/ui_snapshots.py
    .venv/bin/python scripts/ui_snapshots.py --base-url http://127.0.0.1 --user hesabb_demo_manager

For a quick run without Django (e.g. a local mock page):
    python scripts/ui_snapshots.py --cookie sessionid=XYZ --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "docs" / "screenshots" / "phase5a"
BRAND_900 = "rgb(30, 27, 75)"
MOBILE = (390, 844)
DESKTOP = (1280, 1000)


class CheckFailed(Exception):
    pass


# --------------------------------------------------------------------------- CDP over pipe
class Browser:
    """Minimal Chrome DevTools Protocol client using --remote-debugging-pipe (fd 3 in, fd 4 out)."""

    def __init__(self, chrome: str):
        self.profile = tempfile.mkdtemp(prefix="hesabb-shots-")
        self._log = open(os.path.join(self.profile, "chrome-stderr.log"), "wb")
        to_chrome_r, self._to_chrome_w = os.pipe()
        self._from_chrome_r, from_chrome_w = os.pipe()

        def _child_fds():
            # Move both ends above 4 first so dup2 onto 3/4 cannot clobber one of them.
            r = os.dup(to_chrome_r) if to_chrome_r <= 4 else to_chrome_r
            w = os.dup(from_chrome_w) if from_chrome_w <= 4 else from_chrome_w
            while r <= 4:
                r = os.dup(r)
            while w <= 4:
                w = os.dup(w)
            os.dup2(r, 3)
            os.dup2(w, 4)

        args = [
            chrome,
            "--headless=new",
            "--remote-debugging-pipe",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            "--no-first-run",
            "--no-default-browser-check",
            "--force-color-profile=srgb",
            "--lang=fa-IR",
            f"--user-data-dir={self.profile}",
            "about:blank",
        ]
        self.proc = subprocess.Popen(
            args,
            preexec_fn=_child_fds,
            close_fds=False,
            stdout=subprocess.DEVNULL,
            stderr=self._log,
        )
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        self._buf = b""
        self._next_id = 0
        self.events: list[dict] = []
        self.session: str | None = None

    def _read_message(self, timeout: float) -> dict:
        import select

        deadline = time.time() + timeout
        while b"\0" not in self._buf:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise CheckFailed("browser did not answer in time")
            ready, _, _ = select.select([self._from_chrome_r], [], [], remaining)
            if ready:
                chunk = os.read(self._from_chrome_r, 1 << 20)
                if not chunk:
                    raise CheckFailed("browser closed the pipe: " + self.stderr_tail())
                self._buf += chunk
        raw, self._buf = self._buf.split(b"\0", 1)
        return json.loads(raw)

    def send(self, method: str, params: dict | None = None, *, session: bool = True, timeout: float = 30) -> dict:
        self._next_id += 1
        msg = {"id": self._next_id, "method": method, "params": params or {}}
        if session and self.session:
            msg["sessionId"] = self.session
        try:
            os.write(self._to_chrome_w, json.dumps(msg).encode() + b"\0")
        except BrokenPipeError as exc:
            raise CheckFailed("browser is not running: " + self.stderr_tail()) from exc
        while True:
            reply = self._read_message(timeout)
            if reply.get("id") == self._next_id:
                if "error" in reply:
                    raise CheckFailed(f"{method}: {reply['error'].get('message')}")
                return reply.get("result", {})
            if "method" in reply:
                self.events.append(reply)

    def wait_event(self, name: str, timeout: float = 30) -> dict:
        deadline = time.time() + timeout
        while True:
            for i, ev in enumerate(self.events):
                if ev.get("method") == name:
                    return self.events.pop(i)
            remaining = deadline - time.time()
            if remaining <= 0:
                raise CheckFailed(f"timeout waiting for {name}")
            msg = self._read_message(remaining)
            if "method" in msg:
                self.events.append(msg)

    def stderr_tail(self) -> str:
        try:
            self._log.flush()
            text = Path(self._log.name).read_bytes().decode("utf-8", "replace")
            return " | ".join(text.strip().splitlines()[-5:]) or "(no stderr)"
        except Exception:  # noqa: BLE001
            return "(no stderr)"

    def open_page(self) -> None:
        target = self.send("Target.createTarget", {"url": "about:blank"}, session=False)
        attached = self.send(
            "Target.attachToTarget", {"targetId": target["targetId"], "flatten": True}, session=False
        )
        self.session = attached["sessionId"]
        self.send("Page.enable")
        self.send("Runtime.enable")
        self.send("Network.enable")

    def close(self) -> None:
        try:
            self.send("Browser.close", session=False, timeout=5)
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()
        shutil.rmtree(self.profile, ignore_errors=True)

    # ---- helpers
    def viewport(self, width: int, height: int, *, remember: bool = False) -> None:
        if remember or not hasattr(self, "_size"):
            self._size = (width, height)
        mobile = width < 1024
        self.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile},
        )

    def goto(self, url: str) -> None:
        self.events.clear()
        result = self.send("Page.navigate", {"url": url})
        if result.get("errorText"):
            raise CheckFailed(f"navigation to {url} failed: {result['errorText']}")
        self.wait_event("Page.loadEventFired", timeout=40)

    def js(self, expression: str, *, timeout: float = 30):
        result = self.send(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True},
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            text = result["exceptionDetails"].get("exception", {}).get("description") or result[
                "exceptionDetails"
            ].get("text")
            raise CheckFailed(f"JS error: {text}")
        return result.get("result", {}).get("value")

    def wait_true(self, expression: str, what: str, timeout: float = 8) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.js(f"Boolean({expression})"):
                return
            time.sleep(0.15)
        raise CheckFailed(f"{what}: not true after {timeout}s")

    def screenshot(self, path: Path, *, full_page: bool) -> bytes:
        if full_page:
            # Like Playwright's full_page: grow the viewport to the content height so
            # position:fixed elements (bottom nav) sit at the real bottom of the page.
            metrics = self.send("Page.getLayoutMetrics")
            size = metrics.get("cssContentSize") or metrics["contentSize"]
            width = int(metrics["cssLayoutViewport"]["clientWidth"])
            height = max(int(size["height"]), int(metrics["cssLayoutViewport"]["clientHeight"]))
            self.viewport(width, height)
            time.sleep(0.4)
            data = self.send("Page.captureScreenshot", {"format": "png"})["data"]
            self.viewport(*self._size)
        else:
            data = self.send("Page.captureScreenshot", {"format": "png"})["data"]
        raw = base64.b64decode(data)
        path.write_bytes(raw)
        return raw


# --------------------------------------------------------------------------- JS snippets
VISIBLE_JS = """
(el => {
  if (!el) return false;
  const s = getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0;
})"""


def visible(selector: str) -> str:
    return f"{VISIBLE_JS}(document.querySelector({json.dumps(selector)}))"


def click_by_text(selector: str, text: str) -> str:
    return (
        f"(() => {{ const el = [...document.querySelectorAll({json.dumps(selector)})]"
        f".find(e => e.textContent.trim() === {json.dumps(text)} && {VISIBLE_JS}(e));"
        " if (!el) return false; el.click(); return true; })()"
    )


# --------------------------------------------------------------------------- checks
def check_assets(b: Browser, base_url: str) -> list[str]:
    urls = b.js(
        "[...document.querySelectorAll('link[rel=stylesheet][href], script[src]')]"
        ".map(e => e.getAttribute('href') || e.getAttribute('src'))"
    ) or []
    patterns = {
        "css/app.*.css": re.compile(r"/static/css/app\.[0-9a-f]{12}\.css$"),
        "lib/htmx.min.*.js": re.compile(r"/static/lib/htmx\.min\.[0-9a-f]{12}\.js$"),
        "lib/alpine.min.*.js": re.compile(r"/static/lib/alpine\.min\.[0-9a-f]{12}\.js$"),
    }
    lines = []
    for label, pattern in patterns.items():
        match = next((u for u in urls if pattern.search(u)), None)
        if match is None:
            raise CheckFailed(f"{label}: not referenced by the page (found: {urls})")
        full = match if match.startswith("http") else base_url.rstrip("/") + match
        try:
            with urllib.request.urlopen(full, timeout=15) as resp:
                status = resp.status
        except Exception as exc:  # noqa: BLE001
            raise CheckFailed(f"{label}: {full} -> {exc}") from exc
        if status != 200:
            raise CheckFailed(f"{label}: {full} -> HTTP {status}")
        lines.append(f"OK  {label} 200 ({match})")
    return lines


def check_common(b: Browser, base_url: str) -> list[str]:
    lines = check_assets(b, base_url)
    b.wait_true("window.Alpine && typeof window.Alpine.start === 'function'", "window.Alpine defined")
    lines.append("OK  window.Alpine defined")
    loaded = b.js(
        "(async () => { await document.fonts.ready;"
        " const faces = await document.fonts.load('700 16px Vazirmatn');"
        " return {n: faces.length, check: document.fonts.check('16px Vazirmatn'),"
        " family: getComputedStyle(document.body).fontFamily}; })()"
    )
    if not loaded or loaded["n"] < 1 or not loaded["check"] or "Vazirmatn" not in loaded["family"]:
        raise CheckFailed(f"Vazirmatn font not loaded: {loaded}")
    lines.append(f"OK  Vazirmatn loaded (body font-family: {loaded['family']})")
    return lines


def mobile_header_color(b: Browser) -> str:
    return b.js(
        f"(() => {{ const el = [...document.querySelectorAll('.bg-brand-900')].find(e => {VISIBLE_JS}(e));"
        " return el ? getComputedStyle(el).backgroundColor : null; })()"
    )


# --------------------------------------------------------------------------- phase 5b: forms
SALES_DARK = "rgb(21, 128, 61)"  # #15803D


def _pick_first_js(input_selector: str, index: int = 0) -> str:
    """Focus a picker input (opens the search list) and choose the first result, like a user tap."""
    return f"""
(async () => {{
  const input = document.querySelectorAll({json.dumps(input_selector)})[{index}];
  if (!input) return 'no input';
  input.focus();
  input.dispatchEvent(new Event('focus'));
  for (let i = 0; i < 40; i++) {{
    const box = input.parentElement.querySelector('[role=listbox]');
    const first = box && box.querySelector('[role=option]');
    if (first && getComputedStyle(box).display !== 'none') {{
      first.dispatchEvent(new MouseEvent('mousedown', {{bubbles: true}}));
      return 'ok';
    }}
    await new Promise(r => setTimeout(r, 150));
  }}
  return 'no results';
}})()"""


# --------------------------------------------------------------------------- phase 5c: lists, details, reports
LIST_PAGES_5C = (
    ("/commerce/invoices/?type=sales", "invoice_list"),
    ("/treasury/transactions/", "tx_list"),
    ("/commerce/parties/?role=customer", "party_list"),
    ("/inventory/items/", "item_list"),
    ("/treasury/accounts/", "account_list"),
    ("/ledger/entries/", "entry_list"),
    ("/audit/", "audit_list"),
    ("/reporting/sales-purchase/?kind=sales", "report_sales"),
    ("/reporting/management/?section=income", "report_income"),
    ("/reporting/management/?section=balance", "report_balance"),
    ("/reporting/parties/?section=statement", "report_party_statement"),
    ("/ledger/reports/trial-balance/?columns=6", "report_trial_balance"),
    ("/sessions/security/", "users"),
    ("/settings/", "settings"),
    ("/ledger/fiscal-years/", "fiscal_years"),
    # batch 5-B
    ("/treasury/cheques/", "cheque_list"),
    ("/treasury/cheques/new/?kind=received", "cheque_form"),
    ("/treasury/multi/?direction=in", "multi_pay"),
    ("/treasury/cash-counts/", "cash_counts"),
    ("/treasury/petty-cash/", "petty_cash"),
)

CONTRAST_JS = r"""
(() => {
  const parse = c => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null; const p = m[1].split(',').map(Number); return {r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1}; };
  const lum = c => { const f = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); }; return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b); };
  const bgOf = el => { for (let e = el; e; e = e.parentElement) { const c = parse(getComputedStyle(e).backgroundColor); if (c && c.a > 0.5) return c; } return {r: 255, g: 255, b: 255}; };
  const bad = [];
  for (const el of document.querySelectorAll('main *')) {
    if (![...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())) continue;
    const st = getComputedStyle(el); const r = el.getBoundingClientRect();
    if (st.visibility === 'hidden' || st.display === 'none' || !r.width || !r.height || el.closest('[aria-hidden=true]')) continue;
    if (el.closest('button[disabled]')) continue;
    const fg = parse(st.color); if (!fg) continue;
    const l1 = lum(fg), l2 = lum(bgOf(el)); const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    const size = parseFloat(st.fontSize), large = size >= 24 || (size >= 18.6 && parseInt(st.fontWeight) >= 700);
    if (ratio < (large ? 3 : 4.5)) bad.push(el.textContent.trim().slice(0, 24) + ' ' + ratio.toFixed(2));
  }
  return bad;
})()"""



def shots_5c(b: "Browser", base: str, shot) -> None:
    for width, height, suffix in ((390, 844, "390"), (1280, 1000, "1280")):
        b.viewport(width, height, remember=True)
        for path, name in LIST_PAGES_5C:
            print(f"== {suffix} {path}")
            b.goto(base + path)
            b.wait_true("window.Alpine && document.querySelector('main')", f"{path} ready")
            if "/login" in (b.js("location.pathname") or ""):
                raise CheckFailed("redirected to login")
            overflow = b.js("document.documentElement.scrollWidth - window.innerWidth")
            if overflow and overflow > 1:
                raise CheckFailed(f"{path} at {suffix}px scrolls sideways by {overflow}px")
            small = b.js(
                "[...document.querySelectorAll('main a, main button')].filter(e => { const r = e.getBoundingClientRect();"
                " return r.width && r.height && getComputedStyle(e).display !== 'inline' && r.height < 36; }).length"
            )
            low = b.js(CONTRAST_JS) or []
            print(f"OK  {path}: no sideways scroll, small tap targets: {small}, low contrast: {len(low)}")
            for sample in low[:3]:
                print(f"NOTE low contrast: {sample}")
            shot(f"{name}_{suffix}.png", full_page=False)

    b.viewport(390, 844, remember=True)
    for list_path, pattern, name in (
        ("/commerce/invoices/?type=sales", r"^/commerce/invoices/\d+/$", "invoice_detail"),
        ("/treasury/transactions/", r"^/treasury/transactions/\d+/$", "tx_detail"),
        ("/ledger/entries/", r"^/ledger/entries/\d+/$", "entry_detail"),
    ):
        b.goto(base + list_path)
        b.wait_true("window.Alpine && document.querySelector('main')", f"{list_path} ready")
        href = b.js(f"(() => {{ const a = [...document.querySelectorAll('main a')].find(x => new RegExp({json.dumps(pattern)}).test(x.getAttribute('href') || '')); return a ? a.getAttribute('href') : null; }})()")
        if not href:
            print(f"NOTE no document in {list_path}; {name} skipped")
            continue
        b.goto(base + href)
        b.wait_true("window.Alpine && document.querySelector('main h1')", f"{name} ready")
        overflow = b.js("document.documentElement.scrollWidth - window.innerWidth")
        if overflow and overflow > 1:
            raise CheckFailed(f"{name} scrolls sideways by {overflow}px")
        print(f"OK  {name}: {href}")
        shot(f"{name}_390.png", full_page=True)
        if name == "invoice_detail":
            b.goto(base + href + "print/")
            b.wait_true("document.body.innerText.includes('صورتحساب داخلی')", "print page ready")
            print("OK  invoice print")
            shot("invoice_print_390.png", full_page=True)


def shots_5b(b: "Browser", base: str, shot) -> None:
    form_url = base + "/commerce/invoices/new/?type=sales"
    for width, height, suffix in ((390, 844, "390"), (1280, 1000, "1280")):
        print(f"== {suffix} sales invoice form (empty)")
        b.viewport(width, height, remember=True)
        b.goto(form_url)
        for line in check_common(b, base):
            print(line)
        b.wait_true("document.querySelectorAll('input[name=line_item]').length === 1", "one item row rendered by Alpine")
        color = b.js(
            "(() => { const h = [...document.querySelectorAll('form h1')].find(e => e.textContent.includes('فاکتور فروش جدید'));"
            " const box = h && h.closest('[style*=background-color]'); return box ? getComputedStyle(box).backgroundColor : null; })()"
        )
        if color != SALES_DARK:
            raise CheckFailed(f"invoice header colour is {color}, expected {SALES_DARK}")
        print(f"OK  header colour {color}")
        if not b.js("[...document.querySelectorAll('button')].some(x => x.textContent.includes('ادامه و بازبینی'))"):
            raise CheckFailed("«ادامه و بازبینی» button missing")
        if b.js("document.body.innerText.includes('ثبت قطعی مستقیم')"):
            raise CheckFailed("direct post button still present")
        print("OK  action bar: ذخیره به‌عنوان پیش‌فاکتور / ادامه و بازبینی")
        shot(f"invoice_form_empty_{suffix}.png", full_page=suffix == "390")

    print("== 390 cash sale mode")
    b.viewport(390, 844, remember=True)
    b.goto(form_url + "&mode=cash")
    b.wait_true("window.Alpine && document.querySelectorAll('input[name=line_item]').length === 1", "form ready")
    b.wait_true(visible("select[aria-label=صندوق]"), "cash box select visible in cash mode")
    if b.js(visible("button[value=draft]")):
        raise CheckFailed("draft button must be hidden for cash sale")
    print("OK  cash mode: cash box select shown, draft hidden")
    shot("invoice_form_cash_390.png", full_page=False)

    print("== 390 receipt form and review")
    b.viewport(390, 844, remember=True)
    b.goto(base + "/treasury/transactions/new/?tx_type=receipt")
    b.wait_true("window.Alpine && document.querySelector('input[name=party_id]')", "receipt form ready")
    if b.js(_pick_first_js("input[role=combobox]")) != "ok":
        raise CheckFailed("customer picker on receipt form returned no result")
    ok = b.js(
        """(() => {
          const fire = (el, v) => { el.value = v; el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); };
          const fa = document.querySelector('select[name=financial_account_id]');
          const opt = [...fa.options].find(o => o.value);
          if (!opt) return 'no account';
          fire(fa, opt.value); fire(document.querySelector('input[name=amount]'), '۲۵۰٬۰۰۰');
          return 'ok';
        })()"""
    )
    if ok != "ok":
        raise CheckFailed(f"receipt form: {ok}")
    time.sleep(0.3)
    shot("receipt_form_390.png", full_page=True)
    b.events.clear()
    b.js("document.querySelector('button[value=review]').click()")
    b.wait_event("Page.loadEventFired", timeout=40)
    b.wait_true("document.body.innerText.includes('بازبینی دریافت از مشتری')", "receipt review shown")
    if "۲۵۰٬۰۰۰" not in b.js("document.body.innerText"):
        raise CheckFailed("receipt review lacks the amount")
    print("OK  receipt form -> review (۲۵۰٬۰۰۰ تومان)")
    shot("receipt_review_390.png", full_page=True)

    print("== 390 party adjustment form and review")
    b.viewport(390, 844, remember=True)
    b.goto(base + "/treasury/party-adjustments/new/")
    b.wait_true("window.Alpine && document.querySelector('input[name=party_id]')", "adjustment form ready")
    if b.js(_pick_first_js("input[role=combobox]")) != "ok":
        raise CheckFailed("party picker on adjustment form returned no result")
    ok = b.js(
        """(() => {
          const fire = (el, v) => { el.value = v; el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); };
          const contra = document.querySelector('select[name=contra_account_code]');
          const opt = [...contra.options].find(o => o.value.startsWith('61')) || [...contra.options].find(o => o.value);
          if (!opt) return 'no contra account';
          fire(contra, opt.value); fire(document.querySelector('input[name=amount]'), '۱۰۰٬۰۰۰');
          return 'ok';
        })()"""
    )
    if ok != "ok":
        raise CheckFailed(f"adjustment form: {ok}")
    time.sleep(0.3)
    shot("party_adjustment_form_390.png", full_page=True)
    b.events.clear()
    b.js("document.querySelector('button[value=review]').click()")
    b.wait_event("Page.loadEventFired", timeout=40)
    b.wait_true("document.body.innerText.includes('بازبینی اصلاح حساب')", "adjustment review shown")
    print("OK  party adjustment form -> review")
    shot("party_adjustment_review_390.png", full_page=True)

    for path, ready, name in (
        ("/inventory/counts/", "document.querySelector('input[name=counted_qty]') || document.body.innerText.includes('انبارگردانی')", "stock_count_form_390.png"),
        ("/ledger/entries/new/", "document.querySelectorAll('select[name=line_account]').length === 2", "manual_journal_form_390.png"),
        ("/treasury/opening/", "document.querySelector('select[name=line_kind]') || document.body.innerText.includes('ثبت شده است')", "opening_form_390.png"),
    ):
        print(f"== 390 {path}")
        b.viewport(390, 844, remember=True)
        b.goto(base + path)
        b.wait_true("window.Alpine && (" + ready + ")", f"{path} ready")
        print(f"OK  {path}")
        shot(name, full_page=False)

    print("== 390 return form")
    b.viewport(390, 844, remember=True)
    b.goto(base + "/commerce/invoices/?type=sales&pick=return")
    href = b.js("(() => { const a = [...document.querySelectorAll('a')].find(x => /\\/invoices\\/\\d+\\/return\\//.test(x.getAttribute('href') || '')); return a ? a.getAttribute('href') : null; })()")
    if href:
        b.goto(base + href)
        b.wait_true("window.Alpine && document.querySelector('input[name=return_qty]')", "return form ready")
        print("OK  return form (from «برگشت از فروش» picker)")
        shot("return_form_390.png", full_page=True)
    else:
        print("NOTE no posted sales invoice in demo data; return form screenshot skipped")

    print("== 390 date picker and item search open")
    b.viewport(390, 844, remember=True)
    b.goto(form_url)
    b.wait_true("window.Alpine && document.querySelectorAll('input[name=line_item]').length === 1", "form ready")
    b.js("document.querySelector('button[aria-label=\\'باز کردن تقویم\\']').click()")
    b.wait_true(visible("[role=dialog][aria-label=تقویم]"), "calendar open")
    title = b.js("document.querySelector('[role=dialog][aria-label=تقویم]').innerText")
    if "آذر" not in title and "دی" not in title and "آبان" not in title:
        print(f"NOTE calendar title: {title[:40]!r}")
    print("OK  Jalali calendar opens")
    shot("date_picker_390.png", full_page=False)
    b.js("document.querySelector('button[aria-label=\\'باز کردن تقویم\\']').click()")
    b.js("(() => { const i = document.querySelector(\"input[role=combobox][placeholder*='کالا']\"); i.focus(); i.dispatchEvent(new Event('focus')); })()")
    b.wait_true(visible("input[name=line_item] ~ [role=listbox]") + " || " + visible("[role=listbox]"), "item search list open")
    print("OK  item search list opens")
    time.sleep(0.3)
    shot("item_picker_390.png", full_page=False)

    print("== 390 sales invoice form (filled, two rows)")
    b.viewport(390, 844, remember=True)
    b.goto(form_url)
    b.wait_true("window.Alpine && document.querySelectorAll('input[name=line_item]').length === 1", "form ready")
    if b.js(_pick_first_js("input[role=combobox][placeholder*='شخص']")) != "ok":
        raise CheckFailed("customer picker returned no result")
    b.wait_true("document.querySelector('input[name=party_id]').value", "customer chosen")
    print("OK  customer picker")
    b.js("[...document.querySelectorAll('button')].find(x => x.textContent.includes('افزودن کالا یا خدمت')).click()")
    b.wait_true("document.querySelectorAll('input[name=line_item]').length === 2", "second row added")
    for row in (0, 1):
        if b.js(_pick_first_js("input[role=combobox][placeholder*='کالا']", row)) != "ok":
            raise CheckFailed(f"item picker returned no result in row {row + 1}")
    b.wait_true("[...document.querySelectorAll('input[name=line_item]')].every(i => i.value)", "items chosen")
    print("OK  item picker (two rows)")
    filled = b.js(
        """(() => {
          const fire = (el, v) => { el.value = v; el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); };
          const qty = [...document.querySelectorAll('input[name=line_qty]')];
          const price = [...document.querySelectorAll('input[name=line_price]')];
          fire(qty[0], '۱۰'); fire(price[0], '۲۸۵٬۰۰۰'); fire(qty[1], '۲'); fire(price[1], '۱٬۹۸۰٬۰۰۰');
          return 'ok';
        })()"""
    )
    if filled != "ok":
        raise CheckFailed(f"could not fill rows: {filled}")
    b.wait_true("document.body.innerText.includes('۶٬۸۱۰٬۰۰۰')", "live server total ۶٬۸۱۰٬۰۰۰ on the form", timeout=10)
    b.wait_true("document.body.innerText.includes('۲٬۸۵۰٬۰۰۰')", "live row amount ۲٬۸۵۰٬۰۰۰ on the form", timeout=10)
    if not b.js("document.body.innerText.includes('مانده:')"):
        raise CheckFailed("party balance not shown next to the customer")
    print("OK  live preview: row amount, total ۶٬۸۱۰٬۰۰۰ and party balance shown")
    time.sleep(0.3)
    shot("invoice_form_filled_390.png", full_page=True)

    print("== 390 review page")
    b.events.clear()
    b.js("[...document.querySelectorAll('button')].find(x => x.textContent.includes('ادامه و بازبینی')).click()")
    b.wait_event("Page.loadEventFired", timeout=40)
    b.wait_true("document.body.innerText.includes('بازبینی فاکتور فروش')", "review page shown")
    text = b.js("document.body.innerText")
    for needed in ("مبلغ قابل پرداخت", "به حروف", "اثر این فاکتور", "ثبت قطعی", "بازگشت و ویرایش"):
        if needed not in text:
            raise CheckFailed(f"review page lacks {needed!r}")
    if "۶٬۸۱۰٬۰۰۰" not in text:
        raise CheckFailed("review total ۶٬۸۱۰٬۰۰۰ not shown")
    print("OK  review: total ۶٬۸۱۰٬۰۰۰ تومان, words, effects, buttons")
    shot("invoice_review_390.png", full_page=True)


# --------------------------------------------------------------------------- session
def django_session_cookie(username: str) -> tuple[str, str, str]:
    """Create a logged-in session for username (no password) and return (cookie_name, key, session_key)."""
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.postgres")
    import django

    django.setup()
    from django.conf import settings
    from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
    from django.contrib.sessions.backends.db import SessionStore

    from apps.core.context_processors import ACTIVE_BUSINESS_SESSION_KEY
    from apps.core.models import BusinessMembership, User

    user = User.objects.get(username=username, is_active=True)
    membership = (
        BusinessMembership.objects.filter(user=user, is_active=True).select_related("business").order_by("id").first()
    )
    if membership is None:
        raise CheckFailed(f"user {username} has no active business membership")
    store = SessionStore()
    store[SESSION_KEY] = str(user.pk)
    store[BACKEND_SESSION_KEY] = settings.AUTHENTICATION_BACKENDS[0]
    store[HASH_SESSION_KEY] = user.get_session_auth_hash()
    store[ACTIVE_BUSINESS_SESSION_KEY] = membership.business_id
    store.set_expiry(1800)
    store.save()
    return settings.SESSION_COOKIE_NAME, store.session_key, store.session_key


def delete_session(session_key: str | None) -> None:
    if not session_key:
        return
    try:
        from django.contrib.sessions.backends.db import SessionStore

        SessionStore(session_key=session_key).delete()
    except Exception:  # noqa: BLE001
        pass


def find_chrome(explicit: str | None) -> str:
    for candidate in [explicit, "chromium", "chromium-browser", "google-chrome", "google-chrome-stable"]:
        if candidate and shutil.which(candidate):
            return shutil.which(candidate)
    raise CheckFailed("no Chromium/Chrome binary found (use --chrome)")


# --------------------------------------------------------------------------- main
def run(args: argparse.Namespace) -> int:
    base = args.base_url.rstrip("/")
    out = Path(args.out or (ROOT / "docs" / "screenshots" / f"phase{args.set}"))
    out.mkdir(parents=True, exist_ok=True)
    session_key = None
    if args.cookie:
        cookie_name, cookie_value = args.cookie.split("=", 1)
    else:
        cookie_name, cookie_value, session_key = django_session_cookie(args.user)

    b = Browser(find_chrome(args.chrome))
    written: list[tuple[str, int, str]] = []
    try:
        b.open_page()
        b.send("Network.setCookie", {"name": cookie_name, "value": cookie_value, "url": base + "/"})

        def shot(name: str, *, full_page: bool) -> bytes:
            raw = b.screenshot(out / name, full_page=full_page)
            digest = hashlib.sha256(raw).hexdigest()[:12]
            written.append((name, len(raw), digest))
            print(f"SAVED {name} ({len(raw)} bytes, sha {digest})")
            return raw

        if args.set == "5b":
            shots_5b(b, base, shot)
        elif args.set == "5c":
            shots_5c(b, base, shot)
        else:
            dashboard = base + "/"

            # ---------------- 390: dashboard
            print("== 390 dashboard")
            b.viewport(*MOBILE, remember=True)
            b.goto(dashboard)
            if "/login" in (b.js("location.pathname") or ""):
                raise CheckFailed("redirected to login: session cookie not accepted")
            for line in check_common(b, base):
                print(line)
            color = mobile_header_color(b)
            if color != BRAND_900:
                raise CheckFailed(f"mobile header background is {color}, expected {BRAND_900}")
            print(f"OK  header background {color}")
            nav = 'nav[aria-label="منوی اصلی"]'
            b.wait_true(visible(nav), "bottom nav visible at 390")
            fixed = b.js(
                f"(() => {{ const n = document.querySelector({json.dumps(nav)}); const r = n.getBoundingClientRect();"
                " return getComputedStyle(n).position === 'fixed' && Math.abs(r.bottom - innerHeight) < 1; })()"
            )
            if not fixed:
                raise CheckFailed("bottom nav is not fixed to the bottom of the window")
            print("OK  bottom nav fixed at bottom of window")
            if b.js(visible("aside")):
                raise CheckFailed("desktop sidebar is visible at 390")
            print("OK  sidebar hidden at 390")
            shot("dashboard_390.png", full_page=True)

            # ---------------- 390: sales sheet
            print("== 390 sales sheet")
            b.viewport(*MOBILE, remember=True)
            b.goto(dashboard)
            b.wait_true("window.Alpine", "Alpine ready")
            if not b.js(click_by_text(nav + " button", "فروش")):
                raise CheckFailed("'فروش' button not found in bottom nav")
            b.wait_true(visible("[role=dialog]"), "sales dialog visible")
            text = b.js("document.querySelector('[role=dialog]').innerText")
            for needed in ("فاکتور فروش", "گزارش فروش"):
                if needed not in text:
                    raise CheckFailed(f"sales dialog lacks {needed!r}")
            print("OK  sales dialog shows فاکتور فروش and گزارش فروش")
            time.sleep(0.4)
            sales_raw = shot("sales_sheet_390.png", full_page=False)

            # ---------------- 390: quick (+) sheet
            print("== 390 quick sheet")
            b.goto(dashboard)
            b.wait_true("window.Alpine", "Alpine ready")
            plus_selector = json.dumps(nav + ' button[aria-label="ثبت سند جدید"]')
            clicked = b.js(
                f"(() => {{ const el = document.querySelector({plus_selector});"
                " if (!el) return false; el.click(); return true; })()"
            )
            if not clicked:
                raise CheckFailed("'+' button not found (user may lack posting permissions)")
            b.wait_true(visible("[role=dialog]"), "quick dialog visible")
            label = b.js("document.querySelector('[role=dialog]').getAttribute('aria-label')")
            if label != "ثبت سند جدید":
                raise CheckFailed(f"quick dialog label is {label!r}")
            print("OK  quick dialog 'ثبت سند جدید' visible")
            time.sleep(0.4)
            quick_raw = shot("quick_sheet_390.png", full_page=False)
            if quick_raw == sales_raw:
                raise CheckFailed("sales and quick sheet screenshots are identical")

            # ---------------- 1280: dashboard
            print("== 1280 dashboard")
            b.viewport(*DESKTOP, remember=True)
            b.goto(dashboard)
            for line in check_common(b, base):
                print(line)
            b.wait_true(visible("aside"), "sidebar visible at 1280")
            if b.js(visible(nav)):
                raise CheckFailed("bottom nav visible at 1280")
            print("OK  aside visible, bottom nav hidden at 1280")
            shot("dashboard_1280.png", full_page=True)

            # ---------------- 1280: sidebar on a sales page (section open by default)
            print("== 1280 sidebar (sales page)")
            b.goto(base + "/commerce/invoices/?type=sales")
            b.wait_true("window.Alpine", "Alpine ready")
            b.wait_true(visible("aside"), "sidebar visible")
            open_items = b.js(
                f"[...document.querySelectorAll('aside a')].filter(a => {VISIBLE_JS}(a)).map(a => a.textContent.trim())"
            )
            if "فاکتور فروش" not in open_items:
                raise CheckFailed(f"sales section not open in sidebar on a sales page: {open_items}")
            print("OK  sales section open in sidebar")
            time.sleep(0.3)
            shot("sidebar_1280.png", full_page=False)

            # ---------------- 1280: reports section opened by click
            print("== 1280 sidebar reports open")
            b.goto(dashboard)
            b.wait_true("window.Alpine", "Alpine ready")
            if not b.js(click_by_text("aside button", "گزارش‌ها")):
                raise CheckFailed("'گزارش‌ها' button not found in sidebar")
            b.wait_true(
                f"[...document.querySelectorAll('aside a')].some(a => a.textContent.trim() === 'سود و زیان' && {VISIBLE_JS}(a))",
                "reports items visible in sidebar",
            )
            print("OK  reports section open in sidebar")
            time.sleep(0.3)
            shot("sidebar_reports_open_1280.png", full_page=False)
    except CheckFailed as exc:
        print(f"FAIL {exc}")
        return 1
    finally:
        b.close()
        delete_session(session_key)

    print("== summary")
    for name, size, digest in written:
        print(f"{name}: {size} bytes, sha {digest}")
    print("ALL CHECKS OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://127.0.0.1", help="address behind nginx (default http://127.0.0.1)")
    parser.add_argument("--user", default="hesabb_demo_manager", help="user to log in as (no password needed)")
    parser.add_argument("--cookie", help="name=value session cookie instead of creating one via Django")
    parser.add_argument("--chrome", help="path to Chromium/Chrome")
    parser.add_argument("--set", choices=("5a", "5b", "5c"), default="5a", help="which screenshot set to take")
    parser.add_argument("--out", default=None, help="output directory (default docs/screenshots/phase<set>)")
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
