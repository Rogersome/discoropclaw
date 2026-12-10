import datetime as dt
import json

import pytest

from tradeagent.backtest import BacktestSettings, instantiate, load_templates, run_backtest
from tradeagent.config import AgentConfig, ScannerConfig
from tradeagent.scanner import ny_date, ny_minute, ny_ts

from .synthetic_market import SyntheticHistory

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
SCFG = ScannerConfig(min_dollar_vol=1e6, min_atr_pct=0.5, max_atr_pct=20.0, top_n=5, rvol_min_days=5)
ACFG = AgentConfig.load(ROOT / "config" / "agent_us.json")
TEMPLATES = load_templates(ROOT / "config" / "setups_scanner.json")


def _run(tmp_path, provider, days=4, end=None, **kw):
    end = end or provider.dates[-1]
    bs = BacktestSettings(days=days, end=end, refresh_min=30, **kw)
    return run_backtest(provider, SCFG, ACFG, TEMPLATES, bs, tmp_path, log=lambda *_: None)


def test_templates_follow_bias():
    s = instantiate(TEMPLATES, "BRK.B", "short")
    assert s[0].name == "in_play_momentum_brk_b" and [d.value for d in s[0].allowed_directions] == ["short"]
    assert instantiate(TEMPLATES, "X", "none") == []


def test_backtest_end_to_end(tmp_path):
    p = SyntheticHistory()
    r = _run(tmp_path, p)
    assert set(r["arms"]) == {"current", "scanner", "h2", "orb", "orb15"}
    assert r["sessions"] == 4
    scans = [json.loads(line) for line in (tmp_path / "scans.jsonl").read_text().splitlines()]
    assert scans and all(s["cutoff"] == s["as_of"] - 15 * 60 for s in scans)
    picked = {w["symbol"] for s in scans for w in s["watchlist"]}
    assert picked and not picked & {"SPY", "QQQ", "XLF", "PINK"}  # ETFs and OTC are filtered out
    assert all(s["excluded"].get("S05", "").startswith(("spread_pct", "")) for s in scans)
    # the scanner finds names that move more than the index funds
    sel = r["selection"]
    assert sel["scanner"]["avg_intraday_range_pct"] > sel["current"]["avg_intraday_range_pct"]
    assert r["data"]["assets_inactive"] == 1
    assert r["data"]["premarket_symbol_days"] == r["data"]["symbol_days"] > 0
    assert "Pre-market volume found for 100%" in (tmp_path / "report.md").read_text()
    assert (tmp_path / "report.md").read_text().startswith("# Scanner backtest")
    assert (tmp_path / "trades.csv").exists()


def test_backtest_scans_never_see_the_future(tmp_path):
    """Make every bar after 09:10 on the last test day 50% higher with 30x volume. The 09:25 scan
    (cutoff 09:10) must be byte-identical; later scans are allowed to differ."""
    base = SyntheticHistory()
    day = base.dates[-1]
    leaky = SyntheticHistory(future_override=(day, ny_ts(day, "09:10")))
    a, b = tmp_path / "a", tmp_path / "b"
    _run(a, base, days=1)
    _run(b, leaky, days=1)
    sa = [json.loads(x) for x in (a / "scans.jsonl").read_text().splitlines()]
    sb = [json.loads(x) for x in (b / "scans.jsonl").read_text().splitlines()]
    assert sa[0]["phase"] == "premarket" and sa[0] == sb[0]
    assert sa[-1] != sb[-1]  # the change is real and visible once it is in the past


def test_settings_validation():
    with pytest.raises(ValueError):
        BacktestSettings(days=0)


def test_previous_close_is_the_regular_session_close():
    from tradeagent.backtest import regular_close_daily
    from tradeagent.scanner import DailyBar
    from tradeagent.state_engine import Candle

    daily = [DailyBar("2026-12-03", 10, 11, 9, 10.8, 1e6, 0), DailyBar("2026-12-04", 10, 11, 9, 10.9, 1e6, 0)]
    c15 = {"2026-12-04": (Candle(0, 900, 10, 10, 10, 10.5, 1),)}
    out = regular_close_daily(daily, c15)
    assert [b.close for b in out] == [10.8, 10.5]


def test_speedups_change_nothing(tmp_path):
    """Downloading the next day in the background and reusing scan work between the two spread
    passes must give byte-identical scans, trades and report."""
    import dataclasses

    from tradeagent.scanner import run_scan

    outs = []
    for name, prefetch in (("serial", False), ("prefetch", True)):
        p = SyntheticHistory(n_sessions=26, n_stocks=30)  # fresh: its call counter is in the report
        end = p.dates[-1]
        bs = BacktestSettings(days=3, end=end, prefetch=prefetch)
        run_backtest(p, SCFG, ACFG, TEMPLATES, bs, tmp_path / name, log=lambda *_: None)
        outs.append([(tmp_path / name / f).read_text() for f in ("scans.jsonl", "report.json", "trades.csv")])
    assert outs[0] == outs[1]

    # run_scan with a memo gives the same result as without, also after one symbol gets a quote
    from tradeagent.scanner import Quote, TickerData
    day = p.dates[-1]
    dd = p.day_data([a.symbol for a in p.assets_list], day)
    uni = {s: TickerData(asset=a, daily=tuple(b for b in p._daily[s] if b.date < day), bars=dd[s].bars)
           for s, a in ((a.symbol, a) for a in p.assets_list) if s in dd}
    t = ny_ts(day, "11:00")
    cfg_pass = dataclasses.replace(SCFG, spread_missing="pass")
    cfg_fail = dataclasses.replace(SCFG, spread_missing="fail")
    memo: dict = {}
    first = run_scan(t, uni, cfg_pass, (), "intraday", memo=memo)
    assert first == run_scan(t, uni, cfg_pass, (), "intraday")
    top = first.candidates[0]["symbol"]
    uni2 = dict(uni)
    uni2[top] = dataclasses.replace(uni[top], quotes=(Quote(t - 16 * 60, 9.99, 10.01),))
    assert run_scan(t, uni2, cfg_fail, (), "intraday", memo=memo) == run_scan(t, uni2, cfg_fail, (), "intraday")


def test_inspect_backtest_breaks_the_run_down(tmp_path):
    from tradeagent.inspect_backtest import inspect

    _run(tmp_path, SyntheticHistory())
    text = inspect(tmp_path)
    assert "## Watchlists" in text and "09:25 pre-market list" in text and "Intraday refreshes" in text
    assert "### scanner" in text and "by direction:" in text and "with 0.15% slippage per side" in text
    assert "## Pre-market picks (09:25 list)" in text and "Relative volume: median" in text


def test_day_quotes_never_look_ahead_and_respect_age():
    from tradeagent.backtest import _DayQuotes
    from tradeagent.scanner import Quote

    class Series:
        def session_quotes(self, symbols, date):
            return {s: [Quote(100, 9.9, 10.1), Quote(200, 0.0, 0.0), Quote(300, 9.95, 10.05), Quote(400, 5, 50)]
                    for s in symbols}

    class PerLookup:
        def __init__(self):
            self.asked = []

        def quote_before(self, symbol, ts):
            self.asked.append(ts)
            return Quote(ts - 10, 9.9, 10.1) if ts > 150 else None

    stats = {"quotes_fetched": 0}
    dq = _DayQuotes(Series(), "2026-10-01", stats)
    assert dq.latest("A", 300).ts == 100  # strictly before 300; the invalid 200 quote is skipped
    assert dq.latest("A", 301).ts == 300 and dq.latest("A", 100) is None
    assert dq.latest("A", 1000, max_age=60) is None and dq.latest("A", 1000).ts == 400
    assert stats["quotes_fetched"] == 1  # one download per symbol per day
    p = PerLookup()
    dq = _DayQuotes(p, "2026-10-01", stats)
    assert dq.latest("A", 100) is None and dq.latest("A", 200).ts == 190
    dq.latest("A", 200)
    assert p.asked == [100, 200]  # each (symbol, time) asked once


def test_entries_need_a_tight_recent_quote_and_fills_pay_the_spread(tmp_path):
    """S05 always quotes 0.8% wide: it may make a pre-market list (spreads are no longer filtered
    there) but never gets a new entry. Every trade records the spread it paid."""
    import csv

    r = _run(tmp_path, SyntheticHistory())
    rows = [x for x in csv.DictReader(open(tmp_path / "trades.csv", encoding="utf-8")) if x["arm"] not in ("orb", "orb15")]
    assert rows and not [x for x in rows if x["symbol"] == "S05"]  # the agent arms check the spread at entry
    assert all(float(x["entry_spread_bps"]) == pytest.approx(4.0, abs=0.01) for x in rows)  # synthetic 0.04% wide
    d = r["data"]
    assert d["entry_checks"] > 0 and d["entry_blocked_wide"] > 0  # S05 reached a list and was stopped
    assert "half the quoted spread + 0.01% slippage per side" in (tmp_path / "report.md").read_text()
    flat = _run(tmp_path / "flat", SyntheticHistory(), spread_costs=False, entry_spread_check=False)
    assert flat["settings"]["slippage_pct"] == 0.05
    rows = [x for x in csv.DictReader(open(tmp_path / "flat" / "trades.csv", encoding="utf-8")) if x["arm"] not in ("orb", "orb15")]
    assert rows and all(x["entry_spread_bps"] == "" for x in rows)


def test_run_time_is_logged_and_saved_outside_the_report(tmp_path):
    lines = []
    p = SyntheticHistory()
    run_backtest(p, SCFG, ACFG, TEMPLATES, BacktestSettings(days=2, end=p.dates[-1], refresh_min=30), tmp_path,
                 log=lines.append)
    day_lines = [x for x in lines if x.startswith("  20") and " candidates" in x]
    assert "day 1/2" in day_lines[0] and "elapsed" in day_lines[0] and "left" in day_lines[1]
    assert lines[-1].startswith("Finished in ")
    tm = json.loads((tmp_path / "timing.json").read_text())
    assert tm["sessions"] == 2 and {"scans", "trading", "waiting for bar data"} <= set(tm["parts_s"])
    assert "timing" not in (tmp_path / "report.json").read_text()


def test_skipping_refreshes_between_trading_steps_changes_no_trade(tmp_path):
    """Only the refresh that leaves the list at a trading step can change a trade: with or without
    the refreshes in between, trades and P&L are identical; only the scan log is shorter."""
    def run(name, every):
        p = SyntheticHistory(n_sessions=26, n_stocks=30)
        r = run_backtest(p, SCFG, ACFG, TEMPLATES, BacktestSettings(days=3, end=p.dates[-1], all_refreshes=every),
                         tmp_path / name, log=lambda *_: None)
        return r, (tmp_path / name / "trades.csv").read_text(), len((tmp_path / name / "scans.jsonl").read_text().splitlines())

    every, trades_every, n_every = run("every", True)
    step, trades_step, n_step = run("step", False)
    assert trades_every == trades_step and every["arms"] == step["arms"]
    assert n_step < n_every / 2  # 5-minute refreshes, trades every 15 minutes


def test_h2_arm_trades_only_long_names_from_the_0925_list_before_noon(tmp_path):
    import csv

    r = _run(tmp_path, SyntheticHistory())
    scans = [json.loads(line) for line in (tmp_path / "scans.jsonl").read_text().splitlines()]
    longs = {(s["scan_date"], w["symbol"]) for s in scans if s["phase"] == "premarket"
             for w in s["watchlist"] if w["bias"] == "long" and not w["kept_for_position"]}
    rows = [x for x in csv.DictReader(open(tmp_path / "trades.csv", encoding="utf-8")) if x["arm"] == "h2"]
    assert rows, "the synthetic market should give H2 something to trade"
    for x in rows:
        ts = dt.datetime.strptime(x["entry_utc"], "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
        assert x["direction"] == "long" and (ny_date(ts), x["symbol"]) in longs
        assert ny_minute(ts) < 12 * 60
    assert "## Hypotheses fixed before testing" in (tmp_path / "report.md").read_text()
    assert set(r["hypotheses"]) == {"H1", "H2", "H3", "H4", "H5"}


def test_hypothesis_verdicts():
    from tradeagent.backtest import hypotheses

    def arm(mean, se, n):
        return {"avg_net_per_trade_pct": mean, "se_net_per_trade_pct": se, "trades": n}

    h = hypotheses({"current": arm(0.05, 0.05, 40), "scanner": arm(0.40, 0.10, 120), "h2": arm(0.30, 0.10, 45)})
    assert h["H1"]["verdict"] == "holds" and abs(h["H1"]["t"] - 0.35 / (0.0125 ** 0.5)) < 1e-9
    assert h["H2"]["verdict"] == "holds"
    h = hypotheses({"current": arm(0.05, 0.05, 40), "scanner": arm(0.10, 0.10, 120), "h2": arm(0.30, 0.10, 12)})
    assert h["H1"]["verdict"] == "not shown" and h["H2"]["verdict"] == "too few trades"
