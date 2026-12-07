"""Opening-range breakout (ORB) on stocks in play: hypothesis H4.

The design follows Zarattini, Barbon & Aziz, "A Profitable Day Trading Strategy for the U.S.
Equity Market" (2024), as recalled, not tuned on this project's data. The rules are fixed in
docs/scanner_backtest_results.md before any run:

  universe      the backtest's daily candidates that also have a previous close above $5, a 14-day
                average volume above 1,000,000 shares and a 14-day ATR above $0.50
  in play       relative volume of the first 5 minutes (09:30-09:35 volume over the average of the
                same window in the previous 14 sessions, at least 10 of them) of at least 1.0; the
                top 20 by that ratio
  direction     the first 5-minute candle: up (close > open) long, down short, flat no trade
  entry         a stop order at the opening range's high (long) or low (short), from 09:35; a bar
                that opens beyond it fills at its open
  stop          10% of the 14-day ATR (in dollars) from the entry; a bar that opens beyond it fills
                at its open; entry and stop inside the same bar count as stopped (the worse case)
  exit          the stop, or the close of the last regular-session bar
  costs         half the quoted spread at entry and at exit (latest quote before the bar), plus
                slippage and the fee per side; 0.25% a side when there is no quote
  size          20% of the account's start-of-day equity per trade (20 names x 20% is the paper's
                4x maximum gross)

The selection at 09:35 needs the opening bar as it closes: real-time data, unlike the scanner's
15-minute delayed scans. Live, that means real-time consolidated volume.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .scanner import DailyBar, Quote, _profile_window, atr_pct, ny_ts
from .state_engine import Candle


@dataclass(frozen=True)
class ORBSpec:
    top_n: int = 20
    min_rvol: float = 1.0
    rvol_days: int = 14
    rvol_min_days: int = 10
    min_price: float = 5.0
    min_avg_volume: float = 1_000_000.0
    min_atr_dollars: float = 0.50
    atr_days: int = 14
    stop_atr_frac: float = 0.10
    position_frac: float = 0.20
    no_quote_half_spread: float = 0.0025


SPEC = ORBSpec()


def eligible(daily: Sequence[DailyBar], split_dates: Sequence[str], spec: ORBSpec = SPEC) -> Optional[float]:
    """The 14-day ATR in dollars if the name passes the universe rules (from finished days only)."""
    if len(daily) < spec.atr_days + 1:
        return None
    last = daily[-1]
    avg_vol = sum(b.volume for b in daily[-spec.atr_days:]) / spec.atr_days
    a = atr_pct(daily, spec.atr_days, split_dates)
    if a is None or last.close <= spec.min_price or avg_vol <= spec.min_avg_volume:
        return None
    atr_d = a / 100 * last.close
    return atr_d if atr_d > spec.min_atr_dollars else None


def opening_bar(bars: Sequence[Candle], date: str) -> Optional[Candle]:
    """09:30-09:35 as one candle (from 5-minute or finer bars)."""
    t0, t1 = ny_ts(date, "09:30"), ny_ts(date, "09:35")
    inside = [b for b in bars if t0 <= b.ts_open and b.ts_close <= t1]
    if not inside:
        return None
    inside.sort(key=lambda b: b.ts_open)
    return Candle(t0, t1, inside[0].open, max(b.high for b in inside), min(b.low for b in inside),
                  inside[-1].close, sum(b.volume for b in inside))


def opening_rvol(first: Candle, history: Sequence[Tuple[str, tuple]], bar_minutes: int,
                 spec: ORBSpec = SPEC) -> Optional[float]:
    """First-5-minute volume over its average in the previous sessions (volume profiles)."""
    base = [_profile_window(p, bar_minutes, "09:30", 9 * 60 + 35) for _, p in history[-spec.rvol_days:]
            if p and p[-1] > 0]
    if len(base) < spec.rvol_min_days or sum(base) <= 0:
        return None
    return first.volume / (sum(base) / len(base))


def simulate(bars: Sequence[Candle], date: str, close_hhmm: str, first: Candle, atr_d: float,
             spec: ORBSpec = SPEC) -> Optional[dict]:
    """One stock's day: entry on the breakout, exit at the stop or the last bar."""
    if first.close > first.open:
        side, level = 1, first.high
    elif first.close < first.open:
        side, level = -1, first.low
    else:
        return None
    t935, close_ts = ny_ts(date, "09:35"), ny_ts(date, close_hhmm)
    day = sorted((b for b in bars if b.ts_open >= t935 and b.ts_close <= close_ts), key=lambda b: b.ts_open)
    stop_dist = spec.stop_atr_frac * atr_d
    entry = None
    for i, b in enumerate(day):
        if entry is None:
            hit = b.high >= level if side > 0 else b.low <= level
            if not hit:
                continue
            px = max(level, b.open) if side > 0 else min(level, b.open)
            entry = {"entry_ts": b.ts_open, "entry_px": px, "stop": px - side * stop_dist, "direction":
                     "long" if side > 0 else "short", "stop_dist": stop_dist, "side": side}
            if (b.low <= entry["stop"]) if side > 0 else (b.high >= entry["stop"]):
                return {**entry, "exit_ts": b.ts_close, "exit_px": entry["stop"], "exit": "stop"}  # the worse case
            continue
        if (b.low <= entry["stop"]) if side > 0 else (b.high >= entry["stop"]):
            px = min(entry["stop"], b.open) if side > 0 else max(entry["stop"], b.open)
            return {**entry, "exit_ts": b.ts_close, "exit_px": px, "exit": "stop"}
    if entry is None:
        return None
    last = day[-1]
    return {**entry, "exit_ts": last.ts_close, "exit_px": last.close, "exit": "end_of_day"}


def half_spread(q: Optional[Quote], spec: ORBSpec = SPEC) -> Tuple[float, Optional[float]]:
    """(half the spread as a fraction, the spread in bps or None)."""
    if q is None or not (q.ask > q.bid > 0):
        return spec.no_quote_half_spread, None
    s = (q.ask - q.bid) / ((q.ask + q.bid) / 2)
    return s / 2, s * 1e4


def day_trades(date: str, close_hhmm: str, candidates: Sequence[str], bars_by_sym: Dict[str, Sequence[Candle]],
               daily_by_sym: Dict[str, Sequence[DailyBar]], splits: Dict[str, Sequence[str]],
               history_profiles: Dict[str, Sequence[Tuple[str, tuple]]], bar_minutes: int,
               quote_fn: Callable[[str, int], Optional[Quote]], slip: float, fee: float,
               load_quotes: Callable[[Sequence[str]], None] = lambda s: None,
               quotes_many: Optional[Callable[[Sequence[str], int], Dict[str, Optional[Quote]]]] = None,
               spec: ORBSpec = SPEC) -> Tuple[List[str], List[dict]]:
    """The day's selection and its trades, in the backtest's trade-row format."""
    ranked = []
    for sym in candidates:
        atr_d = eligible(daily_by_sym.get(sym, ()), splits.get(sym, ()), spec)
        if atr_d is None:
            continue
        first = opening_bar(bars_by_sym.get(sym, ()), date)
        if first is None:
            continue
        rv = opening_rvol(first, history_profiles.get(sym, ()), bar_minutes, spec)
        if rv is not None and rv >= spec.min_rvol:
            ranked.append((-rv, sym, first, atr_d))
    ranked.sort()
    chosen = ranked[:spec.top_n]
    load_quotes([sym for _, sym, _, _ in chosen])
    sims = [(sym, simulate(bars_by_sym[sym], date, close_hhmm, first, atr_d, spec)) for _, sym, first, atr_d in chosen]
    sims = [(sym, t) for sym, t in sims if t is not None]
    if quotes_many is not None:  # one lookup per moment: many exits share the close
        need: Dict[int, List[str]] = {}
        for sym, t in sims:
            need.setdefault(t["entry_ts"], []).append(sym)
            need.setdefault(t["exit_ts"] - 300, []).append(sym)
        got = {ts: quotes_many(sorted(set(syms)), ts) for ts, syms in need.items()}
        quote_fn = lambda sym, ts: got.get(ts, {}).get(sym)  # noqa: E731
    rows = []
    for sym, t in sims:
        hs_in, sp_in = half_spread(quote_fn(sym, t["entry_ts"]), spec)
        hs_out, sp_out = half_spread(quote_fn(sym, t["exit_ts"] - 300), spec)
        ret = t["side"] * (t["exit_px"] / t["entry_px"] - 1) - hs_in - hs_out - 2 * slip
        rows.append({"symbol": sym, "setup": "orb5", "direction": t["direction"], "entry_ts": t["entry_ts"],
                     "entry_px": t["entry_px"], "exit_ts": t["exit_ts"], "exit_px": t["exit_px"], "exit": t["exit"],
                     "ret": ret, "net": ret - 2 * fee, "entry_spread_bps": sp_in, "exit_spread_bps": sp_out,
                     "r": t["side"] * (t["exit_px"] - t["entry_px"]) / t["stop_dist"]})
    return [sym for _, sym, _, _ in chosen], rows
