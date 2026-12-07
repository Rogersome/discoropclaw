"""Databento as the data source for the scanner and its backtest (HistoryProvider).

Datasets (configurable):
  EQUS.SUMMARY  ohlcv-1d    consolidated daily bars (Nasdaq NLS+ end-of-day statistics)
  EQUS.MINI     ohlcv-1m    1-minute bars aggregated across venues, summed into 5-minute bars
                bbo-1m      top of book sampled each minute (spread checks)
                definition  instrument details (the CFI code is empty in these datasets, so ETFs are
                            typed with Nasdaq Trader's symbol directory: symbol_directory.py)
Point-in-time universe: every symbol with a daily bar on a date traded that day, so names that
were later delisted are included (no survivorship from a current asset list).

Spending: every download is priced with metadata.get_cost first; the run stops before any
request that would take the estimated total above `max_cost` (USD). Downloads are cached; a paid
download is written to disk before it is converted, so a failure afterwards never costs twice.
Symbols: a request for ALL_SYMBOLS comes back without symbol mappings in its metadata, so its
instrument ids are named with symbology.resolve (free).
Record layouts were checked against databento 0.92 / databento-dbn 0.76 (DataFrames from
DBNStore.to_df: OHLCV indexed by ts_event, BBO by ts_recv with bid_px_00/ask_px_00).
"""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import json
import math
import os
import threading
import time
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .config import parse_utc
from .scanner import AssetInfo, DailyBar, NewsItem, Quote, ny_date, ny_minute, ny_ts
from .state_engine import Candle
from .universe import DayData, Session, to_day_data

SPLIT_RATIOS = (2, 3, 4, 5, 8, 10, 15, 20, 25, 30, 40, 50)


class BudgetExceeded(RuntimeError):
    pass


class _KeepAlive:
    """Stands in for the `requests` module inside the Databento SDK, which opens a new HTTPS
    connection for every call. Reusing one connection per thread saves the TLS handshake on each
    request: a few hundred milliseconds per call far from Databento's US servers, and a backtest
    makes thousands of small calls. Anything other than get/post goes to `requests` itself.

    A reused connection can be closed by the server while idle (the backtest is busy simulating),
    so a connection idle for more than IDLE_S is replaced, and a request that fails before any
    response arrives (requests' ConnectionError: dropped connection, network blip) is sent again
    on a fresh one. Nothing was served for such a request, so nothing is billed twice. The same goes
    for answers that carry no data and mean "try later" (429, 502, 503, 504): sent again after a
    growing wait, up to RETRIES times."""

    IDLE_S = 15.0
    RETRIES = 3
    # Answers that mean "not now" and deliver no data (so nothing is billed): sent again after a wait.
    RETRY_STATUS = (429, 502, 503, 504)

    def __init__(self, requests_module, sleep: Callable[[float], None] = time.sleep):
        self._requests = requests_module
        self._local = threading.local()
        self._sleep = sleep

    def _session(self):
        s = getattr(self._local, "session", None)
        if s is not None and time.monotonic() - getattr(self._local, "last", 0.0) > self.IDLE_S:
            s.close()
            s = None
        if s is None:
            s = self._local.session = self._requests.Session()
        return s

    def _call(self, method: str, *args, **kwargs):
        for attempt in range(self.RETRIES + 1):
            s = self._session()
            try:
                response = getattr(s, method)(*args, **kwargs)
            except self._requests.exceptions.ConnectionError:
                s.close()
                self._local.session = None
                if attempt == self.RETRIES:
                    raise
                self._sleep(min(2.0 ** attempt, 8.0))
                continue
            self._local.last = time.monotonic()
            if response.status_code in self.RETRY_STATUS and attempt < self.RETRIES:
                wait = min(5.0 * 2 ** attempt, 60.0)  # a gateway timeout or overload: give it time
                try:
                    wait = max(wait, min(float(response.headers.get("Retry-After", 0)), 120.0))
                except ValueError:
                    pass
                response.close()
                self._sleep(wait)
                continue
            return response

    def get(self, *args, **kwargs):
        return self._call("get", *args, **kwargs)

    def post(self, *args, **kwargs):
        return self._call("post", *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._requests, name)


def enable_keep_alive() -> bool:
    """Make the Databento SDK reuse HTTPS connections. Returns False if its layout is not the one
    this was written against (then nothing changes)."""
    try:
        from databento.common import http
    except ImportError:
        return False
    current = getattr(http, "requests", None)
    if isinstance(current, _KeepAlive):
        return True
    if current is None or not all(hasattr(current, n) for n in ("get", "post", "Session")):
        return False
    http.requests = _KeepAlive(current)
    return True


def _epoch_s(index) -> List[int]:
    """Unix seconds from a tz-aware pandas DatetimeIndex (pandas 1.5 to 3)."""
    import numpy as np

    naive = index.tz_convert("UTC").tz_localize(None)
    return naive.to_numpy().astype("datetime64[s]").astype(np.int64).tolist()


def ohlcv_rows(df) -> List[list]:
    """[symbol, ts_start_s, open, high, low, close, volume] from an OHLCV DataFrame."""
    if df is None or len(df) == 0:
        return []
    ts = _epoch_s(df.index)
    cols = [df[c].tolist() for c in ("symbol", "open", "high", "low", "close", "volume")]
    return [[cols[0][i], ts[i], cols[1][i], cols[2][i], cols[3][i], cols[4][i], cols[5][i]] for i in range(len(ts))]


def bbo_rows(df) -> List[list]:
    """[symbol, ts_s, bid, ask] from a BBO DataFrame (indexed by ts_recv)."""
    if df is None or len(df) == 0:
        return []
    ts = _epoch_s(df.index)
    sym, bid, ask = df["symbol"].tolist(), df["bid_px_00"].tolist(), df["ask_px_00"].tolist()
    return [[sym[i], ts[i], bid[i], ask[i]] for i in range(len(ts))]


def definition_rows(df) -> List[list]:
    """[raw_symbol, cfi, security_type, exchange] from a definition DataFrame."""
    if df is None or len(df) == 0:
        return []
    get = lambda c: df[c].tolist() if c in df.columns else [""] * len(df)
    return [list(r) for r in zip(get("raw_symbol"), get("cfi"), get("security_type"), get("exchange"))]


def daily_from_rows(rows: Iterable[list]) -> Dict[str, List[DailyBar]]:
    """ohlcv-1d rows to DailyBar. The bar's date is its UTC date (Databento daily bars start at
    00:00 UTC); a DailyBar is usable after 20:00 New York that day."""
    out: Dict[str, Dict[str, DailyBar]] = defaultdict(dict)
    for sym, ts, o, h, lo, c, v in rows:
        if not (o and h and lo and c) or any(map(math.isnan, (o, h, lo, c))):
            continue
        d = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).date().isoformat()
        out[sym][d] = DailyBar(d, float(o), float(h), float(lo), float(c), float(v), ny_ts(d, "20:00"))
    return {s: [m[d] for d in sorted(m)] for s, m in out.items()}


def aggregate_minutes(rows: Iterable[list], minutes: int) -> Dict[str, List[Candle]]:
    """1-minute rows to `minutes`-minute candles aligned to the clock (UTC offsets are whole hours)."""
    step = minutes * 60
    buckets: Dict[str, Dict[int, list]] = defaultdict(dict)
    for sym, ts, o, h, lo, c, v in sorted(rows, key=lambda r: (r[0], r[1])):
        k = ts - ts % step
        b = buckets[sym].get(k)
        if b is None:
            buckets[sym][k] = [o, h, lo, c, v]
        else:
            b[1], b[2], b[3], b[4] = max(b[1], h), min(b[2], lo), c, b[4] + v
    return {s: [Candle(k, k + step, *map(float, m[k])) for k in sorted(m)] for s, m in buckets.items()}


def _candles_to_json(cs) -> list:
    return [[c.ts_open, c.ts_close, c.open, c.high, c.low, c.close, c.volume] for c in cs]


def _day_to_json(d: DayData) -> dict:
    return {"bars": _candles_to_json(d.bars), "profile": list(d.profile), "c15": _candles_to_json(d.candles15)}


def _day_from_json(x: dict) -> DayData:
    """Exact inverse of _day_to_json: JSON keeps ints as ints and floats to the last bit."""
    return DayData(tuple(Candle(*c) for c in x["bars"]), tuple(x["profile"]), tuple(Candle(*c) for c in x["c15"]))


def detect_splits(daily: Sequence[DailyBar]) -> List[str]:
    """Fallback when corporate-action data is unavailable: dates where the open is a whole split
    ratio away from the previous close (within 3%). Can mistake a real 50% move for a split."""
    out = []
    for prev, cur in zip(daily, daily[1:]):
        if prev.close <= 0 or cur.open <= 0:
            continue
        r = prev.close / cur.open
        for k in SPLIT_RATIOS:
            if abs(r / k - 1) < 0.03 or abs(r * k - 1) < 0.03:
                out.append(cur.date)
                break
    return out


class DatabentoHistory:
    """HistoryProvider backed by Databento. Needs DATABENTO_API_KEY (or a `client`).
    Safe to call from two threads (the backtest downloads the next day while simulating)."""

    point_in_time_universe = True
    thread_safe = True

    def __init__(self, cache_dir: str | Path = "cache/databento", bar_minutes: int = 5, max_cost: float = 20.0,
                 daily_dataset: str = "EQUS.SUMMARY", intraday_dataset: str = "EQUS.MINI", reference_symbol: str = "SPY",
                 chunk: int = 1000, log: Callable[[str], None] = print, client=None, reference_client=None,
                 symbol_directory: Optional[dict] = None):
        if client is None:
            key = os.environ.get("DATABENTO_API_KEY")
            if not key:
                raise ValueError("set DATABENTO_API_KEY (from your Databento account's API keys page)")
            import databento as db

            enable_keep_alive()
            client = db.Historical(key)
            try:
                reference_client = db.Reference(key)
            except Exception:
                reference_client = None
        self.client, self.ref = client, reference_client
        self.cache = Path(cache_dir)
        self.bar_minutes, self.max_cost, self.chunk = bar_minutes, max_cost, chunk
        self.daily_dataset, self.intraday_dataset, self.reference_symbol = daily_dataset, intraday_dataset, reference_symbol
        self.log = log
        self.estimated_cost = 0.0
        self.calls = 0
        self.notes: List[str] = []
        self._daily_all: Optional[Dict[str, List[DailyBar]]] = None
        self._daily_window = None
        self._sessions: Dict[str, Session] = {}
        self._ranges: Dict[tuple, Optional[int]] = {}
        self._lock = threading.Lock()  # spending, counters and notes
        # Days Databento marks as degraded come from get_dataset_condition into the notes; the
        # SDK's per-request warning about them would only repeat it on screen.
        warnings.filterwarnings("ignore", message=r".*reduced quality.*")
        self._directory = symbol_directory  # Nasdaq symbol directory (ETF flags, names); loaded when needed

    def directory(self) -> dict:
        if self._directory is None:
            from .symbol_directory import load_directory

            self._directory, notes = load_directory(self.cache / "symdir")
            for n in notes:
                self.notes.append("Nasdaq symbol directory: " + n)
                self.log("  Nasdaq symbol directory: " + n)
        return self._directory

    # -- plumbing
    def _key(self, kind: str, params: dict) -> Path:
        h = hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:24]
        return self.cache / kind / f"{h}.json.gz"

    def _load(self, path: Path):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)

    def _save(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(data, f)
        tmp.replace(path)

    def cost_of(self, **params) -> float:
        return float(self.client.metadata.get_cost(**params))

    def _fetch(self, kind: str, params: dict, convert: Callable, keep: bool = True):
        path = self._key(kind, params)
        if path.exists():
            return self._load(path)
        raw = path.with_name(path.name.replace(".json.gz", ".dbn"))
        store = None
        if raw.exists():
            if keep:  # paid for by an earlier run that stopped before converting it
                import databento as db

                store = db.DBNStore.from_file(raw)
            else:
                raw.unlink()
        if store is None:
            cost = self.cost_of(**params)
            with self._lock:  # check and reserve together: two threads must not both pass the check
                if self.estimated_cost + cost > self.max_cost:
                    raise BudgetExceeded(
                        f"next download ({kind}, about ${cost:.2f}) would take the estimated spend to "
                        f"${self.estimated_cost + cost:.2f}, above the ${self.max_cost:.2f} limit. Raise --max-cost "
                        f"to continue (cached data is kept, so nothing already downloaded is paid for twice).")
                self.estimated_cost += cost
                self.calls += 1
                if cost >= 0.005:  # the many tiny quote downloads would drown the progress lines
                    self.log(f"  downloading {params['dataset']} {params['schema']} ({kind}): about ${cost:.2f}, "
                             f"${self.estimated_cost:.2f} of ${self.max_cost:.2f} so far")
            store = self.client.timeseries.get_range(**params)
            if keep and hasattr(store, "to_file"):
                raw.parent.mkdir(parents=True, exist_ok=True)
                part = raw.with_suffix(".part")
                store.to_file(part)
                part.replace(raw)  # whole or not at all: a run stopped mid-write leaves no broken file
        data = convert(self._frame(store, params))
        if keep:
            self._save(path, data)
        if raw.exists():
            raw.unlink()
        return data

    def _frame(self, store, params: dict):
        """The response as a DataFrame with a symbol on every row. An ALL_SYMBOLS response has no
        symbol mappings in its metadata (the symbol column is empty): name the instrument ids with
        symbology.resolve, which is not billed."""
        df = store.to_df()
        if len(df) == 0 or "symbol" not in df.columns or "instrument_id" not in df.columns or df["symbol"].notna().all():
            return df
        failed = []
        try:
            store.insert_symbology_json(store.request_symbology(self.client), clear_existing=False)
            df = store.to_df()
        except Exception as e:
            failed.append(f"resolve ALL_SYMBOLS: {type(e).__name__}: {e}")
        missing = sorted({int(x) for x in df.loc[df["symbol"].isna(), "instrument_id"]})
        if missing:
            d0 = str(params["start"])[:10]
            d1 = dt.datetime.fromtimestamp(parse_utc(str(params["end"]) if "T" in str(params["end"])
                                                     else f"{params['end']}T00:00:00Z") + 86399,
                                           tz=dt.timezone.utc).date().isoformat()  # exclusive end, rounded up
            for i in range(0, len(missing), 2000):
                try:
                    res = self.client.symbology.resolve(dataset=params["dataset"], symbols=[str(x) for x in missing[i:i + 2000]],
                                                        stype_in="instrument_id", stype_out="raw_symbol",
                                                        start_date=d0, end_date=d1)
                    store.insert_symbology_json(res, clear_existing=False)
                except Exception as e:
                    failed.append(f"resolve instrument ids: {type(e).__name__}: {e}")
                    break
            df = store.to_df()
        unnamed = int(df["symbol"].isna().sum())
        if unnamed == len(df):
            raise RuntimeError(
                f"Databento returned {len(df)} {params['schema']} records without symbol names and the symbology "
                f"lookup did not name them ({'; '.join(failed) or 'no mappings returned'}). The download is kept "
                f"in the cache, so running again does not pay for it twice.")
        if unnamed:
            self.notes.append(f"{params['dataset']} {params['schema']}: {unnamed} of {len(df)} records had "
                              f"instrument ids with no symbol and were dropped")
            df = df[df["symbol"].notna()]
        return df

    @staticmethod
    def _final(end_ts: float) -> bool:
        return end_ts < time.time() - 6 * 3600

    def available_end(self, dataset: str, schema: str) -> Optional[int]:
        """Exclusive end (unix s) of what the dataset has published for a schema, or None."""
        key = (dataset, schema)
        if key not in self._ranges:
            try:
                r = self.client.metadata.get_dataset_range(dataset)
                end = ((r.get("schema") or {}).get(schema) or {}).get("end") or r.get("end")
                self._ranges[key] = parse_utc(str(end)) if end else None
            except Exception as e:
                self.notes.append(f"available range of {dataset} unknown ({type(e).__name__})")
                self._ranges[key] = None
        return self._ranges[key]

    def _clamp(self, dataset: str, schema: str, end_ts: int) -> Tuple[int, bool]:
        """Trim a request's end to what the dataset has published. Returns (end, trimmed)."""
        a = self.available_end(dataset, schema)
        return (a, True) if a is not None and end_ts > a else (end_ts, False)

    @staticmethod
    def _iso(ts: float) -> str:
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _chunks(self, symbols: Iterable[str]):
        s = sorted(set(symbols))
        for i in range(0, len(s), self.chunk):
            yield s[i:i + self.chunk]

    # -- daily data drives the calendar and the universe
    def _load_daily(self, start: str, end: str) -> Dict[str, List[DailyBar]]:
        if self._daily_all is not None and self._daily_window == (start, end):
            return self._daily_all
        end_ts, _ = self._clamp(self.daily_dataset, "ohlcv-1d", parse_utc(f"{end}T00:00:00Z") + 86400)
        params = dict(dataset=self.daily_dataset, schema="ohlcv-1d", symbols="ALL_SYMBOLS", stype_in="raw_symbol",
                      start=start, end=self._iso(end_ts))
        rows = self._fetch("daily", params, ohlcv_rows, keep=self._final(min(ny_ts(end, "20:00"), end_ts)))
        self._daily_all = daily_from_rows(rows)
        self._daily_window = (start, end)
        return self._daily_all

    def sessions(self, start: str, end: str) -> List[Session]:
        daily = self._load_daily(start, end)
        ref = daily.get(self.reference_symbol) or []
        if not ref:
            sample = ", ".join(sorted(map(str, daily))[:5])
            raise RuntimeError(f"no daily bars for {self.reference_symbol} in {self.daily_dataset} from {start} to {end} "
                               f"({len(daily)} symbols received{': ' + sample if sample else ''})")
        dates = [b.date for b in ref]
        self._note_conditions(dates)
        closes = self._early_closes(dates)
        out = [Session(d, "09:30", closes.get(d, "16:00")) for d in dates]
        self._sessions = {x.date: x for x in out}
        return out

    def _note_conditions(self, dates: List[str]) -> None:
        """Sessions Databento marks as degraded, pending or missing (metadata, not billed)."""
        if not dates or getattr(self, "_conditions_window", None) == (dates[0], dates[-1]):
            return
        self._conditions_window = (dates[0], dates[-1])
        wanted = set(dates)
        for ds in dict.fromkeys((self.daily_dataset, self.intraday_dataset)):
            try:
                rows = self.client.metadata.get_dataset_condition(ds, start_date=dates[0], end_date=dates[-1])
            except Exception as e:
                self.notes.append(f"{ds}: data quality by date unavailable ({type(e).__name__})")
                continue
            bad = [f"{r.get('date')} ({r.get('condition')})" for r in rows
                   if str(r.get("date"))[:10] in wanted and r.get("condition") not in (None, "available")]
            if bad:
                self.notes.append(f"{ds}: Databento marks {len(bad)} session(s) as not fully available: "
                                  + ", ".join(bad[:12]) + (", ..." if len(bad) > 12 else ""))

    def _early_closes(self, dates: List[str]) -> Dict[str, str]:
        """Half days (13:00 close) from the reference symbol's hourly bars: almost no volume
        between 13:00 and 16:00 compared with the morning."""
        if not dates:
            return {}
        end_ts, _ = self._clamp(self.intraday_dataset, "ohlcv-1h", ny_ts(dates[-1], "20:00"))
        params = dict(dataset=self.intraday_dataset, schema="ohlcv-1h", symbols=[self.reference_symbol],
                      stype_in="raw_symbol", start=self._iso(ny_ts(dates[0], "04:00")), end=self._iso(end_ts))
        try:
            rows = self._fetch("hourly_ref", params, ohlcv_rows, keep=self._final(end_ts))
        except BudgetExceeded:
            raise
        except Exception as e:  # not fatal: assume normal closes, and say so
            self.notes.append(f"early-close detection unavailable ({type(e).__name__}); all sessions assumed to close at 16:00")
            return {}
        morning, afternoon = defaultdict(float), defaultdict(float)
        for _, ts, *_ohlc, v in rows:
            d, m = ny_date(ts), ny_minute(ts)
            if 9 * 60 + 30 <= m < 13 * 60:
                morning[d] += v
            elif 13 * 60 <= m < 16 * 60:
                afternoon[d] += v
        return {d: "13:00" for d in dates if morning[d] > 0 and afternoon[d] < 0.05 * morning[d]}

    def assets(self) -> List[AssetInfo]:
        """Every symbol with a daily bar in the window; status 'inactive' when it stopped trading
        before the window ended. CFI codes from a few definition snapshots across the window."""
        if self._daily_all is None:
            raise RuntimeError("call sessions() first")
        daily = self._daily_all
        dates = sorted({b.date for bars in daily.values() for b in bars})
        last = dates[-1] if dates else ""
        snaps = sorted({dates[i] for i in range(0, len(dates), 20)} | ({last} if last else set()))
        info: Dict[str, list] = {}
        for d in snaps:
            d_end, _ = self._clamp(self.intraday_dataset, "definition", parse_utc(f"{d}T00:00:00Z") + 86400)
            params = dict(dataset=self.intraday_dataset, schema="definition", symbols="ALL_SYMBOLS",
                          stype_in="raw_symbol", start=d, end=self._iso(d_end))
            try:
                for sym, cfi, stype, exch in self._fetch("definitions", params, definition_rows,
                                                         keep=self._final(min(ny_ts(d, "20:00"), d_end))):
                    info.setdefault(sym, [cfi or "", stype or "", exch or ""])
            except BudgetExceeded:
                raise
            except Exception as e:
                self.notes.append(f"definitions for {d} unavailable ({type(e).__name__}); ETFs fall back to name rules")
        from .symbol_directory import lookup

        directory = self.directory()
        out = []
        for sym, bars in sorted(daily.items()):
            cfi, _stype, exch = info.get(sym, ["", "", ""])
            status = "active" if bars and bars[-1].date == last else "inactive"
            listing = None if cfi else lookup(directory, sym)
            out.append(AssetInfo(sym, listing.name if listing else "", exch or (listing.exchange if listing else ""),
                                 status, True, cfi, fund=listing.etf if listing else None))
        n_cfi = sum(1 for a in out if a.cfi)
        n_listed = sum(1 for a in out if a.fund is not None)
        unknown = [a for a in out if not a.cfi and a.fund is None]
        msg = (f"asset types: {n_cfi} of {len(out)} symbols by CFI code, {n_listed} by today's Nasdaq symbol directory "
               f"({sum(1 for a in out if a.fund)} ETFs); {len(unknown)} not typed ({sum(a.status == 'inactive' for a in unknown)} "
               f"of them stopped trading in the window), so kept as stocks")
        self.notes.append(msg)
        self.log("  " + msg)
        if not directory:
            self.log("  WARNING: no symbol directory, so ETFs cannot be told from stocks: see the notes")
        return out

    def daily_bars(self, symbols: Sequence[str], start: str, end: str) -> Dict[str, List[DailyBar]]:
        daily = self._load_daily(start, end)
        wanted = set(symbols)
        return {s: [b for b in bars if start <= b.date <= end] for s, bars in daily.items() if s in wanted}

    # -- intraday
    def day_data(self, symbols: Sequence[str], date: str) -> Dict[str, DayData]:
        session = self._sessions.get(date) or Session(date)
        t0 = ny_ts(date, "04:00")
        t1, _ = self._clamp(self.intraday_dataset, "ohlcv-1m", ny_ts(date, "20:00"))
        out: Dict[str, DayData] = {}
        for chunk in self._chunks(symbols):
            params = dict(dataset=self.intraday_dataset, schema="ohlcv-1m", symbols=chunk, stype_in="raw_symbol",
                          start=self._iso(t0), end=self._iso(t1))
            # the 5-minute bars, profile and 15-minute candles built from the minute data are cached
            # too: loading them is several times faster than rebuilding them from minute rows
            built = self._key("day_built", {**params, "bar_minutes": self.bar_minutes, "close": session.close,
                                            "format": 1})
            if built.exists():
                saved = self._load(built)
                for sym in chunk:
                    out[sym] = _day_from_json(saved[sym]) if sym in saved else \
                        to_day_data([], date, self.bar_minutes, session)
                continue
            rows = self._fetch("minute", params, ohlcv_rows, keep=self._final(t1))
            bars = aggregate_minutes(rows, self.bar_minutes)
            for sym in chunk:
                out[sym] = to_day_data(bars.get(sym, []), date, self.bar_minutes, session)
            if self._final(t1):
                self._save(built, {sym: _day_to_json(out[sym]) for sym in chunk})
        return out

    def estimate_day_data_cost(self, need: Dict[str, set]) -> float:
        """Estimated cost of every intraday download the backtest plans (cached ones excluded)."""
        total = 0.0
        for date, syms in sorted(need.items()):
            t0 = ny_ts(date, "04:00")
            t1, _ = self._clamp(self.intraday_dataset, "ohlcv-1m", ny_ts(date, "20:00"))
            for chunk in self._chunks(syms):
                params = dict(dataset=self.intraday_dataset, schema="ohlcv-1m", symbols=chunk, stype_in="raw_symbol",
                              start=self._iso(t0), end=self._iso(t1))
                if not self._key("minute", params).exists():
                    total += self.cost_of(**params)
        return total

    def quotes_before(self, symbols: Sequence[str], ts: int) -> Dict[str, Optional[Quote]]:
        """Latest top-of-book (sampled each minute) strictly before `ts`, for several symbols at once."""
        end_ts, _ = self._clamp(self.intraday_dataset, "bbo-1m", ts)
        params = dict(dataset=self.intraday_dataset, schema="bbo-1m", symbols=sorted(set(symbols)),
                      stype_in="raw_symbol", start=self._iso(ts - 30 * 60), end=self._iso(end_ts))
        rows = self._fetch("bbo", params, bbo_rows, keep=self._final(end_ts))
        best: Dict[str, Quote] = {}
        for sym, t, bid, ask in rows:
            if t < ts and bid and ask and not (math.isnan(bid) or math.isnan(ask)) and ask > bid:
                if sym not in best or t > best[sym].ts:
                    best[sym] = Quote(int(t), float(bid), float(ask))
        return {s: best.get(s) for s in symbols}

    def session_quotes(self, symbols: Sequence[str], date: str) -> Dict[str, List[Quote]]:
        """Top of book sampled each minute from 08:30 to the close, for several symbols: one request
        per symbol per day instead of one per check. Callers use only quotes stamped before the
        time they act at (the backtest's _DayQuotes does)."""
        session = self._sessions.get(date) or Session(date)
        t0 = ny_ts(date, "08:30")
        t1, _ = self._clamp(self.intraday_dataset, "bbo-1m", ny_ts(date, session.close or "16:00"))
        out: Dict[str, List[Quote]] = {s: [] for s in symbols}
        for chunk in self._chunks(symbols):
            params = dict(dataset=self.intraday_dataset, schema="bbo-1m", symbols=chunk, stype_in="raw_symbol",
                          start=self._iso(t0), end=self._iso(t1))
            for sym, t, bid, ask in self._fetch("bbo_day", params, bbo_rows, keep=self._final(t1)):
                if sym in out and bid and ask and not (math.isnan(bid) or math.isnan(ask)) and ask > bid > 0:
                    out[sym].append(Quote(int(t), float(bid), float(ask)))
        for qs in out.values():
            qs.sort(key=lambda q: q.ts)
        return out

    def quote_before(self, symbol: str, ts: int) -> Optional[Quote]:
        return self.quotes_before([symbol], ts).get(symbol)

    # -- corporate actions
    def splits(self, symbols: Sequence[str], start: str, end: str) -> Dict[str, List[str]]:
        """Split ex-dates from Databento's corporate-actions reference data when the account has
        it; otherwise detected from prices (see detect_splits)."""
        wanted = set(symbols)
        if self.ref is not None:
            try:
                events = self.ref.corporate_actions.list_events()
                codes = [code for code, meta in events.items()
                         if any(w in json.dumps(meta).lower() for w in ("split", "consolidation"))]
                df = self.ref.corporate_actions.get_range(start=start, end=end, symbols=sorted(wanted), events=codes,
                                                          countries=["US"])
                sym_col = next(c for c in ("symbol", "raw_symbol", "local_code") if c in df.columns)
                date_col = next((c for c in ("ex_date", "effective_date", "event_date") if c in df.columns), None)
                dates = df[date_col].tolist() if date_col else list(df.index)
                out: Dict[str, List[str]] = defaultdict(list)
                for s, d in zip(df[sym_col].tolist(), dates):
                    if s in wanted and d is not None and str(d) != "NaT":
                        out[s].append(str(d)[:10])
                self.notes.append(f"splits from Databento corporate actions ({sum(map(len, out.values()))} found)")
                return {k: sorted(set(v)) for k, v in out.items()}
            except Exception as e:
                self.notes.append(f"corporate actions unavailable ({type(e).__name__}); splits detected from prices")
        else:
            self.notes.append("no reference client; splits detected from prices")
        daily = self._daily_all or {}
        return {s: detect_splits(daily[s]) for s in wanted if s in daily and detect_splits(daily[s])}

    def news(self, symbols, start_ts, end_ts) -> Optional[Dict[str, List[NewsItem]]]:
        return None  # Databento has no news: the catalyst feature stays unknown (hook left in place)

    # -- checks before spending
    def check(self) -> List[str]:
        """Datasets and schemas this source needs, and whether pre-market minutes exist."""
        lines = []
        for ds, schemas in ((self.daily_dataset, ["ohlcv-1d"]),
                            (self.intraday_dataset, ["ohlcv-1m", "ohlcv-1h", "bbo-1m", "definition"])):
            try:
                have = set(self.client.metadata.list_schemas(ds))
                missing = [x for x in schemas if x not in have]
                line = f"{ds}: " + ("all needed schemas available" if not missing else f"MISSING {missing}")
                end = self.available_end(ds, schemas[0])
                if end is not None:  # a request ending later is refused (HTTP 422); requests are trimmed to this
                    line += f"; published through {self._iso(end)}"
                lines.append(line)
            except Exception as e:
                lines.append(f"{ds}: cannot list schemas ({type(e).__name__}: {e})")
        d = self.directory()
        listings = {id(v): v for v in d.values()}.values()
        lines.append(f"Nasdaq symbol directory: {len(listings)} listings, {sum(1 for x in listings if x.etf)} ETFs"
                     if d else "Nasdaq symbol directory: NOT available (ETFs cannot be told from stocks)")
        return lines
