#!/usr/bin/env python3
"""
SHKRDR (working name) - semi-live company relationship radar
Author: Billy Orellana

A standalone tool, separate from SPDR-map. It keeps its own local database of
companies, their aliases and IDs, and every relationship found in free public
data, refreshes it on a schedule, and shows it in a local web page.

  collect    pull public data for a watchlist and update the database
  import     load SPDR CSV sets ("<Host> - <Sheet>.csv") already on disk
  serve      open the local web page (http://127.0.0.1:8765)
  schedule   macOS: run "collect" every night at 2:00 AM
  status     show what is in the database

Examples:
  python3 shkrdr.py collect --watchlist watchlist.txt --email you@example.com
  python3 shkrdr.py import "spdr_output"
  python3 shkrdr.py serve
  python3 shkrdr.py schedule --email you@example.com

Collecting uses spdr_public_data.py (keep it in the same folder) and needs
internet. Everything else runs offline. The database is shkrdr.db (SQLite,
built into Python) next to this script.

Identity rules: companies are merged by shared IDs (LEI, CIK, UEI, CAGE) or by
an exact cleaned-up name. Close-but-not-exact names are never merged; every
spelling seen is kept as an alias of the company it was found on.
"""
import argparse
import csv
import datetime as dt
import glob
import json
import os
import re
import sqlite3
import sys
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

APP_NAME = "SHKRDR"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import shkrdr_intel as intel   # sanctions screening, machine learning, watch flags
DB_PATH = os.path.join(HERE, "shkrdr.db")
SUFFIXES = {"inc", "incorporated", "corp", "corporation", "co", "company", "llc", "ltd", "limited", "plc",
            "lp", "llp", "sa", "ag", "nv", "bv", "gmbh", "the", "holdings", "holding", "group", "intl",
            "international", "de", "pbc"}
ID_TYPES = ("lei", "cik", "uei", "cage", "ticker")

# Relationship types, stored as (a) --type--> (b)
REL_LABEL = {
    "parent_of": ("is parent of", "is a subsidiary of"),
    "owns_stake_in": ("owns a stake in", "has investor"),
    "customer_of": ("is a customer of", "sells to"),
    "supplier_of": ("supplies", "buys from"),
    "partner_of": ("is a partner of", "is a partner of"),
    "officer_of": ("is an officer of", "has officer"),
}


def norm(name):
    s = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower().replace("&", " and "))
    return " ".join(w for w in s.split() if w not in SUFFIXES)


def now():
    return dt.datetime.now().isoformat(timespec="seconds")


# ------------------------------------------------------------------ database
SCHEMA = """
CREATE TABLE IF NOT EXISTS entities(
  id INTEGER PRIMARY KEY, name TEXT, norm TEXT, kind TEXT DEFAULT 'company', country TEXT,
  is_host INTEGER DEFAULT 0, first_seen TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS identifiers(
  entity_id INTEGER, id_type TEXT, value TEXT, source TEXT, UNIQUE(id_type, value));
CREATE TABLE IF NOT EXISTS aliases(
  entity_id INTEGER, alias TEXT, norm TEXT, source TEXT, UNIQUE(entity_id, norm));
CREATE TABLE IF NOT EXISTS rels(
  id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, type TEXT, detail TEXT, value TEXT, source TEXT,
  first_seen TEXT, last_seen TEXT, UNIQUE(a, b, type, source));
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, started TEXT, finished TEXT, what TEXT, new_entities INTEGER, new_links INTEGER);
CREATE INDEX IF NOT EXISTS ix_alias_norm ON aliases(norm);
CREATE INDEX IF NOT EXISTS ix_rels_a ON rels(a);
CREATE INDEX IF NOT EXISTS ix_rels_b ON rels(b);
"""


class Store:
    def __init__(self, path=DB_PATH):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        intel.init(self.db)
        self.new_entities = 0
        self.new_links = 0

    def resolve(self, name, ids=None, kind="company", country="", source="", is_host=False):
        """Find the entity by any shared ID, else by exact cleaned name; otherwise create it."""
        name = re.sub(r"\s+", " ", (name or "")).strip(" ,;")
        n = norm(name)
        if not n:
            return None
        ids = {k: str(v).strip() for k, v in (ids or {}).items() if v and str(v).strip()}
        eid = None
        for t, v in ids.items():
            r = self.db.execute("SELECT entity_id FROM identifiers WHERE id_type=? AND value=?", (t, v)).fetchone()
            if r:
                eid = r[0]
                break
        if eid is None:
            r = self.db.execute("SELECT entity_id FROM aliases a JOIN entities e ON e.id=a.entity_id "
                                "WHERE a.norm=? AND e.kind=? ORDER BY e.is_host DESC LIMIT 1", (n, kind)).fetchone()
            if r:
                eid = r[0]
        t = now()
        if eid is None:
            cur = self.db.execute("INSERT INTO entities(name, norm, kind, country, is_host, first_seen, last_seen) "
                                  "VALUES(?,?,?,?,?,?,?)", (name, n, kind, country, int(is_host), t, t))
            eid = cur.lastrowid
            self.new_entities += 1
        else:
            self.db.execute("UPDATE entities SET last_seen=?, is_host=MAX(is_host, ?), "
                            "country=CASE WHEN is_host=1 AND ?=0 THEN country ELSE COALESCE(NULLIF(country,''), ?) END "
                            "WHERE id=?", (t, int(is_host), int(is_host), country, eid))
            if is_host:   # a host's own filing name becomes its display name
                self.db.execute("UPDATE entities SET name=?, norm=? WHERE id=?", (name, n, eid))
        self.db.execute("INSERT OR IGNORE INTO aliases(entity_id, alias, norm, source) VALUES(?,?,?,?)",
                        (eid, name, n, source))
        for k, v in ids.items():
            self.db.execute("INSERT OR IGNORE INTO identifiers(entity_id, id_type, value, source) VALUES(?,?,?,?)",
                            (eid, k, v, source))
        return eid

    def alias(self, eid, alias, source):
        n = norm(alias)
        if eid and n:
            self.db.execute("INSERT OR IGNORE INTO aliases(entity_id, alias, norm, source) VALUES(?,?,?,?)",
                            (eid, alias.strip(), n, source))

    def link(self, a, b, rtype, detail="", value="", source=""):
        if not a or not b or a == b:
            return
        t = now()
        cur = self.db.execute("UPDATE rels SET last_seen=?, detail=?, value=? WHERE a=? AND b=? AND type=? AND source=?",
                              (t, detail, str(value or ""), a, b, rtype, source))
        if cur.rowcount == 0:
            self.db.execute("INSERT INTO rels(a, b, type, detail, value, source, first_seen, last_seen) "
                            "VALUES(?,?,?,?,?,?,?,?)", (a, b, rtype, detail, str(value or ""), source, t, t))
            self.new_links += 1

    def commit(self):
        self.db.commit()


# --------------------------------------------------- loading company records
def pick(row, *keys):
    for k in keys:
        if row.get(k):
            return row[k]
    return ""


def ids_from_text(text):
    out = {}
    for t, pat in (("lei", r"\bLEI ([A-Z0-9]{20})\b"), ("cage", r"\bCAGE ([A-Z0-9]{5})\b"),
                   ("uei", r"\bUEI ([A-Z0-9]{12})\b")):
        m = re.search(pat, text or "")
        if m:
            out[t] = m.group(1)
    return out


def load_host(store, host_name, label, profile, tree, customers, suppliers, alliances, people, source_tag):
    """One host company's records (from a live pull or an SPDR CSV set) into the database."""
    ids = {"cik": profile.get("SEC CIK"), "lei": profile.get("LEI"), "uei": profile.get("UEI"),
           "cage": profile.get("CAGE")}
    tick = re.search(r"\(([A-Za-z]+)[: ]([A-Z.]+)\)\s*$", label or "")
    if tick:
        ids["ticker"] = f"{tick.group(1)}:{tick.group(2)}"
    host = store.resolve(host_name, ids, source=source_tag, is_host=True)
    for extra in [label and re.sub(r"\s*\([^)]*\)\s*$", "", label), profile.get("Legal Name (LEI)"),
                  profile.get("Search Term")] + \
            [x.strip() for x in (profile.get("Former Names") or "").split(";")] + \
            [x.strip() for x in (profile.get("Also Known As") or "").split(";")]:
        if extra:
            store.alias(host, extra, source_tag)

    for r in tree:
        name = pick(r, "Company Name")
        rel = (pick(r, "Relationship Type", "Relationship") or "").lower()
        src = pick(r, "Source") or source_tag
        ctry = pick(r, "Country", "Country/Jurisdiction")
        pct = pick(r, "% Owned", "Ownership %")
        if norm(name) == norm(host_name) or not rel:   # investor rows: someone owns part of the host
            for col, stake in (("Majority Investor", "majority"), ("Minority Investor(s)", "minority"),
                               ("Investors (unknown stake)", "unknown stake")):
                inv = r.get(col)
                if inv:
                    store.link(store.resolve(inv, source=src), host, "owns_stake_in", stake, pct, src)
            continue
        other = store.resolve(name, ids_from_text(src), country=ctry, source=src)
        if "subsidiary" in rel:
            parent_name = pick(r, "Parent Company")
            parent = host if not parent_name or norm(parent_name) == norm(host_name) else store.resolve(parent_name, source=src)
            store.link(parent, other, "parent_of", rel, pct, src)
        elif "parent" in rel:
            store.link(other, host, "parent_of", rel, pct, src)
        elif "investment" in rel:
            store.link(host, other, "owns_stake_in", rel, pct, src)
        else:
            store.link(other, host, "partner_of", rel, "", src)
    for r in customers:
        c = store.resolve(pick(r, "Customer Name", "Company Name"), source=pick(r, "Source"))
        store.link(c, host, "customer_of", pick(r, "Business Description", "Details"), "", pick(r, "Source"))
    for r in suppliers:
        s = store.resolve(pick(r, "Supplier Name", "Company Name"), source=pick(r, "Source"))
        store.link(s, host, "supplier_of", pick(r, "Business Description", "Details"), "", pick(r, "Source"))
    for r in alliances:
        a = store.resolve(pick(r, "Strategic Alliance Name", "Company Name"), source=pick(r, "Source"))
        store.link(a, host, "partner_of", pick(r, "Business Description", "Relationship"), "", pick(r, "Source"))
    for r in people:
        p = store.resolve(pick(r, "Professional Name"), kind="person", source=pick(r, "Source"))
        store.link(p, host, "officer_of", pick(r, "Title"), "", pick(r, "Source"))
    return host


# ------------------------------------------------------------ import CSV sets
def read_sheet(path):
    """SPDR CSV set file -> (title, rows as dicts)."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.reader(f)]
    title = ""
    if rows and len(rows[0]) == 1 and ">" in rows[0][0]:
        title = rows[0][0].split(">")[0].strip()
        rows = [r for r in rows[1:] if any(c.strip() for c in r)]
    if not rows:
        return title, []
    head = rows[0]
    return title, [dict(zip(head, r)) for r in rows[1:]]


def import_folder(store, folder):
    sets = {}
    for path in glob.glob(os.path.join(folder, "**", "* - *.csv"), recursive=True):
        base = os.path.basename(path)[:-4]
        host, sheet = base.rsplit(" - ", 1)
        sets.setdefault(host, {})[sheet] = path
    for key, sheets in sorted(sets.items()):
        def rows(sheet):
            return read_sheet(sheets[sheet])[1] if sheet in sheets else []
        profile = {}
        for r in rows("Company Profile"):
            profile[r.get("Field", "")] = r.get("Value", "")
        label = profile.get("Host Company") or key
        title = read_sheet(sheets["Corporate Tree"])[0] if "Corporate Tree" in sheets else label
        name = re.sub(r"\s*\([^)]*\)\s*$", "", title or label)
        load_host(store, name, title or label, profile, rows("Corporate Tree"), rows("Customers"),
                  rows("Suppliers"), rows("Strategic Alliances"), rows("Professionals"), "SPDR CSV import")
        print(f"  imported {name}")
    return len(sets)


# --------------------------------------------------------------- live collect
def collect(store, companies, email, sam_key="", ch_key="", years=5):
    sys.path.insert(0, HERE)
    try:
        import spdr_public_data as spd
    except ImportError as e:
        sys.exit(f"spdr_public_data.py must be in {HERE} ({e})")
    http = spd.Http(email)
    for q in companies:
        print(f"\n=== {q} ===")
        h = spd.Host(q)
        for step in (lambda: spd.sec_collect(http, h), lambda: spd.gleif_collect(http, h),
                     lambda: spd.sam_collect(http, h, sam_key), lambda: spd.usa_collect(http, h, years),
                     lambda: spd.wd_collect(http, h), lambda: spd.sec_customer_mentions(http, h, min(years, 3)),
                     lambda: spd.sec_owners(http, h, min(years, 3)), lambda: spd.fdic_collect(http, h),
                     lambda: spd.ch_collect(http, h, ch_key), lambda: spd.icij_collect(http, h)):
            try:
                step()
            except Exception as e:   # one source failing never stops the run
                print(f"    ! source error: {e}")
        sheets = dict(spd.capiq_sheets(h))

        def as_dicts(sheet):
            rows = sheets.get(sheet) or []
            if rows and len(rows[0]) == 1:
                rows = [r for r in rows[1:] if r]
            return [dict(zip(rows[0], r)) for r in rows[1:]] if rows else []
        profile = {k: v for k, (v, s) in h.profile.items()}
        load_host(store, h.name, h.label, profile, as_dicts("Corporate Tree"), as_dicts("Customers"),
                  as_dicts("Suppliers"), as_dicts("Strategic Alliances"), as_dicts("Professionals"), "live pull")
        store.commit()


# ------------------------------------------------------------------ queries
def entity_json(store, eid):
    db = store.db
    e = db.execute("SELECT * FROM entities WHERE id=?", (eid,)).fetchone()
    if not e:
        return None
    out = dict(e)
    out["aliases"] = [dict(r) for r in db.execute("SELECT alias, source FROM aliases WHERE entity_id=? ORDER BY alias", (eid,))]
    out["ids"] = [dict(r) for r in db.execute("SELECT id_type, value, source FROM identifiers WHERE entity_id=?", (eid,))]
    rels = []
    for r in db.execute("SELECT r.*, e.name AS other, e.id AS oid, e.is_host AS ohost, 'out' AS dir FROM rels r "
                        "JOIN entities e ON e.id=r.b WHERE r.a=? UNION ALL "
                        "SELECT r.*, e.name, e.id, e.is_host, 'in' FROM rels r JOIN entities e ON e.id=r.a WHERE r.b=?",
                        (eid, eid)):
        d = dict(r)
        fwd, back = REL_LABEL.get(d["type"], (d["type"], d["type"]))
        d["phrase"] = fwd if d["dir"] == "out" else back
        rels.append(d)
    out["rels"] = rels
    return out


def neighbors(store, eid):
    for a, b in store.db.execute("SELECT a, b FROM rels WHERE a=? OR b=?", (eid, eid)):
        yield b if a == eid else a


def ids_graph_json(store, ids):
    q = ",".join("?" * len(ids))
    nodes = [dict(r, depth=0) for r in store.db.execute(f"SELECT id, name, kind, is_host FROM entities WHERE id IN ({q})", ids)]
    edges = [dict(r) for r in store.db.execute(f"SELECT DISTINCT a, b, type FROM rels WHERE a IN ({q}) AND b IN ({q})", ids + ids)]
    return {"nodes": nodes, "edges": edges}


def graph_json(store, eid, hops=1, limit=250):
    seen, frontier = {eid: 0}, [eid]
    for d in range(1, hops + 1):
        nxt = []
        for n in frontier:
            for m in neighbors(store, n):
                if m not in seen and len(seen) < limit:
                    seen[m] = d
                    nxt.append(m)
        frontier = nxt
    ids = list(seen)
    q = ",".join("?" * len(ids))
    nodes = [dict(r, depth=seen[r["id"]]) for r in store.db.execute(
        f"SELECT id, name, kind, is_host FROM entities WHERE id IN ({q})", ids)]
    edges = [dict(r) for r in store.db.execute(
        f"SELECT DISTINCT a, b, type FROM rels WHERE a IN ({q}) AND b IN ({q})", ids + ids)]
    return {"nodes": nodes, "edges": edges}


def path_json(store, a, b, max_hops=6):
    prev, dq = {a: None}, deque([a])
    while dq:
        n = dq.popleft()
        if n == b:
            break
        depth, x = 0, n
        while prev[x] is not None:
            depth, x = depth + 1, prev[x]
        if depth >= max_hops:
            continue
        for m in neighbors(store, n):
            if m not in prev:
                prev[m] = n
                dq.append(m)
    if b not in prev:
        return {"found": False, "steps": []}
    chain, x = [], b
    while x is not None:
        chain.append(x)
        x = prev[x]
    chain.reverse()
    steps = []
    for x, y in zip(chain, chain[1:]):
        r = store.db.execute("SELECT r.type, r.source, r.detail, (r.a=?) AS fwd FROM rels r WHERE (a=? AND b=?) OR (a=? AND b=?) LIMIT 1",
                             (x, x, y, y, x)).fetchone()
        fwd, back = REL_LABEL.get(r["type"], (r["type"], r["type"]))
        nx = store.db.execute("SELECT name FROM entities WHERE id=?", (x,)).fetchone()[0]
        ny = store.db.execute("SELECT name FROM entities WHERE id=?", (y,)).fetchone()[0]
        steps.append({"from": nx, "from_id": x, "to": ny, "to_id": y,
                      "phrase": fwd if r["fwd"] else back, "source": r["source"]})
    return {"found": True, "steps": steps}


def search_json(store, q, limit=25):
    n = norm(q)
    if not n:
        return []
    rows = store.db.execute(
        "SELECT e.id, e.name, e.kind, e.is_host, a.alias, "
        "(SELECT COUNT(*) FROM rels r WHERE r.a=e.id OR r.b=e.id) AS links "
        "FROM aliases a JOIN entities e ON e.id=a.entity_id WHERE a.norm LIKE ? "
        "GROUP BY e.id ORDER BY (a.norm=?) DESC, e.is_host DESC, links DESC LIMIT ?", (f"%{n}%", n, limit))
    return [dict(r) for r in rows]


def status_json(store):
    db = store.db
    run = db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    return {"app": APP_NAME, "entities": db.execute("SELECT COUNT(*) FROM entities").fetchone()[0],
            "hosts": [dict(r) for r in db.execute("SELECT id, name FROM entities WHERE is_host=1 ORDER BY name")],
            "links": db.execute("SELECT COUNT(*) FROM rels").fetchone()[0],
            "aliases": db.execute("SELECT COUNT(*) FROM aliases").fetchone()[0],
            "last_run": dict(run) if run else None,
            "recent": [dict(r) for r in db.execute(
                "SELECT ea.name AS a, eb.name AS b, r.type, r.first_seen FROM rels r JOIN entities ea ON ea.id=r.a "
                "JOIN entities eb ON eb.id=r.b ORDER BY r.first_seen DESC, r.id DESC LIMIT 12")]}



# ------------------------------------------- SPDR-style view (same panels as SPDR-map)
TREE_H = ["Company Name", "Relationship Type", "Parent Company", "Ultimate Corporate Parent", "Majority Investor",
          "Minority Investor(s)", "Investors (unknown stake)", "% Owned", "Headquarters", "Country", "Primary Industry", "Source"]


def host_label(store, eid, name):
    t = store.db.execute("SELECT value FROM identifiers WHERE entity_id=? AND id_type='ticker'", (eid,)).fetchone()
    return f"{name} ({t[0]})" if t else name


def export_sets(store):
    """Every watched company as an SPDR CSV set, built from the database."""
    import io
    out = []
    for h in store.db.execute("SELECT id, name FROM entities WHERE is_host=1 ORDER BY name").fetchall():
        hid, hname = h["id"], h["name"]
        label = host_label(store, hid, hname)
        tree, cust, sup, ally, pros = [], [], [], [], []
        rows = store.db.execute(
            "SELECT r.a, r.b, r.type, r.detail, r.value, r.source, ea.name AS na, eb.name AS nb, ea.country AS ca, eb.country AS cb "
            "FROM rels r JOIN entities ea ON ea.id=r.a JOIN entities eb ON eb.id=r.b WHERE r.a=? OR r.b=?", (hid, hid)).fetchall()
        for r in rows:
            mine = r["a"] == hid
            other, octry = (r["nb"], r["cb"]) if mine else (r["na"], r["ca"])
            t, src, det, val = r["type"], r["source"] or "", r["detail"] or "", r["value"] or ""
            if t == "parent_of":
                if mine:
                    tree.append([other, "Subsidiary", hname, "", "", "", "", val, "", octry or "", "", src])
                else:
                    tree.append([other, "Parent", "", "", "", "", "", val, "", octry or "", "", src])
            elif t == "owns_stake_in":
                if mine:
                    tree.append([other, "Investment", hname, "", "", "", "", val, "", octry or "", "", src])
                else:
                    col = 4 if "majority" in det else 5 if "minority" in det else 6
                    row = [hname, "", "", "", "", "", "", val, "", "", "", src]
                    row[col] = other
                    tree.append(row)
            elif (t == "customer_of" and not mine) or (t == "supplier_of" and mine):
                cust.append([other, hname, "Customer", src, det])
            elif (t == "supplier_of" and not mine) or (t == "customer_of" and mine):
                sup.append([other, hname, "Supplier", src, det])
            elif t == "partner_of":
                ally.append([other, hname, src, det])
            elif t == "officer_of" and not mine:
                pros.append([other, hname, det, src])
        prof = [["Field", "Value", "Source"], ["Host Company", label, "SHKRDR database"]]
        prof += [[i["id_type"].upper(), i["value"], i["source"]] for i in
                 store.db.execute("SELECT id_type, value, source FROM identifiers WHERE entity_id=?", (hid,))]
        sheets = [("Corporate Tree", [TREE_H] + tree),
                  ("Customers", [["Customer Name", "Supplier Name", "Relationship Type", "Source", "Business Description"]] + cust),
                  ("Suppliers", [["Supplier Name", "Customer Name", "Relationship Type", "Source", "Business Description"]] + sup),
                  ("Strategic Alliances", [["Strategic Alliance Name", "Company Name", "Source", "Business Description"]] + ally),
                  ("Professionals", [["Professional Name", "Company Name", "Title", "Source"]] + pros),
                  ("Company Profile", prof)]
        safe = re.sub(r"[^A-Za-z0-9 ._()-]", "", label.replace(":", " ")).strip()
        for sheet, data in sheets:
            buf = io.StringIO()
            w = csv.writer(buf)
            if sheet != "Company Profile" and sheet != "Professionals":
                w.writerow([f"{label} > {sheet}"])
                w.writerow([])
            w.writerows(data)
            out.append({"filename": f"{safe} - {sheet}.csv", "text": buf.getvalue()})
    return out


def spdr_view(store):
    """SPDR-map's own page, rebranded as SHKRDR and fed from the database."""
    path = os.path.join(HERE, "spdr_map.html")
    if not os.path.exists(path):
        return None
    html = open(path, encoding="utf-8").read()
    eye = open(os.path.join(HERE, "eye_icon.txt")).read().strip() if os.path.exists(os.path.join(HERE, "eye_icon.txt")) else ""
    # SPDR-map blocks all network calls (Content Security Policy connect-src 'none'), so the data is
    # embedded in the page instead of fetched. The page stays unable to talk to anything.
    data = json.dumps({"status": status_json(store), "sets": export_sets(store), "intel": intel.intel_json(store.db),
                       "ref": intel.reference_csv(store.db)}).replace("</", "<\\/")
    inject = SPDR_INJECT.replace("__APP__", APP_NAME).replace("__EYE__", eye).replace("__DATA__", data)
    html = re.sub(r"<title>[^<]*</title>", f"<title>{APP_NAME}</title>", html, count=1)
    i = html.rfind("</body>")
    return html[:i] + inject + html[i:] if i > 0 else html + inject


SPDR_INJECT = r"""
<style>
#shkSplash{position:fixed;inset:0;z-index:99999;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:16px;
 background:radial-gradient(900px 600px at 50% 45%,#0f2744,#040b16 70%);transition:opacity .8s;font-family:-apple-system,Segoe UI,Roboto,sans-serif}
#shkSplash.gone{opacity:0;pointer-events:none}#shkSplash .nm{font-size:34px;letter-spacing:10px;font-weight:700;color:#dbe7f5}
#shkSplash .tg{color:#8aa0bb;font-size:13px;letter-spacing:2px;min-height:18px}#shkSplash .ct{color:#2dd4bf;font-size:13px;min-height:18px}
#shkSplash .sweep{transform-origin:200px 200px;animation:shkspin 3.2s linear infinite}@keyframes shkspin{to{transform:rotate(360deg)}}
#shkSplash .ring{fill:none;stroke:#2dd4bf;stroke-opacity:.35}
#shkSplash .ping{fill:none;stroke:#2dd4bf;transform-origin:200px 200px;animation:shkping 2.4s ease-out infinite}
@keyframes shkping{from{transform:scale(.35);stroke-opacity:.8}to{transform:scale(1.15);stroke-opacity:0}}
#shkLid{transform-origin:200px 200px;transition:transform .12s ease-in}#shkPupil{transition:transform .35s cubic-bezier(.3,.7,.3,1)}
#shkSplash .node{fill:#2dd4bf;opacity:0;transition:opacity .4s}#shkSplash .node.on{opacity:1}
#shkSplash .edge{stroke:#2dd4bf;stroke-width:1.2;stroke-dasharray:240;stroke-dashoffset:240;transition:stroke-dashoffset .9s}#shkSplash .edge.on{stroke-dashoffset:0}
</style>
<script type="application/json" id="shkData">__DATA__</script>
<div id="shkSplash"><svg width="400" height="400" viewBox="0 0 400 400">
 <circle class="ring" cx="200" cy="200" r="185"/><circle class="ring" cx="200" cy="200" r="140"/><circle class="ring" cx="200" cy="200" r="95"/>
 <circle class="ping" cx="200" cy="200" r="185"/><g class="sweep"><path d="M200 200 L200 15 A185 185 0 0 1 330 70 Z" fill="url(#shksw)"/></g>
 <defs><linearGradient id="shksw" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#2dd4bf" stop-opacity="0"/><stop offset="1" stop-color="#2dd4bf" stop-opacity=".35"/></linearGradient>
 <clipPath id="shkclip"><path d="M95 200 Q200 105 305 200 Q200 295 95 200Z"/></clipPath></defs><g id="shkNet"></g>
 <path d="M95 200 Q200 105 305 200 Q200 295 95 200Z" fill="#06101d" stroke="#dbe7f5" stroke-width="4"/>
 <g clip-path="url(#shkclip)"><g id="shkPupil"><circle cx="200" cy="200" r="38" fill="#0e3b4a" stroke="#2dd4bf" stroke-width="3"/>
 <circle cx="200" cy="200" r="17" fill="#f5c451"/><circle cx="191" cy="190" r="5" fill="#fff" opacity=".8"/></g>
 <path id="shkLid" d="M80 200 Q200 60 320 200 L320 40 L80 40Z" fill="#081523" transform="scale(1,0)"/></g></svg>
 <div class="nm">__APP__</div><div class="tg" id="shkTag">Waking up…</div><div class="ct" id="shkCount"></div></div>
<style>
#shkW{position:fixed;right:16px;bottom:16px;z-index:9000;width:430px;max-height:60vh;display:flex;flex-direction:column;background:rgba(9,20,36,.97);
 border:1px solid #1f4a73;border-radius:12px;color:#dbe7f5;font:13px/1.4 -apple-system,Segoe UI,Roboto,sans-serif;box-shadow:0 10px 30px rgba(0,0,0,.45)}
#shkW.min .bd{display:none}#shkW .hd{display:flex;align-items:center;gap:8px;padding:9px 12px;cursor:pointer;border-bottom:1px solid #1c3150}
#shkW .hd b{letter-spacing:1px}#shkW .hd .n{margin-left:auto;background:#f5c451;color:#2a1d00;border-radius:999px;padding:0 8px;font-weight:700}
#shkW .tabs{display:flex;gap:4px;padding:8px 10px 0}#shkW .tabs button{flex:1;background:#123250;border:1px solid #1f4a73;color:#dbe7f5;border-radius:6px;padding:4px;cursor:pointer;font-size:12px}
#shkW .tabs button.on{background:#2dd4bf;color:#04222a}#shkW .bd{overflow:auto;padding:8px 12px 12px}
#shkW .it{padding:7px 0;border-bottom:1px solid #12253d}#shkW .k{font-size:11px;text-transform:uppercase;letter-spacing:.8px;color:#8aa0bb}
#shkW .red{color:#f87171}#shkW .gold{color:#f5c451}#shkW .dim{color:#8aa0bb;font-size:12px}
</style>
<script>
function shkWatch(I){if(!I)return;const e=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
 const box=document.createElement('div');box.id='shkW';const n=I.hits.length+I.flags.length;
 const m=I.model?`Name model: ${I.model.examples.toLocaleString()} training pairs, ${(I.model.accuracy*100).toFixed(1)}% on held-out pairs`:'Name model: starter weights (not trained yet)';
 const tabs={'Sanctions':()=>I.hits.length?I.hits.map(h=>`<div class="it"><span class="${h.status==='possible'?'gold':'red'}">${h.status==='possible'?'Possible':'Listed'}</span> · <b>${e(h.entity)}</b><br><span class="dim">vs “${e(h.listed_name)}” · ${e(h.list)}${h.status==='possible'?` · ${Math.round(h.score*100)}%: ${e(h.why)}`:''}</span></div>`).join(''):`<p class="dim">No list hits among your companies. ${I.lists.toLocaleString()} listed organizations checked.</p>`,
  'Pay attention':()=>I.flags.length?I.flags.map(f=>`<div class="it"><div class="k">${e(f.kind)}</div>${f.company?'<b>'+e(f.company)+'</b>: ':''}${e(f.detail)}</div>`).join(''):'<p class="dim">Nothing to flag right now.</p>',
  'Cyber':()=>(I.cyber||[]).length?'<p class="dim">Companies whose software is on CISA’s actively exploited list.</p>'+I.cyber.map(c=>`<div class="it"><b>${e(c.company)}</b> <span class="dim">as ${e(c.vendor)}</span><br><span class="${c.ransomware?'red':'gold'}">${c.cves} exploited CVEs${c.ransomware?` · ${c.ransomware} used in ransomware`:''}</span><br><span class="dim">Newest ${e(c.latest)} (${e(c.added)}) · ${e(c.products)}</span></div>`).join(''):'<p class="dim">No matches to the exploited-software list.</p>',
  'Suggested links':()=>I.suggestions.length?'<p class="dim">Not confirmed by any source. These pairs share counterparties, so a link may exist.</p>'+I.suggestions.map(x=>`<div class="it"><b>${e(x.a)}</b> ↔ <b>${e(x.b)}</b><br><span class="dim">${e(x.why)}</span></div>`).join(''):'<p class="dim">No suggestions yet.</p>'};
 box.innerHTML=`<div class="hd"><b>WATCH</b><span class="dim">signals, not findings</span><span class="n">${n}</span></div><div class="bd"><div class="tabs">${Object.keys(tabs).map((t,i)=>`<button class="${i?'':'on'}">${t}</button>`).join('')}</div><div id="shkWb"></div><p class="dim" style="margin-top:8px">${e(m)}</p></div>`;
 document.body.appendChild(box);const body=box.querySelector('#shkWb'),bs=[...box.querySelectorAll('.tabs button')];
 const show=t=>{bs.forEach(b=>b.classList.toggle('on',b.textContent===t));body.innerHTML=tabs[t]()};show('Sanctions');
 bs.forEach(b=>b.onclick=ev=>{ev.stopPropagation();show(b.textContent)});box.querySelector('.hd').onclick=()=>box.classList.toggle('min')}
(function(){
const q=s=>document.querySelector(s),sp=q('#shkSplash'),pupil=q('#shkPupil'),lid=q('#shkLid'),net=q('#shkNet'),tag=q('#shkTag');const t0=Date.now();
const look=()=>{const a=Math.random()*6.28,r=8+Math.random()*26;pupil.style.transform=`translate(${Math.cos(a)*r}px,${Math.sin(a)*r*.55}px)`};
const blink=()=>{lid.style.transform='scale(1,1)';setTimeout(()=>lid.style.transform='scale(1,0)',150)};
const li=setInterval(look,650),bi=setInterval(blink,2300);setTimeout(blink,500);
const pts=[];for(let i=0;i<16;i++){const a=i/16*6.28+Math.random()*.3,r=120+Math.random()*60;pts.push([200+Math.cos(a)*r,200+Math.sin(a)*r])}
net.innerHTML=pts.map((p,i)=>{const o=pts[(i+3+Math.floor(Math.random()*5))%16];return `<line class="edge" x1="${p[0]}" y1="${p[1]}" x2="${o[0]}" y2="${o[1]}"/>`}).join('')+pts.map(p=>`<circle class="node" cx="${p[0]}" cy="${p[1]}" r="4"/>`).join('');
const nodes=[...net.querySelectorAll('.node')],edges=[...net.querySelectorAll('.edge')];let k=0;
const ni=setInterval(()=>{if(k<nodes.length){nodes[k].classList.add('on');if(edges[k-1])edges[k-1].classList.add('on')}k++},140);
const say=t=>tag.textContent=t;
const done=(msg)=>{if(msg)q('#shkCount').textContent=msg;setTimeout(()=>{sp.classList.add('gone');setTimeout(()=>{[li,bi,ni].forEach(clearInterval);sp.remove()},900)},Math.max(0,3400-(Date.now()-t0)))};
sp.onclick=()=>done();
// branding
const setT=(sel,t)=>{const e=q(sel);if(e)e.textContent=t};setT('#appTitle','__APP__');setT('#appFull','Company relationship radar');
const sub=q('header .subtitle');if(sub)sub.textContent='Local database · refreshed from free public data';
const logo=q('img.spdrlogo');if(logo&&'__EYE__')logo.src='data:image/png;base64,__EYE__';
const wait=(fn,ms=20000)=>new Promise(res=>{const t=Date.now(),iv=setInterval(()=>{const v=fn();if(v||Date.now()-t>ms){clearInterval(iv);res(v)}},150)});
(async()=>{try{
 say('Opening the database…');const D=JSON.parse(document.getElementById('shkData').textContent),st=D.status,sets=D.sets;
 await new Promise(r=>setTimeout(r,700));say('Matching companies by ID…');await wait(()=>document.readyState==='complete');await new Promise(r=>setTimeout(r,500));
 if(D.ref&&D.ref.split('\n').filter(x=>x.trim()).length>1){say('Checking sanctions lists…');const rf=q('#refFile');if(rf){const d2=new DataTransfer();d2.items.add(new File([D.ref],'SHKRDR sanctions matches.csv',{type:'text/csv'}));rf.files=d2.files;rf.dispatchEvent(new Event('change',{bubbles:true}));await new Promise(r=>setTimeout(r,900))}}
 const input=q('#wbFiles');const dt=new DataTransfer();sets.forEach(f=>dt.items.add(new File([f.text],f.filename,{type:'text/csv'})));
 input.files=dt.files;input.dispatchEvent(new Event('change',{bubbles:true}));
 say('Tracing relationships…');const b=await wait(()=>{const x=q('#btnBuild');return x&&!x.disabled&&x});if(b)b.click();
 const sel=await wait(()=>q('#hostLimit'));
 if(sel){const o=[...sel.options].find(o=>/All/i.test(o.text));if(o){sel.value=o.value;sel.dispatchEvent(new Event('change',{bubbles:true}))}
  await new Promise(r=>setTimeout(r,300));const ap=[...document.querySelectorAll('button')].find(x=>/Apply Host Selection/.test(x.textContent));if(ap)ap.click();
  await new Promise(r=>setTimeout(r,300));const cl=[...document.querySelectorAll('button')].find(x=>/^\s*✕?\s*Close\s*$/.test(x.textContent)&&x.offsetParent);if(cl)cl.click()}
 say('Watching for new links…');shkWatch(D.intel);done(`${st.entities.toLocaleString()} companies · ${st.links.toLocaleString()} links · ${st.hosts.length} watched`);
}catch(e){say('Could not load the database: '+e);done()}})();
})();
</script>
"""

# --------------------------------------------------------------------- web
def make_handler(store):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, body, ctype="application/json", status=200):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            # Secure-by-default headers: no framing, no type sniffing, no referrers, and pages may only
            # talk back to this local server.
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            if ctype == "text/html" and not self.path.startswith("/?") and self.path != "/":
                self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                 "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
                                 "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            # Only answer requests addressed to this computer (blocks DNS-rebinding tricks from web pages).
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                return self.send(json.dumps({"error": "local access only"}), status=403)
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path == "/":
                    view = spdr_view(store)
                    return self.send(view or PAGE.replace("__APP__", APP_NAME), "text/html")
                if u.path == "/classic":
                    return self.send(PAGE.replace("__APP__", APP_NAME), "text/html")
                if u.path == "/api/sets":
                    return self.send(json.dumps(export_sets(store)))
                if u.path == "/api/search":
                    return self.send(json.dumps(search_json(store, q.get("q", ""))))
                if u.path == "/api/entity":
                    return self.send(json.dumps(entity_json(store, int(q["id"]))))
                if u.path == "/api/graph":
                    return self.send(json.dumps(graph_json(store, int(q["id"]), min(int(q.get("hops", 1)), 3))))
                if u.path == "/api/graph_ids":
                    return self.send(json.dumps(ids_graph_json(store, [int(x) for x in q["ids"].split(",") if x])))
                if u.path == "/api/path":
                    return self.send(json.dumps(path_json(store, int(q["a"]), int(q["b"]))))
                if u.path == "/api/intel":
                    return self.send(json.dumps(intel.intel_json(store.db)))
                if u.path == "/api/status":
                    return self.send(json.dumps(status_json(store)))
            except (KeyError, ValueError):
                return self.send(json.dumps({"error": "bad request"}), status=400)
            except Exception:
                return self.send(json.dumps({"error": "server error"}), status=500)
            self.send_response(404)
            self.end_headers()
    return H


PAGE = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>__APP__</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#07111f;--panel:#0d1b2e;--line:#1c3150;--ink:#dbe7f5;--dim:#8aa0bb;--teal:#2dd4bf;--gold:#f5c451;--red:#f87171}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(1200px 600px at 70% -10%,#0f2744,var(--bg));color:var(--ink);font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif}
header{display:flex;align-items:center;gap:14px;padding:14px 22px;border-bottom:1px solid var(--line)}
.logo{width:34px;height:34px}h1{font-size:20px;margin:0;letter-spacing:2px}h1 small{display:block;font-size:11px;letter-spacing:.5px;color:var(--dim);font-weight:400}
.stat{margin-left:auto;color:var(--dim);font-size:12px;text-align:right}
main{display:grid;grid-template-columns:360px 1fr;height:calc(100vh - 64px)}
aside{border-right:1px solid var(--line);overflow:auto;padding:16px}section{position:relative;overflow:hidden}
input{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:#0a1626;color:var(--ink);font-size:14px}
.btn{background:#123250;border:1px solid #1f4a73;color:var(--ink);padding:6px 10px;border-radius:7px;cursor:pointer;font-size:12px}
.btn.on{background:var(--teal);color:#04222a;border-color:var(--teal)}
.res div{padding:7px 9px;border-radius:7px;cursor:pointer}.res div:hover{background:#12263f}
.res small,.dim{color:var(--dim)}h2{font-size:16px;margin:14px 0 4px}h3{font-size:12px;text-transform:uppercase;letter-spacing:1px;color:var(--dim);margin:16px 0 6px}
.chip{display:inline-block;background:#10243c;border:1px solid var(--line);border-radius:999px;padding:2px 9px;margin:2px;font-size:12px}
.rel{padding:5px 0;border-bottom:1px solid #12253d}.rel a{color:var(--teal);cursor:pointer;text-decoration:none}
.host{color:var(--gold)}canvas{width:100%;height:100%;display:block}
.bar{position:absolute;top:12px;left:12px;right:12px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;z-index:2}
.card{background:rgba(13,27,46,.92);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
#pathBox{position:absolute;left:12px;bottom:12px;max-width:560px;z-index:2;display:none}
.legend{position:absolute;right:12px;bottom:12px;z-index:2;font-size:12px}
#splash{position:fixed;inset:0;z-index:50;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:18px;
 background:radial-gradient(900px 600px at 50% 45%,#0f2744,#040b16 70%);transition:opacity .8s}
#splash.gone{opacity:0;pointer-events:none}
#splash .name{font-size:34px;letter-spacing:10px;font-weight:700;color:#dbe7f5}
#splash .tag{color:#8aa0bb;font-size:13px;letter-spacing:2px;min-height:18px}
#splash .count{color:#2dd4bf;font-size:13px;letter-spacing:1px;min-height:18px}
.sweep{transform-origin:200px 200px;animation:spin 3.2s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.ring{fill:none;stroke:#2dd4bf;stroke-opacity:.35}
.ping{fill:none;stroke:#2dd4bf;transform-origin:200px 200px;animation:ping 2.4s ease-out infinite}
@keyframes ping{from{transform:scale(.35);stroke-opacity:.8}to{transform:scale(1.15);stroke-opacity:0}}
#lid{transform-origin:200px 200px;transition:transform .12s ease-in}
#pupil{transition:transform .35s cubic-bezier(.3,.7,.3,1)}
.node{fill:#2dd4bf;opacity:0;transition:opacity .4s}.node.on{opacity:1}
.edge{stroke:#2dd4bf;stroke-width:1.2;stroke-dasharray:240;stroke-dashoffset:240;transition:stroke-dashoffset .9s}.edge.on{stroke-dashoffset:0}
header .logo #hpupil{transition:transform .3s}header .logo.busy #hlid{animation:hblink 1.6s infinite}
@keyframes hblink{0%,90%,100%{transform:scaleY(1)}95%{transform:scaleY(.1)}}
#hlid{transform-origin:32px 32px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin:0 4px 0 10px}
</style></head><body>
<div id="splash">
<svg width="400" height="400" viewBox="0 0 400 400" aria-label="__APP__ opening">
 <circle class="ring" cx="200" cy="200" r="185"/><circle class="ring" cx="200" cy="200" r="140"/><circle class="ring" cx="200" cy="200" r="95"/>
 <circle class="ping" cx="200" cy="200" r="185"/>
 <g class="sweep"><path d="M200 200 L200 15 A185 185 0 0 1 330 70 Z" fill="url(#sw)"/></g>
 <defs><linearGradient id="sw" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#2dd4bf" stop-opacity="0"/><stop offset="1" stop-color="#2dd4bf" stop-opacity=".35"/></linearGradient>
 <clipPath id="eyeclip"><path d="M95 200 Q200 105 305 200 Q200 295 95 200Z"/></clipPath></defs>
 <g id="net"></g>
 <path d="M95 200 Q200 105 305 200 Q200 295 95 200Z" fill="#06101d" stroke="#dbe7f5" stroke-width="4"/>
 <g clip-path="url(#eyeclip)"><g id="pupil"><circle cx="200" cy="200" r="38" fill="#0e3b4a" stroke="#2dd4bf" stroke-width="3"/>
  <circle cx="200" cy="200" r="17" fill="#f5c451"/><circle cx="191" cy="190" r="5" fill="#fff" opacity=".8"/></g>
  <path id="lid" d="M80 200 Q200 60 320 200 L320 40 L80 40Z" fill="#081523" transform="scale(1,0)"/></g>
</svg>
<div class="name">__APP__</div><div class="tag" id="sTag">Waking up…</div><div class="count" id="sCount"></div></div>
<header>
<svg class="logo" viewBox="0 0 64 64"><circle cx="32" cy="32" r="29" fill="none" stroke="#2dd4bf" stroke-width="2" opacity=".5"/>
<circle cx="32" cy="32" r="19" fill="none" stroke="#2dd4bf" stroke-width="2" opacity=".75"/>
<path d="M8 32 Q32 10 56 32 Q32 54 8 32Z" fill="none" stroke="#dbe7f5" stroke-width="2.5"/>
<rect id="hlid" x="0" y="0" width="0" height="0"/><circle id="hpupil" cx="32" cy="32" r="7" fill="#f5c451"/><path d="M32 32 L58 20" stroke="#2dd4bf" stroke-width="2" opacity=".9"/></svg>
<h1>__APP__<small>Company relationship radar · public data</small></h1>
<div class="stat" id="stat"></div></header>
<main><aside>
<input id="q" placeholder="Search any company, alias or former name…" autocomplete="off">
<div class="res" id="res"></div><div id="ent"><p class="dim">Search for a company, or pick one of your watched companies:</p><div id="hosts"></div>
<h3>Newest links</h3><div id="recent"></div></div>
</aside><section>
<div class="bar"><span class="card" id="title">No company selected</span>
<button class="btn on" data-h="1">1 tier</button><button class="btn" data-h="2">2 tiers</button><button class="btn" data-h="3">3 tiers</button>
<button class="btn" id="pathBtn">Find path to…</button></div>
<canvas id="cv"></canvas>
<div class="card" id="pathBox"></div>
<div class="card legend"><span class="dot" style="background:#f5c451"></span>Watched company<span class="dot" style="background:#2dd4bf"></span>Company<span class="dot" style="background:#94a3b8"></span>Person<br>
<span class="dot" style="background:#60a5fa"></span>Parent<span class="dot" style="background:#a78bfa"></span>Owner<span class="dot" style="background:#34d399"></span>Customer<span class="dot" style="background:#fbbf24"></span>Supplier<span class="dot" style="background:#f472b6"></span>Partner</div>
</section></main>
<script>
const $=s=>document.querySelector(s);let cur=null,hops=1,G=null,pathPick=false,hl=new Set();
let api=(p)=>fetch(p).then(r=>r.json());const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

// ---- opening: original eye + radar (blinks, looks around, links dots)
(function(){const sp=$('#splash'),pupil=$('#pupil'),lid=$('#lid'),net=$('#net'),tag=$('#sTag');const t0=Date.now();
 const look=()=>{const a=Math.random()*6.28,r=8+Math.random()*26;pupil.style.transform=`translate(${Math.cos(a)*r}px,${Math.sin(a)*r*.55}px)`};
 const blink=()=>{lid.style.transform='scale(1,1)';setTimeout(()=>lid.style.transform='scale(1,0)',150)};
 const li=setInterval(look,650),bi=setInterval(blink,2300);setTimeout(blink,500);
 const pts=[];for(let i=0;i<16;i++){const a=i/16*6.28+Math.random()*.3,r=120+Math.random()*60;pts.push([200+Math.cos(a)*r,200+Math.sin(a)*r])}
 net.innerHTML=pts.map((p,i)=>{const q=pts[(i+3+Math.floor(Math.random()*5))%16];return `<line class="edge" x1="${p[0]}" y1="${p[1]}" x2="${q[0]}" y2="${q[1]}"/>`}).join('')+pts.map(p=>`<circle class="node" cx="${p[0]}" cy="${p[1]}" r="4"/>`).join('');
 const nodes=[...net.querySelectorAll('.node')],edges=[...net.querySelectorAll('.edge')];let k=0;
 const ni=setInterval(()=>{if(k<nodes.length){nodes[k].classList.add('on');if(edges[k-1])edges[k-1].classList.add('on')}k++},140);
 const msgs=['Opening the database…','Matching companies by ID…','Tracing relationships…','Watching for new links…'];let m=0;
 const mi=setInterval(()=>{tag.textContent=msgs[Math.min(m++,msgs.length-1)]},700);
 window.splashDone=(s)=>{$('#sCount').textContent=`${s.entities.toLocaleString()} companies · ${s.links.toLocaleString()} links · ${s.hosts.length} watched`;
  setTimeout(()=>{sp.classList.add('gone');setTimeout(()=>{clearInterval(li);clearInterval(bi);clearInterval(ni);clearInterval(mi);sp.remove()},900)},Math.max(0,3400-(Date.now()-t0)))};
 sp.onclick=()=>{sp.classList.add('gone');setTimeout(()=>sp.remove(),900)};})();
const busy=(on)=>{const l=document.querySelector('header .logo');l.classList.toggle('busy',on);if(on){const p=$('#hpupil');p.style.transform=`translate(${(Math.random()-.5)*8}px,${(Math.random()-.5)*4}px)`}};
const _api=api;api=async p=>{busy(true);try{return await _api(p)}finally{setTimeout(()=>busy(false),400)}};
async function status(){const s=await api('/api/status');if(window.splashDone){splashDone(s);window.splashDone=null}$('#stat').innerHTML=`${s.entities.toLocaleString()} entities · ${s.links.toLocaleString()} links · ${s.aliases.toLocaleString()} names<br>`+(s.last_run?`Last refresh ${esc(s.last_run.finished||s.last_run.started)}`:'Not refreshed yet');
 $('#hosts').innerHTML=s.hosts.map(h=>`<span class="chip host" style="cursor:pointer" onclick="openE(${h.id})">${esc(h.name)}</span>`).join('');
 $('#recent').innerHTML=s.recent.map(r=>`<div class="rel dim">${esc(r.a)} → ${esc(r.b)} <small>(${r.type.replace(/_/g,' ')})</small></div>`).join('')}
let t;$('#q').oninput=()=>{clearTimeout(t);t=setTimeout(async()=>{const v=$('#q').value.trim();if(!v){$('#res').innerHTML='';return}
 const r=await api('/api/search?q='+encodeURIComponent(v));$('#res').innerHTML=r.map(x=>`<div onclick="pick(${x.id})"><span class="${x.is_host?'host':''}">${esc(x.name)}</span> <small>${x.links} links${x.alias.toLowerCase()!=x.name.toLowerCase()?' · as “'+esc(x.alias)+'”':''}</small></div>`).join('')||'<p class="dim">No match</p>'},200)};
function pick(id){$('#res').innerHTML='';$('#q').value='';if(pathPick&&cur){pathPick=false;findPath(cur,id)}else openE(id)}
async function openE(id){cur=id;const e=await api('/api/entity?id='+id);$('#title').textContent=e.name;
 const groups={};e.rels.forEach(r=>{(groups[r.phrase]=groups[r.phrase]||[]).push(r)});
 $('#ent').innerHTML=`<h2 class="${e.is_host?'host':''}">${esc(e.name)}</h2><div class="dim">${e.kind}${e.country?' · '+esc(e.country):''} · first seen ${esc(e.first_seen.slice(0,10))}</div>
 <h3>IDs</h3>${e.ids.map(i=>`<span class="chip">${i.id_type.toUpperCase()} ${esc(i.value)}</span>`).join('')||'<span class="dim">none yet</span>'}
 <h3>Also known as (${e.aliases.length})</h3>${e.aliases.map(a=>`<span class="chip" title="${esc(a.source)}">${esc(a.alias)}</span>`).join('')}
 ${Object.entries(groups).map(([k,v])=>`<h3>${esc(e.name.split(' ').slice(0,3).join(' '))} ${esc(k)} (${v.length})</h3>`+v.slice(0,60).map(r=>`<div class="rel"><a onclick="openE(${r.oid})" class="${r.ohost?'host':''}">${esc(r.other)}</a> <small class="dim">${esc(r.source)}${r.value?' · '+esc(r.value):''}</small></div>`).join('')+(v.length>60?`<div class="dim">+${v.length-60} more</div>`:'')).join('')}`;
 hl=new Set();$('#pathBox').style.display='none';draw()}
document.querySelectorAll('[data-h]').forEach(b=>b.onclick=()=>{hops=+b.dataset.h;hl=new Set();$('#pathBox').style.display='none';document.querySelectorAll('[data-h]').forEach(x=>x.classList.toggle('on',x===b));draw()});
$('#pathBtn').onclick=()=>{if(!cur)return;pathPick=true;$('#q').focus();$('#q').placeholder='Pick the company to connect to…'};
async function findPath(a,b){const p=await api(`/api/path?a=${a}&b=${b}`);const box=$('#pathBox');box.style.display='block';$('#q').placeholder='Search any company, alias or former name…';
 if(!p.found){box.innerHTML='No connection found within 6 steps.';return}
 hl=new Set(p.steps.flatMap(s=>[s.from_id,s.to_id]));hops=Math.max(hops,1);
 box.innerHTML=`<b>${p.steps.length} step${p.steps.length>1?'s':''}:</b> `+p.steps.map(s=>`${esc(s.from)} <span class="dim">${esc(s.phrase)}</span> ${esc(s.to)} <small class="dim">[${esc(s.source)}]</small>`).join('<br>→ ');
 const chain=[p.steps[0].from_id,...p.steps.map(s=>s.to_id)];drawPath(chain)}
async function drawPath(chain){G=await api('/api/graph_ids?ids='+chain.join(','));const W=cv.clientWidth,H=cv.clientHeight,byId={};
 G.nodes.forEach(n=>byId[n.id]=n);chain.forEach((id,i)=>{const n=byId[id];n.x=80+(W-340)*i/Math.max(1,chain.length-1);n.y=H/2-60+(i%2?-70:70)});
 G.edges.forEach(e=>{e.s=byId[e.a];e.t=byId[e.b]});G.byId=byId;cancelAnimationFrame(raf);paint()}
// ---- simple force layout on canvas
const cv=$('#cv'),cx=cv.getContext('2d');let raf;
async function draw(){if(!cur)return;G=await api(`/api/graph?id=${cur}&hops=${hops}`);const W=cv.clientWidth,H=cv.clientHeight;
 const byId={};G.nodes.forEach((n,i)=>{const a=i*2.399,r=40+Math.sqrt(i)*28*(1+n.depth*.3);n.x=W/2+Math.cos(a)*r;n.y=H/2+Math.sin(a)*r;n.vx=n.vy=0;byId[n.id]=n});
 G.edges.forEach(e=>{e.s=byId[e.a];e.t=byId[e.b]});G.byId=byId;let k=0;cancelAnimationFrame(raf);
 const step=()=>{k++;const N=G.nodes;for(let i=0;i<N.length;i++)for(let j=i+1;j<N.length;j++){const a=N[i],b=N[j];let dx=a.x-b.x,dy=a.y-b.y,d=Math.hypot(dx,dy)||1;if(d<260){const f=900/(d*d);a.vx+=dx/d*f;a.vy+=dy/d*f;b.vx-=dx/d*f;b.vy-=dy/d*f}}
  G.edges.forEach(e=>{if(!e.s||!e.t)return;const dx=e.t.x-e.s.x,dy=e.t.y-e.s.y,d=Math.hypot(dx,dy)||1,f=(d-90)*.01;e.s.vx+=dx/d*f;e.s.vy+=dy/d*f;e.t.vx-=dx/d*f;e.t.vy-=dy/d*f});
  N.forEach(n=>{if(n.id===cur){n.x=W/2;n.y=H/2+20;return}n.vx+=(W/2-n.x)*.0015;n.vy+=(H/2-n.y)*.0015;n.x+=n.vx*.55;n.y+=n.vy*.55;n.vx*=.6;n.vy*=.6;n.x=Math.max(20,Math.min(W-20,n.x));n.y=Math.max(70,Math.min(H-30,n.y))});
  paint();if(k<260)raf=requestAnimationFrame(step)};step()}
function paint(){const W=cv.width=cv.clientWidth*devicePixelRatio,H=cv.height=cv.clientHeight*devicePixelRatio;cx.setTransform(devicePixelRatio,0,0,devicePixelRatio,0,0);cx.clearRect(0,0,W,H);
 const col={parent_of:'#60a5fa',owns_stake_in:'#a78bfa',customer_of:'#34d399',supplier_of:'#fbbf24',partner_of:'#f472b6',officer_of:'#64748b'};
 G.edges.forEach(e=>{if(!e.s||!e.t)return;const on=hl.size&&hl.has(e.a)&&hl.has(e.b);cx.strokeStyle=on?'#ffffff':col[e.type]||'#475569';cx.globalAlpha=hl.size&&!on?.15:.55;cx.lineWidth=on?3:1;cx.beginPath();cx.moveTo(e.s.x,e.s.y);cx.lineTo(e.t.x,e.t.y);cx.stroke()});cx.globalAlpha=1;
 const many=G.nodes.length>60;cx.font='11px sans-serif';
 if(G.nodes.length<12)G.edges.forEach(e=>{if(!e.s||!e.t)return;cx.fillStyle='#8aa0bb';cx.fillText(e.type.replace(/_/g,' '),(e.s.x+e.t.x)/2+6,(e.s.y+e.t.y)/2-6)});G.nodes.forEach(n=>{const big=n.id===cur||n.is_host,dim=hl.size&&!hl.has(n.id);cx.globalAlpha=dim?.3:1;cx.fillStyle=n.is_host?'#f5c451':n.kind==='person'?'#94a3b8':'#2dd4bf';cx.beginPath();cx.arc(n.x,n.y,big?11:5,0,7);cx.fill();
  if(big||!many||hl.has(n.id)){cx.fillStyle='#dbe7f5';cx.font=(big?'bold 13px':'11px')+' sans-serif';cx.fillText(n.name.slice(0,34),n.x+(big?14:8),n.y+4)}});cx.globalAlpha=1}
cv.onclick=ev=>{if(!G)return;const r=cv.getBoundingClientRect(),x=ev.clientX-r.left,y=ev.clientY-r.top;let best=null,bd=14;G.nodes.forEach(n=>{const d=Math.hypot(n.x-x,n.y-y);if(d<bd){bd=d;best=n}});if(best)openE(best.id)};
window.onresize=()=>G&&paint();status();setInterval(status,60000);
</script></body></html>"""


# ---------------------------------------------------------------- schedule
PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.shkrdr.nightly</string>
<key>ProgramArguments</key><array><string>{py}</string><string>{script}</string><string>collect</string>
<string>--watchlist</string><string>{wl}</string><string>--email</string><string>{email}</string></array>
<key>StartCalendarInterval</key><dict><key>Hour</key><integer>2</integer><key>Minute</key><integer>0</integer></dict>
<key>StandardOutPath</key><string>{log}</string><key>StandardErrorPath</key><string>{log}</string>
<key>WorkingDirectory</key><string>{here}</string>
</dict></plist>
"""


def schedule(email):
    if sys.platform != "darwin":
        sys.exit("The schedule command sets up macOS. On Windows, use Task Scheduler to run: "
                 f"{sys.executable} {os.path.abspath(__file__)} collect --watchlist watchlist.txt --email {email}")
    wl = os.path.join(HERE, "watchlist.txt")
    if not os.path.exists(wl):
        open(wl, "w").write("# one company or ticker per line\nLockheed Martin\nTesla\nSpace Exploration Technologies\n")
    path = os.path.expanduser("~/Library/LaunchAgents/com.shkrdr.nightly.plist")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(PLIST.format(py=sys.executable, script=os.path.abspath(__file__), wl=wl, email=email,
                             log=os.path.join(HERE, "nightly.log"), here=HERE))
    os.system(f'launchctl unload "{path}" 2>/dev/null; launchctl load "{path}"')
    print(f"Nightly refresh set for 2:00 AM (log: {os.path.join(HERE, 'nightly.log')}).")
    print(f"Edit {wl} to change which companies are watched. Your Mac must be awake or plugged in.")


def open_window(url, app_mode):
    """Its own window when a Chromium browser is installed; otherwise the default browser."""
    if app_mode and sys.platform == "darwin":
        for b in ("Google Chrome", "Brave Browser", "Microsoft Edge", "Chromium"):
            if os.path.exists(f"/Applications/{b}.app") or os.path.exists(os.path.expanduser(f"~/Applications/{b}.app")):
                os.system(f'open -na "{b}" --args --app="{url}" --new-window --window-size=1440,900')
                return
    if app_mode and sys.platform.startswith("win"):
        for exe in (r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"):
            if os.path.exists(exe):
                os.system(f'start "" "{exe}" --app="{url}"')
                return
    import webbrowser
    webbrowser.open(url)


# -------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=f"{APP_NAME}: semi-live company relationship radar")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="pull public data and update the database")
    c.add_argument("companies", nargs="*")
    c.add_argument("--watchlist", help="text file, one company per line")
    c.add_argument("--email", required=True, help="contact the SEC requires in requests")
    c.add_argument("--sam-key", default=os.environ.get("SAM_API_KEY", ""))
    c.add_argument("--ch-key", default=os.environ.get("COMPANIES_HOUSE_API_KEY", ""))
    c.add_argument("--years", type=int, default=5)
    i = sub.add_parser("import", help="load SPDR CSV sets from a folder")
    i.add_argument("folder")
    s = sub.add_parser("serve", help="open the local web page")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-browser", action="store_true")
    s.add_argument("--app", action="store_true", help="open in its own window (no browser tabs or address bar)")
    sc = sub.add_parser("schedule", help="macOS: refresh every night at 2:00 AM")
    sc.add_argument("--email", required=True)
    sub.add_parser("status", help="show database totals")
    it = sub.add_parser("intel", help="sanctions screening, machine-learned name matching, suggested links, watch flags")
    it.add_argument("--no-download", action="store_true", help="use the lists already downloaded")
    sub.add_parser("review", help="confirm or reject possible sanctions matches, one at a time")
    a = ap.parse_args()

    store = Store()
    if a.cmd in ("collect", "import"):
        started = now()
        if a.cmd == "collect":
            names = list(a.companies)
            if a.watchlist:
                names += [l.strip() for l in open(a.watchlist, encoding="utf-8") if l.strip() and not l.startswith("#")]
            if not names:
                sys.exit("give company names or --watchlist")
            collect(store, names, a.email, a.sam_key, a.ch_key, a.years)
            what = ", ".join(names)
        else:
            n = import_folder(store, a.folder)
            what = f"import {n} CSV sets from {a.folder}"
        store.db.execute("INSERT INTO runs(started, finished, what, new_entities, new_links) VALUES(?,?,?,?,?)",
                         (started, now(), what, store.new_entities, store.new_links))
        store.commit()
        print(f"\nDone: {store.new_entities} new entities, {store.new_links} new links.")
        intel.run_all(store.db, HERE, download=(a.cmd == "collect"))
    elif a.cmd == "intel":
        intel.run_all(store.db, HERE, download=not a.no_download)
    elif a.cmd == "review":
        intel.review(store.db)
    elif a.cmd == "serve":
        url = f"http://127.0.0.1:{a.port}"
        print(f"{APP_NAME} running at {url}  (Ctrl+C to stop)")
        try:
            server = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(store))
        except OSError:   # already running: just open another window
            server = None
            print("Already running.")
        if not a.no_browser:
            open_window(url, a.app)
        if server:
            server.serve_forever()
    elif a.cmd == "schedule":
        schedule(a.email)
    elif a.cmd == "status":
        s = status_json(store)
        print(f"{s['entities']} entities, {s['links']} links, {s['aliases']} names; watched: "
              + ", ".join(h["name"] for h in s["hosts"]))


if __name__ == "__main__":
    main()
