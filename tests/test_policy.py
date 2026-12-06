import math

import pytest

from tradeagent.config import CostConfig, GateConfig
from tradeagent.policy import (Calibrator, barrier_outcomes, evaluate_entry, kelly_fraction,
                               position_needs_review, round_trip_cost)
from tradeagent.schema import Direction, RiskState

from .conftest import make_decision, make_setup

GATE = GateConfig()
COSTS = CostConfig(taker_fee_bps=6, slippage_bps=2)
SIG1 = 0.004  # 0.4% per candle


@pytest.mark.parametrize("p,b,expected", [(0.6, 1.0, 0.2), (0.5, 2.0, 0.25), (0.7, 1.5, 0.5)])
def test_kelly_matches_binary_closed_form(p, b, expected):
    # bet x: win b*x with prob p, lose x otherwise -> f* = p - (1-p)/b
    assert kelly_fraction([(p, b), (1 - p, -1.0)]) == pytest.approx(expected, abs=1e-7)


def test_kelly_zero_without_edge():
    assert kelly_fraction([(0.5, 1.0), (0.5, -1.0)]) == 0.0
    assert kelly_fraction([(0.4, 1.0), (0.6, -1.0)]) == 0.0


def test_kelly_three_outcomes_is_growth_optimal():
    outs = barrier_outcomes(0.55, 0.30, 0.15, 0.02, 0.002)
    f = kelly_fraction(outs)

    def g(x):
        return sum(p * math.log(1 + x * r) for p, r in outs)

    assert f > 0
    assert g(f) >= g(f * 0.9) and g(f) >= g(f * 1.1)


def test_gate_fires_and_sizes_at_quarter_kelly():
    g = evaluate_entry(make_decision(), make_setup(), RiskState.SAFE, SIG1, 2.0, GATE, COSTS)
    assert g.fire, g.reasons
    assert g.notional_frac == pytest.approx(0.25 * g.full_kelly)
    assert g.barrier == pytest.approx(1.0 * SIG1 * math.sqrt(16))
    assert not g.escalate


@pytest.mark.parametrize("kwargs,det,needle", [
    (dict(quality=1), RiskState.SAFE, "setup_quality"),
    (dict(direction="neutral", p=0.8), RiskState.SAFE, "neutral"),
    (dict(p=0.60), RiskState.SAFE, "<= 0.6"),  # strictly above 0.60 required
    (dict(p=0.55), RiskState.SAFE, "<= 0.6"),
    (dict(risk="near_limit"), RiskState.SAFE, "risk_state"),  # model stricter than code
    (dict(), RiskState.HALT, "risk_state"),                   # code stricter than model
    (dict(toxic=True), RiskState.SAFE, "toxic_flow"),
])
def test_gate_blocks(kwargs, det, needle):
    g = evaluate_entry(make_decision(**kwargs), make_setup(), det, SIG1, 2.0, GATE, COSTS)
    assert not g.fire
    assert g.notional_frac == 0.0
    assert any(needle in r for r in g.reasons), g.reasons


def test_gate_blocks_direction_not_allowed_by_setup():
    g = evaluate_entry(make_decision(direction="short"), make_setup(dirs=("long",)), RiskState.SAFE, SIG1,
                       2.0, GATE, COSTS)
    assert not g.fire and any("not allowed" in r for r in g.reasons)


def test_gate_blocks_when_costs_eat_the_edge():
    tiny_sig = 0.00005  # bracket narrower than round-trip costs
    g = evaluate_entry(make_decision(p=0.62), make_setup(), RiskState.SAFE, tiny_sig, 10.0, GATE, COSTS)
    assert not g.fire and any("Kelly" in r for r in g.reasons)


def test_crisis_regime_requires_escalation():
    g = evaluate_entry(make_decision(regime="crisis"), make_setup(), RiskState.SAFE, SIG1, 2.0, GATE, COSTS)
    assert g.fire and g.escalate


def test_calibration_feeds_the_gate():
    shrink = Calibrator(((0.0, 0.0), (0.8, 0.55), (1.0, 0.7)))
    g = evaluate_entry(make_decision(p=0.8), make_setup(), RiskState.SAFE, SIG1, 2.0, GATE, COSTS, shrink)
    assert not g.fire and g.prob == pytest.approx(0.55)


def test_calibrator_validation_and_mass():
    with pytest.raises(ValueError):
        Calibrator(((0.0, 0.0), (0.5, 0.7), (0.6, 0.6), (1.0, 1.0)))
    with pytest.raises(ValueError):
        Calibrator(((0.1, 0.0), (1.0, 1.0)))
    probs = Calibrator(((0.0, 0.0), (0.5, 0.6), (1.0, 1.0))).direction_probs(
        {"long": 0.5, "short": 0.45, "neutral": 0.05})
    assert sum(probs.values()) == pytest.approx(1.0) and min(probs.values()) >= 0


def test_round_trip_cost():
    assert round_trip_cost(COSTS, 2.0) == pytest.approx(2 * (6 + 2 + 1) / 1e4)


def test_position_review_triggers():
    assert position_needs_review(make_decision(p=0.8), Direction.LONG, GATE) is None
    assert "p=" in position_needs_review(make_decision(direction="short", p=0.7), Direction.LONG, GATE)
    assert "crisis" in position_needs_review(make_decision(regime="crisis"), Direction.LONG, GATE)
