#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OPEN MARKET WEATHER OBSERVATORY // HYBRID MACRO & CRYPTO
Version: 3.8.1 (stdlib only)

Changes in 3.8.1 (on top of 3.8.0):
  - Storm floor is a continuous ramp instead of peak * 0.75. Below STORM_FLOOR_START (40)
    there is no floor, at a peak of 100 the floor is STORM_FLOOR_AT_MAX (75). Moderate
    volatility (e.g. VIX ~25) no longer lifts the composite; acute shocks still do.
    Applies to the composite and to the equity regime.
  - The crypto pillar only counts with CRYPTO_FLOOR_SHARE (0.8) of its floor, so a BTC crash
    alone tops out at 60 (rain) instead of 75 (systemic shock). The grid bot PAUSE logic still
    uses the full crypto score.
  - weather.txt / dashboard: "Wiki Z" is shown without the sigma sign, which was rendered as
    mojibake when the text file was served without a UTF-8 charset.
  - history.csv gets three new columns: composite_weighted, storm_floor, equity. An existing
    file with the old header is migrated once (new columns stay empty for old rows).

Changes in 3.8.0 (on top of 3.7.3):
  - Short volume pillar: averages up to the last 3 valid FINRA Reg SHO trading days so
    single-day OPEX/rebalance hedging spikes do not distort the weekend/Monday signal.
    Stores the raw newest day as spy_short_volume_latest for diagnostics.
  - Dollar liquidity pillar: asymmetric TGA flow scoring. Rising TGA (draining reserves)
    scales cleanly above a routine noise deadzone; falling TGA (adding reserves) only flags
    extreme churn softly so routine mid-month tax dates do not peg the gauge at 100.
  - Separate equity_regime & tactical_posture.equity_dip_buying (excluding crypto_leverage)
    so elevated crypto DVOL does not obscure pure equity/macro ETF conditions.

Changes in 3.7.3 (on top of 3.7.2):
  - A missing markPx/prevDayPx from Hyperliquid only switches the BTC price shock off.
  - The middle time label of the history chart comes from the time axis.
  - FRAGILITY_WIDGET is markup only. The script is fragility.js (same folder as index.html).

Changes in 3.7.2:
  - BTC price shock: a 24h drop of more than SHOCK_FREE_DROP_PCT lifts the crypto pillar, up to
    100 at SHOCK_FULL_DROP_PCT. Only drops count. Switch off with OMW_PRICE_SHOCK=0.
  - The storm floor uses market volatility, the crypto pillar and swap line stress (not the
    Treasury cash part of the dollar liquidity pillar).
  - 7-day history chart and table on the dashboard, link to history.csv.

Changes in 3.7.0:
  - Storm floor: composite = max(weighted average, floor from the strongest acute input).
  - Equity panic trigger: market volatility score >= 65 (stay until < 58) pauses grid bots.
  - Crypto pillar keeps at least 85 % of the stronger of funding stress and DVOL stress.

Notes on history.csv:
  - The composite column is not comparable before and after 3.7.0, 3.8.0 and 3.8.1.
  - Since 3.8.0 spy_svr holds the 3-day average, not the single newest day.

Optional environment variables:
  OMW_CONTACT                  Contact for the User-Agent sent to SEC EDGAR and Wikimedia.
  OMW_BASE_URL                 Public URL of the deployment (previous state, links).
  OMW_REPO_URL                 Link to the repository shown on the dashboard.
  OMW_VALID_FOR_HOURS          How long a result is valid (default 2.5).
  OMW_STATE_MAX_AGE_HOURS      Previous state older than this is ignored (default 4).
  OMW_RECOVERY_CONFIRMATIONS   Runs in a row needed to step the grid status down (default 2).
  OMW_COLD_START_STATUS        Grid status assumed without a recent state (default CAUTION).
  OMW_PRICE_SHOCK              "0" switches the BTC price shock off.
"""

import csv
import html as html_lib
import io
import json
import math
import os
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional


def utc_now():
    return datetime.now(timezone.utc)


def iso_utc(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def log(level, source, message):
    print(f"[{iso_utc(utc_now())}] [{level}] [{source}] {message}", flush=True)


def env_number(name, default, cast=float, minimum=None):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = cast(raw)
    except ValueError:
        log("WARN", "CONFIG", f"{name}={raw!r} is not a valid number, using {default}")
        return default
    if minimum is not None and value < minimum:
        log("WARN", "CONFIG", f"{name}={raw!r} is below {minimum}, using {minimum}")
        return minimum
    return value


VERSION = "3.8.1"
SCHEMA_VERSION = 1
BASE_URL = os.environ.get("OMW_BASE_URL", "https://omw.hartmut-nese.workers.dev").rstrip("/")
REPO_URL = os.environ.get("OMW_REPO_URL", "https://github.com/hartmutnese-stack/OMW-detailed")
CONTACT = os.environ.get("OMW_CONTACT", "admin@marktwetter.org")
VALID_FOR_HOURS = env_number("OMW_VALID_FOR_HOURS", 2.5, float, 0.1)
STATE_MAX_AGE_HOURS = env_number("OMW_STATE_MAX_AGE_HOURS", 4.0, float, 0.1)
RECOVERY_CONFIRMATIONS = env_number("OMW_RECOVERY_CONFIRMATIONS", 2, int, 1)
MAX_JSON_BYTES = 5_000_000

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}
COMPLIANT_HEADERS = {"User-Agent": f"MarketWeatherObservatory/{VERSION} ({CONTACT})"}

FUNDING_BASELINE_APR = 10.95
SWAP_NOISE_B = 1.0

SHORT_VOLUME_SMOOTH_DAYS = 3
TGA_DRAIN_DEADZONE_B = 15.0
TGA_DRAIN_SLOPE = 0.85

PRICE_SHOCK_ENABLED = os.environ.get("OMW_PRICE_SHOCK", "1").strip() != "0"
SHOCK_FREE_DROP_PCT = 2.0
SHOCK_FULL_DROP_PCT = 10.0

# Storm floor ramp: no floor below STORM_FLOOR_START, STORM_FLOOR_AT_MAX at an input of 100
STORM_FLOOR_START = 40.0
STORM_FLOOR_AT_MAX = 75.0
CRYPTO_FLOOR_SHARE = 0.8

PAUSE_ENTER = 65.0
PAUSE_STAY = 58.0
CALM_ENTER = {"composite": 35.0, "vix": 20.0, "crypto": 40.0}
CALM_RETURN = {"composite": 28.0, "vix": 18.5, "crypto": 35.0}

GRID_SEVERITY = {"ACTIVE": 0, "CAUTION": 1, "PAUSED": 2}
GRID_COLORS = {"ACTIVE": "#00ff66", "CAUTION": "#ffcc00", "PAUSED": "#ff0033"}
_cold = os.environ.get("OMW_COLD_START_STATUS", "CAUTION").strip().upper()
COLD_START_STATUS = _cold if _cold in GRID_SEVERITY else "CAUTION"

MAX_AGE_DAYS = {"yahoo": 5, "finra": 5, "tga": 6}
WIKI_MIN_BASELINE_AVG = 20.0
WIKI_MIN_BASELINE_DAYS = 18
WIKI_MIN_RECENT_DAYS = 5

HISTORY_FILE = "history.csv"
HISTORY_HEADER = [
    "timestamp", "composite", "vix", "move", "btc_funding", "dvol", "spy_svr",
    "tga_bal", "tga_flow", "swaps_b", "sec_8k", "wiki_z", "cbp_wait",
    "composite_weighted", "storm_floor", "equity",
]

WEIGHTS = {
    "market_volatility": 0.20,
    "crypto_leverage": 0.20,
    "short_volume": 0.15,
    "dollar_liquidity": 0.20,
    "credit_stress": 0.15,
    "odds_and_ends": 0.10,
}

# Normalized weights across non-crypto pillars for pure equity/macro ETF observation
EQUITY_WEIGHTS = {
    "market_volatility": 0.25,
    "short_volume": 0.1875,
    "dollar_liquidity": 0.25,
    "credit_stress": 0.1875,
    "odds_and_ends": 0.125,
}

LEGACY_KEYS = {
    "market_implied": "market_volatility",
    "crypto_247": "crypto_leverage",
    "dark_pool_finra": "short_volume",
    "liquidity_plumbing": "dollar_liquidity",
    "credit_statutory": "credit_stress",
    "cognitive_physical": "odds_and_ends",
}

FALLBACK_PARTS = {
    "market_volatility": [("fallback", "yahoo")],
    "crypto_leverage": [("hl_fallback", "hyperliquid"), ("dvol_fallback", "deribit")],
    "short_volume": [("fallback", "finra")],
    "dollar_liquidity": [("tga_fallback", "tga"), ("swaps_fallback", "ny_fed")],
    "credit_stress": [("fallback", "sec")],
    "odds_and_ends": [("wiki_fallback", "wikipedia"), ("cbp_fallback", "cbp")],
}

QUALITY_PENALTIES = {
    "yahoo": 25, "hyperliquid": 25, "deribit": 25,
    "tga": 15, "ny_fed": 15, "finra": 10, "sec": 10,
    "wikipedia": 5, "cbp": 5,
}


# ==============================================================================
# HELPERS
# ==============================================================================
def clamp(value, lo=0, hi=100):
    return max(lo, min(hi, value))


def to_float(x):
    if x is None or isinstance(x, bool):
        return None
    try:
        return float(str(x).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def dig(obj, *path, default=None):
    for key in path:
        try:
            obj = obj[key]
        except (KeyError, IndexError, TypeError):
            return default
    return obj


def find_list(obj, key):
    if isinstance(obj, dict):
        if isinstance(obj.get(key), list):
            return obj[key]
        children = obj.values()
    elif isinstance(obj, list):
        children = obj
    else:
        return None
    for child in children:
        found = find_list(child, key)
        if found is not None:
            return found
    return None


def parse_date(value):
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


@dataclass
class FetchResult:
    data: object = None
    ok: bool = False
    status_code: Optional[int] = None
    error_type: Optional[str] = None
    error_message: Optional[str] = None


def fetch_json(url, source, timeout=10, headers=None, data=None, retries=1):
    req_headers = headers or DEFAULT_HEADERS
    last = FetchResult(error_type="UNKNOWN")
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                raw = response.read(MAX_JSON_BYTES + 1)
                if len(raw) > MAX_JSON_BYTES:
                    last = FetchResult(status_code=status, error_type="RESPONSE_TOO_LARGE",
                                       error_message="JSON response exceeds limit")
                else:
                    try:
                        return FetchResult(data=json.loads(raw.decode("utf-8")), ok=True,
                                           status_code=status)
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        last = FetchResult(status_code=status, error_type="INVALID_JSON",
                                           error_message=str(exc))
        except urllib.error.HTTPError as exc:
            err = "HTTP_429" if exc.code == 429 else ("HTTP_5XX" if exc.code >= 500 else f"HTTP_{exc.code}")
            last = FetchResult(status_code=exc.code, error_type=err, error_message=str(exc))
            if exc.code < 500 and exc.code != 429:
                break
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            err = "TIMEOUT" if "timed out" in str(reason).lower() else "NETWORK_ERROR"
            last = FetchResult(error_type=err, error_message=str(reason))
        except TimeoutError as exc:
            last = FetchResult(error_type="TIMEOUT", error_message=str(exc))
        except Exception as exc:
            last = FetchResult(error_type="NETWORK_ERROR", error_message=str(exc))
        if attempt < retries:
            time.sleep(1.5 * (2 ** attempt))
    log("WARN", source, f"{last.error_type}: {last.error_message or 'request failed'}")
    return last


def health(status="OK", error_type=None, detail=None):
    item = {"status": status}
    if error_type:
        item["error_type"] = error_type
    if detail:
        item["detail"] = detail
    return item


# ==============================================================================
# PILLARS
# ==============================================================================
def yahoo_last_price(ticker):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=5d"
    result = fetch_json(url, "YAHOO")
    if not result.ok:
        return None, result.error_type, None
    meta = dig(result.data, "chart", "result", 0, "meta")
    price = to_float(dig(meta, "regularMarketPrice"))
    if price is None:
        log("WARN", "YAHOO", f"{ticker}: response has no regularMarketPrice")
        return None, "INVALID_RESPONSE", None
    quote_ts = to_float(dig(meta, "regularMarketTime"))
    age = (utc_now().timestamp() - quote_ts) / 86400.0 if quote_ts else None
    return price, None, age


def get_market_volatility(feed_health):
    vix, vix_err, vix_age = yahoo_last_price("%5EVIX")
    move, move_err, move_age = yahoo_last_price("%5EMOVE")
    vix_fallback = vix is None
    move_fallback = move is None
    fallback = vix_fallback or move_fallback
    if vix_fallback:
        vix = 16.5
    if move_fallback:
        move = 95.0

    ages = [a for a in (vix_age, move_age) if a is not None]
    oldest = max(ages) if ages else None
    if fallback:
        missing = [name for name, flag in (("VIX", vix_fallback), ("MOVE", move_fallback)) if flag]
        detail = f"partial fallback ({', '.join(missing)})" if len(missing) == 1 else None
        feed_health["yahoo"] = health("FALLBACK", vix_err or move_err, detail)
    elif oldest is not None and oldest > MAX_AGE_DAYS["yahoo"]:
        feed_health["yahoo"] = health("STALE", None, f"oldest quote is {oldest:.1f} days old")
    else:
        feed_health["yahoo"] = health("OK")

    vix_score = clamp(int((vix - 12) * (100 / 23)))
    move_score = clamp(int((move - 70) * (100 / 80)))
    return {
        "score": int(vix_score * 0.5 + move_score * 0.5),
        "vix": round(vix, 2),
        "move_index": round(move, 2),
        "fallback": fallback,
        "vix_fallback": vix_fallback,
        "move_fallback": move_fallback,
    }


def funding_stress(apr):
    dev = apr - FUNDING_BASELINE_APR
    limit, steep = (14.0, 3.0) if dev >= 0 else (18.0, 3.5)
    d = abs(dev)
    return clamp(int(8 + min(d, limit) * 1.2 + max(0.0, d - limit) * steep))


def price_shock_stress(change_pct):
    """Only drops count. SHOCK_FREE_DROP_PCT -> 0, SHOCK_FULL_DROP_PCT -> 100."""
    if change_pct is None:
        return 0
    drop = max(0.0, -change_pct)
    span = SHOCK_FULL_DROP_PCT - SHOCK_FREE_DROP_PCT
    return clamp(int((drop - SHOCK_FREE_DROP_PCT) * 100 / span))


def btc_day_change(ctx):
    """24h change in percent from markPx and prevDayPx, or None. A missing price only switches
    the price shock off. It never invalidates funding or open interest."""
    try:
        mark, prev_px = float(ctx["markPx"]), float(ctx["prevDayPx"])
    except (TypeError, KeyError, ValueError):
        log("WARN", "HYPERLIQUID", "markPx/prevDayPx missing, BTC price shock off for this run")
        return None
    if mark <= 0 or prev_px <= 0:
        log("WARN", "HYPERLIQUID", "non-positive BTC price, BTC price shock off for this run")
        return None
    return round((mark / prev_px - 1) * 100, 2)


def get_crypto_leverage(feed_health):
    funding_apr, oi_mil, dvol, btc_change = FUNDING_BASELINE_APR, 0.0, 52.0, None
    hl_fallback = dvol_fallback = True

    payload = json.dumps({"type": "metaAndAssetCtxs"}).encode("utf-8")
    hr = fetch_json(
        "https://api.hyperliquid.xyz/info", "HYPERLIQUID", timeout=6,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        data=payload,
    )
    hl_error = hr.error_type
    if hr.ok:
        try:
            universe, ctxs = hr.data[0]["universe"], hr.data[1]
            idx = next(i for i, c in enumerate(universe) if c.get("name") == "BTC")
            ctx = ctxs[idx]
            funding = round(float(ctx["funding"]) * 24 * 365 * 100, 1)
            oi = round(float(ctx["openInterest"]) * float(ctx["oraclePx"]) / 1_000_000, 1)
            funding_apr, oi_mil, hl_fallback, hl_error = funding, oi, False, None
            if PRICE_SHOCK_ENABLED:
                btc_change = btc_day_change(ctx)
        except (TypeError, KeyError, IndexError, StopIteration, ValueError, AttributeError):
            hl_error = "INVALID_RESPONSE"
            log("WARN", "HYPERLIQUID", "response not usable, using fallback funding")
    feed_health["hyperliquid"] = health("FALLBACK" if hl_fallback else "OK", hl_error)

    dr = fetch_json(
        "https://www.deribit.com/api/v2/public/get_index_price?index_name=btcdvol_usdc",
        "DERIBIT", timeout=6,
    )
    value = to_float(dig(dr.data, "result", "index_price")) if dr.ok else None
    dvol_error = dr.error_type
    if value is not None:
        dvol, dvol_fallback, dvol_error = round(value, 1), False, None
    elif dr.ok:
        dvol_error = "INVALID_RESPONSE"
        log("WARN", "DERIBIT", "response has no index_price, using fallback DVOL")
    feed_health["deribit"] = health("FALLBACK" if dvol_fallback else "OK", dvol_error)

    f_stress = funding_stress(funding_apr)
    v_stress = clamp(int((dvol - 42.0) * (100 / 38)))
    shock = price_shock_stress(btc_change)
    crypto_score = max(int(f_stress * 0.6 + v_stress * 0.4), int(max(f_stress, v_stress) * 0.85), shock)
    return {
        "score": crypto_score,
        "btc_funding_apr": funding_apr,
        "btc_oi_mil": oi_mil,
        "btc_24h_change_pct": btc_change,
        "dvol_index": dvol,
        "funding_stress": f_stress,
        "dvol_stress": v_stress,
        "price_shock_stress": shock,
        "fallback": hl_fallback or dvol_fallback,
        "hl_fallback": hl_fallback,
        "dvol_fallback": dvol_fallback,
    }


def short_volume_score(ratio):
    return clamp(int((ratio - 46.4) * 5))


def finra_spy_ratio(date_str):
    url = f"https://cdn.finra.org/equity/regsho/daily/CNMSshvol{date_str}.txt"
    try:
        req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
        with urllib.request.urlopen(req, timeout=8) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="ignore")
                if "|SPY|" not in line:
                    continue
                parts = line.strip().split("|")
                if len(parts) >= 5 and parts[1] == "SPY":
                    try:
                        short_vol, total_vol = float(parts[2]), float(parts[4])
                    except ValueError:
                        continue
                    if total_vol > 0:
                        return round(short_vol / total_vol * 100, 1), "OK"
        return None, "MISSING"
    except urllib.error.HTTPError as exc:
        return None, ("MISSING" if exc.code in (403, 404) else "ERROR")
    except Exception:
        return None, "ERROR"


def get_short_volume(feed_health):
    today = utc_now()
    consecutive_errors = 0
    samples = []  # (age_days, date_str, ratio)

    # Check up to 12 calendar days back so holiday weekends still yield 3 trading days
    for i in range(12):
        day = today - timedelta(days=i)
        date_str = day.strftime("%Y%m%d")
        ratio, state = finra_spy_ratio(date_str)
        if state == "ERROR":
            consecutive_errors += 1
            if consecutive_errors >= 3:
                break
            continue
        consecutive_errors = 0
        if ratio is not None:
            samples.append((i, date_str, ratio))
            if len(samples) >= SHORT_VOLUME_SMOOTH_DAYS:
                break

    if samples:
        newest_age, latest_date, latest_ratio = samples[0]
        avg_ratio = round(sum(r for _, _, r in samples) / len(samples), 1)
        if newest_age > MAX_AGE_DAYS["finra"]:
            feed_health["finra"] = health("STALE", None, f"newest file is {newest_age} days old")
        else:
            feed_health["finra"] = health("OK")
        return {
            "score": short_volume_score(avg_ratio),
            "spy_short_volume_ratio": avg_ratio,
            "spy_short_volume_latest": latest_ratio,
            "spy_short_volume_days": len(samples),
            "report_date": latest_date,
            "fallback": False,
        }

    error = "NETWORK_ERROR" if consecutive_errors >= 3 else "NO_RECENT_FILE"
    log("WARN", "FINRA", f"{error}: no usable Reg SHO file, using fallback ratio")
    feed_health["finra"] = health("FALLBACK", error)
    return {
        "score": short_volume_score(49.0),
        "spy_short_volume_ratio": 49.0,
        "spy_short_volume_latest": 49.0,
        "spy_short_volume_days": 0,
        "report_date": "Fallback",
        "fallback": True,
    }


def tga_stress(tga_change):
    """Penalize liquidity drains (rising TGA) above routine noise; treat falling TGA softly."""
    if tga_change > 0:
        return clamp(int(max(0.0, tga_change - TGA_DRAIN_DEADZONE_B) * TGA_DRAIN_SLOPE))
    # Falling TGA adds bank reserves; only flag extreme operational churn softly
    return clamp(int(max(0.0, abs(tga_change) - 40.0) * 0.35), 0, 30)


def get_dollar_liquidity(feed_health):
    tga_url = (
        "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/dts/"
        "operating_cash_balance?filter=account_type:eq:Treasury%20General%20Account%20(TGA)"
        "%20Closing%20Balance&sort=-record_date&page%5Bsize%5D=10"
    )
    tr = fetch_json(tga_url, "TGA")
    rows = dig(tr.data, "data", default=[]) if tr.ok else []
    if not isinstance(rows, list):
        rows = []

    seen_dates = set()
    entries = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        val = to_float(row.get("open_today_bal"))
        if val is None:
            val = to_float(row.get("close_today_bal"))
        if val is None:
            continue
        rec_date = parse_date(row.get("record_date"))
        if rec_date is not None:
            if rec_date in seen_dates:
                continue
            seen_dates.add(rec_date)
        entries.append((rec_date, val))

    if entries and all(d is not None for d, _ in entries):
        entries.sort(key=lambda item: item[0], reverse=True)

    tga_bal, tga_change, tga_score, tga_fallback = 850.0, 0.0, 15, True
    latest_date = entries[0][0] if entries else None
    tga_flow_days = None
    if len(entries) >= 2:
        latest_date, latest = entries[0]
        prev_date, prev = entries[min(4, len(entries) - 1)]
        if latest_date is None or prev_date is None or latest_date != prev_date:
            tga_bal = latest / 1000.0
            tga_change = (latest - prev) / 1000.0
            tga_score = tga_stress(tga_change)
            tga_fallback = False
            if latest_date is not None and prev_date is not None:
                tga_flow_days = (latest_date - prev_date).days

    if tga_fallback:
        feed_health["tga"] = health("FALLBACK", tr.error_type or "INVALID_RESPONSE")
    else:
        age = (utc_now().date() - latest_date).days if latest_date else None
        if age is not None and age > MAX_AGE_DAYS["tga"]:
            feed_health["tga"] = health("STALE", None, f"latest record is {age} days old")
        else:
            feed_health["tga"] = health("OK")

    sr = fetch_json("https://markets.newyorkfed.org/api/fxs/all/latest.json", "NY_FED")
    operations = find_list(sr.data, "operations") if sr.ok else None
    swap_b, swaps_fallback = 0.0, True
    if operations is not None:
        swaps_fallback = False
        for op in operations:
            amount = to_float(op.get("amount")) if isinstance(op, dict) else None
            if amount is not None:
                swap_b += amount / 1_000_000_000.0
    feed_health["ny_fed"] = health(
        "FALLBACK" if swaps_fallback else "OK",
        (sr.error_type or "INVALID_RESPONSE") if swaps_fallback else None,
    )

    swap_score = clamp(int(swap_b * 10))
    return {
        "score": int(tga_score * 0.7 + swap_score * 0.3),
        "swap_score": swap_score,
        "tga_billions": round(tga_bal, 1),
        "tga_5d_flow": round(tga_change, 1),
        "tga_flow_days": tga_flow_days,
        "swaps_billions": round(swap_b, 2),
        "fallback": tga_fallback or swaps_fallback,
        "tga_fallback": tga_fallback,
        "swaps_fallback": swaps_fallback,
    }


def credit_score_from_count(count):
    return clamp(int((count - 6.8) * 4.4), 5, 100)


def count_confirmed_item_204(hits):
    if not isinstance(hits, list):
        return None
    adsh_seen = set()
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        src = hit.get("_source")
        if not isinstance(src, dict):
            continue
        items = src.get("items")
        if not isinstance(items, list) or "2.04" not in items:
            continue
        adsh = src.get("adsh") or str(hit.get("_id", "")).split(":", 1)[0]
        if adsh:
            adsh_seen.add(adsh)
    return len(adsh_seen)


def get_credit_stress(feed_health):
    today = utc_now()
    start = (today - timedelta(days=14)).strftime("%Y-%m-%d")
    end = today.strftime("%Y-%m-%d")
    url = (
        "https://efts.sec.gov/LATEST/search-index?q=%22Item+2.04%22&forms=8-K"
        f"&dateRange=custom&startdt={start}&enddt={end}"
    )
    result = fetch_json(url, "SEC", timeout=8, headers=COMPLIANT_HEADERS)
    total = dig(result.data, "hits", "total") if result.ok else None
    if isinstance(total, dict):
        total = total.get("value")
    valid = isinstance(total, int) and not isinstance(total, bool)
    count = total if valid else 11
    hits = dig(result.data, "hits", "hits") if valid else None
    confirmed_204 = count_confirmed_item_204(hits) if valid else None
    page_complete = bool(valid and isinstance(hits, list) and len(hits) >= count)
    feed_health["sec"] = health(
        "OK" if valid else "FALLBACK",
        None if valid else (result.error_type or "INVALID_RESPONSE"),
    )
    return {
        "score": credit_score_from_count(count),
        "sec_8k_filings": count,
        "sec_8k_item_204": confirmed_204,
        "sec_8k_item_204_complete": page_complete,
        "fallback": not valid,
    }


WIKI_ARTICLES = [
    "Bank_run", "Credit_default_swap", "Circuit_breaker_(stock_market)",
    "Force_majeure", "Bail-in", "Insolvency",
]


def wikipedia_zscore(article, start, end):
    url = (
        "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia.org/"
        f"all-access/user/{article}/daily/{start.strftime('%Y%m%d')}/{end.strftime('%Y%m%d')}"
    )
    result = fetch_json(url, "WIKIPEDIA", timeout=5, headers=COMPLIANT_HEADERS)
    if not result.ok:
        log("WARN", "WIKIPEDIA", f"{article}: fetch failed ({result.error_type})")
        return None
    items = dig(result.data, "items")
    if not isinstance(items, list) or not items:
        log("WARN", "WIKIPEDIA", f"{article}: response has no observations")
        return None

    by_day = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        stamp = str(item.get("timestamp", ""))[:8]
        views = to_float(item.get("views"))
        if len(stamp) == 8 and views is not None:
            by_day[stamp] = views
    n_days = (end - start).days + 1
    if n_days < 21:
        log("WARN", "WIKIPEDIA", f"{article}: window has only {n_days} days (needs 21)")
        return None
    series = [by_day.get((start + timedelta(days=i)).strftime("%Y%m%d")) for i in range(n_days)]
    days_with_data = sum(1 for v in series if v is not None)

    baseline_all, recent_all = series[:-7], series[-7:]
    zero_filled_avg = sum(v or 0.0 for v in baseline_all) / len(baseline_all)
    if zero_filled_avg < WIKI_MIN_BASELINE_AVG:
        log("WARN", "WIKIPEDIA",
            f"{article}: low traffic ({zero_filled_avg:.1f} views/day, {days_with_data}/{n_days} days), skipped")
        return None

    baseline = [v for v in baseline_all if v is not None]
    recent = [v for v in recent_all if v is not None]
    if len(baseline) < WIKI_MIN_BASELINE_DAYS or len(recent) < WIKI_MIN_RECENT_DAYS:
        log("WARN", "WIKIPEDIA",
            f"{article}: too many gaps (baseline {len(baseline)}/{len(baseline_all)}, recent {len(recent)}/7), skipped")
        return None

    avg_base = sum(baseline) / len(baseline)
    std_base = math.sqrt(sum((x - avg_base) ** 2 for x in baseline) / len(baseline)) or 1
    return max(0.0, (sum(recent) / len(recent) - avg_base) / std_base)


def laredo_truck_wait():
    result = fetch_json("https://bwt.cbp.gov/api/bwtpublicmod", "CBP", timeout=8)
    data = result.data if result.ok else None
    if not isinstance(data, list):
        return None, False, (result.error_type or "INVALID_RESPONSE")
    found_laredo = False
    delays = []
    for port in data:
        if not isinstance(port, dict):
            continue
        name = f"{port.get('port_name', '')} {port.get('crossing_name', '')}"
        if "Laredo" not in name:
            continue
        found_laredo = True
        comm = port.get("commercial_vehicle_lanes") or port.get("commercial_lanes") or {}
        if not isinstance(comm, dict):
            continue
        for lane_key in ("standard_lanes", "FAST_lanes", "lanes"):
            lane = comm.get(lane_key)
            if isinstance(lane, dict):
                delay_val = to_float(lane.get("delay_minutes"))
                if delay_val is not None and delay_val >= 0:
                    delays.append(int(round(delay_val)))
    error = None if found_laredo else "NO_LAREDO_ENTRY"
    return (max(delays) if delays else None), found_laredo, error


def get_odds_and_ends(feed_health):
    today = utc_now()
    end = (today - timedelta(days=2)).date()
    start = (today - timedelta(days=32)).date()

    zscores = []
    for article in WIKI_ARTICLES:
        z = wikipedia_zscore(article, start, end)
        if z is not None:
            zscores.append(z)
    wiki_fallback = not zscores
    avg_z = sum(zscores) / len(zscores) if zscores else 0.0
    if wiki_fallback:
        feed_health["wikipedia"] = health("FALLBACK", "INSUFFICIENT_DATA")
    else:
        detail = f"{len(zscores)}/{len(WIKI_ARTICLES)} articles usable" if len(zscores) < len(WIKI_ARTICLES) else None
        feed_health["wikipedia"] = health("OK", None, detail)
    wiki_score = clamp(int(avg_z * 25))

    wait, cbp_ok, cbp_error = laredo_truck_wait()
    cbp_fallback = not cbp_ok
    phys_score = clamp(int((wait - 15) * (100 / 105))) if wait is not None else 0
    if cbp_fallback:
        feed_health["cbp"] = health("FALLBACK", cbp_error)
        border_state = "UNKNOWN"
    elif wait is None:
        feed_health["cbp"] = health("CLOSED", None, "Laredo feed reachable; no delay value")
        border_state = "CLOSED"
    else:
        feed_health["cbp"] = health("OK")
        border_state = "OBSERVED"

    return {
        "score": int(wiki_score * 0.6 + phys_score * 0.4),
        "wiki_z": round(avg_z, 2),
        "wiki_articles_ok": len(zscores),
        "border_wait_m": wait,
        "border_state": border_state,
        "fallback": wiki_fallback or cbp_fallback,
        "wiki_fallback": wiki_fallback,
        "cbp_fallback": cbp_fallback,
    }


# ==============================================================================
# STATE, QUALITY, HYSTERESIS & POSTURE
# ==============================================================================
def parse_ts(value):
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        pass
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def read_local_state():
    try:
        with open("weather.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def previous_state():
    loaders = (
        read_local_state,
        lambda: fetch_json(f"{BASE_URL}/weather.json", "PREVIOUS_STATE", timeout=6, retries=0).data,
    )
    for load in loaders:
        try:
            prev = load()
        except Exception:
            prev = None
        ts = parse_ts(dig(prev, "generated_at") or dig(prev, "timestamp"))
        if ts and utc_now() - ts <= timedelta(hours=STATE_MAX_AGE_HOURS):
            return prev
    return None


def previous_grid_status(prev):
    status = dig(prev, "tactical_posture", "grid_bots", "status")
    return status if isinstance(status, str) and status in GRID_SEVERITY else None


def data_quality(feed_health):
    score = 100
    fallback, stale = [], []
    for name, item in feed_health.items():
        penalty = QUALITY_PENALTIES.get(name, 5)
        if item["status"] == "FALLBACK":
            score -= penalty
            fallback.append(name)
        elif item["status"] == "STALE":
            score -= max(1, penalty // 2)
            stale.append(name)
    score = clamp(score)
    status = "HIGH" if score >= 90 else ("MEDIUM" if score >= 70 else "LOW")
    degraded = [n for n in feed_health if n in fallback or n in stale]
    return {"status": status, "score": score, "fallback_count": len(fallback),
            "stale_count": len(stale), "degraded_feeds": degraded}


def raw_grid_candidate(composite, p, clean, band_status):
    vix = p["market_volatility"]["vix"]
    mkt = p["market_volatility"]["score"]
    crypto = p["crypto_leverage"]["score"]
    pause_limit = PAUSE_STAY if band_status == "PAUSED" else PAUSE_ENTER
    if mkt >= pause_limit or crypto >= pause_limit or composite >= pause_limit:
        return "PAUSED"
    band = CALM_RETURN if band_status in ("CAUTION", "PAUSED") else CALM_ENTER
    calm = composite < band["composite"] and vix < band["vix"] and crypto < band["crypto"]
    return "ACTIVE" if calm and clean else "CAUTION"


def resolve_grid_status(candidate, prev_status, prev_transition):
    cold_start = prev_status is None
    previous = prev_status or COLD_START_STATUS
    required = RECOVERY_CONFIRMATIONS
    base = {
        "previous_status": previous,
        "candidate_status": candidate,
        "required_runs": required,
        "cold_start": cold_start,
    }
    cand_sev, prev_sev = GRID_SEVERITY[candidate], GRID_SEVERITY[previous]

    if cand_sev >= prev_sev:
        return candidate, {**base, "confirmed_runs": 0, "recovering": False,
                           "recovery_target": None, "status_changed": candidate != previous}

    streak, target = 0, candidate
    old = prev_transition if isinstance(prev_transition, dict) else {}
    if old.get("recovering") and old.get("previous_status") == previous:
        streak = int(to_float(old.get("confirmed_runs")) or 0)
        old_target = old.get("recovery_target")
        if isinstance(old_target, str) and old_target in GRID_SEVERITY \
                and GRID_SEVERITY[old_target] > GRID_SEVERITY[target]:
            target = old_target
    streak += 1

    if streak >= required:
        done = streak if target == candidate else 0
        return target, {**base, "confirmed_runs": done, "recovering": False,
                        "recovery_target": None, "status_changed": True}
    return previous, {**base, "confirmed_runs": streak, "recovering": True,
                      "recovery_target": target, "status_changed": False}


def calm_blockers(composite, vix, crypto_score, band):
    blockers = []
    if composite >= band["composite"]:
        blockers.append(f"overall {composite:.1f} >= {band['composite']:g}")
    if vix >= band["vix"]:
        blockers.append(f"VIX {vix:.2f} >= {band['vix']:g}")
    if crypto_score >= band["crypto"]:
        blockers.append(f"crypto {crypto_score} >= {band['crypto']:g}")
    return blockers


def generate_tactical_posture(composite, p, quality, prev):
    vix = p["market_volatility"]["vix"]
    mkt_score = p["market_volatility"]["score"]
    crypto_score = p["crypto_leverage"]["score"]
    funding = p["crypto_leverage"]["btc_funding_apr"]
    svr = p["short_volume"]["spy_short_volume_ratio"]
    swaps = p["dollar_liquidity"]["swaps_billions"]
    clean = quality["status"] == "HIGH" and not quality["degraded_feeds"]
    market_inputs_ok = not (p["market_volatility"]["fallback"] or p["crypto_leverage"]["fallback"])
    required = RECOVERY_CONFIRMATIONS
    posture = {}

    prev_published = previous_grid_status(prev)
    prev_transition = dig(prev, "transition", default={})
    prev_market = dig(prev_transition, "market_status")
    if prev_market not in GRID_SEVERITY:
        prev_market = prev_published
    band_status = prev_market or COLD_START_STATUS

    calm_enter = composite < CALM_ENTER["composite"] and vix < CALM_ENTER["vix"] and crypto_score < CALM_ENTER["crypto"]
    calm_return = composite < CALM_RETURN["composite"] and vix < CALM_RETURN["vix"] and crypto_score < CALM_RETURN["crypto"]
    band_held_calm = band_status in ("CAUTION", "PAUSED") and calm_enter and not calm_return

    hot_enter = mkt_score >= PAUSE_ENTER or crypto_score >= PAUSE_ENTER or composite >= PAUSE_ENTER
    hot_stay = mkt_score >= PAUSE_STAY or crypto_score >= PAUSE_STAY or composite >= PAUSE_STAY
    band_held_pause = band_status == "PAUSED" and not hot_enter and hot_stay

    candidate = raw_grid_candidate(composite, p, True, band_status)
    frozen = False
    if not market_inputs_ok and GRID_SEVERITY[candidate] < GRID_SEVERITY[band_status]:
        candidate, frozen = band_status, True
    market_status, transition = resolve_grid_status(candidate, prev_market, prev_transition)

    prev_clean = to_float(dig(prev_transition, "clean_runs"))
    if prev_clean is None:
        prev_clean = required if (prev is None or not dig(prev, "data_quality", "degraded_feeds")) else 0
    clean_runs = int(min(required, prev_clean + 1)) if clean else 0
    data_hold = market_status == "ACTIVE" and clean_runs < required
    grid_status = "CAUTION" if data_hold else market_status

    transition["market_status"] = market_status
    transition["clean_runs"] = clean_runs
    transition["status_changed"] = grid_status != (prev_published or COLD_START_STATUS)

    streak_held = market_status != candidate
    data_recovering = data_hold and clean
    held = band_held_calm or band_held_pause or streak_held or data_recovering or frozen

    pending = f"{transition['confirmed_runs']}/{required} confirmations"
    if transition["cold_start"]:
        pending += ", no recent previous state"
    caution_ref = "Reference: wider grid bands (+15-25%)"

    if grid_status == "PAUSED" and frozen:
        action = "Staying paused: market feeds on fallback data, no step down on fallback data."
    elif grid_status == "PAUSED" and streak_held:
        action = f"Staying paused: recovery pending ({pending})."
    elif grid_status == "PAUSED" and band_status == "PAUSED" and not hot_enter:
        action = f"Staying paused until overall, volatility, and crypto scores fall below {PAUSE_STAY:g}."
    elif grid_status == "PAUSED":
        action = (f"Dislocation risk elevated (overall {composite:.1f}, vol {mkt_score}, crypto {crypto_score}). "
                  f"Reference: pause new grid bids.")
    elif grid_status == "ACTIVE":
        action = "Calm conditions. No change to your usual grid settings."
    elif data_hold and not clean:
        action = f"{caution_ref}. Upstream data quality is degraded."
    elif data_hold:
        action = f"{caution_ref}. Data quality recovering ({clean_runs}/{required} clean runs)."
    elif frozen:
        action = f"{caution_ref}. Market feeds on fallback data, no step down on fallback data."
    elif band_held_calm:
        reasons = calm_blockers(composite, vix, crypto_score, CALM_RETURN)
        if not clean:
            reasons.append("upstream data quality is degraded")
        action = f"{caution_ref}. Return band active ({', '.join(reasons)})."
    elif streak_held:
        action = f"{caution_ref}. Recovery pending ({pending})."
    elif not clean:
        action = f"{caution_ref}. Upstream data quality is degraded."
    else:
        reasons = calm_blockers(composite, vix, crypto_score, CALM_ENTER)
        suffix = f" ({', '.join(reasons)})" if reasons else ""
        action = f"{caution_ref}, smaller sizes or leverage{suffix}."

    posture["grid_bots"] = {
        "status": grid_status, "color": GRID_COLORS[grid_status], "action": action,
        "hysteresis": held, "confirmed_runs": transition["confirmed_runs"],
    }

    if composite < 45 and svr < 55.0 and crypto_score < 50 and mkt_score < 60 and clean:
        posture["dip_buying"] = {"status": "FAVORABLE", "color": "#00ff66", "action": "Orderly pullbacks. Liquidity supports absorption."}
    else:
        posture["dip_buying"] = {"status": "DEFENSIVE", "color": "#ff6600", "action": "Support looks fragile; falling-knife risk is elevated."}

    apr = f"{funding:+.1f}%"
    if funding > 25.0:
        posture["crypto_perps"] = {"status": "OVERHEATED", "color": "#ff0033", "action": f"High perp funding ({apr} APR). Long squeeze risk."}
    elif funding < -7.0:
        posture["crypto_perps"] = {"status": "HEAVY SHORT", "color": "#ff6600", "action": f"Negative perp funding ({apr} APR). Potential short squeeze."}
    elif abs(funding - FUNDING_BASELINE_APR) < 3.0:
        posture["crypto_perps"] = {"status": "NOMINAL", "color": "#00ff66", "action": f"Neutral baseline funding ({apr} APR)."}
    else:
        posture["crypto_perps"] = {"status": "NOMINAL", "color": "#00ff66", "action": f"Moderate derivatives bias ({apr} APR)."}

    if svr < 52.0:
        posture["dark_pool"] = {"status": "NOMINAL", "color": "#00ff66", "action": f"Normal 3D short volume share on SPY ({svr}%)."}
    elif svr < 59.0:
        posture["dark_pool"] = {"status": "ELEVATED", "color": "#ffcc00", "action": f"Elevated 3D short volume share on SPY ({svr}%)."}
    else:
        posture["dark_pool"] = {"status": "HIGH", "color": "#ff0033", "action": f"High 3D short volume share on SPY ({svr}%)."}

    if swaps >= SWAP_NOISE_B:
        posture["collateral"] = {"status": "FRICTION DETECTED", "color": "#ff0033", "action": f"Central bank swap operations: ${swaps}B."}
    elif composite >= 50:
        posture["collateral"] = {"status": "WATCH", "color": "#ffcc00", "action": "Swap operations quiet, but overall market friction is elevated."}
    else:
        posture["collateral"] = {"status": "STABLE", "color": "#00ff66", "action": "No meaningful central bank swap operations."}

    return posture, transition


# ==============================================================================
# MAIN ENGINE
# ==============================================================================
def regime_meta(score_raw):
    if score_raw < 25:
        return "☀️", "CLEAR SKIES", "#00ff66", "Systemic friction minimal. Normal market conditions across macro and crypto feeds."
    if score_raw < 50:
        return "⛅", "SCATTERED CLOUDS", "#ffcc00", "Operational noise within standard ranges. No immediate systemic fracture."
    if score_raw < 75:
        return "🌧️", "SQUALL / DOWNPOUR", "#ff6600", "Elevated friction: notable divergence in equity volatility, crypto leverage or liquidity plumbing."
    return "⛈️", "SEVERE GALE / SYSTEMIC SHOCK", "#ff0033", "High alert: widespread dislocation across multiple operational feeds."


def storm_floor_value(peak):
    """Continuous ramp: 0 up to STORM_FLOOR_START, STORM_FLOOR_AT_MAX at an input of 100."""
    return clamp((peak - STORM_FLOOR_START) * STORM_FLOOR_AT_MAX / (100.0 - STORM_FLOOR_START))


def storm_floor_candidates(pillars):
    """Floor per acute input. The crypto pillar only counts with CRYPTO_FLOOR_SHARE."""
    return {
        "market_volatility": storm_floor_value(pillars["market_volatility"]["score"]),
        "crypto_leverage": storm_floor_value(pillars["crypto_leverage"]["score"]) * CRYPTO_FLOOR_SHARE,
        "swap_stress": storm_floor_value(pillars["dollar_liquidity"]["swap_score"]),
    }


def calculate_equity_regime(pillars, quality):
    weighted = sum(pillars[k]["score"] * w for k, w in EQUITY_WEIGHTS.items())
    mkt_score = pillars["market_volatility"]["score"]
    swap_score = pillars["dollar_liquidity"]["swap_score"]
    floor = storm_floor_value(max(mkt_score, swap_score))
    floor_active = floor > weighted
    driver = ("market_volatility" if mkt_score >= swap_score else "swap_stress") if floor_active else None
    raw = round(max(weighted, floor), 2)
    score = int(math.floor(raw + 1e-9))
    symbol, status, color, _ = regime_meta(raw)

    svr = pillars["short_volume"]["spy_short_volume_ratio"]
    clean = quality["status"] == "HIGH" and not quality["degraded_feeds"]
    if raw < 45 and svr < 55.0 and mkt_score < 60 and swap_score < 50 and clean:
        dip_status = "FAVORABLE"
        dip_color = "#00ff66"
        dip_action = f"Equity & macro orderly (Equity {raw:.1f}, 3D short {svr}%)."
    else:
        reasons = []
        if raw >= 45:
            reasons.append(f"equity {raw:.1f} >= 45")
        if svr >= 55.0:
            reasons.append(f"3D short {svr}% >= 55%")
        if mkt_score >= 60:
            reasons.append(f"vol {mkt_score} >= 60")
        if swap_score >= 50:
            reasons.append(f"swaps {swap_score} >= 50")
        if not clean:
            reasons.append("data quality degraded")
        dip_status = "DEFENSIVE"
        dip_color = "#ff6600"
        dip_action = f"Equity friction elevated ({', '.join(reasons)})."

    return {
        "score": score,
        "score_raw": raw,
        "weighted": round(weighted, 2),
        "floor": round(floor, 2),
        "floor_active": floor_active,
        "driver": driver,
        "symbol": symbol,
        "status": status,
        "color": color,
        "dip_buying": {
            "status": dip_status,
            "color": dip_color,
            "action": dip_action,
        },
    }


def calculate_systemic_weather():
    started = utc_now()
    prev = previous_state()
    feed_health = {}

    pillars = {
        "market_volatility": get_market_volatility(feed_health),
        "crypto_leverage": get_crypto_leverage(feed_health),
        "short_volume": get_short_volume(feed_health),
        "dollar_liquidity": get_dollar_liquidity(feed_health),
        "credit_stress": get_credit_stress(feed_health),
        "odds_and_ends": get_odds_and_ends(feed_health),
    }
    weighted = sum(pillars[k]["score"] * w for k, w in WEIGHTS.items())
    floors = storm_floor_candidates(pillars)
    storm_floor = max(floors.values())
    floor_active = storm_floor > weighted
    storm_driver = max(floors, key=floors.get) if floor_active else None
    composite = round(max(weighted, storm_floor), 2)
    composite_score = int(math.floor(composite + 1e-9))
    fallback_flags = {k: v["fallback"] for k, v in pillars.items()}
    quality = data_quality(feed_health)

    symbol, status, color, desc = regime_meta(composite)
    equity_regime = calculate_equity_regime(pillars, quality)
    tactical, transition = generate_tactical_posture(composite, pillars, quality, prev)
    tactical["equity_dip_buying"] = equity_regime["dip_buying"]

    for old_key, new_key in LEGACY_KEYS.items():
        pillars[old_key] = pillars[new_key]

    generated = utc_now()
    result = {
        "schema_version": SCHEMA_VERSION,
        "version": VERSION,
        "timestamp": generated.strftime("%Y-%m-%d %H:%M UTC"),
        "generated_at": iso_utc(generated),
        "valid_until": iso_utc(generated + timedelta(hours=VALID_FOR_HOURS)),
        "run_status": "COMPLETE" if not quality["degraded_feeds"] else "DEGRADED",
        "run_duration_seconds": round((generated - started).total_seconds(), 2),
        "symbol": symbol,
        "composite_score": composite_score,
        "composite_raw": composite,
        "composite_weighted": round(weighted, 2),
        "storm_floor": round(storm_floor, 2),
        "storm_floor_active": floor_active,
        "storm_driver": storm_driver,
        "display_score": composite_score,
        "status": status,
        "desc": desc,
        "color": color,
        "equity_regime": equity_regime,
        "data_quality": quality,
        "fallback_flags": fallback_flags,
        "feed_health": feed_health,
        "transition": transition,
        "tactical_posture": tactical,
        "pillars": pillars,
    }
    log("INFO", "ENGINE",
        f"Composite={composite:.2f} (weighted {weighted:.2f}, floor {storm_floor:.2f}"
        f"{' ACTIVE:' + storm_driver if floor_active else ''}) "
        f"Equity={equity_regime['score_raw']:.2f} ({equity_regime['dip_buying']['status']}) "
        f"Quality={quality['score']} "
        f"Degraded={','.join(quality['degraded_feeds']) or 'none'} "
        f"Grid={tactical['grid_bots']['status']}")
    return result


# ==============================================================================
# HISTORY & EXPORT
# ==============================================================================
def fb_tag(pillar_key, pillar, feed_health):
    parts = FALLBACK_PARTS[pillar_key]
    fallback = [feed.replace("_", " ") for flag, feed in parts if pillar.get(flag)]
    stale = [feed.replace("_", " ") for _, feed in parts if dig(feed_health, feed, "status") == "STALE"]
    tags = []
    if fallback:
        tags.append(f"fallback: {', '.join(fallback)}")
    if stale:
        tags.append(f"stale: {', '.join(stale)}")
    return "; ".join(tags)


def pillar_rows(p, feed_health):
    mv, cl, sv = p["market_volatility"], p["crypto_leverage"], p["short_volume"]
    dl, cs, oe = p["dollar_liquidity"], p["credit_stress"], p["odds_and_ends"]
    funding_str = f"{cl['btc_funding_apr']:+.1f}%"
    change = cl.get("btc_24h_change_pct")
    change_str = f" | BTC 24h: {change:+.1f}%" if change is not None else ""
    latest_svr = sv.get("spy_short_volume_latest")
    latest_str = f" | latest: {latest_svr}%" if latest_svr is not None and latest_svr != sv["spy_short_volume_ratio"] else ""
    tga_flow_str = f" ({dl['tga_5d_flow']:+.1f}B)" if not dl.get("tga_fallback") else ""
    border = f"{oe['border_wait_m']}m" if oe["border_wait_m"] is not None else ("unknown" if oe.get("border_state") == "UNKNOWN" else "closed / no data")
    rows = [
        ("market_volatility", "Market Volatility", "S&P 500 VIX + Treasury MOVE Index",
         f"VIX: {mv['vix']} | MOVE: {mv['move_index']}"),
        ("crypto_leverage", "Crypto Leverage", "Hyperliquid BTC funding and 24h price + Deribit DVOL",
         f"Funding: {funding_str} APR | DVOL: {cl['dvol_index']}%{change_str}"),
        ("short_volume", "Short Volume", "FINRA Reg SHO 3-day avg (SPY)",
         f"3D avg: {sv['spy_short_volume_ratio']}%{latest_str} ({sv['report_date']})"),
        ("dollar_liquidity", "Dollar Liquidity", "U.S. TGA cash + NY Fed swap lines",
         f"TGA: ${dl['tga_billions']}B{tga_flow_str} | Swaps: ${dl['swaps_billions']}B"),
        ("credit_stress", "Credit Stress", "SEC 8-K filings mentioning Item 2.04 (14 days)",
         f"Filings: {cs['sec_8k_filings']}"),
        ("odds_and_ends", "Odds and Ends", "Wikipedia crisis traffic (6%) + CBP Laredo truck waits (4%)",
         f"Wiki Z: +{oe['wiki_z']} | Border: {border}"),
    ]
    return [(key, title, feed, values, p[key]["score"], fb_tag(key, p[key], feed_health))
            for key, title, feed, values in rows]


def blank_if(pillar, flag, field):
    value = pillar[field]
    return "" if pillar.get(flag) or value is None else value


def history_row(data):
    p = data["pillars"]
    mv, cl, sv = p["market_volatility"], p["crypto_leverage"], p["short_volume"]
    dl, cs, oe = p["dollar_liquidity"], p["credit_stress"], p["odds_and_ends"]
    eq = data.get("equity_regime") or {}
    return [
        data["timestamp"], data["composite_raw"],
        blank_if(mv, "vix_fallback", "vix"), blank_if(mv, "move_fallback", "move_index"),
        blank_if(cl, "hl_fallback", "btc_funding_apr"), blank_if(cl, "dvol_fallback", "dvol_index"),
        blank_if(sv, "fallback", "spy_short_volume_ratio"),
        blank_if(dl, "tga_fallback", "tga_billions"), blank_if(dl, "tga_fallback", "tga_5d_flow"),
        blank_if(dl, "swaps_fallback", "swaps_billions"),
        blank_if(cs, "fallback", "sec_8k_filings"),
        blank_if(oe, "wiki_fallback", "wiki_z"), blank_if(oe, "cbp_fallback", "border_wait_m"),
        data.get("composite_weighted", ""), data.get("storm_floor", ""), eq.get("score_raw", ""),
    ]


def migrate_history_header():
    """Rewrite a history.csv with an older (shorter) header once. New columns stay empty."""
    with open(HISTORY_FILE, "r", encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    width = len(HISTORY_HEADER)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(HISTORY_HEADER)
    for row in rows[1:]:
        if row:
            writer.writerow(row + [""] * (width - len(row)))
    atomic_write(HISTORY_FILE, buf.getvalue())
    return len(rows) - 1


def append_history(data):
    exists = os.path.exists(HISTORY_FILE) and os.path.getsize(HISTORY_FILE) > 0
    rows_before = 0
    if exists:
        with open(HISTORY_FILE, "r", encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            header = next(reader, None)
            rows_before = sum(1 for _ in reader)
        if header and header != HISTORY_HEADER and len(header) < len(HISTORY_HEADER) \
                and header == HISTORY_HEADER[:len(header)]:
            migrated = migrate_history_header()
            log("INFO", "HISTORY", f"migrated {migrated} rows to the {len(HISTORY_HEADER)}-column header")
        elif header != HISTORY_HEADER:
            log("WARN", "HISTORY", f"unexpected header in {HISTORY_FILE}, appending anyway")
    with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not exists:
            writer.writerow(HISTORY_HEADER)
        writer.writerow(history_row(data))
        f.flush()
        os.fsync(f.fileno())
    log("INFO", "HISTORY", f"loaded {rows_before} observations; appended observation {rows_before + 1}")


def load_history_points(current_data, days=7):
    cutoff = utc_now() - timedelta(days=days)
    points = []
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    ts = parse_ts(row.get("timestamp"))
                    comp = to_float(row.get("composite"))
                    if ts is None or comp is None or ts < cutoff:
                        continue
                    points.append({
                        "ts": ts, "label": row.get("timestamp", ""), "composite": comp,
                        "vix": to_float(row.get("vix")), "btc_funding": to_float(row.get("btc_funding")),
                        "dvol": to_float(row.get("dvol")), "spy_svr": to_float(row.get("spy_svr")),
                    })
        except Exception as exc:
            log("WARN", "HISTORY", f"could not read {HISTORY_FILE} for chart: {exc}")

    p = current_data["pillars"]
    cur_ts = parse_ts(current_data.get("generated_at") or current_data.get("timestamp")) or utc_now()
    if not points or points[-1]["ts"] < cur_ts:
        points.append({
            "ts": cur_ts, "label": current_data["timestamp"],
            "composite": float(current_data["composite_raw"]),
            "vix": None if p["market_volatility"].get("vix_fallback") else p["market_volatility"]["vix"],
            "btc_funding": None if p["crypto_leverage"].get("hl_fallback") else p["crypto_leverage"]["btc_funding_apr"],
            "dvol": None if p["crypto_leverage"].get("dvol_fallback") else p["crypto_leverage"]["dvol_index"],
            "spy_svr": None if p["short_volume"].get("fallback") else p["short_volume"]["spy_short_volume_ratio"],
        })
    points.sort(key=lambda x: x["ts"])
    return points


def render_history_section(points, current_color):
    if len(points) < 2:
        return """
    <h3 style="margin-top:2.5rem;">RECENT HISTORY (7D)</h3>
    <div class="posture-card">
        <div class="badge-sub">Collecting observations in <code>history.csv</code>. Trend chart appears after 2+ runs.</div>
    </div>"""

    w, h = 840, 175
    pad_l, pad_r, pad_t, pad_b = 34, 14, 14, 24
    pw, ph = w - pad_l - pad_r, h - pad_t - pad_b
    t0 = points[0]["ts"].timestamp()
    span = max(1.0, points[-1]["ts"].timestamp() - t0)

    coords = [
        (round(pad_l + ((pt["ts"].timestamp() - t0) / span) * pw, 1),
         round(pad_t + (1.0 - clamp(pt["composite"]) / 100.0) * ph, 1))
        for pt in points
    ]
    line_pts = " ".join(f"{x},{y}" for x, y in coords)
    area_pts = f"{coords[0][0]},{pad_t + ph} {line_pts} {coords[-1][0]},{pad_t + ph}"

    guides = []
    for lvl, col, lbl in ((75, "#ff0033", "75"), (50, "#ff6600", "50"), (25, "#00ff66", "25")):
        gy = round(pad_t + (1.0 - lvl / 100.0) * ph, 1)
        guides.append(
            f'<line x1="{pad_l}" y1="{gy}" x2="{w - pad_r}" y2="{gy}" '
            f'stroke="{col}" stroke-opacity="0.35" stroke-dasharray="4 4"/>'
            f'<text x="{pad_l - 6}" y="{gy + 3}" text-anchor="end" fill="#718096" font-size="10">{lbl}</text>'
        )
    guides.append(f'<text x="{pad_l - 6}" y="{pad_t + 4}" text-anchor="end" fill="#718096" font-size="10">100</text>')
    guides.append(f'<text x="{pad_l - 6}" y="{pad_t + ph}" text-anchor="end" fill="#718096" font-size="10">0</text>')

    # The label in the middle belongs to the middle of the TIME axis, not to the middle observation.
    t_start = points[0]["ts"].strftime("%b %d")
    t_mid = datetime.fromtimestamp(t0 + span / 2, timezone.utc).strftime("%b %d")
    t_end = points[-1]["ts"].strftime("%b %d %H:%M UTC")
    x_labels = (
        f'<text x="{pad_l}" y="{h - 4}" text-anchor="start" fill="#718096" font-size="10">{t_start}</text>'
        f'<text x="{pad_l + pw / 2:.1f}" y="{h - 4}" text-anchor="middle" fill="#718096" font-size="10">{t_mid}</text>'
        f'<text x="{w - pad_r}" y="{h - 4}" text-anchor="end" fill="#718096" font-size="10">{t_end}</text>'
    )

    scores = [pt["composite"] for pt in points]
    low_s, high_s = min(scores), max(scores)
    last_x, last_y = coords[-1]
    svg = (
        f'<svg viewBox="0 0 {w} {h}" style="width:100%;height:auto;display:block;font-family:monospace;">'
        f'<defs><linearGradient id="omw-grad" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="{current_color}" stop-opacity="0.28"/>'
        f'<stop offset="100%" stop-color="{current_color}" stop-opacity="0.02"/></linearGradient></defs>'
        f'{"".join(guides)}{x_labels}'
        f'<polygon points="{area_pts}" fill="url(#omw-grad)"/>'
        f'<polyline fill="none" stroke="{current_color}" stroke-width="2" points="{line_pts}"/>'
        f'<circle cx="{last_x}" cy="{last_y}" r="4" fill="{current_color}"/></svg>'
    )

    step = max(1, (len(points) - 1) // 5)
    picks = points[::step]
    if picks[-1] is not points[-1]:
        picks.append(points[-1])
    picks = list(reversed(picks[-6:]))

    def fmt_opt(v, suf=""):
        return f"{v}{suf}" if v is not None else "n/a"

    def fmt_fund(v):
        return f"{v:+.1f}%" if v is not None else "n/a"

    rows_str = []
    for pt in picks:
        lbl = html_lib.escape(pt["label"])
        comp = f"{pt['composite']:.1f}"
        rows_str.append(
            f'<tr><td>{lbl}</td><td><span class="score-pill">{comp}</span></td>'
            f'<td>{fmt_opt(pt["vix"])}</td><td>{fmt_fund(pt["btc_funding"])}</td>'
            f'<td>{fmt_opt(pt["dvol"], "%")}</td><td>{fmt_opt(pt["spy_svr"], "%")}</td></tr>'
        )
    snap_rows = "".join(rows_str)

    return f"""
    <h3 style="margin-top:2.5rem;">RECENT HISTORY (7D)</h3>
    <div class="posture-card">
        <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:0.6rem;margin-bottom:0.8rem;font-size:0.8rem;color:#9ca3af;">
            <span>Observations: <strong style="color:#e2e8f0;">{len(points)}</strong></span>
            <span>7D Range: <strong style="color:#e2e8f0;">{low_s:.1f} – {high_s:.1f}</strong></span>
            <span><a href="history.csv">[Download history.csv]</a></span>
        </div>
        {svg}
        <div class="table-container" style="margin-top:1rem;">
            <table class="table" style="min-width:520px;font-size:0.8rem;">
                <thead><tr><th>Timestamp</th><th>Score</th><th>VIX</th><th>BTC Funding</th><th>DVOL</th><th>SPY Short (3D)</th></tr></thead>
                <tbody>{snap_rows}</tbody>
            </table>
        </div>
    </div>"""


def render_text(data, rows):
    t = data["tactical_posture"]
    q = data["data_quality"]
    eq = data.get("equity_regime")
    lines = [
        "", "=" * 70,
        f" OPEN MARKET WEATHER OBSERVATORY // HYBRID MACRO & CRYPTO // v{data['version']}",
        f" {data['timestamp']} // {data['run_status']} // VALID UNTIL {data['valid_until']}",
        "=" * 70, "",
        " SCOPE: Experimental rule-based macro regime observer.",
        " NOTICE: Purely heuristic. Not an investment signal, solicitation, or advice.", "",
        f" OVERALL STATUS : {data['status']} [Score: {data['composite_score']}/100]",
    ]
    if eq:
        lines.append(
            f" EQUITY REGIME  : {eq['status']} [Score: {eq['score']}/100 | "
            f"Equity Dip: {eq['dip_buying']['status']}]"
        )
    if data.get("storm_floor_active"):
        lines.append(f" STORM FLOOR    : active, set by {data['storm_driver']} "
                     f"(weighted {data['composite_weighted']}, floor {data['storm_floor']})")
    lines.append(f" DATA QUALITY   : {q['status']} [{q['score']}/100]")
    if q["degraded_feeds"]:
        lines.append(f" DEGRADED FEEDS : {', '.join(q['degraded_feeds'])}")
    lines += [f" CURRENT REGIME : {data['desc']}", "", " --- OPERATIONAL POSTURE (RULE-BASED REFERENCE HEURISTICS) ---"]
    for label, key in (("GRID BOTS", "grid_bots"), ("DIP BUYING", "dip_buying"),
                       ("EQUITY DIP", "equity_dip_buying"), ("CRYPTO PERPS", "crypto_perps"),
                       ("SHORT VOLUME", "dark_pool"), ("COLLATERAL", "collateral")):
        if key in t:
            lines.append(f" [*] {label:<13}: {t[key]['status']} -> {t[key]['action']}")
    lines += ["", " --- 6 PILLARS ---"]
    for i, (key, title, feed, values, score, fb) in enumerate(rows, 1):
        tag = f" [{fb}]" if fb else ""
        lines.append(f" [{i}] {title:<18}: Score {score}/100 ({values}){tag}")
    lines += ["", f" API: curl -sL {BASE_URL}/weather.json", f" REPO: {REPO_URL}", "=" * 70, ""]
    return "\n".join(lines)


def render_badge(data):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="160" height="20">
    <mask id="a"><rect width="160" height="20" rx="3" fill="#fff"/></mask>
    <g mask="url(#a)"><path fill="#222" d="M0 0h95v20H0z"/><path fill="{data['color']}" d="M95 0h65v20H95z"/></g>
    <g fill="#fff" text-anchor="middle" font-family="monospace" font-size="11">
        <text x="47" y="14">MarketWeather</text>
        <text x="127" y="14" fill="#000" font-weight="bold">{data['composite_score']}/100</text>
    </g></svg>"""


HTML_CSS = """
        * { box-sizing: border-box; }
        body { background:#090b0e; color:#d1d5db; font-family:'SF Mono',Consolas,'Liberation Mono',Menlo,monospace; padding:1.5rem 1rem; max-width:920px; margin:auto; line-height:1.5; -webkit-font-smoothing:antialiased; }
        .header { border-bottom:1px dashed #2d3748; padding-bottom:1rem; margin-bottom:1.5rem; }
        .header-links { margin-top:0.8rem; font-size:0.9rem; word-break:break-all; }
        .badge-sub { color:#718096; font-size:0.8rem; }
        .scope-notice { color:#a0aec0; font-size:0.8rem; margin-top:0.3rem; }
        .status-box { border:2px solid __COLOR__; background:#111419; padding:1.5rem 1rem; margin-bottom:2rem; text-align:center; border-radius:4px; }
        .status-symbol { font-size:3.8rem; line-height:1; margin-bottom:0.6rem; display:block; }
        .status-title { font-size:1.5rem; color:__COLOR__; margin:0 0 0.5rem 0; font-weight:bold; }
        .status-desc { color:#9ca3af; font-size:0.95rem; max-width:650px; margin:auto; }
        .storm-note { margin-top:0.8rem; font-size:0.8rem; color:#f59e0b; }
        .equity-note { margin-top:0.55rem; font-size:0.85rem; color:#cbd5e0; }
        .quality { margin-top:0.8rem; font-size:0.85rem; font-weight:bold; }
        .q-high { color:#00ff66; } .q-medium { color:#ffcc00; } .q-low { color:#ff6600; }
        .posture-card { border:1px solid #2d3748; background:#0d1117; padding:1.25rem; margin-bottom:2rem; border-radius:4px; }
        .posture-title { font-size:0.9rem; font-weight:bold; color:#e2e8f0; text-transform:uppercase; letter-spacing:1px; border-bottom:1px dashed #2d3748; padding-bottom:0.5rem; margin-bottom:0.75rem; }
        .posture-item { display:flex; justify-content:space-between; align-items:baseline; padding:0.5rem 0; border-bottom:1px solid #161b22; font-size:0.9rem; }
        .posture-item:last-child { border-bottom:none; }
        .posture-label { font-weight:bold; color:#a0aec0; width:140px; flex-shrink:0; }
        .posture-status { font-weight:bold; width:150px; flex-shrink:0; }
        .posture-action { color:#cbd5e0; flex:1; text-align:right; }
        .table-container { width:100%; overflow-x:auto; -webkit-overflow-scrolling:touch; margin-top:1rem; border:1px solid #1a202c; border-radius:4px; }
        .table { width:100%; border-collapse:collapse; min-width:640px; }
        .table td, .table th { padding:0.75rem 0.6rem; text-align:left; border-bottom:1px solid #1a202c; }
        .table th { color:#718096; font-size:0.8rem; text-transform:uppercase; background:#0d1117; }
        a { color:#63b3ed; text-decoration:none; } a:hover { text-decoration:underline; }
        .footer { margin-top:2.5rem; border-top:1px dashed #2d3748; padding-top:1rem; font-size:0.75rem; color:#718096; line-height:1.6; }
        .score-pill { font-weight:bold; padding:2px 8px; border-radius:3px; background:#1a202c; white-space:nowrap; }
        .tag-fallback { color:#f59e0b; font-size:0.75rem; margin-left:6px; font-weight:normal; }
        code { background:#1a202c; padding:2px 6px; border-radius:3px; color:#e2e8f0; }
        @media (max-width: 640px) {
            body { padding:1rem 0.75rem; }
            .posture-item { flex-direction:column; align-items:flex-start; gap:4px; padding:0.6rem 0; }
            .posture-label, .posture-status { width:100%; }
            .posture-action { text-align:left; font-size:0.85rem; color:#a0aec0; }
        }
"""

# Markup only. The script is fragility.js (same folder as index.html), which talks to /api/fragility (worker.js).
FRAGILITY_WIDGET = """
    <h3 style="margin-top:2.5rem;">SINGLE-STOCK FRAGILITY CHECK</h3>
    <div class="posture-card">
        <div class="badge-sub" style="margin-bottom:0.8rem;">
            Measures structural market tension for an equity from price and volume data (no direction, no trading signal).
        </div>
        <form id="frag-form" style="display:flex;flex-wrap:wrap;gap:0.6rem;margin-bottom:1rem;">
            <input id="frag-sym" aria-label="Ticker symbol" placeholder="Ticker (e.g. SPCX, ANT, RHM.DE)" maxlength="15" autocomplete="off" required
                   style="background:#090b0e;color:#e2e8f0;border:1px solid #2d3748;border-radius:4px;padding:0.55rem 0.7rem;font:inherit;text-transform:uppercase;width:15.5rem;">
            <input id="frag-off" aria-label="Offer or reference price (optional)" placeholder="Offer / ref price (opt.)" inputmode="decimal" autocomplete="off"
                   style="background:#090b0e;color:#e2e8f0;border:1px solid #2d3748;border-radius:4px;padding:0.55rem 0.7rem;font:inherit;width:13.5rem;">
            <button id="frag-btn" type="submit"
                    style="background:#1a202c;color:#63b3ed;border:1px solid #2d3748;border-radius:4px;padding:0.55rem 1.1rem;font:inherit;cursor:pointer;">
                Check
            </button>
        </form>
        <div id="frag-out" role="status" aria-live="polite"></div>
        <details style="font-size:0.78rem;color:#718096;margin-top:0.8rem;">
            <summary style="cursor:pointer;">How it is calculated</summary>
            <p style="margin-top:0.4rem;">Eight factors (0&ndash;100, higher = more fragile): Volatility 25%, Upside Extension 15%, Peak Drawdown 15%, Overnight Gaps 10%, Volume Spike 10%, Liquidity 10%, History Depth 15%, Offer Price Distance 15% (optional). Factors without enough data are left out. Young IPOs (&lt; 5 trading days) fall back to 1h intraday candles. Liquidity is converted to USD at approximate rates. Include exchange suffixes for non-US stocks (e.g. RHM.DE for XETRA). All scales and weights are uncalibrated estimates.</p>
        </details>
    </div>
    <script src="fragility.js" defer></script>
"""


def fb_html(fb):
    return f'<span class="tag-fallback">[{html_lib.escape(fb)}]</span>' if fb else ""


def render_html(data, rows):
    esc = html_lib.escape
    t = data["tactical_posture"]
    q = data["data_quality"]
    eq = data.get("equity_regime")
    score, symbol, status = data["composite_score"], data["symbol"], esc(data["status"])
    timestamp, desc = data["timestamp"], esc(data["desc"])
    css = HTML_CSS.replace("__COLOR__", data["color"])
    quality_class = "q-" + q["status"].lower()
    degraded = f" // degraded: {esc(', '.join(q['degraded_feeds']))}" if q["degraded_feeds"] else ""
    storm_note = ""
    if data.get("storm_floor_active"):
        storm_note = (f'<div class="storm-note">Storm floor active: {esc(str(data["storm_driver"]))} sets the score '
                      f'(weighted average {data["composite_weighted"]}, floor {data["storm_floor"]})</div>')
    equity_note = ""
    if eq:
        equity_note = (
            f'<div class="equity-note">Equity / ETF View: '
            f'<strong style="color:{eq["color"]};">{eq["symbol"]} {esc(eq["status"])} ({eq["score"]}/100)</strong>'
            f' &middot; Equity Dip: '
            f'<strong style="color:{eq["dip_buying"]["color"]};">{esc(eq["dip_buying"]["status"])}</strong></div>'
        )
    hist_html = render_history_section(load_history_points(data), data["color"])

    posture_html = "".join(
        f"""
        <div class="posture-item">
            <span class="posture-label">{label}</span>
            <span class="posture-status" style="color: {t[key]['color']}">{esc(t[key]['status'])}</span>
            <span class="posture-action">{esc(t[key]['action'])}</span>
        </div>"""
        for label, key in (("GRID BOTS", "grid_bots"), ("DIP BUYING", "dip_buying"),
                           ("EQUITY DIP", "equity_dip_buying"), ("CRYPTO PERPS", "crypto_perps"),
                           ("SHORT VOLUME", "dark_pool"), ("COLLATERAL", "collateral"))
        if key in t
    )
    rows_html = "".join(
        f"""
                <tr>
                    <td><strong>{i}. {esc(title)}</strong></td>
                    <td>{esc(feed)}</td>
                    <td>{esc(values)}{fb_html(fb)}</td>
                    <td><span class="score-pill">{pscore}/100</span></td>
                </tr>"""
        for i, (key, title, feed, values, pscore, fb) in enumerate(rows, 1)
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=5.0">
    <title>Market Weather ({score}/100)</title>
    <meta name="description" content="A heuristic macro- and crypto-regime observer aggregating public operational feeds.">
    <link rel="icon" href="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%20100%20100'%3E%3Ctext%20y='.9em'%20font-size='90'%3E{symbol}%3C/text%3E%3C/svg%3E">
    <style>{css}</style>
</head>
<body>
    <div class="header">
        <strong>OPEN MARKET WEATHER OBSERVATORY</strong><br>
        <span class="badge-sub">TIMESTAMP: {timestamp} // {esc(data['run_status'])} // v{data['version']}</span><br>
        <div class="scope-notice">SCOPE: Rule-based environmental regime observer. Not an investment signal or advisory tool.</div>
        <div class="header-links">
            <a href="weather.json">[Raw JSON API]</a> &nbsp;|&nbsp;
            <a href="weather.txt">[Plaintext for cURL]</a> &nbsp;|&nbsp;
            <a href="badge.svg">[Live SVG Badge]</a> &nbsp;|&nbsp;
            <a href="history.csv">[History CSV]</a> &nbsp;|&nbsp;
            <a href="{esc(REPO_URL)}" target="_blank" rel="noopener">[GitHub Repository]</a>
        </div>
    </div>

    <div class="status-box">
        <span class="status-symbol">{symbol}</span>
        <div class="status-title">{status} (SCORE: {score}/100)</div>
        <div class="status-desc">{desc}</div>{storm_note}{equity_note}
        <div class="quality {quality_class}">DATA QUALITY: {q['status']} ({q['score']}/100){degraded}</div>
    </div>

    <div class="posture-card">
        <div class="posture-title">Operational Posture // Rule-Based Reference Heuristics</div>{posture_html}
    </div>

    <h3>THE 6 PILLARS</h3>
    <div class="table-container">
        <table class="table">
            <thead>
                <tr><th>Pillar</th><th>Underlying Feed</th><th>Live Values</th><th>Friction Score</th></tr>
            </thead>
            <tbody>{rows_html}
            </tbody>
        </table>
    </div>
    {hist_html}
    {FRAGILITY_WIDGET}
    <div class="footer">
        Open market metrics. Built with Python stdlib on Cloudflare and GitHub Actions.<br>
        STRICTLY INFORMATIONAL &amp; EXPERIMENTAL. No investment advice, trade signals, or commercial solicitation. All metrics are heuristic, derived, and subject to latency.<br>
        CLI access: <code>curl -sL {esc(BASE_URL)}/weather.txt</code>
    </div>
</body>
</html>
"""


def atomic_write(path, content):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def validate_output(data):
    required = ("schema_version", "generated_at", "valid_until", "run_status",
                "composite_score", "composite_raw", "data_quality", "feed_health",
                "tactical_posture", "pillars")
    missing = [k for k in required if k not in data]
    if missing:
        raise ValueError(f"Output validation failed; missing: {', '.join(missing)}")
    if not isinstance(data["composite_score"], int) or isinstance(data["composite_score"], bool):
        raise ValueError("composite_score must be an int")
    if not isinstance(data["composite_raw"], (int, float)) or not 0 <= data["composite_raw"] <= 100:
        raise ValueError("composite_raw must be a number between 0 and 100")
    if data["tactical_posture"]["grid_bots"]["status"] not in GRID_SEVERITY:
        raise ValueError("Invalid grid status")
    absent = [k for k in WEIGHTS if k not in data["pillars"]]
    if absent:
        raise ValueError(f"Output validation failed; pillars missing: {', '.join(absent)}")


def export_files(data):
    validate_output(data)
    rows = pillar_rows(data["pillars"], data["feed_health"])
    outputs = {
        "weather.txt": render_text(data, rows),
        "badge.svg": render_badge(data),
        "index.html": render_html(data, rows),
        "weather.json": json.dumps(data, indent=2, ensure_ascii=False),
    }
    for name in ("weather.txt", "badge.svg", "index.html", "weather.json"):
        atomic_write(name, outputs[name])
    try:
        append_history(data)
    except Exception as exc:
        log("ERROR", "HISTORY", f"could not append to {HISTORY_FILE}: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    log("INFO", "ENGINE", f"Running Market Weather Engine v{VERSION}")
    try:
        weather = calculate_systemic_weather()
        export_files(weather)
        log("INFO", "ENGINE",
            f"Complete: {weather['composite_score']}/100 (Equity {weather['equity_regime']['score']}/100) -> "
            f"{weather['status']} / {weather['tactical_posture']['grid_bots']['status']}")
    except Exception as exc:
        log("ERROR", "ENGINE", f"Run failed, previous outputs stay in place: {type(exc).__name__}: {exc}")
        raise
