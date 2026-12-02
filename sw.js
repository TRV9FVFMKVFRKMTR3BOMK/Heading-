// Heading service worker: keeps the app, saved road data and viewed map tiles available with weak signal.
const APP = 'heading-app-v1', TILES = 'heading-tiles-v1', MAX_TILES = 4000;

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

async function cacheFirst(name, request, trim) {
  const cache = await caches.open(name);
  const hit = await cache.match(request);
  if (hit) return hit;
  const res = await fetch(request);
  if (res && res.ok) {
    cache.put(request, res.clone());
    if (trim && Math.random() < 0.02) {
      const keys = await cache.keys();
      for (let i = 0; i < keys.length - trim; i++) await cache.delete(keys[i]);
    }
  }
  return res;
}

async function networkFirst(name, request) {
  const cache = await caches.open(name);
  try {
    const res = await Promise.race([fetch(request), new Promise((_, rej) => setTimeout(rej, 4000))]);
    if (res && res.ok) cache.put(request, res.clone());
    return res;
  } catch (e) {
    const hit = await cache.match(request, { ignoreSearch: true });
    return hit || fetch(request);
  }
}

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.hostname === 'tile.openstreetmap.org') {
    // Re-request with CORS so the cached copy is a normal (small) response, not an opaque one.
    e.respondWith(cacheFirst(TILES, new Request(req.url, { mode: 'cors', credentials: 'omit' }), MAX_TILES));
  } else if (url.hostname === 'cdnjs.cloudflare.com') {
    e.respondWith(cacheFirst(APP, req));
  } else if (url.origin === self.location.origin) {
    if (url.pathname.indexOf('/data/c/') >= 0) e.respondWith(cacheFirst(APP, req));
    else e.respondWith(networkFirst(APP, req));
  }
});
