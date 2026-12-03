import io, json, math, os, re, shutil, sys, time, urllib.parse, urllib.request
import osmium

SRC = sys.argv[1]
OUT = sys.argv[2] if len(sys.argv) > 2 else 'data'
SIGNALS = sys.argv[3] if len(sys.argv) > 3 else None
CARRD = {'motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'unclassified', 'residential', 'living_street'}
MAJOR = {'motorway', 'trunk', 'primary', 'secondary', 'tertiary'}
ARTERIAL = {'trunk', 'primary', 'secondary', 'tertiary'}
COLOUR = {'secondary': 0, 'primary': 1, 'trunk': 2, 'motorway': 3}
PER_DEG = 10

def hav(la1, lo1, la2, lo2):
    r = math.pi / 180
    a = math.sin((la2 - la1) * r / 2) ** 2 + math.cos(la1 * r) * math.cos(la2 * r) * math.sin((lo2 - lo1) * r / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(a))

def brg(la1, lo1, la2, lo2):
    r = math.pi / 180
    y = math.sin((lo2 - lo1) * r) * math.cos(la2 * r)
    x = math.cos(la1 * r) * math.sin(la2 * r) - math.sin(la1 * r) * math.cos(la2 * r) * math.cos((lo2 - lo1) * r)
    return (math.atan2(y, x) / r) % 360

def diff(a, b):
    return ((a - b + 540) % 360) - 180

def cell(lat, lon):
    return (int(math.floor((lon + 180) * PER_DEG)), int(math.floor((lat + 90) * PER_DEG)))

class PassA(osmium.SimpleHandler):
    """Nodes that lie on named major roads."""
    def __init__(self):
        super().__init__()
        self.major = {}
    def way(self, w):
        t = w.tags
        if t.get('highway') not in MAJOR:
            return
        name = t.get('name') or t.get('ref')
        if not name:
            return
        for n in w.nodes:
            self.major.setdefault(n.ref, set()).add(name)

class PassB(osmium.SimpleHandler):
    def __init__(self, majornodes):
        super().__init__()
        self.majornodes = majornodes
        self.names = {}
        self.coords = {}
        self.lines = []
        self.bear = {}
        self.short = []
    def way(self, w):
        t = w.tags
        hw = t.get('highway')
        if hw not in CARRD:
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        if len(pts) < 2:
            return
        name = t.get('name') or t.get('ref')
        oneway = t.get('oneway')
        roundabout = t.get('junction') == 'roundabout'
        if hw in COLOUR:
            flat = []
            for _, la, lo in pts:
                flat.append(round(la, 5)); flat.append(round(lo, 5))
            self.lines.append((COLOUR[hw], name or '', flat))
        if name:
            for ref, la, lo in pts:
                if ref in self.majornodes:
                    self.names.setdefault(ref, set()).add(name)
                    self.coords[ref] = (la, lo)
        is_main = oneway in ('yes', '-1') and hw in ARTERIAL and not roundabout
        if is_main:
            rev = oneway == '-1'
            for i, (ref, la, lo) in enumerate(pts):
                if i < len(pts) - 1:
                    b = brg(la, lo, pts[i + 1][1], pts[i + 1][2])
                else:
                    b = brg(pts[i - 1][1], pts[i - 1][2], la, lo)
                if rev:
                    b = (b + 180) % 360
                self.bear.setdefault(ref, []).append(b)
        elif not roundabout:
            length = 0.0
            for i in range(1, len(pts)):
                length += hav(pts[i - 1][1], pts[i - 1][2], pts[i][1], pts[i][2])
                if length > 70:
                    return
            m = pts[len(pts) // 2]
            self.short.append((pts[0][0], pts[-1][0], m[1], m[2]))

ABBR = {'road': 'rd', 'street': 'st', 'avenue': 'ave', 'drive': 'dr', 'highway': 'hwy', 'freeway': 'fwy',
        'boulevard': 'bvd', 'court': 'ct', 'crescent': 'cres', 'parade': 'pde', 'lane': 'ln', 'place': 'pl',
        'terrace': 'tce', 'circuit': 'cct', 'mount': 'mt', 'saint': 'st', 'the': ''}

def norm_road(s):
    toks = re.sub(r'[^a-z0-9 ]+', ' ', str(s).lower()).split()
    return ' '.join(t for t in (ABBR.get(x, x) for x in toks) if t)

print('pass A', flush=True)
A = PassA(); A.apply_file(SRC)
print('major nodes', len(A.major), flush=True)
print('pass B', flush=True)
B = PassB(A.major); B.apply_file(SRC, locations=True)
print('lines', len(B.lines), 'short ways', len(B.short), flush=True)

cells = {}
def bucket(k):
    return cells.setdefault(k, {'m': [], 'j': [], 'g': [], 't': [], 'c': []})

for cls, name, flat in B.lines:
    seen = set()
    for i in range(0, len(flat), 2):
        seen.add(cell(flat[i], flat[i + 1]))
        if i >= 2:
            la0, lo0, la1, lo1 = flat[i - 2], flat[i - 1], flat[i], flat[i + 1]
            n = int(max(abs(la1 - la0), abs(lo1 - lo0)) * PER_DEG * 2) + 1
            for s_ in range(1, n):
                f = s_ / n
                seen.add(cell(la0 + (la1 - la0) * f, lo0 + (lo1 - lo0) * f))
    for k in seen:
        bucket(k)['m'].append([cls, name, flat])

njunc = 0
JIDX = {}   # (road a, road b) normalised -> junction positions
for ref, names in B.names.items():
    if len(names) > 1:
        la, lo = B.coords[ref]
        nn = sorted(set(norm_road(x) for x in names))
        for i1 in range(len(nn)):
            for i2 in range(i1 + 1, len(nn)):
                JIDX.setdefault((nn[i1], nn[i2]), []).append((la, lo))
        bucket(cell(la, lo))['j'].append([round(la, 5), round(lo, 5), sorted(names), sorted(A.major[ref])])
        njunc += 1

grid = {}
ngap = 0
for a, b, la, lo in B.short:
    ba, bb = B.bear.get(a), B.bear.get(b)
    if not ba or not bb:
        continue
    if not any(abs(diff(x, y)) > 135 for x in ba for y in bb):
        continue
    gk = (int(la / 0.0005), int(lo / 0.0005))
    dup = False
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for p in grid.get((gk[0] + dx, gk[1] + dy), ()):
                if hav(p[0], p[1], la, lo) < 40:
                    dup = True
    if dup:
        continue
    grid.setdefault(gk, []).append((la, lo))
    bucket(cell(la, lo))['g'].append([round(la, 5), round(lo, 5)])
    ngap += 1


# ---------------- Fixed speed / red-light cameras (Victorian Government open data, CC BY) ----------------
UA = {'User-Agent': 'Mozilla/5.0 (compatible; HeadingApp personal build)'}
CKAN = 'https://discover.data.vic.gov.au/api/3/action/package_show?id=road-safety-camera-network-fixed-camera-locations'
FALLBACK_URLS = ['https://www.vic.gov.au/sites/default/files/2023-03/fixed-camera-locations-january-2023.xlsx']
VIC = (-39.3, 140.9, -33.9, 150.1)   # south, west, north, east

def http_get(url, timeout=60):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()

def in_vic(la, lo):
    return VIC[0] <= la <= VIC[2] and VIC[1] <= lo <= VIC[3]

def parse_cameras(data, label):
    """Read every sheet; work out the columns from their headings; return a list of dicts."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        hi = None
        for i, r_ in enumerate(rows[:15]):
            cells = [c for c in r_ if isinstance(c, str) and c.strip()]
            if len(cells) >= 2:
                hi = i
                break
        if hi is None:
            continue
        head = [str(c).strip().lower() if c is not None else '' for c in rows[hi]]
        def col(*keys):
            for k in keys:
                for j, h in enumerate(head):
                    if k in h:
                        return j
            return None
        c_lat, c_lon = col('lat'), col('lon', 'lng')
        c_loc = col('location', 'site', 'address', 'intersection', 'road')
        c_sub = col('suburb', 'town', 'locality')
        for r_ in rows[hi + 1:]:
            def val(j):
                return str(r_[j]).strip() if j is not None and j < len(r_) and r_[j] is not None else ''
            loc, sub = val(c_loc), val(c_sub)
            lat = lon = None
            try:
                if c_lat is not None and c_lon is not None:
                    lat, lon = float(r_[c_lat]), float(r_[c_lon])
            except (TypeError, ValueError):
                lat = lon = None
            if not loc and lat is None:
                continue
            text = (ws.title + ' ' + ' '.join(str(c) for c in r_ if c is not None)).lower()
            red, spd = 'red' in text, ('speed' in text or 'point' in text or 'average' in text)
            kind = 'B' if red and spd else 'R' if red else 'S' if spd else 'C'
            out.append({'loc': loc, 'sub': sub, 'lat': lat, 'lon': lon, 'kind': kind})
    print('camera file', label, '->', len(out), 'rows', flush=True)
    return out

def find_camera_rows():
    local = os.environ.get('CAMERA_FILE')
    if local:
        return parse_cameras(open(local, 'rb').read(), local)
    urls = []
    try:
        meta = json.loads(http_get(CKAN).decode('utf-8'))
        res = [x for x in meta['result']['resources'] if str(x.get('url', '')).lower().endswith(('.xlsx', '.xls'))]
        res.sort(key=lambda x: (x.get('created') or '', x.get('name') or ''), reverse=True)
        urls = [x['url'] for x in res]
    except Exception as e:
        print('camera catalogue lookup failed:', e, flush=True)
    for u in urls[:4] + FALLBACK_URLS:
        try:
            rows = parse_cameras(http_get(u), u)
            if len(rows) >= 20:
                return rows
        except Exception as e:
            print('camera file failed', u, e, flush=True)
    return []

_geo = {}
def geocode(q):
    if q in _geo:
        return _geo[q]
    pos = None
    try:
        url = 'https://nominatim.openstreetmap.org/search?format=jsonv2&limit=1&countrycodes=au&bounded=1&viewbox=%s,%s,%s,%s&q=%s' % (
            VIC[1], VIC[2], VIC[3], VIC[0], urllib.parse.quote(q))
        j = json.loads(http_get(url, 30).decode('utf-8'))
        if j:
            pos = (float(j[0]['lat']), float(j[0]['lon']))
        time.sleep(1.1)
    except Exception as e:
        print('geocode failed', q, e, flush=True)
    _geo[q] = pos
    return pos

def place_camera(c):
    if c['lat'] is not None and in_vic(c['lat'], c['lon']):
        return c['lat'], c['lon'], 'coordinates'
    parts = [p.strip() for p in re.split(r'\s*(?:&|/|\band\b|\bat\b|\bcnr\b| - |,|;)\s*', c['loc']) if re.search('[A-Za-z]', p)]
    parts = [norm_road(p) for p in parts if norm_road(p)]
    centre = geocode(c['sub'] + ', Victoria, Australia') if c['sub'] else None
    if len(parts) >= 2:
        for i1 in range(len(parts)):
            for i2 in range(i1 + 1, len(parts)):
                key = tuple(sorted((parts[i1], parts[i2])))
                hits = JIDX.get(key)
                if hits:
                    if len(hits) > 1 and centre:
                        hits = sorted(hits, key=lambda h: hav(h[0], h[1], centre[0], centre[1]))
                    return hits[0][0], hits[0][1], 'matched intersection'
    pos = geocode((c['loc'] + ', ' + c['sub'] + ', Victoria, Australia').strip(', '))
    if pos:
        return pos[0], pos[1], 'address lookup'
    return None

ncam = 0
cam_report = []
try:
    rows = find_camera_rows()
    placed = []
    for c in rows:
        p = place_camera(c)
        if not p:
            cam_report.append('NOT PLACED: %s | %s | %s' % (c['loc'], c['sub'], c['kind']))
            continue
        la, lo, how = p
        near = [q for q in placed if hav(la, lo, q[0], q[1]) < 25]
        if near:
            ent = near[0][2]            # same spot: merge into one marker (red light + speed = 'B')
            if ent[2] != c['kind'] and c['kind'] != 'C':
                ent[2] = c['kind'] if ent[2] == 'C' else 'B'
            continue
        label = (c['loc'] + (', ' + c['sub'] if c['sub'] else ''))[:80]
        ent = [round(la, 5), round(lo, 5), c['kind'], label]
        bucket(cell(la, lo))['c'].append(ent)
        placed.append((la, lo, ent))
        cam_report.append('%s | %s | %s | %s' % (how, c['kind'], c['loc'], c['sub']))
    ncam = len(placed)
except Exception as e:
    print('Camera step failed (road data is unaffected):', e, flush=True)
    cam_report.append('Camera step failed: %s' % e)

# Traffic lights: OpenStreetMap often has one node per approach, so merge nodes within 25 m.
class Sig(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
    def node(self, n):
        if n.tags.get('highway') == 'traffic_signals' and n.location.valid():
            self.pts.append((n.location.lat, n.location.lon))
nsig = 0
if SIGNALS:
    S = Sig(); S.apply_file(SIGNALS)
    sgrid = {}
    for la, lo in S.pts:
        gk = (int(la / 0.0005), int(lo / 0.0005))
        dup = False
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for p in sgrid.get((gk[0] + dx, gk[1] + dy), ()):
                    if hav(p[0], p[1], la, lo) < 25:
                        dup = True
        if dup:
            continue
        sgrid.setdefault(gk, []).append((la, lo))
        bucket(cell(la, lo))['t'].append([round(la, 5), round(lo, 5)])
        nsig += 1

shutil.rmtree(OUT, ignore_errors=True)
os.makedirs(os.path.join(OUT, 'c'))
keys = []
total = 0
for (ix, iy), d in cells.items():
    key = '%d_%d' % (ix, iy)
    s = json.dumps(d, separators=(',', ':'), ensure_ascii=False)
    with open(os.path.join(OUT, 'c', key + '.json'), 'w', encoding='utf-8') as f:
        f.write(s)
    total += len(s.encode('utf-8'))
    keys.append(key)
import time
with open(os.path.join(OUT, 'cameras_report.txt'), 'w', encoding='utf-8') as f:
    f.write('\n'.join(cam_report))
meta = {'version': int(time.time()), 'cells': sorted(keys)}
with open(os.path.join(OUT, 'meta.json'), 'w') as f:
    json.dump(meta, f, separators=(',', ':'))
print('cells', len(keys), 'junctions', njunc, 'gaps', ngap, 'traffic lights', nsig, 'cameras', ncam, 'MB raw %.1f' % (total / 1e6), flush=True)
