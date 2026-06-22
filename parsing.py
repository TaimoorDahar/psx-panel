"""
PSX HTML parsing constants and functions.

ALL column indices, expected field names, minimum row counts, and
page-structure assumptions live here. To adapt after a PSX layout change:
update the constants in this file only — no hunting through collector.py.

Run self-test:  python3 parsing.py
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from bs4 import BeautifulSoup

log = logging.getLogger("psx.parsing")

# ── /market-watch ─────────────────────────────────────────────────────────────
# td[0] carries data-search="SYMBOL"; numeric columns use data-order="<float>"
# Cols: [0]Symbol [1]SectorCode [2]ListedIn [3]LDCP [4]Open [5]High
#       [6]Low [7]Current [8]Change [9]Change% [10]Volume
MW_COL = {
    "SYMBOL":     0,
    "LDCP":       3,
    "OPEN":       4,
    "HIGH":       5,
    "LOW":        6,
    "CURRENT":    7,
    "CHANGE":     8,
    "CHANGE_PCT": 9,
    "VOLUME":     10,
}
MW_MIN_COLS = 11
MW_MIN_ROWS  = 300   # full PSX market is ~1059; 300 catches total parse failures; PSX sometimes serves 350-390 rows during flaky sessions

# ── /indices/ ─────────────────────────────────────────────────────────────────
# <a data-code="KSE100"> inside each <tr>; numeric columns use data-order
# Cols: [0]Code [1]Open [2]PrevClose [3]Current [4]Change [5]Change%
IX_COL = {
    "CURRENT":    3,
    "CHANGE":     4,
    "CHANGE_PCT": 5,
}
IX_MIN_COLS = 6
IX_MIN_ROWS  = 5

# ── /screener ─────────────────────────────────────────────────────────────────
# [0]Symbol [1]Sector [2]ListedIn [3]MarketCap [4]Price [5]Change%
# [6]1YrChange [7]PE [8]DivYield [9]FreeFloat [10]30dVol
SC_COL = {
    "SYMBOL":    0,
    "MARKET_CAP": 3,
    "PRICE":     4,
    "PE":        7,
    "DIV_YIELD": 8,
}
SC_MIN_COLS = 9
SC_MIN_ROWS  = 100   # PSX screener lists ~700+ equities

# ── POST /company/payouts ─────────────────────────────────────────────────────
# [0]Date [1]Period [2]Details [3]BookClosure
PO_COL = {
    "DATE":         0,
    "PERIOD":       1,
    "DETAILS":      2,
    "BOOK_CLOSURE": 3,
}
PO_MIN_COLS = 3

# ── GET /company/{symbol} — announcement tables ───────────────────────────────
# Tables are identified by having "Date" and "Title" in their <th> headers.
ANN_REQUIRED_HEADERS = frozenset({"Date", "Title"})
ANN_COL = {
    "DATE":  0,
    "TITLE": 1,
}

# ── GET /company/{symbol} — tabbed announcements (Phase 4) ────────────────────
# The announcement section has 3 tabs in this fixed order:
ANN_TAB_TYPES = ["result", "board_meeting", "other"]  # index matches panel order
# Document cell (index 2): PDF link at /download/document/{id}.pdf;
# fallback doc_id from data-images attribute like "275652-1.gif" → "275652".
ANN_COL_DOC = 2

# ── GET /company/{symbol} — profile stats ─────────────────────────────────────
# Stats render as pairs of div.stats_label / div.stats_value siblings.
# "Market Cap (000's)" value is in thousands of PKR.
PROFILE_MARKET_CAP_LABEL = "Market Cap (000's)"
PROFILE_SHARES_LABEL      = "Shares"
PROFILE_FREE_FLOAT_LABEL  = "Free Float"  # appears twice: abs count, then %

# ── POST /announcements — feed table (Phase 4) ────────────────────────────────
# Response HTML contains <table id="announcementsTable">
# Cols: DATE(0) TIME(1) SYMBOL(2) NAME(3) TITLE(4) DOC(5)
FEED_TABLE_ID  = "announcementsTable"
FEED_COL = {"DATE": 0, "TIME": 1, "SYMBOL": 2, "NAME": 3, "TITLE": 4, "DOC": 5}
FEED_MIN_COLS  = 5
FEED_MIN_ROWS  = 1   # any result counts as success


# ── Cell helpers ──────────────────────────────────────────────────────────────

def _num(cell, default: float | None = None) -> float | None:
    """Extract float from a BS4 cell via data-order attribute, then text."""
    raw = cell.get("data-order") or cell.get_text(strip=True)
    try:
        f = float(raw)
        return f if f != 0.0 else default
    except (ValueError, TypeError):
        return default


def _int(cell) -> int:
    f = _num(cell, 0.0)
    return int(f) if f else 0


def _str(cell, attr: str | None = None) -> str:
    if attr:
        return (cell.get(attr) or cell.get_text(strip=True)).strip()
    return cell.get_text(strip=True)


# ── Parse functions ───────────────────────────────────────────────────────────

def parse_market_watch(html: str) -> list[dict]:
    """
    Parse /market-watch HTML → list of market-watch rows.
    Returns empty list on structural failure; caller must validate before writing.
    """
    soup = BeautifulSoup(html, "html.parser")
    results = []
    for row in soup.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) < MW_MIN_COLS:
            continue
        symbol = _str(cells[MW_COL["SYMBOL"]], "data-search")
        if not symbol:
            continue
        results.append({
            "symbol":     symbol,
            "ldcp":       _num(cells[MW_COL["LDCP"]]),
            "open":       _num(cells[MW_COL["OPEN"]]),
            "high":       _num(cells[MW_COL["HIGH"]]),
            "low":        _num(cells[MW_COL["LOW"]]),
            "current":    _num(cells[MW_COL["CURRENT"]]),
            "change":     _num(cells[MW_COL["CHANGE"]], 0.0),
            "change_pct": _num(cells[MW_COL["CHANGE_PCT"]], 0.0),
            "volume":     _int(cells[MW_COL["VOLUME"]]),
        })
    return results


def parse_indices(html: str) -> list[dict]:
    """Parse /indices/ HTML → list of index rows."""
    soup = BeautifulSoup(html, "html.parser")
    results = []
    seen: set[str] = set()
    for a_tag in soup.find_all("a", attrs={"data-code": True}):
        code = a_tag.get("data-code", "").strip()
        if not code or code in seen:
            continue
        seen.add(code)
        tr = a_tag.find_parent("tr")
        if not tr:
            continue
        cells = tr.find_all("td")
        if len(cells) < IX_MIN_COLS:
            continue
        try:
            results.append({
                "code":       code,
                "value":      _num(cells[IX_COL["CURRENT"]]),
                "change":     _num(cells[IX_COL["CHANGE"]], 0.0),
                "change_pct": _num(cells[IX_COL["CHANGE_PCT"]], 0.0),
            })
        except Exception:
            continue
    return results


def parse_screener(html: str) -> list[dict]:
    """
    Parse /screener HTML → raw rows with symbol, market_cap (raw PKR),
    price, pe, div_yield. Caller is responsible for computing EPS / mcap_mn.
    """
    soup = BeautifulSoup(html, "html.parser")
    tbl = soup.find("table")
    if not tbl:
        return []
    results = []
    for row in tbl.find_all("tr")[1:]:  # skip header row
        cells = row.find_all("td")
        if len(cells) < SC_MIN_COLS:
            continue
        symbol = _str(cells[SC_COL["SYMBOL"]]).upper()
        if not symbol:
            continue
        results.append({
            "symbol":    symbol,
            "market_cap": _num(cells[SC_COL["MARKET_CAP"]]),  # raw PKR
            "price":     _num(cells[SC_COL["PRICE"]]),
            "pe":        _num(cells[SC_COL["PE"]]),
            "div_yield": _num(cells[SC_COL["DIV_YIELD"]]),
        })
    return results


def parse_payouts(html: str) -> list[dict]:
    """
    Parse /company/payouts HTML → raw text rows.
    Caller applies _parse_payout_ts / _parse_period / etc. for structured fields.
    """
    soup = BeautifulSoup(html, "html.parser")
    results = []
    for row in soup.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) < PO_MIN_COLS:
            continue
        results.append({
            "date":         _str(cells[PO_COL["DATE"]]),
            "period":       _str(cells[PO_COL["PERIOD"]]),
            "details":      _str(cells[PO_COL["DETAILS"]]),
            "book_closure": _str(cells[PO_COL["BOOK_CLOSURE"]]) if len(cells) > PO_COL["BOOK_CLOSURE"] else "",
        })
    return results


def parse_company_announcements(html: str) -> list[dict]:
    """
    Parse /company/{symbol} HTML → raw text rows from all Date/Title tables.
    Header detection is name-based (not positional): tables without both
    "Date" and "Title" <th> headers are skipped automatically.
    Caller applies _parse_ann_date_ts / _classify_ann for structured fields.
    """
    soup = BeautifulSoup(html, "html.parser")
    results = []
    for tbl in soup.find_all("table"):
        headers = {th.get_text(strip=True) for th in tbl.find_all("th")}
        if not ANN_REQUIRED_HEADERS.issubset(headers):
            continue
        for row in tbl.find_all("tr")[1:]:
            cells = row.find_all("td")
            if len(cells) < 2:
                continue
            date_str  = _str(cells[ANN_COL["DATE"]])
            title_str = _str(cells[ANN_COL["TITLE"]])
            if date_str and title_str:
                results.append({"date": date_str, "title": title_str})
    return results


# ── Phase 4: company page with doc_ids, profile, financials, feed ─────────────

import re as _re


def _extract_doc_cell(cell) -> tuple[str | None, str | None]:
    """
    Return (doc_id, pdf_url) from a Document table cell.
    pdf_url is None if only an image view exists (no PDF download link).
    doc_id falls back to the numeric prefix of the data-images attribute.

    Handles two PSX URL patterns:
      /download/document/{id}.pdf  (company announcements)
      /download/attachment/{id}-1.pdf  (PSX notices)
    """
    pdf_url = None
    doc_id  = None
    for a in cell.find_all("a"):
        href = a.get("href", "")
        # Company announcement PDFs
        m = _re.search(r"/download/document/(\d+)\.pdf", href)
        if m:
            doc_id  = m.group(1)
            pdf_url = f"https://dps.psx.com.pk{href}"
            continue
        # PSX notice PDFs: /download/attachment/{id}-1.pdf
        m2 = _re.search(r"/download/attachment/(\d+)-\d+\.pdf", href)
        if m2:
            doc_id  = m2.group(1)
            pdf_url = f"https://dps.psx.com.pk{href}"
            continue
        # Fallback: numeric prefix of data-images like "274598-1.gif"
        if doc_id is None:
            dimages = a.get("data-images", "")
            m3 = _re.match(r"(\d+)", dimages)
            if m3:
                doc_id = m3.group(1)
    return doc_id, pdf_url


def parse_company_announcement_tabs(html: str) -> list[dict]:
    """
    Parse /company/{symbol} → announcements from the 3 tabbed sections.

    Returns list of dicts: {date, title, doc_id, pdf_url, tab_type}.
    tab_type is 'result' | 'board_meeting' | 'other' (by panel index).
    Announcement tables in the HTML are grouped under div.tabs > div.tabs__panels.
    The correct tabs__panels is identified by its nav containing "Financial Results".
    """
    soup = BeautifulSoup(html, "html.parser")
    results = []

    for tabs_div in soup.find_all("div", class_="tabs"):
        nav = tabs_div.find(class_="tabs__list")
        if nav is None:
            continue
        item_texts = [it.get_text(strip=True) for it in nav.find_all(class_="tabs__list__item")]
        if "Financial Results" not in item_texts:
            continue

        panels_wrapper = tabs_div.find("div", class_="tabs__panels")
        if panels_wrapper is None:
            continue
        panels = panels_wrapper.find_all("div", class_="tabs__panel", recursive=False)
        for idx, panel in enumerate(panels):
            tab_type = ANN_TAB_TYPES[idx] if idx < len(ANN_TAB_TYPES) else "other"
            tbl = panel.find("table")
            if tbl is None:
                continue
            for row in tbl.find_all("tr")[1:]:
                cells = row.find_all("td")
                if len(cells) < 2:
                    continue
                date_str  = _str(cells[0])
                title_str = _str(cells[1])
                doc_id, pdf_url = None, None
                if len(cells) > ANN_COL_DOC:
                    doc_id, pdf_url = _extract_doc_cell(cells[ANN_COL_DOC])
                if date_str and title_str:
                    results.append({
                        "date":     date_str,
                        "title":    title_str,
                        "doc_id":   doc_id,
                        "pdf_url":  pdf_url,
                        "tab_type": tab_type,
                    })
        break  # found the right tabs block; no need to continue

    return results


def parse_company_profile(html: str) -> dict:
    """
    Parse /company/{symbol} equity-profile stats.

    Returns: {market_cap_thousands, shares_outstanding, free_float_pct}.
    market_cap_thousands is in PKR (000s); convert to PKR mn by dividing by 1 000.
    """
    soup = BeautifulSoup(html, "html.parser")
    result: dict = {
        "market_cap_thousands": None,
        "shares_outstanding":   None,
        "free_float_pct":       None,
    }
    free_float_seen = 0
    for lbl in soup.find_all("div", class_="stats_label"):
        key = lbl.get_text(strip=True)
        val_div = lbl.find_next_sibling("div", class_="stats_value")
        if val_div is None:
            continue
        raw = val_div.get_text(strip=True).replace(",", "").replace("%", "")
        try:
            val = float(raw)
        except (ValueError, TypeError):
            continue
        if PROFILE_MARKET_CAP_LABEL in key:
            result["market_cap_thousands"] = val
        elif key == PROFILE_SHARES_LABEL:
            result["shares_outstanding"] = int(val)
        elif key == PROFILE_FREE_FLOAT_LABEL:
            free_float_seen += 1
            if free_float_seen == 2:   # second occurrence = percentage
                result["free_float_pct"] = val
    return result


def parse_company_annual_eps(html: str) -> float | None:
    """
    Parse the most recent annual EPS from the company financials tab.
    Returns the first non-None EPS value from the Annual table, or None.
    """
    soup = BeautifulSoup(html, "html.parser")
    for tabs_div in soup.find_all("div", class_="tabs"):
        nav = tabs_div.find(class_="tabs__list")
        if nav is None:
            continue
        items = [it.get_text(strip=True) for it in nav.find_all(class_="tabs__list__item")]
        if "Annual" not in items:
            continue
        panels_wrapper = tabs_div.find("div", class_="tabs__panels")
        if panels_wrapper is None:
            continue
        panels = panels_wrapper.find_all("div", class_="tabs__panel", recursive=False)
        annual_panel = panels[0] if panels else None
        if annual_panel is None:
            continue
        tbl = annual_panel.find("table")
        if tbl is None:
            continue
        for row in tbl.find_all("tr"):
            cells = row.find_all(["td", "th"])
            if not cells:
                continue
            label = cells[0].get_text(strip=True)
            if label != "EPS":
                continue
            # Columns 1..n are years; return first parseable value
            for cell in cells[1:]:
                raw = cell.get_text(strip=True).replace(",", "")
                negative = raw.startswith("(") and raw.endswith(")")
                raw_clean = raw.strip("()")
                try:
                    val = float(raw_clean)
                    return -val if negative else val
                except (ValueError, TypeError):
                    continue
        break
    return None


def parse_feed_table(html: str, symbol_fallback: str | None = None) -> list[dict]:
    """
    Parse the HTML fragment returned by POST /announcements.

    Handles two layouts automatically:
      6-col (company announcements): DATE TIME SYMBOL NAME TITLE DOC
      4-col (PSX notices):           DATE TIME TITLE DOC

    Returns list of dicts: {date, time, symbol, name, title, doc_id, pdf_url}.
    symbol_fallback is used for the 4-col layout (PSX notices).
    """
    soup = BeautifulSoup(html, "html.parser")
    tbl = soup.find("table", id=FEED_TABLE_ID)
    if tbl is None:
        return []

    # Detect layout from header
    headers = [th.get_text(strip=True).upper() for th in tbl.find_all("th")]
    six_col = "SYMBOL" in headers  # company announcements

    min_cols = FEED_MIN_COLS if six_col else 3
    results = []
    for row in tbl.find_all("tr")[1:]:
        cells = row.find_all("td")
        if len(cells) < min_cols:
            continue
        if six_col:
            symbol = cells[FEED_COL["SYMBOL"]].get_text(strip=True)
            name   = cells[FEED_COL["NAME"]].get_text(strip=True)
            title  = cells[FEED_COL["TITLE"]].get_text(strip=True)
            doc_cell_idx = FEED_COL["DOC"]
        else:
            # 4-col: DATE(0) TIME(1) TITLE(2) DOC(3)
            symbol = symbol_fallback or "PSX"
            name   = ""
            title  = cells[2].get_text(strip=True)
            doc_cell_idx = 3
        if not title:
            continue
        doc_id, pdf_url = None, None
        if len(cells) > doc_cell_idx:
            doc_id, pdf_url = _extract_doc_cell(cells[doc_cell_idx])
        results.append({
            "date":    cells[0].get_text(strip=True),
            "time":    cells[1].get_text(strip=True),
            "symbol":  symbol,
            "name":    name,
            "title":   title,
            "doc_id":  doc_id,
            "pdf_url": pdf_url,
        })
    return results


# ── Self-test ─────────────────────────────────────────────────────────────────

def self_test(verbose: bool = False) -> dict[str, dict]:
    """
    Fetch live PSX pages and verify structure matches our column constants.
    Returns {source: {"ok": True|False|None, "note": str}}.
    ok=None means PSX was unreachable (not counted as failure).
    """
    import httpx

    BASE = "https://dps.psx.com.pk"
    H = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        "Referer": BASE,
    }
    client = httpx.Client(headers=H, timeout=15, follow_redirects=True)
    results: dict[str, dict] = {}

    def _check(name: str, fetch_fn, parse_fn, min_rows: int, extra_check=None):
        try:
            r = fetch_fn(client)
            r.raise_for_status()
            rows = parse_fn(r.text)
            if len(rows) < min_rows:
                results[name] = {"ok": False, "note": f"Only {len(rows)} rows — expected ≥{min_rows}"}
                return
            note = f"{len(rows)} rows"
            if extra_check:
                ec = extra_check(rows)
                if ec:
                    results[name] = {"ok": False, "note": f"{len(rows)} rows but: {ec}"}
                    return
            results[name] = {"ok": True, "note": note}
        except httpx.RequestError as e:
            results[name] = {"ok": None, "note": f"PSX unreachable: {e}"}
        except Exception as e:
            results[name] = {"ok": False, "note": str(e)}

    def _check_mw_fields(rows):
        sample = rows[0]
        missing = [k for k in ("symbol", "current", "volume") if k not in sample]
        return f"missing fields {missing}" if missing else None

    def _check_ix_fields(rows):
        sample = rows[0]
        missing = [k for k in ("code", "value") if k not in sample]
        return f"missing fields {missing}" if missing else None

    _check("market_watch",
           lambda c: c.get(f"{BASE}/market-watch"),
           parse_market_watch, MW_MIN_ROWS, _check_mw_fields)

    _check("indices",
           lambda c: c.get(f"{BASE}/indices/"),
           parse_indices, IX_MIN_ROWS, _check_ix_fields)

    _check("screener",
           lambda c: c.get(f"{BASE}/screener"),
           parse_screener, SC_MIN_ROWS)

    _check("payouts_HBL",
           lambda c: c.post(f"{BASE}/company/payouts", data={"symbol": "HBL"},
                            headers={**H, "X-Requested-With": "XMLHttpRequest"}),
           parse_payouts, 1)

    _check("announcements_HBL",
           lambda c: c.get(f"{BASE}/company/HBL"),
           parse_company_announcements, 1)

    # Phase 4 checks
    def _check_ann_tabs(rows):
        missing = [r for r in rows if "doc_id" not in r]
        return f"{len(missing)} rows missing doc_id" if missing else None

    _check("company_tabs_KOSM",
           lambda c: c.get(f"{BASE}/company/KOSM"),
           parse_company_announcement_tabs, 1, _check_ann_tabs)

    def _check_feed(rows):
        if not rows:
            return "empty feed"
        missing = [r for r in rows if not r.get("symbol") or not r.get("title")]
        return f"{len(missing)} rows missing symbol/title" if missing else None

    _check("feed_companies",
           lambda c: c.post(f"{BASE}/announcements",
                            data={"type": "C", "symbol": "", "query": "",
                                  "count": 10, "offset": 0, "date_from": "",
                                  "date_to": "", "page": "annc"},
                            headers={**H, "X-Requested-With": "XMLHttpRequest"}),
           lambda html: parse_feed_table(html, symbol_fallback=None), 1, _check_feed)

    return results


if __name__ == "__main__":
    import json
    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
    print("Running PSX parsing self-test…\n")
    results = self_test(verbose=True)
    print(json.dumps(results, indent=2))
    failed  = [k for k, v in results.items() if v["ok"] is False]
    skipped = [k for k, v in results.items() if v["ok"] is None]
    passed  = [k for k, v in results.items() if v["ok"] is True]
    print(f"\nPassed: {len(passed)}  Skipped: {len(skipped)}  Failed: {len(failed)}")
    if failed:
        print(f"FAILED: {failed}")
        sys.exit(1)
    elif skipped:
        print("Some tests skipped — PSX unreachable (not a code failure)")
    else:
        print("All parsing tests passed.")
