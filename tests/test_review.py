import json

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
