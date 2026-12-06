from pathlib import Path

import pytest
from pydantic import ValidationError

from tradeagent.config import AgentConfig, GateConfig
from tradeagent.schema import RiskState, compile_questions, load_setups

from .conftest import make_decision, make_setup

ROOT = Path(__file__).resolve().parent.parent


def test_valid_decision_and_confidence():
    d = make_decision(direction="short", p=0.7)
    assert d.direction_confidence() == pytest.approx(0.7)


def test_probabilities_must_sum_to_one():
    d = make_decision()
    bad = d.model_dump()
    bad["direction_probs"] = {"long": 0.8, "short": 0.8, "neutral": 0.1}
    with pytest.raises(ValidationError):
        type(d)(**bad)


def test_chosen_value_must_be_most_likely():
    d = make_decision(direction="long", p=0.8).model_dump()
    d["direction"] = "short"
    with pytest.raises(ValidationError):
        type(make_decision())(**d)


@pytest.mark.parametrize("field,value", [("setup_quality", 4), ("setup_quality", -1),
                                         ("regime", "panic"), ("risk_state", "ok")])
def test_out_of_schema_values_rejected(field, value):
    d = make_decision().model_dump()
    d[field] = value
    with pytest.raises(ValidationError):
        type(make_decision())(**d)


def test_extra_fields_rejected():
    d = make_decision().model_dump()
    d["size"] = 1.0
    with pytest.raises(ValidationError):
        type(make_decision())(**d)


def test_setup_cannot_allow_neutral():
    with pytest.raises(ValidationError):
        make_setup(dirs=("long", "neutral"))


def test_worst_risk_state():
    assert RiskState.worst(RiskState.SAFE, RiskState.NEAR_LIMIT) == RiskState.NEAR_LIMIT
    assert RiskState.worst(RiskState.HALT, RiskState.SAFE) == RiskState.HALT


def test_repo_setups_load_and_compile():
    setups = load_setups(ROOT / "config" / "setups.json")
    assert any(s.enabled for s in setups)
    qs = compile_questions(setups[0])
    assert [q["id"].split(".")[1] for q in qs] == ["regime", "direction", "toxic_flow", "setup_quality",
                                                   "risk_state"]
    assert str(setups[0].horizon_candles) in qs[1]["question"]


def test_repo_config_loads_and_rejects_unknown_keys():
    cfg = AgentConfig.load(ROOT / "config" / "agent.json")
    assert cfg.risk.max_drawdown == 0.15 and cfg.gate.kelly_multiplier == 0.25
    with pytest.raises(ValueError):
        AgentConfig.from_dict({"gate": {"kelly_multipler": 0.25}})


def test_kelly_multiplier_capped_at_quarter():
    with pytest.raises(ValueError):
        GateConfig(kelly_multiplier=0.5)
