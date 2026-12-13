"""
SHKRDR intelligence layer
Author: Billy Orellana

1. Sanctions and screening lists (free, public):
   - US Consolidated Screening List (Commerce Entity List, OFAC SDN and non-SDN, State ITAR debarred, and others)
   - OpenSanctions "Consolidated Sanctions" collection (US, EU, UK, UN and 100+ other lists;
     free for non-commercial use, a license is needed for business use)
2. Machine-learned name matching: a small logistic-regression model trained on name pairs from the
   lists themselves (each target's own aliases are positive examples), used for aliases and screening.
   Every score comes with the features that drove it, so a match can be explained in a briefing.
3. Suggested links (link prediction): companies that share several counterparties but have no
   recorded link to each other. Suggestions only, never added as facts.
4. Watch flags: "pay attention to this" signals, not conclusions.

Runs offline once the lists are downloaded. Pure Python, no extra packages.
"""
import csv
import io
import json
import math
import os
import random
import re
import sqlite3
import urllib.request
from collections import Counter, defaultdict

CSL_URL = "https://data.trade.gov/downloadable_consolidated_screening_list/v1/consolidated.csv"
OS_URL = "https://data.opensanctions.org/datasets/latest/sanctions/targets.simple.csv"
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
CONCERN_WORDS = ("china", "hong kong", "macau", "russia", "iran", "north korea", "dprk", "belarus", "syria", "cuba", "venezuela", "myanmar")
CONCERN_COUNTRIES = {"cn", "china", "ru", "russia", "ir", "iran", "kp", "north korea", "by", "belarus",
                     "sy", "syria", "cu", "cuba", "ve", "venezuela", "mm", "myanmar"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sanctions(id TEXT PRIMARY KEY, name TEXT, list TEXT, programs TEXT, country TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS sanction_names(sid TEXT, name TEXT, norm TEXT);
CREATE INDEX IF NOT EXISTS ix_sn_norm ON sanction_names(norm);
CREATE TABLE IF NOT EXISTS sanction_tokens(token TEXT, sid TEXT, name TEXT);
CREATE INDEX IF NOT EXISTS ix_st_tok ON sanction_tokens(token);
CREATE TABLE IF NOT EXISTS screen_hits(entity_id INTEGER, sid TEXT, matched_name TEXT, entity_name TEXT,
  score REAL, status TEXT, why TEXT, checked TEXT, UNIQUE(entity_id, sid));
CREATE TABLE IF NOT EXISTS suggestions(a INTEGER, b INTEGER, score REAL, why TEXT, made TEXT, UNIQUE(a, b));
CREATE TABLE IF NOT EXISTS flags(entity_id INTEGER, kind TEXT, detail TEXT, made TEXT, UNIQUE(entity_id, kind, detail));
CREATE TABLE IF NOT EXISTS kev(cve TEXT PRIMARY KEY, vendor TEXT, vnorm TEXT, product TEXT, name TEXT, added TEXT, ransomware TEXT);
CREATE INDEX IF NOT EXISTS ix_kev_v ON kev(vnorm);
CREATE TABLE IF NOT EXISTS cyber(entity_id INTEGER, vendor TEXT, cves INTEGER, ransomware INTEGER, latest TEXT, latest_added TEXT,
  products TEXT, score REAL, UNIQUE(entity_id, vendor));
CREATE TABLE IF NOT EXISTS model(name TEXT PRIMARY KEY, weights TEXT, trained TEXT, examples INTEGER, accuracy REAL);
"""

SUFFIXES = {"inc", "incorporated", "corp", "corporation", "co", "company", "llc", "ltd", "limited", "plc",
            "lp", "llp", "sa", "ag", "nv", "bv", "gmbh", "the", "holdings", "holding", "group", "intl",
            "international", "de", "pbc", "jsc", "ojsc", "pjsc", "ooo", "oao", "zao", "srl", "spa", "pte", "pty", "kk"}
STOP = SUFFIXES | {"and", "of", "for", "en", "y", "la", "le"}


def norm(name):
    s = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower().replace("&", " and "))
    return " ".join(w for w in s.split() if w not in SUFFIXES)


def now():
    import datetime as dt
    return dt.datetime.now().isoformat(timespec="seconds")


def concern(country):
    c = (country or "").strip().lower()
    return bool(c) and (c in CONCERN_COUNTRIES or any(w in c for w in CONCERN_WORDS))


def init(db):
    db.executescript(SCHEMA)


# -------------------------------------------------------------- list download
def _download(url, path, ua):
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=300) as r, open(path + ".part", "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    os.replace(path + ".part", path)


def update_lists(db, folder, ua="SHKRDR", skip_download=False):
    """Download both lists (unless skip_download) and rebuild the local sanctions tables."""
    csl, osx = os.path.join(folder, "csl.csv"), os.path.join(folder, "opensanctions_sanctions.csv")
    if not skip_download:
        for url, path in ((CSL_URL, csl), (OS_URL, osx)):
            print(f"  downloading {url}")
            try:
                _download(url, path, ua)
            except Exception as e:
                print(f"  ! could not download ({e}); keeping the previous copy if there is one")
    db.execute("DELETE FROM sanctions")
    db.execute("DELETE FROM sanction_names")
    db.execute("DELETE FROM sanction_tokens")
    csv.field_size_limit(10_000_000)
    n = 0
    if os.path.exists(csl):
        with open(csl, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                if (r.get("type") or "").lower() == "individual":
                    continue
                sid = "CSL:" + (r.get("_id") or r.get("id") or r.get("entity_number") or str(n))
                names = [r.get("name", "")] + [x.strip() for x in (r.get("alt_names") or "").split(";")]
                _add_target(db, sid, names, r.get("source", "CSL"), r.get("programs", ""),
                            r.get("addresses", "")[-60:], r.get("type", ""))
                n += 1
    if os.path.exists(osx):
        with open(osx, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if r.get("schema") not in ("Company", "Organization", "LegalEntity", "Vessel", "Airplane"):
                    continue
                names = [r.get("name", "")] + [x.strip() for x in (r.get("aliases") or "").split(";")]
                _add_target(db, "OS:" + r["id"], names, "OpenSanctions: " + (r.get("dataset") or "")[:120],
                            (r.get("sanctions") or "")[:300], r.get("countries", ""), r.get("schema", ""))
                n += 1
    db.commit()
    print(f"  {n:,} listed organizations loaded")
    return n


def _add_target(db, sid, names, lst, programs, country, kind):
    names = [x for x in dict.fromkeys(n.strip() for n in names) if x and len(norm(x)) >= 2]
    if not names:
        return
    db.execute("INSERT OR REPLACE INTO sanctions VALUES(?,?,?,?,?,?)", (sid, names[0], lst, programs, country, kind))
    for nm in names:
        n = norm(nm)
        db.execute("INSERT INTO sanction_names VALUES(?,?,?)", (sid, nm, n))
        for t in set(n.split()):
            if t not in STOP and len(t) > 2:
                db.execute("INSERT INTO sanction_tokens VALUES(?,?,?)", (t, sid, nm))


# ----------------------------------------------------------- name-match model
def trigrams(s):
    s = f"  {s} "
    return Counter(s[i:i + 3] for i in range(len(s) - 2))


def cosine(a, b):
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(k, 0) for k, v in a.items())
    return dot / math.sqrt(sum(v * v for v in a.values()) * sum(v * v for v in b.values()))


def jaro_winkler(s, t):
    if s == t:
        return 1.0
    ls, lt = len(s), len(t)
    if not ls or not lt:
        return 0.0
    d = max(ls, lt) // 2 - 1
    sm, tm = [False] * ls, [False] * lt
    m = 0
    for i in range(ls):
        for j in range(max(0, i - d), min(lt, i + d + 1)):
            if not tm[j] and s[i] == t[j]:
                sm[i] = tm[j] = True
                m += 1
                break
    if not m:
        return 0.0
    k = tr = 0
    for i in range(ls):
        if sm[i]:
            while not tm[k]:
                k += 1
            if s[i] != t[k]:
                tr += 1
            k += 1
    j = (m / ls + m / lt + (m - tr / 2) / m) / 3
    p = 0
    while p < min(4, ls, lt) and s[p] == t[p]:
        p += 1
    return j + p * 0.1 * (1 - j)


FEATURES = ["trigram similarity", "shared words", "spelling closeness", "same first word",
            "length match", "number mismatch", "one name inside the other"]


def features(a, b):
    na, nb = norm(a), norm(b)
    ta, tb = set(na.split()), set(nb.split())
    nums_a, nums_b = _numbers(na), _numbers(nb)
    return [
        cosine(trigrams(na), trigrams(nb)),
        len(ta & tb) / max(len(ta | tb), 1),
        jaro_winkler(na, nb),
        1.0 if na.split()[:1] == nb.split()[:1] and na else 0.0,
        min(len(na), len(nb)) / max(len(na), len(nb), 1),
        1.0 if (nums_a or nums_b) and nums_a != nums_b else 0.0,
        1.0 if na and nb and (na in nb or nb in na) else 0.0,
    ]


ROMAN = {"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii", "xiii", "xiv", "xv"}


def _numbers(n):
    """Digits and roman numerals: 'Solar II' and 'Solar III' are different companies."""
    return set(re.findall(r"\d+", n)) | {w for w in n.split() if w in ROMAN}


def _sigmoid(z):
    return 1 / (1 + math.exp(-max(-30, min(30, z))))


class NameModel:
    def __init__(self, weights=None):
        self.w = weights or [6.0, 3.0, 4.0, 1.0, 1.0, -3.0, 1.5, -9.0]   # sensible start before training

    def prob(self, a, b):
        x = features(a, b)
        return _sigmoid(sum(wi * xi for wi, xi in zip(self.w, x)) + self.w[-1])

    def explain(self, a, b):
        x = features(a, b)
        parts = sorted(((wi * xi, FEATURES[i]) for i, (wi, xi) in enumerate(zip(self.w, x))), reverse=True)
        up = [n for c, n in parts if c > 0.5][:3]
        down = [n for c, n in parts if c < -0.5 and n == "number mismatch"]
        return ("strong " + ", ".join(up) if up else "") + ("; weakened by " + ", ".join(down) if down else "")

    def train(self, pairs, epochs=40, lr=0.3):
        data = [(features(a, b), y) for a, b, y in pairs]
        random.shuffle(data)
        cut = int(len(data) * 0.8)
        tr, te = data[:cut], data[cut:]
        w = [0.0] * (len(FEATURES) + 1)
        for _ in range(epochs):
            random.shuffle(tr)
            for x, y in tr:
                p = _sigmoid(sum(wi * xi for wi, xi in zip(w, x)) + w[-1])
                g = p - y
                for i, xi in enumerate(x):
                    w[i] -= lr * (g * xi + 1e-4 * w[i])
                w[-1] -= lr * g
        self.w = w
        acc = sum((self.prob_x(x) >= 0.5) == bool(y) for x, y in te) / max(len(te), 1)
        return acc

    def prob_x(self, x):
        return _sigmoid(sum(wi * xi for wi, xi in zip(self.w, x)) + self.w[-1])


def training_pairs(db, limit=6000):
    """Positives: different names of the same company (aliases in SHKRDR and on the lists).
    Negatives: names that share a word but belong to different companies."""
    pos, neg = [], []
    groups = defaultdict(list)
    for eid, alias in db.execute("SELECT entity_id, alias FROM aliases"):
        groups[("e", eid)].append(alias)
    for sid, name in db.execute("SELECT sid, name FROM sanction_names LIMIT 200000"):
        groups[("s", sid)].append(name)
    multi = [v for v in groups.values() if len(set(map(norm, v))) > 1]
    random.shuffle(multi)
    for names in multi[:limit]:
        a, b = random.sample(names, 2)
        if norm(a) != norm(b):
            pos.append((a, b, 1))
    by_tok = defaultdict(list)
    for key, names in list(groups.items())[:80000]:
        for t in set(norm(names[0]).split()):
            if t not in STOP and len(t) > 3:
                by_tok[t].append((key, names[0]))
    # hard negatives: a parent and its subsidiary often share a name but are different companies
    for a, b in db.execute("SELECT ea.name, eb.name FROM rels r JOIN entities ea ON ea.id=r.a JOIN entities eb ON eb.id=r.b "
                           "WHERE r.type='parent_of' LIMIT 3000"):
        if norm(a) != norm(b) and set(norm(a).split()) & set(norm(b).split()):
            neg.append((a, b, 0))
    toks = [v for v in by_tok.values() if len(v) > 1]
    random.shuffle(toks)
    for v in toks:
        (k1, a), (k2, b) = random.sample(v, 2)
        if k1 != k2 and norm(a) != norm(b):
            neg.append((a, b, 0))
        if len(neg) >= len(pos):
            break
    return pos + neg


def train_model(db):
    pairs = training_pairs(db)
    m = NameModel()
    if len(pairs) < 50:
        print("  not enough name pairs to train yet; using the starter weights")
        return m
    acc = m.train(pairs)
    db.execute("INSERT OR REPLACE INTO model VALUES('names', ?, ?, ?, ?)", (json.dumps(m.w), now(), len(pairs), acc))
    db.commit()
    print(f"  name-match model trained on {len(pairs):,} pairs, {acc:.1%} accurate on held-out pairs")
    return m


def load_model(db):
    r = db.execute("SELECT weights FROM model WHERE name='names'").fetchone()
    return NameModel(json.loads(r[0])) if r else NameModel()


# ------------------------------------------------------------------ screening
def screen(db, model=None, possible=0.80):
    """Check every company name and alias against the lists. Exact cleaned-name matches are 'match';
    model scores above `possible` are 'possible' and wait for a person to confirm."""
    model = model or load_model(db)
    t = now()
    found = 0
    db.execute("DELETE FROM screen_hits WHERE status IN ('match','possible')")   # decisions a person made are kept
    rows = db.execute("SELECT a.entity_id, a.alias, a.norm, e.name FROM aliases a JOIN entities e ON e.id=a.entity_id "
                      "WHERE e.kind='company'").fetchall()
    for eid, alias, n, ename in rows:
        if not n:
            continue
        cands = {}
        for sid, nm in db.execute("SELECT sid, name FROM sanction_names WHERE norm=?", (n,)):
            cands[(sid, nm)] = 1.0
        toks = [w for w in n.split() if w not in STOP and len(w) > 2]
        if toks and not cands:
            rare = min(toks, key=lambda w: db.execute("SELECT COUNT(*) FROM sanction_tokens WHERE token=?", (w,)).fetchone()[0] or 10**9)
            for sid, nm in db.execute("SELECT sid, name FROM sanction_tokens WHERE token=? LIMIT 400", (rare,)):
                p = model.prob(alias, nm)
                if p >= possible:
                    cands[(sid, nm)] = max(p, cands.get((sid, nm), 0))
        for (sid, nm), p in cands.items():
            status = "match" if p == 1.0 else "possible"
            why = "same name after cleanup" if p == 1.0 else model.explain(alias, nm)
            prev = db.execute("SELECT status FROM screen_hits WHERE entity_id=? AND sid=?", (eid, sid)).fetchone()
            if prev and prev[0] in ("confirmed", "not a match"):
                continue   # a person already decided; keep their decision
            db.execute("INSERT OR REPLACE INTO screen_hits VALUES(?,?,?,?,?,?,?,?)",
                       (eid, sid, nm, alias, round(p, 3), status, why, t))
            found += 1
    db.commit()
    waiting = db.execute("SELECT COUNT(*) FROM screen_hits WHERE status='possible'").fetchone()[0]
    print(f"  screening: {found} list hits ({waiting} need a person to confirm)")
    return found


# ---------------------------------------------------------- link prediction
def suggest_links(db, top=60):
    """Adamic-Adar link prediction: two companies that share uncommon counterparties are likely
    related even when no source says so. Shown as suggestions only."""
    nbrs = defaultdict(set)
    for a, b in db.execute("SELECT a, b FROM rels"):
        nbrs[a].add(b)
        nbrs[b].add(a)
    kind = dict(db.execute("SELECT id, kind FROM entities"))
    name = dict(db.execute("SELECT id, name FROM entities"))
    scores = defaultdict(float)
    shared = defaultdict(list)
    for z, ns in nbrs.items():
        if len(ns) < 2 or len(ns) > 400:   # very large hubs say little about any one pair
            continue
        ns = [n for n in ns if kind.get(n) == "company"]
        w = 1 / math.log(len(nbrs[z]) + 1)
        for i in range(len(ns)):
            for j in range(i + 1, len(ns)):
                x, y = sorted((ns[i], ns[j]))
                if y in nbrs[x]:
                    continue
                scores[(x, y)] += w
                shared[(x, y)].append(z)
    db.execute("DELETE FROM suggestions")
    t = now()
    best = sorted(((s, p) for p, s in scores.items() if len(shared[p]) >= 2), reverse=True)[:top]
    for s, (x, y) in best:
        via = ", ".join(name[z] for z in shared[(x, y)][:4])
        db.execute("INSERT OR REPLACE INTO suggestions VALUES(?,?,?,?,?)",
                   (x, y, round(s, 3), f"both connect to {via}" + (" and more" if len(shared[(x, y)]) > 4 else ""), t))
    db.commit()
    print(f"  {len(best)} suggested links (shared counterparties, not confirmed)")
    return len(best)


# ------------------------------------------------------------- exploited software (CVE)
def update_kev(db, folder, ua="SHKRDR", download=True):
    """CISA Known Exploited Vulnerabilities: software flaws attackers are using right now."""
    path = os.path.join(folder, "kev.json")
    if download:
        print(f"  downloading {KEV_URL}")
        try:
            _download(KEV_URL, path, ua)
        except Exception as e:
            print(f"  ! could not download ({e}); keeping the previous copy if there is one")
    if not os.path.exists(path):
        return 0
    data = json.load(open(path, encoding="utf-8"))
    db.execute("DELETE FROM kev")
    for v in data.get("vulnerabilities", []):
        db.execute("INSERT OR REPLACE INTO kev VALUES(?,?,?,?,?,?,?)",
                   (v.get("cveID"), v.get("vendorProject", ""), norm(v.get("vendorProject", "")), v.get("product", ""),
                    v.get("vulnerabilityName", ""), v.get("dateAdded", ""), v.get("knownRansomwareCampaignUse", "")))
    db.commit()
    n = db.execute("SELECT COUNT(*) FROM kev").fetchone()[0]
    print(f"  {n:,} actively exploited CVEs loaded")
    return n


def link_cves(db, model=None, cutoff=0.93):
    """Match companies in the database to software vendors on the exploited list (exact name first,
    then the name model for close spellings, e.g. 'Microsoft Corp' to 'Microsoft')."""
    model = model or load_model(db)
    vendors = {}
    for vn, vendor in db.execute("SELECT DISTINCT vnorm, vendor FROM kev WHERE vnorm<>''"):
        vendors.setdefault(vn, vendor)
    tok = defaultdict(list)
    for vn in vendors:
        for t in vn.split():
            if len(t) > 2 and t not in STOP:
                tok[t].append(vn)
    db.execute("DELETE FROM cyber")
    hits = 0
    for eid, alias, n in db.execute("SELECT a.entity_id, a.alias, a.norm FROM aliases a JOIN entities e ON e.id=a.entity_id "
                                    "WHERE e.kind='company'").fetchall():
        if not n:
            continue
        found = {}
        if n in vendors:
            found[n] = 1.0
        else:
            first = n.split()[0] if n.split() else ""
            for vn in tok.get(first, []):
                p = model.prob(alias, vendors[vn])
                if p >= cutoff and _numbers(vn) == _numbers(n):
                    found[vn] = p
        for vn, p in found.items():
            rows = db.execute("SELECT cve, product, added, ransomware FROM kev WHERE vnorm=? ORDER BY added DESC", (vn,)).fetchall()
            prods = ", ".join(sorted({r[1] for r in rows})[:6])
            rw = sum(1 for r in rows if (r[3] or "").lower() == "known")
            db.execute("INSERT OR REPLACE INTO cyber VALUES(?,?,?,?,?,?,?,?)",
                       (eid, vendors[vn], len(rows), rw, rows[0][0], rows[0][2], prods, round(p, 3)))
            hits += 1
    db.commit()
    print(f"  {hits} companies matched to software with actively exploited flaws")
    return hits


# ------------------------------------------------------------------ watch flags
def make_flags(db):
    """'Pay attention' signals. None of these is a finding on its own."""
    db.execute("DELETE FROM flags WHERE kind<>'possible duplicate'")
    t = now()
    last = db.execute("SELECT started FROM runs ORDER BY id DESC LIMIT 1 OFFSET 1").fetchone()
    since = last[0] if last else "0000"
    hosts = [r[0] for r in db.execute("SELECT id FROM entities WHERE is_host=1")]
    n = 0
    for h in hosts:
        # foreign ownership: walk owners and parents upward (up to 3 levels) looking for countries of concern
        chain, frontier = {}, [(h, [])]
        for _ in range(3):
            nxt = []
            for node, path in frontier:
                for owner, oname, ctry, typ in db.execute(
                        "SELECT e.id, e.name, e.country, r.type FROM rels r JOIN entities e ON e.id=r.a "
                        "WHERE r.b=? AND r.type IN ('parent_of','owns_stake_in')", (node,)):
                    if owner in chain or owner == h:
                        continue
                    chain[owner] = path + [oname]
                    nxt.append((owner, path + [oname]))
                    if concern(ctry):
                        via = " → ".join(reversed(path + [oname]))
                        db.execute("INSERT OR IGNORE INTO flags VALUES(?,?,?,?)",
                                   (h, "foreign ownership", f"{oname} ({ctry}) {'is a direct owner or parent' if len(path) == 0 else 'is higher up the ownership chain, via ' + via}", t))
                        n += 1
            frontier = nxt
        # suppliers in countries of concern
        for other, ctry in db.execute("SELECT e.name, e.country FROM rels r JOIN entities e ON e.id=r.a "
                                      "WHERE r.b=? AND r.type='supplier_of'", (h,)):
            if concern(ctry):
                db.execute("INSERT OR IGNORE INTO flags VALUES(?,?,?,?)", (h, "supplier in a country of concern", f"{other} is in {ctry}", t))
                n += 1
        # suppliers and the company itself running software with actively exploited flaws
        for eid, nm, vendor, cves, rw, latest, added in db.execute(
                "SELECT c.entity_id, e.name, c.vendor, c.cves, c.ransomware, c.latest, c.latest_added FROM cyber c "
                "JOIN entities e ON e.id=c.entity_id WHERE c.entity_id=? OR c.entity_id IN "
                "(SELECT a FROM rels WHERE b=? AND type IN ('supplier_of','partner_of'))", (h, h)):
            who = "Its own software" if eid == h else f"Supplier {nm}"
            db.execute("INSERT OR IGNORE INTO flags VALUES(?,?,?,?)",
                       (h, "exploited software", f"{who} ({vendor}): {cves} actively exploited CVEs"
                        + (f", {rw} used in ransomware" if rw else "") + f"; newest {latest} added {added}", t))
            n += 1
    # anything within two steps of a listed or possibly listed company
    listed = {r[0]: r[1] for r in db.execute(
        "SELECT entity_id, status FROM screen_hits WHERE status IN ('match','confirmed','possible')")}
    nbrs = defaultdict(set)
    for a, b in db.execute("SELECT a, b FROM rels"):
        nbrs[a].add(b)
        nbrs[b].add(a)
    name = dict(db.execute("SELECT id, name FROM entities"))
    for h in hosts:
        one = nbrs[h]
        two = set().union(*(nbrs[x] for x in one)) - {h} if one else set()
        for x in (one | two) & set(listed):
            steps = 1 if x in one else 2
            db.execute("INSERT OR IGNORE INTO flags VALUES(?,?,?,?)",
                       (h, "near a listed company", f"{name[x]} ({listed[x]} list hit) is {steps} step{'s' if steps > 1 else ''} away", t))
            n += 1
    # change alerts: what is new or gone since the previous refresh (skipped on the very first run)
    cur = db.execute("SELECT started FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    labels = {"parent_of": "new owner or parent", "owns_stake_in": "new owner or parent", "supplier_of": "new supplier",
              "customer_of": "new customer", "partner_of": "new partner", "officer_of": "new officer"}
    for h in hosts if last else []:
        for other, typ, first in db.execute(
                "SELECT e.name, r.type, r.first_seen FROM rels r JOIN entities e ON e.id=r.a "
                "WHERE r.b=? AND r.first_seen>?", (h, since)):
            db.execute("INSERT OR IGNORE INTO flags VALUES(?,?,?,?)",
                       (h, labels.get(typ, "new link"), f"{other} ({typ.replace('_', ' ')}) first seen {first[:10]}", t))
            n += 1
        if cur and h in _hosts_in_last_run(db):
            for other, typ, seen in db.execute(
                    "SELECT e.name, r.type, r.last_seen FROM rels r JOIN entities e ON e.id=(CASE WHEN r.a=? THEN r.b ELSE r.a END) "
                    "WHERE (r.a=? OR r.b=?) AND r.source='live pull' AND r.last_seen<? AND r.last_seen>=?", (h, h, h, cur[0], since)):
                db.execute("INSERT OR IGNORE INTO flags VALUES(?,?,?,?)",
                           (h, "link no longer reported", f"{other} ({typ.replace('_', ' ')}) last seen {seen[:10]}", t))
                n += 1
    # sudden jump in new links for a company
    for h in hosts:
        new = db.execute("SELECT COUNT(*) FROM rels WHERE (a=? OR b=?) AND first_seen>?", (h, h, since)).fetchone()[0]
        total = db.execute("SELECT COUNT(*) FROM rels WHERE a=? OR b=?", (h, h)).fetchone()[0]
        if last and total > 20 and new > 0.25 * total:
            db.execute("INSERT OR IGNORE INTO flags VALUES(?,?,?,?)",
                       (h, "sudden change", f"{new} of {total} links are new since the last refresh", t))
            n += 1
    db.commit()
    print(f"  {n} watch flags")
    return n


def possible_duplicates(db, model=None, cutoff=0.90, top=80):
    """Machine-learned check for companies stored twice under different names (no shared ID yet).
    They are never merged automatically; they show up for a person to look at."""
    model = model or load_model(db)
    by_tok = defaultdict(list)
    rows = db.execute("SELECT id, name, norm FROM entities WHERE kind='company'").fetchall()
    for eid, name, n in rows:
        for t in set((n or "").split()):
            if t not in STOP and len(t) > 3:
                by_tok[t].append((eid, name))
    linked = {(min(a, b), max(a, b)) for a, b in db.execute("SELECT a, b FROM rels")}
    kids = defaultdict(list)   # companies under the same parent are siblings, not duplicates
    for a, b in db.execute("SELECT a, b FROM rels WHERE type='parent_of'"):
        kids[a].append(b)
    for ks in kids.values():
        for i in range(len(ks)):
            for j in range(i + 1, len(ks)):
                linked.add((min(ks[i], ks[j]), max(ks[i], ks[j])))
    seen, out = set(linked), []   # a recorded link between two names means they are separate companies
    for t, group in by_tok.items():
        if len(group) > 60:   # common words make poor blocks
            continue
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                (a, na), (b, nb) = group[i], group[j]
                key = (min(a, b), max(a, b))
                if key in seen or norm(na) == norm(nb) or _numbers(norm(na)) != _numbers(norm(nb)):
                    continue
                seen.add(key)
                p = model.prob(na, nb)
                if p >= cutoff:
                    out.append((p, na, nb, model.explain(na, nb)))
    out.sort(reverse=True)
    t = now()
    db.execute("DELETE FROM flags WHERE kind='possible duplicate'")
    for p, na, nb, why in out[:top]:
        db.execute("INSERT OR IGNORE INTO flags VALUES(0,'possible duplicate',?,?)", (f"{na} / {nb} ({p:.0%}: {why})", t))
    db.commit()
    print(f"  {min(len(out), top)} possible duplicate companies to look at")
    return out[:top]


def run_all(db, folder, ua="SHKRDR", download=True):
    """Full intelligence pass: lists, model, screening, suggested links, duplicates, watch flags."""
    import time
    init(db)
    csl = os.path.join(folder, "csl.csv")
    stale = not os.path.exists(csl) or time.time() - os.path.getmtime(csl) > 7 * 86400
    print("\n=== Intelligence ===")
    update_lists(db, folder, ua, skip_download=not (download and stale))
    kev = os.path.join(folder, "kev.json")
    update_kev(db, folder, ua, download and (not os.path.exists(kev) or time.time() - os.path.getmtime(kev) > 86400))
    m = train_model(db)
    screen(db, m)
    link_cves(db, m)
    suggest_links(db)
    make_flags(db)
    possible_duplicates(db, m)
    change_report(db, folder)


def _hosts_in_last_run(db):
    r = db.execute("SELECT what FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    names = {norm(x) for x in (r[0] if r else "").split(",")}
    return {eid for eid, n in db.execute("SELECT id, norm FROM entities WHERE is_host=1") if n in names}


CHANGE_KINDS = ("new owner or parent", "new supplier", "new customer", "new partner", "new officer", "new link",
                "link no longer reported", "foreign ownership", "near a listed company", "exploited software", "sudden change")


def change_report(db, folder, notify=True):
    """Write a dated change report and, on a Mac, pop a notification."""
    import datetime as dt
    import subprocess
    import sys
    name = dict(db.execute("SELECT id, name FROM entities"))
    rows = db.execute("SELECT entity_id, kind, detail FROM flags WHERE kind IN (%s) ORDER BY entity_id, kind"
                      % ",".join("?" * len(CHANGE_KINDS)), CHANGE_KINDS).fetchall()
    new = [r for r in rows if r[1].startswith("new") or r[1] in ("link no longer reported", "sudden change")]
    hits = db.execute("SELECT COUNT(*) FROM screen_hits WHERE status IN ('match','possible')").fetchone()[0]
    day = dt.date.today().isoformat()
    os.makedirs(os.path.join(folder, "reports"), exist_ok=True)
    path = os.path.join(folder, "reports", f"changes_{day}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"SHKRDR change report {day}\n{len(new)} changes since the last refresh, {hits} sanctions list hits\n")
        f.write("These are signals to look at, not findings.\n")
        last = None
        for eid, kind, detail in rows:
            if eid != last:
                f.write(f"\n== {name.get(eid, '')} ==\n")
                last = eid
            f.write(f"  [{kind}] {detail}\n")
    print(f"  change report: {path}")
    if notify and sys.platform == "darwin" and (new or hits):
        msg = f"{len(new)} changes, {hits} sanctions hits. Report in SHKRDR/reports."
        subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "SHKRDR"'], check=False)
    return path


def intel_json(db):
    name = dict(db.execute("SELECT id, name FROM entities"))
    hits = [dict(zip(("entity", "entity_id", "listed_name", "list", "programs", "score", "status", "why"), r)) for r in db.execute(
        "SELECT h.entity_name, h.entity_id, h.matched_name, s.list, s.programs, h.score, h.status, h.why FROM screen_hits h "
        "JOIN sanctions s ON s.id=h.sid WHERE h.status<>'not a match' ORDER BY h.status='possible', h.score DESC LIMIT 600")]
    seen = set()
    hits = [h for h in hits if not ((h["entity_id"], h["listed_name"].lower()) in seen or seen.add((h["entity_id"], h["listed_name"].lower())))][:300]
    sugg = [{"a": name.get(a), "b": name.get(b), "score": s, "why": w} for a, b, s, w in
            db.execute("SELECT a, b, score, why FROM suggestions ORDER BY score DESC LIMIT 60")]
    flags = [{"company": name.get(e, ""), "kind": k, "detail": d} for e, k, d in
             db.execute("SELECT entity_id, kind, detail FROM flags ORDER BY kind")]
    cyber = [{"company": name.get(e, ""), "vendor": v, "cves": c, "ransomware": r, "latest": l, "added": a, "products": p}
             for e, v, c, r, l, a, p in db.execute("SELECT entity_id, vendor, cves, ransomware, latest, latest_added, products "
                                                   "FROM cyber ORDER BY ransomware DESC, cves DESC LIMIT 200")]
    m = db.execute("SELECT trained, examples, accuracy FROM model WHERE name='names'").fetchone()
    lists = db.execute("SELECT COUNT(*) FROM sanctions").fetchone()[0]
    return {"hits": hits, "suggestions": sugg, "flags": flags, "lists": lists, "cyber": cyber,
            "model": {"trained": m[0], "examples": m[1], "accuracy": m[2]} if m else None}


def reference_csv(db):
    """Confirmed and exact list hits in SPDR-map's analyst reference layout (card B1)."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Company Name", "Sanctioned Name", "Listed On", "Programs"])
    for r in db.execute("SELECT h.entity_name, h.matched_name, s.list, s.programs FROM screen_hits h JOIN sanctions s "
                        "ON s.id=h.sid WHERE h.status IN ('match','confirmed')"):
        w.writerow(r)
    return buf.getvalue()


def review(db):
    """Terminal review of possible matches: y = confirm, n = not a match, Enter = skip."""
    rows = db.execute("SELECT h.entity_id, h.sid, h.entity_name, h.matched_name, s.list, h.score, h.why FROM screen_hits h "
                      "JOIN sanctions s ON s.id=h.sid WHERE h.status='possible' ORDER BY h.score DESC").fetchall()
    if not rows:
        print("Nothing waiting for review.")
        return
    for eid, sid, en, mn, lst, sc, why in rows:
        ans = input(f"\n{en}\n  vs listed: {mn}  [{lst}]\n  score {sc:.0%}: {why}\n  Same company? (y/n/Enter to skip) ").strip().lower()
        if ans in ("y", "n"):
            db.execute("UPDATE screen_hits SET status=? WHERE entity_id=? AND sid=?",
                       ("confirmed" if ans == "y" else "not a match", eid, sid))
            db.commit()
