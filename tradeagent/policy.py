"""Gate and sizing. Pure functions: same inputs, same outputs, no I/O."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from .config import CostConfig, GateConfig, MAX_KELLY_MULTIPLIER
from .schema import Direction, JevDecision, Regime, RiskState, SetupSpec


# ---------------------------------------------------------------- calibration
@dataclass(frozen=True)
class Calibrator:
    """Monotone piecewise-linear map from raw to calibrated probability. Identity by default.

    Fitted nightly by review.py and only installed after operator approval.
    """

    knots: Tuple[Tuple[float, float], ...] = ((0.0, 0.0), (1.0, 1.0))

    def __post_init__(self):
        xs = [k[0] for k in self.knots]
        ys = [k[1] for k in self.knots]
        if xs[0] != 0.0 or xs[-1] != 1.0 or any(b <= a for a, b in zip(xs, xs[1:])):
            raise ValueError("knot x values must start at 0, end at 1 and strictly increase")
        if any(b < a for a, b in zip(ys, ys[1:])) or ys[0] < 0 or ys[-1] > 1:
            raise ValueError("knot y values must be non-decreasing within [0, 1]")

    def __call__(self, p: float) -> float:
        p = min(max(p, 0.0), 1.0)
        for (x0, y0), (x1, y1) in zip(self.knots, self.knots[1:]):
            if p <= x1:
                return y0 + (y1 - y0) * (p - x0) / (x1 - x0)
        return self.knots[-1][1]

    def direction_probs(self, raw: dict) -> dict:
        """Calibrate P(long) and P(short); neutral takes the remainder."""
        pl, ps = self(raw["long"]), self(raw["short"])
        if pl + ps > 1.0:
            s = pl + ps
            pl, ps = pl / s, ps / s
        return {"long": pl, "short": ps, "neutral": max(0.0, 1.0 - pl - ps)}


# ---------------------------------------------------------------- Kelly
def kelly_fraction(outcomes: Sequence[Tuple[float, float]], tol: float = 1e-10) -> float:
    """Growth-optimal fraction f for outcomes [(probability, return per unit staked)].

    Maximises sum p*log(1 + f*r) over f >= 0 by bisection on its (monotone) derivative.
    Returns 0 when the expected return is not positive.
    """
    probs = [p for p, _ in outcomes]
    if any(p < 0 for p in probs) or abs(sum(probs) - 1.0) > 1e-6:
        raise ValueError("outcome probabilities must be non-negative and sum to 1")
    if sum(p * r for p, r in outcomes) <= 0:
        return 0.0
    worst = min(r for p, r in outcomes if p > 0)
    if worst >= 0:
        raise ValueError("no losing outcome: Kelly is unbounded; check the inputs")
    hi = (1.0 / -worst) * (1 - 1e-9)  # f must keep 1 + f*r > 0 for every outcome
    lo = 0.0

    def deriv(f: float) -> float:
        return sum(p * r / (1.0 + f * r) for p, r in outcomes if p > 0)

    if deriv(hi) > 0:
        return hi
    while hi - lo > tol:
        mid = (lo + hi) / 2
        if deriv(mid) > 0:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def round_trip_cost(costs: CostConfig, spread_bps: Optional[float]) -> float:
    half_spread = (spread_bps or 0.0) / 2
    per_side_bps = costs.taker_fee_bps + costs.slippage_bps + half_spread
    return 2 * per_side_bps / 1e4


def barrier_outcomes(
    p_win: float, p_loss: float, p_timeout: float, barrier: float, cost: float
) -> List[Tuple[float, float]]:
    """Returns per unit of notional for a symmetric bracket of width `barrier` (as a fraction)."""
    return [(p_win, barrier - cost), (p_loss, -barrier - cost), (p_timeout, -cost)]


# ---------------------------------------------------------------- gate
@dataclass(frozen=True)
class GateResult:
    setup: str
    fire: bool
    direction: Direction
    prob: float
    notional_frac: float = 0.0
    barrier: float = 0.0
    full_kelly: float = 0.0
    escalate: bool = False
    escalate_reason: str = ""
    reasons: List[str] = field(default_factory=list)


def evaluate_entry(
    decision: JevDecision,
    setup: SetupSpec,
    det_risk: RiskState,
    sig1: float,
    spread_bps: Optional[float],
    gate: GateConfig,
    costs: CostConfig,
    calibrator: Calibrator = Calibrator(),
    blocked_by: Optional[str] = None,
) -> GateResult:
    """Decide whether to open a position for one setup. Every failed condition is listed.
    `blocked_by` is a reason from outside the model (market closed, event blackout...)."""
    probs = calibrator.direction_probs(decision.direction_probs)
    direction = decision.direction
    p = probs[direction.value]
    reasons: List[str] = [blocked_by] if blocked_by else []

    if decision.setup_quality < gate.min_setup_quality:
        reasons.append(f"setup_quality {decision.setup_quality} < {gate.min_setup_quality}")
    if direction == Direction.NEUTRAL:
        reasons.append("direction neutral")
    elif direction not in setup.allowed_directions:
        reasons.append(f"direction {direction.value} not allowed by setup")
    if not p > gate.min_direction_prob:
        reasons.append(f"calibrated p({direction.value})={p:.3f} <= {gate.min_direction_prob}")
    risk = RiskState.worst(decision.risk_state, det_risk)
    if risk != RiskState.SAFE:
        reasons.append(f"risk_state {risk.value} (model {decision.risk_state.value}, code {det_risk.value})")
    if gate.block_toxic_flow and decision.toxic_flow:
        reasons.append("toxic_flow")
    if not (sig1 > 0 and math.isfinite(sig1)):
        reasons.append("volatility unavailable")

    barrier = setup.barrier_k * sig1 * math.sqrt(setup.horizon_candles) if sig1 > 0 else 0.0
    full_kelly = 0.0
    frac = 0.0
    if not reasons:
        opposite = "short" if direction == Direction.LONG else "long"
        outcomes = barrier_outcomes(
            probs[direction.value], probs[opposite], probs["neutral"], barrier,
            round_trip_cost(costs, spread_bps),
        )
        full_kelly = kelly_fraction(outcomes)
        mult = min(gate.kelly_multiplier, MAX_KELLY_MULTIPLIER)
        frac = mult * full_kelly
        if frac <= 0:
            reasons.append("no edge after costs (Kelly <= 0)")

    fire = not reasons
    escalate = fire and decision.regime == Regime.CRISIS
    return GateResult(
        setup=setup.name,
        fire=fire,
        direction=direction,
        prob=p,
        notional_frac=frac if fire else 0.0,
        barrier=barrier,
        full_kelly=full_kelly,
        escalate=escalate,
        escalate_reason="regime crisis: entry needs brain approval" if escalate else "",
        reasons=reasons,
    )


def position_needs_review(
    decision: JevDecision,
    position_direction: Direction,
    gate: GateConfig,
    calibrator: Calibrator = Calibrator(),
) -> Optional[str]:
    """For an open position: escalate when confidence in its direction drops, or regime is crisis."""
    probs = calibrator.direction_probs(decision.direction_probs)
    p = probs[position_direction.value]
    if p < gate.min_direction_prob:
        return f"open {position_direction.value}: calibrated p={p:.3f} < {gate.min_direction_prob}"
    if decision.regime == Regime.CRISIS:
        return "open position and regime flipped to crisis"
    return None
