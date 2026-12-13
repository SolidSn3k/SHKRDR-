#!/usr/bin/env python3
"""
SPDR Public Data Builder (v6.18 sources)
Author: Billy Orellana

Builds a Capital IQ-style company workbook for SPDR-map using ONLY free,
public data sources (no Capital IQ). One .xlsx per host company with sheets:

  Corporate Tree | Customers | Suppliers | Strategic Alliances | Professionals
  (same layout as the Capital IQ export, so SPDR-map makes the same connections;
  ownership % and investors are in the Corporate Tree, like Capital IQ)
  plus Company Profile | Financials | Government Contracts | Sources

Sources:
  - SEC EDGAR     : tickers/exchange, profile, financials (XBRL), Exhibit 21 subsidiaries
  - GLEIF (LEI)   : direct/ultimate parents and direct children (global)
  - SAM.gov       : UEI, CAGE, registration, immediate/ultimate owner (free API key)
  - USAspending   : prime contracts (agency = customer), subcontracts (customer/supplier)
  - Wikidata      : parents, subsidiaries, owners (with % where recorded),
                    partnerships, executives, HQ, industry
  - SEC full-text : other companies' 10-Ks that name the host as a major customer (suppliers)
  - SEC 13D/13G   : investors that reported owning 5%+ of the host
  - FDIC BankFind : bank holding company and its insured banks (banks only)
  - UK Companies House : UK owners with significant control and officers (free API key)
  - ICIJ Offshore Leaks: possible offshore-entity name matches (flag only, not proof)

Run on a personal, internet-connected computer. Uses no government/work data.

Setup:
  pip install requests openpyxl

Examples:
  python spdr_public_data.py "Lockheed Martin" --email you@gmail.com
  python spdr_public_data.py LMT BA GE --email you@gmail.com --sam-key YOUR_KEY
  python spdr_public_data.py --list companies.txt --email you@gmail.com --out output

  --format  csv | xlsx | both (default both). CSV = one file per sheet, named
            "<Host> - <Sheet>.csv". Add all of one company's CSVs to SPDR-map card A
            at the same time and they load as one workbook.
  --email   required by SEC (they ask every script to identify itself)
  --sam-key optional; free at sam.gov (Account Details > API Key). Also reads SAM_API_KEY env var.
  --ch-key  optional; free UK Companies House key (developer.company-information.service.gov.uk).
            Also reads COMPANIES_HOUSE_API_KEY env var.
"""

import argparse
import csv
import datetime as dt
import html
import os
import re
import sys
import time
from collections import defaultdict

import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

TODAY = dt.date.today()
TIMEOUT = 40
SUFFIXES = {
    "inc", "incorporated", "corp", "corporation", "co", "company", "llc", "ltd",
    "limited", "plc", "lp", "llp", "sa", "ag", "nv", "bv", "gmbh", "the", "holdings",
    "holding", "group", "intl", "international",
}


# ----------------------------------------------------------------- helpers
def norm(name):
    s = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower().replace("&", " and "))
    return " ".join(w for w in s.split() if w not in SUFFIXES)


def similar(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.85
    wa, wb = set(a.split()), set(b.split())
    return len(wa & wb) / max(len(wa | wb), 1)


def log(msg):
    print(msg, flush=True)


class Http:
    def __init__(self, email):
        self.s = requests.Session()
        self.ua = f"SPDR Public Data Builder ({email})"
        self.last = 0.0

    def _wait(self):
        gap = time.time() - self.last
        if gap < 0.15:  # keeps well under SEC's 10 requests/second
            time.sleep(0.15 - gap)
        self.last = time.time()

    def get(self, url, params=None, headers=None, as_text=False, auth=None):
        h = {"User-Agent": self.ua, "Accept-Encoding": "gzip, deflate"}
        h.update(headers or {})
        for attempt in range(4):
            self._wait()
            try:
                r = self.s.get(url, params=params, headers=h, timeout=TIMEOUT, auth=auth)
            except requests.RequestException as e:
                if attempt == 3:
                    log(f"    ! request failed: {url} ({e})")
                    return None
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 404:
                return None
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** (attempt + 1))
                continue
            if r.status_code >= 400:
                log(f"    ! HTTP {r.status_code}: {url}")
                return None
            if as_text:
                return r.text
            try:
                return r.json()
            except ValueError:
                return None
        return None

    def post(self, url, payload):
        for attempt in range(4):
            self._wait()
            try:
                r = self.s.post(url, json=payload, headers={"User-Agent": self.ua}, timeout=TIMEOUT)
            except requests.RequestException:
                time.sleep(2 ** attempt)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** (attempt + 1))
                continue
            if r.status_code >= 400:
                log(f"    ! HTTP {r.status_code}: {url} {r.text[:200]}")
                return None
            return r.json()
        return None


class Host:
    """Everything collected for one host company."""

    def __init__(self, query):
        self.query = query
        self.name = query
        self.ticker = ""
        self.cik = ""
        self.exchange = ""
        self.profile = {}          # field -> value
        self.tree = []             # Corporate Tree rows
        self.customers = []
        self.suppliers = []
        self.alliances = []
        self.ownership = []
        self.financials = []
        self.contracts = []
        self.executives = []
        self.sources = []          # (source, what, url)

    @property
    def label(self):
        if self.ticker and self.exchange:
            return f"{self.name} ({self.exchange}:{self.ticker})"
        return self.name

    def prof(self, key, value, source):
        if value in (None, "", []):
            return
        if key not in self.profile:
            self.profile[key] = (value, source)


# --------------------------------------------------------------- SEC EDGAR
SEC_EXCH = {"NYSE": "NYSE", "Nasdaq": "NasdaqGS", "NASDAQ": "NasdaqGS", "CBOE": "CBOE", "OTC": "OTCPK"}
_SEC_TICKERS = None


def sec_tickers(http):
    global _SEC_TICKERS
    if _SEC_TICKERS is None:
        data = http.get("https://www.sec.gov/files/company_tickers_exchange.json") or {}
        fields = data.get("fields", [])
        _SEC_TICKERS = [dict(zip(fields, row)) for row in data.get("data", [])]
    return _SEC_TICKERS


def sec_find(http, query):
    rows = sec_tickers(http)
    q = query.strip()
    if q.isupper() and len(q) <= 6:
        for r in rows:
            if (r.get("ticker") or "").upper() == q:
                return r
    best, score = None, 0.0
    for r in rows:
        sc = similar(q, r.get("name"))
        if sc > score or (sc == score and best and len(r["name"]) < len(best["name"])):
            best, score = r, sc
    return best if score >= 0.85 else None


def sec_collect(http, h):
    log("  - SEC EDGAR")
    hit = sec_find(http, h.query)
    if not hit:
        log("    not an SEC filer (private or foreign) - skipping SEC")
        return
    cik = int(hit["cik"])
    cik10 = f"{cik:010d}"
    h.ticker = hit.get("ticker") or ""
    h.cik = cik10
    h.exchange = SEC_EXCH.get(hit.get("exchange") or "", hit.get("exchange") or "")
    sub = http.get(f"https://data.sec.gov/submissions/CIK{cik10}.json")
    if not sub:
        return
    h.name = sub.get("name") or h.name
    url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik10}"
    h.sources.append(("SEC EDGAR", "Filer profile", url))
    h.prof("SEC CIK", cik10, "SEC")
    h.prof("Ticker(s)", ", ".join(sub.get("tickers") or []), "SEC")
    h.prof("Exchange(s)", ", ".join(sub.get("exchanges") or []), "SEC")
    h.prof("Industry (SIC)", f'{sub.get("sic", "")} {sub.get("sicDescription", "")}'.strip(), "SEC")
    h.prof("State of Incorporation", sub.get("stateOfIncorporation"), "SEC")
    h.prof("Fiscal Year End", sub.get("fiscalYearEnd"), "SEC")
    h.prof("EIN", sub.get("ein"), "SEC")
    h.prof("Website", sub.get("website"), "SEC")
    h.prof("Phone", sub.get("phone"), "SEC")
    biz = (sub.get("addresses") or {}).get("business") or {}
    addr = ", ".join(x for x in [biz.get("street1"), biz.get("city"), biz.get("stateOrCountry"), biz.get("zipCode")] if x)
    h.prof("HQ Address", addr, "SEC")
    former = [f.get("name") for f in sub.get("formerNames") or [] if f.get("name")]
    h.prof("Former Names", "; ".join(former), "SEC")

    # Financials (XBRL company facts)
    facts = http.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json")
    if facts:
        h.sources.append(("SEC EDGAR", "XBRL financials", f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"))
        sec_financials(h, facts)

    # Exhibit 21 subsidiaries from the latest 10-K
    recent = (sub.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    for i, form in enumerate(forms):
        if form in ("10-K", "10-K405", "20-F"):
            acc = recent["accessionNumber"][i]
            filed = recent["filingDate"][i]
            sec_exhibit21(http, h, cik, acc, filed)
            break


FIN_TAGS = [
    ("Revenue", ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"]),
    ("Gross Profit", ["GrossProfit"]),
    ("Operating Income", ["OperatingIncomeLoss"]),
    ("Net Income", ["NetIncomeLoss"]),
    ("Total Assets", ["Assets"]),
    ("Total Liabilities", ["Liabilities"]),
    ("Shareholders' Equity", ["StockholdersEquity"]),
    ("Cash & Equivalents", ["CashAndCashEquivalentsAtCarryingValue"]),
    ("Long-Term Debt", ["LongTermDebtNoncurrent", "LongTermDebt"]),
    ("Operating Cash Flow", ["NetCashProvidedByUsedInOperatingActivities"]),
    ("Capital Expenditures", ["PaymentsToAcquirePropertyPlantAndEquipment"]),
    ("R&D Expense", ["ResearchAndDevelopmentExpense"]),
]


def sec_financials(h, facts):
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    for label, tags in FIN_TAGS:
        by_year = {}
        for tag in tags:
            units = (gaap.get(tag) or {}).get("units") or {}
            for item in units.get("USD", []):
                if item.get("form") not in ("10-K", "20-F") or item.get("fp") != "FY":
                    continue
                start, end = item.get("start"), item.get("end", "")
                if start:  # duration facts: keep full-year periods only
                    try:
                        days = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days
                    except ValueError:
                        continue
                    if days < 330 or days > 380:
                        continue
                year = end[:4]
                prev = by_year.get(year)
                if not prev or item.get("filed", "") > prev.get("filed", ""):
                    by_year[year] = item
            if by_year:
                break
        for year in sorted(by_year, reverse=True)[:5]:
            it = by_year[year]
            h.financials.append([label, f"FY{year}", it.get("end"), it.get("val"), "USD", it.get("form"), "SEC EDGAR XBRL"])


def strip_tags(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def sec_exhibit21(http, h, cik, acc, filed):
    folder = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}"
    idx = http.get(f"{folder}/index.json")
    if not idx:
        return
    items = (idx.get("directory") or {}).get("item") or []
    ex = [i["name"] for i in items if re.search(r"ex[-_]?21", i.get("name", ""), re.I)
          and i["name"].lower().endswith((".htm", ".html", ".txt"))]
    if not ex:
        log("    no Exhibit 21 in latest annual report")
        return
    url = f"{folder}/{ex[0]}"
    doc = http.get(url, as_text=True)
    if not doc:
        return
    h.sources.append(("SEC EDGAR", f"Exhibit 21 subsidiaries (filed {filed})", url))
    subs = []
    rows = re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", doc)
    if rows:
        for row in rows:
            cells = [strip_tags(c) for c in re.findall(r"(?is)<t[dh][^>]*>(.*?)</t[dh]>", row)]
            cells = [c for c in cells if c and c not in ("\xa0",)]
            if not cells:
                continue
            name = cells[0]
            juris = cells[-1] if len(cells) > 1 else ""
            subs.append((name, juris))
    else:  # plain text / paragraph layout
        text = strip_tags(doc) if "<" in doc else doc
        for line in re.split(r"\n|(?<=\))\s{2,}", text):
            line = line.strip()
            if len(line) > 3:
                subs.append((line, ""))
    skip = re.compile(r"(?i)^(name|subsidiar|jurisdiction|state or|exhibit|list of|organized|percent|\(?\d+\)?$)")
    seen = set()
    for name, juris in subs:
        if skip.search(name) or len(name) > 150 or norm(name) in seen or similar(name, h.name) == 1.0:
            continue
        seen.add(norm(name))
        h.tree.append({"Company Name": name, "Relationship": "Subsidiary", "Parent Company": h.label,
                       "Ownership %": "", "Country/Jurisdiction": juris, "Identifier": "",
                       "Source": "SEC 10-K Exhibit 21"})
    log(f"    {len(seen)} subsidiaries from Exhibit 21")


# ------------------------------------------------------------------- GLEIF
GLEIF = "https://api.gleif.org/api/v1"
GLEIF_HDR = {"Accept": "application/vnd.api+json"}


def gleif_name(rec):
    ent = (rec.get("attributes") or {}).get("entity") or {}
    return (ent.get("legalName") or {}).get("name", "")


def gleif_country(rec):
    ent = (rec.get("attributes") or {}).get("entity") or {}
    return (ent.get("legalAddress") or {}).get("country", "")


def gleif_collect(http, h):
    log("  - GLEIF (LEI corporate tree)")
    # Exact legal-name lookups first (SEC names are abbreviated, e.g. "CORP"), then a wider full-text search.
    variants = [h.name, h.query]
    for v in list(variants):
        variants.append(re.sub(r"(?i)\bcorp\.?$", "Corporation", v))
        variants.append(re.sub(r"(?i)\binc\.?$", "Inc.", v))
    cands = []
    for v in dict.fromkeys(x.strip() for x in variants if x.strip()):
        res = http.get(f"{GLEIF}/lei-records", params={"filter[entity.legalName]": v, "page[size]": 10}, headers=GLEIF_HDR)
        cands += (res or {}).get("data") or []
    if not any(norm(gleif_name(c)) == norm(h.name) for c in cands):
        res = http.get(f"{GLEIF}/lei-records", params={"filter[fulltext]": short_name(h.name), "page[size]": 50}, headers=GLEIF_HDR)
        cands += (res or {}).get("data") or []
    best, score = None, 0.0
    for c in cands:
        st = ((c.get("attributes") or {}).get("entity") or {}).get("status")
        sc = (2.0 if norm(gleif_name(c)) == norm(h.name) else similar(h.name, gleif_name(c))) + (0.01 if st == "ACTIVE" else 0)
        if sc > score:
            best, score = c, sc
    if not best or score < 0.85:
        log("    no confident LEI match")
        return
    lei = best["id"]
    h.prof("LEI", lei, "GLEIF")
    h.prof("Legal Name (LEI)", gleif_name(best), "GLEIF")
    h.prof("Country (LEI legal address)", gleif_country(best), "GLEIF")
    h.sources.append(("GLEIF", "LEI record and relationships", f"https://search.gleif.org/#/record/{lei}"))

    for rel, label in (("direct-parent", "Direct Parent"), ("ultimate-parent", "Ultimate Parent")):
        p = http.get(f"{GLEIF}/lei-records/{lei}/{rel}", headers=GLEIF_HDR)
        if p and p.get("data"):
            rec = p["data"]
            h.tree.append({"Company Name": gleif_name(rec), "Relationship": label, "Parent Company": "",
                           "Ownership %": "", "Country/Jurisdiction": gleif_country(rec),
                           "Identifier": f"LEI {rec['id']}", "Source": "GLEIF"})
            h.prof(label, gleif_name(rec), "GLEIF")

    count, page = 0, 1
    while page <= 10:
        res = http.get(f"{GLEIF}/lei-records/{lei}/direct-children",
                       params={"page[size]": 200, "page[number]": page}, headers=GLEIF_HDR)
        data = (res or {}).get("data") or []
        for rec in data:
            h.tree.append({"Company Name": gleif_name(rec), "Relationship": "Subsidiary (direct)",
                           "Parent Company": h.label, "Ownership %": "",
                           "Country/Jurisdiction": gleif_country(rec),
                           "Identifier": f"LEI {rec['id']}", "Source": "GLEIF"})
            count += 1
        last = (((res or {}).get("meta") or {}).get("pagination") or {}).get("lastPage", 1)
        if page >= last:
            break
        page += 1
    log(f"    {count} direct subsidiaries with LEIs")


# ----------------------------------------------------------------- SAM.gov
def sam_collect(http, h, key):
    if not key:
        log("  - SAM.gov skipped (no --sam-key)")
        return
    log("  - SAM.gov")
    res = http.get("https://api.sam.gov/entity-information/v3/entities", params={
        "api_key": key, "legalBusinessName": h.name, "registrationStatus": "A",
        "includeSections": "entityRegistration,coreData"})
    ents = (res or {}).get("entityData") or []
    shown = 0
    for e in ents:
        reg = e.get("entityRegistration") or {}
        nm = reg.get("legalBusinessName", "")
        if similar(h.name, nm) < 0.85:
            continue
        shown += 1
        uei, cage = reg.get("ueiSAM", ""), reg.get("cageCode", "")
        if shown == 1:
            h.prof("UEI", uei, "SAM.gov")
            h.prof("CAGE", cage, "SAM.gov")
            h.prof("SAM Registration Expires", reg.get("registrationExpirationDate"), "SAM.gov")
        else:
            h.tree.append({"Company Name": nm, "Relationship": "Related SAM registration (same name)",
                           "Parent Company": "", "Ownership %": "", "Country/Jurisdiction": "",
                           "Identifier": f"UEI {uei} / CAGE {cage}", "Source": "SAM.gov"})
        hier = (e.get("coreData") or {}).get("entityHierarchyInformation") or {}
        for k, label in (("immediateParentEntity", "Immediate Owner (SAM)"),
                         ("intermediateParentEntities", "Intermediate Owner (SAM)"),
                         ("ultimateParentEntity", "Highest-Level Owner (SAM)")):
            vals = hier.get(k) or hier.get(k + "Information")
            for v in (vals if isinstance(vals, list) else [vals]):
                if isinstance(v, dict) and (v.get("legalBusinessName") or v.get("uei")):
                    h.tree.append({"Company Name": v.get("legalBusinessName", ""), "Relationship": label,
                                   "Parent Company": "", "Ownership %": "", "Country/Jurisdiction": "",
                                   "Identifier": f"UEI {v.get('uei', '')}", "Source": "SAM.gov"})
    if shown:
        h.sources.append(("SAM.gov", f"{shown} active registration(s)", "https://sam.gov/search/?index=ei"))
    log(f"    {shown} matching registration(s)")


# ------------------------------------------------------------- USAspending
USA = "https://api.usaspending.gov/api/v2/search/spending_by_award/"


def usa_collect(http, h, years):
    log("  - USAspending (contracts and subcontracts)")
    start = dt.date(TODAY.year - years, 10, 1).isoformat()
    period = [{"start_date": start, "end_date": TODAY.isoformat()}]
    codes = ["A", "B", "C", "D"]

    # Prime contracts: agencies are the host's customers
    agency_tot = defaultdict(float)
    for page in range(1, 6):
        res = http.post(USA, {
            "filters": {"recipient_search_text": [h.name], "award_type_codes": codes, "time_period": period},
            "fields": ["Award ID", "Recipient Name", "Award Amount", "Awarding Agency", "Awarding Sub Agency",
                       "Start Date", "End Date", "Description", "generated_internal_id"],
            "sort": "Award Amount", "order": "desc", "limit": 100, "page": page})
        rows = (res or {}).get("results") or []
        for r in rows:
            if similar(h.name, r.get("Recipient Name")) < 0.6:
                continue
            amt = r.get("Award Amount") or 0
            h.contracts.append(["Prime contract", r.get("Award ID"), r.get("Recipient Name"),
                                r.get("Awarding Agency"), r.get("Awarding Sub Agency"), amt,
                                r.get("Start Date"), r.get("End Date"), (r.get("Description") or "")[:300],
                                f"https://www.usaspending.gov/award/{r.get('generated_internal_id', '')}"])
            agency_tot[(r.get("Awarding Agency"), r.get("Awarding Sub Agency"))] += float(amt)
        if not (res or {}).get("page_metadata", {}).get("hasNext"):
            break
    for (agency, sub), tot in sorted(agency_tot.items(), key=lambda x: -x[1]):
        h.customers.append({"Company Name": sub or agency, "Relationship": "Customer (U.S. Government)",
                            "Details": f"{agency} / {sub}", "Value (USD)": round(tot, 2),
                            "Source": "USAspending prime contracts"})

    # Subcontracts: host as prime -> subs are suppliers; host as sub -> prime is customer
    sup_tot, cust_tot = defaultdict(float), defaultdict(float)
    for page in range(1, 6):
        res = http.post(USA, {
            "subawards": True,
            "filters": {"recipient_search_text": [h.name], "award_type_codes": codes, "time_period": period},
            "fields": ["Sub-Award ID", "Sub-Awardee Name", "Sub-Award Date", "Sub-Award Amount",
                       "Awarding Agency", "Awarding Sub Agency", "Prime Award ID", "Prime Recipient Name"],
            "sort": "Sub-Award Amount", "order": "desc", "limit": 100, "page": page})
        rows = (res or {}).get("results") or []
        for r in rows:
            prime, sub, amt = r.get("Prime Recipient Name"), r.get("Sub-Awardee Name"), r.get("Sub-Award Amount") or 0
            if similar(h.name, prime) >= 0.6 and similar(h.name, sub) >= 0.6:
                continue   # host subcontracting to itself (another unit of the same company)
            if similar(h.name, prime) >= 0.6 and sub:
                sup_tot[sub] += float(amt)
                kind = "Subcontract (host is prime)"
            elif similar(h.name, sub) >= 0.6 and prime:
                cust_tot[prime] += float(amt)
                kind = "Subcontract (host is sub)"
            else:
                continue
            h.contracts.append([kind, r.get("Sub-Award ID"), f"{prime} -> {sub}", r.get("Awarding Agency"),
                                r.get("Awarding Sub Agency"), amt, r.get("Sub-Award Date"), "",
                                f"Prime award {r.get('Prime Award ID', '')}", ""])
        if not (res or {}).get("page_metadata", {}).get("hasNext"):
            break
    for name, tot in sorted(sup_tot.items(), key=lambda x: -x[1]):
        h.suppliers.append({"Company Name": name, "Relationship": "Supplier (subcontractor)",
                            "Details": "Subcontractor on host's federal prime contracts",
                            "Value (USD)": round(tot, 2), "Source": "USAspending subawards"})
    for name, tot in sorted(cust_tot.items(), key=lambda x: -x[1]):
        h.customers.append({"Company Name": name, "Relationship": "Customer (prime contractor)",
                            "Details": "Host is a subcontractor to this prime",
                            "Value (USD)": round(tot, 2), "Source": "USAspending subawards"})
    h.sources.append(("USAspending", f"Federal contracts since {start}", "https://www.usaspending.gov/search"))
    log(f"    {len(agency_tot)} agency customers, {len(cust_tot)} prime customers, {len(sup_tot)} suppliers")


# ---------------------------------------------------------------- Wikidata
WD_SPARQL = """
SELECT ?prop ?valLabel ?val ?pct ?start ?end WHERE {
  VALUES (?prop ?p ?ps ?pq) {
    ("parent" p:P749 ps:P749 pq:P1107) ("subsidiary" p:P355 ps:P355 pq:P1107)
    ("owned_by" p:P127 ps:P127 pq:P1107) ("owner_of" p:P1830 ps:P1830 pq:P1107)
    ("partner" p:P2652 ps:P2652 pq:P1107) ("member_of" p:P463 ps:P463 pq:P1107)
    ("ceo" p:P169 ps:P169 pq:P1107) ("chair" p:P488 ps:P488 pq:P1107)
    ("founder" p:P112 ps:P112 pq:P1107) ("key_person" p:P3320 ps:P3320 pq:P1107)
    ("hq" p:P159 ps:P159 pq:P1107) ("country" p:P17 ps:P17 pq:P1107)
    ("industry" p:P452 ps:P452 pq:P1107) ("product" p:P1056 ps:P1056 pq:P1107)
  }
  wd:%s ?p ?st . ?st ?ps ?val .
  OPTIONAL { ?st ?pq ?pct . }
  OPTIONAL { ?st pq:P580 ?start . }
  OPTIONAL { ?st pq:P582 ?end . }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
}"""


def wd_collect(http, h):
    log("  - Wikidata")
    res = http.get("https://www.wikidata.org/w/api.php", params={
        "action": "wbsearchentities", "search": h.name, "language": "en", "type": "item", "format": "json", "limit": 7})
    best, score = None, 0.0
    for c in (res or {}).get("search") or []:
        desc = (c.get("description") or "").lower()
        bonus = 0.05 if any(w in desc for w in ("company", "corporation", "manufacturer", "business", "conglomerate", "contractor")) else 0
        sc = similar(h.name, c.get("label")) + bonus
        if sc > score:
            best, score = c, sc
    if not best or score < 0.85:
        log("    no confident Wikidata match")
        return
    qid = best["id"]
    h.prof("Wikidata ID", qid, "Wikidata")
    h.prof("Description", best.get("description"), "Wikidata")
    h.sources.append(("Wikidata", "Corporate facts", f"https://www.wikidata.org/wiki/{qid}"))
    ent = http.get("https://www.wikidata.org/w/api.php", params={
        "action": "wbgetentities", "ids": qid, "props": "aliases|labels", "languages": "en", "format": "json"})
    names = [a.get("value") for a in ((((ent or {}).get("entities") or {}).get(qid) or {}).get("aliases") or {}).get("en", [])]
    h.prof("Also Known As", "; ".join(n for n in names if n), "Wikidata")
    data = http.get("https://query.wikidata.org/sparql", params={"query": WD_SPARQL % qid, "format": "json"},
                    headers={"Accept": "application/sparql-results+json"})
    rows = ((data or {}).get("results") or {}).get("bindings") or []
    seen = set()
    for r in rows:
        prop = r["prop"]["value"]
        val = (r.get("valLabel") or {}).get("value", "")
        if not val or re.fullmatch(r"Q\d+", val):
            continue
        pct = (r.get("pct") or {}).get("value", "")
        if pct:
            try:
                p = float(pct)
                pct = f"{p * 100:.2f}%" if p <= 1 else f"{p:.2f}%"
            except ValueError:
                pass
        start = (r.get("start") or {}).get("value", "")[:10]
        end = (r.get("end") or {}).get("value", "")[:10]
        key = (prop, val, pct, start, end)
        if key in seen:
            continue
        seen.add(key)
        dates = f"{start or '?'} to {end or 'present'}" if (start or end) else ""
        src = "Wikidata"
        if prop == "parent":
            h.tree.append({"Company Name": val, "Relationship": "Parent" + (" (former)" if end else ""),
                           "Parent Company": "", "Ownership %": pct, "Country/Jurisdiction": "",
                           "Identifier": dates, "Source": src})
        elif prop == "subsidiary":
            h.tree.append({"Company Name": val, "Relationship": "Subsidiary" + (" (former)" if end else ""),
                           "Parent Company": h.label, "Ownership %": pct, "Country/Jurisdiction": "",
                           "Identifier": dates, "Source": src})
        elif prop == "owned_by":
            h.ownership.append({"Company Name": val, "Relationship": "Owner / Investor of host",
                                "Ownership %": pct, "Dates": dates, "Source": src})
        elif prop == "owner_of":
            h.ownership.append({"Company Name": val, "Relationship": "Investment / holding of host",
                                "Ownership %": pct, "Dates": dates, "Source": src})
        elif prop in ("partner", "member_of"):
            h.alliances.append({"Company Name": val,
                                "Relationship": "Strategic partner" if prop == "partner" else "Member of (consortium/association)",
                                "Details": dates, "Source": src})
        elif prop in ("ceo", "chair", "founder", "key_person"):
            title = {"ceo": "Chief Executive Officer", "chair": "Chairperson",
                     "founder": "Founder", "key_person": "Key person"}[prop]
            h.executives.append([val, title + (" (former)" if end else ""), dates, src])
        elif prop == "hq":
            h.prof("Headquarters (Wikidata)", val, src)
        elif prop == "country":
            h.prof("Country", val, src)
        elif prop == "industry":
            h.prof("Industry (Wikidata)", (h.profile.get("Industry (Wikidata)", ("",))[0] + "; " + val).strip("; "), src) \
                if "Industry (Wikidata)" not in h.profile else None
        elif prop == "product":
            pass
    log(f"    {len(rows)} facts")



# ------------------------------------------- SEC full-text search + 13D/13G
EFTS = "https://efts.sec.gov/LATEST/search-index"
CUSTOMER_WORDS = ["largest customer", "significant customer", "major customer", "accounted for approximately"]
OWNER_FORMS = "SC 13D,SC 13D/A,SC 13G,SC 13G/A,SCHEDULE 13D,SCHEDULE 13D/A,SCHEDULE 13G,SCHEDULE 13G/A"


def short_name(name):
    s = re.sub(r"[.,]", " ", name or "")
    words = s.split()
    while len(words) > 1 and words[-1].lower() in SUFFIXES:
        words.pop()
    return " ".join(words)


def efts_filers(hit):
    """[(name, cik)] for every company on an EDGAR full-text search hit."""
    src = hit.get("_source") or {}
    out = []
    for dn in src.get("display_names") or []:
        m = re.search(r"\(CIK (\d+)\)", dn)
        name = re.sub(r"\s*\(CIK \d+\)\s*$", "", dn)
        name = re.sub(r"\s*\([A-Z0-9.\-, ]{1,20}\)\s*$", "", name).strip()
        out.append((name, (m.group(1).zfill(10) if m else "")))
    return out


def sec_customer_mentions(http, h, years):
    """Public companies whose 10-K names the host near customer wording -> likely suppliers."""
    log("  - SEC full-text search (10-Ks naming the host as a customer)")
    name = short_name(h.name)
    start = dt.date(TODAY.year - years, 1, 1).isoformat()
    found = {}
    for words in CUSTOMER_WORDS:
        res = http.get(EFTS, params={"q": f'"{name}" "{words}"', "forms": "10-K",
                                      "startdt": start, "enddt": TODAY.isoformat()})
        for hit in ((res or {}).get("hits") or {}).get("hits") or []:
            for filer, cik in efts_filers(hit):
                if (h.cik and cik == h.cik) or similar(filer, h.name) >= 0.85:
                    continue
                found.setdefault(filer, (hit.get("_source") or {}).get("adsh", ""))
    for filer, adsh in found.items():
        h.suppliers.append({"Company Name": filer, "Relationship": "Supplier (names host as a customer)",
                            "Details": f'Its 10-K names {name} with customer wording (accession {adsh}); confirm in the filing',
                            "Value (USD)": None, "Source": "SEC EDGAR full-text search"})
    if found:
        h.sources.append(("SEC EDGAR full-text search", f'10-Ks since {start} naming "{name}" as a customer',
                          "https://efts.sec.gov/LATEST/search-index"))
    log(f"    {len(found)} possible suppliers")


def sec_owners(http, h, years):
    """Schedule 13D/13G: anyone reporting 5%+ ownership of the host."""
    log("  - SEC 13D/13G (5%+ owners)")
    if not h.cik:
        log("    host is not an SEC filer - skipping")
        return
    start = dt.date(TODAY.year - years, 1, 1).isoformat()
    owners = {}
    holdings = {}
    checked = set()
    for page_from in (0, 100, 200):
        res = http.get(EFTS, params={"q": f'"{short_name(h.name)}"', "forms": OWNER_FORMS,
                                      "startdt": start, "enddt": TODAY.isoformat(), "from": page_from})
        hits = ((res or {}).get("hits") or {}).get("hits") or []
        for hit in hits:
            src = hit.get("_source") or {}
            filers = efts_filers(hit)
            adsh = src.get("adsh", "")
            if h.cik not in [c for _, c in filers] or not adsh or adsh in checked:
                continue
            checked.add(adsh)
            subject, filed_by = sec_13dg_roles(http, h.cik, adsh)
            form = src.get("form") or src.get("file_type") or "13D/13G"
            date = src.get("file_date", "")
            if subject == h.cik:     # someone reported owning 5%+ of the host
                targets = [(n, c) for n, c in filers if c != h.cik]
                store = owners
            elif h.cik in filed_by:  # the host reported owning 5%+ of another company
                targets = [(n, c) for n, c in filers if c == subject]
                store = holdings
            else:
                continue
            for name, _ in targets:
                if name and (name not in store or date > store[name][1]):
                    store[name] = (form, date)
        if len(hits) < 100:
            break
    for name, (form, filed) in holdings.items():
        h.ownership.append({"Company Name": name, "Relationship": "Investment / holding of host",
                            "Ownership %": "5%+", "Dates": f"latest {form} filed {filed}",
                            "Source": "SEC Schedule 13D/13G filed by host"})
    for filer, (form, filed) in owners.items():
        kind = "active (13D)" if "13D" in form else "passive (13G)"
        h.ownership.append({"Company Name": filer, "Relationship": "Owner / Investor of host",
                            "Ownership %": "5%+", "Dates": f"latest {form} filed {filed}",
                            "Source": f"SEC Schedule 13D/13G, {kind}"})
    if owners:
        h.sources.append(("SEC EDGAR", f"Schedule 13D/13G filings since {start}",
                          f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={h.cik}"))
    log(f"    {len(owners)} reported 5%+ owners, {len(holdings)} companies the host holds 5%+ of")


def sec_13dg_roles(http, host_cik, adsh):
    """(subject CIK, [filer CIKs]) from the filing's EDGAR header."""
    folder = f"https://www.sec.gov/Archives/edgar/data/{int(host_cik)}/{adsh.replace('-', '')}"
    hdr = http.get(f"{folder}/{adsh}.hdr.sgml", as_text=True) or ""
    def ciks(tag):
        block = re.search(rf"(?is)<{tag}>(.*?)(?=<(?:SUBJECT-COMPANY|FILED-BY|/SUBMISSION)>|$)", hdr)
        return [c.zfill(10) for c in re.findall(r"(?i)<CIK>\s*(\d+)", block.group(1))] if block else []
    subject = (ciks("SUBJECT-COMPANY") or [""])[0]
    return subject, ciks("FILED-BY")


# ------------------------------------------------------------------- FDIC
FDIC = "https://api.fdic.gov/banks/institutions"


def fdic_collect(http, h):
    """Banks only: the holding company above an insured bank, or the banks under a holding company."""
    log("  - FDIC BankFind (banks)")
    fields = "NAME,CERT,NAMEHCR,RSSDHCR,STALP,ACTIVE"
    name = short_name(h.name).replace('"', "")
    n = 0
    as_bank = http.get(FDIC, params={"filters": f'NAME:"{name}" AND ACTIVE:1', "fields": fields, "limit": 10})
    for row in (as_bank or {}).get("data") or []:
        d = row.get("data") or {}
        if similar(d.get("NAME"), h.name) >= 0.85 and d.get("NAMEHCR"):
            h.tree.append({"Company Name": d["NAMEHCR"], "Relationship": "Parent (bank holding company)",
                           "Parent Company": "", "Ownership %": "", "Country/Jurisdiction": "US",
                           "Identifier": f'RSSD {d.get("RSSDHCR", "")}', "Source": "FDIC BankFind"})
            n += 1
    as_hc = http.get(FDIC, params={"filters": f'NAMEHCR:"{name}" AND ACTIVE:1', "fields": fields, "limit": 100})
    for row in (as_hc or {}).get("data") or []:
        d = row.get("data") or {}
        if similar(d.get("NAMEHCR"), h.name) >= 0.85 and d.get("NAME"):
            h.tree.append({"Company Name": d["NAME"], "Relationship": "Subsidiary (insured bank)",
                           "Parent Company": h.label, "Ownership %": "", "Country/Jurisdiction": d.get("STALP", ""),
                           "Identifier": f'FDIC cert {d.get("CERT", "")}', "Source": "FDIC BankFind"})
            n += 1
    if n:
        h.sources.append(("FDIC BankFind", "Insured banks and holding companies", "https://banks.data.fdic.gov/bankfind-suite/bankfind"))
    log(f"    {n} bank links" if n else "    not a bank or bank holding company")


# ---------------------------------------------------------- Companies House
CH = "https://api.company-information.service.gov.uk"


def ch_collect(http, h, key):
    """UK companies: corporate owners with significant control (PSC) and officers."""
    if not key:
        log("  - UK Companies House: skipped (no --ch-key)")
        return
    log("  - UK Companies House")
    auth = (key, "")
    res = http.get(f"{CH}/search/companies", params={"q": h.name, "items_per_page": 10}, auth=auth)
    best, score = None, 0.0
    for it in (res or {}).get("items") or []:
        sc = similar(h.name, it.get("title"))
        if it.get("company_status") == "active" and sc > score:
            best, score = it, sc
    if not best or score < 0.85:
        log("    no UK company with this name")
        return
    num = best["company_number"]
    h.prof("UK Company Number", num, "Companies House")
    url = f"https://find-and-update.company-information.service.gov.uk/company/{num}"
    h.sources.append(("UK Companies House", f"Company {num}: owners and officers", url))
    psc = http.get(f"{CH}/company/{num}/persons-with-significant-control", auth=auth)
    owners = 0
    for it in (psc or {}).get("items") or []:
        if it.get("ceased_on"):
            continue
        natures = it.get("natures_of_control") or []
        pct = ""
        for nat in natures:
            m = re.search(r"ownership-of-shares-(\d+)-to-(\d+)-percent", nat)
            if m:
                pct = f"{m.group(1)}-{m.group(2)}%"
        if "corporate-entity" in (it.get("kind") or "") or "legal-person" in (it.get("kind") or ""):
            h.ownership.append({"Company Name": it.get("name", ""), "Relationship": "Owner / Investor of host",
                                "Ownership %": pct, "Dates": f'since {it.get("notified_on", "?")}',
                                "Source": "UK Companies House (PSC)"})
            owners += 1
        elif it.get("name"):
            h.executives.append([it["name"], "Person with significant control" + (f" ({pct})" if pct else ""),
                                 it.get("notified_on", ""), "UK Companies House (PSC)"])
    off = http.get(f"{CH}/company/{num}/officers", params={"items_per_page": 100}, auth=auth)
    officers = 0
    for it in (off or {}).get("items") or []:
        if it.get("resigned_on") or not it.get("name"):
            continue
        h.executives.append([it["name"], (it.get("officer_role") or "officer").replace("-", " ").title(),
                             it.get("appointed_on", ""), "UK Companies House"])
        officers += 1
    log(f"    {owners} corporate owners, {officers} officers")


# ------------------------------------------------------- ICIJ Offshore Leaks
ICIJ = "https://offshoreleaks.icij.org/api/v1/reconcile"


def icij_collect(http, h):
    """Flags offshore entities with the same name. A name match is not proof of a link."""
    log("  - ICIJ Offshore Leaks (name check)")
    res = http.post(ICIJ, {"query": h.name, "type": "Entity"})
    results = (res or {}).get("result")
    if results is None and isinstance(res, dict):   # batch-style answer
        results = next((v.get("result") for v in res.values() if isinstance(v, dict) and "result" in v), [])
    hits = [r for r in results or [] if norm(r.get("name")) == norm(h.name)]
    if hits:
        names = "; ".join(f'{r.get("name")} (node {r.get("id")})' for r in hits[:10])
        h.prof("ICIJ Offshore Leaks name matches (verify; not proof)", names, "ICIJ Offshore Leaks")
        h.sources.append(("ICIJ Offshore Leaks", "Name matches to review", "https://offshoreleaks.icij.org/search?q=" + requests.utils.quote(h.name)))
    log(f"    {len(hits)} possible name matches")


# ---------------------------------------------------------------- workbook
HDR_FILL = PatternFill("solid", fgColor="0B2545")
HDR_FONT = Font(bold=True, color="FFFFFF")


def add_sheet(wb, title, headers, rows, note=None):
    ws = wb.create_sheet(title)
    ws.append(headers)
    for c in ws[1]:
        c.fill, c.font = HDR_FILL, HDR_FONT
        c.alignment = Alignment(vertical="center")
    for r in rows:
        ws.append([r.get(h, "") for h in headers] if isinstance(r, dict) else list(r))
    if not rows and note:
        ws.append([note])
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions
    for i, hd in enumerate(headers, 1):
        width = max([len(str(hd))] + [len(str(c.value or "")) for c in ws[get_column_letter(i)][1:300]])
        ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 60)
    return ws


def dedupe(rows, keys):
    out, seen = [], set()
    for r in rows:
        k = tuple(norm(str(r.get(k, ""))) for k in keys)
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


SAFE = lambda t: re.sub(r"[^A-Za-z0-9 ._()-]", "", t.replace(":", " ")).strip() or "company"


def pct_num(p):
    """'51.2%' -> 51.2; ranges like '75-100%' or '5%+' -> their lower bound."""
    m = re.search(r"\d+(?:\.\d+)?", str(p or ""))
    return float(m.group()) if m else None


def money(r):
    v = r.get("Value (USD)")
    return f'{r["Details"]}; value ${v:,.0f}' if isinstance(v, (int, float)) else r["Details"]


def capiq_sheets(h):
    """Builds the sheets in the same layout as the Capital IQ export SPDR-map already reads,
    so the same connections are made: title row '<Host> (EX:TICK) > <Sheet>' then the header row."""
    host = h.name          # plain name in data rows; the ticker only goes in the title row
    title_host = h.label
    tree = [["Company Name", "Relationship Type", "Parent Company", "Ultimate Corporate Parent", "Majority Investor",
             "Minority Investor(s)", "Investors (unknown stake)", "% Owned", "Headquarters", "Country", "Primary Industry", "Source"]]
    ultimate = next((r["Company Name"] for r in h.tree if r["Relationship"] == "Ultimate Parent"), "")
    for r in dedupe(h.tree, ["Company Name", "Relationship"]):
        rel = r["Relationship"]
        if rel.startswith("Subsidiary"):
            rtype = "Former Subsidiary" if "former" in rel else "Subsidiary"
            parent = r.get("Parent Company") or host
            if parent in (h.label, h.name):
                parent = host
            row = [r["Company Name"], rtype, parent, ultimate or "", "", "", "", r.get("Ownership %", "")]
        elif "Ultimate" in rel or "Highest-Level" in rel:
            row = [r["Company Name"], "Ultimate Parent", "", "", "", "", "", r.get("Ownership %", "")]
        elif "Parent" in rel or "Owner" in rel:
            rtype = "Former Parent" if "former" in rel else "Parent"
            row = [r["Company Name"], rtype, "", "", "", "", "", r.get("Ownership %", "")]
        else:
            row = [r["Company Name"], rel, "", "", "", "", "", r.get("Ownership %", "")]
        row += ["", r.get("Country/Jurisdiction", ""), "", f'{r.get("Source", "")} {r.get("Identifier", "")}'.strip()]
        tree.append(row)
    for o in dedupe(h.ownership, ["Company Name", "Relationship"]):
        pct = o.get("Ownership %", "")
        if o["Relationship"].startswith("Owner"):   # someone owns part of the host
            n = pct_num(pct)
            cols = ["", "", ""]
            cols[0 if (n is not None and n > 50) else 1 if n is not None else 2] = o["Company Name"]
            tree.append([host, "", "", "", *cols, pct, "", "", "", f'{o["Source"]} {o.get("Dates", "")}'.strip()])
        else:                                        # the host owns part of someone
            tree.append([o["Company Name"], "Investment", host, "", "", "", "", pct, "", "", "", o["Source"]])
    cust = [["Customer Name", "Supplier Name", "Relationship Type", "Source", "Business Description"]]
    cust += [[c["Company Name"], host, "Customer", c["Source"], money(c)] for c in h.customers]
    sup = [["Supplier Name", "Customer Name", "Relationship Type", "Source", "Business Description"]]
    sup += [[x["Company Name"], host, "Supplier", x["Source"], money(x)] for x in h.suppliers]
    ally = [["Strategic Alliance Name", "Company Name", "Source", "Business Description"]]
    ally += [[a["Company Name"], host, a["Source"], f'{a["Relationship"]} {a.get("Details", "")}'.strip()] for a in dedupe(h.alliances, ["Company Name"])]
    pros = [["Professional Name", "Company Name", "Title", "Source"]] + [[e[0], host, e[1], e[3]] for e in h.executives]
    prof = [["Field", "Value", "Source"], ["Host Company", title_host, ""], ["Search Term", h.query, ""],
            ["Generated", dt.datetime.now().strftime("%Y-%m-%d %H:%M"), ""]] + [[k, v, s] for k, (v, s) in h.profile.items()]
    fin = [["Metric", "Fiscal Year", "Period End", "Value", "Currency", "Form", "Source"]] + h.financials
    gov = [["Type", "Award ID", "Recipient", "Awarding Agency", "Awarding Sub Agency", "Amount (USD)",
            "Start/Action Date", "End Date", "Description", "Link"]] + h.contracts
    src = [["Source", "What", "Link"]] + [list(x) for x in h.sources]
    titled = lambda name, rows: [[f"{title_host} > {name}"], []] + rows
    return [("Corporate Tree", titled("Corporate Tree", tree)), ("Customers", titled("Customers", cust)),
            ("Suppliers", titled("Suppliers", sup)), ("Strategic Alliances", titled("Strategic Alliances", ally)),
            ("Professionals", pros), ("Company Profile", prof), ("Financials", fin),
            ("Government Contracts", gov), ("Sources", src)]


def write_workbook(h, outdir, fmt="both"):
    sheets = capiq_sheets(h)
    safe = SAFE(h.label)
    saved = []
    if fmt in ("xlsx", "both"):
        wb = Workbook()
        wb.remove(wb.active)
        for name, rows in sheets:
            ws = wb.create_sheet(name)
            for r in rows:
                ws.append(r)
            hdr = 3 if rows and len(rows[0]) == 1 else 1
            for c in ws[hdr]:
                c.fill, c.font = HDR_FILL, HDR_FONT
            for i in range(1, ws.max_column + 1):
                col = get_column_letter(i)
                width = max((len(str(c.value or "")) for c in ws[col][hdr - 1:300]), default=10)
                ws.column_dimensions[col].width = min(max(width + 2, 10), 60)
        path = os.path.join(outdir, f"{safe}.xlsx")
        wb.save(path)
        saved.append(path)
    if fmt in ("csv", "both"):
        folder = os.path.join(outdir, safe)
        os.makedirs(folder, exist_ok=True)
        for name, rows in sheets:   # "<Host> - <Sheet>.csv": SPDR-map groups these back into one workbook
            with open(os.path.join(folder, f"{safe} - {name}.csv"), "w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerows([["" if v is None else v for v in r] for r in rows])
        saved.append(folder + os.sep + " (CSVs)")
    return ", ".join(saved)


# -------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Build SPDR-map company workbooks from free public data.")
    ap.add_argument("companies", nargs="*", help='Company names or tickers, e.g. "Lockheed Martin" BA')
    ap.add_argument("--list", help="Text file with one company per line")
    ap.add_argument("--email", required=True, help="Your email (SEC requires it in the User-Agent)")
    ap.add_argument("--sam-key", default=os.environ.get("SAM_API_KEY", ""), help="Free SAM.gov API key (optional)")
    ap.add_argument("--ch-key", default=os.environ.get("COMPANIES_HOUSE_API_KEY", ""),
                    help="Free UK Companies House API key (optional)")
    ap.add_argument("--years", type=int, default=5, help="Years of federal contract history (default 5)")
    ap.add_argument("--out", default="spdr_output", help="Output folder")
    ap.add_argument("--format", choices=["csv", "xlsx", "both"], default="both",
                    help="csv = one CSV per sheet (use where .xlsx gets encrypted); default both")
    args = ap.parse_args()

    names = list(args.companies)
    if args.list:
        with open(args.list, encoding="utf-8") as f:
            names += [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    if not names:
        ap.error("give at least one company name/ticker or --list file")
    os.makedirs(args.out, exist_ok=True)
    http = Http(args.email)

    for q in names:
        log(f"\n=== {q} ===")
        h = Host(q)
        for step in (lambda: sec_collect(http, h), lambda: gleif_collect(http, h),
                     lambda: sam_collect(http, h, args.sam_key), lambda: usa_collect(http, h, args.years),
                     lambda: wd_collect(http, h), lambda: sec_customer_mentions(http, h, min(args.years, 3)),
                     lambda: sec_owners(http, h, min(args.years, 3)), lambda: fdic_collect(http, h),
                     lambda: ch_collect(http, h, args.ch_key), lambda: icij_collect(http, h)):
            try:
                step()
            except Exception as e:  # one source failing never stops the run
                log(f"    ! source error: {e}")
        path = write_workbook(h, args.out, args.format)
        log(f"  saved: {path}")
    log("\nDone.")


if __name__ == "__main__":
    main()
