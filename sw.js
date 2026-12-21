// Heading service worker: keeps the app, saved road data and viewed map tiles available with weak signal.
const APP = 'heading-app-v1', TILES = 'heading-tiles-v1', MAX_TILES = 4000, OFF = 'heading-offline-v1';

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

// OpenFreeMap vector tiles are stored under a version-free key, so a saved Melbourne keeps working when the
// map server publishes a new tile version. Saved tiles are never trimmed.
const OFM = /^\/planet\/[^/]+\/(\d+\/\d+\/\d+)\.pbf$/;
async function ofmTile(req, key) {
  const cache = await caches.open(OFF), k = new Request(key);
  const hit = await cache.match(k);
  if (hit) return hit;
  const res = await fetch(req);
  if (res && res.ok) cache.put(k, res.clone());
  return res;
}
async function offFirst(req, ignoreSearch) {
  const cache = await caches.open(OFF);
  const hit = await cache.match(req, { ignoreSearch: !!ignoreSearch });
  if (hit) return hit;
  const res = await fetch(req);
  if (res && res.ok) cache.put(req, res.clone());
  return res;
}

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.pathname.endsWith('.pmtiles')) return;   // the map file is read in small pieces straight from your site
  if (url.hostname === 'tile.openstreetmap.org') {
    // Re-request with CORS so the cached copy is a normal (small) response, not an opaque one.
    e.respondWith(cacheFirst(TILES, new Request(req.url, { mode: 'cors', credentials: 'omit' }), MAX_TILES));
  } else if (url.hostname === 'tiles.openfreemap.org') {
    const m = OFM.exec(url.pathname);
    if (m) e.respondWith(ofmTile(req, 'https://tiles.openfreemap.org/tile/' + m[1]));
    else if (url.pathname.indexOf('/fonts/') === 0 || url.pathname.indexOf('/sprites/') === 0) e.respondWith(offFirst(req));
    else e.respondWith(networkFirst(OFF, req));   // style and tile index: fresh when online, saved copy when not
  } else if (url.hostname === 'cdn.jsdelivr.net') {
    e.respondWith(offFirst(req));
  } else if (url.origin === self.location.origin) {
    if (url.pathname.indexOf('/data/c/') >= 0) e.respondWith(cacheFirst(APP, req));
    else e.respondWith(networkFirst(APP, req));
  }
});
