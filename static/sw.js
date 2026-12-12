/* Hesabb PWA (phase 18): cache static assets only.
 * Never cache financial data, authenticated pages, or any non-static
 * response. Navigations are network-only; when offline they fall back
 * to the precached static offline page, which carries no user data. */
const CACHE_NAME = 'hesabb-static-v5.0.0-alpha1-pwa18';
const STATIC_PREFIX = '/static/';
const OFFLINE_URL = '/offline/';
const PRECACHE = [
  OFFLINE_URL,
  '/static/manifest.webmanifest',
  '/static/css/app.css',
  '/static/css/print.css',
  '/static/css/responsive.css',
  '/static/js/hesabb_forms.js',
  '/static/js/hesabb_shell.js',
  '/static/lib/htmx.min.js',
  '/static/lib/alpine.min.js',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE_NAME);
    await cache.addAll(PRECACHE);
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names.filter((name) => name.startsWith('hesabb-static-') && name !== CACHE_NAME).map((name) => caches.delete(name)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (request.mode === 'navigate') {
    event.respondWith((async () => {
      try {
        return await fetch(request);
      } catch (_) {
        const cache = await caches.open(CACHE_NAME);
        const offline = await cache.match(OFFLINE_URL);
        return offline || new Response('Offline', { status: 503, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
      }
    })());
    return;
  }

  if (request.method !== 'GET' || !url.pathname.startsWith(STATIC_PREFIX)) return;
  event.respondWith((async () => {
    const cache = await caches.open(CACHE_NAME);
    const cached = await cache.match(request);
    const network = fetch(request).then(async (response) => {
      if (response.ok && response.type === 'basic') await cache.put(request, response.clone());
      return response;
    }).catch(() => cached);
    return cached || network;
  })());
});
