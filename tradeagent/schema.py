"""Typed decision schema: what the fast model must return for each setup, every candle."""
from __future__ import annotations

import json
from enum import Enum
from pathlib import Path
from typing import Dict, List

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Regime(str, Enum):
    TRENDING = "trending"
    MEAN_REVERTING = "mean_reverting"
    HIGH_VOL = "high_vol"
    CRISIS = "crisis"


class Direction(str, Enum):
    LONG = "long"
    SHORT = "short"
    NEUTRAL = "neutral"


class RiskState(str, Enum):
    SAFE = "safe"
    NEAR_LIMIT = "near_limit"
    HALT = "halt"

    @property
    def severity(self) -> int:
        return {"safe": 0, "near_limit": 1, "halt": 2}[self.value]

    @staticmethod
    def worst(*states: "RiskState") -> "RiskState":
        return max(states, key=lambda s: s.severity)


def _check_dist(probs: Dict[str, float], options: List[str]) -> Dict[str, float]:
    if set(probs) != set(options):
        raise ValueError(f"probabilities must cover exactly {options}, got {sorted(probs)}")
    if any(p < 0 or p > 1 for p in probs.values()):
        raise ValueError("probabilities must be in [0, 1]")
    total = sum(probs.values())
    if abs(total - 1.0) > 1e-3:
        raise ValueError(f"probabilities must sum to 1, got {total:.4f}")
    return {k: v / total for k, v in probs.items()}


class JevDecision(BaseModel):
    """One setup's answer. `*_probs` hold a probability for every option."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    setup: str
    regime: Regime
    regime_probs: Dict[str, float]
    direction: Direction
    direction_probs: Dict[str, float]
    toxic_flow: bool
    toxic_flow_prob: float = Field(ge=0.0, le=1.0)
    setup_quality: int = Field(ge=0, le=3)
    risk_state: RiskState
    risk_state_probs: Dict[str, float]

    @field_validator("regime_probs")
    @classmethod
    def _regime(cls, v):
        return _check_dist(v, [r.value for r in Regime])

    @field_validator("direction_probs")
    @classmethod
    def _direction(cls, v):
        return _check_dist(v, [d.value for d in Direction])

    @field_validator("risk_state_probs")
    @classmethod
    def _risk(cls, v):
        return _check_dist(v, [r.value for r in RiskState])

    @model_validator(mode="after")
    def _argmax_consistent(self):
        # The chosen value must be the most likely option; otherwise the answer is incoherent.
        for chosen, probs, name in (
            (self.regime.value, self.regime_probs, "regime"),
            (self.direction.value, self.direction_probs, "direction"),
            (self.risk_state.value, self.risk_state_probs, "risk_state"),
        ):
            if probs[chosen] + 1e-9 < max(probs.values()):
                raise ValueError(f"{name}={chosen} is not the most likely option")
        return self

    def direction_confidence(self) -> float:
        return self.direction_probs[self.direction.value]


class SetupSpec(BaseModel):
    """A finalist from the research layer, compiled for the live agent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=r"^[a-z0-9_]+$")
    symbol: str
    thesis: str
    allowed_directions: List[Direction]
    horizon_candles: int = Field(ge=1, le=1440)
    barrier_k: float = Field(gt=0.0, le=10.0)
    invalidation: str
    enabled: bool = True

    @field_validator("allowed_directions")
    @classmethod
    def _no_neutral(cls, v):
        if not v or Direction.NEUTRAL in v:
            raise ValueError("allowed_directions must be a non-empty subset of {long, short}")
        return v


def load_setups(path: str | Path) -> List[SetupSpec]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    setups = [SetupSpec(**s) for s in raw["setups"]]
    names = [s.name for s in setups]
    if len(names) != len(set(names)):
        raise ValueError("setup names must be unique")
    return setups


def compile_questions(setup: SetupSpec) -> List[dict]:
    """The typed questions for one setup, in a provider-neutral form.

    decider.JevDecider maps these onto the wire format. The direction question carries the
    exact barrier definition so the answer is a probability we can score afterwards.
    """
    return [
        {
            "id": f"{setup.name}.regime",
            "type": "choice",
            "options": [r.value for r in Regime],
            "question": f"Which regime best describes {setup.symbol} right now?",
        },
        {
            "id": f"{setup.name}.direction",
            "type": "choice",
            "options": [d.value for d in Direction],
            "question": (
                f"Over the next {setup.horizon_candles} candles, which is hit first: "
                f"price up by {setup.barrier_k} x sigma_h (long), price down by "
                f"{setup.barrier_k} x sigma_h (short), or neither before the horizon ends (neutral)? "
                f"sigma_h = sig1 x sqrt({setup.horizon_candles}), with sig1 from the state. "
                f"Setup thesis: {setup.thesis}"
            ),
        },
        {
            "id": f"{setup.name}.toxic_flow",
            "type": "boolean",
            "question": "Is recent order flow toxic (informed, one-sided flow likely to run over a passive or late entry)?",
        },
        {
            "id": f"{setup.name}.setup_quality",
            "type": "score",
            "min": 0,
            "max": 3,
            "question": (
                f"How well does the current state match this setup? 0 none, 3 textbook. "
                f"Invalidation: {setup.invalidation}"
            ),
        },
        {
            "id": f"{setup.name}.risk_state",
            "type": "choice",
            "options": [r.value for r in RiskState],
            "question": "Given liquidity, volatility and drawdown in the state, is it safe to add risk?",
        },
    ]
