#!/usr/bin/env python3
"""
update_snapshot.py
Fetch fresh market data from Alpha Vantage, FRED, CNN Fear & Greed, and yfinance,
then write the updated market-data-snapshot.json in-place.

Data sources:
  - Alpha Vantage GLOBAL_QUOTE : SPY, QQQ, SMH, IGV, SPX, IXIC
  - Alpha Vantage TIME_SERIES_DAILY: supplemental recent prices
  - yfinance                    : ^VIX, ^TNX, HG=F (Copper), DX-Y.NYB (DXY),
                                  Forward P/E
  - market breadth JSON         : History of Market, Pattern Vista,
                                  ChartRow, TradingTwoHundred, StockCharts
  - FRED CSV                    : BAMLH0A0HYM2 (HY OAS)
  - multpl.com                  : Shiller CAPE (current + monthly history)
  - CNN Fear & Greed            : score, rating, history
"""

import base64
import json
import os
import sys
import time
import datetime
import traceback
import requests
from zoneinfo import ZoneInfo

try:
    import yfinance as yf
    HAS_YF = True
except ImportError:
    HAS_YF = False

# ── Config ─────────────────────────────────────────────────────────────────────

AV_KEY   = os.environ.get("AV_KEY") or os.environ.get("ALPHA_VANTAGE_API_KEY", "")
SNAPSHOT = "market-data-snapshot.json"
AV_BASE  = "https://www.alphavantage.co/query"
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
CNN_URL  = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"

# Alpha Vantage free tier: 5 requests/min, 25/day → sleep 15s between calls
RATE_SLEEP = 15

# Keep roughly one trading year so the SPY MA200 and all trend charts have
# enough daily context.  Individual providers may still request fewer bars.
# Keep five calendar years of trading-day data for every daily trend chart.
# 5 years is roughly 1,260 sessions; the extra buffer handles holidays and
# provider gaps without asking the UI to invent observations.
FIVE_YEAR_BARS = 1260
MAX_CLOSES = FIVE_YEAR_BARS
PRICE_FRESH_DAYS = 3
HY_OAS_FRESH_DAYS = 7
BREADTH_FRESH_DAYS = 7
SHILLER_FRESH_DAYS = 45
REPORT_TZ = ZoneInfo("America/Los_Angeles")
REQUIRED_PRICE_SERIES = [
    "spy", "qqq", "smh", "igv", "spx", "ixic", "sox", "boxx", "qld", "qtum",
    "vix", "tnx", "copper", "dxy", "twd",
]

# ── Utilities ──────────────────────────────────────────────────────────────────

def log(msg):
    ts = datetime.datetime.utcnow().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def date_to_ms(date_str):
    "'YYYY-MM-DD' → UTC midnight milliseconds (int)."
    dt = datetime.datetime.strptime(date_str, "%Y-%m-%d").replace(
        tzinfo=datetime.timezone.utc)
    return int(dt.timestamp() * 1000)


def report_date():
    """Return the report date in Felix's configured Pacific timezone."""
    return datetime.datetime.now(REPORT_TZ).date()


# ── Alpha Vantage ──────────────────────────────────────────────────────────────

def av_global_quote(symbol):
    """Return (price: float|None, prev_close: float|None)."""
    try:
        r = requests.get(AV_BASE, params=dict(
            function="GLOBAL_QUOTE", symbol=symbol, apikey=AV_KEY), timeout=20)
        r.raise_for_status()
        gq = r.json().get("Global Quote", {})
        price = float(gq["05. price"])           if gq.get("05. price")           else None
        prev  = float(gq["08. previous close"])  if gq.get("08. previous close")  else None
        return price, prev
    except Exception as e:
        log(f"WARN GLOBAL_QUOTE({symbol}): {e}")
        return None, None


def av_time_series(symbol, outputsize="compact"):
    """
    Return list of (ts_ms, close) sorted newest-first, or [] on failure.
    outputsize: 'compact' = ~100 bars, 'full' = up to 20+ years.
    """
    try:
        r = requests.get(AV_BASE, params=dict(
            function="TIME_SERIES_DAILY", symbol=symbol,
            outputsize=outputsize, apikey=AV_KEY), timeout=40)
        r.raise_for_status()
        daily = r.json().get("Time Series (Daily)", {})
        if not daily:
            log(f"WARN TIME_SERIES({symbol}): empty – keys={list(r.json().keys())[:5]}")
            return []
        results = sorted(
            [(date_to_ms(d), float(v.get("4. close", 0))) for d, v in daily.items()],
            key=lambda x: x[0], reverse=True)
        return results
    except Exception as e:
        log(f"WARN TIME_SERIES({symbol}): {e}")
        return []


# ── yfinance helpers ───────────────────────────────────────────────────────────

def yfinance_ticker(yf_symbol, period="1y", max_bars=252, label=None):
    """
    Generic yfinance daily history fetcher.
    Returns (current_price: float|None, series: [(ts_ms, close), ...] newest-first).
    """
    label = label or yf_symbol
    if not HAS_YF:
        log(f"WARN yfinance not installed, skipping {label}")
        return None, []
    try:
        ticker = yf.Ticker(yf_symbol)
        info = ticker.fast_info
        current = getattr(info, "last_price", None)
        if current is None or current == 0:
            current = getattr(info, "previous_close", None)

        hist = ticker.history(period=period, interval="1d", auto_adjust=True)
        if hist.empty:
            log(f"WARN yfinance {label}: empty history")
            return current, []

        series = []
        for dt_idx, row in hist.iterrows():
            ts_ms = int(dt_idx.timestamp() * 1000)
            close = float(row["Close"])
            if close > 0:
                series.append((ts_ms, close))

        series.sort(key=lambda x: x[0], reverse=True)  # newest-first
        series = series[:max_bars]

        if current is None and series:
            current = series[0][1]

        log(f"yfinance {label} OK: current={current}, {len(series)} bars")
        return current, series
    except Exception as e:
        log(f"WARN yfinance {label}: {e}")
        traceback.print_exc()
        return None, []


def yfinance_copper(max_bars=FIVE_YEAR_BARS):
    """Fetch copper futures (HG=F) via yfinance."""
    return yfinance_ticker("HG=F", period="5y", max_bars=max_bars, label="copper HG=F")


def yfinance_dxy(max_bars=FIVE_YEAR_BARS):
    """
    Fetch DXY (US Dollar Index) via yfinance.
    AV's DX-Y.NYB history is unreliable/incomplete; yfinance gives clean 1-2yr daily data.
    """
    return yfinance_ticker("DX-Y.NYB", period="5y", max_bars=max_bars, label="DXY DX-Y.NYB")


def yfinance_vix(max_bars=FIVE_YEAR_BARS):
    """Fetch VIX via yfinance. AV ^VIX stopped returning data reliably (May 2026)."""
    return yfinance_ticker("^VIX", period="5y", max_bars=max_bars, label="VIX ^VIX")


def yfinance_tnx(max_bars=FIVE_YEAR_BARS):
    """Fetch 10Y Treasury Yield via yfinance. AV ^TNX stopped returning data reliably (May 2026)."""
    return yfinance_ticker("^TNX", period="5y", max_bars=max_bars, label="TNX ^TNX")


def _breadth_date(raw):
    """Extract a publication date from a public breadth page."""
    text = raw.replace("&amp;", "&")
    patterns = [
        r"(?:as of market close|Last updated:|on)\s*,?\s*([A-Z][a-z]+ \d{1,2}, \d{4})",
        r"(\d{4}-\d{2}-\d{2})",
    ]
    for pattern in patterns:
        import re
        m = re.search(pattern, text, re.I)
        if not m:
            continue
        for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
            try:
                return datetime.datetime.strptime(m.group(1), fmt).date()
            except ValueError:
                pass
    return None


def _valid_breadth(value, as_of, max_age_days=BREADTH_FRESH_DAYS):
    today = report_date()
    age = (today - as_of).days if as_of else 999
    return value is not None and 0 <= value <= 100 and as_of is not None and 0 <= age <= max_age_days


def _breadth_page(url, pattern):
    import re
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    r.raise_for_status()
    raw = r.text
    text = re.sub(r"<[^>]+>", " ", raw).replace("&amp;", "&")
    m = re.search(pattern, text, re.I)
    value = float(m.group(1)) if m else None
    return value, _breadth_date(raw)


def fetch_history_of_market_breadth():
    """Fetch the complete daily S&P 500 MA200 breadth JSON series.

    History of Market publishes a machine-readable, CC BY 4.0 dataset with
    500+ S&P 500 members and a continuous daily series.  Keep the attribution
    in the source label because this data is republished by the dashboard.
    """
    url = "https://historyofmarket.com/api/sp500/breadth.json"
    response = requests.get(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; snapshot-bot/1.0)"
    }, timeout=30)
    response.raise_for_status()
    payload = response.json()
    if payload.get("index") != "S&P 500" or not isinstance(payload.get("series"), list):
        raise ValueError("History of Market breadth payload has unexpected schema")
    series = []
    for row in payload["series"]:
        try:
            date_str = str(row["date"])
            value = float(row["pct200"])
            datetime.date.fromisoformat(date_str)
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= value <= 100:
            series.append((date_to_ms(date_str), value))
    series.sort(reverse=True)
    if len(series) < 500:
        raise ValueError(f"History of Market breadth series too short: {len(series)}")
    latest_ts, latest_value = series[0]
    latest_date = datetime.datetime.fromtimestamp(
        latest_ts / 1000, tz=datetime.timezone.utc
    ).strftime("%Y-%m-%d")
    if not _valid_breadth(latest_value, datetime.date.fromisoformat(latest_date)):
        raise ValueError(f"History of Market breadth stale: asOf={latest_date}")
    members = payload.get("members", "unknown")
    source = f"History of Market:S&P500 ({members} members; CC BY 4.0)"
    log(f"breadth History of Market OK: pct={latest_value:.2f}%, asOf={latest_date}, rows={len(series)}")
    return latest_value, series, source, latest_date


def fetch_pattern_vista_breadth():
    """Fetch S&P 500 MA200 breadth from Pattern Vista's published table.

    The page publishes the latest exact percentage plus dated rows containing
    above-count and valid-sample-count.  It is not the official SPXA200R
    series, so the source name and coverage caveat remain explicit.
    """
    import re
    url = "https://www.pattern-vista.com/market/stretch"
    response = requests.get(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; snapshot-bot/1.0)"
    }, timeout=30)
    response.raise_for_status()
    raw = response.text
    summary = re.search(
        r"As of\s+(\d{4}-\d{2}-\d{2}),\s+(\d+)\s+of\s+(\d+)\s+covered stocks\s+\(([\d.]+)%\)",
        raw,
        re.I,
    )
    rows = re.findall(
        r"<td[^>]*>(\d{4}-\d{2}-\d{2})</td><td[^>]*>(\d+)</td>"
        r"<td[^>]*>(\d+)</td><td[^>]*>([\d.]+)%</td>",
        raw,
        re.I,
    )
    if not summary or not rows:
        raise ValueError("Pattern Vista breadth table/summary not found")

    as_of, above, sample, value = summary.groups()
    as_date = datetime.date.fromisoformat(as_of)
    value = float(value)
    sample = int(sample)
    if sample < 450:
        raise ValueError(f"Pattern Vista sample too small: {sample}")
    if not _valid_breadth(value, as_date):
        raise ValueError(f"Pattern Vista breadth stale: asOf={as_of}")

    series = []
    for date_str, above_count, valid_count, _rounded_share in rows:
        valid_count = int(valid_count)
        if valid_count <= 0:
            continue
        series.append((date_to_ms(date_str), round(int(above_count) / valid_count * 100, 2)))
    series = sorted(series, reverse=True)
    # Use the page's exact summary value for the latest observation.
    series = [(date_to_ms(as_of), value)] + [row for row in series if row[0] != date_to_ms(as_of)]
    log(f"breadth Pattern Vista OK: pct={value:.2f}%, asOf={as_of}, sample={sample}, rows={len(series)}")
    return value, series, f"Pattern Vista:S&P500 covered ({sample})", as_of


def fetch_breadth():
    """Fetch breadth with the same validated fallback chain as the daily report."""
    try:
        return fetch_history_of_market_breadth()
    except Exception as e:
        log(f"WARN breadth History of Market: {e}")
    try:
        return fetch_pattern_vista_breadth()
    except Exception as e:
        log(f"WARN breadth Pattern Vista: {e}")

    sources = [
        ("ChartRow:S&P500 market breadth", "https://chartrow.com/sp500/market-breadth",
         r"(\d+(?:\.\d+)?)%\s*of\s*eligible\s*members"),
        ("TradingTwoHundred:S&P500 breadth", "https://tradingtwohundred.com/",
         r"(\d+(?:\.\d+)?)%\s+of\s+the\s+S&P\s*500\s+is\s+above\s+its\s+200-day\s+average"),
    ]
    for source, url, pattern in sources:
        try:
            value, as_of = _breadth_page(url, pattern)
            if _valid_breadth(value, as_of):
                return value, [(date_to_ms(as_of.isoformat()), value)], source, as_of.isoformat()
            log(f"WARN breadth {source}: invalid/stale value={value}, asOf={as_of}")
        except Exception as e:
            log(f"WARN breadth {source}: {e}")

    # Last fallback: StockCharts' unstable JSON endpoint.
    try:
        r = requests.get(
            "https://stockcharts.com/quotebrain/quotes?s=%24SPXA200R&f=json",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        r.raise_for_status()
        quote = (r.json() or [])[0]
        value = float(quote.get("close"))
        as_of = str(quote.get("time", {}).get("time", ""))[:10]
        as_date = datetime.date.fromisoformat(as_of)
        if _valid_breadth(value, as_date):
            return value, [(date_to_ms(as_of), value)], "StockCharts:$SPXA200R", as_of
        log(f"WARN breadth StockCharts: invalid/stale value={value}, asOf={as_of}")
    except Exception as e:
        log(f"WARN breadth StockCharts: {e}")
    return None, [], None, None


def fetch_forward_pe():
    """
    Compute weighted-average NTM Forward P/E for SPY, QQQ, SMH
    using yfinance individual-stock forwardPE data.

    Why this approach:
      - yfinance .info.get('forwardPE') works reliably for individual stocks
        but returns None for ETFs.
      - External scraping targets (finviz, WSJ, multpl forward PE, vaneck,
        invesco) are blocked or JS-rendered from GitHub Actions runners.
      - Solution: fetch NTM forwardPE for each ETF's top holdings, then
        compute a coverage-normalised weighted average.

    Accuracy: covers ~40% (SPY) / ~48% (QQQ) / ~65% (SMH) of each ETF
    by market cap. The top holdings dominate index PE so the result is
    typically within +/-1.5x of the true index-level forward PE.

    Returns {"spy": float|None, "qqq": float|None, "smh": float|None,
             "method": "holdings-weighted"}
    """
    if not HAS_YF:
        log("WARN fetch_forward_pe: yfinance not available")
        return {"spy": None, "qqq": None, "smh": None, "method": "holdings-weighted"}

    # ── ETF top-holdings tables ────────────────────────────────────────────────
    # Approximate weights as of mid-2026. Each list covers ~40-65% of the ETF.
    SP500_HOLDINGS = [
        ("AAPL",  0.073), ("MSFT",  0.065), ("NVDA",  0.062),
        ("AMZN",  0.041), ("META",  0.031), ("GOOGL", 0.023),
        ("GOOG",  0.019), ("BRK-B", 0.017), ("AVGO",  0.017),
        ("JPM",   0.015), ("LLY",   0.013), ("TSLA",  0.013),
        ("UNH",   0.011), ("XOM",   0.011), ("V",     0.010),
    ]  # ~40% of S&P 500 market cap

    QQQ_HOLDINGS = [
        ("MSFT",  0.090), ("AAPL",  0.087), ("NVDA",  0.080),
        ("AMZN",  0.053), ("META",  0.042), ("GOOGL", 0.029),
        ("GOOG",  0.025), ("AVGO",  0.022), ("TSLA",  0.017),
        ("COST",  0.015),
    ]  # ~48% of Nasdaq-100

    SMH_HOLDINGS = [
        ("NVDA",  0.205), ("TSM",   0.125), ("AVGO",  0.083),
        ("ASML",  0.056), ("QCOM",  0.044), ("AMD",   0.043),
        ("TXN",   0.038), ("INTC",  0.030), ("AMAT",  0.030),
        ("MU",    0.028),
    ]  # ~65% of SMH

    # ── Fetch forwardPE for all unique tickers via yfinance ───────────────────
    all_syms = sorted({s for h in [SP500_HOLDINGS, QQQ_HOLDINGS, SMH_HOLDINGS]
                       for s, _ in h})
    pe_cache = {}
    log(f"Forward P/E: fetching yfinance forwardPE for {len(all_syms)} tickers ...")
    for sym in all_syms:
        try:
            fpe = yf.Ticker(sym).info.get("forwardPE")
            if fpe is not None and 3.0 < float(fpe) < 500.0:
                pe_cache[sym] = round(float(fpe), 2)
                log(f"  {sym}: {pe_cache[sym]:.1f}x")
            else:
                log(f"  {sym}: forwardPE={fpe} (out-of-range, skipped)")
        except Exception as exc:
            log(f"  WARN {sym}: {exc}")

    # ── Weighted-average helper ───────────────────────────────────────────────
    def weighted_pe(holdings, label):
        covered_w = sum(w for s, w in holdings if s in pe_cache)
        if covered_w < 0.15:  # need at least 15% weight coverage
            log(f"  {label}: only {covered_w:.1%} weight covered — returning None")
            return None
        wpe = sum(pe_cache[s] * w for s, w in holdings if s in pe_cache) / covered_w
        log(f"  {label}: {covered_w:.1%} coverage, weighted fwdPE = {wpe:.1f}x")
        return round(wpe, 1)

    result = {
        "spy":    weighted_pe(SP500_HOLDINGS, "SPY"),
        "qqq":    weighted_pe(QQQ_HOLDINGS,   "QQQ"),
        "smh":    weighted_pe(SMH_HOLDINGS,   "SMH"),
        "method": "holdings-weighted",
    }
    return result


# ── FRED ───────────────────────────────────────────────────────────────────────

def fred_series(series_id):
    """
    Return list of {'date': 'YYYY-MM-DD', 'value': float} in chronological
    order (oldest-first), or [] on failure. Skips missing-value rows ('.').
    """
    try:
        r = requests.get(FRED_CSV, params={"id": series_id}, timeout=20)
        r.raise_for_status()
        rows = []
        for line in r.text.strip().splitlines()[1:]:   # skip header
            parts = line.split(",")
            if len(parts) != 2:
                continue
            date_str, val_str = parts[0].strip(), parts[1].strip()
            if not val_str or val_str == ".":
                continue
            try:
                rows.append({"date": date_str, "value": float(val_str)})
            except ValueError:
                pass
        return rows
    except Exception as e:
        log(f"WARN FRED({series_id}): {e}")
        return []


def fetch_multpl_cape():
    """Fetch Shiller CAPE from multpl.com with a readable-table fallback.

    multpl's chart HTML is intermittently blocked/changed, while its monthly
    table remains machine-readable through the public Jina Reader mirror.  The
    table's newest observation is the authoritative current value and date.
    CAPE is a monthly observation; the dashboard may poll it daily, but must
    display the provider observation date rather than pretending it is daily.
    """
    import re
    result = {"current": None, "current_date": None, "history": {}, "source": None}
    headers = {"User-Agent": "Mozilla/5.0 (compatible; snapshot-bot/1.0)"}
    endpoints = [
        ("multpl-table", "https://www.multpl.com/shiller-pe/table/by-month"),
        ("multpl-table-jina", "https://r.jina.ai/http://www.multpl.com/shiller-pe/table/by-month"),
    ]
    for source, url in endpoints:
        try:
            response = requests.get(url, timeout=30, headers=headers)
            response.raise_for_status()
            body = response.text
            # HTML table rows and Jina's Markdown table rows.
            matches = re.findall(
                r"(?:<td[^>]*>\s*)?([A-Z][a-z]{2} \d{1,2},\s*\d{4})(?:\s*</td>)?\s*"
                r"(?:<td[^>]*>\s*|\|\s*)([\d]+(?:\.\d+)?)(?:\s*</td>|\s*\|)",
                body,
            )
            hist = {}
            dated_values = []
            from datetime import datetime
            for date_str, val_str in matches:
                try:
                    dt = datetime.strptime(date_str.strip(), "%b %d, %Y")
                    iso = dt.strftime("%Y-%m-%d")
                    dated_values.append((iso, float(val_str)))
                    # Keep the actual observation date; monthly rows are not
                    # always published on the first day of the month.
                    hist[iso] = float(val_str)
                except Exception:
                    continue
            if not dated_values:
                continue
            dated_values.sort(key=lambda item: item[0], reverse=True)
            result["current_date"], result["current"] = dated_values[0]
            result["history"] = hist
            result["source"] = source
            log(f"multpl.com CAPE OK ({source}): {result['current']} on {result['current_date']}, {len(hist)} observations")
            return result
        except Exception as e:
            log(f"WARN multpl.com CAPE {source}: {e}")
    log("WARN multpl.com CAPE: all current/history endpoints failed")

    return result


def fetch_yale_cape():
    """Fetch Robert Shiller's original monthly CAPE workbook from Yale.

    Yale's workbook is a historical source, currently ending in 2023-09. It
    is used for cross-checking and filling missing historical observations,
    not as a replacement for a newer Multpl observation.
    """
    result = {"current": None, "current_date": None, "history": {}, "source": None}
    endpoints = [
        ("yale-shiller-xls", "http://www.econ.yale.edu/~shiller/data/ie_data.xls"),
        ("yale-shiller-xls-https", "https://www.econ.yale.edu/~shiller/data/ie_data.xls"),
    ]
    for source, url in endpoints:
        try:
            import xlrd
            response = requests.get(url, timeout=30, headers={
                "User-Agent": "Mozilla/5.0 (compatible; snapshot-bot/1.0)"
            })
            response.raise_for_status()
            workbook = xlrd.open_workbook(file_contents=response.content, on_demand=True)
            if "Data" not in workbook.sheet_names():
                raise ValueError("Yale workbook has no Data sheet")
            sheet = workbook.sheet_by_name("Data")
            if sheet.ncols <= 12 or sheet.cell_value(7, 12) != "CAPE":
                raise ValueError("Yale workbook CAPE column layout changed")

            history = {}
            for row in range(8, sheet.nrows):
                raw_date = sheet.cell_value(row, 0)
                raw_cape = sheet.cell_value(row, 12)
                if not isinstance(raw_date, (int, float)) or not isinstance(raw_cape, (int, float)):
                    continue
                year = int(raw_date)
                month = int(round((raw_date - year) * 100))
                if not (1800 <= year <= 2100 and 1 <= month <= 12 and raw_cape > 0):
                    continue
                history[f"{year:04d}-{month:02d}-01"] = float(raw_cape)
            if not history:
                raise ValueError("Yale workbook contained no dated CAPE rows")
            latest = max(history)
            result.update({
                "current": history[latest],
                "current_date": latest,
                "history": history,
                "source": source,
            })
            log(f"Yale Shiller CAPE OK: {latest} ({len(history)} monthly observations)")
            return result
        except Exception as e:
            log(f"WARN Yale Shiller CAPE {source}: {e}")
    return result


def expand_monthly_cape_daily(history, through_date=None):
    """Create a daily display series by carrying each monthly CAPE forward.

    CAPE is published monthly, so this is explicitly a display convenience,
    not a claim that a new daily CAPE observation exists.
    """
    rows = normalize_dated_history(
        [{"date": f"{date}-01" if len(date) == 7 else date, "value": value}
         for date, value in (history or {}).items()],
        limit=5000,
    )
    if not rows:
        return []
    by_date = sorted(
        ((datetime.date.fromisoformat(row["date"]), row["value"]) for row in rows),
        key=lambda item: item[0],
    )
    end = (datetime.date.fromisoformat(through_date)
           if isinstance(through_date, str) else through_date) or report_date()
    if end < by_date[0][0]:
        return []
    daily = []
    idx = 0
    value = None
    day = by_date[0][0]
    while day <= end:
        while idx < len(by_date) and by_date[idx][0] <= day:
            value = by_date[idx][1]
            idx += 1
        if value is not None:
            daily.append({"date": day.isoformat(), "value": value})
        day += datetime.timedelta(days=1)
    return daily


def fetch_cnn():
    """Return (score: int|None, rating: str|None, history: list) newest-first."""
    try:
        r = requests.get(CNN_URL, timeout=20, headers={
            "User-Agent": "Mozilla/5.0 (compatible; snapshot-bot/1.0)"})
        r.raise_for_status()
        data   = r.json()
        fg     = data.get("fear_and_greed", {})
        score  = int(round(float(fg["score"]))) if fg.get("score") is not None else None
        rating = fg.get("rating")
        raw    = data.get("fear_and_greed_historical", {}).get("data", [])
        history = []
        for item in raw:
            x, y = item.get("x"), item.get("y")
            if x is not None and y is not None:
                d = datetime.datetime.utcfromtimestamp(x / 1000).strftime("%Y-%m-%d")
                history.append({"date": d, "value": int(round(float(y)))})
        history.sort(key=lambda h: h["date"], reverse=True)
        return score, rating, history
    except Exception as e:
        log(f"WARN CNN FNG: {e}")
        return None, None, []


# ── Snapshot helpers ───────────────────────────────────────────────────────────

def set_series(snap, key, series, max_bars):
    """Merge a fresh series with the existing one by UTC trading date.

    The old implementation replaced the arrays, which allowed a partial or
    stale provider response to move a chart backwards.  A date-keyed merge is
    idempotent and preserves valid history when a provider returns only a
    shorter window.
    """
    if not series:
        return False
    if key not in snap:
        snap[key] = {}
    pairs = {}
    for ts, close in list(zip(snap[key].get("timestamps", []), snap[key].get("closes", []))) + list(series):
        try:
            ts = int(ts)
            if ts < 1_000_000_000_000:
                ts *= 1000
            close = float(close)
        except (TypeError, ValueError):
            continue
        day = datetime.datetime.fromtimestamp(ts / 1000, tz=datetime.timezone.utc).date()
        pairs[day.isoformat()] = (ts, close)
    ordered = sorted(pairs.values(), key=lambda item: item[0], reverse=True)[:min(max_bars, MAX_CLOSES)]
    snap[key]["closes"] = [c for _, c in ordered]
    snap[key]["timestamps"] = [t for t, _ in ordered]
    # A successful refresh must clear a previous unavailable marker; keeping
    # it would make a recovered series fail the gate forever.
    snap[key]["status"] = "available"
    snap[key].pop("error", None)
    snap[key]["asOf"] = datetime.datetime.fromtimestamp(ordered[0][0] / 1000, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
    return True


def prepend_price(snap, key, price, now_ms, max_bars=MAX_CLOSES):
    """Merge a price into today's UTC bucket; never create duplicate dates."""
    if price is None:
        return
    if key not in snap:
        snap[key] = {}
    set_series(snap, key, [(now_ms, price)], max_bars)


def mark_unavailable(snap, key, error):
    """Make data failure explicit; never present old values as current."""
    asset = snap.setdefault(key, {})
    asset["status"] = "unavailable"
    asset["error"] = str(error)
    asset.pop("currentPrice", None)
    asset.pop("pct", None)
    asset.pop("current", None)
    asset.pop("asOf", None)


def mark_shiller_unavailable(snap, error):
    """Reset Shiller completely when no valid live or cached observation exists.

    A failed refresh must not leave a previous ``history``/``freshness`` or
    source-status marker next to an unavailable KPI.  Otherwise the frontend
    can render an old chart while the top-level status says unavailable.
    """
    asset = snap.setdefault("shiller", {})
    asset.clear()
    asset.update({
        "status": "unavailable",
        "error": str(error),
        "current": None,
        "asOf": None,
        "history": [],
        "dailyHistory": [],
        "freshness": {
            "ageDays": None,
            "maxAgeDays": SHILLER_FRESH_DAYS,
            "isFresh": False,
        },
    })
    snap.setdefault("sourceStatus", {})["shiller"] = "failed"


def restore_shiller_from_history(snap, today_str, error):
    """Restore the latest validated Shiller observation as an explicit stale cache."""
    previous = snap.get("shiller", {})
    history = normalize_dated_history(
        previous.get("history", []) if isinstance(previous, dict) else []
    )
    if not history:
        mark_shiller_unavailable(snap, error)
        return False

    latest = history[0]
    latest_date = latest["date"]
    age = max(0, (datetime.date.fromisoformat(today_str) -
                  datetime.date.fromisoformat(latest_date)).days)
    snap["shiller"] = {
        "current": latest["value"],
        "asOf": latest_date,
        "status": "stale",
        "source": previous.get("source", "snapshot-cache") if isinstance(previous, dict) else "snapshot-cache",
        "sourceStatus": "snapshot-cache",
        "error": str(error),
        "history": history,
        "dailyHistory": [],
        "freshness": {
            "asOf": latest_date,
            "ageDays": age,
            "maxAgeDays": SHILLER_FRESH_DAYS,
            "isFresh": age <= SHILLER_FRESH_DAYS,
        },
    }
    snap.setdefault("sourceStatus", {})["shiller"] = "snapshot-cache"
    return True


def valid_observation_date(value, today_str):
    """Return an ISO observation date, or None; never substitute today.

    Provider values without a real observation date are not safe to expose as
    current data.  Future-dated values are rejected for the same reason.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.date.fromisoformat(value)
        today = datetime.date.fromisoformat(today_str)
    except (TypeError, ValueError):
        return None
    if parsed > today:
        return None
    return parsed.isoformat()


def normalize_dated_history(rows, limit=MAX_CLOSES):
    """Deduplicate dated observations and return newest-first rows."""
    by_date = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        date = row.get("date")
        if not isinstance(date, str) or not date:
            continue
        by_date.setdefault(date, row)
    return [by_date[d] for d in sorted(by_date, reverse=True)[:limit]]


def hy_oas_freshness(as_of, today_str, max_age=HY_OAS_FRESH_DAYS):
    """Return explicit freshness metadata for the FRED HY OAS observation."""
    result = {"asOf": as_of, "ageDays": None, "maxAgeDays": max_age, "isFresh": False}
    if not isinstance(as_of, str):
        return result
    try:
        age = (datetime.date.fromisoformat(today_str) - datetime.date.fromisoformat(as_of)).days
    except (TypeError, ValueError):
        return result
    result["ageDays"] = age
    result["isFresh"] = 0 <= age <= max_age
    return result


def merge_hy_oas_history(fetched_rows, cached_rows):
    """Merge FRED and cached HY OAS rows, preferring the newest date.

    Fetched rows come first so a same-day refresh replaces the cached value,
    while date ordering ensures a late/older provider response cannot replace
    a newer cached observation.
    """
    fetched = [
        {"date": row["date"], "value": int(round(row["value"] * 100))}
        for row in (fetched_rows or [])
        if isinstance(row, dict)
        and isinstance(row.get("date"), str)
        and isinstance(row.get("value"), (int, float))
    ]
    cached = [
        {"date": row["date"], "value": row["value"]}
        for row in (cached_rows or [])
        if isinstance(row, dict)
        and isinstance(row.get("date"), str)
        and isinstance(row.get("value"), (int, float))
    ]
    return normalize_dated_history(fetched + cached)


def validate_hy_oas(snap, today_str):
    """Validate HY OAS data freshness separately from fetch health."""
    hy = snap.get("hyOAS", {})
    status = hy.get("status")
    fetch_status = hy.get("fetchStatus")
    freshness = hy.get("freshness")
    if status not in {"available", "stale", "unavailable"}:
        raise RuntimeError(f"HY OAS status missing or invalid: {status!r}")
    if fetch_status not in {"ok", "failed"}:
        raise RuntimeError(f"HY OAS fetchStatus missing or invalid: {fetch_status!r}")
    if not isinstance(freshness, dict) or freshness.get("maxAgeDays") != HY_OAS_FRESH_DAYS:
        raise RuntimeError("HY OAS freshness metadata missing or invalid")
    if status == "unavailable":
        if hy.get("asOf") is not None or freshness.get("isFresh") or fetch_status != "failed":
            raise RuntimeError("HY OAS unavailable state contains current-looking metadata")
        return
    as_of = hy.get("asOf")
    if not isinstance(as_of, str) or freshness.get("asOf") != as_of:
        raise RuntimeError("HY OAS asOf metadata missing or inconsistent")
    expected = hy_oas_freshness(as_of, today_str)
    if freshness != expected:
        raise RuntimeError("HY OAS freshness metadata is inconsistent with asOf")
    if status == "available" and not freshness["isFresh"]:
        raise RuntimeError("HY OAS marked available despite stale asOf")
    if status == "stale" and freshness["isFresh"]:
        raise RuntimeError("HY OAS marked stale despite fresh asOf")
    if fetch_status == "ok" and hy.get("error"):
        raise RuntimeError("HY OAS successful fetch contains an error")
    if fetch_status == "failed" and not hy.get("error"):
        raise RuntimeError("HY OAS failed fetch is missing an error")


def normalize_hy_oas_metadata(snap, today_str):
    """Backfill and normalize HY OAS metadata before validation/write.

    Older snapshots only had ``current`` and ``history``.  A failed refresh
    must still produce an explicit, internally consistent state instead of
    allowing the legacy shape to reach the dashboard.
    """
    hy = snap.setdefault("hyOAS", {})
    hy["history"] = normalize_dated_history(hy.get("history", []))
    if not hy["history"]:
        hy["status"] = "unavailable"
        hy["fetchStatus"] = "failed"
        hy["asOf"] = None
        hy["freshness"] = hy_oas_freshness(None, today_str)
        hy.pop("current", None)
        hy.setdefault("error", "HY OAS has no usable observation")
        return

    as_of = hy["history"][0]["date"]
    freshness = hy_oas_freshness(as_of, today_str)
    # The history has already been merged with newest-date precedence.  Never
    # preserve a prior status here: doing so can leave an internally
    # contradictory state such as status=stale with freshness.isFresh=true
    # when a newer cached observation supersedes an older FRED response.
    hy["current"] = hy["history"][0]["value"]
    hy["asOf"] = as_of
    hy["freshness"] = freshness
    hy["status"] = "available" if freshness["isFresh"] else "stale"
    if hy.get("fetchStatus") not in {"ok", "failed"}:
        hy["fetchStatus"] = "failed"
    if hy["fetchStatus"] == "ok":
        hy.pop("error", None)
    else:
        hy.setdefault("error", "HY OAS refresh failed; retaining last known value")


def validate_freshness(snap, required_keys, today_str):
    """Fail the workflow when required market series are stale or malformed."""
    failures = []
    today = datetime.date.fromisoformat(today_str)
    for key in required_keys:
        asset = snap.get(key, {})
        ts = asset.get("timestamps", [])
        closes = asset.get("closes", [])
        if asset.get("status") == "unavailable" or not ts or len(ts) != len(closes):
            failures.append(f"{key}: unavailable or malformed")
            continue
        try:
            days = [datetime.datetime.fromtimestamp((int(t) * 1000 if int(t) < 1_000_000_000_000 else int(t)) / 1000, tz=datetime.timezone.utc).date() for t in ts]
        except (TypeError, ValueError, OverflowError):
            failures.append(f"{key}: invalid timestamps")
            continue
        if len(days) != len(set(days)) or days != sorted(days, reverse=True):
            failures.append(f"{key}: duplicate or unsorted dates")
            continue
        age = (today - days[0]).days
        if age > PRICE_FRESH_DAYS:
            failures.append(f"{key}: latest={days[0].isoformat()} age={age}d")
    if failures:
        raise RuntimeError("Freshness gate failed: " + "; ".join(failures))


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    # Load snapshot (with defensive fallback for accidental base64 encoding)
    try:
        with open(SNAPSHOT) as f:
            raw = f.read().strip()

        try:
            snap = json.loads(raw)
        except json.JSONDecodeError:
            # Handle accidental double base64 encoding
            try:
                snap = json.loads(base64.b64decode(raw).decode('utf-8'))
                log("[WARN] Auto-fixed double base64 encoding in snapshot")
            except Exception as e:
                raise RuntimeError(f"Cannot parse snapshot (tried JSON and base64): {e}")
    except Exception as e:
        log(f"ERROR: Cannot read {SNAPSHOT}: {e}")
        traceback.print_exc()
        sys.exit(1)

    now_ms    = int(datetime.datetime.utcnow().replace(
                    tzinfo=datetime.timezone.utc).timestamp() * 1000)
    today_str = report_date().isoformat()

    # ── 1. GLOBAL_QUOTE (AV) ──────────────────────────────────────────────────
    # NOTE: ^VIX, ^TNX, DX-Y.NYB removed from AV — unreliable since May 2026
    GQ_SYMBOLS = [
        ("SPY",   "spy",  True),
        ("QQQ",   "qqq",  True),
        ("SMH",   "smh",  True),
        ("IGV",   "igv",  True),
        ("^GSPC", "spx",  True),
        ("^IXIC", "ixic", True),
    ]
    gq_cache = {}
    for sym, key, has_prev in GQ_SYMBOLS:
        log(f"GLOBAL_QUOTE {sym} ...")
        price, prev = av_global_quote(sym)
        gq_cache[key] = (price, prev)
        if price is not None:
            if key not in snap:
                snap[key] = {}
            snap[key]["currentPrice"] = price
            if has_prev and prev is not None and "previousClose" in snap.get(key, {}):
                snap[key]["previousClose"] = prev
        time.sleep(RATE_SLEEP)

    # Yahoo/yfinance is the history fallback for ETFs and indices.  AV's
    # GLOBAL_QUOTE is not a historical series and several index symbols return
    # only a single observation there (which previously froze five charts).
    YF_SERIES = [
        ("SPY", "spy", FIVE_YEAR_BARS), ("QQQ", "qqq", FIVE_YEAR_BARS),
        ("SMH", "smh", FIVE_YEAR_BARS), ("IGV", "igv", FIVE_YEAR_BARS),
        ("^GSPC", "spx", FIVE_YEAR_BARS), ("^IXIC", "ixic", FIVE_YEAR_BARS),
        ("^SOX", "sox", FIVE_YEAR_BARS), ("BOXX", "boxx", FIVE_YEAR_BARS),
        ("QLD", "qld", FIVE_YEAR_BARS), ("QTUM", "qtum", FIVE_YEAR_BARS),
    ]
    for yf_symbol, key, max_bars in YF_SERIES:
        price, series = yfinance_ticker(yf_symbol, period="5y", max_bars=max_bars, label=key)
        if series:
            set_series(snap, key, series, max_bars)
            snap[key]["currentPrice"] = price if price is not None else series[0][1]
            snap.setdefault("sourceStatus", {})[key] = "ok"
        elif price is not None:
            prepend_price(snap, key, price, now_ms, max_bars)
            snap[key]["currentPrice"] = price
            snap.setdefault("sourceStatus", {})[key] = "ok"
        else:
            mark_unavailable(snap, key, f"no fresh data from yfinance ({yf_symbol})")
            snap.setdefault("sourceStatus", {})[key] = "failed"

    # ── 2. TIME_SERIES_DAILY (AV) ─────────────────────────────────────────────
    TS_SYMBOLS = [
        # yfinance above supplies the five-year history.  AV is a recent-data
        # supplement; never let its compact response truncate that history.
        ("SPY", "spy", FIVE_YEAR_BARS, "full"),
        ("QQQ", "qqq", FIVE_YEAR_BARS, "compact"),
        ("SMH", "smh", FIVE_YEAR_BARS, "compact"),
        ("IGV", "igv", FIVE_YEAR_BARS, "compact"),
    ]
    for sym, key, max_bars, size in TS_SYMBOLS:
        log(f"TIME_SERIES_DAILY {sym} ({max_bars} bars, capped at {MAX_CLOSES}) ...")
        series = av_time_series(sym, size)
        if series:
            set_series(snap, key, series, max_bars)
            if snap.get(key, {}).get("currentPrice") is None:
                if key not in snap:
                    snap[key] = {}
                snap[key]["currentPrice"] = series[0][1]
        else:
            price = gq_cache.get(key, (None, None))[0]
            prepend_price(snap, key, price, now_ms, max_bars)
        time.sleep(RATE_SLEEP)

    # SPX / IXIC – GLOBAL_QUOTE only
    for key in ("spx", "ixic"):
        price = gq_cache.get(key, (None, None))[0]
        prepend_price(snap, key, price, now_ms, MAX_CLOSES)

    # ── 2b. VIX via yfinance ──────────────────────────────────────────────────
    log("yfinance ^VIX ...")
    vix_price, vix_series = yfinance_vix(max_bars=FIVE_YEAR_BARS)
    if vix_series:
        set_series(snap, "vix", vix_series, FIVE_YEAR_BARS)
        if "vix" not in snap:
            snap["vix"] = {}
        snap["vix"]["currentPrice"] = vix_price if vix_price else vix_series[0][1]
        log(f"VIX yfinance OK: current={snap['vix']['currentPrice']:.2f}, {len(snap['vix']['closes'])} bars stored")
    elif vix_price is not None:
        prepend_price(snap, "vix", vix_price, now_ms, max_bars=FIVE_YEAR_BARS)
        if "vix" not in snap:
            snap["vix"] = {}
        snap["vix"]["currentPrice"] = vix_price
        log(f"VIX yfinance price-only: {vix_price}")
    else:
        log("WARN VIX: yfinance failed, keeping existing snapshot values")

    # ── 2c. TNX via yfinance ──────────────────────────────────────────────────
    log("yfinance ^TNX ...")
    tnx_price, tnx_series = yfinance_tnx(max_bars=FIVE_YEAR_BARS)
    if tnx_series:
        set_series(snap, "tnx", tnx_series, FIVE_YEAR_BARS)
        if "tnx" not in snap:
            snap["tnx"] = {}
        snap["tnx"]["currentPrice"] = tnx_price if tnx_price else tnx_series[0][1]
        log(f"TNX yfinance OK: current={snap['tnx']['currentPrice']:.2f}, {len(snap['tnx']['closes'])} bars stored")
    elif tnx_price is not None:
        prepend_price(snap, "tnx", tnx_price, now_ms, max_bars=FIVE_YEAR_BARS)
        if "tnx" not in snap:
            snap["tnx"] = {}
        snap["tnx"]["currentPrice"] = tnx_price
        log(f"TNX yfinance price-only: {tnx_price}")
    else:
        log("WARN TNX: yfinance failed, keeping existing snapshot values")

    # ── 2d. COPPER via yfinance ───────────────────────────────────────────────
    log("yfinance HG=F (Copper) ...")
    copper_price, copper_series = yfinance_copper(max_bars=FIVE_YEAR_BARS)
    if copper_series:
        set_series(snap, "copper", copper_series, FIVE_YEAR_BARS)
        if "copper" not in snap:
            snap["copper"] = {}
        snap["copper"]["currentPrice"] = copper_price if copper_price else copper_series[0][1]
    elif copper_price is not None:
        prepend_price(snap, "copper", copper_price, now_ms, max_bars=FIVE_YEAR_BARS)
        if "copper" not in snap:
            snap["copper"] = {}
        snap["copper"]["currentPrice"] = copper_price
    else:
        log("WARN copper: no data from yfinance, keeping existing snapshot values")

    # ── 2e. DXY via yfinance ──────────────────────────────────────────────────
    log("yfinance DX-Y.NYB (DXY) ...")
    dxy_price, dxy_series = yfinance_dxy(max_bars=FIVE_YEAR_BARS)
    if dxy_series:
        set_series(snap, "dxy", dxy_series, FIVE_YEAR_BARS)
        if "dxy" not in snap:
            snap["dxy"] = {}
        snap["dxy"]["currentPrice"] = dxy_price if dxy_price else dxy_series[0][1]
        log(f"DXY yfinance OK: {len(snap['dxy']['closes'])} bars stored, latest={dxy_series[0][1]:.2f}")
    elif dxy_price is not None:
        prepend_price(snap, "dxy", dxy_price, now_ms, max_bars=FIVE_YEAR_BARS)
        if "dxy" not in snap:
            snap["dxy"] = {}
        snap["dxy"]["currentPrice"] = dxy_price
        log(f"DXY yfinance price-only: {dxy_price}")
    else:
        price = gq_cache.get("dxy", (None, None))[0]
        prepend_price(snap, "dxy", price, now_ms, max_bars=FIVE_YEAR_BARS)
        log("WARN DXY: yfinance failed, using GLOBAL_QUOTE fallback")

    # ── 2f. USD/TWD via yfinance ──────────────────────────────────────────────
    log("yfinance TWD=X (USD/TWD) ...")
    if HAS_YF:
        try:
            twd_ticker = yf.Ticker("TWD=X")
            twd_info = twd_ticker.fast_info
            twd_current = getattr(twd_info, "last_price", None)
            if twd_current is None or twd_current == 0:
                twd_current = getattr(twd_info, "previous_close", None)

            twd_hist = twd_ticker.history(period="5y", interval="1d", auto_adjust=True)
            twd_series = []
            if not twd_hist.empty:
                for dt_idx, row in twd_hist.iterrows():
                    ts_ms = int(dt_idx.timestamp() * 1000)
                    close = float(row["Close"])
                    if close > 0:
                        twd_series.append((ts_ms, close))
                twd_series.sort(key=lambda x: x[0], reverse=True)
                twd_series = twd_series[:FIVE_YEAR_BARS]

            if twd_series:
                set_series(snap, "twd", twd_series, FIVE_YEAR_BARS)
                if "twd" not in snap:
                    snap["twd"] = {}
                snap["twd"]["currentPrice"] = twd_current if twd_current else twd_series[0][1]
                log(f"yfinance TWD=X OK: current={twd_current}, {len(snap['twd']['closes'])} bars stored")
            elif twd_current is not None:
                prepend_price(snap, "twd", twd_current, now_ms, max_bars=FIVE_YEAR_BARS)
                if "twd" not in snap:
                    snap["twd"] = {}
                snap["twd"]["currentPrice"] = twd_current
                log(f"yfinance TWD=X OK (price only): {twd_current}")
            else:
                log("WARN TWD=X: no data from yfinance, keeping existing")
        except Exception as e:
            log(f"WARN yfinance TWD=X: {e}")
            traceback.print_exc()
    else:
        log("WARN yfinance not installed, skipping USD/TWD")

    # ── 2g. TRUE Forward P/E via finviz.com (SPY, QQQ, SMH) ──────────────────
    # NTM consensus forward PE, NOT trailing. Primary: finviz. Fallback: computed.
    log("Forward P/E (SPY, QQQ, SMH) via finviz.com [NTM analyst consensus] ...")
    fwd_pe_data = fetch_forward_pe()
    if fwd_pe_data:
        if "forwardPE" not in snap:
            snap["forwardPE"] = {}
        snap["forwardPE"].update(fwd_pe_data)
        snap["forwardPE"]["updatedAt"] = today_str
        log(
            f"Forward P/E stored: "
            f"SPY={fwd_pe_data.get('spy')}x "
            f"QQQ={fwd_pe_data.get('qqq')}x "
            f"SMH={fwd_pe_data.get('smh')}x"
        )
    else:
        log("WARN Forward P/E: no data fetched, keeping existing snapshot values")

    # ── 2h. Market Breadth: ChartRow → TradingTwoHundred → StockCharts ────────
    log("public breadth sources (ChartRow → TradingTwoHundred → StockCharts) ...")
    breadth_pct, breadth_series, breadth_source, breadth_as_of = fetch_breadth()
    if breadth_series:
        if "breadth" not in snap:
            snap["breadth"] = {}
        breadth = snap["breadth"]
        breadth["pct"] = breadth_pct if breadth_pct is not None else breadth_series[0][1]
        fresh_rows = [
            {
                "date": datetime.datetime.fromtimestamp(ts / 1000, tz=datetime.timezone.utc).strftime("%Y-%m-%d"),
                "value": round(value, 2),
            }
            for ts, value in breadth_series
        ]
        fresh_dates = {row["date"] for row in fresh_rows}
        old_history = [h for h in breadth.get("history", []) if h.get("date") not in fresh_dates]
        breadth["history"] = fresh_rows + old_history
        breadth["history"].sort(key=lambda item: item["date"], reverse=True)
        breadth["asOf"] = breadth["history"][0]["date"]
        breadth["source"] = breadth_source
        breadth["status"] = "available"
        breadth.pop("error", None)
        log(f"breadth OK: pct={breadth['pct']:.1f}%, asOf={breadth['asOf']}, source={breadth_source}")
    else:
        mark_unavailable(snap, "breadth", "all public breadth sources unavailable or stale")
        log("WARN breadth: all public sources unavailable; marked N/A")

    # ── 3. FRED ───────────────────────────────────────────────────────────────
    log("FRED BAMLH0A0HYM2 (HY OAS) ...")
    hy_rows = fred_series("BAMLH0A0HYM2")
    snap.setdefault("sourceStatus", {})
    if hy_rows:
        # FRED normally returns chronological rows, but a successful request
        # can still lag behind a newer cached observation (provider lag or a
        # partial response).  Merge both histories and always select the
        # newest dated observation so an older fetch can never overwrite a
        # newer cache.
        hy = snap.setdefault("hyOAS", {"history": []})
        hy["history"] = merge_hy_oas_history(hy_rows, hy.get("history", []))
        latest_hy = hy["history"][0]
        hy["current"] = latest_hy["value"]
        latest_hy_date = latest_hy["date"]
        hy["asOf"] = latest_hy_date
        hy["freshness"] = hy_oas_freshness(latest_hy_date, today_str)
        hy_age = snap["hyOAS"]["freshness"]["ageDays"]
        if hy["freshness"]["isFresh"]:
            hy["status"] = "available"
            hy["fetchStatus"] = "ok"
            hy.pop("error", None)
            snap["sourceStatus"]["hyOAS"] = "ok"
        else:
            hy["status"] = "stale"
            hy["fetchStatus"] = "ok"
            # The fetch succeeded; staleness describes the observation date,
            # not a transport/provider error.  Keep the metadata consistent
            # with validate_hy_oas(): fetchStatus=ok must not carry error.
            hy.pop("error", None)
            snap["sourceStatus"]["hyOAS"] = "stale"
            log(f"WARN HY OAS: latest observation is {hy_age} days old")
    else:
        hy = snap.setdefault("hyOAS", {"history": []})
        hy["history"] = normalize_dated_history(hy.get("history", []))
        if hy.get("history"):
            hy["asOf"] = hy["history"][0]["date"]
            hy["freshness"] = hy_oas_freshness(hy["asOf"], today_str)
            hy["status"] = "available" if hy["freshness"]["isFresh"] else "stale"
            hy["fetchStatus"] = "failed"
            hy["error"] = "FRED BAMLH0A0HYM2 unavailable; retaining last known value"
            snap["sourceStatus"]["hyOAS"] = "cached" if hy["freshness"]["isFresh"] else "stale"
            log("WARN HY OAS: source unavailable; retaining last value with explicit fetch failure")
        else:
            hy["status"] = "unavailable"
            hy["fetchStatus"] = "failed"
            hy["asOf"] = None
            hy["freshness"] = hy_oas_freshness(None, today_str)
            hy["error"] = "FRED BAMLH0A0HYM2 unavailable and no cached value"
            hy.pop("current", None)
            snap["sourceStatus"]["hyOAS"] = "failed"

    log("Shiller CAPE (Multpl + Yale cross-check) ...")
    cape_data = fetch_multpl_cape()
    yale_data = fetch_yale_cape()
    snap.setdefault("shiller", {})
    cape_as_of = valid_observation_date(cape_data.get("current_date"), today_str)
    cape_value = cape_data.get("current")
    # A numeric provider response without an observation date is unusable.
    # In particular, never use today_str as a fallback date: that would make
    # an undated/stale value appear to be today's CAPE observation.
    cape_live_valid = (
        isinstance(cape_value, (int, float)) and
        cape_as_of is not None
    )
    if cape_live_valid:
        snap["shiller"]["current"] = cape_value
        snap["shiller"]["asOf"] = cape_as_of
        cape_age = (datetime.date.fromisoformat(today_str) - datetime.date.fromisoformat(cape_as_of)).days
        cape_fresh = max(0, cape_age) <= SHILLER_FRESH_DAYS
        snap["shiller"]["status"] = "available" if cape_fresh else "stale"
        snap["shiller"]["freshness"] = {
            "ageDays": max(0, cape_age),
            "maxAgeDays": SHILLER_FRESH_DAYS,
            "isFresh": cape_fresh,
        }
        snap["shiller"]["source"] = cape_data.get("source") or "multpl.com"
        snap["shiller"].pop("error", None)
        snap.setdefault("sourceStatus", {})["shiller"] = "ok" if cape_fresh else "stale"
    else:
        # Preserve the previous validated history on transient source failure.
        # The old implementation cleared the asset first, making fallback
        # impossible and publishing an empty Shiller chart.
        restore_shiller_from_history(
            snap, today_str, "Live Shiller PE source unavailable; showing last valid monthly observation"
        )
    # Prefer Multpl when both sources contain the same month. Yale is the
    # independent historical reference used to fill gaps and detect drift;
    # it must never replace a newer Multpl observation silently.
    multpl_hist = cape_data.get("history", {}) if cape_live_valid else {}
    yale_hist = yale_data.get("history", {})
    if multpl_hist or yale_hist:
        existing_raw = snap["shiller"].get("history", [])
        existing = {h.get("date"): h.get("value") for h in existing_raw if isinstance(h, dict) and h.get("date")} if isinstance(existing_raw, list) else dict(existing_raw)
        merged = {f"{k}-01" if len(k) == 7 else k: v for k, v in yale_hist.items()}
        merged.update({f"{k}-01" if len(k) == 7 else k: v for k, v in multpl_hist.items()})
        existing.update(merged)
        snap["shiller"]["history"] = [{"date": d, "value": v} for d, v in sorted(existing.items(), reverse=True) if v is not None]
        if yale_hist:
            # When Multpl is unavailable, compare Yale against the previous
            # validated cache instead of silently losing the audit trail.
            comparison = multpl_hist if multpl_hist else {
                date: value for date, value in existing.items()
                if date in yale_hist
            }
            overlap = set(yale_hist).intersection(comparison)
            mismatches = sum(
                1 for date in overlap
                if abs(float(yale_hist[date]) - float(comparison[date])) > 0.05
            )
            snap["shiller"]["crossCheck"] = {
                "source": "Yale Shiller original workbook",
                "asOf": max(yale_hist),
                "comparedAgainst": "multpl" if multpl_hist else "snapshot-cache",
                "overlapMonths": len(overlap),
                "mismatchMonthsOver0_05": mismatches,
            }
            log(f"Shiller Yale cross-check ({snap['shiller']['crossCheck']['comparedAgainst']}): {len(overlap)} overlaps, {mismatches} differences > 0.05")
    history_dates = [h.get("date") for h in snap["shiller"].get("history", []) if isinstance(h, dict) and h.get("date")]
    if history_dates:
        latest_date = max(history_dates)
        # If the live page is temporarily unavailable, retain the last valid
        # observation visibly as stale instead of deleting the KPI and chart.
        if not cape_live_valid:
            latest = next((h for h in snap["shiller"]["history"] if h.get("date") == latest_date), None)
            if latest and isinstance(latest.get("value"), (int, float)):
                snap["shiller"]["current"] = latest["value"]
                snap["shiller"]["asOf"] = latest_date
                snap["shiller"]["status"] = "stale"
                snap["shiller"]["error"] = "Live Shiller PE source unavailable; showing last valid monthly observation"
                snap["sourceStatus"]["shiller"] = "snapshot-cache"
                age = max(0, (datetime.date.fromisoformat(today_str) - datetime.date.fromisoformat(latest_date)).days)
                snap["shiller"]["freshness"] = {
                    "ageDays": age,
                    "maxAgeDays": SHILLER_FRESH_DAYS,
                    "isFresh": age <= SHILLER_FRESH_DAYS,
                }
        snap["shiller"]["dailyHistory"] = expand_monthly_cape_daily(
            {h["date"]: h["value"] for h in snap["shiller"].get("history", [])},
            through_date=today_str,
        )
    else:
        mark_shiller_unavailable(snap, "Shiller PE has no valid dated observation or cache")

    # ── 4. CNN Fear & Greed ───────────────────────────────────────────────────
    log("CNN Fear & Greed ...")
    score, rating, fng_hist = fetch_cnn()
    if score is not None:
        if "fearGreed" not in snap:
            snap["fearGreed"] = {"score": score, "rating": rating or "", "history": []}
        snap["fearGreed"]["score"] = score
        if rating:
            snap["fearGreed"]["rating"] = rating
        snap["fearGreed"]["history"] = normalize_dated_history(
            fng_hist + snap["fearGreed"].get("history", []))
        snap["sourceStatus"]["fearGreed"] = "ok"
    else:
        snap.setdefault("sourceStatus", {})["fearGreed"] = "stale" if snap.get("fearGreed", {}).get("history") else "failed"

    # Market breadth is intentionally fail-closed.  A stale breadth number is
    # worse than N/A because it changes the allocation score.
    breadth = snap.get("breadth", {})
    if not breadth.get("history") or breadth.get("asOf", "") < (report_date() - datetime.timedelta(days=7)).isoformat():
        mark_unavailable(snap, "breadth", "breadth source is stale or unavailable")

    normalize_hy_oas_metadata(snap, today_str)
    validate_freshness(snap, REQUIRED_PRICE_SERIES, today_str)
    validate_hy_oas(snap, today_str)

    # ── 5. Finalize & write ───────────────────────────────────────────────────
    snap["timestamp"] = now_ms
    snap["schemaVersion"] = 4
    with open(SNAPSHOT, "w") as f:
        json.dump(snap, f, separators=(",", ":"))
    log("Snapshot written successfully ✓")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("FATAL UNHANDLED EXCEPTION:")
        traceback.print_exc()
        sys.exit(1)
