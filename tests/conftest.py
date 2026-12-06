import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tradeagent.schema import JevDecision, SetupSpec  # noqa: E402


def make_decision(setup="s1", direction="long", p=0.8, quality=3, risk="safe", regime="trending",
                  toxic=False) -> JevDecision:
    rest = (1 - p) / 2
    dir_p = {"long": rest, "short": rest, "neutral": rest}
    dir_p[direction] = p
    reg_p = {"trending": 0.1, "mean_reverting": 0.1, "high_vol": 0.1, "crisis": 0.1}
    reg_p[regime] = 0.7
    risk_p = {"safe": 0.1, "near_limit": 0.1, "halt": 0.1}
    risk_p[risk] = 0.8
    return JevDecision(setup=setup, regime=regime, regime_probs=reg_p, direction=direction,
                       direction_probs=dir_p, toxic_flow=toxic, toxic_flow_prob=0.9 if toxic else 0.1,
                       setup_quality=quality, risk_state=risk, risk_state_probs=risk_p)


def make_setup(name="s1", symbol="BTC-USD", dirs=("long", "short"), horizon=16, k=1.0) -> SetupSpec:
    return SetupSpec(name=name, symbol=symbol, thesis="test thesis", allowed_directions=list(dirs),
                     horizon_candles=horizon, barrier_k=k, invalidation="test invalidation")


@pytest.fixture
def decision():
    return make_decision


@pytest.fixture
def setup_spec():
    return make_setup
