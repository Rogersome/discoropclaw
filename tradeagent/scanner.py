"""Stocks-in-play scanner: picks which US tickers the bot trades each day.

Pure and deterministic: no network, no clock. Callers pass every input (assets, daily bars,
intraday bars including extended hours, quotes, news, split dates); `run_scan` first cuts all of
it at `as_of - data_lag`, so a scan can only see data timestamped before the scan time. That cut
is the single place look-ahead is prevented, and tests feed future data to prove it.

Stages
1. Universe filters (each one returns pass/fail, the value it measured, and the reason).
2. Pre-market ranking: gap vs previous close, time-of-day relative volume, catalyst flag.
3. Intraday refresh: intraday relative volume and % change, same scoring method.

All prices are RAW (unadjusted): split-adjusted history would leak future splits into the price
filter. Days around a split are excluded from gap and ATR instead.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .config import ScannerConfig, _hhmm
from .state_engine import Candle

OPEN_MIN, CLOSE_MIN = 9 * 60 + 30, 16 * 60


# ------------------------------------------------------------------ data types
@dataclass(frozen=True)
class AssetInfo:
    symbol: str
    name: str = ""
    exchange: str = ""
    status: str = "active"
    tradable: bool = True
    cfi: str = ""  # ISO 10962 instrument code when the data source provides it
    fund: Optional[bool] = None  # an exchange listing says whether it is an ETF (None: not known)


@dataclass(frozen=True)
class DailyBar:
    date: str  # New York trading date, YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    volume: float
    available_ts: int  # when the bar is final (after that day's extended session)


@dataclass(frozen=True)
class Quote:
    ts: int
    bid: float
    ask: float


@dataclass(frozen=True)
class NewsItem:
    ts: int
    headline: str = ""


@dataclass(frozen=True)
class TickerData:
    asset: AssetInfo
    daily: Tuple[DailyBar, ...] = ()
    bars: Tuple[Candle, ...] = ()  # intraday, including pre- and post-market, raw prices
    quotes: Tuple[Quote, ...] = ()
    news: Tuple[NewsItem, ...] = ()
    split_dates: Tuple[str, ...] = ()  # ex-dates, YYYY-MM-DD
    has_news_source: bool = False  # False: the catalyst feature is unknown, not "no news"
    # Optional speed-up for past sessions: (date, cumulative volume at the end of each bar slot
    # from PROFILE_START). Built with volume_profile(); only dates before the scan date are used.
    profiles: Tuple[Tuple[str, Tuple[float, ...]], ...] = ()


@dataclass(frozen=True)
class FilterResult:
    name: str
    passed: bool
    value: Optional[float]
    reason: str = ""


# ------------------------------------------------------------------ New York time helpers
@lru_cache(maxsize=1)
def _ny():
    from zoneinfo import ZoneInfo

    return ZoneInfo("America/New_York")


@lru_cache(maxsize=200_000)
def _ny_hour(hour_bucket: int) -> Tuple[str, int]:
    """(date, minutes after midnight) of the start of a UTC hour, in New York time. Offsets
    change only on the hour, so caching by hour is exact."""
    t = dt.datetime.fromtimestamp(hour_bucket * 3600, tz=_ny())
    return t.strftime("%Y-%m-%d"), t.hour * 60 + t.minute


def ny_date(ts: float) -> str:
    return _ny_hour(int(ts // 3600))[0]


def ny_minute(ts: float) -> float:
    _, m0 = _ny_hour(int(ts // 3600))
    return m0 + (ts % 3600) / 60


@lru_cache(maxsize=4096)
def ny_ts(date: str, hhmm: str) -> int:
    """Unix time of a New York clock time on a date (handles daylight saving)."""
    y, m, d = map(int, date.split("-"))
    h, mi = divmod(_hhmm(hhmm), 60)
    return int(dt.datetime(y, m, d, h, mi, tzinfo=_ny()).timestamp())


@lru_cache(maxsize=8192)
def day_bounds(date: str) -> Tuple[int, int]:
    """[start, end) of a New York calendar date in unix seconds."""
    nxt = (dt.date.fromisoformat(date) + dt.timedelta(days=1)).isoformat()
    return ny_ts(date, "00:00"), ny_ts(nxt, "00:00")


def _hm(minutes: float) -> str:
    m = int(minutes)
    return f"{m // 60:02d}:{m % 60:02d}"


# ------------------------------------------------------------------ the look-ahead cut
def truncate(td: TickerData, cutoff: int, scan_date: str) -> TickerData:
    """Keep only what was known before `cutoff`: finished daily bars, intraday bars that had
    closed, quotes and news stamped earlier, and splits whose ex-date has arrived."""
    return TickerData(
        asset=td.asset,
        daily=tuple(b for b in td.daily if b.available_ts <= cutoff and b.date < scan_date),
        bars=tuple(b for b in td.bars if b.ts_close <= cutoff),
        quotes=tuple(q for q in td.quotes if q.ts < cutoff),
        news=tuple(n for n in td.news if n.ts < cutoff),
        split_dates=tuple(d for d in td.split_dates if d <= scan_date),
        has_news_source=td.has_news_source,
        profiles=tuple(p for p in td.profiles if p[0] < scan_date),
    )


# ------------------------------------------------------------------ measurements
def prev_close(td: TickerData) -> Optional[float]:
    return td.daily[-1].close if td.daily else None


def last_price(td: TickerData, scan_date: str) -> Optional[float]:
    """Latest trade price today (any session); None if nothing has traded yet today."""
    d0, d1 = day_bounds(scan_date)
    best = None
    for b in td.bars:
        if d0 <= b.ts_open < d1 and b.volume > 0 and (best is None or b.ts_close > best.ts_close):
            best = b
    return best.close if best else None


def avg_dollar_volume(daily: Sequence[DailyBar], days: int) -> Optional[float]:
    if len(daily) < days:
        return None
    return sum(b.close * b.volume for b in daily[-days:]) / days


def atr_pct(daily: Sequence[DailyBar], days: int, split_dates: Iterable[str] = ()) -> Optional[float]:
    """Average true range over `days` sessions as a percent of the last close. A split's ex-date
    is skipped: its true range would compare prices on two different share counts."""
    splits = set(split_dates)
    trs = []
    for prev, cur in zip(daily, daily[1:]):
        if cur.date in splits:
            continue
        trs.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
    if len(trs) < days or not daily or daily[-1].close <= 0:
        return None
    return sum(trs[-days:]) / days / daily[-1].close * 100


def spread_pct(quotes: Sequence[Quote]) -> Optional[float]:
    for q in sorted(quotes, key=lambda q: q.ts, reverse=True):
        if q.bid > 0 and q.ask > q.bid:
            return (q.ask - q.bid) / ((q.ask + q.bid) / 2) * 100
    return None


def window_volume(bars: Sequence[Candle], date: str, start_hhmm: str, end_ts: int) -> Tuple[float, int]:
    """Volume of bars on `date` that opened at or after start and closed at or before end_ts.
    Returns (volume, number of bars)."""
    t0 = ny_ts(date, start_hhmm)
    d1 = day_bounds(date)[1]
    vol, n = 0.0, 0
    for b in bars:
        if t0 <= b.ts_open < d1 and b.ts_close <= end_ts:
            vol += b.volume
            n += 1
    return vol, n


PROFILE_START = "04:00"
_PROFILE_START_MIN = 4 * 60


def volume_profile(bars: Sequence[Candle], date: str, bar_minutes: int) -> Tuple[float, ...]:
    """Cumulative volume at the end of each `bar_minutes` slot of `date`, from 04:00 to 20:00
    New York. Slot i covers [04:00 + i*bar_minutes, 04:00 + (i+1)*bar_minutes)."""
    t0 = ny_ts(date, PROFILE_START)
    d1 = day_bounds(date)[1]
    n = (20 * 60 - _PROFILE_START_MIN) // bar_minutes
    per = [0.0] * n
    for b in bars:
        if not t0 <= b.ts_open < d1:
            continue
        i = int((b.ts_close - t0 - 1) // (bar_minutes * 60))  # the slot in which the bar closed
        if 0 <= i < n:
            per[i] += b.volume
    out, run = [], 0.0
    for v in per:
        run += v
        out.append(run)
    return tuple(out)


def _profile_window(profile: Sequence[float], bar_minutes: int, start_hhmm: str, end_min: float) -> float:
    """Volume of bars that opened at or after start_hhmm and closed by end_min, from a profile."""
    def cum_by(minute: float) -> float:
        k = int((minute - _PROFILE_START_MIN) // bar_minutes)  # complete slots by `minute`
        return profile[min(k, len(profile)) - 1] if k > 0 else 0.0
    return max(0.0, cum_by(end_min) - cum_by(_hhmm(start_hhmm)))


def time_of_day_rvol(td: TickerData, scan_date: str, cutoff: int, start_hhmm: str,
                     days: int, min_days: int, bar_minutes: int = 5,
                     min_baseline: float = 0.0) -> Tuple[Optional[float], dict]:
    """Volume from `start_hhmm` up to the cutoff's clock time today, divided by the average
    volume over the SAME clock window on each of the previous `days` sessions. Never compares a
    partial day with full-day volume. Sessions with no data at all count as missing."""
    end_min = ny_minute(cutoff)
    today_vol, _ = window_volume(td.bars, scan_date, start_hhmm, cutoff)
    base = []
    sessions = [b.date for b in td.daily][-days:]
    profiles = dict(td.profiles)
    have = {ny_date(b.ts_open) for b in td.bars} if len(profiles) < len(sessions) else set()
    for d in sessions:
        if d in profiles:
            if profiles[d] and profiles[d][-1] > 0:
                base.append(_profile_window(profiles[d], bar_minutes, start_hhmm, end_min))
            continue
        if d not in have:
            continue
        end_ts = ny_ts(d, _hm(end_min)) + int(round((end_min % 1) * 60))
        v, _ = window_volume(td.bars, d, start_hhmm, end_ts)
        base.append(v)
    info = {"window": f"{start_hhmm}-{_hm(end_min)}", "today_volume": today_vol,
            "baseline_days": len(base), "baseline_mean": (sum(base) / len(base)) if base else None}
    if len(base) < min_days or not base or sum(base) <= 0:
        return None, info
    if sum(base) / len(base) < min_baseline:
        info["unknown_because"] = f"usual volume in this window under {min_baseline:,.0f} shares"
        return None, info
    return today_vol / (sum(base) / len(base)), info


def pct_change(price: Optional[float], ref: Optional[float]) -> Optional[float]:
    if price is None or ref is None or ref <= 0:
        return None
    return (price / ref - 1) * 100


def catalyst_flag(td: TickerData, cutoff: int, lookback_hours: float) -> Optional[float]:
    """1 if news was published within the lookback before the cutoff, 0 if none, None when no
    news source is connected (unknown). Swap in any CatalystSource by filling TickerData.news."""
    if not td.has_news_source:
        return None
    lo = cutoff - lookback_hours * 3600
    return 1.0 if any(lo <= n.ts < cutoff for n in td.news) else 0.0


# ------------------------------------------------------------------ stage 1: filters
def _matches(patterns: Sequence[str], text: str) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def type_source(asset: AssetInfo) -> str:
    return "by CFI" if asset.cfi else "by listing" if asset.fund is not None else "by name"


def classify_asset(asset: AssetInfo, cfg: ScannerConfig) -> Dict[str, bool]:
    return dict(_classify(asset, tuple(cfg.etf_name_patterns), tuple(cfg.leveraged_name_patterns),
                          tuple(cfg.common_name_patterns), tuple(cfg.non_common_name_patterns)))


@lru_cache(maxsize=1 << 16)  # an asset's type does not change between scans
def _classify(asset: AssetInfo, etf_patterns: Tuple[str, ...], leveraged_patterns: Tuple[str, ...],
              common_patterns: Tuple[str, ...], non_common_patterns: Tuple[str, ...]) -> Tuple[Tuple[str, bool], ...]:
    """ETF / leveraged ETF / OTC / common stock. With a CFI code (ISO 10962) funds are exact:
    C* = collective investment vehicles (ETFs, funds), D* = debt (ETNs); E S/D = shares and
    depositary receipts. With an exchange listing's ETF flag (Nasdaq symbol directory) funds are
    exact too, and the security name tells warrants, units, rights and preferreds from common
    shares. Otherwise funds are recognised by name (approximate)."""
    cfi = asset.cfi.upper()
    if cfi:
        is_fund = cfi[0] in "CD"
        common = cfi[:2] in ("ES", "ED")
    elif asset.fund is not None:
        is_fund = asset.fund or bool(re.search(r"\bETNs?\b|Exchange[- ]Traded Notes?", asset.name, re.IGNORECASE))
        common = _matches(common_patterns, asset.name) or not _matches(non_common_patterns, asset.name)
    else:
        is_fund = _matches(etf_patterns, asset.name)
        common = True  # unknown: do not exclude
    return (("etf", is_fund), ("leveraged_etf", is_fund and _matches(leveraged_patterns, asset.name)),
            ("otc", asset.exchange.upper() == "OTC"), ("common", common or is_fund))


def filter_symbol_lists(asset: AssetInfo, cfg: ScannerConfig) -> FilterResult:
    if asset.symbol in cfg.exclude_symbols:
        return FilterResult("symbol_lists", False, None, "in exclude_symbols")
    return FilterResult("symbol_lists", True, None)


def filter_asset_type(asset: AssetInfo, cfg: ScannerConfig) -> FilterResult:
    if asset.symbol in cfg.include_symbols:
        return FilterResult("asset_type", True, None, "in include_symbols")
    kind = classify_asset(asset, cfg)
    if cfg.exclude_otc and kind["otc"]:
        return FilterResult("asset_type", False, None, "OTC")
    how = type_source(asset)
    if cfg.exclude_leveraged_etf and kind["leveraged_etf"]:
        return FilterResult("asset_type", False, None, f"leveraged ETF ({how})")
    if cfg.exclude_etf and kind["etf"]:
        return FilterResult("asset_type", False, None, f"ETF/ETN ({how})")
    if not kind["common"]:
        return FilterResult("asset_type", False, None, "not a common stock or ADR "
                            + (f"(CFI {asset.cfi})" if asset.cfi else f"({asset.name[:60]})"))
    return FilterResult("asset_type", True, None)


def filter_history(daily: Sequence[DailyBar], scan_date: str, cfg: ScannerConfig) -> FilterResult:
    """Daily data must be current: a last bar older than max_daily_staleness_days calendar days
    means a stale feed, a long halt or a delisting."""
    if not daily:
        return FilterResult("history", False, None, "no daily bars")
    age = (dt.date.fromisoformat(scan_date) - dt.date.fromisoformat(daily[-1].date)).days
    ok = age <= cfg.max_daily_staleness_days
    return FilterResult("history", ok, float(age), "" if ok else f"last daily bar {age} days old")


def filter_price(price: Optional[float], cfg: ScannerConfig) -> FilterResult:
    if price is None:
        return FilterResult("price", False, None, "no price")
    ok = cfg.min_price <= price <= cfg.max_price
    return FilterResult("price", ok, price, "" if ok else f"price {price:.2f} outside {cfg.min_price}-{cfg.max_price}")


def filter_dollar_volume(adv: Optional[float], cfg: ScannerConfig) -> FilterResult:
    if adv is None:
        return FilterResult("dollar_volume", False, None, f"fewer than {cfg.adv_days} daily bars")
    ok = adv >= cfg.min_dollar_vol
    return FilterResult("dollar_volume", ok, adv, "" if ok else f"avg $ volume {adv:,.0f} < {cfg.min_dollar_vol:,.0f}")


def filter_atr(atr: Optional[float], cfg: ScannerConfig) -> FilterResult:
    if atr is None:
        return FilterResult("atr_pct", False, None, f"fewer than {cfg.atr_days} true ranges")
    ok = cfg.min_atr_pct <= atr <= cfg.max_atr_pct
    return FilterResult("atr_pct", ok, atr, "" if ok else f"ATR {atr:.2f}% outside {cfg.min_atr_pct}-{cfg.max_atr_pct}%")


def filter_spread(spread: Optional[float], cfg: ScannerConfig, phase: str = "intraday") -> FilterResult:
    limit = cfg.max_spread_pct
    if phase == "premarket":
        if cfg.premarket_max_spread_pct is None:
            return FilterResult("spread_pct", True, spread, "not checked before the open (checked at entry)")
        limit = cfg.premarket_max_spread_pct
    if spread is None:
        ok = cfg.spread_missing == "pass"
        return FilterResult("spread_pct", ok, None, "no quote (spread unknown)")
    ok = spread <= limit
    return FilterResult("spread_pct", ok, spread, "" if ok else f"spread {spread:.3f}% > {limit}%")


def filter_halted(td: TickerData, cutoff: int, scan_date: str, cfg: ScannerConfig) -> FilterResult:
    """Heuristic (no halt feed on Alpaca's free plan): not tradable, or during the regular
    session no trade for halt_stale_min minutes."""
    if not cfg.exclude_halted:
        return FilterResult("halted", True, None)
    if not td.asset.tradable:
        return FilterResult("halted", False, None, "not tradable")
    m = ny_minute(cutoff)
    if OPEN_MIN + cfg.halt_stale_min <= m <= CLOSE_MIN and ny_date(cutoff) == scan_date:
        t_open, d1 = ny_ts(scan_date, "09:30"), day_bounds(scan_date)[1]
        last = max((b.ts_close for b in td.bars if t_open <= b.ts_open < d1 and b.volume > 0), default=None)
        if last is None or cutoff - last > cfg.halt_stale_min * 60:
            return FilterResult("halted", False, None, f"no regular-session trade for {cfg.halt_stale_min}+ min")
    return FilterResult("halted", True, None)


def stage1(td: TickerData, scan_date: str, cutoff: int, cfg: ScannerConfig,
           phase: str = "intraday") -> Tuple[bool, List[FilterResult], dict]:
    """All Stage 1 filters, cheapest first. Stops at the first failure."""
    ok, results, values = _stage1_before_spread(td, scan_date, cutoff, cfg)
    return _with_spread(td, cfg, results, values, phase) if ok else (ok, results, values)


def _with_spread(td: TickerData, cfg: ScannerConfig, results: List[FilterResult],
                 values: dict, phase: str = "intraday") -> Tuple[bool, List[FilterResult], dict]:
    """The last Stage 1 filter. Kept apart because it is the only one that depends on quotes and
    on what to do without one, so a second pass with new quotes can reuse everything else."""
    r = filter_spread(spread_pct(td.quotes), cfg, phase)
    values = dict(values)
    if r.value is not None:
        values[r.name] = r.value
    return r.passed, results + [r], values


def _stage1_before_spread(td: TickerData, scan_date: str, cutoff: int,
                          cfg: ScannerConfig) -> Tuple[bool, List[FilterResult], dict]:
    price_now = last_price(td, scan_date)
    pc = prev_close(td)
    ref_price = price_now if price_now is not None else pc
    values = {"price": ref_price, "prev_close": pc}
    checks = [
        lambda: filter_symbol_lists(td.asset, cfg),
        lambda: filter_asset_type(td.asset, cfg),
        lambda: filter_history(td.daily, scan_date, cfg),
        lambda: filter_price(ref_price, cfg),
        lambda: filter_dollar_volume(avg_dollar_volume(td.daily, cfg.adv_days), cfg),
        lambda: filter_atr(atr_pct(td.daily, cfg.atr_days, td.split_dates), cfg),
        lambda: filter_halted(td, cutoff, scan_date, cfg),
    ]
    results = []
    for check in checks:
        r = check()
        results.append(r)
        if r.value is not None:
            values[r.name] = r.value
        if not r.passed:
            return False, results, values
    return True, results, values


# ------------------------------------------------------------------ stages 2 and 3: features and score
def features(td: TickerData, scan_date: str, cutoff: int, phase: str, cfg: ScannerConfig) -> Tuple[dict, dict]:
    """(scored features, extra audit details). Gap and change are signed percent; the score uses
    their absolute value and the sign becomes the long/short bias."""
    pc = prev_close(td)
    split_today = scan_date in td.split_dates
    price_now = last_price(td, scan_date)
    detail = {"prev_close": pc, "last_price": price_now, "split_today": split_today}
    cat = catalyst_flag(td, cutoff, cfg.catalyst_lookback_hours)
    if phase == "premarket":
        rvol, info = time_of_day_rvol(td, scan_date, cutoff, cfg.premarket_start, cfg.rvol_days,
                                      cfg.rvol_min_days, cfg.bar_minutes, cfg.rvol_min_baseline_volume)
        gap = None if split_today else pct_change(price_now, pc)
        detail["rvol"] = info
        return {"gap": gap, "rvol": rvol, "catalyst": cat}, detail
    open_bar = [b for b in td.bars if b.ts_open == ny_ts(scan_date, "09:30")]
    gap = None if split_today or not open_bar else pct_change(open_bar[0].open, pc)
    rvol, info = time_of_day_rvol(td, scan_date, cutoff, "09:30", cfg.rvol_days, cfg.rvol_min_days,
                                  cfg.bar_minutes, cfg.rvol_min_baseline_volume)
    change = None if split_today else pct_change(price_now, pc)
    detail["rvol"] = info
    return {"change": change, "rvol": rvol, "gap": gap, "catalyst": cat}, detail


SIGNED = {"gap", "change"}


def percentile_ranks(values: Mapping[str, Optional[float]]) -> Dict[str, float]:
    """Cross-sectional percentile in [0, 1]; ties share their average rank; missing values get 0.
    A lone value gets 1."""
    known = sorted((v, s) for s, v in values.items() if v is not None and math.isfinite(v))
    out = {s: 0.0 for s in values}
    n = len(known)
    i = 0
    while i < n:
        j = i
        while j + 1 < n and known[j + 1][0] == known[i][0]:
            j += 1
        avg_rank = (i + j) / 2
        for k in range(i, j + 1):
            out[known[k][1]] = 1.0 if n == 1 else avg_rank / (n - 1)
        i = j + 1
    return out


def score_candidates(feats: Mapping[str, Mapping[str, Optional[float]]], weights: Mapping[str, float]) -> Dict[str, dict]:
    """Composite score per symbol: weighted mean of percentile ranks of each feature, using the
    absolute value of signed features. Returns {symbol: {"score", "pct": {...}}}."""
    total_w = sum(weights.values())
    pct_by_feature = {}
    for f in weights:
        vals = {}
        for s, fv in feats.items():
            v = fv.get(f)
            vals[s] = abs(v) if (v is not None and f in SIGNED) else v
        pct_by_feature[f] = percentile_ranks(vals)
    out = {}
    for s in feats:
        pct = {f: pct_by_feature[f][s] for f in weights}
        out[s] = {"score": sum(weights[f] * pct[f] for f in weights) / total_w, "pct": pct}
    return out


def bias(feat: Mapping[str, Optional[float]], phase: str) -> str:
    v = feat.get("gap") if phase == "premarket" else feat.get("change")
    if v is None or v == 0:
        return "none"
    return "long" if v > 0 else "short"


# ------------------------------------------------------------------ the scan
@dataclass
class ScanResult:
    as_of: int
    cutoff: int
    scan_date: str
    phase: str
    config_fingerprint: str
    watchlist: List[dict]
    candidates: List[dict]
    excluded: Dict[str, str]
    excluded_counts: Dict[str, int] = field(default_factory=dict)

    def symbols(self) -> List[str]:
        return [w["symbol"] for w in self.watchlist]


def _sig_without_spread(cfg: ScannerConfig) -> str:
    d = cfg.to_dict()
    for k in ("spread_missing", "max_spread_pct", "premarket_max_spread_pct"):
        d.pop(k, None)
    return json.dumps(d, sort_keys=True, default=str)


def phase_at(as_of: int) -> str:
    return "premarket" if ny_minute(as_of) < OPEN_MIN else "intraday"


def run_scan(as_of: int, universe: Mapping[str, TickerData], cfg: ScannerConfig,
             open_positions: Iterable[str] = (), phase: Optional[str] = None,
             memo: Optional[dict] = None) -> ScanResult:
    """Rank the universe at `as_of` using only data stamped before `as_of - data_lag_min`.

    `memo` (optional, an empty dict the caller keeps between calls) lets a second scan reuse the
    look-ahead cut, the Stage 1 filters before the spread check, and the features of every symbol
    whose TickerData is the very same object, at the same cutoff, with a config that differs at
    most in the spread settings. Results are identical with or without it."""
    phase = phase or phase_at(as_of)
    if phase not in ("premarket", "intraday"):
        raise ValueError("phase must be premarket or intraday")
    cutoff = int(as_of - cfg.data_lag_min * 60)
    scan_date = ny_date(as_of)
    weights = cfg.premarket_weights if phase == "premarket" else cfg.intraday_weights
    survivors, excluded, counts, values_by = {}, {}, {}, {}
    sig = (cutoff, scan_date, phase, _sig_without_spread(cfg)) if memo is not None else None
    for sym in sorted(universe):
        src = universe[sym]
        m = memo.get(sym) if memo is not None else None
        if m is None or m[0] is not src or m[1] != sig:
            td = truncate(src, cutoff, scan_date)
            m = [src, sig, td, _stage1_before_spread(td, scan_date, cutoff, cfg), None]
            if memo is not None:
                memo[sym] = m
        td, (ok, results, values) = m[2], m[3]
        if ok:
            ok, results, values = _with_spread(td, cfg, results, values, phase)
        if ok:
            survivors[sym] = td
            values_by[sym] = values
        else:
            last = results[-1]
            excluded[sym] = f"{last.name}: {last.reason}"
            counts[last.name] = counts.get(last.name, 0) + 1
    feats, details = {}, {}
    for sym, td in survivors.items():
        m = memo.get(sym) if memo is not None else None
        if m is None:
            feats[sym], details[sym] = features(td, scan_date, cutoff, phase, cfg)
            continue
        if m[4] is None:
            m[4] = features(td, scan_date, cutoff, phase, cfg)
        feats[sym], details[sym] = dict(m[4][0]), dict(m[4][1])
    scores = score_candidates(feats, weights)
    ranked = sorted(scores, key=lambda s: (-scores[s]["score"], s))
    candidates = [{"symbol": s, "rank": i + 1, "score": scores[s]["score"], "pct": scores[s]["pct"],
                   "features": feats[s], "bias": bias(feats[s], phase), "filters": values_by[s],
                   "detail": details[s]} for i, s in enumerate(ranked)]
    watch = [{"symbol": c["symbol"], "rank": c["rank"], "score": c["score"], "bias": c["bias"],
              "features": c["features"], "kept_for_position": False} for c in candidates[:cfg.top_n]]
    on_list = {w["symbol"] for w in watch}
    for sym in sorted(set(open_positions) - on_list):  # open positions stay on the list
        c = next((c for c in candidates if c["symbol"] == sym), None)
        watch.append({"symbol": sym, "rank": c["rank"] if c else None, "score": c["score"] if c else None,
                      "bias": c["bias"] if c else "none", "features": c["features"] if c else {},
                      "kept_for_position": True, "excluded_by": excluded.get(sym)})
    return ScanResult(as_of, cutoff, scan_date, phase, cfg.fingerprint(), watch, candidates, excluded, counts)


def _round(o):
    if isinstance(o, float):
        return round(o, 6) if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _round(v) for k, v in sorted(o.items())}
    if isinstance(o, (list, tuple)):
        return [_round(v) for v in o]
    return o


def scan_record(result: ScanResult, code_version: str = "", log_exclusions: bool = True) -> dict:
    """The audit record written to scans.jsonl: deterministic for identical inputs."""
    rec = asdict(result)
    rec["code_version"] = code_version
    rec["as_of_utc"] = dt.datetime.fromtimestamp(result.as_of, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec["cutoff_utc"] = dt.datetime.fromtimestamp(result.cutoff, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not log_exclusions:
        rec["excluded"] = {}
    return _round(rec)


def scan_schedule(date: str, cfg: ScannerConfig, close_hhmm: str = "16:00") -> List[Tuple[int, str]]:
    """(as_of, phase) for one session: the pre-market scans, then a refresh every refresh_min
    minutes from 09:30 + refresh_min until intraday_end (or the close, if earlier)."""
    out = [(ny_ts(date, t), "premarket") for t in cfg.premarket_scan_times]
    end = min(_hhmm(cfg.intraday_end), _hhmm(close_hhmm))
    m = OPEN_MIN + cfg.refresh_min
    while m <= end:
        out.append((ny_ts(date, _hm(m)), "intraday"))
        m += cfg.refresh_min
    return out
