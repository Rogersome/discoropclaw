"""Opening-range breakout (H4): entries, stops, the same-bar worst case, selection and costs."""
import pytest

from tradeagent import orb
from tradeagent.scanner import DailyBar, Quote, ny_ts
from tradeagent.state_engine import Candle

D = "2026-03-02"


def bar(hhmm, o, h, lo, c, v=1000.0):
    t = ny_ts(D, hhmm)
    return Candle(t, t + 300, o, h, lo, c, v)


FIRST_UP = bar("09:30", 10.0, 10.6, 9.9, 10.5, 50_000)
FIRST_DOWN = bar("09:30", 10.5, 10.6, 9.9, 10.0, 50_000)


def test_long_breakout_then_stop_with_a_gap_through_it():
    bars = [FIRST_UP, bar("09:35", 10.5, 10.55, 10.4, 10.5), bar("09:40", 10.55, 10.7, 10.52, 10.65),
            bar("09:45", 10.40, 10.45, 10.3, 10.35)]
    t = orb.simulate(bars, D, "16:00", orb.opening_bar(bars, D), atr_d=1.0)
    assert t["direction"] == "long" and t["entry_px"] == 10.6 and t["entry_ts"] == ny_ts(D, "09:40")
    assert t["stop"] == pytest.approx(10.5) and t["exit"] == "stop"
    assert t["exit_px"] == pytest.approx(10.40)  # opened below the stop: filled at the open


def test_short_held_to_the_close_and_a_gap_entry():
    bars = [FIRST_DOWN, bar("09:35", 9.8, 9.85, 9.6, 9.7), bar("15:55", 9.5, 9.6, 9.4, 9.45)]
    t = orb.simulate(bars, D, "16:00", orb.opening_bar(bars, D), atr_d=1.0)
    assert t["direction"] == "short" and t["entry_px"] == 9.8  # opened below the range low
    assert t["exit"] == "end_of_day" and t["exit_px"] == 9.45 and t["exit_ts"] == ny_ts(D, "16:00")


def test_entry_and_stop_in_one_bar_count_as_stopped_and_no_breakout_no_trade():
    bars = [FIRST_UP, bar("09:35", 10.55, 10.65, 10.40, 10.6)]
    t = orb.simulate(bars, D, "16:00", orb.opening_bar(bars, D), atr_d=1.0)
    assert t["exit"] == "stop" and t["exit_px"] == pytest.approx(10.5)
    quiet = [FIRST_UP, bar("09:35", 10.5, 10.55, 10.4, 10.5)]
    assert orb.simulate(quiet, D, "16:00", orb.opening_bar(quiet, D), atr_d=1.0) is None
    flat = [bar("09:30", 10.0, 10.2, 9.9, 10.0, 50_000), bar("09:35", 10.0, 11.0, 9.0, 10.5)]
    assert orb.simulate(flat, D, "16:00", orb.opening_bar(flat, D), atr_d=1.0) is None


def daily(close, vol, rng=1.0, n=20):
    return [DailyBar(f"2026-02-{i + 1:02d}", close, close + rng / 2, close - rng / 2, close, vol, 0) for i in range(n)]


def test_universe_rules():
    assert orb.eligible(daily(20.0, 2e6), ()) == pytest.approx(1.0)
    assert orb.eligible(daily(4.0, 2e6), ()) is None  # price
    assert orb.eligible(daily(20.0, 5e5), ()) is None  # volume
    assert orb.eligible(daily(20.0, 2e6, rng=0.3), ()) is None  # ATR under $0.50


def test_selection_by_opening_relative_volume_and_costs():
    profile = tuple([0.0] * 66 + [10_000.0] * 126)  # 04:00 + 66 slots of 5 min = 09:30; 10k in the first 5 min
    hist = [(f"2026-02-{i + 1:02d}", profile) for i in range(14)]
    bars = {s: [bar("09:30", 10.0, 10.6, 9.9, 10.5, v), bar("09:35", 10.55, 10.7, 10.55, 10.65),
                bar("15:55", 10.9, 11.0, 10.8, 10.95)] for s, v in (("HOT", 50_000), ("COLD", 5_000))}
    quotes = {"HOT": Quote(0, 10.59, 10.61)}
    chosen, rows = orb.day_trades(D, "16:00", ["HOT", "COLD"], bars, {s: daily(20.0, 2e6) for s in bars}, {},
                                  {s: hist for s in bars}, 5, lambda s, t: quotes.get(s), slip=0.0001, fee=0.00005)
    assert chosen == ["HOT"]  # COLD's opening volume is half its usual: not in play
    r = rows[0]
    hs = (10.61 - 10.59) / 10.60 / 2
    assert r["ret"] == pytest.approx((10.95 / 10.6 - 1) - 2 * hs - 0.0002)
    assert r["net"] == pytest.approx(r["ret"] - 0.0001) and r["r"] == pytest.approx((10.95 - 10.6) / 0.1)
