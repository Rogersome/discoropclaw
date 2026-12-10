"""Alpaca data access for the scanner: payload parsing, pagination, retries, caching, scan_at."""
import time
from types import SimpleNamespace

import pytest

from tradeagent.backtest import scan_at
from tradeagent.config import ScannerConfig
from tradeagent.scanner import ny_ts
from tradeagent.universe import (AlpacaHistory, Session, aggregate_regular, parse_assets, parse_calendar,
                                 parse_daily, parse_intraday, parse_latest_quote, parse_news, parse_splits)
from tradeagent.state_engine import Candle

from .synthetic_market import SyntheticHistory


def test_parse_assets_and_calendar():
    a = parse_assets([
        {"id": "1", "class": "us_equity", "exchange": "NASDAQ", "symbol": "NVDA", "name": "NVIDIA Corporation",
         "status": "active", "tradable": True, "marginable": True, "shortable": True, "easy_to_borrow": True,
         "fractionable": True, "attributes": ["has_options"]},
        {"id": "2", "class": "crypto", "exchange": "CRYPTO", "symbol": "BTC/USD", "name": "Bitcoin", "status": "active",
         "tradable": True},
        {"id": "3", "class": "us_equity", "exchange": "OTC", "symbol": "ABCD", "name": None, "status": "inactive",
         "tradable": False}])
    assert [(x.symbol, x.exchange, x.status, x.tradable) for x in a] == [("ABCD", "OTC", "inactive", False),
                                                                          ("NVDA", "NASDAQ", "active", True)]
    c = parse_calendar([{"date": "2026-11-27", "open": "09:30", "close": "13:00", "session_open": "0400",
                         "session_close": "1700", "settlement_date": "2026-11-30"}])
    assert c == [Session("2026-11-27", "09:30", "13:00")]


def test_parse_bars_daily_and_intraday():
    daily = parse_daily({"SPY": [{"t": "2026-12-04T05:00:00Z", "o": 730, "h": 735, "l": 720, "c": 722.5, "v": 9e7,
                                  "n": 1, "vw": 728}]})
    b = daily["SPY"][0]
    assert (b.date, b.close, b.volume) == ("2026-12-04", 722.5, 9e7)
    assert b.available_ts == ny_ts("2026-12-04", "20:00")
    intra = parse_intraday({"NVDA": [{"t": "2026-12-04T13:05:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 100},
                                     {"t": "2026-12-04T13:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 50}]}, 5)
    assert [c.ts_open for c in intra["NVDA"]] == [ny_ts("2026-12-04", "08:00"), ny_ts("2026-12-04", "08:05")]
    assert intra["NVDA"][1].ts_close - intra["NVDA"][1].ts_open == 300


def test_parse_splits_news_quotes():
    sp = parse_splits({"corporate_actions": {
        "forward_splits": [{"symbol": "NVDA", "new_rate": 10, "old_rate": 1, "ex_date": "2026-06-10",
                            "process_date": "2026-06-10", "cusip": "x"}],
        "reverse_splits": [{"symbol": "ABC", "new_rate": 1, "old_rate": 10, "ex_date": "2026-11-02",
                            "process_date": "2026-11-02", "old_cusip": "a", "new_cusip": "b"}]}})
    assert sp == {"NVDA": ["2026-06-10"], "ABC": ["2026-11-02"]}
    news = parse_news([{"id": 1, "headline": "Nvidia delays filing", "created_at": "2026-12-04T12:00:00Z",
                        "updated_at": "2026-12-04T12:00:00Z", "symbols": ["NVDA", "AMD"], "source": "benzinga",
                        "author": "", "content": "", "summary": "", "url": None}], ["NVDA", "MSFT"])
    assert [n.headline for n in news["NVDA"]] == ["Nvidia delays filing"] and news["MSFT"] == []
    q = parse_latest_quote({"quotes": {"NVDA": [{"t": "2026-12-04T14:09:59.9Z", "ap": 150.02, "as": 2, "bp": 150.0,
                                                 "bs": 3, "ax": "Q", "bx": "Q", "c": ["R"], "z": "C"}]}}, "NVDA")
    assert (q.bid, q.ask) == (150.0, 150.02)
    assert parse_latest_quote({"quotes": {}}, "NVDA") is None


def test_aggregate_regular_session_candles():
    d = "2026-12-04"
    bars = [Candle(ny_ts(d, "09:25"), ny_ts(d, "09:30"), 9, 9, 9, 9, 1)]  # pre-market: ignored
    bars += [Candle(ny_ts(d, "09:30") + i * 300, ny_ts(d, "09:30") + (i + 1) * 300, 10 + i, 11 + i, 9 + i, 10.5 + i, 100)
             for i in range(6)]
    c = aggregate_regular(bars, d, 15, Session(d))
    assert len(c) == 2 and c[0].ts_open == ny_ts(d, "09:30") and c[0].ts_close == ny_ts(d, "09:45")
    assert (c[0].open, c[0].high, c[0].low, c[0].close, c[0].volume) == (10, 13, 9, 12.5, 300)


class FakeHTTP:
    """Scripted responses keyed by URL suffix; records calls."""

    def __init__(self, script):
        self.script, self.calls, self.headers = script, [], {}

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        for suffix, responses in self.script.items():
            if url.endswith(suffix):
                status, body, headers = responses.pop(0) if len(responses) > 1 else responses[0]
                return SimpleNamespace(status_code=status, json=lambda b=body: b, text=str(body), headers=headers,
                                       raise_for_status=lambda s=status: None)
        raise AssertionError(f"unexpected {url}")


def _client(tmp_path, monkeypatch, script):
    monkeypatch.setenv("APCA_API_KEY_ID", "k")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "s")
    h = AlpacaHistory(tmp_path / "cache", per_minute=100000, log=lambda *_: None)
    h.http = FakeHTTP(script)
    return h


def test_pagination_retry_and_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    bar = {"t": "2026-11-02T05:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}
    h = _client(tmp_path, monkeypatch, {"/v2/stocks/bars": [
        (429, {}, {"Retry-After": "0"}),
        (200, {"bars": {"AAA": [bar]}, "next_page_token": "p2"}, {}),
        (200, {"bars": {"AAA": [{**bar, "t": "2026-11-03T05:00:00Z"}], "BBB": [bar]}, "next_page_token": None}, {})]})
    out = h.daily_bars(["AAA", "BBB"], "2026-10-01", "2026-11-03")
    assert [b.date for b in out["AAA"]] == ["2026-11-02", "2026-11-03"] and len(out["BBB"]) == 1
    assert h.http.calls[2][1]["page_token"] == "p2" and h.http.calls[0][1]["adjustment"] == "raw"
    n = len(h.http.calls)
    assert h.daily_bars(["AAA", "BBB"], "2026-10-01", "2026-11-03") == out  # served from cache
    assert len(h.http.calls) == n


def test_unfinished_data_is_not_cached(tmp_path, monkeypatch):
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 86400))
    h = _client(tmp_path, monkeypatch, {"/v2/stocks/bars": [(200, {"bars": {}, "next_page_token": None}, {})]})
    h.daily_bars(["AAA"], "2026-10-01", today)
    h.daily_bars(["AAA"], "2026-10-01", today)
    assert len(h.http.calls) == 2  # fetched again: the window has not finished
    assert not AlpacaHistory._final(time.time() - 600) and AlpacaHistory._final("2026-10-01")


def test_refused_keys_are_reported(tmp_path, monkeypatch):
    h = _client(tmp_path, monkeypatch, {"/v2/assets": [(403, {"message": "forbidden"}, {})]})
    with pytest.raises(ValueError, match="refused"):
        h.assets()


def test_scan_at_end_to_end_on_synthetic_data():
    p = SyntheticHistory(n_stocks=20)
    day = p.dates[-1]
    scfg = ScannerConfig(min_dollar_vol=1e6, min_atr_pct=0.5, max_atr_pct=20.0, top_n=5, rvol_min_days=5)
    res = scan_at(p, scfg, ny_ts(day, "09:25"), log=lambda *_: None)
    assert res.phase == "premarket" and 0 < len(res.watchlist) <= 5
    assert not {"SPY", "QQQ", "XLF", "PINK", "GONE"} & set(res.symbols())
    # S05 has a 0.8% spread: if it was checked it must have been excluded for it
    assert "S05" not in res.symbols()


class SlowHTTP:
    """Answers bar requests for whatever symbols are asked, after `delay` seconds; records start times."""

    def __init__(self, delay):
        import threading

        self.delay, self.starts, self.lock = delay, [], threading.Lock()

    def get(self, url, params=None, timeout=None):
        with self.lock:
            self.starts.append(time.monotonic())
        time.sleep(self.delay)
        bars = {s: [{"t": "2026-11-02T05:00:00Z", "o": 1, "h": 2, "l": 0.5, "c": len(s), "v": 100}]
                for s in params["symbols"].split(",")}
        return SimpleNamespace(status_code=200, json=lambda: {"bars": bars}, text="", headers={},
                               raise_for_status=lambda: None)


def test_requests_overlap_but_starts_stay_spaced(tmp_path, monkeypatch):
    """A slow round trip (about a second from Asia) no longer caps the request rate: several are
    in flight at once, only their starts are spaced, and the result is the same as one at a time."""
    monkeypatch.setenv("APCA_API_KEY_ID", "k")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "s")
    syms = [f"S{i:03d}" for i in range(800)]  # 4 groups of 200
    got = {}
    for workers in (1, 4):
        h = AlpacaHistory(tmp_path / f"c{workers}", per_minute=1200, log=lambda *_: None, workers=workers)
        h.http = SlowHTTP(0.3)
        t = time.monotonic()
        got[workers] = h.daily_bars(syms, "2026-11-02", "2026-11-02")
        got[f"t{workers}"] = time.monotonic() - t
        gaps = [b - a for a, b in zip(h.http.starts, h.http.starts[1:])]
        assert len(h.http.starts) == 4 and min(gaps) >= 0.05 - 0.01  # 1200 a minute: starts 0.05 s apart
    assert got[1] == got[4] and len(got[4]) == 800 and got[4]["S123"][0].close == 4
    assert got["t4"] < 0.6 * got["t1"]
