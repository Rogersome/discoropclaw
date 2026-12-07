"""Wall-clock timing for long runs: where the time went, and how long is left."""
from __future__ import annotations

import time
from collections import defaultdict
from contextlib import contextmanager
from typing import Callable, Dict, List, Optional


def fmt_duration(seconds: Optional[float]) -> str:
    """3725 -> '1h 02m 05s', 65 -> '1m 05s', 4.2 -> '4.2s'."""
    if seconds is None:
        return "n/a"
    if seconds < 10:
        return f"{seconds:.1f}s"
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m {sec:02d}s"
    if m:
        return f"{m}m {sec:02d}s"
    return f"{sec}s"


class Stopwatch:
    """Total elapsed time plus exclusive time per part: entering a part pauses the one around it,
    so the parts add up to at most the total. One thread only."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self.t0 = clock()
        self.parts: Dict[str, float] = defaultdict(float)
        self._stack: List[str] = []
        self._mark = self.t0

    def elapsed(self) -> float:
        return self._clock() - self.t0

    @contextmanager
    def part(self, name: str):
        now = self._clock()
        if self._stack:
            self.parts[self._stack[-1]] += now - self._mark
        self._stack.append(name)
        self._mark = now
        try:
            yield
        finally:
            now = self._clock()
            self.parts[self._stack.pop()] += now - self._mark
            self._mark = now  # the part around this one resumes from here

    def summary(self) -> dict:
        total = self.elapsed()
        parts = {k: round(v, 3) for k, v in sorted(self.parts.items(), key=lambda kv: -kv[1])}
        return {"total_s": round(total, 3), "parts_s": parts, "other_s": round(max(0.0, total - sum(parts.values())), 3)}

    def describe(self) -> str:
        s = self.summary()
        bits = [f"{k} {fmt_duration(v)}" for k, v in s["parts_s"].items() if v >= 0.05]
        if s["other_s"] >= 0.05:
            bits.append(f"other {fmt_duration(s['other_s'])}")
        return f"{fmt_duration(s['total_s'])}" + (f" ({', '.join(bits)})" if bits else "")


class Eta:
    """Time left from the pace of the most recent steps (a run speeds up and slows down as it moves
    between cached and downloaded days, so recent steps predict better than the average)."""

    def __init__(self, total: int, window: int = 5, clock: Callable[[], float] = time.monotonic):
        self.total, self.window, self._clock = total, window, clock
        self.done = 0
        self._times: List[float] = [clock()]

    def step(self) -> None:
        self.done += 1
        self._times.append(self._clock())

    def left(self) -> Optional[float]:
        if self.done == 0 or self.done >= self.total:
            return None if self.done == 0 else 0.0
        recent = self._times[-(self.window + 1):]
        per = (recent[-1] - recent[0]) / (len(recent) - 1)
        return per * (self.total - self.done)
