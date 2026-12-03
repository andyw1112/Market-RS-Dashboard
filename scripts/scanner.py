"""Stock scanners over all US-listed common stocks.

Universe: Nasdaq Trader symbol directory (nasdaqlisted + otherlisted), excluding
ETFs, test issues, warrants, units, rights, preferreds, notes.

Scanners (all also require: close > $2, 20-day avg dollar volume > $10M, market cap >= $500M):
  HTF 30D : close / min(Low, last 30 days)  - 1 >= 30%, close > daily 50 EMA,
            ATR x from 50 EMA < 4, 20-day avg dollar volume >= $20M, RS Thrust >= 50%
  HTF 60D : close / min(Low, last 60 days)  - 1 >= 75%, close > daily 50 EMA
  52W Low +30%: close >= 52W low x 1.30, close > daily 200 EMA, 50 EMA > 200 EMA, 0 < ATR x < 4,
            20-day avg dollar volume >= $20M, RS Thrust >= 50%, 15-day range <= 25%,
            more than 3% below the 52W high, and within the last 60 days a rise of >= 30%
            from the 60-day low to the high after it (basing above the 200 EMA, not yet broken out)
  52W High: close within 3% of the 52-week (252-day) high
"""
from __future__ import annotations

import csv
import json
import logging
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yfinance as yf

from compute import MONTH_LOOKBACK, THRUST_LOOKBACK, atr, rs_rank_pct
from fetch import _split, patch_missing_closes

BENCH = "RSP"

log = logging.getLogger(__name__)

SYMDIR = "https://www.nasdaqtrader.com/dynamic/SymDir/{}.txt"
UA = "rs-dashboard/1.0"

SECTOR_MAP = Path(__file__).resolve().parent.parent / "config" / "sector_map.csv"
META_CACHE = Path(__file__).resolve().parent.parent / "data" / "meta_cache.json"

MIN_PRICE = 2.0
MIN_DOLLAR_VOL = 10e6
MIN_MARKET_CAP = 500e6
DOLLAR_VOL_DAYS = 20
NEAR_HIGH_PCT = 3.0
HIGH_52W_DAYS = 252

NEW_LOOKBACK_DAYS = 5  # "NEW" = not in any scanner on the previous 5 trading days (about a week)

CHUNK = 250
PERIOD = "2y"  # long enough for a settled daily 200 EMA

EXCLUDE_NAME = re.compile(
    r"\b(warrants?|units?|rights?|preferred|preference|notes? due|debentures?|"
    r"depositary shares representing.*preferred|trust preferred)\b|\bWT\b|\d%",
    re.I,
)


@dataclass(frozen=True)
class Scan:
    key: str
    title: str
    days: int | None = None
    min_gain: float | None = None  # %
    max_atr: float | None = None         # ATR x from the daily 50 EMA must be below this
    min_atr: float | None = None         # ... and above this (0 = close above the 50 EMA)
    min_dollar_vol: float | None = None  # stricter than the base MIN_DOLLAR_VOL
    min_thrust: float | None = None      # RS Thrust % (6 days, vs RSP)
    gain_from: str | None = None         # "low52": gain is measured from the 52-week low
    above_ema200: bool = False           # close > daily 200 EMA
    ema50_above_200: bool = False        # daily 50 EMA > daily 200 EMA
    max_range15: float | None = None     # (15-day high - 15-day low) / close, %
    max_off_high: float | None = None    # % from the 52W high must be below this (e.g. -3)
    min_swing60: float | None = None     # last 60 days: highest High after the 60-day low vs that low, %


SCANS = [
    Scan("htf30", "30D HTF", 30, 30.0, max_atr=4.0, min_dollar_vol=20e6, min_thrust=50.0),
    Scan("htf60", "60D HTF", 60, 75.0),
    Scan("low52_30", "52W Low +30%", min_gain=30.0, gain_from="low52", above_ema200=True,
         ema50_above_200=True, max_atr=4.0, min_atr=0.0, min_dollar_vol=20e6, min_thrust=50.0,
         max_range15=25.0, max_off_high=-3.0, min_swing60=30.0),
    Scan("high52", "52W High"),
]


# ------------------------------------------------------------------ universe
def _read_symdir(name: str) -> list[dict]:
    req = urllib.request.Request(SYMDIR.format(name), headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        text = r.read().decode("utf-8", errors="replace")
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("File Creation Time")]
    head = lines[0].split("|")
    return [dict(zip(head, ln.split("|"))) for ln in lines[1:]]


def load_universe() -> dict[str, str]:
    """{yahoo_symbol: name} for US-listed common stocks / ADRs."""
    out: dict[str, str] = {}
    for r in _read_symdir("nasdaqlisted"):
        if r.get("ETF") == "Y" or r.get("Test Issue") == "Y" or r.get("NextShares") == "Y":
            continue
        sym, name = r["Symbol"], r["Security Name"]
        if EXCLUDE_NAME.search(name) or not re.fullmatch(r"[A-Z]{1,5}", sym):
            continue
        out[sym] = name
    for r in _read_symdir("otherlisted"):
        if r.get("ETF") == "Y" or r.get("Test Issue") == "Y" or r.get("Exchange") not in ("N", "A", "P"):
            continue
        sym, name = r["ACT Symbol"], r["Security Name"]
        if EXCLUDE_NAME.search(name) or "$" in sym:
            continue
        if not re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", sym):
            continue
        out[sym.replace(".", "-")] = name  # BRK.B -> BRK-B (Yahoo)
    return out


# ------------------------------------------------------------------ prices
def download(symbols: list[str]) -> dict[str, pd.DataFrame]:
    data: dict[str, pd.DataFrame] = {}
    for i in range(0, len(symbols), CHUNK):
        chunk = symbols[i:i + CHUNK]
        for attempt in range(3):
            try:
                raw = yf.download(chunk, period=PERIOD, interval="1d", auto_adjust=False, actions=False,
                                  group_by="ticker", threads=True, progress=False)
                break
            except Exception as e:  # noqa: BLE001
                log.warning("chunk %d attempt %d: %s", i // CHUNK, attempt + 1, e)
                time.sleep(10 * (attempt + 1))
        else:
            continue
        frames = patch_missing_closes(_split(raw, chunk, ["Open", "High", "Low", "Close", "Volume"]))
        for s, df in frames.items():
            if len(df) >= 30:
                data[s] = df
        log.info("scanner download %d/%d (%d with data)", min(i + CHUNK, len(symbols)), len(symbols), len(data))
        time.sleep(1)
    return data


# ------------------------------------------------------------------ market cap / sector
def _info(sym: str) -> tuple[str, dict | None]:
    for attempt in range(3):
        try:
            i = yf.Ticker(sym).info or {}
        except Exception as e:  # noqa: BLE001
            log.debug("%s info attempt %d: %s", sym, attempt + 1, e)
            i = {}
        # Yahoo answers "Invalid Crumb" / rate limits with an empty or bare dict: that is a
        # failed lookup, not "no market cap", so retry and finally report None (= keep stock).
        if i.get("marketCap") is not None or i.get("sector") or i.get("quoteType"):
            return sym, {"market_cap": i.get("marketCap"), "sector": i.get("sector"), "industry": i.get("industry")}
        time.sleep(2 * (attempt + 1))
    return sym, None  # lookup failed (not the same as "no market cap")


def fetch_meta(symbols: list[str]) -> dict[str, dict | None]:
    with ThreadPoolExecutor(4) as ex:
        meta = dict(ex.map(_info, symbols))
    failed = sum(1 for v in meta.values() if v is None)
    if failed:
        log.warning("market cap lookup failed for %d of %d stocks - kept without the $%dM check",
                    failed, len(meta), MIN_MARKET_CAP / 1e6)
    return meta


# ------------------------------------------------------------------ meta cache
# Last good market cap / sector / industry per stock, used when Yahoo's .info fails
# ("Invalid Crumb", rate limits). Market cap is rescaled by the price change since it was cached.
def load_meta_cache(path: Path = META_CACHE) -> dict[str, dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_meta_cache(cache: dict[str, dict], path: Path = META_CACHE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(sorted(cache.items())), ensure_ascii=False, separators=(",", ":")) + "\n",
                    encoding="utf-8")


def merge_meta(meta: dict[str, dict | None], cache: dict[str, dict], closes: dict[str, float],
               as_of: str) -> int:
    """Store fresh lookups in `cache`; fill failed ones (None) from it. Returns how many were filled."""
    filled = 0
    for sym, m in meta.items():
        close = closes.get(sym)
        if m is not None:
            if m.get("market_cap") is not None or m.get("sector"):
                cache[sym] = {**m, "close": close, "date": as_of}
            continue
        c = cache.get(sym)
        if not c:
            continue
        cap = c.get("market_cap")
        if cap is not None and close and c.get("close"):
            cap = cap * close / c["close"]
        meta[sym] = {"market_cap": cap, "sector": c.get("sector"), "industry": c.get("industry"),
                     "cached": c.get("date")}
        filled += 1
    return filled


def cap_ok(meta: dict | None) -> bool:
    """Market cap >= $500M. If the Yahoo lookup itself failed, keep the stock rather than drop it silently."""
    if meta is None:
        return True
    cap = meta.get("market_cap")
    return cap is not None and cap >= MIN_MARKET_CAP


def load_sector_map(path: Path = SECTOR_MAP) -> list[tuple[str, str, list[str]]]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return [(r["level"].strip(), r["match"].strip().lower(), r["etfs"].split())
                for r in csv.DictReader(f) if (r.get("match") or "").strip()]


def map_etfs(sector: str | None, industry: str | None, rules) -> list[str]:
    """Sector ETFs a stock belongs to: exact Yahoo sector match + industry substring match."""
    out: list[str] = []
    sec, ind = (sector or "").lower(), (industry or "").lower()
    for level, match, etfs in rules:
        if (level == "sector" and sec == match) or (level == "industry" and ind and match in ind):
            out += [e for e in etfs if e not in out]
    return out


# ------------------------------------------------------------------ rules
def stock_rs(close: pd.Series, bench: pd.Series | None) -> tuple[float | None, float | None]:
    """RS Thrust % / 1-Mth RS % vs RSP: share of the previous 6 / 20 days whose RS (close / RSP) is below today's."""
    if bench is None:
        return None, None
    j = pd.concat([close.rename("c"), bench.rename("b")], axis=1, join="inner").dropna()
    rs = (j["c"] / j["b"]).tolist()
    return rs_rank_pct(rs, THRUST_LOOKBACK), rs_rank_pct(rs, MONTH_LOOKBACK)


def evaluate(df: pd.DataFrame, bench: pd.Series | None = None) -> dict | None:
    """Compute scan metrics for one stock; None if it fails the base filters."""
    c = df["Close"]
    close = float(c.iloc[-1])
    if close <= MIN_PRICE:
        return None
    dvol = float((c * df["Volume"]).iloc[-DOLLAR_VOL_DAYS:].mean())
    if not dvol > MIN_DOLLAR_VOL:
        return None
    ema50 = float(c.ewm(span=50, adjust=False).mean().iloc[-1]) if len(c) >= 50 else None
    ema200 = float(c.ewm(span=200, adjust=False).mean().iloc[-1]) if len(c) >= 200 else None
    high52 = float(df["High"].iloc[-HIGH_52W_DAYS:].max())
    low52 = float(df["Low"].iloc[-HIGH_52W_DAYS:].min())  # all data if < 252 days
    hi15, lo15 = float(df["High"].iloc[-15:].max()), float(df["Low"].iloc[-15:].min())
    # 60-day swing: from the 60-day low to the highest High reached after it (an up-move, not a fall)
    w60 = df.iloc[-60:]
    lo60_at = w60["Low"].idxmin()
    lo60 = float(w60["Low"].min())
    hi_after = float(w60.loc[lo60_at:, "High"].max())
    a = atr(df).iloc[-1] if len(c) >= 50 else float("nan")
    atr50 = round((close - ema50) / float(a), 2) if ema50 is not None and a == a and a > 0 else None
    thrust, rs_1m = stock_rs(c, bench)
    m = {
        "close": round(close, 2),
        "thrust": thrust,
        "rs_1m": rs_1m,
        "pct_1d": round((close / float(c.iloc[-2]) - 1) * 100, 2) if len(c) > 1 else None,
        "dollar_vol": round(dvol),
        "above_ema50": ema50 is not None and close > ema50,
        "atr50": atr50,  # (close - daily 50 EMA) / ATR(28), same as Index condition
        "off_high": round((close / high52 - 1) * 100, 2),
        "ema200": round(ema200, 4) if ema200 is not None else None,
        "above_ema200": (close > ema200) if ema200 is not None else None,
        "ema50_gt_200": (ema50 > ema200) if ema50 is not None and ema200 is not None else None,
        "low52": round(low52, 4),
        "gain_52w_low": round((close / low52 - 1) * 100, 1) if low52 > 0 else None,
        "range15": round((hi15 - lo15) / close * 100, 2) if len(df) >= 15 else None,
        "swing60": round((hi_after / lo60 - 1) * 100, 1) if len(df) >= 60 and lo60 > 0 else None,
        "date": df.index[-1].date().isoformat(),
    }
    for s in SCANS:
        if s.days:
            if len(df) >= s.days:
                low = float(df["Low"].iloc[-s.days:].min())
                m[f"gain{s.days}"] = round((close / low - 1) * 100, 1) if low > 0 else None
            else:
                m[f"gain{s.days}"] = None
    return m


def gain_key(s: Scan) -> str | None:
    if s.gain_from == "low52":
        return "gain_52w_low"
    return f"gain{s.days}" if s.days else None


def passes(s: Scan, m: dict) -> bool:
    """Every condition must hold; a missing (None) metric fails it."""
    if s.max_atr is not None and (m.get("atr50") is None or m["atr50"] >= s.max_atr):
        return False
    if s.min_atr is not None and (m.get("atr50") is None or m["atr50"] <= s.min_atr):
        return False
    if s.min_dollar_vol is not None and m["dollar_vol"] < s.min_dollar_vol:
        return False
    if s.min_thrust is not None and (m.get("thrust") is None or m["thrust"] < s.min_thrust):
        return False
    if s.above_ema200 and m.get("above_ema200") is not True:
        return False
    if s.ema50_above_200 and m.get("ema50_gt_200") is not True:
        return False
    if s.max_range15 is not None and (m.get("range15") is None or m["range15"] > s.max_range15):
        return False
    if s.max_off_high is not None and (m.get("off_high") is None or m["off_high"] >= s.max_off_high):
        return False
    if s.min_swing60 is not None and (m.get("swing60") is None or m["swing60"] < s.min_swing60):
        return False
    if s.gain_from == "low52":
        g = m.get("gain_52w_low")
        return g is not None and g >= s.min_gain
    if s.days:
        g = m.get(f"gain{s.days}")
        return m["above_ema50"] and g is not None and g >= s.min_gain
    return m["off_high"] >= -NEAR_HIGH_PCT


def seen_recently(df: pd.DataFrame, days: int = NEW_LOOKBACK_DAYS, bench: pd.Series | None = None) -> bool:
    """Did this stock pass any scanner on one of the previous `days` trading days (today excluded)?

    Rebuilt from price history, so it needs no stored scan history. Market cap isn't re-checked
    (only today's value is known). `bench` (RSP) is needed for scanners with an RS condition."""
    for k in range(1, days + 1):
        past = df.iloc[:-k]
        if len(past) < 30:
            break
        try:
            m = evaluate(past, bench)
        except Exception:  # noqa: BLE001
            continue
        if m and any(passes(s, m) for s in SCANS):
            return True
    return False


def run_scans(names: dict[str, str], data: dict[str, pd.DataFrame], as_of: str,
              bench: pd.Series | None = None, cache: dict[str, dict] | None = None) -> dict:
    metrics = {}
    for sym, df in data.items():
        if df.index[-1].date().isoformat() != as_of:  # stale / halted
            continue
        try:
            m = evaluate(df, bench)
        except Exception as e:  # noqa: BLE001
            log.debug("%s: %s", sym, e)
            continue
        if m:
            metrics[sym] = m
    candidates = sorted({sym for sym, m in metrics.items() if any(passes(s, m) for s in SCANS)})
    meta = fetch_meta(candidates)
    if cache is not None:
        n = merge_meta(meta, cache, {s: metrics[s]["close"] for s in candidates}, as_of)
        if n:
            log.info("scanner: market cap / sector for %d stocks taken from the cache", n)
    rules = load_sector_map()
    new = {sym for sym in candidates if not seen_recently(data[sym], bench=bench)}
    log.info("scanner: %d new (not in any scan over the previous %d days)", len(new), NEW_LOOKBACK_DAYS)
    small = sum(1 for s in candidates if not cap_ok(meta.get(s)))
    log.info("scanner: %d candidates, %d dropped by market cap < $%dM", len(candidates), small, MIN_MARKET_CAP / 1e6)

    out = []
    for s in SCANS:
        hits = []
        for sym, m in metrics.items():
            if not passes(s, m) or not cap_ok(meta.get(sym)):
                continue
            mt = meta.get(sym) or {}
            hits.append({"symbol": sym, "name": names.get(sym, ""), **{k: m[k] for k in (
                "close", "pct_1d", "dollar_vol", "off_high", "atr50", "thrust", "rs_1m")},
                "gain": m.get(gain_key(s)) if gain_key(s) else None,
                "market_cap": mt.get("market_cap"), "sector": mt.get("sector"), "industry": mt.get("industry"),
                "etfs": map_etfs(mt.get("sector"), mt.get("industry"), rules),
                "new": sym in new})
        hits.sort(key=lambda h: -h["dollar_vol"])  # most liquid first
        out.append({"key": s.key, "title": s.title, "days": s.days, "min_gain": s.min_gain,
                    "max_atr": s.max_atr, "min_atr": s.min_atr, "min_dollar_vol": s.min_dollar_vol, "min_thrust": s.min_thrust,
                    "gain_from": s.gain_from, "above_ema200": s.above_ema200,
                    "ema50_above_200": s.ema50_above_200, "max_range15": s.max_range15,
                    "max_off_high": s.max_off_high, "min_swing60": s.min_swing60,
                    "count": len(hits), "new": sum(h["new"] for h in hits), "items": hits})
    return {
        "as_of": as_of,
        "universe": len(names),
        "with_data": len(data),
        "liquid": len(metrics),
        "rules": {"min_price": MIN_PRICE, "min_dollar_vol": MIN_DOLLAR_VOL, "min_market_cap": MIN_MARKET_CAP,
                  "dollar_vol_days": DOLLAR_VOL_DAYS, "near_high_pct": NEAR_HIGH_PCT,
                  "new_lookback_days": NEW_LOOKBACK_DAYS},
        "scans": out,
        # every liquid stock, for the Stalk / Focus lists
        "quote_fields": ["name", "close", "pct_1d", "atr50", "thrust", "rs_1m"],
        "quotes": {sym: [names.get(sym, ""), m["close"], m["pct_1d"], m["atr50"], m["thrust"], m["rs_1m"]]
                   for sym, m in sorted(metrics.items())},
    }


def scan(as_of: str) -> dict:
    names = load_universe()
    log.info("scanner universe: %d stocks", len(names))
    data = download(sorted(names) + [BENCH])
    bench_df = data.pop(BENCH, None)
    if bench_df is None:
        log.warning("scanner: no %s data, RS columns will be empty", BENCH)
    names.pop(BENCH, None)
    cache = load_meta_cache()
    res = run_scans(names, data, as_of, None if bench_df is None else bench_df["Close"], cache)
    save_meta_cache(cache)
    return res
