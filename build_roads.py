import collections, json, math, os, re, shutil, sys, time
import osmium

import heapq
# ==== official Victorian data (1.31) begin ====
# Two optional sources, both from the Victorian Government and both CC BY 4.0. Neither is shipped in the app: they're only used
# here, at build time, to check what OpenStreetMap says.
#  - Speed zones (Transport Victoria open data, monthly): the official limit on each stretch of road. Its value is the LOWEST
#    limit of the day, so a 60 road with a school zone reads 40 there. Where OSM already says more than 40 and the official
#    figure is 40, OSM's figure stays, so the sign shows the normal limit (the app has no way to know when a school zone is on).
#  - Vicmap Transport road names (weekly): the official name of each road. Only used to flag names that differ, and to fix
#    the clear spelling slips (one word a letter or two out, same road type, the official name agreed along the whole road).
# The workflow turns each download into a small text file first (python build_roads.py --prep-speed / --get-vicmap) and passes it
# in as SPEEDZONES= / VICNAMES=. Without them the build runs exactly as before.
OFF_CELL = 0.0005   # about 50 m: the grid the official lines are filed in for matching

def _off_num(v):
    if isinstance(v, bool) or v is None:
        return 0
    if isinstance(v, (int, float)):
        n = int(v)
    else:
        m_ = re.match(r'^\s*(\d{1,3})(\s*km\s*/?\s*h)?\s*$', str(v), re.I)
        n = int(m_.group(1)) if m_ else 0
    return n if 10 <= n <= 110 and n % 10 in (0, 5) else 0

def _off_lines(geom):
    if not geom:
        return []
    t, c = geom.get('type'), geom.get('coordinates')
    if t == 'LineString':
        return [c]
    if t == 'MultiLineString':
        return list(c)
    return []

def _off_fix(line):   # [[lon, lat], ...] (or [lat, lon] from some servers) -> flat [lat, lon, ...]; None if not in degrees
    fl = []
    for p in line:
        if len(p) < 2:
            continue
        a, b = float(p[0]), float(p[1])
        if b < 0 < a:
            la, lo = b, a
        elif a < 0 < b:
            la, lo = a, b
        else:
            return None
        if not (-40 < la < -33 and 140 < lo < 151):
            return None
        fl.append(round(la, 5)); fl.append(round(lo, 5))
    return fl if len(fl) >= 4 else None

def prep_speed(src, dst):
    """Speed zones GeoJSON (hundreds of MB) -> speed<TAB>lat,lon,lat,lon... one line per stretch. Read as a stream, so it fits."""
    import ijson
    def feats():
        with open(src, 'rb') as f:
            for ft in ijson.items(f, 'features.item', use_float=True):
                yield ft
    # which property holds the limit: the one whose values look most like limits, preferring a name with speed/limit in it
    score = collections.Counter()
    for i, ft in enumerate(feats()):
        for k, v in (ft.get('properties') or {}).items():
            if _off_num(v):
                score[k] += 2 if re.search(r'speed|limit|zone', k, re.I) else 1
        if i >= 500:
            break
    if not score:
        raise SystemExit('speed zones: no property looks like a speed limit')
    key = score.most_common(1)[0][0]
    print('speed zones: limit is in', repr(key), flush=True)
    n = bad = 0
    with open(dst, 'w') as out:
        for ft in feats():
            sp = _off_num((ft.get('properties') or {}).get(key))
            for ln in _off_lines(ft.get('geometry')):
                fl = _off_fix(ln)
                if not sp or not fl:
                    bad += 1
                    continue
                out.write('%d\t%s\n' % (sp, ','.join('%.5f' % v for v in fl)))
                n += 1
    print('speed zones: %d stretches kept, %d left out' % (n, bad), flush=True)
    if n < 1000:
        raise SystemExit('speed zones: too few stretches, so none are used')

VM_WFS = 'https://opendata.maps.vic.gov.au/geoserver/wfs'
def get_vicmap(dst, limit_s=2400):
    """Vicmap road lines -> name<TAB>lat,lon,... from the state's open WFS, 5,000 at a time, one request at a time."""
    import urllib.request, urllib.parse
    def get(params, tries=4):
        u = VM_WFS + '?' + urllib.parse.urlencode(params)
        for t_ in range(tries):
            try:
                with urllib.request.urlopen(urllib.request.Request(u, headers={'User-Agent': 'heading-roads-build'}), timeout=120) as r:
                    return r.read()
            except Exception as e:
                print('vicmap: try %d failed: %s' % (t_ + 1, e), flush=True)
                time.sleep(20 * (t_ + 1))
        raise SystemExit('vicmap: the server could not be reached')
    caps = get({'service': 'WFS', 'request': 'GetCapabilities'}).decode('utf-8', 'replace')
    names = re.findall(r'<(?:wfs:)?Name>([^<]+)</(?:wfs:)?Name>', caps)
    layer = next((x for x in names if x.lower().split(':')[-1] == 'tr_road'), None)
    if not layer:
        raise SystemExit('vicmap: no tr_road layer offered (saw %d layers)' % len(names))
    print('vicmap: layer', layer, flush=True)
    base = {'service': 'WFS', 'version': '2.0.0', 'request': 'GetFeature', 'typeNames': layer, 'outputFormat': 'application/json', 'srsName': 'EPSG:4326'}
    one = json.loads(get(dict(base, count=1)))
    props = (one.get('features') or [{}])[0].get('properties') or {}
    low = {k.lower(): k for k in props}
    nm_k = low.get('ezi_road_name_label')
    parts = [low[x] for x in ('road_name', 'road_type', 'road_suffix') if x in low]
    sort_k = next((low[x] for x in ('ufi', 'pfi', 'objectid', 'id') if x in low), None)
    if not nm_k and not parts:
        raise SystemExit('vicmap: no road name field in ' + ', '.join(props))
    print('vicmap: name from', nm_k or parts, 'sorted by', sort_k, flush=True)
    t0, start, n = time.time(), 0, 0
    with open(dst, 'w') as out:
        while time.time() - t0 < limit_s:
            q = dict(base, count=5000, startIndex=start)
            if sort_k:
                q['sortBy'] = sort_k
            fs = json.loads(get(q)).get('features') or []
            for ft in fs:
                p = ft.get('properties') or {}
                nm = (p.get(nm_k) if nm_k else ' '.join(str(p.get(x) or '') for x in parts)) or ''
                nm = re.sub(r'\s+', ' ', str(nm)).strip()
                if not nm or re.search(r'unnamed|^unknown', nm, re.I):
                    continue
                for ln in _off_lines(ft.get('geometry')):
                    fl = _off_fix(ln)
                    if fl:
                        out.write('%s\t%s\n' % (nm.replace('\t', ' '), ','.join('%.5f' % v for v in fl)))
                        n += 1
            start += len(fs)
            if len(fs) < 5000:
                break
            time.sleep(0.5)
    print('vicmap: %d road lines from %d records in %.0f s' % (n, start, time.time() - t0), flush=True)
    if n < 1000:
        raise SystemExit('vicmap: too few road lines, so none are used')

def off_load(path):
    """Read a prepared file into a grid of ~50 m squares: square -> [(value, la0, lo0, la1, lo1)]."""
    g = {}
    if not path or not os.path.exists(path):
        return g
    with open(path, encoding='utf-8') as f:
        for row in f:
            v, _, c = row.rstrip('\n').partition('\t')
            try:
                fl = [float(x) for x in c.split(',')]
            except ValueError:
                continue
            if v.isdigit():
                v = int(v)
            for i in range(2, len(fl) - 1, 2):
                seg = (v, fl[i - 2], fl[i - 1], fl[i], fl[i + 1])
                ks = set()
                n_ = int(max(abs(fl[i] - fl[i - 2]), abs(fl[i + 1] - fl[i - 1])) / OFF_CELL) + 1
                for s_ in range(n_ + 1):
                    f_ = s_ / n_
                    ks.add((int(math.floor((fl[i - 2] + (fl[i] - fl[i - 2]) * f_) / OFF_CELL)), int(math.floor((fl[i - 1] + (fl[i + 1] - fl[i - 1]) * f_) / OFF_CELL))))
                for k in ks:
                    g.setdefault(k, []).append(seg)
    return g

def _off_near(g, la, lo, b, maxd=12, maxang=25):
    """The value of the nearest official line within maxd metres that runs the same way (either direction), or None."""
    ky, kx = int(math.floor(la / OFF_CELL)), int(math.floor(lo / OFF_CELL))
    best, bd = None, maxd
    cl = math.cos(la * math.pi / 180)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            for v, a0, o0, a1, o1 in g.get((ky + dy, kx + dx), ()):
                # distance from the point to the segment, in metres, on a flat local map
                x0, y0 = (o0 - lo) * cl * 111320, (a0 - la) * 110540
                x1, y1 = (o1 - lo) * cl * 111320, (a1 - la) * 110540
                dxs, dys = x1 - x0, y1 - y0
                L2 = dxs * dxs + dys * dys
                if L2 < 0.01:
                    continue
                t_ = max(0.0, min(1.0, -(x0 * dxs + y0 * dys) / L2))
                d = math.hypot(x0 + t_ * dxs, y0 + t_ * dys)
                if d >= bd:
                    continue
                sb = math.degrees(math.atan2(dxs, dys)) % 360
                if min(abs(diff(sb, b)), abs(diff(sb, b + 180))) > maxang:
                    continue
                best, bd = v, d
    return best

def off_samples(flat, step=25):
    """Points every `step` m along a line [lat, lon, ...], each with the line's bearing there, ends left out."""
    out = []
    for i in range(2, len(flat) - 1, 2):
        la0, lo0, la1, lo1 = flat[i - 2], flat[i - 1], flat[i], flat[i + 1]
        L = hav(la0, lo0, la1, lo1)
        if L < 1:
            continue
        b = brg(la0, lo0, la1, lo1)
        k = 0.5
        while k * step < L:
            f = k * step / L
            out.append((la0 + (la1 - la0) * f, lo0 + (lo1 - lo0) * f, b))
            k += 1
    return out

def off_vote(g, flat, maxd=12):
    """(winner, its share of the samples that matched, share of samples that matched, samples) for one road."""
    sm = off_samples(flat)
    if not sm:
        return None, 0, 0, 0
    c = collections.Counter()
    for la, lo, b in sm:
        v = _off_near(g, la, lo, b, maxd)
        if v is not None:
            c[v] += 1
    if not c:
        return None, 0, 0, len(sm)
    v, n = c.most_common(1)[0]
    tot = sum(c.values())
    return v, n / tot, tot / len(sm), len(sm)

def official_speed(g, flat, osm, major):
    """The limit to use for one road, and why: (speed, 'kept'|'set'|'changed'|'school'|'skip40'|'none')."""
    v, share, cover, ns = off_vote(g, flat)
    if v is None or share < 0.7 or cover < 0.6 or ns < 2:
        return osm, 'none'
    if v == osm:
        return osm, 'kept'
    if v == 40 and osm > 40:
        return osm, 'school'     # lowest of the day: a school or other part-time 40 zone. The normal limit stays
    if v == 40 and not osm and major:
        return osm, 'skip40'     # a main road the official data calls 40 and OSM has no limit: could be a school zone, so left
    return v, ('set' if not osm else 'changed')

def _lev(a, b, cap=3):
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]

def name_check(g, flat, name):
    """(official name or None, 'same'|'fix'|'differs'|'none'). 'fix' only for a clear spelling slip that the official data
    agrees on along the whole road: same number of words, same road type, one word a letter or two out."""
    if not name or not g:
        return None, 'none'
    v, share, cover, ns = off_vote(g, flat, maxd=10)
    if v is None or cover < 0.5 or ns < 2:
        return None, 'none'
    a, b = norm_road(name), norm_road(v)
    if a.replace(' ', '') == b.replace(' ', ''):
        return v, 'same'
    if share < 0.8 or cover < 0.7 or ns < 4:
        return v, 'differs' if share >= 0.6 else 'none'
    ta, tb = a.split(), b.split()
    if len(ta) == len(tb) >= 2 and ta[-1] == tb[-1]:
        d = [(x, y) for x, y in zip(ta, tb) if x != y]
        if len(d) == 1 and len(d[0][0]) >= 4 and len(d[0][1]) >= 4 and _lev(d[0][0], d[0][1]) <= 2 and not (d[0][0].isdigit() or d[0][1].isdigit()):
            return v, 'fix'
    return v, 'differs'

def fixed_name(name, official):
    """OSM's name with its one misspelt word swapped for the official spelling, in OSM's own capitals style."""
    ws = name.split()
    off = [w for w in re.sub(r'[^A-Za-z0-9 ]+', ' ', official).split()]
    na = [ABBR.get(w.lower(), w.lower()) for w in ws]
    no = [ABBR.get(w.lower(), w.lower()) for w in off]
    for i, w in enumerate(na):
        if w and w not in no:
            for o in off:
                ol = ABBR.get(o.lower(), o.lower())
                if ol not in na and _lev(re.sub(r'[^a-z0-9]', '', w), ol) <= 2:
                    if o.isupper() or o.islower():   # official names come in capitals: keep OSM's own style (McDonald, not Mcdonald)
                        o2 = o.capitalize()
                        m_ = re.match(r'^(Ma?c)([A-Z])', ws[i])
                        if m_ and o2.lower().startswith(m_.group(1).lower()):
                            o2 = o2[:len(m_.group(1))] + o2[len(m_.group(1)):].capitalize()
                    else:
                        o2 = o
                    ws[i] = o2 if ws[i][:1].isupper() else o2.lower()
                    return ' '.join(ws)
    return name

if len(sys.argv) > 1 and sys.argv[1] in ('--prep-speed', '--get-vicmap'):
    if sys.argv[1] == '--prep-speed':
        prep_speed(sys.argv[2], sys.argv[3])
    else:
        get_vicmap(sys.argv[2])
    sys.exit(0)
# ==== official Victorian data (1.31) end ====
SRC = sys.argv[1]
OUT = sys.argv[2] if len(sys.argv) > 2 else 'data'
SIGNALS = sys.argv[3] if len(sys.argv) > 3 else None
CAMERAS = sys.argv[4] if len(sys.argv) > 4 else None
PLACES = sys.argv[5] if len(sys.argv) > 5 else None
BUMPS = sys.argv[6] if len(sys.argv) > 6 else None
LMARKS = sys.argv[7] if len(sys.argv) > 7 else None
BOUNDS = sys.argv[10] if len(sys.argv) > 10 else None   # suburb and locality boundaries
PATHS = sys.argv[8] if len(sys.argv) > 8 else None    # footpaths and driveways: used to tell what kind of lights a set is
POIS = sys.argv[9] if len(sys.argv) > 9 else None     # shops, parks, schools and so on, for the place search
RC = re.compile(r'^[A-Za-z]{0,3}\s?\d{1,3}[A-Za-z]?(\s*[;,/]\s*[A-Za-z]{0,3}\s?\d{1,3}[A-Za-z]?)*$')   # route numbers like 46, M80, B37
CARRD = {'motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'unclassified', 'residential', 'living_street'}
MAJOR = {'motorway', 'trunk', 'primary', 'secondary', 'tertiary'}
ARTERIAL = {'trunk', 'primary', 'secondary', 'tertiary'}
COLOUR = {'secondary': 0, 'primary': 1, 'trunk': 2, 'motorway': 3}
PER_DEG = 10
# Named laneways ("Little Lithgow Street"), service roads and malls: real street names, but not tagged as streets, so they
# used to be left out. Kept only when the name reads like a street's: car parks, drive-throughs, gates and so on don't count.
LANES = {'service', 'pedestrian'}
STREETY = re.compile(r'\b(street|st|road|rd|lane|laneway|place|avenue|ave|court|ct|way|drive|close|crescent|grove|mews|alley|parade|walk|terrace|circuit|boulevard|highway|rise|square|esplanade|gardens?|row|loop|arcade|passage|chase|link|quay|promenade|green|views?|vista|glade|glen|heights|hill|retreat|circle|cove|parkway|outlook|ridge|bend|strand|mall|nook|corner|common|spur|plaza|run|edge|cutting|circus|quadrant|turn|pass|haven|point|lookout|grange|reach|crest|broadway)(\s+(north|south|east|west|n|s|e|w|upper|lower|central))?$', re.I)
NOTLANE = re.compile(r'^\d+(?!\d*(st|nd|rd|th)\b)|#|\bno\.?\s*\d|\b(private|car ?park|carpark|parking|drive.?thro?ugh|drive.?thru|gate \w|deliver\w*|loading|taxi|bus|busway|pick.?up|drop.?off|no access|staff|emergency|weighbridge|corporation lane|corporate lane|unnamed|airside|fire access)\b|^(the )?(lane ?way|lane|service road|service lane|road|access road|square|walk|loop|court)$', re.I)

def lane_name(t):
    n = (t.get('name') or '').strip()
    if not n or not (STREETY.search(n) or re.match(r'the [a-z]', n, re.I)) or NOTLANE.search(n):
        return ''
    if t.get('area') == 'yes' or t.get('service') in ('parking_aisle', 'drive-through', 'emergency_access', 'bus'):
        return ''
    if t.get('service') == 'driveway' and t.get('access') in ('no', 'private'):
        return ''
    return n

def private_name(t):   # 1.25: a private road with a street's name (Treetops Close): it's drawn on the map, so its name goes on it. Nothing else uses it
    n = (t.get('name') or '').strip()
    return n if n and t.get('highway') == 'service' and t.get('service') == 'driveway' and t.get('access') in ('no', 'private') and STREETY.search(n) and not NOTLANE.search(n) and t.get('area') != 'yes' else ''

def thin(pts):   # a line with its points at least 12 m apart, ends kept
    keep = [pts[0]]
    for p_ in pts[1:-1]:
        if hav(keep[-1][1], keep[-1][2], p_[1], p_[2]) >= 12:
            keep.append(p_)
    keep.append(pts[-1])
    fl = []
    for _, la, lo in keep:
        fl.append(round(la, 5)); fl.append(round(lo, 5))
    return fl
ALLCAMS = []   # every camera, for the zoomed-out map (data/cams.json)

def speed_of(t):
    v = (t.get('maxspeed') or '').strip()
    return int(v) if v.isdigit() and 5 <= int(v) <= 130 else 0   # plain km/h numbers only; 0 = unknown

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
        name = t.get('name') or ''
        if not name:
            ref_ = t.get('ref') or ''
            name = '' if RC.match(ref_) else ref_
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
        self.minor = []
        self.bear = {}
        self.short = []
        self.rbs = []; self.rbparts = []
        self.ramps = []     # freeway ramps and slip lanes, geometry only
        self.structs = []   # named tunnels and bridges: (name, kind, flat)
        self.priv = []; self.nlane = 0
    def way(self, w):
        t = w.tags
        hw = t.get('highway')
        if hw and hw.endswith('_link'):   # so the app knows you're on a road (it said OFF ROAD on ramps)
            try:
                pl = [(n.lat, n.lon) for n in w.nodes]
            except Exception:
                return
            if len(pl) >= 2:
                keep = [pl[0]]
                for q in pl[1:-1]:
                    if hav(keep[-1][0], keep[-1][1], q[0], q[1]) >= 12:
                        keep.append(q)
                keep.append(pl[-1])
                self.ramps.append([round(v, 5) for q in keep for v in q])
            return
        if hw in LANES:
            nm = lane_name(t)
            if nm:
                try:
                    pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
                except Exception:
                    return
                if len(pts) >= 2 and not (hw == 'pedestrian' and pts[0][0] == pts[-1][0]):
                    self.minor.append((nm, pts, 2, speed_of(t)))   # 2: a laneway
                    self.nlane += 1
            elif private_name(t):
                try:
                    pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
                except Exception:
                    return
                if len(pts) >= 2:
                    self.priv.append((private_name(t), thin(pts)))
            return
        if hw not in CARRD:
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        if len(pts) < 2:
            return
        name = t.get('name') or ''
        if not name:
            ref_ = t.get('ref') or ''
            name = '' if RC.match(ref_) else ref_
        oneway = t.get('oneway')
        roundabout = t.get('junction') == 'roundabout'
        sname, skind = '', ''
        tv, bv = t.get('tunnel'), t.get('bridge')
        if tv and tv not in ('no', 'building_passage', 'culvert'):
            nm_ = t.get('tunnel:name') or (name if re.search(r'tunnel', name, re.I) else '')
            if nm_: sname, skind = nm_, 't'
        if not sname and bv and bv != 'no':
            nm_ = t.get('bridge:name') or (name if re.search(r'bridge|viaduct|flyover', name, re.I) else '')
            if nm_: sname, skind = nm_, 'b'
        if sname and len(pts) >= 2:
            keep_ = [pts[0]]
            for p_ in pts[1:-1]:
                if hav(keep_[-1][1], keep_[-1][2], p_[1], p_[2]) >= 10:
                    keep_.append(p_)
            keep_.append(pts[-1])
            fl_ = []
            for _, la, lo in keep_:
                fl_.append(round(la, 5)); fl_.append(round(lo, 5))
            self.structs.append((sname, skind, fl_))
        if roundabout and len(pts) >= 3:
            cla_, clo_ = sum(p_[1] for p_ in pts) / len(pts), sum(p_[2] for p_ in pts) / len(pts)
            if pts[0][0] == pts[-1][0]:
                self.rbs.append((cla_, clo_, sum(hav(cla_, clo_, p_[1], p_[2]) for p_ in pts) / len(pts)))
            else:
                self.rbparts.append((pts[0][0], pts[-1][0], [(p_[1], p_[2]) for p_ in pts]))
        if hw in COLOUR:
            flat = []
            for _, la, lo in pts:
                flat.append(round(la, 5)); flat.append(round(lo, 5))
            self.lines.append((COLOUR[hw], name or '', flat, speed_of(t)))
        elif name and hw in ('tertiary', 'unclassified', 'residential', 'living_street'):
            # Snap-only lines (not drawn): lets the current-road sign switch instantly on any named street.
            self.minor.append((name, pts, 1 if hw == 'tertiary' else 0, speed_of(t)))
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
print('lines', len(B.lines), 'short ways', len(B.short), 'side streets', len(B.minor) - B.nlane, 'named laneways', B.nlane, 'named private roads', len(B.priv), flush=True)
# ---- 1.31: official speed zones and road names (only when the workflow passed them in) ----
SZ = off_load(os.environ.get('SPEEDZONES'))
VN = off_load(os.environ.get('VICNAMES'))
speed_report, name_report = [], []
if SZ or VN:
    print('official data: speed squares', len(SZ), 'name squares', len(VN), flush=True)
    sc, nc = collections.Counter(), collections.Counter()
    fixes = {}    # ('l' or 'm', index) -> new name
    def _official(name, flat, sp, major, key):
        if SZ:
            sp2, why = official_speed(SZ, flat, sp, major)
            sc[why] += 1
            if why in ('set', 'changed', 'school') and len(speed_report) < 4000:
                speed_report.append('%s\t%s\t%s -> %s\t%.5f,%.5f' % (why, name or '(no name)', sp or '-', sp2 or '-', flat[0], flat[1]))
            sp = sp2
        if VN and name:
            off, why = name_check(VN, flat, name)
            new = fixed_name(name, off) if why == 'fix' else name
            if why == 'fix' and new == name:
                why = 'differs'
            nc[why] += 1
            if why == 'fix':
                fixes[key] = new
                name_report.append('fixed\t%s -> %s\t(official: %s)\t%.5f,%.5f' % (name, new, off, flat[0], flat[1]))
            elif why == 'differs' and len(name_report) < 6000:
                name_report.append('differs\t%s\t(official: %s)\t%.5f,%.5f' % (name, off, flat[0], flat[1]))
        return sp
    for i, (cls, name, flat, sp) in enumerate(B.lines):
        B.lines[i] = (cls, name, flat, _official(name, flat, sp, True, ('l', i)))
    for i, (name, pts, kind, sp) in enumerate(B.minor):
        B.minor[i] = (name, pts, kind, _official(name, [v for _, la, lo in pts for v in (la, lo)], sp, kind == 1, ('m', i)))
    # too many fixes means the matching has gone wrong somewhere: make none rather than rename half of Victoria
    if len(fixes) > 1500:
        print('road names: %d fixes is too many, so none are made' % len(fixes), flush=True)
        name_report.insert(0, 'NOT APPLIED: %d fixes is more than the 1,500 allowed' % len(fixes))
        fixes = {}
    for (kind_, i), new in fixes.items():
        if kind_ == 'l':
            c_, old, f_, s_ = B.lines[i]; B.lines[i] = (c_, new, f_, s_)
        else:
            old, p_, k_, s_ = B.minor[i]; B.minor[i] = (new, p_, k_, s_)
            for ref, _, _ in p_:          # the crossing names that come from this road change with it
                if old in B.names.get(ref, ()):
                    B.names[ref].discard(old); B.names[ref].add(new)
    print('speed limits:', dict(sc), flush=True)
    print('road names:', dict(nc), 'fixed', len(fixes), flush=True)
    speed_report.insert(0, 'Speed limits from Transport Victoria speed zones: ' + ', '.join('%s %d' % kv for kv in sorted(sc.items())))
    speed_report.insert(1, 'school = official 40 (lowest of the day) where OSM has a higher normal limit: OSM kept. skip40 = main road with no OSM limit and an official 40: left blank.')
    name_report.insert(0, 'Road names checked against Vicmap Transport: ' + ', '.join('%s %d' % kv for kv in sorted(nc.items())))

cells = {}
def bucket(k):
    return cells.setdefault(k, {'m': [], 's': [], 'p': [], 'b': [], 'l': [], 'r': [], 'j': [], 'g': [], 't': [], 'c': [], 'x': [], 'u': [], 'k': [], 'v': []})

for cls, name, flat, sp in B.lines:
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
        bucket(k)['m'].append([cls, name, flat, sp] if sp else [cls, name, flat])

# ---- Roundabout centres (a roundabout drawn as two halves is merged into one) ----
def ring_up(parts):       # pieces that join end to end into a ring are one roundabout, however big: middle and size from the whole ring
    by, left, out = {}, list(range(len(parts))), []
    for i, (a, z, _) in enumerate(parts):
        by.setdefault(a, []).append(i); by.setdefault(z, []).append(i)
    used = set()
    for i in left:
        if i in used:
            continue
        grp, todo = [], [i]
        while todo:
            k = todo.pop()
            if k in used:
                continue
            used.add(k); grp.append(k)
            for e in parts[k][:2]:
                todo += [n for n in by[e] if n not in used]
        ends = collections.Counter(e for k in grp for e in parts[k][:2])
        if len(grp) > 1 and all(v > 1 for v in ends.values()):
            pp = [p for k in grp for p in parts[k][2]]
            la, lo = (min(p[0] for p in pp) + max(p[0] for p in pp)) / 2, (min(p[1] for p in pp) + max(p[1] for p in pp)) / 2
            out.append((la, lo, sum(hav(la, lo, p[0], p[1]) for p in pp) / len(pp)))
        else:
            for k in grp:
                pp = parts[k][2]
                out.append((sum(p[0] for p in pp) / len(pp), sum(p[1] for p in pp) / len(pp), 0))
    return out
B.rbs += ring_up(B.rbparts)
rb_done = []
for la, lo, rad in sorted(B.rbs, key=lambda q: -q[2]):
    if any(abs(la - a) < 0.0004 and abs(lo - o) < 0.0005 and hav(la, lo, a, o) < 35 for a, o in rb_done):
        continue
    rb_done.append((la, lo))
    bucket(cell(la, lo))['r'].append([round(la, 5), round(lo, 5), int(rad)] if rad > 24 else [round(la, 5), round(lo, 5)])
print('roundabouts', len(rb_done), flush=True)

# ---------------- Streets that go through, back streets and dead ends (for how strongly each is drawn) ----------------
class Net(osmium.SimpleHandler):
    """Every road as pieces between junctions."""
    def __init__(self):
        super().__init__()
        self.ways, self.use = [], collections.Counter()
    def way(self, w):
        t = w.tags
        hw = t.get('highway') or ''
        if hw not in CARRD and not hw.endswith('_link') and not (hw in LANES and lane_name(t)):
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        if len(pts) < 2:
            return
        ow = 1 if t.get('oneway') == 'yes' or t.get('junction') == 'roundabout' or hw == 'motorway' else -1 if t.get('oneway') == '-1' else 0
        self.ways.append((hw in MAJOR or hw.endswith('_link'), ow, pts, hw == 'motorway' or hw.endswith('_link')))
        for p in pts:
            self.use[p[0]] += 1
        self.use[pts[0][0]] += 1
        self.use[pts[-1][0]] += 1

ROADNX = {}                         # ordinary roads as a one-way-aware network: junction -> [(junction, metres)]
JN = set()                          # points where roads meet: never thinned out, so the app can tell that they do
def thin2(pts):
    keep = [pts[0]]
    for p_ in pts[1:-1]:
        if p_[0] in JN or hav(keep[-1][1], keep[-1][2], p_[1], p_[2]) >= 12:
            keep.append(p_)
    keep.append(pts[-1])
    return [v for p_ in keep for v in (round(p_[1], 5), round(p_[2], 5))]

def street_kinds():
    t0 = time.time()
    G = Net(); G.apply_file(SRC, locations=True)
    ed, nb, at = [], {}, {}          # ed: [a, b, metres, major, oneway, first ref, second ref]
    piece = {}                       # (ref, next ref) -> piece number, both ways round
    for major, ow, pts, fwy in G.ways:
        i0, L = 0, 0.0
        for i in range(1, len(pts)):
            L += hav(pts[i - 1][1], pts[i - 1][2], pts[i][1], pts[i][2])
            if i == len(pts) - 1 or G.use[pts[i][0]] > 1:
                a, b, k = pts[i0][0], pts[i][0], len(ed)
                ed.append((a, b, L, major, ow, fwy))
                nb.setdefault(a, []).append((b, k)); nb.setdefault(b, []).append((a, k))
                at[a], at[b] = pts[i0][1:], pts[i][1:]
                for j in range(i0 + 1, i + 1):
                    piece[(pts[j - 1][0], pts[j][0])] = k
                i0, L = i, 0.0
    G.ways = None
    JN.update(x for x, c in G.use.items() if c > 1)
    # no way out: beyond a bridge (a piece whose removal cuts the network) with only a small patch of ordinary streets behind it
    disc, low, up, order, n_ = {}, {}, {}, [], 0
    size, big = {}, {}
    for root in nb:
        if root in disc:
            continue
        disc[root] = low[root] = n_; n_ += 1; up[root] = None; order.append(root)
        st = [(root, iter(nb[root]))]
        while st:
            u, it = st[-1]
            for v, k in it:
                if k == up[u]:
                    continue
                if v in disc:
                    if disc[v] < low[u]: low[u] = disc[v]
                else:
                    disc[v] = low[v] = n_; n_ += 1; up[v] = k; order.append(v)
                    st.append((v, iter(nb[v])))
                    break
            else:
                st.pop()
                if st and low[u] < low[st[-1][0]]:
                    low[st[-1][0]] = low[u]
    kids, tot = {}, {}
    par = {v: (ed[k][0] if ed[k][1] == v else ed[k][1]) for v, k in up.items() if k is not None}
    own, maj = {}, {}
    for k, e in enumerate(ed):       # each piece counted at whichever end was reached later
        x = e[0] if disc[e[0]] > disc[e[1]] else e[1]
        own[x] = own.get(x, 0.0) + e[2]
        if e[3]: maj[x] = True
    for v in reversed(order):
        p = par.get(v)
        if p is not None:
            own[p] = own.get(p, 0.0) + own.get(v, 0.0)
            if maj.get(v): maj[p] = True
    dead, tops = set(), []
    for v in order:
        k = up[v]
        if k is None or low[v] != disc[v] or ed[k][3]:
            continue
        if own.get(v, 0.0) - 0.0 < 4000 and not maj.get(v):
            tops.append((v, k))
    for v, k in tops:
        if k in dead:
            continue
        todo, seen_ = [v], {v, par[v]}
        dead.add(k)
        while todo:
            x = todo.pop()
            for y, j in nb[x]:
                if j != k: dead.add(j)
                if y not in seen_:
                    seen_.add(y); todo.append(y)
    t1 = time.time()
    # useful ways through: from one bigger road to another without a silly detour
    fw = {}
    for k, (a, b, L, major, ow, fwy) in enumerate(ed):
        if ow >= 0: fw.setdefault(a, []).append((b, L, major, k))
        if ow <= 0: fw.setdefault(b, []).append((a, L, major, k))
        if not fwy:
            if ow >= 0: ROADNX.setdefault(a, []).append((b, L))
            if ow <= 0: ROADNX.setdefault(b, []).append((a, L))
    gate = {x for x, l in nb.items() if any(ed[k][3] for _, k in l) and any(not ed[k][3] for _, k in l)}
    thru = set()
    for g in gate:
        D, pv, H, hit = {g: 0.0}, {}, [(0.0, g)], []
        while H:
            c, u = heapq.heappop(H)
            if c > D[u]: continue
            if u != g and u in gate:
                if c > 70: hit.append((c, u))
                continue
            for v, L, major, k in fw.get(u, ()):
                if major or k in dead: continue
                w = c + L
                if w < 1300 and w < D.get(v, 1e9):
                    D[v] = w; pv[v] = (u, k); heapq.heappush(H, (w, v))
        if not hit: continue
        want, lim = {u: c for c, u in hit}, max(c for c, u in hit)
        M, H, far = {g: 0.0}, [(0.0, g)], {}
        while H and want:
            c, u = heapq.heappop(H)
            if c > M[u]: continue
            if u in want:
                if want.pop(u) > c * 1.12 + 30: far[u] = 1      # quicker to stay on the big roads
            if c > lim: break                                   # everything left is further by the big roads: a real short cut
            for v, L, major, k in fw.get(u, ()):
                if major and c + L < M.get(v, 1e9):
                    M[v] = c + L; heapq.heappush(H, (c + L, v))
        for c, u in hit:
            if u in far: continue
            while u != g:
                u, k = pv[u]; thru.add(k)
    print('streets: pieces', len(ed), 'dead ends', len(dead), 'ways through', len(thru), 'in %.0f + %.0f s' % (t1 - t0, time.time() - t1), flush=True)
    return piece, dead, thru

try:
    PIECE, DEADK, THRUK = street_kinds()
except Exception as e:
    print('Street kinds step failed (streets are all drawn the same):', repr(e), flush=True)
    PIECE, DEADK, THRUK = {}, set(), set()
def split_kinds(pts):
    """A street cut where it changes kind (a through street whose last block is a dead end): [(points, kind)]"""
    out = []
    for i in range(1, len(pts)):
        k = PIECE.get((pts[i - 1][0], pts[i][0]))
        v = 0 if k is None or k in THRUK else 2 if k in DEADK else 1
        if out and out[-1][1] == v:
            out[-1][0].append(pts[i])
        else:
            out.append(([pts[i - 1], pts[i]], v))
    return out
MINOR = []
for name, pts, tert, sp in B.minor:
    if not PIECE or tert == 1:
        MINOR.append((name, thin2(pts), tert, sp, 0))
    else:
        MINOR.extend((name, thin2(p), tert, sp, v) for p, v in split_kinds(pts))
B.minor = MINOR

for name, flat, tert, sp, kind in B.minor:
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
        bucket(k)['s'].append([name, flat, tert, sp, kind] if kind else [name, flat, tert, sp] if sp else ([name, flat, tert] if tert else [name, flat]))   # tert: 1 collector road, 2 laneway

for name, flat in B.priv:   # each one in the square it starts in, under its own letter: only the names on the map read it
    bucket(cell(flat[0], flat[1])).setdefault('n', []).append([name, flat])

for name, kind, flat in B.structs:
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
        bucket(k)['u'].append([name, kind, flat])
print('tunnels and bridges', len(B.structs), flush=True)

for flat in B.ramps:   # ramps and slip lanes: 'z' lists only exist in squares that have some
    seen = set()
    for i in range(0, len(flat), 2):
        seen.add(cell(flat[i], flat[i + 1]))
    for k in seen:
        bucket(k).setdefault('z', []).append(flat)
print('ramps', len(B.ramps), flush=True)

# ---- Suburb / town names (nearest centre is shown in the app; no internet needed) ----
TOWNS = []   # for the state view: [lat, lon, name, 0 city / 1 town / 2 village / 3 hamlet, population]
class Places(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
    def node(self, n):
        pl = n.tags.get('place')
        nm = n.tags.get('name')
        if pl in ('city', 'town', 'suburb', 'village', 'hamlet') and nm and n.location.valid():
            self.pts.append((n.location.lat, n.location.lon, nm))
            if pl != 'suburb':
                pop = re.sub(r'[^0-9]', '', (n.tags.get('population') or '').split('.')[0])
                TOWNS.append([round(n.location.lat, 4), round(n.location.lon, 4), nm, {'city': 0, 'town': 1, 'village': 2, 'hamlet': 3}[pl], int(pop) if pop else 0])
nplace = 0
if PLACES and os.path.exists(PLACES):
    PL = Places(); PL.apply_file(PLACES)
    for la, lo, nm in PL.pts:
        bucket(cell(la, lo))['p'].append([round(la, 4), round(lo, 4), nm])
        nplace += 1
print('places', nplace, flush=True)

# ---- Landmarks (named libraries, hospitals, stations, malls, attractions, fuel stops...): [lat, lon, name, kind] ----
LM_KIND = [('amenity', {'library': 'L', 'hospital': 'H', 'townhall': 'T', 'university': 'U', 'college': 'U', 'fire_station': 'F', 'fuel': 'P'}),
           ('tourism', {'attraction': 'A', 'museum': 'A', 'gallery': 'A', 'zoo': 'A', 'theme_park': 'A'}),
           ('shop', {'mall': 'M'}), ('leisure', {'stadium': 'S'}), ('railway', {'station': 'R'})]
class Landmarks(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
    def kind(self, t):
        nm = t.get('name')
        if not nm:
            return None
        for key, m in LM_KIND:
            k = m.get(t.get(key))
            if k:
                return nm, k
        return None
    def node(self, n):
        r = self.kind(n.tags)
        if r and n.location.valid():
            self.pts.append((n.location.lat, n.location.lon, r[0], r[1]))
    def way(self, w):   # buildings and sites drawn as areas: use the middle of their corners
        r = self.kind(w.tags)
        if not r:
            return
        try:
            pl = [(n.lat, n.lon) for n in w.nodes if n.location.valid()]
        except Exception:
            return
        if pl:
            self.pts.append((sum(p[0] for p in pl) / len(pl), sum(p[1] for p in pl) / len(pl), r[0], r[1]))
nlm = 0
if LMARKS and os.path.exists(LMARKS):
    LM = Landmarks(); LM.apply_file(LMARKS, locations=True)
    done_lm = []
    for la, lo, nm, kd in LM.pts:
        if any(n2 == nm and abs(la - a) < 0.0008 and abs(lo - o) < 0.001 and hav(la, lo, a, o) < 80 for a, o, n2 in done_lm):
            continue   # one entry per place, even when it's mapped as both a point and an area
        done_lm.append((la, lo, nm))
        bucket(cell(la, lo))['v'].append([round(la, 5), round(lo, 5), nm, kd])
        nlm += 1
print('landmarks', nlm, flush=True)

# ---- Speed bumps / humps / raised crossings (traffic_calming nodes): [lat, lon, kind] ----
class Bumps(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
        self.lcs = []
        self.sg = []
    def node(self, n):
        v = n.tags.get('traffic_calming')
        if v in ('bump', 'hump', 'table', 'cushion') and n.location.valid():
            self.pts.append((n.location.lat, n.location.lon, v))
        hv = n.tags.get('highway')
        if hv in ('stop', 'give_way') and n.location.valid():
            self.sg.append((n.location.lat, n.location.lon, 0 if hv == 'stop' else 1))
        if n.tags.get('railway') == 'level_crossing' and n.location.valid():
            self.lcs.append((n.location.lat, n.location.lon))
nbump = 0
if BUMPS and os.path.exists(BUMPS):
    BP = Bumps(); BP.apply_file(BUMPS)
    for la, lo, v in BP.pts:
        bucket(cell(la, lo))['b'].append([round(la, 5), round(lo, 5), v])
        nbump += 1
print('speed bumps', nbump, flush=True)
nlc = 0
if BUMPS and os.path.exists(BUMPS):
    done_lc = []
    for la, lo in BP.lcs:
        if any(abs(la - a) < 0.0004 and abs(lo - o) < 0.0005 and hav(la, lo, a, o) < 25 for a, o in done_lc):
            continue   # two crossing points of one dual carriageway become one symbol
        done_lc.append((la, lo))
        bucket(cell(la, lo))['l'].append([round(la, 5), round(lo, 5)])
        nlc += 1
print('level crossings', nlc, flush=True)
nsg = 0
if BUMPS and os.path.exists(BUMPS):
    done_sg = {}
    for la, lo, kd in BP.sg:
        key = (cell(la, lo), kd)
        lst = done_sg.setdefault(key, [])
        if any(abs(la - a) < 0.0002 and abs(lo - o) < 0.0003 and hav(la, lo, a, o) < 12 for a, o in lst):
            continue   # one sign per approach, not one per carriageway node
        lst.append((la, lo))
        bucket(cell(la, lo))['k'].append([round(la, 5), round(lo, 5), kd])
        nsg += 1
print('stop and give-way signs', nsg, flush=True)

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


# ---------------- Traffic cameras: OpenStreetMap + optional my_cameras.csv ----------------
NOT_CAMS = {'toll', 'maxweight', 'maxheight', 'maxlength', 'weight', 'parking', 'no_parking', 'access', 'bus_lane', 'hov', 'check', 'mindistance', 'permit'}
class Cam(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
        self.kinds = collections.Counter()
    def node(self, n):
        t = n.tags
        enf = t.get('enforcement')
        speed = t.get('highway') == 'speed_camera'
        if not (speed or (enf and enf != 'no')):
            return
        if not n.location.valid():
            return
        kind = 'speed_camera' if speed and not enf else enf
        self.kinds[kind] += 1
        # 1.26: only cameras that watch drivers' speed and red lights. Toll points, truck weigh points, parking and bus lane cameras aren't warned about.
        if not speed and any(w in NOT_CAMS for w in re.split(r'[;, ]+', enf)) and not re.search(r'speed|signal|light', enf):
            return
        label = t.get('name') or t.get('description') or ''
        self.pts.append((n.location.lat, n.location.lon, label[:80]))

ncam = 0
cam_report = []
try:
    cams = []
    if CAMERAS and os.path.exists(CAMERAS):
        C = Cam(); C.apply_file(CAMERAS)
        cams += C.pts
        cam_report.append('OpenStreetMap cameras read: %d' % len(C.pts))
        cam_report.append('Kinds in the map: ' + ', '.join('%s %d' % kv for kv in C.kinds.most_common()))
    else:
        cam_report.append('No OpenStreetMap camera file given')
    nuser = 0
    for fn in ('my_cameras.csv', 'cameras.csv'):
        if os.path.exists(fn):
            for line in open(fn, encoding='utf-8-sig'):
                parts = [x.strip() for x in line.strip().split(',', 2)]
                try:
                    la, lo = float(parts[0]), float(parts[1])
                except (ValueError, IndexError):
                    continue
                if 33 < abs(la) < 40 and 140 < lo < 151:
                    la = -abs(la)      # the minus sign is easily left off, and it went to the other side of the world without a word
                    cams.append((la, lo, parts[2][:80] if len(parts) > 2 else ''))
                    nuser += 1
    cam_report.append('Cameras from your own file: %d' % nuser)
    cgrid = {}
    for la, lo, label in cams:
        gk = (int(la / 0.0005), int(lo / 0.0005))
        if any(hav(p[0], p[1], la, lo) < 25 for dx in (-1, 0, 1) for dy in (-1, 0, 1) for p in cgrid.get((gk[0] + dx, gk[1] + dy), ())):
            continue
        cgrid.setdefault(gk, []).append((la, lo))
        bucket(cell(la, lo))['c'].append([round(la, 5), round(lo, 5), 'C', label])
        ALLCAMS.append([round(la, 5), round(lo, 5)])
        ncam += 1
    cam_report.append('Cameras saved (merged within 25 m): %d' % ncam)
except Exception as e:
    print('Camera step failed (road data is unaffected):', e, flush=True)
    cam_report.append('Camera step failed: %s' % e)

# ---------------- Suburbs: the real boundaries, as a grid of 50 m squares in each data square ----------------
# q: {n: [names], r: [one entry per row from the south: [name number, squares, name number, squares ...] or how many times the row before repeats]}
SG = 200                                   # squares along each side of a 0.1 degree data square
class Bounds(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.out = []
    def area(self, a):
        t = a.tags
        if t.get('boundary') != 'administrative' or t.get('admin_level') not in ('9', '10'):
            return
        nm = (t.get('name') or '').strip()
        if not nm:
            return
        try:
            rings = []
            for o in a.outer_rings():
                rings.append([(n.lat, n.lon) for n in o])
                for q in a.inner_rings(o):
                    rings.append([(n.lat, n.lon) for n in q])
        except Exception:
            return
        size = abs(sum(r_[i][1] * r_[i + 1][0] - r_[i + 1][1] * r_[i][0] for r_ in rings for i in range(len(r_) - 1)))
        self.out.append((size, nm, rings))

SUBROWS, SUBCEN = {}, {}                  # data square -> 200 rows of [(from, to, name)];  name -> a point inside
def suburb_grid():
    t0 = time.time()
    BO = Bounds(); BO.apply_file(BOUNDS, locations=True)
    step = 1.0 / PER_DEG / SG
    BO.out.sort(key=lambda q: -q[0])       # where two overlap, the smaller one is laid on top
    for size, nm, rings in BO.out:
        rows = {}
        for r_ in rings:
            for (la0, lo0), (la1, lo1) in zip(r_, r_[1:]):
                if la0 == la1:
                    continue
                if la0 > la1:
                    la0, lo0, la1, lo1 = la1, lo1, la0, lo0
                i0, i1 = int(math.ceil((la0 + 90) / step - 0.5)), int(math.ceil((la1 + 90) / step - 0.5))
                for i in range(i0, i1):    # rows whose middle this side crosses
                    y = (i + 0.5) * step - 90
                    rows.setdefault(i, []).append(lo0 + (lo1 - lo0) * (y - la0) / (la1 - la0))
        mid = sorted(rows)
        for i in mid:
            xs = sorted(rows[i])
            for a, b in zip(xs[::2], xs[1::2]):
                j0, j1 = int(math.ceil((a + 180) / step - 0.5)), int(math.ceil((b + 180) / step - 0.5))   # squares whose middle is inside
                while j0 < j1:
                    c = j0 // SG
                    e = min(j1, (c + 1) * SG)
                    SUBROWS.setdefault((c, i // SG), {}).setdefault(i % SG, []).append((j0 - c * SG, e - c * SG, nm))
                    j0 = e
        if mid:
            i = mid[len(mid) // 2]; xs = sorted(rows[i])
            SUBCEN.setdefault(nm, []).append(((i + 0.5) * step - 90, (xs[0] + xs[1]) / 2 if len(xs) > 1 else xs[0]))
    print('suburb boundaries', len(BO.out), 'in %.0f s' % (time.time() - t0), flush=True)
    return len(BO.out)

def suburb_at(la, lo):                     # '' where no boundary covers it
    k = cell(la, lo)
    rows = SUBROWS.get(k)
    if not rows:
        return ''
    i, j = int((la + 90) * PER_DEG * SG) % SG, int((lo + 180) * PER_DEG * SG) % SG
    nm = ''
    for a, b, v in rows.get(i, ()):
        if a <= j < b:
            nm = v
    return nm

NSUB = 0
if BOUNDS and os.path.exists(BOUNDS):
    try:
        NSUB = suburb_grid()
        if NSUB < 2000:                    # Victoria has nearly 3,000: something's wrong with the file, so leave the old way in place
            print('Too few suburb boundaries: the nearest name is used instead', flush=True)
            SUBROWS, SUBCEN, NSUB = {}, {}, 0
        for k, rows in SUBROWS.items():
            if k not in cells:
                continue
            names_, out, last = [], [], None
            for i in range(SG):
                line = [-1] * SG
                for a, b, v in rows.get(i, ()):
                    if v not in names_:
                        names_.append(v)
                    line[a:b] = [names_.index(v)] * (b - a)
                run = []
                for v in line:
                    if run and run[-2] == v:
                        run[-1] += 1
                    else:
                        run += [v, 1]
                if run == last:
                    if isinstance(out[-1], int): out[-1] += 1
                    else: out.append(1)
                else:
                    out.append(run); last = run
            if names_:
                cells[k]['q'] = {'n': names_, 'r': out}
    except Exception as e:
        print('Suburb boundary step failed (the nearest name is used instead):', repr(e), flush=True)
        SUBROWS, SUBCEN, NSUB = {}, {}, 0

# ---------------- Freeway exits and whether an on-ramp lets you re-enter ----------------
FW = {'motorway', 'trunk'}
LINKS = {'motorway_link', 'trunk_link'}
RAMPNM = re.compile(r'(?:\b(?:on|off|in|out)[ -]?ramp|\bramp of{0,2})$', re.I)   # some ramps are drawn as motorways: "Hoddle Street Offramp"
def is_link(t):
    hw = t.get('highway')
    return hw in LINKS or (hw in FW and bool(RAMPNM.search(t.get('name') or '')))
FWNAME = re.compile(r'freeway|fwy|ring road|tollway|motorway|expressway|greensborough bypass', re.I)   # trunk roads only count as freeways if named like one

def clean_dest(n):
    n = re.sub(r'[_\s]+', ' ', n or '').strip()
    n = re.sub(r'\bFwy\b', 'Freeway', n)
    m = re.match(r'^.+?\s+(?:in|out)\s*-\s*(.+?)(?:\s+(?:in|out))?\s+ramp(?:\s+off?)?$', n, re.I)
    if m:
        n = m.group(1)
    n = re.sub(r'[\s-]*\b(?:off|on)?[\s-]*ramp(?:\s+off?)?$', '', n, flags=re.I).strip()
    # 1.30: the other ways ramps get named: "Off ramp to Smith St", "Smith St (off ramp)", "Exit 12 Smith St", "Smith St off", "Smith St Exit"
    n = re.sub(r'\s*\((?:on|off|exit)?[\s-]*ramp\)$', '', n, flags=re.I)
    n = re.sub(r'^(?:on|off|exit)[\s-]*ramp\s+(?:to\s+)?', '', n, flags=re.I)
    n = re.sub(r'^exit\s+\d+[a-z]?\s*[-:]?\s*', '', n, flags=re.I)
    n = re.sub(r'(?<!drop)\s+(?:off|exit)$', '', n, flags=re.I).strip()
    if re.match(r'^(rest area|service centre|truck parking)', n, re.I):
        n = n[:1].upper() + n[1:].lower() if n.islower() else n
        n = re.sub(r'^rest area', 'Rest Area', re.sub(r'^service centre', 'Service Centre', n, flags=re.I), flags=re.I)
    return n
class LinkPass(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.links = []
    def way(self, w):
        t = w.tags
        if not is_link(t):
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        if len(pts) < 2:
            return
        if t.get('oneway') == '-1':
            pts.reverse()
        dest = clean_dest((t.get('destination') or t.get('destination:street') or t.get('name') or '').split(';')[0])
        self.links.append({'pts': pts, 'dest': dest})

class NodePass(osmium.SimpleHandler):
    """For the wanted nodes, which roads (and travel bearings) pass through them."""
    def __init__(self, wanted):
        super().__init__()
        self.wanted = wanted
        self.info = {}
    def way(self, w):
        t = w.tags
        hw = 'motorway_link' if is_link(t) else t.get('highway')
        if hw not in CARRD and hw not in LINKS:
            return
        if not any(n.ref in self.wanted for n in w.nodes):
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        name = t.get('name') or ''
        rf = t.get('ref') or ''
        rev = t.get('oneway') == '-1'
        fwd_ok = hw == 'motorway' or (hw == 'trunk' and t.get('oneway') in ('yes', '-1') and bool(FWNAME.search(name)))
        for i, (ref, la, lo) in enumerate(pts):
            if ref not in self.wanted:
                continue
            if i < len(pts) - 1:
                b = brg(la, lo, pts[i + 1][1], pts[i + 1][2])
            else:
                b = brg(pts[i - 1][1], pts[i - 1][2], la, lo)
            if rev:
                b = (b + 180) % 360
            self.info.setdefault(ref, []).append((hw, name, b, fwd_ok, rf))

class FwyPass(osmium.SimpleHandler):
    """The freeways themselves, point to point the way the traffic runs: what's further along the one you've just left."""
    def __init__(self):
        super().__init__()
        self.nx = {}
        self.at = {}
    def way(self, w):
        t = w.tags
        hw = t.get('highway')
        if hw not in FW or is_link(t):
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        ow = t.get('oneway')
        if ow == '-1':
            pts.reverse()
        for r_, la, lo in pts:
            self.at[r_] = (la, lo)
        for a, b in zip(pts, pts[1:]):
            self.nx.setdefault(a[0], []).append(b[0])
            if hw == 'trunk' and ow not in ('yes', '-1'):
                self.nx.setdefault(b[0], []).append(a[0])

nexit = 0
exit_report = []
try:
    LP = LinkPass(); LP.apply_file(SRC, locations=True)
    links = LP.links
    by_start, by_end = {}, {}
    for L in links:
        by_start.setdefault(L['pts'][0][0], []).append(L)
        by_end.setdefault(L['pts'][-1][0], []).append(L)
    wanted = set()
    for L in links:
        wanted.add(L['pts'][0][0]); wanted.add(L['pts'][-1][0])
    NP = NodePass(wanted); NP.apply_file(SRC, locations=True)
    def fw_at(ref):
        return [(n, b, rf) for hw, n, b, ok, rf in NP.info.get(ref, []) if hw in FW and ok and n]
    FP = FwyPass(); FP.apply_file(SRC, locations=True)
    def fwy_ahead(ref, limit=2500):   # every point of the freeway up to that far past here, whatever its name is by then
        dist_, todo = {ref: 0.0}, [ref]
        while todo:
            a = todo.pop()
            for b in FP.nx.get(a, ()):
                q = dist_[a] + hav(*FP.at[a], *FP.at[b])
                if q <= limit and q < dist_.get(b, 1e9):
                    dist_[b] = q
                    todo.append(b)
        return dist_
    def on_road(ref):
        return any(x[0] in CARRD and x[0] != 'motorway' and not x[3] for x in NP.info.get(ref, []))   # a highway like Sydney Rd is a cross road too
    def ramp_ends(L):     # every place an exit can bring you out
        out, seen, todo = [], set(), [L]
        while todo:
            c = todo.pop()
            if id(c) in seen or len(seen) > 40:
                continue
            seen.add(id(c))
            e = c['pts'][-1]
            nxt = [x for x in by_start.get(e[0], []) if x is not c]
            if on_road(e[0]) or not nxt:
                out.append(e)
            for p in c['pts'][1:]:
                todo += [x for x in by_start.get(p[0], []) if x is not c]
        return out
    def fw_reach(L, fname, fref):   # another freeway this exit can put you on, without going out onto a street first
        out, seen, todo = [], set(), [L]
        stay = {n for v in fwy_ahead(L['pts'][0][0]) for hw, n, b, ok, rf in NP.info.get(v, [])}   # where staying on takes you anyway
        while todo:
            c = todo.pop(0)
            if id(c) in seen or len(seen) > 40:
                continue
            seen.add(id(c))
            for p in c['pts'][1:]:
                I = NP.info.get(p[0], [])
                fw = [n for hw, n, b, ok, rf in I if hw == 'motorway' and n and not RC.match(n)]
                if fw:
                    out += [n for hw, n, b, ok, rf in I if hw == 'motorway' and n in fw and n != fname and n not in stay and not (fref and rf == fref)]
                    break
                todo += [x for x in by_start.get(p[0], []) if x is not c] if not on_road(p[0]) else []
        return out[0] if out else ''
    def ramp_starts(L):   # every place you can get onto an on-ramp from
        out, seen, todo = [], set(), [L]
        while todo:
            c = todo.pop()
            if id(c) in seen or len(seen) > 40:
                continue
            seen.add(id(c))
            u = c['pts'][0]
            if any(x[0] == 'motorway' or (x[0] == 'trunk' and x[3]) for x in NP.info.get(u[0], [])):
                continue                       # comes off a freeway: not an on-ramp
            prv = [x for x in by_end.get(u[0], []) if x is not c]
            if on_road(u[0]) or not prv:
                out.append(u)
            for p in c['pts'][:-1]:
                todo += [x for x in by_end.get(p[0], []) if x is not c]
        return out
    joins = {}   # freeway point an on-ramp joins at -> where that ramp can be entered
    for L in links:
        v = L['pts'][-1]
        if fw_at(v[0]) or any(x[0] == 'motorway' for x in NP.info.get(v[0], [])):
            joins.setdefault(v[0], []).extend(ramp_starts(L))
    # A way back on only counts if it's at this interchange: you get onto the on-ramp from the road the exit brought you out on. Before,
    # any on-ramp within 400 m counted, so CityLink's Racecourse Road exit (northbound) said re-entry OK when the only northbound
    # on-ramp is off Mount Alexander Road, one junction further on.
    def roads_at(ref):
        return {n for hw, n, b, ok, rf in NP.info.get(ref, []) if n and hw in CARRD and hw != 'motorway' and not RC.match(n)}
    def same_place(L, ends, u, near=350):
        E, U = set().union(*[roads_at(e[0]) for e in ends]) if ends else set(), roads_at(u[0])
        if not E or not U or E & U or any(hav(u[1], u[2], e[1], e[2]) <= 60 for e in ends):
            return True
        H, D = [(0.0, e[0]) for e in ends], {e[0]: 0.0 for e in ends}   # a different road: only if it's just round the corner
        heapq.heapify(H)
        while H:
            c, a = heapq.heappop(H)
            if a == u[0]:
                return True
            if c > D[a]:
                continue
            for v, m in ROADNX.get(a, ()):
                if c + m <= near and c + m < D.get(v, 1e9):
                    D[v] = c + m
                    heapq.heappush(H, (c + m, v))
        return False
    def reentry(L):
        """Metres from where this exit brings you out to an on-ramp that rejoins the same freeway further along. None if there isn't one."""
        ends, best = ramp_ends(L), None
        for v in fwy_ahead(L['pts'][0][0]):
            for u in joins.get(v, ()):
                for e in ends:
                    if abs(u[1] - e[1]) < 0.006 and abs(u[2] - e[2]) < 0.008:
                        q = hav(u[1], u[2], e[1], e[2])
                        if q <= 400 and (best is None or q < best) and same_place(L, ends, u):
                            best = q
        return best if best is not None else drive_back(L, ends)
    def drive_back(L, ends, limit=1300):
        want = {u[0] for v in fwy_ahead(L['pts'][0][0]) for u in joins.get(v, ()) if same_place(L, ends, u)}
        H, D = [(0.0, e[0]) for e in ends], {e[0]: 0.0 for e in ends}
        heapq.heapify(H)
        while H:
            c, u = heapq.heappop(H)
            if u in want:
                return c
            if c > D[u]:
                continue
            for v, m in ROADNX.get(u, ()):
                if c + m <= limit and c + m < D.get(v, 1e9):
                    D[v] = c + m
                    heapq.heappush(H, (c + m, v))
        return None
    def chain_end(L):
        cur, seen = L, 0
        while seen < 6:
            nxt = [x for x in by_start.get(cur['pts'][-1][0], []) if x is not cur]
            if not nxt or any(x[0] in CARRD for x in NP.info.get(cur['pts'][-1][0], [])):
                break
            cur = nxt[0]; seen += 1
        return cur
    def chain_start(L):
        cur, seen = L, 0
        while seen < 6:
            prv = [x for x in by_end.get(cur['pts'][0][0], []) if x is not cur]
            if not prv or any(x[0] in CARRD for x in NP.info.get(cur['pts'][0][0], [])):
                break
            cur = prv[0]; seen += 1
        return cur
    # on-ramps: ramp start (on a cross road) -> where it joins a freeway
    entries = []
    for L in links:
        v = L['pts'][-1]
        f = fw_at(v[0])
        if not f:
            continue
        first = chain_start(L)
        u = first['pts'][0]
        if any(x[0] == 'motorway' for x in NP.info.get(u[0], [])):
            continue                       # starts on a motorway: an exit running into another ramp, not an on-ramp
        entries.append((u[1], u[2], v[1], v[2], f[0][1], f[0][0], f[0][2], u[0]))
    done = {}
    for L in links:
        s = L['pts'][0]
        f = fw_at(s[0])
        if not f:
            continue
        fname, fb, fref = f[0]
        last = chain_end(L)
        t = last['pts'][-1]
        info = NP.info.get(t[0], [])
        cross, leads = '', False
        others = [(hw, n) for hw, n, b, ok, rf in info if hw in CARRD and n and n != fname and not RC.match(n)]
        fwo = [n for hw, n, b, ok, rf in info if hw == 'motorway' and n and n != fname and not (fref and rf == fref)]
        if fwo:
            cross, leads = fwo[0], True
        elif any((n == fname or (fref and rf == fref)) for hw, n, b, ok, rf in info if hw in FW and ok):
            continue                       # ramp that just rejoins the same freeway
        elif others:
            rank = {'motorway': 5, 'trunk': 4, 'primary': 3, 'secondary': 2, 'tertiary': 1}
            others.sort(key=lambda x: -rank.get(x[0], 0))
            cross = others[0][1]
        else:
            alt = [({'trunk': 4, 'primary': 3, 'secondary': 2, 'tertiary': 1}.get(hw, 0), n) for e in ramp_ends(L) for hw, n, b, ok, rf in NP.info.get(e[0], [])
                   if hw in CARRD and hw != 'motorway' and not ok and n and n != fname and not RC.match(n)]
            cross = max(alt)[1] if alt else next((q for q in (last['dest'], L['dest']) if q and q != fname), '')
        also = '' if leads else fw_reach(L, fname, fref)
        reent = -1
        if leads:
            reent = -2
        else:
            best, ends_ = None, ramp_ends(L)
            for ula, ulo, vla, vlo, vb, vn, vref, uid in entries:
                if vn != fname and not (fref and vref == fref):
                    continue
                if abs(ula - t[1]) > 0.006 or abs(ulo - t[2]) > 0.008:
                    continue
                du = hav(t[1], t[2], ula, ulo)
                if du > 400:
                    continue
                dv = hav(s[1], s[2], vla, vlo)
                if dv > 1500 or abs(diff(brg(s[1], s[2], vla, vlo), fb)) > 70 or abs(diff(vb, fb)) > 60:
                    continue
                if (best is None or du < best) and same_place(L, ends_, (uid, ula, ulo)):
                    best = du
            if best is None:
                best = reentry(L)   # the freeway has changed its name by then, or the ramps fork
            if best is not None:
                reent = int(round(best / 10.0) * 10)
            if also and also != cross:
                cross = also + ' / ' + cross if cross else also
                if reent == -1:
                    reent = -2
        key = (round(s[1], 4), round(s[2], 4))
        if key in done:                    # two ramps leave from the same spot (one each way): the better-known one is kept
            old = done[key]
            if (reent >= 0 and old[4] == -1) or (old[4] == -1 and reent == -2) or (cross and not old[3]):
                old[3], old[4] = cross or old[3], reent if reent != -1 else old[4]
            continue
        ent = [round(s[1], 5), round(s[2], 5), int(round(fb)), cross, reent, fname]
        done[key] = ent
        bucket(cell(s[1], s[2]))['x'].append(ent)
        nexit += 1
        exit_report.append('%s | exit to %s | %s' % (fname, cross or '?', 'leads to freeway' if reent == -2 else ('on-ramp %d m' % reent if reent >= 0 else 'NO RE-ENTRY')))
except Exception as e:
    print('Exit step failed (road data is unaffected):', e, flush=True)
    exit_report.append('Exit step failed: %s' % e)

# ---------------- Traffic lights: [lat, lon] at intersections, [lat, lon, 1] for pedestrian lights ----------------
# OpenStreetMap has one point per approach or per crossing leg, so points are merged. Pedestrian lights are recognised
# by their tags (highway=crossing or traffic_signals, with crossing=traffic_signals / crossing:signals=yes). The same
# tags are also used on the crossing legs of ordinary signalled intersections, so those are folded into the intersection.
class Sig(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
    def node(self, n):
        t = n.tags
        main = t.get('highway') == 'traffic_signals'
        ped = (t.get('crossing') == 'traffic_signals' or t.get('crossing:signals') == 'yes'
               or t.get('traffic_signals') in ('pedestrian_crossing', 'pedestrian', 'crossing'))
        if (main or ped) and n.location.valid():
            self.pts.append((n.id, n.location.lat, n.location.lon, ped))

class SigRoads(osmium.SimpleHandler):
    """Names of the roads through each signal point."""
    def __init__(self, ids):
        super().__init__()
        self.names = {i: set() for i in ids}
    def way(self, w):
        if w.tags.get('highway') not in CARRD:
            return
        nm = w.tags.get('name')
        if nm:
            for n in w.nodes:
                if n.ref in self.names:
                    self.names[n.ref].add(norm_road(nm))

class Near:
    """Points on a coarse grid, to find the ones within r metres (r up to about 60)."""
    def __init__(self):
        self.g = {}
    def add(self, la, lo, v):
        self.g.setdefault((int(la / 0.0008), int(lo / 0.0008)), []).append((la, lo, v))
    def find(self, la, lo, r):
        a, b = int(la / 0.0008), int(lo / 0.0008)
        return [q for i in (-1, 0, 1) for k in (-1, 0, 1) for q in self.g.get((a + i, b + k), ()) if hav(q[0], q[1], la, lo) < r]

class SigPaths(osmium.SimpleHandler):
    """Which signal points have a footpath or a driveway through them."""
    def __init__(self, ids):
        super().__init__()
        self.ids, self.foot, self.drive = set(ids), set(), set()
    def way(self, w):
        hw = w.tags.get('highway')
        to = self.foot if hw in ('footway', 'cycleway', 'path', 'pedestrian') else self.drive if hw in ('service', 'track') else None
        if to is not None:
            for n in w.nodes:
                if n.ref in self.ids:
                    to.add(n.ref)

class NearLights(osmium.SimpleHandler):
    """Which lone lights have another road joining within 40 m, and the road points near them (to look for driveways at)."""
    def __init__(self, lone, names):
        super().__init__()
        self.lone, self.names, self.at, self.road, self.seen = lone, names, {}, set(), set()
    def way(self, w):
        hw = w.tags.get('highway') or ''
        if hw not in CARRD and not hw.endswith('_link') and hw not in LANES:
            return
        nm = norm_road(w.tags.get('name') or '')
        for n in w.nodes:
            try:
                la, lo = n.lat, n.lon
            except Exception:
                continue
            for q in self.lone.find(la, lo, 40):
                self.seen.add(q[2])
                self.at.setdefault(n.ref, set()).add(q[2])
                if nm not in self.names[q[2]] or hw.endswith('_link'):
                    self.road.add(q[2])

nsig = nped = 0
if SIGNALS:
    S = Sig(); S.apply_file(SIGNALS)
    R = SigRoads([p[0] for p in S.pts]); R.apply_file(SRC)
    if PATHS and os.path.exists(PATHS):
        SP = SigPaths([p[0] for p in S.pts]); SP.apply_file(PATHS)
        S.pts = [(i, la, lo, ped or (i in SP.foot and i not in SP.drive and len(R.names[i]) < 2)) for i, la, lo, ped in S.pts]
        print('signal points with a footpath through them', len(SP.foot), 'a driveway', len(SP.drive), flush=True)
        # Lights with no other road or driveway within 40 m can't be an intersection: they're pedestrian lights without the tag
        lone = Near()
        for i, la, lo, ped in S.pts:
            if not ped and len(R.names[i]) < 2:
                lone.add(la, lo, i)
        NL = NearLights(lone, R.names); NL.apply_file(SRC, locations=True)
        SP2 = SigPaths(NL.at.keys()); SP2.apply_file(PATHS)
        joined = set(NL.road)
        for ref in SP2.drive:
            joined.update(NL.at[ref])
        S.pts = [(i, la, lo, ped or (i in NL.seen and not any(q[2] in joined for q in lone.find(la, lo, 45)))) for i, la, lo, ped in S.pts]
        print('lights with nothing joining within 40 m (pedestrian)', sum(1 for i in NL.seen if i not in joined), flush=True)
    MJ = Near()
    for r_, ns in A.major.items():
        if r_ in B.coords and len({norm_road(x) for x in ns}) > 1:
            MJ.add(B.coords[r_][0], B.coords[r_][1], None)
    junction, legs = Near(), []
    for nid, la, lo, ped in S.pts:
        if ped and len(R.names[nid]) < 2:
            legs.append((nid, la, lo))          # a crossing on one road: decided below
            continue
        if junction.find(la, lo, 25):
            continue
        junction.add(la, lo, None)
        bucket(cell(la, lo))['t'].append([round(la, 5), round(lo, 5)])
        nsig += 1
    left, near = [q for q in legs if not junction.find(q[1], q[2], 45)], Near()   # the rest belong to those intersections
    for nid, la, lo in left:
        near.add(la, lo, nid)
    used = set()
    for nid, la, lo in left:
        if nid in used:
            continue
        group, todo = [], [(la, lo, nid)]       # everything linked by steps of up to 45 m: all legs of one crossing point
        used.add(nid)
        while todo:
            q = todo.pop()
            group.append(q)
            for x in near.find(q[0], q[1], 45):
                if x[2] not in used:
                    used.add(x[2])
                    todo.append(x)
        roads = set().union(*[R.names[q[2]] for q in group])
        cla, clo = sum(q[0] for q in group) / len(group), sum(q[1] for q in group) / len(group)
        if len(roads) >= 2 or MJ.find(cla, clo, 20):   # crossings on two different roads, or right where two main roads meet: an intersection mapped only by its legs
            bucket(cell(cla, clo))['t'].append([round(cla, 5), round(clo, 5)])
            nsig += 1
        else:
            bucket(cell(cla, clo))['t'].append([round(cla, 5), round(clo, 5), 1])
            nped += 1
print('intersection lights', nsig, 'pedestrian lights', nped, flush=True)

# ---------------- State view (data/wide.json): every main road and town in Victoria, simplified for the zoomed-out map ----------------
# r: [class, [lat, lon, steps...]] in 1/10000 degree; class 3 freeway, 2 and 1 highways, 0 other main roads, 4 minor through roads
# n: [name, length in km, line] for names along highways;  t: towns
def join_lines(pieces):
    """Joins pieces that meet end to end, carrying straight on where there's a choice."""
    ends, used, out = {}, [False] * len(pieces), []
    for i, p in enumerate(pieces):
        ends.setdefault(p[0], []).append(i)
        ends.setdefault(p[-1], []).append(i)
    def grow(line):
        while True:
            e, a = line[-1], brg(line[-2][0], line[-2][1], line[-1][0], line[-1][1])
            best = None
            for i in ends.get(e, ()):
                if used[i]:
                    continue
                p = pieces[i]
                rev = p[0] != e
                q = p[-2] if rev else p[1]
                d = abs(diff(brg(e[0], e[1], q[0], q[1]), a))
                if d < 60 and (best is None or d < best[0]):
                    best = (d, i, rev)
            if best is None:
                return
            used[best[1]] = True
            p = pieces[best[1]]
            line.extend(p[::-1][1:] if best[2] else p[1:])
    for i, p in enumerate(pieces):
        if used[i]:
            continue
        used[i] = True
        line = list(p)
        grow(line)
        line.reverse()
        grow(line)
        out.append(line)
    return out

def simplify(line, tol):
    """Drops points that sit within tol metres of a straight line between the ones kept."""
    ky = 111320.0
    kx = ky * math.cos(math.radians(line[0][0]))
    keep, stack = {0, len(line) - 1}, [(0, len(line) - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        ax, ay = line[i][1] * kx, line[i][0] * ky
        dx, dy = line[j][1] * kx - ax, line[j][0] * ky - ay
        l2, far, at = dx * dx + dy * dy, tol, -1
        for k in range(i + 1, j):
            px, py = line[k][1] * kx - ax, line[k][0] * ky - ay
            t = max(0.0, min(1.0, (px * dx + py * dy) / l2)) if l2 else 0.0
            d = math.hypot(px - t * dx, py - t * dy)
            if d > far:
                far, at = d, k
        if at >= 0:
            keep.add(at)
            stack += [(i, at), (at, j)]
    return [line[k] for k in sorted(keep)]

def pack(line):
    q = [(int(round(a * 1e4)), int(round(o * 1e4))) for a, o in line]
    out = [q[0][0], q[0][1]]
    for i in range(1, len(q)):
        if q[i] != q[i - 1]:
            out += [q[i][0] - q[i - 1][0], q[i][1] - q[i - 1][1]]
    return out

wide, wide_ok = {'r': [], 'n': [], 't': TOWNS}, False
try:
    by_class, by_name = {}, {}
    for cls, name, flat, sp in B.lines:
        pts = [(flat[i], flat[i + 1]) for i in range(0, len(flat), 2)]
        by_class.setdefault(cls, []).append(pts)
        if name and cls >= 1:
            by_name.setdefault(name, []).append(pts)
    for name, flat, tert, sp, kind in B.minor:
        if tert:
            by_class.setdefault(4, []).append([(flat[i], flat[i + 1]) for i in range(0, len(flat), 2)])
    def km(line):
        return sum(hav(line[i - 1][0], line[i - 1][1], line[i][0], line[i][1]) for i in range(1, len(line))) / 1000.0
    for cls, pieces in by_class.items():
        for line in join_lines(pieces):
            if km(line) < (0.4 if cls == 4 else 0.12):
                continue
            q = pack(simplify(line, 45))
            if len(q) >= 4:
                wide['r'].append([cls, q])
    for name, pieces in by_name.items():
        for line in join_lines(pieces):
            n = km(line)
            if n >= 12:
                q = pack(simplify(line, 160))
                if len(q) >= 4:
                    wide['n'].append([name, int(round(n)), q])
    wide_ok = True
except Exception as e:
    print('State view step failed (road data is unaffected):', e, flush=True)

# ---------------- Places for the search: shops, food, parks, schools... (data/places.json) and the outlines of the
# bigger ones (data/shapes.json, only opened when you pick one). Everything is searched on the phone.
PCAT = {
 'amenity': {'fast_food': 'Fast food', 'cafe': 'Cafe', 'restaurant': 'Restaurant', 'food_court': 'Food court', 'ice_cream': 'Ice cream', 'pub': 'Pub', 'bar': 'Bar', 'biergarten': 'Bar',
   'fuel': 'Petrol station', 'charging_station': 'EV charger', 'car_wash': 'Car wash', 'car_rental': 'Car hire', 'vehicle_inspection': 'Mechanic', 'pharmacy': 'Pharmacy', 'hospital': 'Hospital',
   'clinic': 'Medical centre', 'doctors': 'Medical centre', 'dentist': 'Dentist', 'veterinary': 'Vet', 'police': 'Police station', 'fire_station': 'Fire station', 'ambulance_station': 'Ambulance station',
   'courthouse': 'Court', 'townhall': 'Town hall', 'community_centre': 'Community centre', 'library': 'Library', 'school': 'School', 'kindergarten': 'Kindergarten', 'childcare': 'Childcare',
   'university': 'University', 'college': 'College', 'bank': 'Bank', 'atm': 'ATM', 'post_office': 'Post office', 'toilets': 'Toilets', 'place_of_worship': 'Church', 'cinema': 'Cinema', 'theatre': 'Theatre',
   'nightclub': 'Bar', 'marketplace': 'Market', 'bbq': 'BBQ', 'parking': 'Car park', 'recycling': 'Recycling', 'waste_transfer_station': 'Tip', 'social_facility': 'Community service',
   'prison': 'Prison', 'grave_yard': 'Cemetery', 'crematorium': 'Cemetery', 'arts_centre': 'Arts centre', 'boat_rental': 'Boat hire', 'animal_shelter': 'Animal shelter', 'events_venue': 'Venue'},
 'shop': {'supermarket': 'Supermarket', 'convenience': 'Convenience store', 'bakery': 'Bakery', 'butcher': 'Butcher', 'greengrocer': 'Fruit shop', 'chemist': 'Pharmacy', 'hardware': 'Hardware store',
   'doityourself': 'Hardware store', 'trade': 'Hardware store', 'mall': 'Shopping centre', 'department_store': 'Department store', 'variety_store': 'Discount store', 'clothes': 'Clothes shop', 'shoes': 'Shoe shop',
   'bicycle': 'Bike shop', 'motorcycle': 'Motorcycle shop', 'car': 'Car dealer', 'car_repair': 'Mechanic', 'car_parts': 'Car parts', 'tyres': 'Tyre shop', 'outdoor': 'Outdoor shop', 'fishing': 'Fishing shop',
   'sports': 'Sports shop', 'pet': 'Pet shop', 'alcohol': 'Bottle shop', 'wine': 'Bottle shop', 'beverages': 'Bottle shop', 'hairdresser': 'Hairdresser', 'beauty': 'Beauty salon', 'electronics': 'Electronics shop',
   'computer': 'Electronics shop', 'mobile_phone': 'Phone shop', 'florist': 'Florist', 'books': 'Book shop', 'newsagent': 'Newsagent', 'garden_centre': 'Plant nursery', 'furniture': 'Furniture shop',
   'optician': 'Optometrist', 'laundry': 'Laundromat', 'dry_cleaning': 'Dry cleaner', 'tattoo': 'Tattooist', 'video_games': 'Game shop', 'games': 'Game shop', 'toys': 'Toy shop', 'charity': 'Op shop', 'second_hand': 'Op shop',
   'deli': 'Deli', 'confectionery': 'Sweets', 'travel_agency': 'Travel agent', 'camera': 'Camera shop', 'photo': 'Camera shop', 'music': 'Music shop', 'musical_instrument': 'Music shop', 'jewelry': 'Jeweller', 'storage_rental': 'Storage'},
 'leisure': {'park': 'Park', 'playground': 'Playground', 'sports_centre': 'Sports centre', 'fitness_centre': 'Gym', 'swimming_pool': 'Swimming pool', 'water_park': 'Swimming pool', 'golf_course': 'Golf course', 'garden': 'Garden',
   'nature_reserve': 'Reserve', 'stadium': 'Stadium', 'dog_park': 'Dog park', 'pitch': 'Sports ground', 'marina': 'Marina', 'track': 'Sports ground', 'bowling_alley': 'Bowling', 'ice_rink': 'Ice rink', 'slipway': 'Boat ramp',
   'miniature_golf': 'Mini golf', 'amusement_arcade': 'Arcade', 'fishing': 'Fishing spot'},
 'tourism': {'attraction': 'Attraction', 'museum': 'Museum', 'gallery': 'Gallery', 'viewpoint': 'Lookout', 'camp_site': 'Camping', 'caravan_site': 'Caravan park', 'hotel': 'Hotel', 'motel': 'Motel', 'hostel': 'Hostel',
   'guest_house': 'Guest house', 'apartment': 'Apartments', 'picnic_site': 'Picnic area', 'zoo': 'Zoo', 'theme_park': 'Theme park', 'wine_cellar': 'Winery'},
 'railway': {'station': 'Train station'}, 'natural': {'beach': 'Beach', 'peak': 'Mountain', 'cave_entrance': 'Cave'}, 'waterway': {'waterfall': 'Waterfall'},
 'boundary': {'national_park': 'National park'}, 'landuse': {'recreation_ground': 'Sports ground', 'cemetery': 'Cemetery', 'winter_sports': 'Ski field'}, 'craft': {'winery': 'Winery', 'brewery': 'Brewery'},
 'healthcare': {'laboratory': 'Pathology', 'physiotherapist': 'Physio', 'psychotherapist': 'Counsellor', 'blood_donation': 'Blood donation'}, 'aeroway': {'aerodrome': 'Airport'}, 'office': {'government': 'Government office'},
}
# a sports pitch by the sport played on it, so "skate park" and "basketball court" can be found
SPORT = [('skateboard', 'Skate park'), ('skateboarding', 'Skate park'), ('australian_football', 'Footy oval'), ('soccer', 'Soccer pitch'), ('futsal', 'Futsal court'), ('basketball', 'Basketball court'),
         ('netball', 'Netball court'), ('tennis', 'Tennis court'), ('cricket_nets', 'Cricket nets'), ('cricket', 'Cricket ground'),
         ('bowls', 'Bowls club'), ('bmx', 'BMX track')]
COURTS = {'Skate park', 'BMX track', 'Footy oval', 'Soccer pitch', 'Futsal court', 'Basketball court', 'Cricket nets'}      # listed even without a name (not tennis: most unnamed ones are in back yards)
UNNAMED_OK = COURTS | {'Toilets', 'Playground', 'EV charger', 'BBQ', 'Dog park', 'ATM', 'Boat ramp', 'Picnic area'}      # worth finding even without a name
SHAPED = {'Park', 'Reserve', 'Garden', 'Golf course', 'Sports ground', 'Shopping centre', 'School', 'Hospital', 'University', 'College', 'National park', 'Cemetery', 'Zoo', 'Theme park', 'Stadium', 'Dog park', 'Airport', 'Racecourse', 'Sports centre'}

def pcat(t):
    for key in ('amenity', 'shop', 'tourism', 'leisure', 'railway', 'healthcare', 'craft', 'natural', 'waterway', 'boundary', 'landuse', 'aeroway', 'office'):
        v = t.get(key)
        if not v:
            continue
        c = PCAT[key].get(v)
        if c:
            return c
        if key == 'shop' and v not in ('vacant', 'no'):
            return 'Shop'
    return None

class Pois(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.out = []      # name, category, lat, lon, address, suburb, outline or None
    def take(self, t):
        c = pcat(t)
        if c and t.get('sport'):
            sp = t.get('sport').replace(' ', '').split(';')
            if 'horse_racing' in sp and t.get('name'):
                c = 'Racecourse'
            elif t.get('leisure') == 'pitch':
                c = next((v for k, v in SPORT if k in sp), c)
            elif t.get('leisure') == 'sports_centre' and len(sp) == 1:
                c = {'tennis': 'Tennis court', 'bowls': 'Bowls club', 'skateboard': 'Skate park', 'bmx': 'BMX track'}.get(sp[0], c)
        if not c or t.get('access') == 'private' and (c in COURTS or c in ('Swimming pool', 'Car park', 'Toilets', 'Playground', 'EV charger', 'Tennis court')) or t.get('disused') == 'yes':
            return None
        if c == 'Church':
            c = {'christian': 'Church', 'muslim': 'Mosque', 'jewish': 'Synagogue', 'buddhist': 'Temple', 'hindu': 'Temple', 'sikh': 'Temple'}.get(t.get('religion'), 'Place of worship')
        nm = (t.get('name') or t.get('brand') or t.get('operator') or '').strip()
        if t.get('leisure') and re.fullmatch(r'((court|pitch|oval|field|ground)s? *(no\.?)?|#)? *[0-9]+[a-z]?', nm, re.I):
            nm = ''        # "Court 3" is no use in a list
        if not nm and c not in UNNAMED_OK:
            return None
        st = (t.get('addr:street') or '').strip()
        ad = ((t.get('addr:housenumber') or '').strip() + ' ' + st).strip() if st else ''
        return nm[:70], c, ad[:60], (t.get('addr:suburb') or t.get('addr:city') or '').strip()
    def node(self, n):
        r = self.take(n.tags)
        if r and n.location.valid():
            self.out.append((r[0], r[1], n.location.lat, n.location.lon, r[2], r[3], None))
    def area(self, a):   # closed ways and multipolygons
        r = self.take(a.tags)
        if not r:
            return
        try:
            rings = [[(n.lat, n.lon) for n in o] for o in a.outer_rings()]
        except Exception:
            return
        rings = [q for q in rings if len(q) >= 4]
        if not rings:
            return
        big = max(rings, key=ring_area)
        la, lo = middle(big)
        self.out.append((r[0], r[1], la, lo, r[2], r[3], rings if r[1] in SHAPED and ring_area(big) > 1500 else None))

def ring_area(g):   # square metres
    k = math.cos(g[0][0] * math.pi / 180) * 111320
    return abs(sum((g[i - 1][1] - g[0][1]) * k * (g[i][0] - g[0][0]) * 111320 - (g[i][1] - g[0][1]) * k * (g[i - 1][0] - g[0][0]) * 111320 for i in range(1, len(g)))) / 2

def middle(g):   # centre of gravity of the outline
    x = y = s = 0.0
    a0, o0 = g[0]
    for i in range(1, len(g)):
        ax, ay, bx, by = g[i - 1][1] - o0, g[i - 1][0] - a0, g[i][1] - o0, g[i][0] - a0
        c = ax * by - bx * ay
        s += c; x += (ax + bx) * c; y += (ay + by) * c
    if abs(s) < 1e-14:
        return sum(q[0] for q in g) / len(g), sum(q[1] for q in g) / len(g)
    return a0 + y / (3 * s), o0 + x / (3 * s)

def thin(g, tol):   # drop points that hardly change the outline (tol in metres), keeping it closed
    k = math.cos(g[0][0] * math.pi / 180) * 111320
    P_ = [(q[1] * k, q[0] * 111320) for q in g]
    keep = {0, len(g) - 1, len(g) // 2}
    st = [(0, len(g) // 2), (len(g) // 2, len(g) - 1)]
    while st:
        a, c = st.pop()
        ax, ay = P_[a]; dx, dy = P_[c][0] - ax, P_[c][1] - ay; L = math.hypot(dx, dy)
        m, md = -1, tol
        for i in range(a + 1, c):
            d = abs((P_[i][0] - ax) * dy - (P_[i][1] - ay) * dx) / L if L > 0.1 else math.hypot(P_[i][0] - ax, P_[i][1] - ay)
            if d > md:
                m, md = i, d
        if m > 0:
            keep.add(m); st += [(a, m), (m, c)]
    return [g[i] for i in sorted(keep)]

places_out = shapes_out = None
if POIS and os.path.exists(POIS):
    try:
        t0 = time.time()
        PO = Pois(); PO.apply_file(POIS, locations=True)
        sub = [(la, lo, nm) for k in cells.values() for la, lo, nm in k['p']]
        subs, sgrid = [], {}
        for la, lo, nm in sub:
            subs.append([nm, int(round((la + 39.3) * 1e4)), int(round((lo - 140.9) * 1e4))])
            sgrid.setdefault((int(la * 10), int(lo * 10)), []).append((la, lo, len(subs) - 1))
        for nm, l_ in SUBCEN.items():           # suburbs with a boundary but no name-point of their own
            for la, lo in l_:
                if not any(q[2] < len(subs) and subs[q[2]][0] == nm for i in (-1, 0, 1) for j in (-1, 0, 1) for q in sgrid.get((int(la * 10) + i, int(lo * 10) + j), ())):
                    subs.append([nm, int(round((la + 39.3) * 1e4)), int(round((lo - 140.9) * 1e4))])
                    sgrid.setdefault((int(la * 10), int(lo * 10)), []).append((la, lo, len(subs) - 1))
        def suburb(la, lo, want):
            best, bd, near = -1, 1e9, []
            want = want or suburb_at(la, lo).lower()
            for r in (1, 3):
                for i in range(-r, r + 1):
                    for j in range(-r, r + 1):
                        near += sgrid.get((int(la * 10) + i, int(lo * 10) + j), [])
                if near:
                    break
            k = math.cos(la * math.pi / 180)
            for a, o, ix in near:
                d = (a - la) ** 2 + ((o - lo) * k) ** 2
                if want and subs[ix][0].lower() == want and d < 0.008:
                    return ix        # the address says which suburb it's in
                if d < bd:
                    best, bd = ix, d
            return best
        names, nidx, cats, cidx, addr, aidx, flat, shp, seen = [], {}, [], {}, [], {}, [], {}, {}
        def ix(L, D, v):
            if v not in D:
                D[v] = len(L); L.append(v)
            return D[v]
        # areas first, so a shop mapped as both a building and a point keeps its outline and appears once
        PO.out.sort(key=lambda q: (q[6] is None, q[0]))
        n = 0
        for nm, c, la, lo, ad, sb, rings in PO.out:
            k = (nm, c, int(la * 1000), int(lo * 1000))
            if any((nm, c, k[2] + i, k[3] + j) in seen and hav(la, lo, *seen[(nm, c, k[2] + i, k[3] + j)]) < (90 if nm or c in COURTS else 25) for i in (-1, 0, 1) for j in (-1, 0, 1)):
                continue
            seen[k] = (la, lo)
            flat += [ix(names, nidx, nm), ix(cats, cidx, c), int(round((la + 39.3) * 1e5)), int(round((lo - 140.9) * 1e5)), suburb(la, lo, sb.lower()), ix(addr, aidx, ad) if ad else -1]
            if rings:
                gs = []
                for g in sorted(rings, key=ring_area, reverse=True)[:4]:
                    A = ring_area(g)
                    if A < 1500:
                        continue
                    t = thin(g, 5 if A < 5e4 else 12 if A < 1e6 else 45 if A < 5e7 else 150)
                    out, pa, po = [], 0, 0
                    for q in t:
                        a, o = int(round((q[0] + 39.3) * 1e5)), int(round((q[1] - 140.9) * 1e5))
                        out += [a - pa, o - po]; pa, po = a, o
                    if len(out) >= 8:
                        gs.append(out)
                if gs:
                    shp[n] = gs
            n += 1
        places_out = json.dumps({'n': names, 'c': cats, 'a': addr, 's': subs, 'p': flat}, separators=(',', ':'), ensure_ascii=False)
        shapes_out = json.dumps(shp, separators=(',', ':'))
        print('search places', n, 'names', len(names), 'outlines', len(shp), 'MB %.1f + %.1f' % (len(places_out.encode()) / 1e6, len(shapes_out) / 1e6), 'in %.0f s' % (time.time() - t0), flush=True)
        print('  ' + ', '.join('%s %d' % kv for kv in collections.Counter(cats[flat[i + 1]] for i in range(0, len(flat), 6)).most_common(25)), flush=True)
    except Exception as e:
        print('Place search step failed (road data is unaffected):', repr(e), flush=True)

# ---------------- Safety check: never replace good data with a half-empty build ----------------
COUNTS = {'cells': len(cells), 'main roads': sum(len(c['m']) for c in cells.values()), 'streets': sum(len(c['s']) for c in cells.values()),
          'lights': sum(len(c['t']) for c in cells.values()), 'roundabouts': sum(len(c['r']) for c in cells.values()), 'cameras': sum(len(c['c']) for c in cells.values()),
          'suburbs': sum(len(c['p']) for c in cells.values())}
COUNTS.update({'suburb squares': sum(1 for c in cells.values() if 'q' in c), 'exits': nexit, 'ramps': len(B.ramps), 'junctions': njunc, 'pedestrian lights': nped})
if places_out:
    COUNTS['search places'] = n
def old_counts():
    try:
        with open(os.path.join(OUT, 'meta.json')) as f:
            m = json.load(f)
        if m.get('counts'):
            return m['counts']
        c = {k: 0 for k in ('cells', 'main roads', 'streets', 'lights', 'roundabouts', 'cameras', 'suburbs')}    # data from before 1.16: count it
        c['cells'] = len(m['cells'])
        for k in m['cells']:
            with open(os.path.join(OUT, 'c', k + '.json'), encoding='utf-8') as f:
                d = json.load(f)
            for nm, key in (('main roads', 'm'), ('streets', 's'), ('lights', 't'), ('roundabouts', 'r'), ('cameras', 'c'), ('suburbs', 'p')):
                c[nm] += len(d.get(key, []))
        return c
    except Exception:
        return {}
OLD = old_counts()
print('counts now ', COUNTS, flush=True)
print('counts last', OLD, flush=True)
short_ = ['%s %d -> %d' % (k, OLD[k], COUNTS.get(k, 0)) for k in OLD if OLD[k] >= 50 and COUNTS.get(k, 0) < (0.5 if k == 'cameras' else 0.7 if k in ('search places', 'pedestrian lights') else 0.88) * OLD[k]]
if short_ and os.environ.get('FORCE_DATA') != '1':
    print('STOPPED: the new data is missing too much, so last month\'s data stays: ' + '; '.join(short_), flush=True)
    sys.exit(1)

try:                    # last month's state view, in case this month's went wrong: a half-empty one used to go out over it
    with open(os.path.join(OUT, 'wide.json'), encoding='utf-8') as f:
        OLDW = json.load(f)
except Exception:
    OLDW = None
if OLDW and (not wide_ok or len(wide['r']) < 0.7 * len(OLDW['r']) or len(wide['n']) < 0.7 * len(OLDW['n'])) and os.environ.get('FORCE_DATA') != '1':
    print('State view: this month\'s is incomplete (roads %d, last month %d), so last month\'s stays' % (len(wide['r']), len(OLDW['r'])), flush=True)
    wide = OLDW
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
with open(os.path.join(OUT, 'exits_report.txt'), 'w', encoding='utf-8') as f:
    f.write('\n'.join(exit_report))
for nm_, rep_ in (('speed_report.txt', speed_report), ('names_report.txt', name_report)):
    if rep_:
        with open(os.path.join(OUT, nm_), 'w', encoding='utf-8') as f:
            f.write('\n'.join(rep_))
with open(os.path.join(OUT, 'cams.json'), 'w') as f:
    json.dump(ALLCAMS, f, separators=(',', ':'))
ws = json.dumps(wide, separators=(',', ':'), ensure_ascii=False)
with open(os.path.join(OUT, 'wide.json'), 'w', encoding='utf-8') as f:
    f.write(ws)
print('state view: roads', len(wide['r']), 'road names', len(wide['n']), 'towns', len(wide['t']), 'MB %.2f' % (len(ws.encode('utf-8')) / 1e6), flush=True)
for nm_, txt_ in (('places.json', places_out), ('shapes.json', shapes_out)):
    if txt_:
        with open(os.path.join(OUT, nm_), 'w', encoding='utf-8') as f:
            f.write(txt_)
meta = {'version': int(time.time()), 'cells': sorted(keys), 'counts': COUNTS}
if places_out:
    meta['places'] = 1
with open(os.path.join(OUT, 'meta.json'), 'w') as f:
    json.dump(meta, f, separators=(',', ':'))
print('cells', len(keys), 'junctions', njunc, 'gaps', ngap, 'traffic lights', nsig, 'cameras', ncam, 'exits', nexit, 'MB raw %.1f' % (total / 1e6), flush=True)
