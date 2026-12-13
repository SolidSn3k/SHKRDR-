# SHKRDR

SHKRDR ("Sheikah radar") is a semi-live company relationship radar. It keeps a local SQLite database of companies, their aliases and identifiers (LEI, CIK, UEI, CAGE), and the relationships found in free public data, then screens them against international sanctions lists and shows the results in a local web page.

Author: Billy Orellana

## What it does

- **Collects public data** for a watchlist of companies: SEC EDGAR filings and subsidiaries, GLEIF ownership records, SAM.gov, USAspending contracts, Wikidata and FDIC.
- **Screens against sanctions lists**: OpenSanctions and the U.S. Consolidated Screening List, plus machine-learned name matching for likely aliases, with matches confirmed one at a time.
- **Tracks changes** with a nightly refresh on macOS and a change report.
- **Runs offline** after collection: the database and web page stay on your machine.

## Usage

```
python3 get_sanctions.py                                  # download the free sanctions lists
python3 shkrdr.py collect --watchlist watchlist.txt --email you@example.com
python3 shkrdr.py intel                                   # sanctions screening and suggested links
python3 shkrdr.py serve                                   # open the local web page
python3 shkrdr.py schedule --email you@example.com        # macOS: refresh nightly at 2:00 AM
```

Optional API keys are read from environment variables, never stored in the code: `SAM_API_KEY` and `COMPANIES_HOUSE_API_KEY`.

Data files (sanctions lists, the database, collected CSVs and logs) are not stored in this repository; the scripts download or rebuild them.

## AI Assistance Disclosure

AI tools were used during development for code generation, review and debugging help. All design decisions, testing and final code were reviewed and approved by the author.
