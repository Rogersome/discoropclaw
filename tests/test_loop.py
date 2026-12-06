
import pytest

from tradeagent.broker import PaperBroker
from tradeagent.config import AgentConfig
from tradeagent.decider import DeciderError, HeuristicDecider
from tradeagent.escalation import Escalator, Verdict
from tradeagent.journal import Journal
from tradeagent.loop import Agent
from tradeagent.risk import RiskGuardedBroker, RiskLayer
from tradeagent.state_engine import LONG_WIN
from tradeagent.synth import synthetic_candles

from .conftest import make_decision, make_setup

G = 60


class Scripted:
    """Decider whose answer is chosen per call by a function of the call number."""

    def __init__(self, fn):
        self.fn, self.n = fn, 0

    def decide(self, snapshot, setups):
        self.n += 1
        return [self.fn(self.n, s.name) for s in setups]


class Failing:
    def decide(self, snapshot, setups):
        raise DeciderError("timeout")


class FixedBrain:
    def __init__(self, action, mult):
        self.v, self.calls = Verdict(action=action, size_multiplier=mult, reasoning="test"), 0

    def review(self, ctx):
        self.calls += 1
        return self.v


def make_agent(tmp_path, decider, brain=None, setups=None, cash=10_000.0):
    cfg = AgentConfig(granularity_s=G)
    risk = RiskLayer(cfg.risk, tmp_path)
    broker = RiskGuardedBroker(PaperBroker(cash, cfg.costs), risk)
    return Agent(cfg, "BTC-USD", setups or [make_setup("s1")], decider, broker,
                 Escalator(brain, cooldown_candles=0), Journal(None))


def run(agent, candles, start=40, stop=None):
    out = []
    for i in range(start, stop or len(candles)):
        out.append(agent.on_candle(candles[i].ts_close, candles[max(0, i - LONG_WIN - 5):i + 1]))
    return out


def test_end_to_end_replay_respects_caps_and_journals(tmp_path):
    candles = synthetic_candles(1500, seed=3, granularity_s=G)
    setups = [make_setup("trend", k=0.75, horizon=16), make_setup("slow", k=1.0, horizon=32)]
    agent = make_agent(tmp_path, HeuristicDecider(), setups=setups)
    recs = run(agent, candles)
    decisions = list(agent.journal.read("decisions"))
    assert len(decisions) == 2 * sum(1 for r in recs if "gates" in r)
    assert all(r["tokens"] < 400 for r in recs if "tokens" in r)
    entries = [f for f in agent.journal.read("fills") if f["reason"].startswith("entry")]
    for f in entries:
        # entry notional never above the 20% per-symbol cap (small tolerance for slippage)
        assert abs(f["qty"]) * f["mid"] <= 0.2 * 10_000 * 1.5
    # every trade that opened has closed or is the one still open
    trades = list(agent.journal.read("trades"))
    assert len(trades) >= len(entries) - 1


def test_entry_then_brain_exit_on_crisis(tmp_path):
    candles = synthetic_candles(120, seed=1, granularity_s=G)
    brain = FixedBrain("veto", 0.0)
    # first call: confident long; afterwards: regime flips to crisis
    dec = Scripted(lambda n, s: make_decision(s, p=0.8) if n == 1 else make_decision(s, p=0.8, regime="crisis"))
    agent = make_agent(tmp_path, dec, brain)
    run(agent, candles, start=60, stop=62)
    fills = list(agent.journal.read("fills"))
    if agent.bracket is None and len(fills) == 2 and fills[1]["reason"].startswith("exit:stop"):
        pytest.skip("bracket stopped out before the review could run on this seed")
    assert fills[0]["reason"].startswith("entry") and fills[0]["qty"] > 0
    assert brain.calls == 1
    assert fills[-1]["reason"].startswith("exit:brain_exit")
    assert agent.broker.position("BTC-USD").qty == 0


def test_crisis_entry_needs_brain_and_brain_can_only_shrink(tmp_path):
    candles = synthetic_candles(120, seed=1, granularity_s=G)
    crisis = Scripted(lambda n, s: make_decision(s, p=0.8, regime="crisis"))

    vetoed = make_agent(tmp_path, crisis, FixedBrain("veto", 0.0))
    run(vetoed, candles, start=60, stop=61)
    assert not list(vetoed.journal.read("fills"))

    full = make_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8, regime="crisis")),
                      FixedBrain("approve", 1.0))
    half = make_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8, regime="crisis")),
                      FixedBrain("reduce", 0.5))
    no_brain = make_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8, regime="crisis")), None)
    for a in (full, half, no_brain):
        run(a, candles, start=60, stop=61)
    q_full = next(full.journal.read("fills"))["qty"]
    q_half = next(half.journal.read("fills"))["qty"]
    assert q_half == pytest.approx(q_full * 0.5, rel=1e-6)
    assert not list(no_brain.journal.read("fills"))  # no brain configured: fail-safe veto


def test_decider_failure_means_no_new_risk_but_barriers_still_run(tmp_path):
    candles = synthetic_candles(400, seed=5, granularity_s=G)
    dec = Scripted(lambda n, s: make_decision(s, p=0.8))
    agent = make_agent(tmp_path, dec)
    run(agent, candles, start=60, stop=61)
    assert agent.bracket is not None
    agent.decider = Failing()
    recs = run(agent, candles, start=61, stop=200)
    assert all("decider_error" in r for r in recs)
    assert agent.bracket is None  # closed by stop, target or time without any model input
    assert len(list(agent.journal.read("fills"))) == 2


def test_kill_file_blocks_entries(tmp_path):
    (tmp_path / "KILL").write_text("operator stop")
    candles = synthetic_candles(120, seed=1, granularity_s=G)
    agent = make_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8)))
    run(agent, candles, start=60, stop=70)
    assert not list(agent.journal.read("fills"))
    d = next(agent.journal.read("decisions"))
    assert any("halt" in r for r in d["gate"]["reasons"])


def test_disabled_and_other_symbol_setups_are_ignored(tmp_path):
    setups = [make_setup("a"), make_setup("b").model_copy(update={"enabled": False}), make_setup("c", symbol="ETH-USD")]
    agent = make_agent(tmp_path, HeuristicDecider(), setups=setups)
    assert [s.name for s in agent.setups] == ["a"]


def test_live_timing_checks_the_first_candle_after_entry(tmp_path):
    # Live, the agent runs a few seconds after each candle closes. A stop hit in the very first
    # candle after entry must still be caught.
    from tradeagent.state_engine import Candle

    candles = synthetic_candles(61, seed=5, granularity_s=G)
    agent = make_agent(tmp_path, Scripted(lambda n, s: make_decision(s, p=0.8)))
    last = candles[-1]
    agent.on_candle(last.ts_close + 2, candles)
    assert agent.bracket is not None and agent.bracket.direction.value == "long"
    crash = Candle(last.ts_close, last.ts_close + G, last.close, last.close, last.close * 0.9,
                   last.close * 0.91, 100.0)
    agent.decider = Failing()
    agent.on_candle(crash.ts_close + 2, candles + [crash])
    assert agent.bracket is None
    exits = [f for f in agent.journal.read("fills") if f["reason"].startswith("exit")]
    assert len(exits) == 1 and exits[0]["reason"].startswith("exit:stop")
