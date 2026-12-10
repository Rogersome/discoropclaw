"""Opening-range breakouts (H4 and H5): entries, stops, the same-bar worst case, selection and costs."""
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
    assert t["exit"] == "stop_same_bar" and t["exit_px"] == pytest.approx(10.5)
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


# H5: 09:30-09:45 range, entries from 09:45, the stop at the range's other side
RANGE15 = [bar("09:30", 10.0, 10.3, 9.9, 10.2, 20_000), bar("09:35", 10.2, 10.6, 10.1, 10.5, 20_000),
           bar("09:40", 10.5, 10.55, 10.3, 10.4, 20_000)]  # up: open 10.0, close 10.4, high 10.6, low 9.9


def test_h5_range_is_the_first_15_minutes_and_entries_wait_for_it():
    first = orb.opening_bar(RANGE15, D, orb.SPEC15)
    assert (first.open, first.high, first.low, first.close, first.volume) == (10.0, 10.6, 9.9, 10.4, 60_000)
    assert orb.opening_bar(RANGE15, D).close == 10.2  # H4 still uses 09:30-09:35
    # 10.6 was reached at 09:35, inside the range: no entry until a bar from 09:45 breaks it
    bars = RANGE15 + [bar("09:45", 10.45, 10.58, 10.4, 10.5), bar("09:50", 10.55, 10.8, 10.5, 10.75),
                      bar("15:55", 11.0, 11.1, 10.9, 11.05)]
    t = orb.simulate(bars, D, "16:00", first, atr_d=1.0, spec=orb.SPEC15)
    assert t["entry_ts"] == ny_ts(D, "09:50") and t["entry_px"] == 10.6 and t["direction"] == "long"
    assert t["stop"] == 9.9 and t["stop_dist"] == pytest.approx(0.7)
    assert t["exit"] == "end_of_day" and t["exit_px"] == 11.05


def test_h5_stop_is_the_range_low_not_a_fraction_of_the_atr():
    # a 0.2 dip after entry stops H4 (0.1 x ATR 1.0) but not H5 (stop at 9.9)
    bars = RANGE15 + [bar("09:45", 10.55, 10.7, 10.5, 10.65), bar("09:50", 10.6, 10.62, 10.4, 10.5),
                      bar("15:55", 10.8, 10.9, 10.7, 10.85)]
    t5 = orb.simulate(bars, D, "16:00", orb.opening_bar(bars, D, orb.SPEC15), atr_d=1.0, spec=orb.SPEC15)
    assert t5["stop"] == 9.9 and t5["exit"] == "end_of_day" and t5["exit_px"] == 10.85
    gap = RANGE15 + [bar("09:45", 10.55, 10.7, 10.5, 10.65), bar("09:50", 9.8, 9.85, 9.7, 9.75)]
    t = orb.simulate(gap, D, "16:00", orb.opening_bar(gap, D, orb.SPEC15), atr_d=1.0, spec=orb.SPEC15)
    assert t["exit"] == "stop" and t["exit_px"] == 9.8  # opened below the range low: filled at the open
    short = [bar("09:30", 10.4, 10.5, 10.0, 10.1, 20_000), bar("09:35", 10.1, 10.2, 9.8, 9.9, 20_000),
             bar("09:40", 9.9, 10.0, 9.85, 9.95, 20_000), bar("09:45", 9.9, 9.95, 9.6, 9.7)]
    t = orb.simulate(short, D, "16:00", orb.opening_bar(short, D, orb.SPEC15), atr_d=1.0, spec=orb.SPEC15)
    assert t["direction"] == "short" and t["entry_px"] == 9.8 and t["stop"] == 10.5


def test_h5_selection_uses_the_15_minute_window_and_labels_its_trades():
    profile = tuple([0.0] * 66 + [10_000.0 * (k + 1) for k in range(126)])  # 10k a slot from 09:30
    hist = [(f"2026-02-{i + 1:02d}", profile) for i in range(14)]  # usual 09:30-09:45 volume: 30k
    bars = {"HOT": RANGE15 + [bar("09:45", 10.55, 10.7, 10.5, 10.65), bar("15:55", 10.9, 11.0, 10.8, 10.95)],
            "COLD": [bar(b, 10.0, 10.6, 9.9, 10.4, 5_000) for b in ("09:30", "09:35", "09:40")]
            + [bar("09:45", 10.55, 10.7, 10.5, 10.65)]}
    chosen, rows = orb.day_trades(D, "16:00", ["HOT", "COLD"], bars, {s: daily(20.0, 2e6) for s in bars}, {},
                                  {s: hist for s in bars}, 5, lambda s, t: None, slip=0.0, fee=0.0, spec=orb.SPEC15)
    assert chosen == ["HOT"]  # 60k against a usual 30k; COLD's 15k is half its usual
    assert rows[0]["setup"] == "orb15" and rows[0]["r"] == pytest.approx((10.95 - 10.6) / 0.7)
