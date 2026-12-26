// Heading service worker: keeps the app, saved road data and viewed map tiles available with weak signal.
const APP = 'heading-app-v1', TILES = 'heading-tiles-v1', MAX_TILES = 4000, OFF = 'heading-offline-v1';

self.addEventListener('install', () => self.skipWaiting());
// The app page is kept under one key of its own, however it was opened.
const PAGE = new URL('index.html', self.registration.scope).href, SHELL = PAGE + '?shell';

// On update: keep a current copy of the app page, then clear out the copies older versions left behind.
self.addEventListener('activate', e => e.waitUntil((async () => {
  try {
    const cache = await caches.open(APP);
    if (!(await cache.match(SHELL))) await fetchPage(cache);
    for (const r of await cache.keys()) {
      const u = new URL(r.url);
      if (r.url !== SHELL && (u.href.split('?')[0] === PAGE || u.href.split('?')[0] === self.registration.scope)) await cache.delete(r);
    }
  } catch (x) {}
  await self.clients.claim();
})()));

// 1.26: saving something on a phone that's full. Old map pictures go first, then the oldest map pieces outside Melbourne, and
// it's tried once more, so road names and the app itself always win over a map you once looked at.
let roomAt = 0, room = null;
function makeRoom() {   // one clear-out at a time: anything else waiting to be saved waits for the same one
  if (!room || Date.now() - roomAt > 30000) { roomAt = Date.now(); room = clearOut(); }
  return room;
}
async function clearOut() {
  await caches.delete(TILES);
  const cache = await caches.open('heading-map-v1');
  const far = (await cache.keys()).filter(k => {
    const m = /(\d+)\/(\d+)\/(\d+)\.pbf$/.exec(k.url);
    if (!m || +m[1] < 10) return false;
    // 1.28: only pieces wholly outside Melbourne. It went by the middle of each piece, so the edges of a saved map could go
    const n = 2 ** m[1], lon = x => x / n * 360 - 180, lat = y => Math.atan(Math.sinh(Math.PI * (1 - 2 * y / n))) * 180 / Math.PI;
    return lon(+m[2] + 1) < 144.4 || lon(+m[2]) > 145.7 || lat(+m[3]) < -38.35 || lat(+m[3] + 1) > -37.35;
  });
  for (const k of far.slice(0, 1000)) await cache.delete(k);
}
async function keep(cache, req, res) {   // give it a copy nobody has read yet
  const again = res.clone();
  try { await cache.put(req, res); return true; }
  catch (x) {
    if (!x || x.name !== 'QuotaExceededError') return false;   // a download that broke off isn't a full phone
    try { await makeRoom(); await cache.put(req, again); return true; } catch (y) { return false; }
  }
}

const wait = ms => new Promise(ok => setTimeout(() => ok(null), ms));

async function fetchPage(cache) {
  const res = await fetch(new Request(PAGE, { cache: 'no-cache' }));
  if (!res.ok) throw new Error('page ' + res.status);
  await keep(cache, SHELL, res.clone());   // 1.28: makes room on a full phone, and a page that couldn't be kept still opens
  return res;
}

// Opening the app: the saved copy straight away, with a fresh one fetched behind it for next time.
async function openPage(e) {
  const cache = await caches.open(APP), hit = await cache.match(SHELL);
  if (hit) { e.waitUntil(fetchPage(cache).catch(() => {})); return hit; }
  try { return await fetchPage(cache); }
  catch (x) { return (await cache.match(e.request, { ignoreSearch: true })) || (await cache.match(PAGE, { ignoreSearch: true })) || Response.error(); }
}

// The app's own files (map engine, fonts, icons, list of road squares): same idea.
async function savedFirst(e) {
  const cache = await caches.open(APP), hit = await cache.match(e.request);
  const net = fetch(e.request).then(res => { if (res && res.ok) { const p = keep(cache, e.request, res.clone()); try { e.waitUntil(p); } catch (x) {} } return res; });
  if (hit) { e.waitUntil(net.catch(() => {})); return hit; }
  return net;
}

// 1.28: the list of road squares says which month's data is current. Fresh when it answers within 1.5 seconds: the saved list used to come
// first, so the first drive after a monthly build ran on last month's roads.
async function listFirst(e) {
  const cache = await caches.open(APP), key = e.request.url.split('?')[0], hit = await cache.match(key);
  const net = fetch(e.request).then(res => { if (res && res.ok) { const p = keep(cache, key, res.clone()); try { e.waitUntil(p); } catch (x) {} } return res; });
  if (!hit) return net;
  e.waitUntil(net.catch(() => {}));
  const res = await Promise.race([net.catch(() => null), wait(1500)]);
  return res && res.ok ? res : hit;
}

// Road data: one copy of each square. A new monthly version replaces the old one once it has downloaded;
// with weak or no signal, the older copy is used instead of waiting.
async function roadCell(e) {
  const req = e.request, cache = await caches.open(APP);
  const hit = await cache.match(req);
  if (hit) return hit;
  const old = await cache.match(req, { ignoreSearch: true });
  const net = (async () => {
    const res = await fetch(req);
    if (res && res.ok) {
      const copy = res.clone();
      try {   // the new copy goes in first: if the phone is full, the old one is still there
        if (await keep(cache, req, copy)) for (const k of await cache.keys(req, { ignoreSearch: true })) if (k.url !== req.url) await cache.delete(k);
      } catch (x) {}
    }
    return res;
  })().catch(() => null);
  if (!old) return (await net) || Response.error();
  e.waitUntil(net);
  const res = await Promise.race([net, wait(2500)]);
  return res && res.ok ? res : old;
}

async function cacheFirst(name, request, trim) {
  const cache = await caches.open(name);
  const hit = await cache.match(request);
  if (hit) return hit;
  const res = await fetch(request);
  if (res && res.ok) {
    cache.put(request, res.clone()).catch(() => {});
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
    if (res && res.ok) keep(cache, request, res.clone());
    else { const old = await cache.match(request); if (old) return old; }   // server hiccup: use the saved copy
    return res;
  } catch (e) {
    const hit = await cache.match(request, { ignoreSearch: true });
    return hit || fetch(request);
  }
}

// OpenFreeMap map pieces. The app itself keeps the ones you look at (and limits how many), so since 1.26 they're no longer kept
// a second time here. Copies left from before are only used when there's no signal, or it's too weak to answer in 2.5 seconds.
const OFM = /^\/planet\/[^/]+\/(\d+\/\d+\/\d+)\.pbf$/;
async function ofmTile(req, key) {
  const cache = await caches.open(OFF), old = await cache.match(new Request(key)), net = fetch(req);
  if (!old) return net;
  const res = await Promise.race([net.catch(() => null), wait(2500)]);
  return res && res.ok ? res : old;
}
async function offFirst(req, ignoreSearch) {
  const cache = await caches.open(OFF);
  const hit = await cache.match(req, { ignoreSearch: !!ignoreSearch });
  if (hit) return hit;
  const res = await fetch(req);
  if (res && res.ok) keep(cache, req, res.clone());
  return res;
}

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.pathname.endsWith('.pmtiles')) return;   // the map file is read in small pieces straight from your site
  if (url.pathname.endsWith('.mp4')) return;   // 1.30: the trailer streams straight from your site (Safari plays video by asking for pieces), and isn't kept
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
    if (url.searchParams.has('cb')) return;   // the update check: always live, never stored
    if (req.mode === 'navigate' && (PAGE === url.origin + url.pathname || self.registration.scope === url.origin + url.pathname)) e.respondWith(openPage(e));
    else if (url.pathname.indexOf('/data/c/') >= 0 || /\/data\/(cams|wide|places|shapes)\.json$/.test(url.pathname)) e.respondWith(roadCell(e));
    else if (/\/data\/meta\.json$/.test(url.pathname)) e.respondWith(listFirst(e));
    else e.respondWith(savedFirst(e));
  }
});
