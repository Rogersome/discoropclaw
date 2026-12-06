from types import SimpleNamespace

import pytest

from tradeagent.escalation import (EscalationContext, Escalator, OpusBrain, Verdict, VERDICT_SCHEMA)

CTX = EscalationContext(kind="entry", setup_name="s1", thesis="t", invalidation="i",
                        snapshot_text="t=1 px=1", decision_json="{}", proposal="open long", reason="crisis")
POS_CTX = EscalationContext(**{**CTX.__dict__, "kind": "position"})


@pytest.mark.parametrize("raw,action,mult", [
    ('{"action":"reduce","size_multiplier":0.4,"reasoning":"r"}', "reduce", 0.4),
    ('{"action":"reduce","size_multiplier":3.0,"reasoning":"r"}', "approve", 1.0),  # cannot add size
    ('{"action":"approve","size_multiplier":2.5,"reasoning":"r"}', "approve", 1.0),
    ('{"action":"veto","size_multiplier":0.9,"reasoning":"r"}', "veto", 0.0),
    ('{"action":"reduce","size_multiplier":-1,"reasoning":"r"}', "reduce", 0.0),
])
def test_verdict_never_adds_size(raw, action, mult):
    v = Verdict.from_model_json(raw)
    assert (v.action, v.size_multiplier) == (action, mult)


class Boom:
    def review(self, ctx):
        raise RuntimeError("network down")


class Fixed:
    def __init__(self, v):
        self.v, self.calls = v, 0

    def review(self, ctx):
        self.calls += 1
        return self.v


def test_failures_are_veto_for_entries_and_hold_for_positions():
    e = Escalator(Boom())
    assert e.review(CTX, 1, "d").action == "veto"
    e2 = Escalator(Boom())
    v = e2.review(POS_CTX, 1, "d")
    assert v.action == "approve" and v.size_multiplier == 1.0 and v.source == "fail_safe"
    assert Escalator(None).review(CTX, 1, "d").action == "veto"


def test_cooldown_and_daily_budget():
    brain = Fixed(Verdict(action="approve", size_multiplier=1.0, reasoning="ok"))
    e = Escalator(brain, cooldown_candles=5, max_per_day=2)
    assert e.review(CTX, 10, "d1").source == "brain"
    assert "cooldown" in e.review(CTX, 12, "d1").reasoning
    assert e.review(CTX, 15, "d1").source == "brain"
    assert "budget" in e.review(CTX, 30, "d1").reasoning
    assert e.review(CTX, 40, "d2").source == "brain"  # new day, new budget
    assert brain.calls == 3


class FakeMessages:
    def __init__(self, resp):
        self.resp, self.kwargs = resp, None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return self.resp


def _client(stop_reason, text):
    content = [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)]
    msgs = FakeMessages(SimpleNamespace(stop_reason=stop_reason, content=content))
    return SimpleNamespace(beta=SimpleNamespace(messages=msgs)), msgs


def test_opus_brain_request_and_parse():
    client, msgs = _client("end_turn", '{"action":"reduce","size_multiplier":0.5,"reasoning":"thin"}')
    v = OpusBrain(_client=client).review(CTX)
    assert (v.action, v.size_multiplier) == ("reduce", 0.5)
    kw = msgs.kwargs
    assert kw["model"] == "claude-opus-5-5"
    assert kw["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in kw["betas"]
    assert kw["output_config"]["format"] == {"type": "json_schema", "schema": VERDICT_SCHEMA}
    assert "thinking" not in kw  # Opus 5.5: thinking is always on; effort is the control
    assert "crisis" in kw["messages"][0]["content"]


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_opus_brain_fail_safe_on_bad_stop(stop):
    client, _ = _client(stop, "{}")
    assert OpusBrain(_client=client).review(CTX).action == "veto"


def test_malformed_model_output_is_veto():
    client, _ = _client("end_turn", "not json")
    assert Escalator(OpusBrain(_client=client)).review(CTX, 1, "d").action == "veto"
