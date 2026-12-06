import pytest

from tradeagent.broker import Order, PaperBroker
from tradeagent.config import CostConfig, RiskConfig
from tradeagent.risk import RiskGuardedBroker, RiskLayer
from tradeagent.schema import RiskState

DAY1 = 1_764_979_200  # 2025-12-06 00:00 UTC
DAY2 = DAY1 + 86_400


def layer(tmp_path, **kw):
    return RiskLayer(RiskConfig(**kw), tmp_path)


def test_drawdown_trips_and_latches(tmp_path):
    r = layer(tmp_path, max_daily_loss=1.0)
    r.update(DAY1, 10_000)
    r.update(DAY1 + 60, 8_600)  # -14%
    assert not r.kill_latched and r.state(8_600) == RiskState.NEAR_LIMIT
    r.update(DAY1 + 120, 8_500)  # -15%
    assert r.kill_latched and r.state(8_500) == RiskState.HALT
    r.update(DAY2, 9_900)  # recovery does not un-latch
    assert r.state(9_900) == RiskState.HALT
    with pytest.raises(ValueError):
        r.reset_kill_switch("  ")
    r.reset_kill_switch("operator reviewed")
    assert not r.kill_latched


def test_reduce_only_allowed_when_halted(tmp_path):
    r = layer(tmp_path)
    r.update(DAY1, 10_000)
    r.kill_latched = True
    assert not r.check(Order("X", 1.0, "add"), 1.0, 100, 10_000, 100).allowed
    v = r.check(Order("X", -0.5, "trim"), 1.0, 100, 10_000, 100)
    assert v.allowed and v.qty == -0.5
    assert r.check(Order("X", -1.0, "flat"), 1.0, 100, 10_000, 100).allowed


def test_kill_file_blocks_new_risk(tmp_path):
    r = layer(tmp_path)
    r.update(DAY1, 10_000)
    assert r.check(Order("X", 1.0, "add"), 0.0, 100, 10_000, 0).allowed
    (tmp_path / "KILL").write_text("stop")
    v = r.check(Order("X", 1.0, "add"), 0.0, 100, 10_000, 0)
    assert not v.allowed and "kill file" in v.reason


def test_position_and_gross_caps_clamp(tmp_path):
    r = layer(tmp_path, max_position_frac=0.2, max_gross_frac=0.3)
    r.update(DAY1, 10_000)
    v = r.check(Order("X", 100.0, "big"), 0.0, 100, 10_000, 0)  # wants 10,000 notional
    assert v.allowed and v.qty == pytest.approx(20.0)              # capped at 2,000
    v = r.check(Order("X", 20.0, "more"), 0.0, 100, 10_000, 2_500)  # only 500 gross room
    assert v.qty == pytest.approx(5.0)
    assert not r.check(Order("X", 1.0, "full"), 0.0, 100, 10_000, 3_000).allowed


def test_daily_loss_halts_until_next_day(tmp_path):
    r = layer(tmp_path, max_daily_loss=0.03)
    r.update(DAY1, 10_000)
    r.update(DAY1 + 60, 9_650)
    assert r.state(9_650) == RiskState.HALT
    r.update(DAY2, 9_650)
    assert r.state(9_650) == RiskState.SAFE


def test_stale_snapshot_halts(tmp_path):
    r = layer(tmp_path)
    r.update(DAY1, 10_000)
    assert r.state(10_000, snapshot_age_candles=3) == RiskState.HALT
    assert r.state(10_000, snapshot_age_candles=1) == RiskState.SAFE


def test_guarded_broker_clamps_and_records_rejections(tmp_path):
    r = layer(tmp_path)
    r.update(DAY1, 10_000)
    gb = RiskGuardedBroker(PaperBroker(10_000, CostConfig(taker_fee_bps=0, slippage_bps=0)), r)
    fill = gb.submit(Order("X", 1_000.0, "huge"), DAY1, 100.0, None, {"X": 100.0})
    assert fill.qty == pytest.approx(20.0)  # 20% of 10k at 100
    r.kill_latched = True
    assert gb.submit(Order("X", 1.0, "add"), DAY1, 100.0, None, {"X": 100.0}) is None
    assert gb.rejected and "no new risk" in gb.rejected[-1]["reason"]
    assert gb.submit(Order("X", -20.0, "exit"), DAY1, 100.0, None, {"X": 100.0}) is not None
    assert gb.position("X").qty == 0


def test_paper_broker_costs_and_pnl():
    b = PaperBroker(10_000, CostConfig(taker_fee_bps=10, slippage_bps=5))
    f1 = b.submit(Order("X", 1.0, "buy"), 0, 100.0, 4.0)  # half spread 2bps + 5bps slip
    assert f1.price == pytest.approx(100 * (1 + 7e-4))
    assert f1.fee == pytest.approx(f1.price * 10e-4)
    f2 = b.submit(Order("X", -1.0, "sell"), 1, 110.0, 4.0)
    assert b.position("X").qty == 0
    assert b.realized_pnl == pytest.approx(f2.price - f1.price)
    assert b.equity({"X": 110.0}) == pytest.approx(10_000 + f2.price - f1.price - f1.fee - f2.fee)
