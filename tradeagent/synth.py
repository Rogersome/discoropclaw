"""Synthetic candles for tests and plumbing demos. Results on these say nothing about real edge."""
from __future__ import annotations

from typing import List

import numpy as np

from .state_engine import Candle


def synthetic_candles(n: int, seed: int = 7, start_ts: int = 1_764_000_000, granularity_s: int = 60,
                      start_px: float = 45_000.0, sigma: float = 0.0015) -> List[Candle]:
    """Regime-switching random walk: calm, trending and crash segments, deterministic per seed."""
    rng = np.random.default_rng(seed)
    out, px, t = [], start_px, start_ts
    regime_len = max(50, n // 8)
    for i in range(n):
        seg = (i // regime_len) % 4
        drift, vol = {0: (0.0, sigma), 1: (0.4 * sigma, sigma), 2: (0.0, sigma),
                      3: (-0.6 * sigma, 3 * sigma)}[seg]
        steps = rng.normal(drift / 4, vol / 2, size=4)  # 4 sub-steps for a high/low path
        path = px * np.exp(np.cumsum(steps))
        op, close = px, float(path[-1])
        high = float(max(op, path.max()))
        low = float(min(op, path.min()))
        vol_units = float(abs(rng.normal(10, 3)) * (3 if seg == 3 else 1))
        out.append(Candle(t, t + granularity_s, op, high, low, close, vol_units))
        px, t = close, t + granularity_s
    return out
