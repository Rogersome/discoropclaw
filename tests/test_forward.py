"""The scanner forward test with a fake Alpaca, a fake scanner and a simulated clock (no network)."""
import csv
from types import SimpleNamespace as NS
import json
import math

from tradeagent.backtest import load_templates
from tradeagent.config import AgentConfig, ScannerConfig
from tradeagent.forward import STEP_S, ForwardSettings, ForwardTest
from tradeagent.scanner import Quote, ScanResult, ny_minute, ny_ts
from tradeagent.state_engine import Candle
from tradeagent.universe import Session

from .test_backtest import ROOT

DAY = "2026-12-08"  # a Tuesday
SCFG = ScannerConfig()
ACFG = AgentConfig.load(ROOT / "config" / "agent_us.json")
TEMPLATES = load_templates(ROOT / "config" / "setups_scanner.json")
HALF = {"AAA": 0.0004, "BBB": 0.0004, "WIDE": 0.004}  # WIDE quotes 0.8% wide: never entered


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def price(sym, ts):
    """A steady climb for the long names, a decline for BBB, with a small wiggle."""
    k = (ts - ny_ts("2026-11-01", "09:30")) / STEP_S
    drift = {"AAA": 0.0015, "WIDE": 0.0015, "BBB": -0.0015}.get(sym, 0.0)
    return 20.0 * math.exp(drift * k) * (1 + 0.002 * math.sin(k))


class FakeFeed:
    def __init__(self, clock, sym, granularity_s):
        self.clock, self.sym = clock, sym

    def candles(self):
        out = []
        d = ny_ts("2026-11-10", "09:30")
        while d < ny_ts(DAY, "16:00"):
            if ny_minute(d) < 9 * 60 + 30 or ny_minute(d) >= 16 * 60:  # regular sessions only
                d += STEP_S
                continue
            if d + STEP_S > self.clock():
                break
            o, c = price(self.sym, d), price(self.sym, d + STEP_S)
            out.append(Candle(d, d + STEP_S, o, max(o, c) * 1.001, min(o, c) * 0.999, c, 50_000))
            d += STEP_S
        return out

    def ticker(self):
        return price(self.sym, self.clock())


class FakeHistory:
    def __init__(self):
        self.quotes = 0

    def sessions(self, start, end):
        return [Session(start, "09:30", "16:00")] if start == end == DAY else []

    def quote_before(self, sym, ts):
        self.quotes += 1
        px, h = price(sym, ts - 16 * 60), HALF.get(sym, 0.0004)
        return Quote(ts - 16 * 60, px * (1 - h), px * (1 + h))  # the free plan's 15-minute delay


def fake_scanner(calls):
    def scan(history, scfg, as_of, top, open_positions, log=print):
        calls.append(as_of)
        wl = [{"symbol": s, "rank": i + 1, "score": 1.0, "bias": b, "features": {}, "kept_for_position": False}
              for i, (s, b) in enumerate((("AAA", "long"), ("BBB", "short"), ("WIDE", "long")))]
        return ScanResult(as_of, as_of - 900, DAY, "premarket" if ny_minute(as_of) < 570 else "intraday", "fp",
                          wl, [], {}, {})
    return scan


def make(tmp_path, clock, mode="h2", calls=None):
    calls = calls if calls is not None else []
    return ForwardTest(FakeHistory(), SCFG, ACFG, TEMPLATES, ForwardSettings(mode=mode), tmp_path,
                       lambda sym, g: FakeFeed(clock, sym, g), log=lambda *_: None, scanner=fake_scanner(calls))


def test_a_trading_day_end_to_end(tmp_path):
    clock = Clock(ny_ts(DAY, "08:00"))
    calls = []
    ft = make(tmp_path, clock, calls=calls)
    ft.run(now=clock, sleep=clock.sleep, max_days=1)
    assert calls == [ny_ts(DAY, "09:25")]  # H2: one scan a day
    assert ft.finished_day == DAY and clock() >= ny_ts(DAY, "16:00")
    rows = list(csv.DictReader(open(tmp_path / "trades.csv", encoding="utf-8")))
    assert rows, "the steady climb should give the long setup something to trade"
    for r in rows:
        assert r["arm"] == "h2" and r["direction"] == "long" and r["symbol"] == "AAA"  # never BBB, never WIDE
    assert all(int(r["entry_utc"][11:13]) * 60 + int(r["entry_utc"][14:16]) < 17 * 60 for r in rows)  # 12:00 NY = 17:00 UTC
    rep = json.loads((tmp_path / "report.json").read_text())
    assert rep["forward"] and rep["mode"] == "h2" and rep["arms"]["h2"]["trades"] == len(rows)
    assert rep["entry_checks_today"]["entry_blocked_wide"] > 0  # WIDE was checked and refused
    assert json.loads((tmp_path / "account.json").read_text())["cash"] == rep["equity"]
    assert (tmp_path / "AAA" / "run_meta.json").exists()  # the dashboard sees each traded name
    assert len((tmp_path / "scans.jsonl").read_text().splitlines()) == 1


def test_scanner_mode_refreshes_before_each_step(tmp_path):
    clock = Clock(ny_ts(DAY, "09:20"))
    calls = []
    ft = make(tmp_path, clock, mode="scanner", calls=calls)
    ft.run(now=clock, sleep=clock.sleep, max_days=1)
    assert calls[0] == ny_ts(DAY, "09:25") and len(calls) == 1 + 26  # 09:45 ... 16:00
    rows = list(csv.DictReader(open(tmp_path / "trades.csv", encoding="utf-8")))
    assert all(r["symbol"] != "WIDE" for r in rows)


def test_restart_keeps_the_cash_and_the_trades(tmp_path):
    clock = Clock(ny_ts(DAY, "08:00"))
    ft = make(tmp_path, clock)
    ft.run(now=clock, sleep=clock.sleep, max_days=1)
    cash = json.loads((tmp_path / "account.json").read_text())["cash"]
    n = len(list(csv.DictReader(open(tmp_path / "trades.csv", encoding="utf-8"))))
    ft2 = make(tmp_path, Clock(ny_ts(DAY, "18:00")))
    assert ft2.account.broker.cash == cash
    ft2.day = DAY
    ft2.end_day()  # the same trades again: not duplicated
    assert len(list(csv.DictReader(open(tmp_path / "trades.csv", encoding="utf-8")))) == n


def test_the_clock():
    ft = ForwardTest.__new__(ForwardTest)
    ft.fs, ft.day, ft.finished_day, ft.last_step = ForwardSettings(), None, None, None
    assert ft.next_action(ny_ts(DAY, "08:00"), None)[0] == "wait"  # not a trading day
    kind, wait = ft.next_action(ny_ts(DAY, "09:00"), "16:00")
    assert kind == "wait" and abs(wait - 25 * 60 - 1) < 1e-6
    assert ft.next_action(ny_ts(DAY, "09:25"), "16:00") == ("start", "16:00")
    ft.day = DAY
    kind, wait = ft.next_action(ny_ts(DAY, "09:30"), "16:00")
    assert kind == "wait" and abs(wait - (15 * 60 + 20)) < 1e-6
    assert ft.next_action(ny_ts(DAY, "09:45") + 20, "16:00") == ("step", ny_ts(DAY, "09:45"))
    ft.last_step = ny_ts(DAY, "09:45")
    assert ft.next_action(ny_ts(DAY, "09:50"), "16:00")[0] == "wait"
    assert ft.next_action(ny_ts(DAY, "11:07"), "16:00") == ("step", ny_ts(DAY, "11:00"))  # catches up
    ft.last_step = ny_ts(DAY, "16:00")
    assert ft.next_action(ny_ts(DAY, "16:01"), "16:00") == ("end", None)
    late = ForwardTest.__new__(ForwardTest)
    late.fs, late.day, late.finished_day, late.last_step = ForwardSettings(), None, None, None
    assert late.next_action(ny_ts(DAY, "17:00"), "16:00")[0] == "wait" and late.finished_day == DAY


def test_alpaca_history_respects_the_free_plans_delay_and_types_etfs(tmp_path, monkeypatch):
    import calendar
    import time

    from tradeagent.symbol_directory import parse_directory
    from tradeagent.universe import AlpacaHistory

    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")
    d = parse_directory("ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
                        "SPY|SPDR S&P 500 ETF Trust|P|SPY|Y|100|N|SPY\n"
                        "AAA|Triple A Corp. Common Stock|N|AAA|N|100|N|AAA\n")
    h = AlpacaHistory(tmp_path, symbol_directory=d, log=lambda *_: None)
    asked = []

    def fake_get(url, params):
        asked.append(params)
        if url.endswith("/v2/assets"):
            return [{"symbol": s, "name": s, "exchange": "NYSE", "status": params["status"], "tradable": True,
                     "class": "us_equity"} for s in (("SPY", "AAA") if params["status"] == "active" else ())]
        return {"quotes": {}, "bars": {}}

    h._get = fake_get
    assets = {a.symbol: a for a in h.assets()}
    assert assets["SPY"].fund is True and assets["AAA"].fund is False
    assert assets["SPY"].name == "SPDR S&P 500 ETF Trust"
    now = time.time()
    h.quote_before("AAA", int(now))
    end = asked[-1]["end"]
    assert calendar.timegm(time.strptime(end, "%Y-%m-%dT%H:%M:%SZ")) <= now - 15 * 60
    today = time.strftime("%Y-%m-%d", time.gmtime(now - 5 * 3600))
    h.daily_bars(["AAA"], "2026-01-05", today)  # through today: must still stop before the plan's window
    p = [p for p in asked if p.get("timeframe") == "1Day"][-1]
    assert calendar.timegm(time.strptime(p["end"], "%Y-%m-%dT%H:%M:%SZ")) <= now - 15 * 60
    h.daily_bars(["AAA"], "2026-01-05", "2026-02-06")  # a past day: through its end, New York time
    p = [p for p in asked if p.get("timeframe") == "1Day"][-1]
    assert p["end"] == "2026-02-07T04:59:59Z"
    h.day_data(["AAA"], today)
    if any("timeframe" in p for p in asked):
        p = [p for p in asked if "timeframe" in p][-1]
        assert calendar.timegm(time.strptime(p["end"], "%Y-%m-%dT%H:%M:%SZ")) <= now - 15 * 60


def test_best_quote_across_exchanges():
    """One exchange's wide quote must not stand for the market's spread."""
    from tradeagent.universe import parse_best_quote

    t0 = "2026-12-07T15:14:"
    payload = {"quotes": {"RBLX": [
        {"t": t0 + "50.5Z", "bx": "Z", "bp": 63.00, "ax": "Z", "ap": 63.20},  # newest: one venue, 0.32% wide
        {"t": t0 + "40Z", "bx": "Q", "bp": 63.08, "ax": "Q", "ap": 63.10},
        {"t": t0 + "30Z", "bx": "P", "bp": 63.09, "ax": "N", "ap": 63.11},
        {"t": "2026-12-07T15:10:00Z", "bx": "V", "bp": 63.50, "ax": "V", "ap": 63.60},  # older than a minute
    ]}}
    q = parse_best_quote(payload, "RBLX")
    assert (q.bid, q.ask) == (63.09, 63.10) and q.ts == 1796656490  # 15:14:50 UTC, the newest record
    crossed = {"quotes": {"X": [{"t": t0 + "50Z", "bx": "Z", "bp": 10.0, "ax": "Z", "ap": 10.2},
                                {"t": t0 + "45Z", "bx": "Q", "bp": 10.3, "ax": "Q", "ap": 10.4}]}}
    q = parse_best_quote(crossed, "X")
    assert (q.bid, q.ask) == (10.0, 10.2)  # a stale quote would cross the market: the newest record instead
    assert parse_best_quote({"quotes": {}}, "X") is None


def test_no_trade_reasons_are_counted_in_plain_words(tmp_path):
    from tradeagent.forward import reason_label

    assert reason_label("spread 0.691% > 0.3%") == "spread over the limit"
    assert reason_label("setup_quality 1 < 2") == "setup quality under 2"
    assert reason_label("calibrated p(long)=0.552 <= 0.6") == "probability not above 0.60"
    assert reason_label("direction short not allowed by setup") == "direction not allowed (long only)"
    assert reason_label("H2: no new entries from 12:00") == "after 12:00 (H2 rule)"
    clock = Clock(ny_ts(DAY, "08:00"))
    lines = []
    ft = ForwardTest(FakeHistory(), SCFG, ACFG, TEMPLATES, ForwardSettings(), tmp_path,
                     lambda sym, g: FakeFeed(clock, sym, g), log=lines.append, scanner=fake_scanner([]))
    ft.run(now=clock, sleep=clock.sleep, max_days=1)
    assert any(x.startswith("  today so far:") and "spread over the limit" in x for x in lines)  # WIDE
    assert any(x.startswith("  next decisions after the") for x in lines)
    rep = json.loads((tmp_path / "report.json").read_text())
    assert rep["why_not_today"]["spread over the limit"] > 0


def test_alpaca_quotes_for_many_symbols_in_one_request(tmp_path, monkeypatch):
    """At most one request per window (2 s, 1 min, 30 min), each only for the symbols still
    without a quote; a page break inside a request is followed."""
    import calendar

    from tradeagent.universe import AlpacaHistory

    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")
    h = AlpacaHistory(tmp_path, symbol_directory={}, log=lambda *_: None)
    asked = []
    last = {"AAA": 1, "BBB": 1, "CCC": 40, "DDD": 900, "EEE": 7200}  # seconds since each symbol last quoted

    def fake_get(url, params):
        asked.append(dict(params))
        end = calendar.timegm(time.strptime(params["end"], "%Y-%m-%dT%H:%M:%SZ"))
        start = calendar.timegm(time.strptime(params["start"], "%Y-%m-%dT%H:%M:%SZ"))
        syms = params["symbols"].split(",")
        rows = {s: [{"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end - last[s])), "bx": "Q", "bp": 10.0,
                     "ax": "Q", "ap": 10.02}] for s in syms if end - last[s] >= start}
        if "AAA" in rows and "BBB" in rows and "page_token" not in params:  # AAA on page 1, BBB on page 2
            return {"quotes": {"AAA": rows["AAA"]}, "next_page_token": "p2"}
        if params.get("page_token") == "p2":
            return {"quotes": {"BBB": rows["BBB"]}}
        return {"quotes": rows}

    import time
    h._get = fake_get
    q = h.quotes_before(["DDD", "BBB", "AAA", "CCC", "EEE"], int(ny_ts("2026-03-02", "10:00")))
    assert all(q[s].bid == 10.0 for s in ("AAA", "BBB", "CCC", "DDD")) and q["EEE"] is None
    windows = [(p["symbols"], p.get("page_token")) for p in asked]
    assert windows == [("AAA,BBB,CCC,DDD,EEE", None), ("AAA,BBB,CCC,DDD,EEE", "p2"),  # 2 s, two pages
                       ("CCC,DDD,EEE", None), ("DDD,EEE", None)]  # 1 min, then 30 min


def test_alpaca_skips_non_ticker_assets_and_isolates_refused_symbols(tmp_path, monkeypatch):
    import requests

    from tradeagent.universe import AlpacaHistory

    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")
    h = AlpacaHistory(tmp_path, symbol_directory={}, log=lambda *_: None)
    seen = []

    def fake_get(url, params):
        if url.endswith("/v2/assets"):
            names = ("AAA", "BRK.B", "003CVR016", "5326esc96") if params["status"] == "inactive" else ("BBB",)
            return [{"symbol": s, "name": s, "exchange": "NYSE", "status": params["status"], "tradable": True,
                     "class": "us_equity"} for s in names]
        syms = params["symbols"].split(",")
        seen.append(syms)
        if "ZZBAD" in syms:  # Alpaca refuses the whole request for one symbol it does not know
            raise requests.HTTPError("400 Client Error", response=NS(status_code=400))
        return {"bars": {s: [{"t": "2026-03-02T05:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}] for s in syms}}

    h._get = fake_get
    assert sorted(a.symbol for a in h.assets()) == ["AAA", "BBB", "BRK.B"]
    out = h.daily_bars(["AAA", "BBB", "CCC", "ZZBAD"], "2026-03-01", "2026-03-03")
    assert sorted(out) == ["AAA", "BBB", "CCC"] and any("ZZBAD" in n for n in h.notes)


def test_a_refused_symbol_is_not_asked_again(tmp_path, monkeypatch):
    import requests

    from tradeagent.universe import AlpacaHistory

    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")
    h = AlpacaHistory(tmp_path, symbol_directory={}, log=lambda *_: None)
    asked = []

    def fake_get(url, params):
        syms = params["symbols"].split(",")
        asked.append(syms)
        if "GONE" in syms:
            raise requests.HTTPError("400", response=NS(status_code=400))
        return {"quotes": {s: [{"t": "2026-03-02T15:00:00Z", "bx": "Q", "bp": 1.0, "ax": "Q", "ap": 1.01}]
                           for s in syms}}

    h._get = fake_get
    ts = int(ny_ts("2026-03-02", "10:00")) + 2
    h.quotes_before(["AAA", "BBB", "GONE"], ts)
    first = len(asked)
    q = h.quotes_before(["AAA", "BBB", "GONE"], ts + 900)
    assert len(asked) - first == 1 and "GONE" not in asked[-1] and q["AAA"] is not None and q["GONE"] is None
