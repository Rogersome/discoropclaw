"""Market data: Coinbase Exchange public REST (no key) and CSV replay.

Coinbase payload notes (public docs; parsing is tested against fixtures in tests/):
- candles: [[time, low, high, open, close, volume], ...], newest first, `time` = bucket start.
- book level 2: {"bids": [[price, size, num_orders], ...], "asks": [...], "sequence": n}.
- trades: [{"time", "trade_id", "price", "size", "side"}, ...]. `side` is the MAKER side,
  so the taker (aggressor) side is the opposite. Getting this backwards flips the flow signal.
"""
from __future__ import annotations

import csv
import datetime as dt
import time
from pathlib import Path
from typing import Iterable, List

from .state_engine import BookSnapshot, Candle, Trade

BASE = "https://api.exchange.coinbase.com"


def parse_candles(payload: list, granularity_s: int) -> List[Candle]:
    out = []
    for row in payload:
        t, low, high, op, close, vol = row[:6]
        t = int(t)
        out.append(Candle(t, t + granularity_s, float(op), float(high), float(low), float(close), float(vol)))
    return sorted(out, key=lambda c: c.ts_open)


def parse_book(payload: dict, received_ts: int) -> BookSnapshot:
    bids = tuple((float(p), float(s)) for p, s, *_ in payload.get("bids", []))
    asks = tuple((float(p), float(s)) for p, s, *_ in payload.get("asks", []))
    return BookSnapshot(received_ts, bids, asks)


def _iso_to_ts(s: str) -> int:
    return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def parse_trades(payload: list) -> List[Trade]:
    out = []
    for tr in payload:
        maker = tr["side"]
        taker = "sell" if maker == "buy" else "buy"
        out.append(Trade(_iso_to_ts(tr["time"]), float(tr["price"]), float(tr["size"]), taker))
    return sorted(out, key=lambda t: t.ts)


class CoinbaseFeed:
    def __init__(self, product: str, granularity_s: int = 60, timeout_s: float = 5.0):
        import requests

        self.product = product
        self.granularity_s = granularity_s
        self.timeout_s = timeout_s
        self.session = requests.Session()

    def _get(self, path: str, **params):
        r = self.session.get(f"{BASE}{path}", params=params, timeout=self.timeout_s)
        r.raise_for_status()
        return r.json()

    def candles(self) -> List[Candle]:
        return parse_candles(self._get(f"/products/{self.product}/candles", granularity=self.granularity_s),
                             self.granularity_s)

    def book(self) -> BookSnapshot:
        payload = self._get(f"/products/{self.product}/book", level=2)
        return parse_book(payload, int(time.time()))

    def trades(self) -> List[Trade]:
        return parse_trades(self._get(f"/products/{self.product}/trades", limit=1000))


def read_candles_csv(path: str | Path, granularity_s: int = 60) -> List[Candle]:
    """CSV with header: ts_open,open,high,low,close,volume (unix seconds)."""
    out = []
    with open(path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            t = int(float(row["ts_open"]))
            out.append(Candle(t, t + granularity_s, float(row["open"]), float(row["high"]),
                              float(row["low"]), float(row["close"]), float(row["volume"])))
    return sorted(out, key=lambda c: c.ts_open)


def write_candles_csv(path: str | Path, candles: Iterable[Candle]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ts_open", "open", "high", "low", "close", "volume"])
        for c in candles:
            w.writerow([c.ts_open, c.open, c.high, c.low, c.close, c.volume])
