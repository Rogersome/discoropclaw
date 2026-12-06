import pytest

from tradeagent.decider import (DeciderError, HeuristicDecider, JevDecider, build_request,
                                decisions_from_answers, p_no_barrier_hit, parse_answers)
from tradeagent.state_engine import PortfolioView, build_snapshot
from tradeagent.synth import synthetic_candles

from .conftest import make_setup

PF = PortfolioView(10_000, 10_000, 10_000, 0.0, 0.0)


def _snap():
    c = synthetic_candles(300)
    return build_snapshot(c[-1].ts_close, "BTC-USD", c, PF)


def test_no_barrier_probability():
    assert p_no_barrier_hit(1.0) == pytest.approx(0.3708, abs=1e-3)
    assert p_no_barrier_hit(0.5) < p_no_barrier_hit(1.0) < p_no_barrier_hit(2.0)


def test_heuristic_is_valid_and_deterministic():
    setups = [make_setup("a"), make_setup("b", k=0.75)]
    d1 = HeuristicDecider().decide(_snap(), setups)
    d2 = HeuristicDecider().decide(_snap(), setups)
    assert [d.setup for d in d1] == ["a", "b"]
    assert d1 == d2


def _answers(setup="a", **over):
    base = {
        f"{setup}.regime": {"value": "trending", "probabilities": {"trending": .7, "mean_reverting": .1,
                                                                  "high_vol": .1, "crisis": .1}},
        f"{setup}.direction": {"value": "long", "probabilities": {"long": .65, "short": .2, "neutral": .15}},
        f"{setup}.toxic_flow": {"value": False, "probability": 0.2},
        f"{setup}.setup_quality": {"value": 2},
        f"{setup}.risk_state": {"value": "safe", "probabilities": {"safe": .9, "near_limit": .08, "halt": .02}},
    }
    base.update(over)
    return [{"id": k, **v} for k, v in base.items()]


def test_answers_to_decisions():
    ds = decisions_from_answers([make_setup("a")], parse_answers({"answers": _answers()}))
    assert ds[0].direction_confidence() == pytest.approx(0.65) and ds[0].setup_quality == 2


def test_missing_or_invalid_answers_fail_closed():
    with pytest.raises(DeciderError):
        parse_answers({"result": []})
    answers = [a for a in _answers() if not a["id"].endswith("risk_state")]
    with pytest.raises(DeciderError):
        decisions_from_answers([make_setup("a")], parse_answers({"answers": answers}))
    bad = _answers(**{"a.direction": {"value": "long", "probabilities": {"long": .9, "short": .9, "neutral": 0}}})
    with pytest.raises(DeciderError):
        decisions_from_answers([make_setup("a")], parse_answers({"answers": bad}))
    bad_q = _answers(**{"a.setup_quality": {"value": 7}})
    with pytest.raises(DeciderError):
        decisions_from_answers([make_setup("a")], parse_answers({"answers": bad_q}))


def test_request_carries_all_setups_in_one_call():
    body = build_request(_snap(), [make_setup("a"), make_setup("b")], "jev-latest")
    ids = [q["id"] for q in body["questions"]]
    assert len(ids) == 10 and ids[0] == "a.regime" and ids[5] == "b.regime"
    assert body["state"].startswith("t=")


def test_jev_without_key_fails_closed(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    with pytest.raises(DeciderError):
        JevDecider("https://example.invalid").decide(_snap(), [make_setup("a")])
