"""US stock support: Alpaca payloads, market hours, candle-count exits, entry blocks, blackouts."""
import json

import pytest

from tradeagent.config import AgentConfig, parse_utc
from tradeagent.data import (approx_us_session, in_us_regular_session, parse_alpaca_bars,
                             parse_alpaca_latest_trade, parse_alpaca_quote, parse_alpaca_trades)
from tradeagent.decider import claude_user_message
from tradeagent.state_engine import Candle, PortfolioView, build_snapshot
from tradeagent.synth import synthetic_candles

from .conftest import make_decision, make_setup
from .test_loop import Failing, Scripted, make_agent

# Fri 4 Dec 2026: New York is UTC-5 (winter). 14:30 UTC = 09:30 NY. Mon 6 Jul 2026: UTC-4 (summer).
WINTER_OPEN = parse_utc("2026-12-04T14:30:00Z")
SUMMER_OPEN = parse_utc("2026-07-06T13:30:00Z")


def test_parse_utc_handles_z_offsets_and_nanoseconds():
    assert parse_utc("2026-12-04T14:30:00Z") == parse_utc("2026-12-04T09:30:00-05:00")
    assert parse_utc("2026-12-04T15:59:59.123456789Z") == parse_utc("2026-12-04T15:59:59Z")


@pytest.mark.parametrize("ts,g,expected", [
    (WINTER_OPEN, 900, True),                 # 09:30-09:45
    (WINTER_OPEN - 900, 900, False),          # 09:15 pre-market
    (WINTER_OPEN + 6 * 3600 + 900, 900, True),  # 15:45-16:00, the last regular candle
    (WINTER_OPEN + 6.5 * 3600, 900, False),   # 16:00 after hours
    (WINTER_OPEN - 1800, 3600, False),        # 09:00-10:00 hourly bar includes pre-market
    (SUMMER_OPEN, 900, True),                 # daylight saving: 13:30 UTC is 09:30 NY
    (SUMMER_OPEN - 3600, 900, False),
    (WINTER_OPEN + 86400, 900, False),        # Saturday
])
def test_regular_session(ts, g, expected):
    assert in_us_regular_session(int(ts), g) is expected


def test_parse_alpaca_bars_keeps_regular_session_only():
    def bar(ts, c):
        import datetime as dt
        t = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"t": t, "o": c - 0.1, "h": c + 0.5, "l": c - 0.5, "c": c, "v": 1000, "n": 12, "vw": c}
    payload = {"bars": {"SPY": [bar(WINTER_OPEN - 900, 700.0), bar(WINTER_OPEN, 701.0),
                                bar(WINTER_OPEN + 900, 702.0), bar(WINTER_OPEN + 6.5 * 3600, 703.0)]},
               "next_page_token": None}
    cs = parse_alpaca_bars(payload, "SPY", 900)
    assert [c.ts_open for c in cs] == [WINTER_OPEN, WINTER_OPEN + 900]
    assert (cs[0].open, cs[0].high, cs[0].low, cs[0].close, cs[0].volume) == (700.9, 701.5, 700.5, 701.0, 1000.0)
    assert cs[0].ts_close == WINTER_OPEN + 900
    assert parse_alpaca_bars({"bars": {}}, "SPY", 900) == []


def test_parse_alpaca_quote_trades_and_latest():
    q = {"quotes": {"SPY": {"t": "2026-12-04T15:00:00Z", "ap": 730.12, "as": 3, "bp": 730.10, "bs": 5,
                            "ax": "V", "bx": "V", "c": ["R"], "z": "B"}}}
    b = parse_alpaca_quote(q, "SPY", 9)
    assert b.ts == 9 and b.bids == ((730.10, 5.0),) and b.asks == ((730.12, 3.0),)
    assert parse_alpaca_quote({"quotes": {"SPY": {"ap": 0, "bp": 0}}}, "SPY", 9) is None
    trades = {"trades": {"SPY": [
        {"t": "2026-12-04T15:00:00Z", "p": 730.0, "s": 10, "x": "V", "i": 1, "c": ["@"], "z": "B"},
        {"t": "2026-12-04T15:00:01Z", "p": 730.1, "s": 20, "x": "V", "i": 2, "c": ["@"], "z": "B"},
        {"t": "2026-12-04T15:00:02Z", "p": 730.1, "s": 5, "x": "V", "i": 3, "c": ["@"], "z": "B"},
        {"t": "2026-12-04T15:00:03.5Z", "p": 729.9, "s": 7, "x": "V", "i": 4, "c": ["@"], "z": "B"},
    ]}}
    t = parse_alpaca_trades(trades, "SPY")
    # tick rule: first print has no reference; up-tick buy; zero-tick keeps buy; down-tick sell
    assert [(x.size, x.taker_side) for x in t] == [(20.0, "buy"), (5.0, "buy"), (7.0, "sell")]
    assert parse_alpaca_latest_trade({"trades": {"QQQ": {"t": "x", "p": 512.5, "s": 1}}}, "QQQ") == 512.5


def test_approx_session():
    s = approx_us_session(WINTER_OPEN + 3600)  # 10:30 NY
    assert s["is_open"] and s["minutes_to_close"] == pytest.approx(330)
    assert not approx_us_session(WINTER_OPEN - 3600)["is_open"]


def _stock_candles(days=4, g=900):
    """Regular-session candles only, with the overnight gaps a stock feed has."""
    raw = synthetic_candles(days * 26, granularity_s=g, start_px=700.0)
    out, i = [], 0
    for d in range(days):
        day_open = WINTER_OPEN - 3 * 86400 + d * 86400  # Tue..Fri
        for k in range(26):
            c = raw[i]
            i += 1
            t = day_open + k * g
            out.append(Candle(t, t + g, c.open, c.high, c.low, c.close, c.volume))
    return out


def _us_agent(tmp_path, decider, setups=None, **cfg):
    agent = make_agent(tmp_path, decider, setups=setups or [make_setup("s1", symbol="BTC-USD", horizon=4)])
    agent.cfg = AgentConfig(granularity_s=900, market="us_equity", **cfg)
    return agent


def test_time_exit_counts_trading_candles_not_clock_time(tmp_path):
    cs = _stock_candles()
    # enter on the second-to-last candle of a day; horizon 4 candles -> exit on day 2's 3rd candle
    i = 26 + 24
    agent = _us_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8)))
    agent.session = {"is_open": True, "minutes_to_close": 30}
    # use a huge barrier so only the time exit can close it
    agent.setups = [make_setup("s1", symbol="BTC-USD", horizon=4, k=10.0)]
    agent.on_candle(cs[i].ts_close, cs[: i + 1])
    assert agent.bracket is not None and agent.bracket.horizon_candles == 4
    agent.decider = Failing()
    for j in range(i + 1, i + 8):
        agent.on_candle(cs[j].ts_close, cs[: j + 1])
        if agent.bracket is None:
            break
    exits = [f for f in agent.journal.read("fills") if f["reason"].startswith("exit:time")]
    assert len(exits) == 1
    # held exactly 4 trading candles: 2 on entry day + 2 the next morning, across the overnight gap
    assert exits[0]["ts"] == cs[i + 4].ts_close


def test_no_new_candle_means_no_decision(tmp_path):
    cs = _stock_candles()
    agent = _us_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.5)))
    assert agent.has_new_candle(cs[:60], cs[59].ts_close)
    agent.on_candle(cs[59].ts_close, cs[:60])
    later = cs[59].ts_close + 5 * 3600  # evening: no candle has closed since
    assert not agent.has_new_candle(cs[:60], later)
    assert agent.has_new_candle(cs[:61], cs[60].ts_close)


@pytest.mark.parametrize("session,needle", [
    ({"is_open": False, "minutes_to_close": None}, "market closed"),
    ({"is_open": True, "minutes_to_close": 10}, "min to the close"),
])
def test_session_blocks_entries(tmp_path, session, needle):
    cs = _stock_candles()
    agent = _us_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8)))
    agent.session = session
    rec = agent.on_candle(cs[59].ts_close, cs[:60])
    d = next(agent.journal.read("decisions"))
    assert not d["gate"]["fire"] and needle in d["gate"]["reasons"][0]
    assert needle in rec["entry_block"]
    assert not list(agent.journal.read("fills"))


def test_event_blackout_blocks_entries_and_config_validates(tmp_path):
    cs = _stock_candles()
    t = cs[59].ts_close
    import datetime as dt
    iso = lambda x: dt.datetime.fromtimestamp(x, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    agent = _us_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8)),
                      blackouts=[{"start": iso(t - 600), "end": iso(t + 600), "label": "FOMC"}])
    agent.session = {"is_open": True, "minutes_to_close": 200}
    agent.on_candle(t, cs[:60])
    d = next(agent.journal.read("decisions"))
    assert d["gate"]["reasons"][0] == "event blackout: FOMC" and not list(agent.journal.read("fills"))
    with pytest.raises(ValueError):
        AgentConfig(blackouts=[{"start": "2026-12-09T20:00:00Z", "end": "2026-12-09T19:00:00Z"}])
    with pytest.raises(ValueError):
        AgentConfig(market="forex")


def test_repo_us_config_and_setups():
    from pathlib import Path

    from tradeagent.schema import load_setups

    root = Path(__file__).resolve().parent.parent
    cfg = AgentConfig.load(root / "config" / "agent_us.json")
    assert cfg.market == "us_equity" and cfg.costs.taker_fee_bps < 1
    fomc = parse_utc("2026-12-09T19:00:00Z")  # 14:00 New York
    assert cfg.blackout_at(fomc) and not cfg.blackout_at(fomc + 86400)
    setups = load_setups(root / "config" / "setups_us.json")
    assert {s.symbol for s in setups if s.enabled} == {"SPY", "QQQ"}


def test_session_reaches_the_model(tmp_path):
    cs = _stock_candles()
    snap = build_snapshot(cs[59].ts_close, "SPY", cs[:60], PortfolioView(1e4, 1e4, 1e4, 0, 0), granularity_s=900)
    msg = claude_user_message(snap, [make_setup("s1", symbol="SPY", horizon=16)], 900, "us_equity")
    assert "regular session" in msg and "4 trading hours" in msg
    seen = {}

    class Spy:
        name = "spy"

        def decide(self, snapshot, setups):
            seen["render"] = snapshot.render()
            return [make_decision(s.name, p=0.5) for s in setups]

    agent = _us_agent(tmp_path, Spy())
    agent.session = {"is_open": True, "minutes_to_close": 125.4}
    agent.on_candle(cs[59].ts_close, cs[:60])
    assert "session=open" in seen["render"] and "min_to_close=125" in seen["render"]


def test_run_meta_and_catalog(tmp_path):
    from tradeagent.dashboard import RunCatalog
    from tradeagent.journal import Journal

    for rid, sym in (("us/SPY", "SPY"), ("us/QQQ", "QQQ"), ("crypto", "BTC-USD")):
        d = tmp_path / rid
        Journal(d / "journal").write("steps", {"t": 1, "symbol": sym})
        (d / "run_meta.json").write_text(json.dumps({
            "product": sym, "exchange": None, "market": "us_equity" if sym != "BTC-USD" else "crypto",
            "granularity_s": 900, "config": AgentConfig(granularity_s=900).to_dict(),
            "setups": [make_setup("x", symbol=sym).model_dump(mode="json")], "decider": "claude"}))
    cat = RunCatalog(tmp_path, AgentConfig(), [], "BTC-USD")
    assert cat.discover() == ["crypto", "us/QQQ", "us/SPY"]
    spy = cat.get("us/SPY")
    assert spy.product == "SPY" and spy.setups[0].symbol == "SPY"
    assert cat.get("../../etc").run_dir == cat.get("crypto").run_dir  # unknown ids fall back, never escape
    st = spy.state(None)
    assert st["meta"]["product"] == "SPY" and st["meta"]["setups"][0]["name"] == "x"


def test_us_paper_requires_alpaca(monkeypatch, tmp_path):
    from tradeagent.cli import main

    rc = main(["paper", "--product", "SPY", "--exchange", "kraken", "--config", "config/agent_us.json",
               "--setups", "config/setups_us.json", "--run-dir", str(tmp_path / "r"), "--decider", "heuristic"])
    assert rc == 2


def test_alpaca_feed_needs_keys(monkeypatch):
    from tradeagent.data import AlpacaFeed

    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    with pytest.raises(ValueError, match="APCA_API_KEY_ID"):
        AlpacaFeed("SPY", 900)
    monkeypatch.setenv("APCA_API_KEY_ID", "k")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "s")
    f = AlpacaFeed("spy", 900)
    assert f.product == "SPY" and f.session.headers["APCA-API-KEY-ID"] == "k"
    with pytest.raises(ValueError):
        AlpacaFeed("SPY", 120)
    # clock parsing, with a fake HTTP response
    f._get = lambda url, **p: {"timestamp": "2026-12-04T10:00:00-05:00", "is_open": True,
                               "next_open": "2026-12-07T09:30:00-05:00", "next_close": "2026-12-04T16:00:00-05:00"}
    c = f.clock()
    assert c["is_open"] and c["minutes_to_close"] == pytest.approx(360)


def test_flatten_before_close_and_runner_entry_block(tmp_path):
    cs = _stock_candles()
    i = 26 + 10
    agent = _us_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8)), flatten_minutes_before_close=15)
    agent.setups = [make_setup("s1", symbol="BTC-USD", horizon=40, k=10.0)]
    agent.session = {"is_open": True, "minutes_to_close": 200}
    agent.on_candle(cs[i].ts_close, cs[: i + 1])
    assert agent.bracket is not None
    agent.decider = Failing()
    agent.session = {"is_open": True, "minutes_to_close": 15}
    agent.on_candle(cs[i + 1].ts_close, cs[: i + 2])
    assert agent.bracket is None
    assert [f["reason"] for f in agent.journal.read("fills")][-1].startswith("exit:end_of_day")
    # a runner can block new entries (e.g. the ticker left the watchlist)
    blocked = _us_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8)))
    blocked.session = {"is_open": True, "minutes_to_close": 200}
    blocked.entry_block_reason = "not on the watchlist"
    blocked.on_candle(cs[i].ts_close, cs[: i + 1])
    assert blocked.bracket is None
    assert next(blocked.journal.read("decisions"))["gate"]["reasons"][0] == "not on the watchlist"
