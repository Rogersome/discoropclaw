"""Databento source: real DBN records built offline (no network), a fake client, budget and cache."""
import datetime as dt
import io
from types import SimpleNamespace as NS

import pytest

db = pytest.importorskip("databento")
dbn = pytest.importorskip("databento_dbn")

from tradeagent.databento_source import (BudgetExceeded, DatabentoHistory, aggregate_minutes, bbo_rows,  # noqa: E402
                                         daily_from_rows, detect_splits, ohlcv_rows)
from tradeagent.config import parse_utc  # noqa: E402
from tradeagent.config import ScannerConfig  # noqa: E402
from tradeagent.scanner import DailyBar, filter_asset_type, ny_ts  # noqa: E402
from tradeagent.symbol_directory import parse_directory  # noqa: E402

PX = 1_000_000_000  # DBN fixed-point scale


def ns(ts):
    return int(ts) * 10 ** 9


def store(schema, records, symbols, all_symbols=False):
    """A DBNStore exactly as the SDK would return it, built from records. An ALL_SYMBOLS request comes
    back with no symbol mappings in its metadata, as Databento sends it."""
    iid = {s: 1000 + i for i, s in enumerate(symbols)}
    d0, d1 = dt.date(2026, 1, 1), dt.date(2027, 1, 1)
    maps = [] if all_symbols else [NS(raw_symbol=s, intervals=[NS(start_date=d0, end_date=d1, symbol=str(iid[s]))])
                                   for s in symbols]
    meta = dbn.Metadata(dataset="EQUS.MINI", start=ns(1.7e9), stype_in=dbn.SType.RAW_SYMBOL,
                        stype_out=dbn.SType.INSTRUMENT_ID, schema=schema,
                        symbols=["ALL_SYMBOLS"] if all_symbols else list(symbols), end=ns(1.9e9), mappings=maps)
    buf = io.BytesIO()
    buf.write(bytes(meta))
    for r in records(iid):
        buf.write(bytes(r))
    return db.DBNStore.from_bytes(buf.getvalue())


def ohlcv(rtype, rows):
    """rows: (symbol, ts_s, o, h, l, c, v)"""
    def make(iid):
        return [dbn.OHLCVMsg(rtype=rtype, publisher_id=1, instrument_id=iid[s], ts_event=ns(t), open=int(o * PX),
                             high=int(h * PX), low=int(lo * PX), close=int(c * PX), volume=int(v))
                for s, t, o, h, lo, c, v in rows]
    return make


def bbo(rows):
    def make(iid):
        return [dbn.BBOMsg(rtype=dbn.RType.BBO_1M, publisher_id=1, instrument_id=iid[s], ts_event=ns(t),
                           price=int(b * PX), size=1, side=dbn.Side.NONE, ts_recv=ns(t),
                           levels=dbn.BidAskPair(bid_px=int(b * PX), ask_px=int(a * PX), bid_sz=1, ask_sz=1,
                                                 bid_ct=1, ask_ct=1))
                for s, t, b, a in rows]
    return make


DATES = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]


def utc_midnight(d):
    return int(dt.datetime.fromisoformat(d).replace(tzinfo=dt.timezone.utc).timestamp())


class FakeClient:
    """Answers get_range from fixtures, prices every request, records calls."""

    def __init__(self, cost=0.5, resolve_works=True):
        self.cost, self.calls, self.cost_calls, self.resolve_works, self.resolve_calls = cost, [], 0, resolve_works, []
        daily = [(s, utc_midnight(d), 10, 11, 9, 10 + i * 0.1, 1e6) for s in ("SPY", "AAA", "OLD") for i, d in enumerate(DATES)
                 if not (s == "OLD" and d > "2026-12-02")]
        self.fixtures = {
            "ohlcv-1d": store(dbn.Schema.OHLCV_1D, ohlcv(dbn.RType.OHLCV_1D, daily), ["SPY", "AAA", "OLD"],
                              all_symbols=True),
            # SPY hourly: Dec 3 is a half day (nothing after 13:00)
            "ohlcv-1h": store(dbn.Schema.OHLCV_1H, ohlcv(dbn.RType.OHLCV_1H, [
                ("SPY", ny_ts(d, f"{h:02d}:00"), 1, 1, 1, 1, 0 if (d == "2026-12-03" and h >= 13) else 1000)
                for d in DATES for h in range(10, 16)]), ["SPY"]),
            "ohlcv-1m": store(dbn.Schema.OHLCV_1M, ohlcv(dbn.RType.OHLCV_1M, [
                ("AAA", ny_ts("2026-12-04", "09:30") + 60 * i, 10 + i, 10.5 + i, 9.5 + i, 10.2 + i, 100) for i in range(7)
            ] + [("AAA", ny_ts("2026-12-04", "08:00"), 9.9, 9.9, 9.9, 9.9, 50)]), ["AAA"]),
            "bbo-1m": store(dbn.Schema.BBO_1M, bbo([
                ("AAA", ny_ts("2026-12-04", "09:08"), 10.00, 10.02),
                ("AAA", ny_ts("2026-12-04", "09:09"), 10.01, 10.02),
                ("AAA", ny_ts("2026-12-04", "09:10"), 1.00, 99.0)]), ["AAA"]),  # at the cutoff: must be ignored
        }
        import pandas as pd
        self.definitions = pd.DataFrame({"raw_symbol": ["SPY", "AAA", "OLD"], "cfi": ["CEOGEU", "ESVUFR", "ESVUFR"],
                                         "security_type": ["", "", ""], "exchange": ["ARCX", "XNAS", "XNYS"]})
        self.timeseries = NS(get_range=self._get_range)
        self.symbology = NS(resolve=self._resolve)
        self.names = {1000: "SPY", 1001: "AAA", 1002: "OLD"}  # instrument ids of the daily fixture
        self.available_end = "2026-12-05T00:00:00+00:00"  # like EQUS.SUMMARY on a weekend: through Friday
        self.conditions = [{"date": "2026-12-02", "condition": "degraded", "last_modified_date": "2026-12-03"},
                           {"date": "2026-11-29", "condition": "missing", "last_modified_date": None},  # a Sunday
                           {"date": "2026-12-03", "condition": "available", "last_modified_date": "2026-12-04"}]
        self.metadata = NS(get_cost=self._get_cost, get_dataset_range=self._range,
                           get_dataset_condition=lambda ds, start_date=None, end_date=None: self.conditions,
                           list_schemas=lambda ds: ["ohlcv-1d", "ohlcv-1m", "ohlcv-1h", "bbo-1m", "definition"])

    def _range(self, dataset):
        return {"start": "2026-01-01T00:00:00+00:00", "end": self.available_end,
                "schema": {"ohlcv-1d": {"start": "2026-01-01T00:00:00+00:00", "end": self.available_end}}}

    def _resolve(self, dataset, symbols, stype_in, stype_out, start_date, end_date=None):
        self.resolve_calls.append(dict(symbols=list(symbols), stype_in=str(stype_in), start_date=str(start_date),
                                       end_date=str(end_date)))
        if not self.resolve_works or "ALL_SYMBOLS" in symbols:
            raise RuntimeError("400 symbology_invalid_request")
        return {"result": {s: [{"d0": "2026-01-01", "d1": "2027-01-01", "s": self.names[int(s)]}] for s in symbols},
                "symbols": list(symbols), "stype_in": str(stype_in), "stype_out": str(stype_out),
                "start_date": str(start_date), "end_date": str(end_date), "partial": [], "not_found": [],
                "message": "OK", "status": 0}

    def _get_cost(self, **p):
        self.cost_calls += 1
        return self.cost

    def _get_range(self, **p):
        self.calls.append(p)
        if parse_utc(p["end"]) > parse_utc(self.available_end):
            raise RuntimeError("422 data_end_after_available_end")  # what Databento does
        if p["schema"] == "definition":
            return NS(to_df=lambda: self.definitions)
        if p["schema"] == "bbo-1m" and "AAA" not in p["symbols"]:
            return store(dbn.Schema.BBO_1M, bbo([]), p["symbols"])  # nothing quoted
        if p["schema"] == "ohlcv-1d":
            import warnings
            from databento.common.error import BentoWarning
            warnings.warn(BentoWarning("The streaming request contained one or more days which have reduced "
                                          "quality: 2026-12-02 (degraded). See: https://databento.com/docs"))
        return self.fixtures[p["schema"]]


SYMDIR = parse_directory(
    "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
    "SPY|SPDR S&P 500 ETF Trust|P|SPY|Y|100|N|SPY\n"
    "AAA|Triple A Corp. Common Stock|N|AAA|N|100|N|AAA\n"
    "File Creation Time: 1204202618:01|||||||\n")


def provider(tmp_path, **kw):
    return DatabentoHistory(tmp_path / "cache", client=kw.pop("client", None) or FakeClient(), log=lambda *_: None,
                            reference_client=None, symbol_directory=kw.pop("symbol_directory", SYMDIR), **kw)


def test_rows_from_real_dbn_records():
    c = FakeClient()
    rows = ohlcv_rows(c.fixtures["ohlcv-1m"].to_df())
    assert rows[0][0] == "AAA" and isinstance(rows[0][1], int)
    assert any(r[1] == ny_ts("2026-12-04", "09:30") and r[2] == pytest.approx(10.0) for r in rows)
    q = bbo_rows(c.fixtures["bbo-1m"].to_df())
    assert q[0] == ["AAA", ny_ts("2026-12-04", "09:08"), pytest.approx(10.0), pytest.approx(10.02)]


def test_aggregate_minutes_and_daily_dates():
    t = ny_ts("2026-12-04", "09:30")
    rows = [["A", t + 60 * i, 10 + i, 11 + i, 9 + i, 10.5 + i, 100] for i in range(7)]
    five = aggregate_minutes(rows, 5)["A"]
    assert [c.ts_open for c in five] == [t, t + 300]
    assert (five[0].open, five[0].high, five[0].low, five[0].close, five[0].volume) == (10, 15, 9, 14.5, 500)
    d = daily_from_rows([["A", utc_midnight("2026-12-04"), 1, 2, 0.5, 1.5, 10]])["A"][0]
    assert d.date == "2026-12-04" and d.available_ts == ny_ts("2026-12-04", "20:00")


def test_detect_splits_from_prices():
    bars = [DailyBar("2026-06-01", 100, 101, 99, 100, 1, 0), DailyBar("2026-06-02", 50.3, 51, 49, 50, 1, 0),
            DailyBar("2026-06-03", 50, 51, 49, 50, 1, 0), DailyBar("2026-06-04", 10.1, 10.2, 9.9, 10, 1, 0)]
    assert detect_splits(bars) == ["2026-06-02", "2026-06-04"]  # 2:1, then 5:1


def test_sessions_universe_and_cfi(tmp_path):
    p = provider(tmp_path)
    s = p.sessions("2026-11-30", "2026-12-04")
    assert [x.date for x in s] == DATES
    assert {x.date: x.close for x in s}["2026-12-03"] == "13:00" and s[0].close == "16:00"
    assets = {a.symbol: a for a in p.assets()}
    assert assets["OLD"].status == "inactive" and assets["AAA"].status == "active"  # point-in-time membership
    assert assets["SPY"].cfi == "CEOGEU" and assets["AAA"].cfi == "ESVUFR"
    assert p.point_in_time_universe


def test_without_cfi_codes_etfs_come_from_the_symbol_directory(tmp_path):
    """Databento's EQUS definitions have empty CFI codes: the Nasdaq directory types the symbols."""
    c = FakeClient()
    c.definitions["cfi"] = ""
    p = provider(tmp_path, client=c)
    p.sessions("2026-11-30", "2026-12-04")
    assets = {a.symbol: a for a in p.assets()}
    assert (assets["SPY"].fund, assets["SPY"].name) == (True, "SPDR S&P 500 ETF Trust")
    assert assets["AAA"].fund is False and assets["OLD"].fund is None  # OLD delisted: not in today's list
    cfg = ScannerConfig()
    assert filter_asset_type(assets["SPY"], cfg).reason == "ETF/ETN (by listing)"
    assert filter_asset_type(assets["AAA"], cfg).passed and filter_asset_type(assets["OLD"], cfg).passed
    assert any("1 not typed (1 of them stopped trading in the window)" in n for n in p.notes)


def test_day_data_quotes_and_cutoff(tmp_path):
    p = provider(tmp_path)
    p.sessions("2026-11-30", "2026-12-04")
    dd = p.day_data(["AAA"], "2026-12-04")["AAA"]
    assert dd.bars[0].ts_open == ny_ts("2026-12-04", "08:00")  # pre-market kept
    assert dd.candles15 and dd.candles15[0].ts_open == ny_ts("2026-12-04", "09:30")
    assert dd.profile[-1] == pytest.approx(750)
    q = p.quotes_before(["AAA", "ZZZ"], ny_ts("2026-12-04", "09:10"))
    assert (q["AAA"].bid, q["AAA"].ask) == (pytest.approx(10.01), pytest.approx(10.02)) and q["ZZZ"] is None


def test_budget_stops_before_downloading_and_cache_is_free(tmp_path):
    c = FakeClient(cost=15.0)
    p = provider(tmp_path, client=c, max_cost=20.0)
    with pytest.raises(BudgetExceeded, match="above the \\$20.00 limit"):
        p.sessions("2026-11-30", "2026-12-04")  # daily bars: $15; hourly bars would make it $30
    assert any(x["schema"] == "ohlcv-1d" for x in c.calls)
    assert not any(x["schema"] == "ohlcv-1h" for x in c.calls)  # stopped before paying for it
    assert p.estimated_cost == 15.0
    # a fresh provider on the same cache: the daily bars cost nothing the second time
    c2 = FakeClient(cost=15.0)
    p2 = provider(tmp_path, client=c2, max_cost=20.0)
    p2._load_daily("2026-11-30", "2026-12-04")
    assert not any(x["schema"] == "ohlcv-1d" for x in c2.calls) and p2.estimated_cost == 0


def test_splits_fall_back_to_prices_and_check(tmp_path):
    p = provider(tmp_path)
    p.sessions("2026-11-30", "2026-12-04")
    assert p.splits(["AAA"], "2026-11-30", "2026-12-04") == {}
    assert any("detected from prices" in n for n in p.notes)
    lines = p.check()
    assert all("all needed schemas available" in line and "published through 2026-12-05T00:00:00Z" in line
               for line in lines[:2])
    assert lines[2] == "Nasdaq symbol directory: 2 listings, 1 ETFs"


def test_requests_are_trimmed_to_the_published_range(tmp_path):
    """Asking for data through Saturday must not fail: Databento has published only through Friday."""
    c = FakeClient()
    p = provider(tmp_path, client=c)
    s = p.sessions("2026-11-30", "2026-12-05")  # 'yesterday' on a Sunday
    assert [x.date for x in s][-1] == "2026-12-04"
    daily_call = next(x for x in c.calls if x["schema"] == "ohlcv-1d")
    assert daily_call["end"] == "2026-12-05T00:00:00Z"
    p.day_data(["AAA"], "2026-12-04")  # Friday's 04:00-20:00 New York window ends after 00:00 UTC: trimmed
    minute_call = next(x for x in c.calls if x["schema"] == "ohlcv-1m")
    assert minute_call["end"] == "2026-12-05T00:00:00Z"
    # what was published is final: a second run downloads nothing
    c2 = FakeClient()
    p2 = provider(tmp_path, client=c2)
    p2.sessions("2026-11-30", "2026-12-05")
    p2.day_data(["AAA"], "2026-12-04")
    assert not any(x["schema"] in ("ohlcv-1d", "ohlcv-1m") for x in c2.calls)


def test_all_symbols_response_is_named_by_symbology(tmp_path):
    """Databento sends no symbol mappings with an ALL_SYMBOLS request: the instrument ids are named
    with symbology.resolve (instrument_id -> raw_symbol) after the ALL_SYMBOLS lookup is refused."""
    c = FakeClient()
    p = provider(tmp_path, client=c)
    p.sessions("2026-11-30", "2026-12-04")
    assert set(p.daily_bars(["SPY", "AAA", "OLD"], "2026-11-30", "2026-12-04")) == {"SPY", "AAA", "OLD"}
    by_id = next(x for x in c.resolve_calls if x["stype_in"] == "instrument_id")
    assert sorted(by_id["symbols"]) == ["1000", "1001", "1002"]
    assert (by_id["start_date"], by_id["end_date"]) == ("2026-11-30", "2026-12-05")
    assert any("marks 1 session(s) as not fully available: 2026-12-02 (degraded)" in n for n in p.notes)


def test_paid_download_is_kept_when_naming_fails(tmp_path):
    c = FakeClient(resolve_works=False)
    p = provider(tmp_path, client=c)
    with pytest.raises(RuntimeError, match="without symbol names"):
        p.sessions("2026-11-30", "2026-12-04")
    assert list((tmp_path / "cache" / "daily").glob("*.dbn"))  # the bytes that were paid for
    c2 = FakeClient()
    p2 = provider(tmp_path, client=c2)
    assert [x.date for x in p2.sessions("2026-11-30", "2026-12-04")] == DATES
    assert not any(x["schema"] == "ohlcv-1d" for x in c2.calls) and p2.estimated_cost < 1  # not bought twice
    assert not list((tmp_path / "cache" / "daily").glob("*.dbn"))  # converted, then removed


def test_two_threads_never_overspend(tmp_path):
    """The backtest downloads the next day in a background thread while quotes are fetched in the
    main one: the budget check and the spend must not race."""
    import threading

    c = FakeClient(cost=1.0)
    p = provider(tmp_path, client=c, max_cost=5.0)
    p.sessions("2026-11-30", "2026-12-04")  # daily + hourly + nothing else: $2
    errors = []

    def worker(i):
        try:
            p._fetch("test", dict(dataset="EQUS.MINI", schema="bbo-1m", symbols=[f"S{i}"], stype_in="raw_symbol",
                                  start="2026-12-04T14:00:00Z", end="2026-12-04T14:30:00Z"), lambda df: [], keep=False)
        except BudgetExceeded as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert p.estimated_cost == 5.0 and len(errors) == 5  # exactly three more fitted under $5


def test_keep_alive_reuses_one_connection():
    """The SDK's own HTTP calls, through a local server: with keep-alive, one connection."""
    import http.server
    import threading

    from tradeagent.databento_source import _KeepAlive, enable_keep_alive

    ports = []

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.do_GET()

        def do_GET(self):
            ports.append(self.client_address[1])
            body = b"0.25"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    from databento.common import http as bento_http

    original = bento_http.requests
    try:
        assert enable_keep_alive() and isinstance(bento_http.requests, _KeepAlive)
        assert enable_keep_alive()  # idempotent
        client = db.Historical("db-" + "x" * 29)
        client.metadata._base_url = f"http://127.0.0.1:{srv.server_address[1]}/v0/metadata"
        costs = [client.metadata.get_cost(dataset="EQUS.MINI", symbols=["AAA"], schema="bbo-1m",
                                          start="2026-12-04", end="2026-12-05") for _ in range(3)]
        assert costs == [0.25] * 3 and len(ports) == 3 and len(set(ports)) == 1  # one TCP connection
    finally:
        bento_http.requests = original
        srv.shutdown()


def test_keep_alive_resends_after_a_dropped_connection():
    """The server closes a connection without answering (as after an idle spell): the request is
    sent again on a new connection; a connection idle too long is replaced before use."""
    import http.server
    import threading

    from tradeagent.databento_source import _KeepAlive

    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(self.client_address[1])
            if len(seen) == 1:
                self.close_connection = True  # hang up without a response
                return
            body = b"0.25"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    import requests

    waits = []
    ka = _KeepAlive(requests, sleep=waits.append)
    url = f"http://127.0.0.1:{srv.server_address[1]}/cost"
    try:
        with ka.post(url, data={"a": 1}, timeout=5) as r:
            assert r.text == "0.25"
        assert len(seen) == 2 and seen[0] != seen[1] and waits == [1.0]  # resent on a new connection
        ka.IDLE_S = 0.0
        with ka.post(url, data={"a": 1}, timeout=5) as r:
            assert r.text == "0.25"
        assert seen[2] != seen[1]  # idle connection replaced before use
    finally:
        srv.shutdown()


def test_built_day_data_is_cached_and_identical(tmp_path):
    p = provider(tmp_path)
    p.sessions("2026-11-30", "2026-12-04")
    first = p.day_data(["AAA"], "2026-12-04")
    assert list((tmp_path / "cache" / "day_built").glob("*.json.gz"))
    for f in (tmp_path / "cache" / "minute").glob("*.json.gz"):
        f.unlink()  # the second load must not need the minute rows
    c = FakeClient()
    p2 = provider(tmp_path, client=c)
    p2.sessions("2026-11-30", "2026-12-04")
    assert p2.day_data(["AAA"], "2026-12-04") == first
    assert not any(x["schema"] == "ohlcv-1m" for x in c.calls)


def test_keep_alive_waits_and_resends_after_a_gateway_timeout():
    import http.server
    import threading

    import requests

    from tradeagent.databento_source import _KeepAlive

    answers = [504, 503, 200]

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            code = answers.pop(0)
            body = b"0.25" if code == 200 else b'{"detail": "The remote gateway timed out."}'
            self.send_response(code)
            if code == 503:
                self.send_header("Retry-After", "7")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    waits = []
    ka = _KeepAlive(requests, sleep=waits.append)
    try:
        with ka.post(f"http://127.0.0.1:{srv.server_address[1]}/cost", data={"a": 1}, timeout=5) as r:
            assert r.status_code == 200 and r.text == "0.25"
        assert waits == [5.0, 10.0] and not answers  # backoff; Retry-After 7 < 10 s
        answers[:] = [504] * 5
        with ka.post(f"http://127.0.0.1:{srv.server_address[1]}/cost", data={"a": 1}, timeout=5) as r:
            assert r.status_code == 504  # gave up after RETRIES: the SDK raises its usual error
    finally:
        srv.shutdown()
