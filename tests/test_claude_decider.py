import json
from types import SimpleNamespace

import pytest

from tradeagent.decider import (ClaudeDecider, DeciderError, HeuristicDecider, claude_output_schema,
                                claude_user_message, decisions_from_claude)
from tradeagent.journal import Journal
from tradeagent.review import compare_models
from tradeagent.state_engine import PortfolioView, build_snapshot
from tradeagent.synth import synthetic_candles

from .conftest import make_setup
from .test_loop import make_agent, run

SETUPS = [make_setup("a", dirs=("long",)), make_setup("b", dirs=("short",), k=0.75)]


def _snap():
    c = synthetic_candles(300, granularity_s=900)
    return build_snapshot(c[-1].ts_close, "BTC-USD", c, PortfolioView(10_000, 10_000, 10_000, 0, 0), granularity_s=900)


def _row(name, d=(0.2, 0.3, 0.5), quality=2):
    return {"setup": name,
            "regime_probs": {"trending": 0.2, "mean_reverting": 0.5, "high_vol": 0.2, "crisis": 0.1},
            "direction_probs": {"long": d[0], "short": d[1], "neutral": d[2]},
            "toxic_flow_prob": 0.1, "setup_quality": quality,
            "risk_state_probs": {"safe": 0.8, "near_limit": 0.15, "halt": 0.05},
            "rationale": f"because {name}"}


class FakeMessages:
    def __init__(self, text, stop="end_turn", raise_exc=None):
        self.text, self.stop, self.raise_exc, self.kwargs = text, stop, raise_exc, None

    def create(self, **kwargs):
        self.kwargs = kwargs
        if self.raise_exc:
            raise self.raise_exc
        return SimpleNamespace(stop_reason=self.stop, model="claude-opus-5-5",
                               usage=SimpleNamespace(input_tokens=2000, output_tokens=1000),
                               content=[SimpleNamespace(type="thinking", thinking=""),
                                        SimpleNamespace(type="text", text=self.text)])


def _decider(text, **kw):
    msgs = FakeMessages(text, **kw)
    d = ClaudeDecider(_client=SimpleNamespace(beta=SimpleNamespace(messages=msgs)), granularity_s=900)
    return d, msgs


def test_request_shape_and_parsing():
    d, msgs = _decider(json.dumps({"setups": [_row("a", (0.62, 0.18, 0.20), 3), _row("b")]}))
    out = d.decide(_snap(), SETUPS)
    kw = msgs.kwargs
    assert kw["model"] == "claude-opus-5-5"
    assert kw["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in kw["betas"]
    assert kw["output_config"]["effort"] == "medium"
    assert kw["output_config"]["format"]["schema"] == claude_output_schema(SETUPS)
    assert "thinking" not in kw and "temperature" not in kw
    msg = kw["messages"][0]["content"]
    assert "Random-walk reference" in msg and "upper" in msg and "Invalidation" in msg
    a, b = out
    assert (a.setup, a.direction.value, a.setup_quality) == ("a", "long", 3)
    assert b.direction.value == "neutral" and b.regime.value == "mean_reverting"
    assert d.last_meta["notes"] == {"a": "because a", "b": "because b"}
    assert d.last_meta["cost_usd"] == pytest.approx((2000 * 4 + 1000 * 20) / 1e6)


def test_probabilities_are_renormalised_and_value_follows_them():
    rows = [_row("a", (0.50, 0.30, 0.22)), _row("b", (0.1, 0.6, 0.3))]  # 'a' sums to 1.02
    out, _ = decisions_from_claude({"setups": rows}, SETUPS)
    assert sum(out[0].direction_probs.values()) == pytest.approx(1.0)
    assert out[1].direction.value == "short"


@pytest.mark.parametrize("payload", [
    {"setups": [_row("a")]},                                      # missing setup b
    {"setups": [_row("a", (0.9, 0.9, 0.9)), _row("b")]},          # nonsense probabilities
    {"setups": [{**_row("a"), "toxic_flow_prob": 1.7}, _row("b")]},
    {"setups": [{**_row("a"), "setup_quality": 5}, _row("b")]},
    {"nothing": []},
])
def test_bad_answers_fail_closed(payload):
    with pytest.raises(DeciderError):
        decisions_from_claude(payload, SETUPS)


@pytest.mark.parametrize("kw", [dict(stop="refusal"), dict(stop="max_tokens"),
                                dict(raise_exc=RuntimeError("401 unauthorized"))])
def test_api_problems_fail_closed(kw):
    d, _ = _decider(json.dumps({"setups": [_row("a"), _row("b")]}), **kw)
    with pytest.raises(DeciderError):
        d.decide(_snap(), SETUPS)


def test_non_json_fails_closed():
    d, _ = _decider("sure! here you go")
    with pytest.raises(DeciderError):
        d.decide(_snap(), SETUPS)


def test_user_message_is_compact():
    msg = claude_user_message(_snap(), SETUPS, 900)
    assert len(msg) < 4000


def test_shadows_are_journaled_and_compared(tmp_path):
    candles = synthetic_candles(500, seed=4, granularity_s=60)
    agent = make_agent(tmp_path, HeuristicDecider(), setups=[make_setup("s1", k=0.75)])
    shadow = HeuristicDecider(name="shadow_copy")
    agent.shadows = [shadow]
    run(agent, candles)
    sh = list(agent.journal.read("shadows"))
    ds = list(agent.journal.read("decisions"))
    assert len(sh) == len(ds) and all(x["decider"] == "shadow_copy" for x in sh)
    cmp = compare_models(ds, sh, list(agent.journal.read("candles")))
    row = cmp["per_setup"]["s1"]
    assert cmp["models"] == ["heuristic", "shadow_copy"] and row["n"] > 100
    # identical models score identically
    assert row["models"]["heuristic"]["brier"] == pytest.approx(row["models"]["shadow_copy"]["brier"])


def test_a_failing_shadow_never_blocks_trading(tmp_path):
    class Broken:
        name = "broken"

        def decide(self, snapshot, setups):
            raise RuntimeError("boom")

    candles = synthetic_candles(120, seed=1, granularity_s=60)
    agent = make_agent(tmp_path, HeuristicDecider())
    agent.shadows = [Broken()]
    agent.journal = Journal(None)
    run(agent, candles, start=60, stop=70)
    assert len(list(agent.journal.read("decisions"))) == 10
    assert all("shadow broken" in e["error"] for e in agent.journal.read("errors"))
