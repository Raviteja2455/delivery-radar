#!/usr/bin/env python3
"""Delivery Radar: nightly NSE delivery, volume and futures-OI tracker.

  python radar.py update                  fetch missing trading days from NSE, then rebuild docs/data.json
  python radar.py update --source-dir D   read the NSE files from folder D instead (offline testing)
  python radar.py build                   rebuild docs/data.json from the stored history only
  python radar.py ready                   exit 0 if tonight's files (incl. FII/DII and participant OI) are all in

Data comes from NSE's public end-of-day files: security-wise delivery (sec_bhavdata_full),
the F&O bhavcopy, index closes, bulk/block deals, participant-wise F&O open interest and the
provisional FII/DII figures. History is kept as one small JSON file per trading day under data/.

Every night the script also ranks all Nifty 100 stocks for a three-month swing pick, names every
stock that meets the pick criteria that night (no waiting period between picks) and tracks how each
pick did; the pick log is data/picks.json.

It also runs a research screen over the Nifty 500 (large, mid and small caps) for 6-month to
2-year investments: quality checks, a fair value from four methods, and a buy only at a margin of
safety below it. Fundamentals come from TradingView's screener; the research log is data/research.json.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import sys
import time
import zipfile
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
OUT = ROOT / "docs" / "data.json"
IST = ZoneInfo("Asia/Kolkata")

URLS = {
    "eq": "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv",
    "fo": "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip",
    "idx": "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv",
    "n50": "https://nsearchives.nseindia.com/content/indices/ind_nifty50list.csv",
    "n100": "https://nsearchives.nseindia.com/content/indices/ind_nifty100list.csv",
    "nn50": "https://nsearchives.nseindia.com/content/indices/ind_niftynext50list.csv",
    "n100_alt": "https://www.niftyindices.com/IndexConstituent/ind_nifty100list.csv",
    "n500": "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
    "mid150": "https://nsearchives.nseindia.com/content/indices/ind_niftymidcap150list.csv",
    "small250": "https://nsearchives.nseindia.com/content/indices/ind_niftysmallcap250list.csv",
    "tv": "https://scanner.tradingview.com/india/scan",
    "bulk": "https://nsearchives.nseindia.com/content/equities/bulk.csv",
    "block": "https://nsearchives.nseindia.com/content/equities/block.csv",
    # the Large Deals page's history: kind is "bulk" or "block", dates DD-MM-YYYY, at most a year at a time
    "deals_api": ("https://www.nseindia.com/api/historicalOR/bulk-block-short-deals"
                  "?optionType={kind}_deals&from={a:%d-%m-%Y}&to={b:%d-%m-%Y}"),
    "fiidii": "https://www.nseindia.com/api/fiidiiTradeReact",
    "part": "https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{d:%d%m%Y}.csv",
}
# The first run fills about ten months of delivery history: the pick rule needs three months to warm
# up, and the replay of past picks needs three more for each pick's result to be final. Day files are
# then kept for a little over two years, so a research pick can be worked out afresh every night from
# its whole holding period.
LOOKBACK = {"eq": 300, "fo": 45, "idx": 300, "part": 45}    # calendar days kept filled (first run backfills this)
KEEP_DAYS = {"eq": 800, "fo": 90, "idx": 800, "part": 200}  # day files older than this are deleted
DEALS_KEEP = 200   # calendar days of bulk and block deals kept
DEALS_BACK = 90    # calendar days of deals filled from NSE's deal history the first time (in DEALS_STEP-day requests)
DEALS_STEP = 30
DEALS_AGAIN = 7    # every night the last week is asked again, so a night whose bulk.csv failed is filled in
DEALS_SHIP = 60    # sessions of FII and fund deals sent to the app's Deals tab
RECENT_DAYS = 5    # a failed download this recent stops the run; an older one only pauses the backfill
FO_FLAG_DAYS = 21  # stored F&O days this recent are fetched again once if they lack the Nifty-expiry flag
FII_DAYS = 6       # sessions shown in the app's FII table
# participant-wise OI columns kept, in this order, per category per day
PART_FIELDS = ("Future Index Long", "Future Index Short", "Option Index Call Long", "Option Index Call Short",
               "Option Index Put Long", "Option Index Put Short", "Future Stock Long", "Future Stock Short")
PART_TYPES = ("FII", "DII", "Pro", "Client")
DETAIL_DAYS = 40                                  # sessions of history shipped per stock
PAUSE = 0.6                                       # seconds between NSE requests
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Accept": "text/html,application/json,text/csv,*/*",
    "Accept-Language": "en-IN,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}
# Fundamentals asked of TradingView's screener for the research screen: one request for the whole
# Nifty 500. A column the server does not know is dropped and the request repeated, so a renamed
# field costs that one reading instead of the whole screen.
TV_COLS = (
    "close", "currency", "fundamental_currency_code", "market_cap_basic", "sector", "industry",
    "earnings_per_share_diluted_ttm", "earnings_per_share_basic_ttm", "price_earnings_ttm",
    "book_value_per_share_fq", "book_value_per_share_fy", "price_book_fq",
    "return_on_equity", "return_on_equity_fy", "return_on_assets", "return_on_assets_fy",
    "return_on_invested_capital", "return_on_invested_capital_fy",
    "debt_to_equity", "debt_to_equity_fy", "interst_cover_ttm", "interst_cover_fy", "net_debt_to_ebitda_fy",
    "total_revenue_yoy_growth_ttm", "total_revenue_yoy_growth_fy", "total_revenue_cagr_5y",
    "earnings_per_share_diluted_yoy_growth_ttm", "earnings_per_share_diluted_yoy_growth_fy",
    "earnings_per_share_basic_cagr_5y", "net_income_cagr_5y", "net_income_yoy_growth_ttm",
    "sustainable_growth_rate_ttm", "sustainable_growth_rate_fy",
    "net_income_ttm", "net_income_fy", "free_cash_flow_ttm", "free_cash_flow_fy",
    "cash_f_operating_activities_ttm", "cash_f_operating_activities_fy",
    "operating_margin_ttm", "net_margin_ttm",
    "dividends_yield_current", "dividend_payout_ratio_ttm", "dividend_payout_ratio_fy",
    "piotroski_f_score_ttm", "piotroski_f_score_fy", "altman_z_score_ttm", "altman_z_score_fy",
    "sloan_ratio_ttm", "sloan_ratio_fy",
    "price_target_average", "price_target_median", "price_target_high", "price_target_low",
    "recommendation_total", "recommendation_mark", "earnings_per_share_forecast_next_fy",
    "SMA50", "SMA200", "price_52_week_high", "price_52_week_low", "Perf.3M", "Perf.6M", "Perf.Y",
    "average_volume_30d_calc", "float_shares_percent_current",
    "earnings_release_date", "earnings_release_next_date", "fiscal_period_end_current",
)
TV_CHUNK = 250

# sec_bhavdata_full columns kept, in this order, per stock per day
EQ_FIELDS = ("PREV_CLOSE", "OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE",
             "TTL_TRD_QNTY", "TURNOVER_LACS", "NO_OF_TRADES", "DELIV_QTY", "DELIV_PER")
EQ_KEYS = ("pc", "o", "h", "l", "c", "v", "tl", "nt", "dq", "dp")


# ----------------------------------------------------------------------------- small helpers
def jload(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def jsave(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def num(x):
    x = (x or "").strip().replace(",", "")
    if x in ("", "-", "NA", "N.A.", "nil"):
        return None
    try:
        v = float(x)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def pct(a, b):
    return (a / b - 1) * 100 if a is not None and b else None


def rnd(x, n=2):
    return None if x is None else round(x, n)


def whole(x):
    return None if x is None else int(round(x))


def parse_date(s):
    s = (s or "").strip()
    for f in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y", "%d-%B-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def csv_rows(text):
    """Yield dicts from an NSE CSV, tolerating the spaces NSE puts around names and values."""
    header = None
    for rec in csv.reader(io.StringIO(text)):
        if not rec or not any(c.strip() for c in rec):
            continue
        if header is None:
            header = [h.strip() for h in rec]
            continue
        yield {h: (rec[i].strip() if i < len(rec) else "") for i, h in enumerate(header)}


def calendar_days(start, end):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


# Three-month swing pick: a stock is named on any night it passes the trend checks and scores `min_score`
# or more out of 100, with no waiting period between picks. Each pick aims for `target_pct` within
# `window_days`, with a closing-basis stop `stop_pct` under the entry. config.json's "pick" block overrides these.
PICK_DEFAULTS = {"min_score": 90.0, "target_pct": 5.0, "window_days": 91, "stop_pct": 8.0}


# Research portfolio: 6-month to 2-year investments from the Nifty 500, bought only at a margin of safety
# below fair value. All percentages; config.json's "research" block overrides any of them.
RESEARCH_DEFAULTS = {
    # Every stock that clears every check is named on the night it qualifies, each sized at pick_size;
    # which ones to take is the investor's call, by budget. The four limits are off at 0: max_positions
    # caps how many picks are open at once, every_days spaces new picks out, max_sector and max_small
    # cap picks in one sector and in small caps.
    "pick_size": 100000, "max_positions": 0, "every_days": 0, "max_sector": 0, "max_small": 0,
    "discount_large": 20.0, "discount_mid": 25.0, "discount_small": 30.0,  # margin of safety: % below fair value needed to buy
    "stop_large": 15.0, "stop_mid": 18.0, "stop_small": 22.0,         # closing-basis stop under the buy price
    # Return demanded: the 10-year government bond yield (about 7.3% in November 2026) plus roughly
    # 5 points for owning shares, and more for smaller companies. Revisit when bond yields move a point.
    "coe_large": 12.5, "coe_mid": 13.5, "coe_small": 15.0,
    "terminal_growth": 5.0, "growth_cap": 15.0, "growth_cap_lender": 12.0, "target_cap": 60.0,
    "medium_days": 365, "long_days": 730,
}


def load_config():
    cfg = jload(ROOT / "config.json", {})
    research = dict(RESEARCH_DEFAULTS)
    for k, v in (cfg.get("research") or {}).items():
        off = v == 0 and k in ("max_positions", "every_days", "max_sector", "max_small")  # 0 switches a limit off
        if k in research and isinstance(v, (int, float)) and not isinstance(v, bool) and (v > 0 or off):
            research[k] = int(v) if isinstance(RESEARCH_DEFAULTS[k], int) else float(v)
    pick = dict(PICK_DEFAULTS)
    for k, v in (cfg.get("pick") or {}).items():
        if k in pick and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            pick[k] = int(v) if k == "window_days" else float(v)
    extra = [str(s).strip().upper() for s in cfg.get("extra_symbols", []) if str(s).strip()]
    notes = {}
    for sym, n in (cfg.get("notes") or {}).items():
        if isinstance(n, dict) and n.get("text"):
            bias = n.get("bias", 0)
            notes[str(sym).strip().upper()] = {
                "bias": bias if bias in (-1, 0, 1) else 0,
                "text": str(n["text"]),
                "as_of": str(n.get("as_of", "")),
            }
    # Stocks kept out of research picks by hand, with the reason: what a screen can't read (a pledge,
    # a governance question, bad loans) is recorded here after reading the company's own filings.
    skip = {str(k).strip().upper(): str(v).strip() for k, v in (cfg.get("research_skip") or {}).items() if str(v).strip()}
    # Deal clients forced to count as FII ("fii") or not ("not_fii"), by any part of the name, where the
    # name patterns in deal_classifier get one wrong.
    dn = cfg.get("deal_names") or {}
    deal_names = {k: [str(x).strip() for x in dn.get(k, []) if str(x).strip()] for k in ("fii", "not_fii")}
    return {"extra_symbols": extra, "notes": notes, "pick": pick, "research": research, "research_skip": skip,
            "deal_names": deal_names}


# ----------------------------------------------------------------------------- NSE access
class Source:
    """Reads NSE files from the internet, or from a local folder when testing."""

    def __init__(self, folder=None):
        self.folder = Path(folder) if folder else None
        self._session = None

    def _http(self):
        if self._session is None:
            import requests
            s = requests.Session()
            s.headers.update(HEADERS)
            try:
                s.get("https://www.nseindia.com/", timeout=20)  # sets the cookies NSE's API wants
            except Exception:
                pass
            self._session = s
        return self._session

    def get(self, url, binary=False):
        """Return the file's text (or bytes), or None when NSE has no such file."""
        if self.folder:
            name = "fiidiiTradeReact.json" if url == URLS["fiidii"] else url.rsplit("/", 1)[-1]
            if "bulk-block-short-deals" in url:  # deal history: one file per kind, whatever the dates
                name = "deals_api_" + ("block" if "block_deals" in url else "bulk") + ".json"
            p = self.folder / name
            if not p.exists():
                return None
            return p.read_bytes() if binary else p.read_text(encoding="utf-8-sig", errors="replace")
        err = None
        for attempt in range(3):
            try:
                r = self._http().get(url, timeout=40)
                time.sleep(PAUSE)
                if r.status_code in (403, 404):  # NSE answers 403 or 404 for files it doesn't have
                    return None
                r.raise_for_status()
                if binary:
                    return r.content
                text = r.content.decode("utf-8-sig", errors="replace")
                return None if text.lstrip().startswith("<") else text  # an HTML error page, not data
            except Exception as e:
                err = e
                time.sleep(3 * (attempt + 1))
        raise RuntimeError(f"NSE request kept failing: {url} ({err})")

    def post_json(self, url, payload):
        """POST a JSON query (TradingView's screener). Returns (HTTP status, parsed body or None)."""
        if self.folder:
            # Offline: tv_scan.json holds {"unknown": [columns to refuse], "rows": {ticker: {column: value}}}.
            doc = jload(self.folder / "tv_scan.json", None)
            if doc is None:
                return 404, None
            bad = [c for c in payload["columns"] if c in doc.get("unknown", [])]
            if bad:
                return 400, {"error": f'Unknown field "{bad[0]}"', "data": None}
            data = [{"s": t, "d": [doc["rows"][t].get(c) for c in payload["columns"]]}
                    for t in payload["symbols"]["tickers"] if t in doc["rows"]]
            return 200, {"totalCount": len(data), "data": data}
        import requests
        err = None
        for attempt in range(3):
            try:
                r = requests.post(url, data=json.dumps(payload), timeout=40, headers={
                    "User-Agent": HEADERS["User-Agent"], "Content-Type": "text/plain;charset=UTF-8",
                    "Origin": "https://in.tradingview.com", "Referer": "https://in.tradingview.com/"})
                time.sleep(PAUSE)
                try:
                    body = r.json()
                except ValueError:
                    body = None
                if r.status_code in (200, 400):
                    return r.status_code, body
                err = f"HTTP {r.status_code}"
            except Exception as e:
                err = e
            time.sleep(3 * (attempt + 1))
        raise RuntimeError(f"screener request kept failing: {url} ({err})")


# ----------------------------------------------------------------------------- parsers
def parse_n50(text):
    out = []
    for r in csv_rows(text):
        sym = r.get("Symbol")
        if sym:
            out.append({"s": sym, "n": r.get("Company Name") or sym, "ind": r.get("Industry", "")})
    return out


def parse_eq(text, symbols):
    day, rows = None, {}
    for r in csv_rows(text):
        if r.get("SERIES") != "EQ" or r.get("SYMBOL") not in symbols:
            continue
        day = day or parse_date(r.get("DATE1"))
        rows[r["SYMBOL"]] = [num(r.get(k)) for k in EQ_FIELDS]
    return day, rows


def parse_fo(blob, symbols):
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        text = z.read(name).decode("utf-8-sig", errors="replace")
    by_sym, day, nifty_expiry = {}, None, 0
    for r in csv_rows(text):
        if (r.get("FinInstrmTp") == "IDO" and r.get("TckrSymb") == "NIFTY"
                and r.get("XpryDt") and r.get("XpryDt") == r.get("TradDt")):
            nifty_expiry = 1
        if r.get("FinInstrmTp") != "STF" or r.get("TckrSymb") not in symbols:
            continue
        day = day or parse_date(r.get("TradDt"))
        by_sym.setdefault(r["TckrSymb"], []).append(r)
    out = {}
    for sym, contracts in by_sym.items():
        contracts.sort(key=lambda r: r.get("XpryDt", ""))
        trade_day = contracts[0].get("TradDt", "")
        expiring = [c for c in contracts if c.get("XpryDt") == trade_day]
        live = [c for c in contracts if c.get("XpryDt") != trade_day] or contracts
        near = live[0]
        out[sym] = {
            "oi": sum(num(c.get("OpnIntrst")) or 0 for c in live),
            "doi": sum(num(c.get("ChngInOpnIntrst")) or 0 for c in live),
            "fc": num(near.get("ClsPric")),
            "x": 1 if expiring else 0,  # expiry day: OI change is distorted by roll-over
        }
    # Nifty options expired today (weekly expiry), so the day's option open interest lost the expiring series.
    out["_nx"] = nifty_expiry
    return day, out


def parse_part(text):
    """Participant-wise open interest: contracts held long and short by FIIs, DIIs, Pros and Clients."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    start = next((i for i, ln in enumerate(lines) if ln.lstrip('"').lower().startswith("client type")), None)
    if start is None:
        return None, {}
    m = re.search(r"as on\s+([A-Za-z]{3,9}\s+\d{1,2},\s*\d{4})", " ".join(lines[:start]))
    day = None
    if m:
        for f in ("%b %d, %Y", "%B %d, %Y", "%b %d,%Y"):
            try:
                day = datetime.strptime(m.group(1), f).date()
                break
            except ValueError:
                pass
    out = {}
    for r in csv_rows("\n".join(lines[start:])):
        kind = r.get("Client Type")
        vals = [num(r.get(k)) for k in PART_FIELDS]
        if kind in PART_TYPES and all(v is not None for v in vals):
            out[kind] = [int(v) for v in vals]
    return day, out


def parse_idx(text):
    names = {"nifty 50": "nifty", "india vix": "vix", "nifty bank": "bank", "nifty 500": "n500"}
    day, out = None, {}
    for r in csv_rows(text):
        key = names.get((r.get("Index Name") or "").strip().lower())
        if not key:
            continue
        day = day or parse_date(r.get("Index Date"))
        out[key] = num(r.get("Closing Index Value"))
        out[key + "_chg"] = num(r.get("Change(%)"))
    return day, out


def deal_row(d, sym, kind, client, side, q, p, name, keep):
    """One bulk/block deal in the stored shape, or None if it isn't kept (see deal_keeper)."""
    client = clean_name(client)
    if not sym or not d or not keep(sym, client):
        return None
    x = {"d": d.isoformat(), "s": sym, "k": kind, "cl": client, "bs": (side or "").strip().upper(), "q": q, "p": p}
    if name and not keep.known(sym):
        x["n"] = clean_name(name)  # the company's name, kept only for stocks outside the tracked lists
    return x


def parse_deals(text, kind, keep):
    """NSE's same-day bulk.csv or block.csv."""
    out = []
    for r in csv_rows(text):
        price_key = next((k for k in r if k.lower().startswith("trade price")), None)
        x = deal_row(parse_date(r.get("Date")), r.get("Symbol"), kind, r.get("Client Name", ""), r.get("Buy/Sell"),
                     num(r.get("Quantity Traded")), num(r.get(price_key)) if price_key else None,
                     r.get("Security Name"), keep)
        if x:
            out.append(x)
    return out


def parse_deals_api(text, kind, keep):
    """NSE's deal-history API (the Large Deals page): {"data": [{"BD_DT_DATE": "01-DEC-2025", ...}]}."""
    try:
        doc = json.loads(text)
    except (TypeError, ValueError):
        return None
    rows = doc.get("data") if isinstance(doc, dict) else doc
    if not isinstance(rows, list):
        return None
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        x = deal_row(parse_date(str(r.get("BD_DT_DATE") or "")), str(r.get("BD_SYMBOL") or "").strip(), kind,
                     r.get("BD_CLIENT_NAME") or "", r.get("BD_BUY_SELL"),
                     num(str(r.get("BD_QTY_TRD") or "")), num(str(r.get("BD_TP_WATP") or "")),
                     r.get("BD_SCRIP_NAME"), keep)
        if x:
            out.append(x)
    return out


def parse_deals_table(text, kind, keep):
    """A deal list as CSV with NSE's column names in whichever spelling it uses ("Buy/Sell", "Buy / Sell"...).
    Returns (kept rows, rows read), or (None, 0) when it isn't such a table."""
    out, raw, cols = [], 0, None
    for r in csv_rows(text):
        if cols is None:
            keys = list(r)
            flat = {k: re.sub(r"[^a-z]", "", k.lower()) for k in keys}

            def pick(*words, without=""):
                return next((k for k in keys if all(w in flat[k] for w in words) and not (without and without in flat[k])), None)
            cols = {"d": pick("date"), "s": pick("symbol"), "n": pick("security") or pick("name", without="client"),
                    "cl": pick("client"), "bs": pick("buy"), "q": pick("quantity"), "p": pick("price")}
            if not all(cols[k] for k in ("d", "s", "cl", "bs", "q")):
                return None, 0
        d = parse_date(r.get(cols["d"]))
        if not d:
            continue
        raw += 1
        x = deal_row(d, (r.get(cols["s"]) or "").strip(), kind, r.get(cols["cl"]), r.get(cols["bs"]),
                     num(r.get(cols["q"])), num(r.get(cols["p"])) if cols["p"] else None,
                     r.get(cols["n"]) if cols["n"] else None, keep)
        if x:
            out.append(x)
    return (out, raw) if cols else (None, 0)


# ----------------------------------------------------------------------------- deal participants
# Who is behind a deal, read from the client name NSE prints. There is no official tag, so this is pattern
# matching on names, in this order: names config.json forces either way; any mutual fund (always Indian);
# the Indian arm of a foreign bank or broker ("Goldman Sachs (India) Securities") unless the name also says
# it is offshore; then foreign names; then Indian insurers and pension funds. Everything else (promoters,
# trading firms, individuals, companies) is "other".
#   F = foreign portfolio investor (FII/FPI), V = foreign private-equity, venture or promoter holder,
#   D = mutual fund, insurer or pension fund, O = other
FOREIGN_NAMES = (
    # banks and brokers' FPI entities, which take most block deals for their clients
    "GOLDMAN SACHS", "MORGAN STANLEY", "SOCIETE GENERALE", "BNP PARIBAS", "CITIGROUP GLOBAL", "CITIBANK N",
    "JPMORGAN", "J.P. MORGAN", "J P MORGAN", "J. P. MORGAN", "COPTHALL", "BOFA SECURITIES", "MERRILL LYNCH",
    "NOMURA", r"\bUBS\b", "HSBC", "BARCLAYS", "DEUTSCHE BANK", "CREDIT SUISSE", "CLSA", "MACQUARIE", "MIZUHO",
    "MUFG", "SMBC", "DBS BANK", "JEFFERIES", "NATIXIS", "CREDIT AGRICOLE", "CACEIS",
    # fund managers
    "VANGUARD", "BLACKROCK", "ISHARES", "FIDELITY", r"\bFMR\b", "GQG", "CAPITAL GROUP", "SMALLCAP WORLD FUND",
    "NEW WORLD FUND", "AMERICAN FUNDS", "T. ROWE", "T ROWE", "WELLINGTON", "INVESCO", "ABERDEEN", "ABRDN",
    "SCHRODER", "NORDEA", "NEUBERGER", "TEMPLETON", "MATTHEWS", "WASATCH", "WILLIAM BLAIR", "ASHMORE",
    "EASTSPRING", "AMUNDI", r"\bAXA\b", "ALLIANZ GLOBAL", "PIMCO", "JANUS", "ARTISAN", "DODGE & COX", "LAZARD",
    "ROBECO", r"\bDWS\b", "UNION INVESTMENT", "LEGAL AND GENERAL", "LEGAL & GENERAL", "BAILLIE GIFFORD",
    "FIRST STATE", "STEWART INVESTORS", "PINEBRIDGE", "MANULIFE", "THREADNEEDLE", "COLUMBIA FUNDS", "COLUMBIA ACORN",
    "METZLER", "EURO PACIFIC", "EUROPACIFIC", "ASIAN GEMS",
    "PRUDENTIAL HONG KONG", "FACTORY MUTUAL", "AMANSA", "NALANDA", "STEADVIEW", "TRUSTBRIDGE", r"KOTAK MAHINDRA \(INTERNATIONAL\)",
    # hedge funds and trading houses registered as FPIs
    "INTEGRATED CORE STRATEGIES", "MILLENNIUM", "CITADEL", "JANE STREET", "GHISALLO", "VIRIDIAN", "NORTH ROCK",
    "OXBOW", "VITTORIA", "DYMON", "SEGANTII", "OPTIVER", "ELLIOTT", "TIGER GLOBAL", "MARSHALL WACE", "QUADRATURE",
    "PLATINUM JASMINE",
    # sovereign funds, pension funds, development banks
    "NORGES BANK", "GOVERNMENT OF SINGAPORE", "MONETARY AUTHORITY", "ABU DHABI INVESTMENT", "KUWAIT INVESTMENT",
    "QATAR INVESTMENT", "PUBLIC INVESTMENT FUND", "CAISSE DE DEPOT", "CANADA PENSION", "CPP INVESTMENT",
    "ONTARIO TEACHERS", "OMERS", "BRITISH COLUMBIA INVESTMENT", "ALBERTA INVESTMENT", "CALIFORNIA PUBLIC",
    "CALIFORNIA STATE TEACHERS", "RETIREMENT SYSTEM", "RETIREMENT FUND", "PUBLIC SCHOOL EMPLOYEES",
    "STATE OF WISCONSIN", "NEW YORK STATE", "INTERNATIONAL MONETARY FUND", "INTERNATIONAL FINANCE CORPORATION",
    "ASIAN DEVELOPMENT BANK", "TEMASEK", "KHAZANAH", "MUBADALA", "STICHTING", "ALASKA PERMANENT", "UNIVERSITY",
    "ENDOWMENT", "SOVEREIGN",
    # tell-tale words in fund names and registered addresses
    "MAURITIUS", "SINGAPORE", "CAYMAN", "LUXEMBOURG", "IRELAND", "HONG KONG", "NETHERLANDS", "DELAWARE",
    r"\(U\.?K\.?\)", r"\bPLC\b", r"\bSICAV\b", r"\bPTE\b", r"\bGMBH\b", r"\bAG\b", r"\bL\.?P\.?$", r"\bLLC\b",
    "MASTER FUND", "OFFSHORE", "EMERGING MARKET", r"\bODI\b", r"\bFPI\b", r"\bIFSC\b", "GLOBAL FUND",
)
# Foreign private-equity, venture and promoter holders: they bought before the listing (as direct investment, not
# portfolio money) and appear in deals as sellers. They are kept apart from FIIs, so "FII selling" means portfolio
# investors selling, as in the exchanges' daily FII figure.
VENTURE_NAMES = (
    "SOFTBANK", r"\bSVF\b", "PROSUS", "NASPERS", "TENCENT", "ALPHA WAVE", "PEAK XV", "SEQUOIA CAPITAL", "LIGHTSPEED",
    r"\bACCEL\b", "Y COMBINATOR", r"\bYCVC\b", r"\bYCS\d", "RIBBIT", "EIGHT ROADS", "GENERAL ATLANTIC", "WARBURG PINCUS",
    r"\bKKR\b", "BLACKSTONE", r"\bBREP\b", "CARLYLE", "BAIN CAPITAL", r"\bTPG\b", r"\bEQT\b", "NEWQUEST", "BIDCO",
    "HOECHST", r"\bB\.?\s?V\.?$", r"\bAPS$",
)
OFFSHORE_NAMES = r"MAURITIUS|SINGAPORE|CAYMAN|LUXEMBOURG|IRELAND|HONG KONG|\bIFSC\b|\bODI\b|\bFPI\b"
MF_NAMES = r"MUTUAL FUND|\bMF\b"
DOMESTIC_NAMES = (r"LIFE INSURANCE|INSURANCE CO|GENERAL INSURANCE|ASSURANCE|NATIONAL PENSION|PENSION SYSTEM|"
                  r"PROVIDENT FUND|\bLIC OF INDIA\b")
INDIA_ARM = r"\(INDIA\)|\bINDIA\s+(PRIVATE|PVT|LIMITED|LTD|COMPANY)\b"


def clean_name(s):
    """A client or company name with any HTML NSE left in it removed and spaces tidied."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", str(s or ""))).strip()


def deal_classifier(cfg):
    """A function from client name to "F", "V", "D" or "O". config.json's "deal_names" adds names either way:
    {"fii": ["SOME FUND"], "not_fii": ["SOME INDIAN FIRM"]} (parts of names, any case)."""
    names = cfg.get("deal_names") or {}
    force_f = [s.upper() for s in names.get("fii", []) if s]
    force_o = [s.upper() for s in names.get("not_fii", []) if s]
    foreign = re.compile("|".join(f"(?:{p})" for p in FOREIGN_NAMES))
    venture = re.compile("|".join(f"(?:{p})" for p in VENTURE_NAMES))
    offshore, mf, domestic, india = (re.compile(p) for p in (OFFSHORE_NAMES, MF_NAMES, DOMESTIC_NAMES, INDIA_ARM))
    memo = {}

    def who(client):
        n = clean_name(client).upper()
        if n in memo:
            return memo[n]
        if any(s in n for s in force_o):
            t = "O"
        elif any(s in n for s in force_f):
            t = "F"
        elif mf.search(n):
            t = "D"
        elif india.search(n) and not offshore.search(n):
            t = "O"
        elif venture.search(n):
            t = "V"
        elif foreign.search(n):
            t = "F"
        elif domestic.search(n):
            t = "D"
        else:
            t = "O"
        memo[n] = t
        return t
    return who


def deal_keeper(symbols, who):
    """Which deals are stored: every deal in a tracked stock, and an FII's or a fund's deal in any stock."""
    def keep(sym, client):
        return sym in symbols or who(client) != "O"
    keep.known = lambda sym: sym in symbols
    return keep


def deal_key(x):
    return (x["d"], x["s"], x["k"], clean_name(x["cl"]).upper(), x["bs"], round(x["q"] or 0), round(x["p"] or 0, 2))


def parse_fiidii(text):
    data = json.loads(text)
    day, out = None, {}
    for r in data if isinstance(data, list) else []:
        cat = str(r.get("category", "")).upper()
        d = parse_date(r.get("date"))
        net = num(str(r.get("netValue", "")))
        if d is None or net is None:
            continue
        day = d
        if "FII" in cat or "FPI" in cat:
            out["fii"] = net
        elif "DII" in cat:
            out["dii"] = net
    return day, out


# ----------------------------------------------------------------------------- update
def fetch_n100(src, n50):
    """The Nifty 100 list: NSE's own file, else Nifty 50 + Nifty Next 50, else the copy on niftyindices.com.

    Returns [] when none of them answers with a list that looks right (about 100 names, the Nifty 50 among them)."""
    have = {x["s"] for x in n50}

    def good(rows):
        syms = {x["s"] for x in rows}
        return 90 <= len(syms) <= 110 and len(have & syms) >= 40

    def read(key):
        try:
            text = src.get(URLS[key])
        except RuntimeError as e:
            print(f"{key} list unavailable: {e}")
            return []
        return parse_n50(text) if text else []

    rows = read("n100")
    if good(rows):
        return rows
    nxt = read("nn50")
    if nxt:
        seen, both = set(), []
        for x in n50 + nxt:
            if x["s"] not in seen:
                seen.add(x["s"])
                both.append(x)
        if good(both):
            return both
    rows = read("n100_alt")
    return rows if good(rows) else []


def fetch_n500(src, meta, names):
    """The research universe: the Nifty 500, each stock tagged large (Nifty 100), mid (Nifty Midcap 150)
    or small (Nifty Smallcap 250). Keeps the saved list when NSE does not answer."""
    def read(key):
        try:
            text = src.get(URLS[key])
        except RuntimeError as e:
            print(f"{key} list unavailable: {e}")
            return []
        return parse_n50(text) if text else []

    rows = read("n500")
    least = 100 if src.folder else 450  # the offline sample has a short list
    if not least <= len({x["s"] for x in rows}) <= 520:
        print("NSE did not send the Nifty 500 list; " + ("using the list saved earlier." if meta.get("nifty500")
              else "the research screen covers the Nifty 100 only."))
        return
    mid, small = {x["s"] for x in read("mid150")}, {x["s"] for x in read("small250")}
    large = set(meta.get("nifty100", []))
    cap = {}
    for x in rows:
        s = x["s"]
        names.setdefault(s, {"n": x["n"], "ind": x["ind"]})
        cap[s] = "L" if s in large else "M" if s in mid else "S" if s in small else None
    meta["nifty500"] = [x["s"] for x in rows]
    meta["cap"] = cap  # None where the mid and small lists did not arrive; market value decides those


def tv_tickers(sym):
    """The screener's names for an NSE symbol. It writes M&M as M_M in some places and M&M in others,
    so both are asked for; the one it doesn't know is ignored."""
    sym = sym.upper()
    return list(dict.fromkeys(["NSE:" + re.sub(r"[^A-Z0-9]", "_", sym), "NSE:" + sym]))


def fetch_fundamentals(src, symbols, today):
    """One fundamentals snapshot for `symbols` from TradingView's screener, saved as data/fund.json.

    Keeps the previous snapshot when the screener does not answer; the app then shows its date."""
    back = {t: s for s in symbols for t in tv_tickers(s)}
    tickers = sorted(back)
    cols, dropped, rows = list(TV_COLS), [], {}
    try:
        for _ in range(len(TV_COLS)):  # each pass either completes or drops one column the screener refuses
            rows, unknown = {}, None
            for k in range(0, len(tickers), TV_CHUNK):
                query = {"symbols": {"tickers": tickers[k:k + TV_CHUNK], "query": {"types": []}}, "columns": cols}
                status, body = src.post_json(URLS["tv"], query)
                if status == 200 and body and isinstance(body.get("data"), list):
                    for x in body["data"]:
                        if x.get("s") in back and isinstance(x.get("d"), list) and len(x["d"]) == len(cols):
                            rows[back[x["s"]]] = x["d"]
                    continue
                m = re.search(r'Unknown field "([^"]+)"', str((body or {}).get("error", "")))
                if status == 400 and m and m.group(1) in cols and len(cols) > 10:
                    unknown = m.group(1)
                    break
                raise RuntimeError(f"unexpected screener answer (HTTP {status}): {str(body)[:200]}")
            if unknown is None:
                break
            cols.remove(unknown)
            dropped.append(unknown)
    except RuntimeError as e:
        print(f"Fundamentals unavailable tonight: {e}")
        return
    save_fundamentals(rows, cols, dropped, symbols, today)


def save_fundamentals(rows, cols, dropped, symbols, today):
    if len(rows) < 0.5 * len(symbols):
        print(f"Fundamentals: only {len(rows)} of {len(symbols)} stocks answered, so the earlier snapshot is kept.")
        return
    if dropped:
        print(f"Fundamentals: the screener no longer has {', '.join(dropped)}")
    missing = sorted(set(symbols) - set(rows))
    if missing:
        print(f"Fundamentals: no row for {len(missing)} stocks: {', '.join(missing[:25])}{' …' if len(missing) > 25 else ''}")
    jsave(DATA / "fund.json", {"d": today.isoformat(), "cols": cols, "rows": rows})
    print(f"Fundamentals: {len(rows)} of {len(symbols)} stocks, {len(cols)} readings each")


def tracked_symbols(doc, today, rules):
    """Symbols of live picks still inside their three-month window."""
    cut = (today - timedelta(days=rules["window_days"] + 30)).isoformat()
    return {p["s"] for p in doc.get("picks", []) if p.get("d", "") >= cut and p.get("s")}


def holiday_copies(eq):
    """Stored days whose delivery file repeats the previous stored day's exactly.

    On some holidays NSE answers that day's address with the previous session's file instead of
    "not found". A real session never repeats every stock's prices and volumes, so an exact
    repeat is a holiday, not a trading day."""
    days = sorted(d for d in eq if eq[d])
    return {d for prev, d in zip(days, days[1:]) if eq[d] == eq[prev]}


def deal_api(src, kind, a, b, keep):
    """One request to NSE's deal-history API. Returns (kept rows, rows NSE sent), or (None, 0) on no answer.

    The CSV download (as on NSE's Large Deals page) comes first: the JSON answer stops at about 70 rows,
    which cuts off a busy session's bulk deals (seen in November 2026). JSON is the fallback."""
    for url in (URLS["deals_api"].format(kind=kind, a=a, b=b) + "&csv=true", URLS["deals_api"].format(kind=kind, a=a, b=b)):
        try:
            t = src.get(url)
        except RuntimeError:
            t = None
        if not t or not t.strip():
            continue
        if t.lstrip()[:1] in "{[":
            rows = parse_deals_api(t, kind.upper(), keep)
            if rows is None:
                continue
            try:
                doc = json.loads(t)
                raw = len((doc.get("data") if isinstance(doc, dict) else doc) or [])
            except (TypeError, ValueError, AttributeError):
                raw = 0
            return rows, raw
        rows, raw = parse_deals_table(t, kind.upper(), keep)
        if rows is not None:
            return rows, raw
    return None, 0


def fetch_deal_history(src, meta, today, keep, add, sessions):
    """Deals from NSE's deal-history API: the last DEALS_AGAIN days every night (so a night whose bulk.csv
    failed is filled in), and, until it is done, the DEALS_BACK days before that.

    Block deals come DEALS_STEP days per request. Bulk deals come one session per request: asked for a
    longer range, NSE sends only the first session's list (seen in November 2026). meta["deals_from"] and
    meta["bulk_from"] are the first day each kind has been read back to. NSE's API sometimes refuses cloud
    servers; then the same-day files alone keep the record going, and the next run carries on."""
    last = max(sessions) if sessions else ""
    start, recent = today - timedelta(days=DEALS_BACK), today - timedelta(days=DEALS_AGAIN)
    if meta.get("deals_v") != 3:  # read both kinds again in full once: v1 read truncated JSON, v3 knows more FII names
        meta.pop("deals_from", None)
        meta.pop("bulk_from", None)
        meta["deals_v"] = 3
    total = 0
    for kind, key, step in (("block", "deals_from", DEALS_STEP), ("bulk", "bulk_from", 1)):
        have = meta.get(key)
        want = [d for d in reversed(list(calendar_days(start, today)))
                if (d >= recent or not have or d.isoformat() < have)
                and (d.isoformat() in sessions or (d.isoformat() > last and d.weekday() < 5))]
        windows = []  # [oldest, newest] day of each request, newest request first
        for d in want:
            if windows and (windows[-1][1] - d).days < step:
                windows[-1][0] = d
            else:
                windows.append([d, d])
        sent = []
        for a, b in windows:
            rows, raw = deal_api(src, kind, a, b, keep)
            if rows is None:
                print(f"NSE's {kind}-deal history did not answer for {a:%d %b} to {b:%d %b}; the next run carries on from there.")
                break
            total += add(rows)
            sent.append(raw)
            if not have or a.isoformat() < have:
                have = a.isoformat()
        meta[key] = have
        if sent:
            print(f"{kind.capitalize()}-deal history: {len(sent)} requests, {sum(sent)} rows from NSE "
                  f"(at most {max(sent)} in one), read back to {have}")
    print(f"Deal history: {total} new deals")
    return total


def fetch_deal_prices(src, deals, who, uset, today):
    """Latest close of stocks with an FII or fund deal that the stored delivery files don't cover (outside
    the Nifty 500), read once from the latest full delivery file into data/dealpx.json."""
    stored = sorted(p.stem for p in (DATA / "eq").glob("*.json"))
    if not stored:
        return
    last = stored[-1]
    cut = (date.fromisoformat(last) - timedelta(days=int(DEALS_SHIP * 1.6))).isoformat()
    syms = {x["s"] for x in deals if x["d"] >= cut and x["s"] not in uset and who(x["cl"]) != "O"}
    old = jload(DATA / "dealpx.json", {})
    if old.get("d") == last and syms <= set(old.get("rows", {})):
        return
    rows = {}
    if syms:
        try:
            blob = src.get(URLS["eq"].format(d=date.fromisoformat(last)))
        except RuntimeError as e:
            print(f"Prices of out-of-index deal stocks unavailable: {e}")
            return
        day, rows = parse_eq(blob, syms) if blob else (None, {})
        if not day or day.isoformat() != last:
            return
    jsave(DATA / "dealpx.json", {"d": last, "rows": {s: [rnd(r[4]), rnd(r[0])] for s, r in sorted(rows.items())}})


def update(src, today=None):
    now = datetime.now(IST)
    today = today or now.date()
    meta = jload(DATA / "meta.json", {})
    cfg = load_config()

    text = src.get(URLS["n50"])
    n50 = parse_n50(text) if text else []
    if len(n50) < 40:
        sys.exit("NSE did not send the Nifty 50 list (site down or blocking this server). Nothing was changed.")
    meta["nifty50"] = [x["s"] for x in n50]
    names = meta.get("names", {})
    for x in n50:
        names[x["s"]] = {"n": x["n"], "ind": x["ind"]}
    n100 = fetch_n100(src, n50)
    if n100:
        meta["nifty100"] = [x["s"] for x in n100]
        for x in n100:
            names[x["s"]] = {"n": x["n"], "ind": x["ind"]}
    elif meta.get("nifty100"):
        print("NSE did not send the Nifty 100 list today; using the list saved earlier.")
    else:
        print("NSE did not send the Nifty 100 list; tonight covers the Nifty 50 only and no pick is made.")
    fetch_n500(src, meta, names)
    meta["names"] = names
    # Stocks with a live pick stay in the downloads even if they leave the index, so the pick can be tracked.
    tracked = tracked_symbols(jload(DATA / "picks.json", {}), today, cfg["pick"])
    tracked |= {p["s"] for p in jload(DATA / "research.json", {}).get("picks", []) if p.get("s") and not p.get("done")}
    research = set(meta.get("nifty500", [])) or set(meta.get("nifty100", []))
    universe = sorted(set(meta["nifty50"]) | set(meta.get("nifty100", [])) | research | set(cfg["extra_symbols"]) | tracked)
    uset = set(universe)
    fetch_fundamentals(src, sorted(research | tracked), today)

    missing = {k: set(v) for k, v in meta.get("missing", {}).items()}
    for k in ("eq", "fo", "idx", "part"):
        missing.setdefault(k, set())
    fetched = {"eq": 0, "idx": 0, "fo": 0, "part": 0}

    # Earlier versions saved those holiday copies as trading days; drop any still stored.
    stored = {p.stem: jload(p, {}).get("rows", {}) for p in (DATA / "eq").glob("*.json")}
    for iso in sorted(holiday_copies(stored)):
        (DATA / "eq" / f"{iso}.json").unlink()
        missing["eq"].add(iso)
        print(f"Removed eq {iso}: it repeated the previous session's file, so it was a holiday")

    for kind in ("eq", "idx", "fo", "part"):  # eq first: it tells us which days were trading days
        # Newest day first, so tonight's files are in before any long backfill starts. Saturdays and
        # Sundays are asked for too: NSE trades on some of them (Budget day, Diwali's Muhurat session),
        # and a session left out makes the next day's move look like a split.
        for d in reversed(list(calendar_days(today - timedelta(days=LOOKBACK[kind]), today))):
            iso = d.isoformat()
            if iso in missing[kind] or (kind != "eq" and iso in missing["eq"]):
                continue
            if kind != "eq" and d.weekday() >= 5 and not (DATA / "eq" / f"{iso}.json").exists():
                continue  # a weekend with no delivery file was not a session
            path = DATA / kind / f"{iso}.json"
            if path.exists():
                stored = jload(path, {})
                if kind == "eq" and not uset <= set(stored.get("u", [])):
                    pass  # fetch again: symbols were added since this day was saved
                elif kind == "fo" and "_nx" not in stored and d >= today - timedelta(days=FO_FLAG_DAYS):
                    pass  # fetch again once to record whether Nifty options expired that day
                elif kind == "fo" and not uset <= set(stored.get("_u", [])):
                    pass  # fetch again: symbols were added since this day was saved
                else:
                    continue
            try:
                blob = src.get(URLS[kind].format(d=d), binary=(kind == "fo"))
            except RuntimeError as e:
                if d >= today - timedelta(days=RECENT_DAYS):
                    raise
                # NSE sometimes stops answering part-way through a long backfill. Keep what arrived;
                # the next run carries on from here.
                print(f"{kind}: stopped back-filling at {iso}; the next run continues ({e})")
                break
            if blob is None:
                if d < today - timedelta(days=3):  # NSE publishes the same evening; older gaps are holidays
                    missing[kind].add(iso)
                continue
            if kind == "eq":
                day, rows = parse_eq(blob, uset)
            elif kind == "fo":
                day, rows = parse_fo(blob, uset)
            elif kind == "part":
                day, rows = parse_part(blob)
            else:
                day, rows = parse_idx(blob)
            if day and day != d:
                # A holiday answered with the previous session's file: saving it would count the
                # holiday as a trading day and repeat that session in every average.
                print(f"{kind} {iso}: NSE sent the file for {day.isoformat()}, so {iso} was not a trading day")
                if d < today - timedelta(days=3):
                    missing[kind].add(iso)
                continue
            if kind == "eq":
                if rows:
                    jsave(path, {"u": universe, "rows": rows})
            elif kind == "fo":
                rows["_u"] = universe
                jsave(path, rows)
            elif rows:
                jsave(path, rows)
            fetched[kind] += 1

    who = deal_classifier(cfg)
    keep = deal_keeper(uset, who)
    deals = [x for x in jload(DATA / "deals.json", []) if keep(x["s"], x["cl"])]
    seen = {deal_key(x) for x in deals}

    def add(rows):
        n = 0
        for x in rows:
            k = deal_key(x)
            if k not in seen:
                seen.add(k)
                deals.append(x)
                n += 1
        return n

    for kind in ("bulk", "block"):
        try:
            t = src.get(URLS[kind])
        except RuntimeError as e:
            print(f"{kind} deals unavailable: {e}")
            t = None
        add(parse_deals(t, kind.upper(), keep) if t else [])
    fetch_deal_history(src, meta, today, keep, add, {p.stem for p in (DATA / "eq").glob("*.json")})
    cut = (today - timedelta(days=DEALS_KEEP)).isoformat()
    deals = sorted((x for x in deals if x["d"] >= cut), key=lambda x: (x["d"], x["s"], x["k"], x["bs"], x["cl"]))
    jsave(DATA / "deals.json", deals)
    fetch_deal_prices(src, deals, who, uset, today)

    flows = jload(DATA / "fiidii.json", {})
    try:
        t = src.get(URLS["fiidii"])
        if t:
            d, row = parse_fiidii(t)
            if d and row:
                flows[d.isoformat()] = row
    except Exception as e:  # NSE's API often refuses cloud servers; the app works without it
        print(f"FII/DII figures unavailable today: {e}")
    jsave(DATA / "fiidii.json", dict(sorted(flows.items())[-260:]))

    for kind, keep in KEEP_DAYS.items():
        cut = (today - timedelta(days=keep)).isoformat()
        for p in (DATA / kind).glob("*.json"):
            if p.stem < cut:
                p.unlink()
    oldest = (today - timedelta(days=KEEP_DAYS["idx"])).isoformat()
    meta["missing"] = {k: sorted(x for x in v if x >= oldest) for k, v in missing.items()}
    meta["last_update"] = now.isoformat(timespec="seconds")
    jsave(DATA / "meta.json", meta)
    print(f"New day files: {fetched}")
    build(make_picks=True)


# ----------------------------------------------------------------------------- analytics
def gap_days(eq, days):
    """Stored days that follow a session missing from the store.

    After a real session, a stock's previous close matches the last stored close unless it had a
    split or bonus. When most stocks disagree, a whole session is missing in between (not yet
    downloaded, or never published), and the difference is that day's price move, not an adjustment."""
    out = set()
    for prev, d in zip(days, days[1:]):
        n = off = 0
        for sym, r in eq[d].items():
            before = eq[prev].get(sym)
            if before and before[4] and r[0]:
                n += 1
                off += abs(r[0] / before[4] - 1) > 0.0005
        if n >= 20 and off > n / 2:
            out.add(d)
    return out


def adjusted_rows(series, gaps=()):
    """Turn [(date, raw fields)] into dicts, back-adjusting prices and quantities for splits/bonuses.

    NSE's PREV_CLOSE on an ex-date is already adjusted, so a jump between it and the previous
    day's close reveals the adjustment factor. Days in `gaps` follow a missing session, where that
    jump is an ordinary price move, so no adjustment is read from them."""
    rows = [dict(zip(EQ_KEYS, raw), d=d) for d, raw in series]
    factor = 1.0
    for i in range(len(rows) - 1, -1, -1):
        r = rows[i]
        if factor != 1.0:
            for k in ("pc", "o", "h", "l", "c"):
                if r[k] is not None:
                    r[k] *= factor
            for k in ("v", "dq"):
                if r[k] is not None:
                    r[k] /= factor
        if i > 0:
            prev_close, prev_close_today = series[i - 1][1][4], series[i][1][0]
            if (prev_close and prev_close_today and abs(prev_close_today / prev_close - 1) > 0.02
                    and series[i][0] not in gaps):
                factor *= prev_close_today / prev_close
    return rows


def buildup(chg, oic, expiry):
    if expiry:
        return "Expiry day"
    if chg is None or oic is None:
        return None
    if abs(oic) < 0.5 or chg == 0:
        return "Neutral"
    if chg > 0:
        return "Long buildup" if oic > 0 else "Short covering"
    return "Short buildup" if oic > 0 else "Long unwinding"


def oi_change(f):
    base = f["oi"] - f["doi"]
    return f["doi"] / base * 100 if base > 0 else None


SIGNALS = [
    "Delivery % above its 20-day average",
    "More accumulation than distribution days (last 10)",
    "Futures long buildup",
    "Close above the 20-day average price",
    "Close above the previous 10-day high (highest high)",
    "Delivery quantity at least 1.5x its 5-day average",
]


STOP_BUFFER = 0.0025   # stop sits 0.25% under the 5-session swing low
MIN_STOP_PCT = 1.0     # never plan a stop closer than 1% to the close


def stock_metrics(sym, rows, fo, deals, det_days, names, notes):
    n = len(rows)
    r = rows[-1]
    c, chg = r["c"], pct(r["c"], r["pc"])
    dp = [x["dp"] for x in rows]
    dq = [x["dq"] for x in rows]
    vol = [x["v"] for x in rows]
    cl = [x["c"] for x in rows]
    hi = [x["h"] for x in rows]
    lo = [x["l"] for x in rows]
    ats = [x["tl"] * 1e5 / x["nt"] if x["tl"] and x["nt"] else None for x in rows]

    dp_prior = avg(dp[-21:-1])
    dpd = dp[-1] - dp_prior if dp[-1] is not None and dp_prior is not None else None
    dq_prior = avg(dq[-6:-1])
    dqx = dq[-1] / dq_prior if dq[-1] is not None and dq_prior else None
    v_prior = avg(vol[-21:-1])
    vx = vol[-1] / v_prior if vol[-1] is not None and v_prior else None
    ats_prior = avg(ats[-21:-1])
    atsx = ats[-1] / ats_prior if ats[-1] is not None and ats_prior else None
    sma20 = avg(cl[-20:]) if n >= 20 else None
    prev10 = [x for x in hi[-11:-1] if x is not None]
    hi10 = max(prev10) if n >= 11 and prev10 else None  # highest high of the previous 10 sessions

    lows5 = [x for x in lo[-5:] if x is not None]
    lo5 = min(lows5) if lows5 else None  # swing low of the last 5 sessions, today included
    stop = stopp = None
    if lo5 is not None and c:
        stop = lo5 * (1 - STOP_BUFFER)
        stopp = (c - stop) / c * 100
        if stopp < MIN_STOP_PCT:
            stop, stopp = c * (1 - MIN_STOP_PCT / 100), MIN_STOP_PCT

    acc = dist = 0  # high-delivery up days vs high-delivery down days over the last 10 sessions
    for i in range(max(5, n - 10), n):
        base = avg(dp[max(0, i - 20):i])
        ch = pct(rows[i]["c"], rows[i]["pc"])
        if base is None or dp[i] is None or not ch or dp[i] <= base:
            continue
        if ch > 0:
            acc += 1
        else:
            dist += 1

    asof = rows[-1]["d"]
    f = fo.get(asof, {}).get(sym)
    oi = oic = bu = None
    if f:
        oi, oic = f["oi"], oi_change(f)
        bu = buildup(chg, oic, f.get("x"))

    recent_from = rows[max(0, n - 10)]["d"]
    mine = [x for x in deals if x["s"] == sym and x["d"] >= recent_from and x["p"]]
    ref = mine[-1] if mine else None

    sig = [
        dpd is not None and dpd > 0,
        acc > dist,
        bu == "Long buildup",
        sma20 is not None and c is not None and c > sma20,
        hi10 is not None and c is not None and c > hi10,
        dqx is not None and dqx >= 1.5,
    ]

    pos = {x["d"]: i for i, x in enumerate(rows)}
    hist = {k: [] for k in ("c", "chg", "v", "dq", "dp", "dp5", "oi", "oic", "bu")}
    for d in det_days:
        i = pos.get(d)
        if i is None:
            for k in hist:
                hist[k].append(None)
            continue
        x = rows[i]
        ch = pct(x["c"], x["pc"])
        hist["c"].append(rnd(x["c"]))
        hist["chg"].append(rnd(ch))
        hist["v"].append(whole(x["v"]))
        hist["dq"].append(whole(x["dq"]))
        hist["dp"].append(rnd(x["dp"]))
        hist["dp5"].append(rnd(avg(dp[max(0, i - 4):i + 1])))
        ff = fo.get(d, {}).get(sym)
        o = oi_change(ff) if ff else None
        hist["oi"].append(whole(ff["oi"]) if ff else None)
        hist["oic"].append(rnd(o))
        hist["bu"].append(buildup(ch, o, ff.get("x")) if ff else None)

    nm = names.get(sym, {})
    return {
        "s": sym, "n": nm.get("n", sym), "ind": nm.get("ind", ""),
        "c": rnd(c), "chg": rnd(chg), "v": whole(vol[-1]), "to": rnd(r["tl"] / 100 if r["tl"] else None),
        "nt": whole(r["nt"]), "dq": whole(dq[-1]), "dp": rnd(dp[-1]),
        "dp5": rnd(avg(dp[-5:])), "dp10": rnd(avg(dp[-10:])), "dp20": rnd(avg(dp[-20:])),
        "dpp": rnd(dp_prior), "dpd": rnd(dpd), "dq5": whole(avg(dq[-5:])),
        "dqp": whole(dq_prior), "dqx": rnd(dqx),  # dqx is today's delivered qty ÷ dqp (previous 5 sessions)
        "v20": whole(v_prior), "vx": rnd(vx), "ats": whole(ats[-1]), "atsx": rnd(atsx),
        "sma20": rnd(sma20), "hi10": rnd(hi10), "acc": acc, "dist": dist,
        "oi": whole(oi), "oic": rnd(oic), "bu": bu,
        "deal": {"d": ref["d"], "k": ref["k"], "p": ref["p"], "held": bool(c is not None and c >= ref["p"])} if ref else None,
        "sig": [1 if s else 0 for s in sig], "score": sum(sig),
        # MTF entry ingredients: breakout on above-average delivery, futures long buildup, stop distance
        "lo5": rnd(lo5), "stop": rnd(stop), "stopp": rnd(stopp),
        "t1": 1 if sig[4] and sig[0] else 0, "t2": 1 if sig[2] else 0,
        "note": notes.get(sym),
        "h": hist,
    }


def market_summary(idx, flows, stocks, asof):
    days = sorted(d for d in idx if d <= asof)
    closes = [idx[d]["nifty"] for d in days if idx[d].get("nifty")]
    last = idx.get(asof) or (idx[days[-1]] if days else {})
    nifty, vix = last.get("nifty"), last.get("vix")
    dma50 = avg(closes[-50:]) if len(closes) >= 50 else None
    dma200 = avg(closes[-200:]) if len(closes) >= 200 else None
    fdays = sorted(d for d in flows if d <= asof)[-5:]
    fii5 = sum(flows[d].get("fii", 0) for d in fdays) if len(fdays) >= 3 else None
    dii5 = sum(flows[d].get("dii", 0) for d in fdays) if len(fdays) >= 3 else None

    reasons, red = [], False
    if fii5 is not None and fii5 < -10000:
        red = True
        reasons.append(f"FIIs sold ₹{abs(fii5):,.0f} cr over the last {len(fdays)} sessions")
    if vix is not None and vix > 18:
        red = True
        reasons.append(f"India VIX is {vix:.1f}, above 18")
    if dma50 is not None and nifty is not None and nifty < dma50:
        red = True
        reasons.append("Nifty is below its 50-day average")
    if red:
        regime = "red"
    else:
        green = (fii5 is not None and fii5 > 0 and dma50 is not None and nifty is not None
                 and nifty > dma50 and (dma200 is None or nifty > dma200))
        regime = "green" if green else "amber"
        if green:
            reasons.append("FIIs are net buyers and Nifty is above its 50- and 200-day averages")
        else:
            if fii5 is None:
                reasons.append("FII figures are not available yet")
            elif fii5 <= 0:
                reasons.append(f"FIIs are still net sellers (₹{abs(fii5):,.0f} cr over 5 sessions)")
            if dma50 is None:
                reasons.append("Not enough history yet for the 50-day average")
            if dma200 is not None and nifty is not None and nifty < dma200:
                reasons.append("Nifty is below its 200-day average")

    up = [s for s in stocks if (s["chg"] or 0) > 0]
    down = [s for s in stocks if (s["chg"] or 0) < 0]
    return {
        "nifty": rnd(nifty), "nifty_chg": rnd(last.get("nifty_chg")), "vix": rnd(vix),
        "vix_chg": rnd(last.get("vix_chg")), "dma50": rnd(dma50), "dma200": rnd(dma200),
        "fii": rnd(flows.get(asof, {}).get("fii")), "dii": rnd(flows.get(asof, {}).get("dii")),
        "regime": regime, "reasons": reasons,
        "adv": len(up), "dec": len(down),
        "dp": rnd(avg([s["dp"] for s in stocks])), "dpp": rnd(avg([s["dpp"] for s in stocks])),
        "score4": sum(1 for s in stocks if s["score"] >= 4),
        "long": sum(1 for s in stocks if s["bu"] == "Long buildup"),
        "short": sum(1 for s in stocks if s["bu"] == "Short buildup"),
    }


def fii_net(row):
    """FII net contracts (long minus short) from a stored participant row."""
    fl, fs, cl, cs, pl, ps = row[:6]
    return {"fut": fl - fs, "calls": cl - cs, "puts": pl - ps, "fl": fl, "fs": fs,
            "long": rnd(fl / (fl + fs) * 100, 1) if fl + fs else None}


def kfmt(x):
    """Contracts in thousands for the summary sentence: 16,778 -> 16.8k, 1,04,657 -> 105k."""
    a = abs(x) / 1000
    return f"{a:.0f}k" if a >= 100 else f"{a:.1f}k"


def crore(x):
    """Rupee crores with Indian digit grouping: 72840 -> 72,840; 123456 -> 1,23,456."""
    s = str(int(round(abs(x))))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = ",".join(re.findall(r"\d{1,2}", head[::-1]))[::-1] if len(head) > 2 else head
        s = head + "," + tail
    return s


def fii_activity(days, flows, part, fo, asof):
    """FII activity by session: net cash bought or sold, and how their index futures, calls and puts changed.

    Changes compare each session's participant-wise open interest with the previous session's, so a day
    without the previous day's file has no change. On Nifty's weekly expiry the day's option open interest
    loses the expiring series, which makes that day's call and put changes look larger than the trades were."""
    sess = [d for d in days if d <= asof]
    rows = []
    for i, d in enumerate(sess):
        cur = part.get(d, {}).get("FII")
        prev = part.get(sess[i - 1], {}).get("FII") if i else None
        cash = flows.get(d, {}).get("fii")
        if cur is None and cash is None:
            continue
        row = {"d": d, "cash": rnd(cash, 0), "fut": None, "calls": None, "puts": None,
               "dl": None, "ds": None, "x": int(bool(fo.get(d, {}).get("_nx")))}
        if cur and prev:
            a, b = fii_net(cur), fii_net(prev)
            row.update({"fut": a["fut"] - b["fut"], "calls": a["calls"] - b["calls"], "puts": a["puts"] - b["puts"],
                        "dl": a["fl"] - b["fl"], "ds": a["fs"] - b["fs"]})
        rows.append(row)
    pos_day = next((d for d in reversed(sess) if part.get(d, {}).get("FII")), None)
    pos = None
    if pos_day:
        n = fii_net(part[pos_day]["FII"])
        pos = {"d": pos_day, "fut": n["fut"], "long": n["long"], "calls": n["calls"], "puts": n["puts"]}
    streak = 0
    if sess and flows.get(sess[-1], {}).get("fii"):
        sign = flows[sess[-1]]["fii"] > 0
        for d in reversed(sess):
            v = flows.get(d, {}).get("fii")
            if v is None or (v > 0) != sign or v == 0:
                break
            streak += 1
    shown = rows[-FII_DAYS:]
    view = fii_view(shown[-1], streak, pos) if shown and shown[-1]["d"] == asof else None
    for r in shown:
        r.pop("dl"), r.pop("ds")
    return {"days": shown, "pos": pos, "view": view}


def fii_view(r, streak, pos):
    """One-line verdict on the latest session: cash, index futures and index options, then positioning."""
    legs, said = [], []
    if r["cash"] is not None:
        act = "bought" if r["cash"] > 0 else "sold"
        run = f" ({streak}{'th' if 10 <= streak % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(streak % 10, 'th')} straight day)" if streak >= 2 else ""
        said.append(f"{act} ₹{crore(r['cash'])} cr{run}")
        legs.append(1 if r["cash"] > 0 else -1 if r["cash"] < 0 else 0)
    if r["fut"] is not None:
        dl, ds = r["dl"], r["ds"]
        if r["fut"] > 0:
            said.append(f"covered {kfmt(ds)} futures shorts" if -ds >= dl else f"added {kfmt(dl)} futures longs")
        elif r["fut"] < 0:
            said.append(f"added {kfmt(ds)} futures shorts" if ds >= -dl else f"cut {kfmt(dl)} futures longs")
        else:
            said.append("left index futures unchanged")
        legs.append((r["fut"] > 0) - (r["fut"] < 0))
    opt = None
    if r["calls"] is not None and not r["x"]:
        opt = r["calls"] - r["puts"]  # more net calls, or fewer net puts, is the bullish side
        legs.append((opt > 0) - (opt < 0))
    if not legs:
        return None
    # All legs agree (at least two of them): a full verdict; otherwise the majority sets the lean.
    score, n = sum(legs), len(legs)
    verdict = ("bullish" if n >= 2 and score == n else "bearish" if n >= 2 and score == -n else
               "lean-bullish" if score > 0 else "lean-bearish" if score < 0 else "neutral")
    text = "FIIs " + (", ".join(said[:-1]) + " and " + said[-1] if len(said) > 1 else said[0]) if said else ""
    if opt is not None:
        lean = "bullish" if opt > 0 else "bearish" if opt < 0 else "neutral"
        opt_text = f"options lean {lean}" + (f" by {kfmt(opt)} contracts" if opt else "")
        text = f"{text}; {opt_text}" if text else opt_text[0].upper() + opt_text[1:]
    elif r["x"] and r["calls"] is not None:
        text += "; options skipped (weekly expiry)"
    text += "."
    if pos and pos["long"] is not None:
        lg = pos["long"]
        if lg < 20:
            # FIIs hold heavy index shorts most of the time (largely hedges); in 2024–26 a reading this low followed by
            # Nifty reclaiming its 20-day average did not lead to above-normal gains, so the text stays descriptive.
            text += f" Futures are {100 - lg:.0f}% short, which is common for FIIs and not a rally signal by itself."
        elif lg > 80:
            text += f" Futures are {lg:.0f}% long, unusually long for FIIs."
        elif lg < 40:
            text += f" Futures lean short ({100 - lg:.0f}% short)."
        elif lg > 60:
            text += f" Futures lean long ({lg:.0f}% long)."
        else:
            text += f" Futures are balanced ({lg:.0f}% long)."
    return {"verdict": verdict, "text": text}


# ----------------------------------------------------------------------------- three-month swing pick
# Nifty 100 stocks aiming for +5% inside three months. The rule looks for a stock already in an uptrend
# that funds are taking delivery of, and avoids one that has just run. A stock is named on the night it
# meets the criteria, whenever that is: two picks can come on consecutive nights or on the same night,
# and some weeks bring none. It reads only prices and delivery, so it can be replayed over the stored history.
PICK_HISTORY = 63          # sessions of history a stock needs before it can be ranked (about three months)
PICK_COVERAGE = 0.8        # share of the universe that must be rankable before a pick is made
PICK_MAX_EXT = 8.0         # gate: not more than this % above the 20-day average, or up this much in 5 sessions
PICK_PARTS = (             # reading, weight in the 0-100 score, label
    ("r63", 30, "3-month return"),
    ("r21", 15, "1-month return"),
    ("dl", 25, "Delivery % last 10 sessions vs the 50 before"),
    ("net", 15, "Accumulation minus distribution days (last 20)"),
    ("near", 15, "Distance from the 3-month high"),
)


def pick_features(rows, i):
    """Trend, momentum and delivery readings for one stock at session i, or None without enough history."""
    if i is None or i < PICK_HISTORY:
        return None
    win = rows[i - PICK_HISTORY:i + 1]  # 64 sessions, the pick day last
    cl = [x["c"] for x in win]
    if any(v is None or v <= 0 for v in cl):
        return None
    dp = [x["dp"] for x in win]
    c = cl[-1]
    sma20, sma50, sma50_then = avg(cl[-20:]), avg(cl[-50:]), avg(cl[-60:-10])
    dp10, dp_base = avg(dp[-10:]), avg(dp[-60:-10])
    acc = dist = 0  # up days and down days on above-average delivery, last 20 sessions
    for j in range(len(win) - 20, len(win)):
        base = avg(dp[j - 20:j])
        ch = pct(win[j]["c"], win[j]["pc"])
        if base is None or dp[j] is None or not ch or dp[j] <= base:
            continue
        if ch > 0:
            acc += 1
        else:
            dist += 1
    hi63 = max([x["h"] for x in win if x["h"] is not None] + [c])
    f = {
        "c": c, "r63": pct(c, cl[0]), "r21": pct(c, cl[-22]), "r5": pct(c, cl[-6]),
        "dl": (dp10 / dp_base - 1) * 100 if dp10 and dp_base else None,
        "dp10": dp10, "dpb": dp_base, "acc": acc, "dist": dist, "net": acc - dist,
        "near": pct(c, hi63), "s50": sma50, "up": 1 if sma50 > sma50_then else 0, "ext": pct(c, sma20),
    }
    # The gates: above a rising 50-day average, and not stretched.
    f["ok"] = 1 if (c > sma50 and f["up"] and f["ext"] <= PICK_MAX_EXT and f["r5"] <= PICK_MAX_EXT) else 0
    return f


def pick_scores(feats):
    """Add a 0-100 score to each stock's readings: its percentile among the ranked stocks on each
    reading, weighted. Returns the symbols, best first."""
    syms = sorted(feats)
    n = len(syms)
    for s in syms:
        feats[s]["p"] = []
    for key, _, _ in PICK_PARTS:
        vals = {s: (feats[s][key] if feats[s][key] is not None else -math.inf) for s in syms}
        ranked = sorted(vals.values())
        for s in syms:
            below = bisect_left(ranked, vals[s])
            ties = bisect_right(ranked, vals[s]) - below - 1
            feats[s]["p"].append((below + ties / 2) / (n - 1) * 100 if n > 1 else 50.0)
    for s in syms:
        feats[s]["sc"] = sum(w * q for (_, w, _), q in zip(PICK_PARTS, feats[s]["p"])) / 100
    return sorted(syms, key=lambda s: (-feats[s]["sc"], s))


def pick_candidates(adj, pos, symbols, day):
    """Readings and scores for every rankable stock on `day`: ({symbol: readings}, symbols best first)."""
    feats = {}
    for s in symbols:
        f = pick_features(adj[s], pos[s].get(day)) if s in adj else None
        if f:
            feats[s] = f
    return feats, pick_scores(feats) if feats else []


def pick_matches(feats, order, day, recent, notes, min_score):
    """Every stock that meets the pick criteria on `day`, best score first: it passes the gates, scores
    `min_score` or more, was not picked within the window, and has no negative institutional note dated
    on or before `day`. The score is compared as the app shows it, to one decimal."""
    out = []
    for s in order:  # best score first
        if rnd(feats[s]["sc"], 1) < min_score:
            break
        note = notes.get(s)
        barred = note and note["bias"] == -1 and (not note["as_of"] or note["as_of"] <= day)
        if feats[s]["ok"] and s not in recent and not barred:
            out.append(s)
    return out


def pick_why(f):
    """The pick's readings as stored and shown: value and percentile for each scored part."""
    return {"sc": rnd(f["sc"], 1), "v": [rnd(f[k], 2) for k, _, _ in PICK_PARTS], "p": [whole(q) for q in f["p"]],
            "acc": f["acc"], "dist": f["dist"], "dp10": rnd(f["dp10"], 1), "dpb": rnd(f["dpb"], 1),
            "s50": rnd(f["s50"]), "ext": rnd(f["ext"], 1), "r5": rnd(f["r5"], 1)}


def plus_days(iso, n):
    return (date.fromisoformat(iso) + timedelta(days=n)).isoformat()


def pick_outcome(rows, i, rules, asof, nifty_on):
    """How a pick made at session i did. Bought at the next session's open; sold at the target the
    first time the day's high reaches it; out at the close on the first close at or below the stop;
    otherwise held to the last session inside the window."""
    out = {"st": "new", "c": rnd(rows[i]["c"]), "ed": None, "e": None, "t": None, "sl": None, "dl": None,
           "last": rnd(rows[i]["c"]), "ld": rows[i]["d"], "ret": None, "hold": None, "peak": None, "low": None,
           "hd": None, "xd": None, "days": None, "nif": None, "vs": None}
    if i + 1 >= len(rows):
        return out  # the entry session has not traded yet
    first = rows[i + 1]
    entry = first["o"] or first["c"]
    if not entry:
        return out
    ed, dl = first["d"], plus_days(first["d"], rules["window_days"])
    target, stop = entry * (1 + rules["target_pct"] / 100), entry * (1 - rules["stop_pct"] / 100)
    peak = low = 0.0
    hit = stopped = None
    last, ld = entry, ed
    for x in rows[i + 1:]:
        if x["d"] > dl or x["c"] is None:
            break
        hi, lo = x["h"] or x["c"], x["l"] or x["c"]
        peak, low = max(peak, pct(hi, entry)), min(low, pct(lo, entry))
        last, ld = x["c"], x["d"]
        if hit is None:
            if hi >= target:
                hit = x["d"]
            elif x["c"] <= stop:
                stopped = x["d"]
                break
    held = pct(last, entry)
    if hit:
        st, ret, end = "target", rules["target_pct"], hit
    elif stopped:
        st, ret, end = "stopped", held, stopped
    elif asof >= dl:
        st, ret, end = "timeup", held, ld
    else:
        st, ret, end = "open", held, ld
    n0, n1 = nifty_on(rows[i]["d"]), nifty_on(end)
    nif = pct(n1, n0) if n0 and n1 else None
    out.update({"st": st, "ed": ed, "e": rnd(entry), "t": rnd(target), "sl": rnd(stop), "dl": dl,
                "last": rnd(last), "ld": ld, "ret": rnd(ret), "hold": rnd(held), "peak": rnd(peak), "low": rnd(low),
                "hd": hit, "xd": end if st in ("stopped", "timeup") else None,
                "days": (date.fromisoformat(end) - date.fromisoformat(ed)).days,
                "nif": rnd(nif), "vs": rnd(ret - nif) if nif is not None else None})
    return out


CLOSED = ("target", "stopped", "timeup")


def pick_stats(items, base):
    """Summary of a set of picks, with `base`: every ranked stock bought on the same dates under the same exits."""
    done = [x for x in items if x["st"] in CLOSED]
    live = [x for x in items if x["st"] == "open"]
    hits = [x for x in done if x["st"] == "target"]
    bdone = [x for x in base if x["st"] in CLOSED]
    return {
        "n": len(items), "closed": len(done), "target": len(hits),
        "stopped": sum(1 for x in done if x["st"] == "stopped"), "timeup": sum(1 for x in done if x["st"] == "timeup"),
        "open": len(live), "new": sum(1 for x in items if x["st"] == "new"),
        "hit": rnd(len(hits) / len(done) * 100, 1) if done else None,
        "avg": rnd(avg([x["ret"] for x in done])), "vs": rnd(avg([x["vs"] for x in done])),
        "days": rnd(avg([x["days"] for x in hits]), 0), "open_avg": rnd(avg([x["ret"] for x in live])),
        "base_n": len(bdone), "base_hit": rnd(sum(1 for x in bdone if x["st"] == "target") / len(bdone) * 100, 1) if bdone else None,
        "base_avg": rnd(avg([x["ret"] for x in bdone])),
    }


def build_picks(adj, days, idx, meta, cfg, names, asof, make_picks=True):
    """Name every stock that meets the pick criteria tonight, replay the rule over the stored history,
    and score both.

    Returns the app's "picks" block and each ranked stock's readings for tonight. Live picks are kept
    in data/picks.json with their latest result, so they outlast the day files they were scored from."""
    rules = cfg["pick"]
    n100 = meta.get("nifty100") or []
    pool = sorted(set(n100) & set(adj))
    pos = {s: {x["d"]: i for i, x in enumerate(rows)} for s, rows in adj.items()}
    idays = sorted(d for d in idx if idx[d].get("nifty"))

    def nifty_on(d):  # Nifty close on d, or on the last session before it
        k = bisect_right(idays, d)
        return idx[idays[k - 1]]["nifty"] if k else None

    def enough(feats):
        return len(n100) >= 90 and len(feats) >= PICK_COVERAGE * len(n100)

    def item(d, s, why, res, src, r):
        return {"d": d, "s": s, "n": names.get(s, {}).get("n", s), "src": src, "why": why,
                "rules": {k: r[k] for k in ("target_pct", "stop_pct", "window_days")}, **res}

    doc = jload(DATA / "picks.json", {})
    live = [p for p in doc.get("picks", []) if p.get("d") and p.get("s")]
    feats, order = pick_candidates(adj, pos, pool, asof)
    ready = enough(feats)

    def recent():  # stocks picked inside the window; they are not named again until it has passed
        cut = plus_days(asof, -rules["window_days"])
        return {p["s"] for p in live if p["d"] >= cut}

    # Tonight's picks: every stock that meets the criteria, however recently the last pick was made.
    # A second run on the same night adds nothing, because tonight's picks are already in the window.
    note = None
    if not ready:
        note = ("The Nifty 100 list or its three months of history isn't complete yet, so no pick is made. "
                "It fills in over the next nightly runs.")
    elif make_picks:
        for s in pick_matches(feats, order, asof, recent(), cfg["notes"], rules["min_score"]):
            live.append({"d": asof, "s": s, "why": pick_why(feats[s]), "rules": dict(rules)})
    # How close the next pick is: the best score among the stocks that pass the checks and can still be picked.
    waiting = pick_matches(feats, order, asof, recent(), cfg["notes"], 0) if ready else []

    out, base = [], {"live": [], "bt": []}

    def everyone(day, r, group):  # the comparison: every ranked stock bought on the same day, same exits
        for s in pool:
            i = pos[s].get(day)
            if i is not None and i >= PICK_HISTORY:
                base[group].append(pick_outcome(adj[s], i, r, asof, nifty_on))

    for p in live:
        r = {**rules, **(p.get("rules") or {})}
        i = pos.get(p["s"], {}).get(p["d"])
        if i is not None:
            p["res"] = pick_outcome(adj[p["s"]], i, r, asof, nifty_on)
            everyone(p["d"], r, "live")
        if p.get("res"):  # older than the stored history: keep the last result worked out
            out.append(item(p["d"], p["s"], p.get("why"), p["res"], "live", r))
    jsave(DATA / "picks.json", {"picks": sorted(live, key=lambda p: p["d"])})

    # Replay: the same rule on every stored night before the first live pick.
    anchor = min((p["d"] for p in live), default=asof)
    past = []
    for d in days:
        if d >= anchor:
            break
        f, o = pick_candidates(adj, pos, pool, d)
        if not enough(f):
            continue
        cut = plus_days(d, -rules["window_days"])
        for s in pick_matches(f, o, d, {q["s"] for q in past if q["d"] >= cut}, cfg["notes"], rules["min_score"]):
            past.append({"d": d, "s": s})
            out.append(item(d, s, pick_why(f[s]), pick_outcome(adj[s], pos[s][d], rules, asof, nifty_on), "bt", rules))
            everyone(d, rules, "bt")

    out.sort(key=lambda x: (x["d"], x["src"] == "live"), reverse=True)
    block = {
        "rules": rules, "ready": ready, "note": note,
        "next": {"s": waiting[0], "sc": rnd(feats[waiting[0]]["sc"], 1)} if waiting else None,
        "parts": [[k, w, label] for k, w, label in PICK_PARTS],
        "max_ext": PICK_MAX_EXT, "ranked": len(feats), "passing": sum(1 for s in feats if feats[s]["ok"]),
        "top": [s for s in order if feats[s]["ok"]][:5],
        "list": out,
        "stats": {g: pick_stats([x for x in out if x["src"] == g], base[g]) for g in ("live", "bt")},
        "from": days[0] if days else None,
    }
    tonight = {s: {**pick_why(feats[s]), "ok": feats[s]["ok"], "up": feats[s]["up"], "rank": order.index(s) + 1} for s in feats}
    return block, tonight


# ----------------------------------------------------------------------------- research screen
# A fund manager's routine, written as fixed rules. 1) Quality first: only profitable, well-financed,
# growing businesses whose profit shows up as cash. 2) Fair value from four independent methods; the
# estimate is the second-lowest, so all but one must say the stock is worth at least that much.
# 3) Buy only at a margin of safety below it, larger for smaller companies. 4) Never buy a falling
# stock, or one about to report results. 5) Small equal positions, spread across sectors. 6) Sell at
# the target, at the stop, when the business stops passing the checks, when fair value is cut down to
# the price, or when time is up.
CAPS = {"L": "large", "M": "mid", "S": "small"}
RESEARCH_MIN = {                 # entry checks
    "roe": 15.0, "roe_fin": 13.0,          # return on equity, %
    "de": 1.0, "de_small": 0.6,            # debt to equity (non-financials)
    "icov": 3.0,                           # operating profit covers interest this many times
    "growth": 8.0,                         # long-run sales growth, % a year
    "pio": 5,                              # Piotroski F-score, 0-9 (non-financials)
    "sloan": 25.0,                         # accruals as % of assets (Sloan ratio): above this, profit is running ahead of cash
    "turnover_cr": 5.0,                    # median daily turnover, ₹ crore
    "lenses": 3,                           # fair-value methods that must be available
    "analysts": 5,                         # analysts needed before their target counts
    "results_gap": 3,                      # no new pick when results are due within this many days
}
RESEARCH_HOLD = {"roe": 10.0, "de": 1.5, "pio": 3}   # a holding that breaks any of these is sold
FV_CUT = 10.0                    # ...and so is one whose fair value has been cut this much, down to the price or below
REPICK_DAYS = 90                 # a stock sold at a loss or on failed checks is not picked again for this long
LAPSE_DAYS = 14                  # nor is one whose pick lapsed (it opened above its buy price), for this long
LONG_TERM = {"roe": 18.0, "growth": 12.0, "de": 0.5, "pio": 6}  # compounders get the 1-2 year horizon
PE_CAP, LENS_CAP = 35.0, 2.0     # no method may use a P/E above 35 or put fair value above twice the price
LONG_GROWTH = 12.0               # a 1-2 year target is fair value one year on, grown at this rate at most
RESEARCH_PARTS = (               # reading, weight in the 0-100 score, label
    ("up", 35, "Discount to fair value"),
    ("roe", 12, "Return on equity"),
    ("pio", 10, "Financial strength (Piotroski)"),
    ("cash", 8, "Cash conversion (return on assets for lenders)"),
    ("g", 10, "Long-run growth"),
    ("eps_g", 10, "Earnings growth, last 12 months"),
    ("p6m", 8, "6-month return"),
    ("dl", 7, "Delivery % last 10 sessions vs the 50 before"),
)


def fund_rows(doc):
    """The stored screener snapshot as {symbol: readings}, using each reading's latest-period value and
    falling back to the last full year where the latest is missing."""
    cols = doc.get("cols") or []
    out = {}
    for sym, vals in (doc.get("rows") or {}).items():
        r = dict(zip(cols, vals))

        def first(*keys):
            for k in keys:
                v = r.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                    return float(v)
            return None

        out[sym] = {
            "px": first("close"), "cur": r.get("fundamental_currency_code") or r.get("currency"),
            "mcap": first("market_cap_basic"), "sector": r.get("sector") or "", "industry": r.get("industry") or "",
            "eps": first("earnings_per_share_diluted_ttm", "earnings_per_share_basic_ttm"),
            "bvps": first("book_value_per_share_fq", "book_value_per_share_fy"),
            "roe": first("return_on_equity", "return_on_equity_fy"),
            "roa": first("return_on_assets", "return_on_assets_fy"),
            "de": first("debt_to_equity", "debt_to_equity_fy"),
            "icov": first("interst_cover_ttm", "interst_cover_fy"),
            "rev_g": first("total_revenue_yoy_growth_ttm", "total_revenue_yoy_growth_fy"),
            "rev_c5": first("total_revenue_cagr_5y"),
            "eps_g": first("earnings_per_share_diluted_yoy_growth_ttm", "earnings_per_share_diluted_yoy_growth_fy",
                           "net_income_yoy_growth_ttm"),
            "eps_c5": first("earnings_per_share_basic_cagr_5y", "net_income_cagr_5y"),
            "sgr": first("sustainable_growth_rate_ttm", "sustainable_growth_rate_fy"),
            "ni": first("net_income_ttm", "net_income_fy"),
            "fcf": first("free_cash_flow_ttm", "free_cash_flow_fy"),
            "cfo": first("cash_f_operating_activities_ttm", "cash_f_operating_activities_fy"),
            "dy": first("dividends_yield_current"),
            "pio": first("piotroski_f_score_ttm", "piotroski_f_score_fy"),
            "eps_f": first("earnings_per_share_forecast_next_fy"),
            "tgt": first("price_target_median", "price_target_average"),
            "tgt_n": first("recommendation_total"),
            "sma200": first("SMA200"), "p6m": first("Perf.6M"),
            "sloan": first("sloan_ratio_ttm", "sloan_ratio_fy"),
            "next": epoch_day(first("earnings_release_next_date")),
        }
    return out


def epoch_day(t):
    """A Unix time as an Indian calendar date, or None."""
    try:
        return datetime.fromtimestamp(t, IST).date().isoformat() if t and t > 0 else None
    except (OverflowError, OSError, ValueError):
        return None


def dcf_value(eps, roe, g1, r, g2):
    """Value per share of the cash a shareholder can take out: five years growing at g1, five years
    fading to g2, then g2 for ever, discounted at r (all in %). Each year's payout is what is left
    after reinvesting g/ROE of the earnings, which is what that growth costs. The long-run return on
    equity is held to 18% at most, because competition erodes exceptional returns."""
    roe, g1, r, g2 = roe / 100, g1 / 100, r / 100, g2 / 100
    value, e = 0.0, eps
    for t in range(1, 11):
        g = g1 if t <= 5 else g1 + (g2 - g1) * (t - 5) / 5
        e *= 1 + g
        value += e * max(0.0, 1 - g / roe) / (1 + r) ** t
    last = e * (1 + g2) * max(0.0, 1 - g2 / min(roe, 0.18)) / (r - g2)
    return value + last / (1 + r) ** 10


def research_growth(f, cap, fin=False):
    """The growth rate the valuation may assume, % a year: the lower of five-year sales and earnings
    growth, pulled half-way down to the last twelve months' sales growth when that is slower,
    never negative and never above the cap. Without five-year figures the last year stands in, capped at 12%.
    A lender's growth is also held to what its retained profit can fund (return on equity x share retained),
    because lending more needs more capital."""
    long_run = [x for x in (f["rev_c5"], f["eps_c5"]) if x is not None]
    if long_run:
        g = min(long_run)
        if f["rev_g"] is not None and f["rev_g"] < g:
            g = (g + f["rev_g"]) / 2
    else:
        recent = [x for x in (f["rev_g"], f["eps_g"]) if x is not None]
        if not recent:
            return None
        g, cap = min(recent), min(cap, 12.0)
    if fin and f["sgr"] is not None:
        g = min(g, f["sgr"])
    return max(0.0, min(g, cap))


def normal_eps(f, g):
    """Earnings per share a valuation may rely on: the last twelve months', but no more than last
    year's grown at the long-run rate, and no more than analysts expect for next year.

    Refiners, metals and other cyclicals look cheapest, with their best return on equity, at the top of
    their cycle. Capping a boom year this way is the through-the-cycle adjustment a fund manager makes."""
    eps = f["eps"]
    if g is not None and f["eps_g"] is not None and f["eps_g"] > -90:
        eps = min(eps, f["eps"] / (1 + f["eps_g"] / 100) * (1 + g / 100))
    if f["eps_f"] is not None and f["eps_f"] > 0 and (f["tgt_n"] or 0) >= RESEARCH_MIN["analysts"]:
        eps = min(eps, f["eps_f"])
    return eps


def research_assess(sym, f, c, cap, fin, peers_pe, R):
    """Run one stock through the valuation: growth, normalised earnings, the four fair-value methods,
    the blend, and the buy-below price. Returns None when the basics (price, earnings, return on
    equity) are missing."""
    if not c or f["eps"] is None or f["eps"] <= 0 or f["roe"] is None:
        return None
    r, mos = R["coe_" + CAPS[cap]], R["discount_" + CAPS[cap]]
    g = research_growth(f, R["growth_cap_lender"] if fin else R["growth_cap"], fin)
    eps = normal_eps(f, g)
    roe = f["roe"] * eps / f["eps"]  # return on equity on the same normalised earnings
    if eps <= 0 or roe <= R["terminal_growth"]:
        return None
    top = c * LENS_CAP
    lens = {"dcf": None, "lynch": None, "sector": None, "street": None}
    if g is not None:
        lens["dcf"] = dcf_value(eps, roe, g, r, R["terminal_growth"])
        lens["lynch"] = eps * max(8.0, min(g + (f["dy"] or 0.0), PE_CAP))  # Lynch: a fair P/E equals growth plus yield
    if peers_pe:
        lens["sector"] = eps * min(peers_pe, PE_CAP)
    if f["tgt"] and (f["tgt_n"] or 0) >= RESEARCH_MIN["analysts"]:
        lens["street"] = f["tgt"] / (1 + r / 100)  # a 12-month target, brought back to today
    have = sorted(min(v, top) for v in lens.values() if v is not None and v > 0)
    # Fair value is the second-lowest method: all but one of them must say the stock is worth at least
    # this much. Two of the methods lean on the same growth figure, so the middle would trust it twice.
    fv = have[1] if len(have) >= RESEARCH_MIN["lenses"] else None
    long_term = (fv is not None and g is not None and roe >= LONG_TERM["roe"] and g >= LONG_TERM["growth"]
                 and (fin or (f["de"] is not None and f["de"] <= LONG_TERM["de"]))
                 and (f["pio"] is None or f["pio"] >= LONG_TERM["pio"]))
    # A 1-2 year pick aims at fair value one year on; a 6-12 month pick at today's. Neither target may
    # sit more than `target_cap` above the price: a wider gap usually means the numbers miss something.
    target = None
    if fv:
        target = min(fv * (1 + min(g, LONG_GROWTH) / 100) if long_term else fv, c * (1 + R["target_cap"] / 100))
    return {
        "g": g, "r": r, "mos": mos, "lens": lens, "n_lens": len(have), "fv": fv, "eps": eps, "roe": roe,
        "up": pct(fv, c) if fv else None, "buy_below": fv * (1 - mos / 100) if fv else None,
        "hz": "L" if long_term else "M", "target": target, "tgt_pct": pct(target, c) if target else None,
        "pe": c / f["eps"], "pe_n": c / eps, "pb": c / f["bvps"] if f["bvps"] and f["bvps"] > 0 else None,
    }


def research_checks(f, a, cap, fin, turnover, c, sma200, slot, asof):
    """The entry checklist as [key, passed] pairs, quality first. `a` is research_assess's result."""
    m = RESEARCH_MIN
    growth = f["rev_c5"] if f["rev_c5"] is not None else f["rev_g"]
    if fin:
        cash = f["roa"] is not None and f["roa"] >= 1.0
    else:  # profit that turns into free cash, and is not mostly accruals
        cash = (((f["fcf"] is not None and f["fcf"] > 0) or (f["fcf"] is None and f["cfo"] is not None and f["cfo"] > 0))
                and (f["sloan"] is None or f["sloan"] <= m["sloan"]))
    q = [
        ["roe", a["roe"] >= (m["roe_fin"] if fin else m["roe"])],
        ["debt", True if fin else (f["de"] is not None and f["de"] <= (m["de_small"] if cap == "S" else m["de"])
                                   and (f["icov"] is None or f["icov"] >= m["icov"]))],
        ["growth", growth is not None and growth >= m["growth"] and (f["rev_g"] is None or f["rev_g"] >= 0)
                   and (f["eps_g"] is None or f["eps_g"] >= 0)],
        # The screen can't read a lender's bad loans, so it wants enough analysts watching instead.
        ["strength", (f["tgt_n"] or 0) >= m["analysts"] if fin else (f["pio"] is not None and f["pio"] >= m["pio"])],
        ["cash", cash],
        ["liquid", turnover is not None and turnover >= m["turnover_cr"] and c <= slot],
    ]
    due_in = (date.fromisoformat(f["next"]) - date.fromisoformat(asof)).days if f["next"] else None
    rest = [
        ["value", a["buy_below"] is not None and c <= a["buy_below"]],
        ["trend", sma200 is not None and c > sma200],
        ["street", a["lens"]["street"] is None or f["tgt"] >= c],
        # Results within a few days can move the price and the fair value; wait for them.
        ["results", not (due_in is not None and 0 <= due_in <= m["results_gap"])],
    ]
    return q, rest


def hold_broken(f, fin):
    """Why a holding no longer passes the looser checks kept after buying, or None."""
    h = RESEARCH_HOLD
    if f["eps"] is not None and f["eps"] <= 0:
        return "earnings turned negative"
    if f["roe"] is not None and f["roe"] < h["roe"]:
        return f"return on equity fell to {f['roe']:.0f}%"
    if not fin and f["de"] is not None and f["de"] > h["de"]:
        return f"debt rose to {f['de']:.1f} times equity"
    if f["pio"] is not None and f["pio"] <= h["pio"]:
        return f"financial strength score fell to {f['pio']:.0f} of 9"
    return None


def research_track(p, rows, asof):
    """Work out a research pick from the stock's split-adjusted history, afresh every night, so a day
    file that arrives late corrects it. Bought at the first open after the pick, but only if that open
    is still at or below the buy-below price; otherwise the pick lapses. Sold at the close on the first
    session that closes at or above the target, or at or below the stop, or once time is up."""
    if p.get("done") or p.get("bb") is None or p.get("tgt") is None:
        return
    i = next((k for k in range(len(rows) - 1, -1, -1) if rows[k]["d"] == p["d"]), None)
    if i is None or not rows[i]["c"] or i + 1 >= len(rows):
        return  # the session after the pick has not traded yet
    k = rows[i]["c"] / p["c0"]  # splits and bonuses since the pick: restate its prices in today's shares
    first = rows[i + 1]
    entry = first["o"] or first["c"]
    if not entry:
        return
    target, limit = p["tgt"] * k, p["bb"] * k
    p.update({"ed": first["d"], "e": rnd(entry), "k": round(k, 6), "tgt_px": rnd(target), "bb_px": rnd(limit),
              "stop_px": rnd(entry * (1 - p["stop_pct"] / 100)), "tgt_pct": rnd(pct(target, entry), 1)})
    if entry > limit:
        p.update({"st": "lapsed", "xd": first["d"], "done": True, "last": rnd(first["c"]), "ld": first["d"], "ret": None})
        return
    peak = low = 0.0
    state = "open"
    for x in rows[i + 1:]:
        if x["d"] > asof:
            break
        if x["c"] is None:
            continue
        ret = pct(x["c"], entry)
        peak, low = max(peak, pct(x["h"] or x["c"], entry)), min(low, pct(x["l"] or x["c"], entry))
        p.update({"last": rnd(x["c"]), "ld": x["d"], "ret": rnd(ret), "peak": rnd(peak), "low": rnd(low)})
        held = (date.fromisoformat(x["d"]) - date.fromisoformat(first["d"])).days
        if x["c"] >= target:
            state = "target"
        elif ret <= -p["stop_pct"]:
            state = "stopped"
        elif held >= p["days"]:
            state = "timeup"
        if state != "open":
            p.update({"xd": x["d"], "done": True})
            break
    p["st"] = state


def build_research(days, adj, idx, meta, cfg, names, asof, make_picks):
    """Screen the Nifty 500, keep the research log up to date, and name as a new pick every stock that
    clears every check (within any limits the settings turn on).

    Returns the app's "research" block and, per stock, what its own page shows."""
    R, skip = cfg["research"], cfg["research_skip"]
    doc = jload(DATA / "fund.json", {})
    fund = fund_rows(doc)
    n500 = meta.get("nifty500") or meta.get("nifty100") or []
    capmap = dict(meta.get("cap") or {})
    large = set(meta.get("nifty100", []))
    # Where the mid and small lists did not arrive, market value decides: the 150 largest outside the Nifty 100 are mid caps.
    loose = sorted((s for s in n500 if capmap.get(s) is None and s not in large),
                   key=lambda s: -(fund.get(s, {}).get("mcap") or 0))
    for k, s in enumerate(loose):
        capmap[s] = "M" if k < 150 else "S"
    for s in n500:
        if s in large:
            capmap[s] = "L"
    slot = R["pick_size"]  # rupees in each pick
    idays = sorted(d for d in idx if idx[d].get("n500") or idx[d].get("nifty"))

    def index_on(d, key):  # index close on d, or on the last session before it
        k = bisect_right(idays, d)
        while k and not idx[idays[k - 1]].get(key):
            k -= 1
        return idx[idays[k - 1]][key] if k else None

    # Each stock's readings, valuation and checks.
    base = {}
    for s in n500:
        f, rows = fund.get(s), adj.get(s)
        if not f or not rows or rows[-1]["d"] != asof or not rows[-1]["c"]:
            continue
        c = rows[-1]["c"]
        if f["cur"] not in (None, "INR") or not f["px"] or abs(f["px"] / c - 1) > 0.03:
            continue  # the screener's price disagrees with NSE's close: don't trust its other numbers either
        base[s] = (f, c, names.get(s, {}).get("ind", "") == "Financial Services")
    by_group = {}
    for s, (f, c, fin) in base.items():
        if f["eps"] and f["eps"] > 0 and 0 < c / f["eps"] <= 80:
            for group in (("i", f["industry"]), ("s", f["sector"]), ("a", "")):
                by_group.setdefault(group, []).append(c / f["eps"])

    def median(xs):
        xs = sorted(xs)
        m = len(xs) // 2
        return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2

    def peers_pe(f):  # median P/E of the closest group with at least eight profitable peers
        for group in (("i", f["industry"]), ("s", f["sector"]), ("a", "")):
            if group[1] is not None and len(by_group.get(group, [])) >= 8:
                return median(by_group[group])
        return None

    cards, funnel = {}, {"universe": len(n500), "data": len(base), "valued": 0, "quality": 0, "trend": 0, "buy": 0}
    for s, (f, c, fin) in base.items():
        cap = capmap.get(s) or "S"
        a = research_assess(s, f, c, cap, fin, peers_pe(f), R)
        if not a or a["fv"] is None:
            continue
        funnel["valued"] += 1
        rows = adj[s]
        turn = sorted(x["tl"] / 100 for x in rows[-20:] if x["tl"])
        turnover = turn[len(turn) // 2] if turn else None
        closes = [x["c"] for x in rows[-200:] if x["c"]]
        sma200 = avg(closes) if len(closes) >= 200 else f["sma200"]
        p6m = pct(c, rows[-127]["c"]) if len(rows) >= 127 and rows[-127]["c"] else f["p6m"]
        pf = pick_features(rows, len(rows) - 1)
        q, rest = research_checks(f, a, cap, fin, turnover, c, sma200, slot, asof)
        cash = f["roa"] if fin else (f["fcf"] / f["ni"] if f["fcf"] is not None and f["ni"] and f["ni"] > 0 else None)
        cards[s] = {"f": f, "a": a, "c": c, "cap": cap, "fin": fin, "q": q, "rest": rest, "sma200": sma200,
                    "turnover": turnover, "quality": all(ok for _, ok in q), "all": all(ok for _, ok in q + rest),
                    "read": {"up": a["up"], "roe": a["roe"], "pio": f["pio"], "cash": cash, "g": a["g"],
                             "eps_g": f["eps_g"], "p6m": p6m, "dl": pf["dl"] if pf else None}}
    good = sorted(s for s in cards if cards[s]["quality"])
    funnel["quality"] = len(good)
    funnel["trend"] = sum(1 for s in good if dict(cards[s]["rest"])["trend"])
    funnel["buy"] = sum(1 for s in good if cards[s]["all"])
    # Score the quality stocks against each other, 0-100.
    for key, w, _ in RESEARCH_PARTS:
        vals = [cards[s]["read"][key] for s in good if cards[s]["read"][key] is not None]
        ranked = sorted(vals)
        for s in good:
            v = cards[s]["read"][key]
            if v is None or len(ranked) < 2:
                q = 50.0  # no reading: neither helped nor hurt
            else:
                below = bisect_left(ranked, v)
                q = (below + (bisect_right(ranked, v) - below - 1) / 2) / (len(ranked) - 1) * 100
            cards[s].setdefault("p", []).append(q)
    for s in good:
        cards[s]["sc"] = sum(w * q for (_, w, _), q in zip(RESEARCH_PARTS, cards[s]["p"])) / 100

    def row(s):  # what the app shows for one stock
        x = cards[s]
        f, a = x["f"], x["a"]
        stop = R["stop_" + CAPS[x["cap"]]]
        return {
            "s": s, "n": names.get(s, {}).get("n", s), "ind": names.get(s, {}).get("ind", ""), "cap": x["cap"], "fin": int(x["fin"]),
            "c": rnd(x["c"]), "fv": rnd(a["fv"]), "up": rnd(a["up"], 1), "bb": rnd(a["buy_below"]), "mos": a["mos"],
            "hz": a["hz"], "tgt": rnd(a["target"]), "tgt_pct": rnd(a["tgt_pct"], 1),
            "stop_pct": stop, "sc": rnd(x.get("sc"), 1), "p": [whole(q) for q in x.get("p", [])],
            "lens": {k: rnd(v) for k, v in a["lens"].items()}, "g": rnd(a["g"], 1), "r": a["r"],
            "pe": rnd(a["pe"], 1), "pe_n": rnd(a["pe_n"], 1), "eps_n": rnd(a["eps"]), "roe_n": rnd(a["roe"], 1),
            "pb": rnd(a["pb"], 1), "roe": rnd(f["roe"], 1), "roa": rnd(f["roa"], 1),
            "de": rnd(f["de"]), "icov": rnd(f["icov"], 1), "pio": whole(f["pio"]), "dy": rnd(f["dy"], 1),
            "rev_c5": rnd(f["rev_c5"], 1), "eps_c5": rnd(f["eps_c5"], 1), "rev_g": rnd(f["rev_g"], 1), "eps_g": rnd(f["eps_g"], 1),
            "cash": rnd(x["read"]["cash"], 2), "sloan": rnd(f["sloan"], 1), "p6m": rnd(x["read"]["p6m"], 1), "sma200": rnd(x["sma200"]),
            "turn": rnd(x["turnover"], 1), "street": rnd(f["tgt"]), "street_n": whole(f["tgt_n"]),
            "mcap": whole(f["mcap"] / 1e7) if f["mcap"] else None, "eps": rnd(f["eps"]), "next": f["next"],
            "skip": skip.get(s),
            "q": [[k, int(ok)] for k, ok in x["q"]], "rest": [[k, int(ok)] for k, ok in x["rest"]],
        }

    # The log: work out each open pick, then check its business and its fair value still hold up.
    log = jload(DATA / "research.json", {})
    picks = [p for p in log.get("picks", []) if p.get("d") and p.get("s")]
    fresh = bool(doc.get("d")) and (date.fromisoformat(asof) - date.fromisoformat(doc["d"])).days <= 7
    for p in picks:
        if adj.get(p["s"]):
            research_track(p, adj[p["s"]], asof)
        now = cards.get(p["s"])
        if p["st"] == "open" and fresh and p["ld"] == asof:
            why = hold_broken(fund[p["s"]], p.get("fin")) if p["s"] in fund else None
            was = p["fv"] * p.get("k", 1.0)  # fair value on the day of the pick, in today's shares
            if why:
                p.update({"st": "broken", "xd": asof, "done": True, "note": why})
            elif now and now["a"]["fv"] <= now["c"] and now["a"]["fv"] <= was * (1 - FV_CUT / 100):
                p.update({"st": "revalued", "xd": asof, "done": True,
                          "note": f"fair value was cut from ₹{was:,.0f} to ₹{now['a']['fv']:,.0f}, which is no longer above the price"})
        if p.get("i0") is None:
            p["i0"] = index_on(p["d"], p.get("ikey", "nifty"))  # kept with the pick: index files are not stored for ever
        i1 = index_on(p.get("xd") or asof, p.get("ikey", "nifty"))
        p["idx"] = rnd(pct(i1, p["i0"])) if p["i0"] and i1 and p["st"] not in ("new", "lapsed") else None
        if now and not p.get("done"):
            p["fv_now"] = rnd(now["a"]["fv"])

    # New picks: every stock that clears everything, best score first, within any limits the settings turn
    # on, and only on a night when the fundamentals and the prices are from the same session.
    real = [p for p in picks if p["st"] != "lapsed"]
    open_now = [p for p in real if not p.get("done")]
    last_d = max((p["d"] for p in real), default=None)
    due = plus_days(last_d, R["every_days"]) if last_d and R["every_days"] else asof
    ready = bool(n500) and fresh and funnel["valued"] >= 0.5 * len(n500)
    note = None
    held = {p["s"] for p in open_now}
    # No second try at a stock that just opened above its buy price, and none soon after a losing exit.
    recent = {p["s"] for p in picks if p["st"] == "lapsed" and p["d"] > plus_days(asof, -LAPSE_DAYS)}
    recent |= {p["s"] for p in real if p.get("done") and p["st"] != "target" and (p.get("xd") or p["d"]) > plus_days(asof, -REPICK_DAYS)}
    sectors = {}
    for p in open_now:
        sectors[p.get("ind", "")] = sectors.get(p.get("ind", ""), 0) + 1
    smalls = sum(1 for p in open_now if p.get("cap") == "S")
    limit = R["max_positions"]  # 0: any number of picks may be open

    def sector(s):
        return names.get(s, {}).get("ind", "")

    def allowed(s):
        return (s not in held and s not in recent and s not in skip
                and not (R["max_sector"] and sectors.get(sector(s), 0) >= R["max_sector"])
                and not (R["max_small"] and cards[s]["cap"] == "S" and smalls >= R["max_small"]))

    buyable = sorted((s for s in good if cards[s]["all"]), key=lambda s: (-cards[s]["sc"], s))
    made = []
    if not ready:
        note = ("Fundamentals for the Nifty 500 haven't arrived or are more than a week old, so no research pick is made. "
                "The screen resumes when the next snapshot comes in.")
    elif make_picks and doc.get("d") == asof and asof >= due:
        ikey = "n500" if idx.get(asof, {}).get("n500") else "nifty"
        for s in buyable:
            if limit and len(open_now) >= limit:
                break
            if not allowed(s):
                continue
            x, r = cards[s], row(s)
            new = {"d": asof, "s": s, "n": r["n"], "cap": x["cap"], "ind": r["ind"], "fin": x["fin"], "hz": r["hz"],
                   "c0": r["c"], "fv": r["fv"], "up": r["up"], "bb": r["bb"], "tgt": r["tgt"], "tgt_pct": r["tgt_pct"],
                   "stop_pct": r["stop_pct"], "days": R["long_days"] if r["hz"] == "L" else R["medium_days"],
                   "sc": r["sc"], "why": r, "st": "new", "ld": asof, "last": r["c"], "ikey": ikey,
                   "i0": index_on(asof, ikey), "idx": None, "fv_now": r["fv"]}
            picks.append(new)
            real.append(new)
            open_now.append(new)
            made.append(s)
            held.add(s)
            sectors[sector(s)] = sectors.get(sector(s), 0) + 1
            smalls += x["cap"] == "S"
            if R["every_days"]:  # paced: one pick, then wait
                due = plus_days(asof, R["every_days"])
                break
    if ready and not note and not made:
        if limit == 1 and open_now:
            note = (f"The money is in {open_now[0]['s']}, so no new pick is named until it is sold. "
                    "Other stocks that reach the buy zone are still listed below.")
        elif limit and len(open_now) >= limit:
            note = f"All {limit} positions are in use, so no new pick is made until one closes."
        elif asof >= due and not any(allowed(s) for s in buyable):
            note = ("Nothing new tonight: every stock in the buy zone is already an open pick." if any(s in held for s in buyable) else
                    "No stock clears every check tonight. Waiting is part of the plan; the screen looks again every night.")
        elif asof >= due and doc.get("d") != asof:
            note = ("The fundamentals and the prices are from different days, so no new pick is named from them. "
                    "The next nightly run looks again.")
    jsave(DATA / "research.json", {"picks": sorted(picks, key=lambda p: p["d"])})

    done = [p for p in real if p.get("done")]
    live = [p for p in real if p["st"] == "open"]
    hits = [p for p in done if p["st"] == "target"]
    stats = {
        "n": len(real), "open": len(live), "new": sum(1 for p in real if p["st"] == "new"), "closed": len(done),
        "target": len(hits), "stopped": sum(1 for p in done if p["st"] == "stopped"),
        "broken": sum(1 for p in done if p["st"] in ("broken", "revalued")), "timeup": sum(1 for p in done if p["st"] == "timeup"),
        "lapsed": len(picks) - len(real),
        "hit": rnd(len(hits) / len(done) * 100, 1) if done else None,
        "avg": rnd(avg([p["ret"] for p in done])), "open_avg": rnd(avg([p["ret"] for p in live])),
        "vs": rnd(avg([p["ret"] - p["idx"] for p in done if p.get("idx") is not None and p.get("ret") is not None])),
    }
    waiting = sorted((s for s in good if not cards[s]["all"]), key=lambda s: -(cards[s]["a"]["up"] or -999))
    block = {
        "rules": R, "min": RESEARCH_MIN, "hold": RESEARCH_HOLD, "long": LONG_TERM, "pe_cap": PE_CAP,
        "fv_cut": FV_CUT, "repick_days": REPICK_DAYS, "long_growth": LONG_GROWTH,
        "parts": [[k, w, label] for k, w, label in RESEARCH_PARTS],
        "fund_d": doc.get("d"), "ready": ready, "note": note, "due": due, "slot": slot,
        "universe": "Nifty 500" if meta.get("nifty500") else "Nifty 100", "funnel": funnel,
        "buy": [row(s) for s in buyable[:10]], "watch": [row(s) for s in waiting[:15]],
        "picks": sorted(picks, key=lambda p: p["d"], reverse=True), "stats": stats,
    }
    # A stock's own page: the full valuation if it passes the quality checks, otherwise which checks it fails.
    # A fair value for a business that fails them would rest on numbers the screen itself doesn't trust.
    own = {s: ({"ok": 1, **row(s)} if cards[s]["quality"] else
               {"ok": 0, "fin": int(cards[s]["fin"]), "fails": [k for k, ok in cards[s]["q"] if not ok]}) for s in cards}
    return block, own


TRACK_SESSIONS = 80  # daily highs, lows and closes sent to the app: a little more than a pick's three-month window


def track_block(adj, eq, days, idx, symbols):
    """Each stock's recent daily high, low and close, so the app can follow trades logged on the phone.

    Prices are restated for splits and bonuses, like every other series. `k` gives, for a stock that had
    one in the window, the factor on each day that turns a price paid that day into today's shares."""
    dates = days[-TRACK_SESSIONS:]
    at = {d: i for i, d in enumerate(dates)}
    series, factors = {}, {}
    for s in symbols:
        hi, lo, cl, k = ([None] * len(dates) for _ in range(4))
        for x in (adj.get(s) or [])[-TRACK_SESSIONS:]:
            i = at.get(x["d"])
            if i is None or x["c"] is None:
                continue
            hi[i], lo[i], cl[i] = rnd(x["h"] or x["c"]), rnd(x["l"] or x["c"]), rnd(x["c"])
            raw = eq[x["d"]][s][4]
            k[i] = round(x["c"] / raw, 6) if raw else 1.0
        if any(v is not None for v in cl):
            series[s] = [hi, lo, cl]
            if any(v is not None and abs(v - 1) > 1e-6 for v in k):
                factors[s] = k
    return {"dates": dates, "nifty": [idx.get(d, {}).get("nifty") for d in dates], "s": series, "k": factors}


ROUND_TRIP = 0.10  # a client who bought and sold a stock in one session to within 10% was trading it, not investing
SAME_PRICE = 0.005  # deals within 0.5% of each other's price on one session are taken as the two sides of one trade


def merge_bulk_block(rows):
    """NSE lists a block-window trade again in the day's bulk deals when it passes 0.5% of the company, and a
    bulk-deal row is the client's whole day. So where a client has both on one stock, side and session, the
    block rows stay and the bulk row keeps only what it adds (quantity and value beyond the block trades)."""
    groups = {}
    for x in rows:
        groups.setdefault((x["d"], x["s"], clean_name(x["cl"]).upper(), x["bs"]), []).append(x)
    out = []
    for g in groups.values():
        blocks = [x for x in g if x["k"] == "BLOCK"]
        bulks = [x for x in g if x["k"] != "BLOCK"]
        out.extend(blocks)
        if not blocks or not bulks:
            out.extend(bulks)
            continue
        bq = sum(x["q"] or 0 for x in bulks)
        kq = sum(x["q"] or 0 for x in blocks)
        rest = bq - kq
        if rest <= 0.005 * bq:
            continue  # the bulk row is the block trade again
        bv = sum((x["q"] or 0) * (x["p"] or 0) for x in bulks)
        kv = sum((x["q"] or 0) * (x["p"] or 0) for x in blocks)
        p = (bv - kv) / rest
        if not (0.5 * bulks[0]["p"] <= p <= 2 * bulks[0]["p"]):
            p = bulks[0]["p"]  # the averages don't reconcile; keep NSE's own figure
        out.append(dict(bulks[0], q=rest, p=p))
    return sorted(out, key=lambda x: (x["d"], x["s"], x["k"], x["bs"], x["cl"]))


def deals_block(deals, days, adj, eq, meta, who, asof):
    """FII and fund deals of the last DEALS_SHIP sessions, in every stock, for the app's Deals tab.

    Each row gets t ("F" for an FII, "D" for a mutual fund, insurer or pension fund; foreign private-equity and
    venture holders, "V", appear only as the other side of a deal); rt when the same client
    also traded the other way that session to within 10% (trading, not a position); x, the clients on the
    other side at the same price, each with its own F/D/O (who sold to the FII, or bought from it); and pa, the deal price restated
    for a split or bonus since, when there was one, so it compares with today's price."""
    ship = days[-DEALS_SHIP:]
    recent = merge_bulk_block([x for x in deals if x["d"] >= ship[0] and x["p"] and x["q"]])
    sides, same_day = {}, {}
    for x in recent:
        b = sides.setdefault((x["d"], x["s"], clean_name(x["cl"]).upper()), [0.0, 0.0])
        b[0 if x["bs"] == "BUY" else 1] += x["q"]
        same_day.setdefault((x["d"], x["s"]), []).append(x)
    at = {}

    def trading(y):
        b, s = sides[(y["d"], y["s"], clean_name(y["cl"]).upper())]
        return b > 0 and s > 0 and abs(b - s) <= ROUND_TRIP * max(b, s)

    def factor(sym, d):
        if sym not in at:
            at[sym] = {r["d"]: r["c"] for r in adj.get(sym) or []}
        c, raw = at[sym].get(d), (eq.get(d, {}).get(sym) or [None] * 5)[4]
        return c / raw if c and raw else 1.0

    rows, syms = [], set()
    for x in recent:
        t = who(x["cl"])
        if t not in ("F", "D"):
            continue
        me = clean_name(x["cl"]).upper()
        b, s = sides[(x["d"], x["s"], me)]
        # The other side: opposite trades at the same price, leaving out trading firms that bought and sold the
        # stock that session (they make markets; they are not who sold to the FII).
        other = sorted((y for y in same_day[(x["d"], x["s"])] if y["bs"] != x["bs"] and clean_name(y["cl"]).upper() != me
                        and abs(y["p"] / x["p"] - 1) <= SAME_PRICE and not trading(y)), key=lambda y: -y["q"])
        cp = [[n, who(n)] for n in dict.fromkeys(clean_name(y["cl"]) for y in other)]
        r = {"d": x["d"], "s": x["s"], "k": x["k"], "cl": clean_name(x["cl"]), "bs": x["bs"],
             "q": whole(x["q"]), "p": rnd(x["p"]), "t": t}
        if b > 0 and s > 0 and abs(b - s) <= ROUND_TRIP * max(b, s):
            r["rt"] = 1
        if cp:
            r["x"] = cp[:3]
            if len(cp) > 3:
                r["xn"] = len(cp)
        k = factor(x["s"], x["d"])
        if abs(k - 1) > 1e-4:
            r["pa"] = rnd(x["p"] * k)
        rows.append(r)
        syms.add(x["s"])

    n50, n100, n500 = (set(meta.get(k, [])) for k in ("nifty50", "nifty100", "nifty500"))
    names, caps = meta.get("names", {}), meta.get("cap", {})
    dealpx = jload(DATA / "dealpx.json", {})
    px, nm, grp, cap = {}, {}, {}, {}
    for s in sorted(syms):
        a = adj.get(s)
        if a and a[-1]["d"] == asof and a[-1]["c"]:
            px[s] = [rnd(a[-1]["c"]), rnd(pct(a[-1]["c"], a[-1]["pc"]))]
        elif dealpx.get("d") == asof and s in dealpx.get("rows", {}):
            c, pc = dealpx["rows"][s]
            px[s] = [c, rnd(pct(c, pc))]
        nm[s] = (names.get(s) or {}).get("n") or next((x["n"] for x in deals if x["s"] == s and x.get("n")), s)
        grp[s] = 50 if s in n50 else 100 if s in n100 else 500 if s in n500 else 0
        if caps.get(s):
            cap[s] = caps[s]
    return {"days": ship, "rows": rows, "px": px, "nm": nm, "g": grp, "cap": cap,
            "from": min((x["d"] for x in deals), default=None), "hist": meta.get("deals_from")}


def build(make_picks=False):
    """Rebuild docs/data.json from the stored history. New picks are named only on the nightly update,
    never by a rebuild done by hand."""
    meta = jload(DATA / "meta.json", {})
    cfg = load_config()
    names = meta.get("names", {})
    n50, n100 = set(meta.get("nifty50", [])), set(meta.get("nifty100", []))
    universe = sorted(n50 | n100 | set(cfg["extra_symbols"]))
    eq = {p.stem: jload(p, {}).get("rows", {}) for p in sorted((DATA / "eq").glob("*.json"))}
    copies = holiday_copies(eq)  # never let a holiday copy count as a session, even if one is stored
    days = sorted(d for d in eq if eq[d] and d not in copies)
    if not days:
        sys.exit("No delivery data stored yet; run `python radar.py update` first.")
    fo = {p.stem: jload(p, {}) for p in (DATA / "fo").glob("*.json")}
    idx = {p.stem: jload(p, {}) for p in (DATA / "idx").glob("*.json")}
    deals = jload(DATA / "deals.json", [])
    who = deal_classifier(cfg)
    flows = jload(DATA / "fiidii.json", {})
    part = {p.stem: jload(p, {}) for p in (DATA / "part").glob("*.json")}
    asof = days[-1]
    det_days = days[-DETAIL_DAYS:]

    # Split-adjusted history for every stored symbol; picked stocks that left the index are in here too.
    gaps = gap_days(eq, days)
    if gaps:
        print("A trading session is missing before " + ", ".join(sorted(gaps)) + "; no split is read from those days.")
    adj = {}
    for sym in sorted({s for d in days for s in eq[d]}):
        adj[sym] = adjusted_rows([(d, eq[d][sym]) for d in days if sym in eq[d]], gaps)
    picks, tonight = build_picks(adj, days, idx, meta, cfg, names, asof, make_picks)
    research, own = build_research(days, adj, idx, meta, cfg, names, asof, make_picks)

    stock_deals = merge_bulk_block([x for x in deals if x["d"] >= det_days[0] and x["s"] in set(universe)])
    stocks = []
    for sym in universe:
        rows = adj.get(sym)
        if not rows or rows[-1]["d"] != asof:
            continue  # did not trade on the latest day
        st = stock_metrics(sym, rows, fo, stock_deals, det_days, names, cfg["notes"])
        st["grp"] = 50 if sym in n50 else 100 if sym in n100 else 0  # Nifty 50, Next 50, or added by hand
        st["pk"] = tonight.get(sym)
        st["rs"] = own.get(sym)
        stocks.append(st)

    out = {
        "asof": asof,
        "generated": datetime.now(IST).isoformat(timespec="minutes"),
        "last_update": meta.get("last_update"),
        "dates": det_days,
        "signals": SIGNALS,
        "market": market_summary(idx, flows, stocks, asof),
        "fii": fii_activity(days, flows, part, fo, asof),
        "stocks": stocks,
        "track": track_block(adj, eq, days, idx, [st["s"] for st in stocks]),
        "picks": picks,
        "research": research,
        "universe": "Nifty 100" if len(n100) >= 90 else "Nifty 50",
        "deals": [dict(x, t=who(x["cl"])) for x in stock_deals][-80:],
        "fd": deals_block(deals, days, adj, eq, meta, who, asof),
        "have": {"fo": asof in fo, "idx": asof in idx, "flows": asof in flows, "part": "FII" in part.get(asof, {})},
        "mtf": {"stop_buffer_pct": STOP_BUFFER * 100, "min_stop_pct": MIN_STOP_PCT},
        "extra": [s for s in cfg["extra_symbols"] if s not in n50 | n100],
    }
    jsave(OUT, out)
    newest = next((x for x in picks["list"] if x["src"] == "live"), None)
    print(f"Built {OUT.relative_to(ROOT)}: {len(stocks)} stocks, data as of {asof}; "
          + (f"latest pick {newest['s']} ({newest['d']})" if newest else "no pick yet")
          + (f"; best stock still waiting: {picks['next']['s']} at {picks['next']['sc']} (a pick needs {picks['rules']['min_score']:g})"
             if picks["next"] else ""))
    f, held = research["funnel"], [p for p in research["picks"] if not p.get("done")]
    print(f"Research: {f['quality']} of {f['universe']} pass the quality checks, {f['buy']} in the buy zone; "
          + (f"open picks: {', '.join(p['s'] for p in held)}" if held else "no open research pick"))


def ready(today=None):
    """Whether tonight's files are all stored: delivery, F&O, index closes, participant OI with the FII row,
    and the FII/DII cash figures. The nightly job keeps re-running the update until this is true, so the
    FII activity is published the same evening instead of waiting for GitHub's next scheduled start."""
    today = today or datetime.now(IST).date()
    iso = today.isoformat()
    if today.weekday() >= 5:
        print(f"{iso} is a weekend; nothing to wait for.")
        return True
    have = {k: (DATA / k / f"{iso}.json").exists() for k in ("eq", "fo", "idx")}
    have["part"] = "FII" in jload(DATA / "part" / f"{iso}.json", {})
    have["fiidii"] = iso in jload(DATA / "fiidii.json", {})
    lacking = [k for k, v in have.items() if not v]
    print(f"{iso}: " + ("all files in" if not lacking else "still waiting for " + ", ".join(lacking)))
    return not lacking


def main():
    ap = argparse.ArgumentParser(description="Delivery Radar")
    ap.add_argument("command", choices=["update", "build", "ready"])
    ap.add_argument("--source-dir", help="read NSE files from this folder instead of nseindia.com")
    ap.add_argument("--today", help="treat this date (YYYY-MM-DD) as today; for testing")
    a = ap.parse_args()
    if a.command == "build":
        build()
    elif a.command == "ready":
        sys.exit(0 if ready(date.fromisoformat(a.today) if a.today else None) else 1)
    else:
        today = date.fromisoformat(a.today) if a.today else None
        update(Source(a.source_dir), today)


if __name__ == "__main__":
    main()
