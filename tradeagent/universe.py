"""Market data for the scanner and its backtest: Alpaca's assets, calendar, multi-symbol daily and
intraday bars, quotes, splits and news, with a disk cache.

Endpoints, query names and response keys follow Alpaca's official Python SDK (alpaca-py 0.45):
  trading  GET /v2/assets, /v2/calendar                       (paper-api.alpaca.markets)
  data     GET /v2/stocks/bars, /v2/stocks/quotes, /v2/stocks/snapshots
           GET /v1/corporate-actions, /v1beta1/news           (data.alpaca.markets)
Free plan: SIP data is available except the most recent 15 minutes; IEX is real-time.
All prices are requested RAW (adjustment=raw): see scanner.py for why.

Survivorship: Alpaca's asset list is today's. Inactive assets (status=inactive) are included to
recover some delisted names, but this is NOT a point-in-time universe. The backtest reports how
many inactive names had data.
"""
from __future__ import annotations

import dataclasses

import gzip
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

from .config import parse_utc
from .scanner import (AssetInfo, DailyBar, NewsItem, Quote, ny_date, ny_minute, ny_ts, volume_profile)
from .state_engine import Candle

DATA = "https://data.alpaca.markets"
TRADING = "https://paper-api.alpaca.markets"


# ------------------------------------------------------------------ what the backtest needs
@dataclass(frozen=True)
class Session:
    date: str
    open: str = "09:30"  # New York clock
    close: str = "16:00"


@dataclass(frozen=True)
class DayData:
    """One symbol on one date: intraday bars (all sessions), the cumulative volume profile and
    15-minute regular-session candles (for the trading agent)."""
    bars: Tuple[Candle, ...]
    profile: Tuple[float, ...]
    candles15: Tuple[Candle, ...]


class HistoryProvider(Protocol):
    def sessions(self, start: str, end: str) -> List[Session]: ...
    def assets(self) -> List[AssetInfo]: ...
    def daily_bars(self, symbols: Sequence[str], start: str, end: str) -> Dict[str, List[DailyBar]]: ...
    def day_data(self, symbols: Sequence[str], date: str) -> Dict[str, DayData]: ...
    def quote_before(self, symbol: str, ts: int) -> Optional[Quote]: ...
    def splits(self, symbols: Sequence[str], start: str, end: str) -> Dict[str, List[str]]: ...
    def news(self, symbols: Sequence[str], start_ts: int, end_ts: int) -> Optional[Dict[str, List[NewsItem]]]: ...


# ------------------------------------------------------------------ parsing (pure, tested with fixtures)
# An exchange ticker: 1-5 capitals, optionally a share class (BRK.B). Alpaca's asset list also
# carries CUSIP-like placeholders for rights, escrows and other corporate-action leftovers
# ("003CVR016", "5326esc96"); its data API refuses a whole request that names one.
PLAIN_TICKER = re.compile(r"^[A-Z]{1,5}(?:[./][A-Z]{1,2})?$")


def parse_assets(payload: list) -> List[AssetInfo]:
    out = []
    for a in payload:
        if a.get("class", "us_equity") != "us_equity":
            continue
        out.append(AssetInfo(a["symbol"], a.get("name") or "", a.get("exchange") or "", a.get("status") or "",
                             bool(a.get("tradable", False))))
    return sorted(out, key=lambda x: x.symbol)


def parse_calendar(payload: list) -> List[Session]:
    return [Session(d["date"], d.get("open", "09:30"), d.get("close", "16:00")) for d in payload]


def parse_daily(bars_by_symbol: Dict[str, list]) -> Dict[str, List[DailyBar]]:
    out = {}
    for sym, rows in bars_by_symbol.items():
        items = []
        for b in rows:
            d = ny_date(parse_utc(b["t"]))
            items.append(DailyBar(d, float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"]), float(b["v"]),
                                  ny_ts(d, "20:00")))
        out[sym] = sorted(items, key=lambda x: x.date)
    return out


def parse_intraday(bars_by_symbol: Dict[str, list], minutes: int) -> Dict[str, List[Candle]]:
    out = {}
    for sym, rows in bars_by_symbol.items():
        items = []
        for b in rows:
            t = parse_utc(b["t"])  # bar start
            items.append(Candle(t, t + minutes * 60, float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"]),
                                float(b["v"])))
        out[sym] = sorted(items, key=lambda c: c.ts_open)
    return out


def parse_splits(payload: dict) -> Dict[str, List[str]]:
    ca = payload.get("corporate_actions") or {}
    out: Dict[str, List[str]] = {}
    for kind in ("forward_splits", "reverse_splits"):
        for r in ca.get(kind) or []:
            out.setdefault(r["symbol"], []).append(str(r["ex_date"])[:10])
    return {k: sorted(set(v)) for k, v in out.items()}


def parse_news(items: list, wanted: Iterable[str]) -> Dict[str, List[NewsItem]]:
    wanted = set(wanted)
    out: Dict[str, List[NewsItem]] = {s: [] for s in wanted}
    for n in items:
        ts = parse_utc(n["created_at"])
        for s in n.get("symbols") or []:
            if s in wanted:
                out[s].append(NewsItem(ts, (n.get("headline") or "")[:200]))
    return {s: sorted(v, key=lambda x: x.ts) for s, v in out.items()}


def parse_latest_quote(payload: dict, symbol: str) -> Optional[Quote]:
    rows = (payload.get("quotes") or {}).get(symbol) or []
    if isinstance(rows, dict):
        rows = [rows]
    for q in rows:
        if q.get("bp") and q.get("ap"):
            return Quote(parse_utc(q["t"]), float(q["bp"]), float(q["ap"]))
    return None


def parse_best_quote(payload: dict, symbol: str, window_s: float = 60.0) -> Optional[Quote]:
    """Best bid and best ask across exchanges from consolidated (SIP) quote records. The SIP carries
    each exchange's own quote, so the single latest record can be one exchange's wide quote rather
    than the market's best: take each exchange's latest bid and ask within window_s of the newest
    record. Falls back to the newest record if that would leave the market locked or crossed."""
    rows = (payload.get("quotes") or {}).get(symbol) or []
    if isinstance(rows, dict):
        rows = [rows]
    recs = sorted(((parse_utc(q["t"]), q) for q in rows if q.get("bp") and q.get("ap")),
                  key=lambda x: x[0], reverse=True)
    if not recs:
        return None
    newest = recs[0][0]
    bids: Dict[str, float] = {}
    asks: Dict[str, float] = {}
    for t, q in recs:
        if newest - t > window_s:
            break
        bids.setdefault(str(q.get("bx", "?")), float(q["bp"]))
        asks.setdefault(str(q.get("ax", "?")), float(q["ap"]))
    bid, ask = max(bids.values()), min(asks.values())
    if not ask > bid > 0:
        q = recs[0][1]
        return Quote(int(newest), float(q["bp"]), float(q["ap"]))
    return Quote(int(newest), bid, ask)


def aggregate_regular(bars: Sequence[Candle], date: str, minutes: int, session: Session) -> Tuple[Candle, ...]:
    """Regular-session candles of `minutes` built from smaller bars (gaps leave no candle)."""
    t0, t1 = ny_ts(date, session.open), ny_ts(date, session.close)
    buckets: Dict[int, List[Candle]] = {}
    for b in bars:
        if t0 <= b.ts_open and b.ts_close <= t1:
            k = t0 + (b.ts_open - t0) // (minutes * 60) * (minutes * 60)
            buckets.setdefault(k, []).append(b)
    out = []
    for k in sorted(buckets):
        bs = sorted(buckets[k], key=lambda c: c.ts_open)
        out.append(Candle(k, min(k + minutes * 60, t1), bs[0].open, max(c.high for c in bs), min(c.low for c in bs),
                          bs[-1].close, sum(c.volume for c in bs)))
    return tuple(out)


def to_day_data(bars: Sequence[Candle], date: str, bar_minutes: int, session: Session) -> DayData:
    return DayData(tuple(bars), volume_profile(bars, date, bar_minutes), aggregate_regular(bars, date, 15, session))


# ------------------------------------------------------------------ Alpaca client with cache
class AlpacaHistory:
    """HistoryProvider backed by Alpaca. Needs APCA_API_KEY_ID / APCA_API_SECRET_KEY.
    Requests go one at a time under a lock (the rate limit is shared), so two threads may use it."""

    thread_safe = True

    def __init__(self, cache_dir: str | Path = "cache/alpaca", feed: str = "sip", bar_minutes: int = 5,
                 timeout_s: float = 30.0, per_minute: int = 180, chunk: int = 100, log: Callable[[str], None] = print,
                 sip_delay_min: int = 15, symbol_directory: Optional[dict] = None, workers: int = 4):
        import requests

        key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise ValueError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY (free Alpaca paper account)")
        self.http = requests.Session()
        self.http.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
        adapter = requests.adapters.HTTPAdapter(pool_maxsize=max(10, 2 * workers))
        self.http.mount("https://", adapter)
        self.workers = workers
        self.cache = Path(cache_dir)
        self.feed, self.bar_minutes, self.timeout_s, self.chunk = feed, bar_minutes, timeout_s, chunk
        self.min_gap = 60.0 / per_minute
        self._last = 0.0
        self.calls = 0
        self.log = log
        self._sessions: Dict[str, Session] = {}
        import threading

        self._lock = threading.Lock()
        # The free plan refuses SIP data from the last 15 minutes: requests end before that.
        self.sip_delay_min = sip_delay_min if feed == "sip" else 0
        self._directory = symbol_directory
        self.notes: List[str] = []

    def _latest_allowed(self) -> float:
        return time.time() - (self.sip_delay_min * 60 + 60) if self.sip_delay_min else float("inf")

    def directory(self) -> dict:
        """Nasdaq symbol directory: Alpaca has no ETF flag, so ETFs are typed from it (as with Databento)."""
        if self._directory is None:
            from .symbol_directory import load_directory

            self._directory, notes = load_directory(self.cache / "symdir")
            for n in notes:
                self.notes.append("Nasdaq symbol directory: " + n)
                self.log("  Nasdaq symbol directory: " + n)
        return self._directory

    # -- plumbing
    def _turn(self) -> None:
        """Wait for this request's start slot. Only the starts are spaced (per_minute); the requests
        themselves may overlap, so a slow round trip (about a second from Asia) does not cap the rate."""
        with self._lock:
            now = time.time()
            start = max(now, self._last + self.min_gap)
            self._last = start
            self.calls += 1
        if start > now:
            time.sleep(start - now)

    def _get(self, url: str, params: dict):
        import requests

        for attempt in range(6):
            self._turn()
            try:
                r = self.http.get(url, params=params, timeout=self.timeout_s)
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 5:
                    raise
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(float(r.headers.get("Retry-After") or 2 ** attempt))
                continue
            if r.status_code in (401, 403):
                raise ValueError(f"Alpaca refused the request (HTTP {r.status_code}): {r.text[:200]}")
            if r.status_code == 422 and "subscription" in r.text.lower():
                raise ValueError(f"your Alpaca data plan does not allow this request: {r.text[:200]}")
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"Alpaca kept failing for {url}")

    def _paged(self, url: str, params: dict, key: str) -> dict:
        """Follow next_page_token; merge `key` (dict of lists, or list) across pages."""
        params = dict(params)
        merged = None
        while True:
            page = self._get(url, params)
            part = page.get(key)
            if isinstance(part, dict):
                merged = merged or {}
                for k, v in part.items():
                    if isinstance(v, list):
                        merged.setdefault(k, []).extend(v)
                    else:
                        merged[k] = v
            elif isinstance(part, list):
                merged = (merged or []) + part
            tok = page.get("next_page_token")
            if not tok:
                return merged if merged is not None else ({} if key != "news" else [])
            params["page_token"] = tok

    @staticmethod
    def _final(end) -> bool:
        """Only data that can no longer change is cached: windows that ended over 2 hours ago."""
        ts = end if isinstance(end, (int, float)) else parse_utc(end if "T" in str(end) else f"{end}T23:59:59-05:00")
        return ts < time.time() - 2 * 3600

    def _cached(self, kind: str, params: dict, fetch: Callable[[], object], keep: bool = True):
        key = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:24]
        path = self.cache / kind / f"{key}.json.gz"
        if path.exists():
            with gzip.open(path, "rt", encoding="utf-8") as f:
                return json.load(f)
        data = fetch()
        if keep:
            import threading

            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}-{threading.get_ident()}.tmp")  # threads may fetch the same key
            with gzip.open(tmp, "wt", encoding="utf-8") as f:
                json.dump(data, f)
            try:
                tmp.replace(path)
            except OSError:  # Windows: another thread is reading or has just written the same file
                tmp.unlink(missing_ok=True)
                if not path.exists():
                    raise
        return data

    def _paged_symbols(self, url: str, params: dict, key: str):
        """_paged for a request naming several symbols. If Alpaca refuses the request as bad (one
        symbol it does not know can do that), split the symbols and ask again, skipping only the
        symbols it refuses on their own."""
        import requests

        refused = self.__dict__.setdefault("_refused", set())
        syms = [x for x in params["symbols"].split(",") if x not in refused]  # once refused, never asked again
        if not syms:
            return {}
        params = {**params, "symbols": ",".join(syms)}
        try:
            return self._paged(url, params, key)
        except requests.HTTPError as e:
            if getattr(e.response, "status_code", None) != 400:
                raise
            if len(syms) == 1:
                refused.add(syms[0])
                note = f"Alpaca refused symbol {syms[0]}; skipped"
                if note not in self.notes:
                    self.notes.append(note)
                return {}
            half = len(syms) // 2
            merged: dict = {}
            for part in (syms[:half], syms[half:]):
                got = self._paged_symbols(url, {**params, "symbols": ",".join(part)}, key)
                for k, v in (got or {}).items():
                    if isinstance(v, list):
                        merged.setdefault(k, []).extend(v)
                    else:
                        merged[k] = v
            return merged

    def _map(self, fn: Callable, items: list) -> list:
        """fn over items with up to `workers` requests in flight; results in the order of items, so
        everything built from them is the same as one at a time."""
        if self.workers <= 1 or len(items) <= 1:
            return [fn(x) for x in items]
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(self.workers, len(items))) as ex:
            return list(ex.map(fn, items))

    def _chunks(self, symbols: Sequence[str], n: Optional[int] = None):
        n = n or self.chunk
        s = sorted(set(symbols))
        for i in range(0, len(s), n):
            yield s[i:i + n]

    # -- HistoryProvider
    def sessions(self, start: str, end: str) -> List[Session]:
        rows = self._cached("calendar", {"start": start, "end": end},
                            lambda: self._get(f"{TRADING}/v2/calendar", {"start": start, "end": end}))
        out = parse_calendar(rows)
        self._sessions.update({s.date: s for s in out})
        return out

    def assets(self) -> List[AssetInfo]:
        today = time.strftime("%Y-%m-%d")
        out = []
        for status in ("active", "inactive"):
            rows = self._cached("assets", {"status": status, "day": today},
                                lambda st=status: self._get(f"{TRADING}/v2/assets",
                                                            {"status": st, "asset_class": "us_equity"}))
            out += parse_assets(rows)
        odd = [a for a in out if not PLAIN_TICKER.match(a.symbol)]
        if odd:
            out = [a for a in out if PLAIN_TICKER.match(a.symbol)]
            note = f"{len(odd)} Alpaca assets whose symbol is not a ticker (rights, escrows, CUSIP placeholders) skipped"
            if note not in self.notes:
                self.notes.append(note)
                self.log("  " + note)
        from .symbol_directory import lookup

        directory = self.directory()
        typed = []
        for a in out:
            listing = lookup(directory, a.symbol)
            typed.append(dataclasses.replace(a, name=listing.name or a.name, fund=listing.etf) if listing else a)
        return typed

    def daily_bars(self, symbols: Sequence[str], start: str, end: str) -> Dict[str, List[DailyBar]]:
        out: Dict[str, List[DailyBar]] = {}
        chunks = list(self._chunks(symbols, 200))
        # through the end of `end` (New York), but never into the window the plan may not read
        end_ts = int(min(ny_ts(end, "23:59") + 59 if len(end) == 10 else parse_utc(end), self._latest_allowed()))
        end_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end_ts))
        def fetch(chunk):
            params = {"symbols": ",".join(chunk), "timeframe": "1Day", "start": start, "end": end_iso,
                      "adjustment": "raw", "feed": self.feed, "limit": 10000}
            return self._cached("daily", params,
                                lambda: self._paged_symbols(f"{DATA}/v2/stocks/bars", params, "bars"),
                                keep=self._final(end_ts))
        for i in range(0, len(chunks), 10):  # in groups of 10, to report progress
            for raw in self._map(fetch, chunks[i:i + 10]):
                out.update(parse_daily(raw))
            if i + 10 <= len(chunks):
                self.log(f"  daily bars: {i + 10}/{len(chunks)} symbol groups")
        return out

    def day_data(self, symbols: Sequence[str], date: str) -> Dict[str, DayData]:
        """All of `date`'s intraday bars for `symbols`, summarised and cached per (date, chunk)."""
        session = self._sessions.get(date) or Session(date)
        out: Dict[str, DayData] = {}
        start, end = ny_ts(date, "04:00"), min(ny_ts(date, "20:00"), int(self._latest_allowed()))
        if end <= start:  # nothing this plan may read yet
            return {sym: to_day_data([], date, self.bar_minutes, session) for sym in symbols}
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        def load(chunk):
            params = {"symbols": ",".join(chunk), "timeframe": f"{self.bar_minutes}Min", "start": iso(start),
                      "end": iso(end), "adjustment": "raw", "feed": self.feed, "limit": 10000}

            def fetch():
                bars = parse_intraday(self._paged_symbols(f"{DATA}/v2/stocks/bars", params, "bars"),
                                      self.bar_minutes)
                return {s: [[c.ts_open, c.open, c.high, c.low, c.close, c.volume] for c in bs] for s, bs in bars.items()}
            return self._cached("intraday", params, fetch, keep=self._final(end))
        chunks = list(self._chunks(symbols))
        for chunk, raw in zip(chunks, self._map(load, chunks)):
            for sym in chunk:
                rows = raw.get(sym) or []
                bars = [Candle(int(r[0]), int(r[0]) + self.bar_minutes * 60, r[1], r[2], r[3], r[4], r[5]) for r in rows]
                out[sym] = to_day_data(bars, date, self.bar_minutes, session)
        return out

    QUOTE_WINDOWS_S = (2, 60, 30 * 60)

    def quotes_before(self, symbols: Sequence[str], ts: int) -> Dict[str, Optional[Quote]]:
        """Best bid and ask just before `ts` for several symbols, in at most one request per window:
        first the last 2 seconds of consolidated quotes (liquid names update hundreds of times a
        second, so a longer first window only downloads more of the same), then the last minute for
        the symbols that had none, then the last 30 minutes for the rest."""
        missing = sorted(set(symbols))
        out: Dict[str, Optional[Quote]] = {s: None for s in missing}
        end = min(ts - 1, int(self._latest_allowed()))
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
        for window in self.QUOTE_WINDOWS_S:
            if not missing:
                break
            def load(chunk, window=window):
                params = {"symbols": ",".join(chunk), "start": iso(end - window), "end": iso(end),
                          "limit": 10000, "sort": "desc", "feed": self.feed}
                return self._cached("quotes_batch", params,
                                    lambda: {"quotes": self._paged_symbols(f"{DATA}/v2/stocks/quotes", params,
                                                                           "quotes")},
                                    keep=self._final(ts))
            chunks = list(self._chunks(missing, 50))
            for chunk, raw in zip(chunks, self._map(load, chunks)):
                for sym in chunk:
                    out[sym] = parse_best_quote(raw, sym) if self.feed == "sip" else parse_latest_quote(raw, sym)
            missing = [s for s in missing if out[s] is None]
        return out

    def quote_before(self, symbol: str, ts: int) -> Optional[Quote]:
        end = min(ts - 1, int(self._latest_allowed()))
        params = {"symbols": symbol, "end": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end)),
                  "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end - 30 * 60)),
                  "limit": 1000, "sort": "desc", "feed": self.feed}
        raw = self._cached("quotes", params, lambda: self._get(f"{DATA}/v2/stocks/quotes", params),
                           keep=self._final(ts))
        return parse_best_quote(raw, symbol) if self.feed == "sip" else parse_latest_quote(raw, symbol)

    def splits(self, symbols: Sequence[str], start: str, end: str) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        for chunk in self._chunks(symbols, 100):
            params = {"symbols": ",".join(chunk), "types": "forward_split,reverse_split", "start": start,
                      "end": end, "limit": 1000}

            def fetch(p=params):
                return {"corporate_actions": self._paged(f"{DATA}/v1/corporate-actions", p, "corporate_actions")}
            out.update(parse_splits(self._cached("splits", params, fetch, keep=self._final(end))))
        return out

    def news(self, symbols: Sequence[str], start_ts: int, end_ts: int) -> Optional[Dict[str, List[NewsItem]]]:
        out: Dict[str, List[NewsItem]] = {}
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        for chunk in self._chunks(symbols, 50):
            params = {"symbols": ",".join(chunk), "start": iso(start_ts), "end": iso(end_ts), "limit": 50,
                      "sort": "asc"}
            raw = self._cached("news", params, lambda p=params: self._paged(f"{DATA}/v1beta1/news", p, "news"),
                               keep=self._final(end_ts))
            out.update(parse_news(raw, chunk))
        return out


# ------------------------------------------------------------------ helpers shared with the backtest
def session_minutes(session: Session) -> Tuple[int, int]:
    h, m = session.open.split(":")
    h2, m2 = session.close.split(":")
    return int(h) * 60 + int(m), int(h2) * 60 + int(m2)


def minutes_to_close(ts: int, session: Session) -> float:
    return session_minutes(session)[1] - ny_minute(ts)
