import json
import math

import pytest

from tradeagent.decider import HeuristicDecider
from tradeagent.review import (brier, calibration_table, fit_calibrator, label_decision, run_review,
                               write_review)
from tradeagent.synth import synthetic_candles

from .conftest import make_setup
from .test_loop import make_agent, run


def c(ts, o, h, l, cl):
    return {"ts_open": ts, "open": o, "high": h, "low": l, "close": cl, "volume": 1}


# barrier = 1.0 * 0.01 * sqrt(4) = 2% -> up 102.02, down 98.02 from 100
@pytest.mark.parametrize("bars,expected", [
    ([c(0, 100, 101, 99.5, 100.5), c(60, 100.5, 102.5, 100, 102)], "long"),
    ([c(0, 100, 100.5, 97.5, 98)], "short"),
    ([c(0, 100, 101, 99, 100)] * 4, "neutral"),
    ([c(0, 100, 103, 97, 100)], "ambiguous"),
])
def test_label_decision(bars, expected):
    bars = [{**b, "ts_open": 60 * i} for i, b in enumerate(bars)]
    bars += [c(60 * (len(bars) + j), 100, 100.1, 99.9, 100) for j in range(4)]
    assert label_decision(0, 100.0, 0.01, 4, 1.0, bars) == expected


def test_label_needs_full_horizon():
    assert label_decision(0, 100.0, 0.01, 4, 1.0, [c(0, 100, 101, 99, 100)]) is None


def test_label_ignores_candles_before_decision():
    bars = [c(-60, 100, 120, 80, 100)] + [c(60 * i, 100, 100.1, 99.9, 100) for i in range(4)]
    assert label_decision(0, 100.0, 0.01, 4, 1.0, bars) == "neutral"


def test_brier():
    assert brier({"long": 1, "short": 0, "neutral": 0}, "long") == 0
    assert brier({"long": 1 / 3, "short": 1 / 3, "neutral": 1 / 3}, "short") == pytest.approx(2 / 3)


def test_calibration_and_monotone_fit():
    pairs = [(0.25, 0)] * 60 + [(0.25, 1)] * 40 + [(0.55, 1)] * 30 + [(0.55, 0)] * 70 + \
            [(0.85, 1)] * 70 + [(0.85, 0)] * 30
    table = calibration_table(pairs)
    assert [r["n"] for r in table] == [100, 100, 100]
    knots = fit_calibrator(table)
    ys = [k[1] for k in knots]
    assert ys == sorted(ys) and knots[0] == [0.0, 0.0] and knots[-1][0] == 1.0


def test_review_on_replay_journal(tmp_path):
    candles = synthetic_candles(1200, seed=11, granularity_s=60)
    agent = make_agent(tmp_path, HeuristicDecider(), setups=[make_setup("trend", k=0.75, horizon=16)])
    run(agent, candles)
    result = run_review(agent.journal, min_resolved_for_calibration=200)
    m = result.metrics
    assert m["resolved"] > 500 and "trend" in m["per_setup"]
    assert 0 <= m["per_setup"]["trend"]["brier"] <= 2
    md, prop = write_review(result, tmp_path / "review", "test")
    assert "Nightly review" in md.read_text()
    assert "calibrator_knots" in json.loads(prop.read_text())


# ---- live timing and what-if
from tradeagent.journal import Journal  # noqa: E402
from tradeagent.review import anchor_ts, simulate_trade, what_if  # noqa: E402


def test_live_decisions_are_labelled_from_the_next_candle():
    # decided 2 s after the close at 900; the very next candle (opening at 900) hits the upper barrier
    bars = [c(0, 100, 100.1, 99.9, 100)] + [c(900, 100, 103, 99.9, 102.5)] + \
           [c(900 * i, 100, 100.1, 99.9, 100) for i in range(2, 8)]
    rec = {"t": 902, "price": 100.0, "sig1": 0.01, "horizon": 4, "barrier_k": 1.0}
    assert anchor_ts(rec, 900) == 900
    assert label_decision(anchor_ts(rec, 900), 100.0, 0.01, 4, 1.0, bars) == "long"
    assert anchor_ts({**rec, "candle_close": 900}, 60) == 900


def test_simulate_trade_rules():
    up = [c(0, 100, 102.5, 99.9, 102)] + [c(60 * i, 100, 100.1, 99.9, 100) for i in range(1, 4)]
    assert simulate_trade("long", 0, 100.0, 0.01, 4, 1.0, up)[1] == pytest.approx(math.exp(0.02) - 1)
    assert simulate_trade("short", 0, 100.0, 0.01, 4, 1.0, up)[1] == pytest.approx(-(math.exp(0.02) - 1))
    gap = [c(0, 95, 96, 94, 95)] + up[1:]  # opens through the long stop: filled at the open
    assert simulate_trade("long", 0, 100.0, 0.01, 4, 1.0, gap)[1] == pytest.approx(-0.05)
    flat = [c(60 * i, 100, 100.1, 99.9, 100.5) for i in range(4)]
    assert simulate_trade("long", 0, 100.0, 0.01, 4, 1.0, flat)[1] == pytest.approx(0.005)
    assert simulate_trade("long", 0, 100.0, 0.01, 4, 1.0, flat[:2]) is None


def test_what_if_respects_threshold_direction_and_one_trade_at_a_time():
    bars = [c(60 * i, 100, 100.1, 99.9, 100) for i in range(40)]
    bars[1] = c(60, 100, 103, 99.9, 102)  # the upper barrier is hit in the second candle
    def rec(t, pl, ps, q=2):
        return {"t": t, "setup": "s", "price": 100.0, "sig1": 0.01, "horizon": 4, "barrier_k": 1.0,
                "raw_direction_probs": {"long": pl, "short": ps, "neutral": 1 - pl - ps},
                "decision": {"setup_quality": q}}
    recs = [rec(0, 0.7, 0.2), rec(60, 0.7, 0.2), rec(120, 0.55, 0.3, q=1), rec(600, 0.3, 0.65)]
    out = what_if(recs, bars, {"s": ["long"]}, round_trip_cost=0.01)["s"]["rows"]
    by = {r["threshold"]: r for r in out}
    # > 60%: trade at t=0 wins; t=60 skipped (still open); t=600 is short-only -> not allowed
    assert by[0.6]["any"]["trades"] == 1
    assert by[0.6]["any"]["mean"] == pytest.approx(math.exp(0.02) - 1 - 0.01)
    # > 50%: also takes t=120 (after the first trade closed at the 60 s candle)
    assert by[0.5]["any"]["trades"] == 2 and by[0.5]["quality"]["trades"] == 1
    # always: trades every free chance in the allowed direction
    assert by[0.0]["any"]["trades"] >= 3


def test_review_reports_what_if(tmp_path):
    from tradeagent.decider import HeuristicDecider
    from tradeagent.review import run_review, what_if_markdown

    candles = synthetic_candles(900, seed=2, granularity_s=60)
    agent = make_agent(tmp_path, HeuristicDecider(), setups=[make_setup("s1", dirs=("long",), k=0.75)])
    agent.journal = Journal(tmp_path / "j")
    run(agent, candles)
    res = run_review(agent.journal, allowed={"s1": ["long"]}, round_trip_cost=0.0084)
    wi = res.metrics["what_if"]["heuristic"]["s1"]
    assert [r["threshold"] for r in wi["rows"]][0] == 0.0 and wi["rows"][0]["any"]["trades"] > 20
    assert wi["target_net"] == pytest.approx(math.exp(wi["median_bracket"]) - 1 - 0.0084)
    md = "\n".join(what_if_markdown(res.metrics["what_if"], res.metrics["what_if_settings"]))
    assert "(current)" in md and "always" in md
