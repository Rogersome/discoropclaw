"""Run timing: exclusive parts, time left, and formatting."""
from tradeagent.timing import Eta, Stopwatch, fmt_duration


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_parts_are_exclusive_and_add_up():
    c = Clock()
    sw = Stopwatch(clock=c)
    with sw.part("scans"):
        c.t += 3
        with sw.part("quote downloads"):  # pauses "scans"
            c.t += 2
        c.t += 1
    c.t += 4  # outside every part
    s = sw.summary()
    assert s["parts_s"] == {"scans": 4.0, "quote downloads": 2.0} and s["total_s"] == 10.0 and s["other_s"] == 4.0
    assert sw.describe() == "10s (scans 4.0s, quote downloads 2.0s, other 4.0s)"


def test_time_left_follows_the_recent_pace():
    c = Clock()
    eta = Eta(10, window=2, clock=c)
    assert eta.left() is None
    for dt in (60, 60, 10, 10):  # slow downloaded days, then fast cached ones
        c.t += dt
        eta.step()
    assert eta.left() == 10 * 6  # the last two steps took 10 s each; 6 left


def test_fmt_duration():
    assert fmt_duration(4.21) == "4.2s" and fmt_duration(65) == "1m 05s" and fmt_duration(3725) == "1h 02m 05s"
    assert fmt_duration(None) == "n/a"
