import pytest

from tradeagent.state_engine import (BookSnapshot, NotEnoughData, PortfolioView, Trade, build_snapshot)
from tradeagent.synth import synthetic_candles

PF = PortfolioView(equity=10_000, peak_equity=10_500, day_start_equity=10_100, position_notional=1_000,
                   unrealized_pnl=12.5)


def _book(ts, mid=45_000.0):
    bids = tuple((mid - 1 - i, 0.5 + i * 0.1) for i in range(50))
    asks = tuple((mid + 1 + i, 0.4 + i * 0.1) for i in range(50))
    return BookSnapshot(ts, bids, asks)


def _trades(start, end, step=7):
    return [Trade(t, 45_000.0, 0.01 * (1 + t % 3), "buy" if t % 2 else "sell") for t in range(start, end, step)]


def test_future_data_never_changes_a_snapshot():
    candles = synthetic_candles(400)
    now = candles[300].ts_close
    past = [c for c in candles if c.ts_close <= now]
    s_past = build_snapshot(now, "BTC-USD", past, PF, _book(now - 1), _trades(now - 600, now + 1))
    # Same call with future candles, future trades and a book received after `now` added.
    s_all = build_snapshot(now, "BTC-USD", candles, PF, _book(now - 1), _trades(now - 600, now + 3600))
    assert s_all == s_past
    # A book received after `now` must be ignored entirely.
    s_late_book = build_snapshot(now, "BTC-USD", past, PF, _book(now + 5), _trades(now - 600, now + 1))
    assert s_late_book.spread_bps is None and s_late_book.imbalance is None


def test_partially_formed_candle_is_excluded():
    candles = synthetic_candles(100)
    now = candles[60].ts_close + 30  # half way through candle 61
    s = build_snapshot(now, "BTC-USD", candles, PF)
    assert s.last_close_ts == candles[60].ts_close
    assert s.price == candles[60].close


def test_snapshot_fits_token_budget_and_is_deterministic():
    candles = synthetic_candles(400)
    now = candles[-1].ts_close
    s1 = build_snapshot(now, "BTC-USD", candles, PF, _book(now), _trades(now - 300, now))
    s2 = build_snapshot(now, "BTC-USD", candles, PF, _book(now), _trades(now - 300, now))
    assert s1.render() == s2.render()
    assert s1.approx_tokens() < 400
    assert "na" not in s1.render().split("m60z=")[1].split(" ")[0]


def test_not_enough_data():
    with pytest.raises(NotEnoughData):
        build_snapshot(10**10, "BTC-USD", synthetic_candles(20), PF)


def test_portfolio_fields():
    candles = synthetic_candles(100)
    s = build_snapshot(candles[-1].ts_close, "BTC-USD", candles, PF)
    assert s.pos_frac == pytest.approx(0.1)
    assert s.dd_equity == pytest.approx(10_000 / 10_500 - 1)
    assert s.day_pnl == pytest.approx(10_000 / 10_100 - 1)


def test_flow_uses_taker_side():
    candles = synthetic_candles(100)
    now = candles[-1].ts_close
    buys = [Trade(now - 10, 1.0, 2.0, "buy"), Trade(now - 5, 1.0, 1.0, "sell")]
    s = build_snapshot(now, "BTC-USD", candles, PF, trades=buys)
    assert s.flow == pytest.approx((2 - 1) / 3)
    assert s.n_trades == 2
