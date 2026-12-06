"""Market data: Coinbase Exchange or Kraken public REST (no key), and CSV replay.

Internal symbols look like "BTC-USD"; each feed maps them to its own pair names.

Coinbase payload notes (public docs; parsing is tested against fixtures in tests/):
- candles: [[time, low, high, open, close, volume], ...], newest first, `time` = bucket start.
- book level 2: {"bids": [[price, size, num_orders], ...], "asks": [...], "sequence": n}.
- trades: [{"time", "trade_id", "price", "size", "side"}, ...]. `side` is the MAKER side,
  so the taker (aggressor) side is the opposite. Getting this backwards flips the flow signal.

Kraken payload notes (public docs; tested against fixtures):
- every response: {"error": [...], "result": {<pair key>: ..., "last": ...}}; the pair key is
  Kraken's own name (e.g. "XXBTZUSD"), so take the one entry that is not "last".
- OHLC: [time, open, high, low, close, vwap, volume, count], oldest first, `time` = bucket start;
  the newest row is the candle still forming (the state engine drops it by close time).
- Depth: {"asks": [[price, volume, ts], ...], "bids": [...]}, best price first.
- Trades: [price, volume, time, "b"|"s", "m"|"l", misc, trade_id]; "b"/"s" is the side of the
  order that triggered the trade, i.e. the taker side.
"""
from __future__ import annotations

import csv
import datetime as dt
import time
from pathlib import Path
from typing import Iterable, List

from .state_engine import BookSnapshot, Candle, Trade

BASE = "https://api.exchange.coinbase.com"
KRAKEN = "https://api.kraken.com/0/public"
KRAKEN_INTERVALS_MIN = (1, 5, 15, 30, 60, 240, 1440)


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


def parse_coinbase_ticker(payload: dict) -> float:
    return float(payload["price"])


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

    def ticker(self) -> float:
        return parse_coinbase_ticker(self._get(f"/products/{self.product}/ticker"))


def kraken_pair(symbol: str) -> str:
    base, quote = symbol.upper().split("-")
    return ("XBT" if base == "BTC" else base) + quote


def _kraken_result(payload: dict):
    if payload.get("error"):
        raise ValueError(f"Kraken error: {payload['error']}")
    result = payload["result"]
    keys = [k for k in result if k != "last"]
    if len(keys) != 1:
        raise ValueError(f"unexpected Kraken result keys: {keys}")
    return result[keys[0]]


def parse_kraken_ohlc(payload: dict, granularity_s: int) -> List[Candle]:
    out = []
    for row in _kraken_result(payload):
        t = int(row[0])
        out.append(Candle(t, t + granularity_s, float(row[1]), float(row[2]), float(row[3]),
                          float(row[4]), float(row[6])))
    return sorted(out, key=lambda c: c.ts_open)


def parse_kraken_depth(payload: dict, received_ts: int) -> BookSnapshot:
    book = _kraken_result(payload)
    bids = tuple((float(p), float(v)) for p, v, *_ in book.get("bids", []))
    asks = tuple((float(p), float(v)) for p, v, *_ in book.get("asks", []))
    return BookSnapshot(received_ts, bids, asks)


def parse_kraken_trades(payload: dict) -> List[Trade]:
    out = []
    for row in _kraken_result(payload):
        side = {"b": "buy", "s": "sell"}[row[3]]
        out.append(Trade(int(float(row[2])), float(row[0]), float(row[1]), side))
    return sorted(out, key=lambda t: t.ts)


def parse_kraken_ticker(payload: dict) -> float:
    return float(_kraken_result(payload)["c"][0])  # "c" = last trade [price, lot volume]


class KrakenFeed:
    def __init__(self, product: str, granularity_s: int = 900, timeout_s: float = 5.0):
        import requests

        if granularity_s % 60 or granularity_s // 60 not in KRAKEN_INTERVALS_MIN:
            raise ValueError(f"Kraken supports candle sizes {KRAKEN_INTERVALS_MIN} minutes, got {granularity_s}s")
        self.product = product
        self.pair = kraken_pair(product)
        self.granularity_s = granularity_s
        self.timeout_s = timeout_s
        self.session = requests.Session()

    def _get(self, path: str, **params):
        r = self.session.get(f"{KRAKEN}{path}", params={"pair": self.pair, **params}, timeout=self.timeout_s)
        r.raise_for_status()
        return r.json()

    def candles(self) -> List[Candle]:
        return parse_kraken_ohlc(self._get("/OHLC", interval=self.granularity_s // 60), self.granularity_s)

    def book(self) -> BookSnapshot:
        return parse_kraken_depth(self._get("/Depth", count=50), int(time.time()))

    def trades(self) -> List[Trade]:
        return parse_kraken_trades(self._get("/Trades", count=1000))

    def ticker(self) -> float:
        return parse_kraken_ticker(self._get("/Ticker"))


FEEDS = {"coinbase": CoinbaseFeed, "kraken": KrakenFeed}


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
