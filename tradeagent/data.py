"""Market data: Coinbase Exchange or Kraken public REST (no key), Alpaca for US stocks (free
paper-account keys), and CSV replay.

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
from typing import Iterable, List, Optional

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


# ------------------------------------------------------------------ Alpaca (US stocks)
# Endpoint paths, query names, response keys and auth headers follow Alpaca's official Python SDK
# (alpaca-py 0.45: data/historical/stock.py, data/mappings.py, common/rest.py, trading/models.py).
ALPACA_DATA = "https://data.alpaca.markets/v2"
ALPACA_PAPER = "https://paper-api.alpaca.markets/v2"
ALPACA_TIMEFRAMES = {60: "1Min", 300: "5Min", 900: "15Min", 1800: "30Min", 3600: "1Hour"}
US_OPEN_MIN, US_CLOSE_MIN = 9 * 60 + 30, 16 * 60  # regular session, minutes after midnight New York time


def _ny():
    from zoneinfo import ZoneInfo

    return ZoneInfo("America/New_York")  # on Windows this needs the 'tzdata' package


def in_us_regular_session(ts_open: int, granularity_s: int) -> bool:
    """True when the whole candle lies inside 09:30-16:00 New York time on a weekday."""
    import datetime as dt

    t = dt.datetime.fromtimestamp(ts_open, tz=_ny())
    start = t.hour * 60 + t.minute
    return t.weekday() < 5 and start >= US_OPEN_MIN and start + granularity_s / 60 <= US_CLOSE_MIN


def approx_us_session(ts: float) -> dict:
    """Regular-session status from the clock alone (no holidays or early closes): a fallback for
    when Alpaca's market clock cannot be reached."""
    import datetime as dt

    t = dt.datetime.fromtimestamp(ts, tz=_ny())
    m = t.hour * 60 + t.minute + t.second / 60
    is_open = t.weekday() < 5 and US_OPEN_MIN <= m < US_CLOSE_MIN
    return {"is_open": is_open, "minutes_to_close": (US_CLOSE_MIN - m) if is_open else None,
            "next_open": None, "next_close": None, "approximate": True}


def parse_alpaca_bars(payload: dict, symbol: str, granularity_s: int, regular_only: bool = True) -> List[Candle]:
    from .config import parse_utc

    rows = (payload.get("bars") or {}).get(symbol) or []
    out = []
    for b in rows:
        t = parse_utc(b["t"])  # bar start
        if regular_only and not in_us_regular_session(t, granularity_s):
            continue
        out.append(Candle(t, t + granularity_s, float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"]),
                          float(b["v"])))
    return sorted(out, key=lambda c: c.ts_open)


def parse_alpaca_quote(payload: dict, symbol: str, received_ts: int) -> Optional[BookSnapshot]:
    q = (payload.get("quotes") or {}).get(symbol)
    if not q or not q.get("bp") or not q.get("ap"):
        return None  # no two-sided quote (market closed or no IEX quote)
    return BookSnapshot(received_ts, ((float(q["bp"]), float(q.get("bs") or 0)),),
                        ((float(q["ap"]), float(q.get("as") or 0)),))


def parse_alpaca_trades(payload: dict, symbol: str) -> List[Trade]:
    """Stock trade prints carry no aggressor side, so it is estimated with the tick rule:
    a trade above the previous price counts as a buy, below as a sell, equal keeps the last side."""
    from .config import parse_utc

    rows = sorted((payload.get("trades") or {}).get(symbol) or [], key=lambda r: r["t"])
    out, last_px, side = [], None, None
    for r in rows:
        px = float(r["p"])
        if last_px is not None and px != last_px:
            side = "buy" if px > last_px else "sell"
        last_px = px
        if side is not None:
            out.append(Trade(parse_utc(r["t"]), px, float(r["s"]), side))
    return out


def parse_alpaca_latest_trade(payload: dict, symbol: str) -> float:
    return float(payload["trades"][symbol]["p"])


class AlpacaFeed:
    """US stocks from Alpaca's free market data plan (IEX feed). Keys from a free paper account:
    APCA_API_KEY_ID and APCA_API_SECRET_KEY. Only regular-session candles are returned."""

    def __init__(self, product: str, granularity_s: int = 900, timeout_s: float = 10.0):
        import os

        import requests

        if granularity_s not in ALPACA_TIMEFRAMES:
            raise ValueError(f"Alpaca candle sizes: {sorted(ALPACA_TIMEFRAMES)} seconds, got {granularity_s}")
        key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise ValueError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY (from a free Alpaca paper account)")
        self.product = product.upper()
        self.granularity_s = granularity_s
        self.timeout_s = timeout_s
        self.session = requests.Session()
        self.session.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})

    RETRIES = 4  # rate limits (429), server errors and dropped connections: wait 1, 2, 4 s, then give up

    def _get(self, url: str, **params):
        import requests

        for attempt in range(self.RETRIES):
            last = attempt == self.RETRIES - 1
            try:
                r = self.session.get(url, params=params, timeout=self.timeout_s)
            except (requests.ConnectionError, requests.Timeout):
                if last:
                    raise
                self._sleep(2 ** attempt)
                continue
            if r.status_code in (401, 403):
                raise ValueError(f"Alpaca refused the keys (HTTP {r.status_code}): {r.text[:200]}")
            if (r.status_code == 429 or r.status_code >= 500) and not last:
                self._sleep(min(30.0, float(r.headers.get("Retry-After") or 2 ** attempt)))
                continue
            r.raise_for_status()
            return r.json()

    @staticmethod
    def _sleep(seconds: float) -> None:
        time.sleep(seconds)

    def _iso(self, ts: float) -> str:
        import datetime as dt

        return dt.datetime.fromtimestamp(int(ts), tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def candles(self) -> List[Candle]:
        per_day = max(1, int(6.5 * 3600 // self.granularity_s))
        days = int(320 / per_day * 7 / 5) + 6  # ~320 regular-session candles, weekends included
        params = dict(symbols=self.product, timeframe=ALPACA_TIMEFRAMES[self.granularity_s], feed="iex",
                      start=self._iso(time.time() - days * 86400), limit=10000, adjustment="raw")
        merged: dict = {"bars": {self.product: []}}
        for _ in range(10):  # pagination
            page = self._get(f"{ALPACA_DATA}/stocks/bars", **params)
            merged["bars"][self.product] += (page.get("bars") or {}).get(self.product) or []
            if not page.get("next_page_token"):
                break
            params["page_token"] = page["next_page_token"]
        return parse_alpaca_bars(merged, self.product, self.granularity_s)

    def book(self) -> Optional[BookSnapshot]:
        payload = self._get(f"{ALPACA_DATA}/stocks/quotes/latest", symbols=self.product, feed="iex")
        return parse_alpaca_quote(payload, self.product, int(time.time()))

    def trades(self) -> List[Trade]:
        payload = self._get(f"{ALPACA_DATA}/stocks/trades", symbols=self.product, feed="iex", limit=10000,
                            start=self._iso(time.time() - 5 * self.granularity_s))
        return parse_alpaca_trades(payload, self.product)

    def ticker(self) -> float:
        return parse_alpaca_latest_trade(
            self._get(f"{ALPACA_DATA}/stocks/trades/latest", symbols=self.product, feed="iex"), self.product)

    def clock(self) -> dict:
        """{"is_open": bool, "minutes_to_close": float or None, "next_open": iso, "next_close": iso}"""
        from .config import parse_utc

        c = self._get(f"{ALPACA_PAPER}/clock")
        now = parse_utc(c["timestamp"])
        mtc = (parse_utc(c["next_close"]) - now) / 60 if c.get("is_open") else None
        return {"is_open": bool(c.get("is_open")), "minutes_to_close": mtc,
                "next_open": c.get("next_open"), "next_close": c.get("next_close")}


FEEDS = {"coinbase": CoinbaseFeed, "kraken": KrakenFeed, "alpaca": AlpacaFeed}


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
