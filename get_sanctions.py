"""
get_sanctions.py - download free public sanctions / screening lists
Author: Billy Orellana

What it does
  1. Downloads the lists into this folder (SHKRDR reads them from here):
       csl.csv                       US Consolidated Screening List (Commerce Entity List, OFAC SDN and
                                     non-SDN, State ITAR debarred and more), updated daily
       opensanctions_sanctions.csv   OpenSanctions consolidated sanctions (US, EU, UK, UN + 100 more lists)
                                     Free for non-commercial use only; businesses need a license.
       kev.json                      CISA Known Exploited Vulnerabilities (for the Cyber tab)
  2. Writes "Sanctioned Companies Reference.csv": organizations only (no individuals), one row per
     listed name, laid out for SPDR-map card B1 ("Load Sanctioned Companies Reference Spreadsheet").

Usage (Terminal)
  cd ~/SHKRDR
  python3 get_sanctions.py              # all lists
  python3 get_sanctions.py --us-only    # skip OpenSanctions (US lists only, smaller file)
  python3 get_sanctions.py --no-download   # rebuild the reference CSV from files already here

Then either load the reference CSV into SPDR-map, or run:  python3 shkrdr.py intel --no-download
"""
import argparse
import csv
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES = {
    "csl.csv": "https://data.trade.gov/downloadable_consolidated_screening_list/v1/consolidated.csv",
    "opensanctions_sanctions.csv": "https://data.opensanctions.org/datasets/latest/sanctions/targets.simple.csv",
    "kev.json": "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json",
}
ORG_SCHEMAS = {"Company", "Organization", "LegalEntity", "Vessel", "Airplane"}


def download(name, url):
    path = os.path.join(HERE, name)
    print(f"Downloading {name} ...", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "SHKRDR sanctions downloader"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r, open(path + ".part", "wb") as f:
            size = 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                size += len(chunk)
                print(f"\r  {size / 1e6:,.1f} MB", end="", flush=True)
        os.replace(path + ".part", path)
        print("  done")
        return True
    except Exception as e:
        print(f"\n  ! failed: {e}")
        if os.path.exists(path + ".part"):
            os.remove(path + ".part")
        return False


def split(v):
    return [x.strip() for x in (v or "").split(";") if x.strip()]


def build_reference(us_only):
    csv.field_size_limit(10_000_000)
    out = os.path.join(HERE, "Sanctioned Companies Reference.csv")
    rows, seen = [], set()

    def add(name, listed, lst, programs, country):
        key = (name.lower(), listed.lower())
        if name and listed and key not in seen:
            seen.add(key)
            rows.append([name, listed, lst, programs, country])

    csl = os.path.join(HERE, "csl.csv")
    if os.path.exists(csl):
        with open(csl, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                if (r.get("type") or "").strip().lower() == "individual":
                    continue
                main = (r.get("name") or "").strip()
                for nm in [main] + split(r.get("alt_names")):
                    add(main, nm, r.get("source", "US CSL"), r.get("programs", ""), (r.get("addresses") or "")[-80:])
    else:
        print("csl.csv not found; skipping US lists")

    osx = os.path.join(HERE, "opensanctions_sanctions.csv")
    if not us_only and os.path.exists(osx):
        with open(osx, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if r.get("schema") not in ORG_SCHEMAS:
                    continue
                main = (r.get("name") or "").strip()
                for nm in [main] + split(r.get("aliases")):
                    add(main, nm, "OpenSanctions: " + (r.get("dataset") or "")[:150],
                        (r.get("sanctions") or "")[:300], r.get("countries", ""))

    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Company Name", "Sanctioned Name", "Listed On", "Programs", "Country"])
        w.writerows(rows)
    print(f"\nWrote {len(rows):,} listed names to {out}")


def main():
    ap = argparse.ArgumentParser(description="Download free sanctions lists for SHKRDR and SPDR-map")
    ap.add_argument("--us-only", action="store_true", help="skip OpenSanctions")
    ap.add_argument("--no-download", action="store_true", help="use files already in this folder")
    a = ap.parse_args()
    if not a.no_download:
        for name, url in SOURCES.items():
            if a.us_only and name.startswith("opensanctions"):
                continue
            download(name, url)
    build_reference(a.us_only)
    if not a.us_only:
        print("Reminder: OpenSanctions data is free for non-commercial use only.")


if __name__ == "__main__":
    sys.exit(main())
