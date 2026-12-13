/* Hesabb shell component (moved out of templates/base.html for the strict
   nonce CSP — no inline scripts). Loaded with defer BEFORE lib/alpine.min.js:
   deferred scripts run in document order and Alpine starts as soon as its
   own script executes, so this file must define window.hesabbShell and
   register the alpine:init listener first — after Alpine, x-data="hesabbShell()"
   fails with "Undefined variable: hesabbShell" (probe 7, 2026-12-08).
   The service-worker URL comes from data-sw-url on <body> (was {% static %}). */
(function () {
  'use strict';

  window.hesabbShell = function () {
    const iconPaths = {
      receipt: 'M6 3h12v18l-3-2-3 2-3-2-3 2V3zM9 8h6M9 12h6',
      cart: 'M3 4h2l2.4 11h10.2L20 8H6.2M9 20h.01M17 20h.01',
      swap: 'M7 7h12l-3-3M17 17H5l3 3',
      bank: 'M3 10l9-6 9 6M5 10v8M9 10v8M15 10v8M19 10v8M3 20h18',
      box: 'M3 7l9-4 9 4-9 4-9-4zM3 7v10l9 4 9-4V7M12 11v10',
      users: 'M8 11a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM2 20c0-3 3-5 6-5s6 2 6 5M16 5a3 3 0 0 1 0 6M18 15c2 .5 4 2 4 5',
      chart: 'M4 20V10M10 20V4M16 20v-7M22 20H2',
      book: 'M5 4h11a3 3 0 0 1 3 3v13H8a3 3 0 0 1-3-3V4zM5 17a3 3 0 0 1 3-3h11',
      gear: 'M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9L7 7M17 17l2.1 2.1M4.9 19.1L7 17M17 7l2.1-2.1',
      doc: 'M6 3h9l5 5v13H6zM14 3v6h6',
      cash: 'M3 6h18v12H3zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z',
      ret: 'M9 14l-5-5 5-5M4 9h11a5 5 0 0 1 0 10h-3',
      list: 'M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01',
      inArrow: 'M12 4v12M6 10l6 6 6-6M4 20h16',
      outArrow: 'M12 16V4M6 10l6-6 6 6M4 20h16',
      clock: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7v5l3 2',
      calc: 'M6 3h12v18H6zM9 7h6M9 12h.01M12 12h.01M15 12h.01M9 16h.01M12 16h.01M15 16h.01',
      lock: 'M6 11h12v10H6zM9 11V7a3 3 0 0 1 6 0v4',
      upload: 'M12 16V4M7 9l5-5 5 5M4 20h16',
      shield: 'M12 3l8 3v6c0 5-4 8-8 9-4-1-8-4-8-9V6z',
      check: 'M4 12l5 5L20 6',
      plus: 'M12 5v14M5 12h14',
      wallet: 'M3 7h16a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7zM3 7l12-4v4M16 13h.01',
      factory: 'M3 21V10l6 4V10l6 4V5h6v16H3zM7 17h2M13 17h2',
      clipboard: 'M9 4h6v3H9zM7 5H5v16h14V5h-2M9 12l2 2 4-4',
      sparkle: 'M12 3l2 5 5 2-5 2-2 5-2-5-5-2 5-2 2-5zM19 15l.8 2 2 .8-2 .8-.8 2-.8-2-2-.8 2-.8.8-2z'
    };
    const sectionsEl = document.getElementById('hesabb-nav-sections');
    const quickEl = document.getElementById('hesabb-quick-sheet');
    const sectionsParsed = sectionsEl ? JSON.parse(sectionsEl.textContent) : [];
    const quickParsed = quickEl ? JSON.parse(quickEl.textContent) : [];
    const sections = Array.isArray(sectionsParsed) ? sectionsParsed : [];
    const quickItems = Array.isArray(quickParsed) ? quickParsed : [];
    // Was {% if quick_sheet_actions %} in the template: the quick sheet
    // exists exactly when the action list is non-empty.
    const quickSheet = quickItems.length ? { id: 'quick', label: 'ثبت سند جدید', color: '#4F46E5', tint: '#E0E7FF', icon: 'plus', items: quickItems } : null;

    return {
      sheetOpen: false,
      currentSheet: null,
      lastFocus: null,
      iconPath(name) { return iconPaths[name] || iconPaths.doc; },
      openSheet(id) {
        this.lastFocus = document.activeElement;
        if (id === 'quick') {
          this.currentSheet = quickSheet;
        } else {
          this.currentSheet = sections.find(s => s.id === id) || null;
        }
        if (this.currentSheet) {
          this.sheetOpen = true;
          this.$nextTick(() => { this.$refs.sheetCloseBtn?.focus(); });
        }
      },
      closeSheet() {
        this.sheetOpen = false;
        this.currentSheet = null;
        if (this.lastFocus && typeof this.lastFocus.focus === 'function') {
          this.lastFocus.focus();
        }
      },
      trapSheetTab(e) {
        const dlg = this.$refs.sheetDialog;
        if (!dlg) return;
        const focusables = dlg.querySelectorAll('a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])');
        if (!focusables.length) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      },
      // CSP: the bottom nav used a multi-statement @click with window /
      // document globals — unparseable in the CSP build, so it is a method.
      goAllSections(event, dashboardUrl) {
        if (window.location.pathname === dashboardUrl) {
          event.preventDefault();
          var el = document.getElementById('all-sections');
          if (el) el.scrollIntoView({ behavior: 'smooth' });
        }
      }
    };
  };

  // Flash messages auto-hide after 6s (was x-init="setTimeout(() => ...)"
  // in base.html — an arrow function, unparseable in the CSP build).
  // init() runs automatically for Alpine.data components (probe 6).
  function registerAlpine() {
    if (!window.Alpine) return;
    window.Alpine.data('hesabbShell', window.hesabbShell);
    window.Alpine.data('hesabbFlash', function () {
      return {
        show: true,
        init: function () {
          var self = this;
          setTimeout(function () { self.show = false; }, 6000);
        }
      };
    });
  }
  if (!window.hesabbShellRegistered) {
    window.hesabbShellRegistered = true;
    document.addEventListener('alpine:init', registerAlpine);
  }

  document.querySelectorAll('form[action$="/logout/"]').forEach((form) => {
    form.addEventListener('submit', () => {
      try { localStorage.clear(); } catch (_) {}
      try { sessionStorage.clear(); } catch (_) {}
    });
  });
  var deferredInstall = null;
  window.addEventListener('beforeinstallprompt', (event) => {
    event.preventDefault();
    deferredInstall = event;
    document.querySelectorAll('[data-hesabb-install]').forEach((btn) => { btn.hidden = false; });
  });
  document.querySelectorAll('[data-hesabb-install]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (!deferredInstall) return;
      deferredInstall.prompt();
      await deferredInstall.userChoice.catch(() => {});
      deferredInstall = null;
      btn.hidden = true;
    });
  });
  // Review 2026-12-13 (keyboard): on a desktop, form and review pages
  // (they carry the sticky action bar) start with the cursor where the work
  // is — the first field of the form, or «ثبت قطعی» on a review page —
  // instead of on the page body 20-30 Tab presses away. Pages that already
  // placed the cursor themselves (the invoice form) are left alone.
  window.addEventListener('load', () => {
    setTimeout(() => {
      if (!window.matchMedia || !window.matchMedia('(min-width: 1024px)').matches) return;
      var active = document.activeElement;
      if (active && active !== document.body && active !== document.documentElement) return;
      var main = document.getElementById('main');
      if (!main || !main.querySelector('.sticky.bottom-\\[76px\\]')) return;
      var visible = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length) && !el.disabled;
      var posts = Array.from(main.querySelectorAll('button[type="submit"][value="post"]'));
      if (posts.length) {
        var post = posts.find(visible);
        if (post) { post.focus(); return; }
        // «ثبت قطعی» waits for the warnings to be ticked: start on the first one.
        var tick = Array.from(main.querySelectorAll('form input[type="checkbox"]')).find(visible);
        if (tick) { tick.focus(); return; }
        var back = Array.from(main.querySelectorAll('button[type="submit"]')).find(visible);
        if (back) back.focus();
        return;
      }
      var field = Array.from(main.querySelectorAll('form input, form select, form textarea')).find((el) =>
        visible(el) && !el.readOnly && el.type !== 'hidden' && el.type !== 'search' &&
        el.type !== 'checkbox' && el.type !== 'radio' && el.type !== 'file' && el.getAttribute('role') !== 'search'
      );
      if (field) field.focus();
    }, 120);
  });
  if ('serviceWorker' in navigator) {
    var swUrl = (document.body && document.body.getAttribute('data-sw-url')) || '/sw.js';
    window.addEventListener('load', () => navigator.serviceWorker.register(swUrl).catch(() => {}));
  }
})();
