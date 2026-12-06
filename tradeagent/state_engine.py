"""Deterministic state engine: raw market data in, one compact causal snapshot out.

Causality rule: a snapshot taken at time `now` may only use
  - candles whose close time is <= now (no partially formed candle),
  - an order book received at or before now,
  - trades executed at or before now.
Everything is filtered here, so callers cannot leak future data by passing too much.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

import numpy as np

MIN_CANDLES = 31  # 30 returns for the short volatility window
SHORT_WIN = 30
LONG_WIN = 240
FLOW_WIN_CANDLES = 5
BOOK_LEVELS = 10


@dataclass(frozen=True)
class Candle:
    ts_open: int  # unix seconds
    ts_close: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class BookSnapshot:
    ts: int  # when it was received
    bids: Tuple[Tuple[float, float], ...]  # (price, size), best first
    asks: Tuple[Tuple[float, float], ...]


@dataclass(frozen=True)
class Trade:
    ts: int
    price: float
    size: float
    taker_side: str  # "buy" or "sell"


@dataclass(frozen=True)
class PortfolioView:
    equity: float
    peak_equity: float
    day_start_equity: float
    position_notional: float  # signed, in quote currency, marked at last price
    unrealized_pnl: float


@dataclass(frozen=True)
class Snapshot:
    t: int
    symbol: str
    last_close_ts: int
    price: float
    sig1: float           # per-candle stdev of log returns, last 30
    vol_ratio: float      # sig1 / long-window stdev
    ret1_z: float         # last return / sig1
    mom10_z: float        # 10-candle log return / (sig1*sqrt(10))
    mom60_z: Optional[float]
    eff20: float          # Kaufman efficiency ratio, 0 chop .. 1 straight line
    range_pos20: float    # where the close sits in the 20-candle range, 0..1
    dd_from_high: float   # close / max high over the long window - 1
    vol_z: float          # last candle volume z-score vs 60
    spread_bps: Optional[float]
    imbalance: Optional[float]   # (bid size - ask size) / total, top 10 levels
    depth10_quote: Optional[float]  # quote-currency depth within 10 bps of mid
    flow: Optional[float]        # (taker buy - taker sell) / total, last 5 candles
    n_trades: int
    pos_frac: float       # signed position notional / equity
    upnl_frac: float
    dd_equity: float      # equity / peak - 1
    day_pnl: float        # equity / day start - 1
    extras: dict = field(default_factory=dict)

    def render(self) -> str:
        """Compact single-block text for the fast model. Stable key order, fixed rounding."""

        def f(x, nd=3):
            if x is None:
                return "na"
            if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
                return "na"
            return f"{x:.{nd}f}"

        parts = [
            f"t={self.t}",
            f"sym={self.symbol}",
            f"px={self.price:.6g}",
            f"sig1={f(self.sig1, 5)}",
            f"volr={f(self.vol_ratio, 2)}",
            f"r1z={f(self.ret1_z, 2)}",
            f"m10z={f(self.mom10_z, 2)}",
            f"m60z={f(self.mom60_z, 2)}",
            f"eff20={f(self.eff20, 2)}",
            f"rng20={f(self.range_pos20, 2)}",
            f"ddhi={f(self.dd_from_high, 3)}",
            f"volz={f(self.vol_z, 2)}",
            f"spr_bps={f(self.spread_bps, 2)}",
            f"imb={f(self.imbalance, 2)}",
            f"dep10={f(self.depth10_quote, 0)}",
            f"flow={f(self.flow, 2)}",
            f"ntr={self.n_trades}",
            f"pos={f(self.pos_frac, 3)}",
            f"upnl={f(self.upnl_frac, 4)}",
            f"ddeq={f(self.dd_equity, 4)}",
            f"day={f(self.day_pnl, 4)}",
        ]
        for k in sorted(self.extras):
            parts.append(f"{k}={self.extras[k]}")
        return " ".join(parts)

    def approx_tokens(self) -> int:
        # Conservative: ~3 characters per token for dense key=value numeric text.
        return math.ceil(len(self.render()) / 3)


class NotEnoughData(Exception):
    pass


def _std(x: np.ndarray) -> float:
    return float(np.std(x, ddof=1)) if len(x) > 1 else float("nan")


def build_snapshot(
    now: int,
    symbol: str,
    candles: Sequence[Candle],
    portfolio: PortfolioView,
    book: Optional[BookSnapshot] = None,
    trades: Sequence[Trade] = (),
    granularity_s: int = 60,
) -> Snapshot:
    closed: List[Candle] = sorted((c for c in candles if c.ts_close <= now), key=lambda c: c.ts_close)
    if len(closed) < MIN_CANDLES:
        raise NotEnoughData(f"need {MIN_CANDLES} closed candles, have {len(closed)}")
    closed = closed[-(LONG_WIN + 1):]

    closes = np.array([c.close for c in closed], dtype=float)
    highs = np.array([c.high for c in closed], dtype=float)
    lows = np.array([c.low for c in closed], dtype=float)
    vols = np.array([c.volume for c in closed], dtype=float)
    rets = np.diff(np.log(closes))

    sig1 = _std(rets[-SHORT_WIN:])
    sig_long = _std(rets)
    vol_ratio = sig1 / sig_long if sig_long > 0 else float("nan")
    safe_sig = sig1 if sig1 > 0 else float("nan")

    ret1_z = rets[-1] / safe_sig
    mom10_z = math.log(closes[-1] / closes[-11]) / (safe_sig * math.sqrt(10))
    mom60_z = (
        math.log(closes[-1] / closes[-61]) / (safe_sig * math.sqrt(60)) if len(closes) >= 61 else None
    )

    w = closes[-21:]
    path = float(np.sum(np.abs(np.diff(w))))
    eff20 = abs(w[-1] - w[0]) / path if path > 0 else 0.0
    hi20, lo20 = float(np.max(highs[-20:])), float(np.min(lows[-20:]))
    range_pos20 = (closes[-1] - lo20) / (hi20 - lo20) if hi20 > lo20 else 0.5
    dd_from_high = closes[-1] / float(np.max(highs)) - 1.0

    v60 = vols[-61:-1]
    vstd = _std(v60)
    vol_z = (vols[-1] - float(np.mean(v60))) / vstd if vstd and vstd > 0 else 0.0

    price = float(closes[-1])
    spread_bps = imbalance = depth10 = None
    if book is not None and book.ts <= now and book.bids and book.asks:
        best_bid, best_ask = book.bids[0][0], book.asks[0][0]
        mid = (best_bid + best_ask) / 2
        if best_ask > best_bid > 0:
            spread_bps = (best_ask - best_bid) / mid * 1e4
            bsz = sum(s for _, s in book.bids[:BOOK_LEVELS])
            asz = sum(s for _, s in book.asks[:BOOK_LEVELS])
            imbalance = (bsz - asz) / (bsz + asz) if bsz + asz > 0 else 0.0
            lo, hi = mid * (1 - 10e-4), mid * (1 + 10e-4)
            depth10 = sum(p * s for p, s in book.bids if p >= lo) + sum(p * s for p, s in book.asks if p <= hi)

    flow_start = now - FLOW_WIN_CANDLES * granularity_s
    window = [tr for tr in trades if flow_start < tr.ts <= now]
    flow = None
    if window:
        buy = sum(tr.size for tr in window if tr.taker_side == "buy")
        sell = sum(tr.size for tr in window if tr.taker_side == "sell")
        flow = (buy - sell) / (buy + sell) if buy + sell > 0 else 0.0

    eq = portfolio.equity
    return Snapshot(
        t=now,
        symbol=symbol,
        last_close_ts=closed[-1].ts_close,
        price=price,
        sig1=sig1,
        vol_ratio=vol_ratio,
        ret1_z=float(ret1_z),
        mom10_z=float(mom10_z),
        mom60_z=None if mom60_z is None else float(mom60_z),
        eff20=float(eff20),
        range_pos20=float(range_pos20),
        dd_from_high=float(dd_from_high),
        vol_z=float(vol_z),
        spread_bps=spread_bps,
        imbalance=imbalance,
        depth10_quote=depth10,
        flow=flow,
        n_trades=len(window),
        pos_frac=portfolio.position_notional / eq if eq > 0 else 0.0,
        upnl_frac=portfolio.unrealized_pnl / eq if eq > 0 else 0.0,
        dd_equity=eq / portfolio.peak_equity - 1.0 if portfolio.peak_equity > 0 else 0.0,
        day_pnl=eq / portfolio.day_start_equity - 1.0 if portfolio.day_start_equity > 0 else 0.0,
    )
