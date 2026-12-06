"""All thresholds in one place. Loaded from JSON; defaults match docs/SPEC.md."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import List

MAX_KELLY_MULTIPLIER = 0.25  # quarter Kelly: a hard ceiling, not a default


@dataclass(frozen=True)
class GateConfig:
    min_setup_quality: int = 2
    min_direction_prob: float = 0.60  # strictly greater than
    block_toxic_flow: bool = True
    kelly_multiplier: float = 0.25

    def __post_init__(self) -> None:
        if not 0.0 < self.kelly_multiplier <= MAX_KELLY_MULTIPLIER:
            raise ValueError(
                f"kelly_multiplier must be in (0, {MAX_KELLY_MULTIPLIER}], got {self.kelly_multiplier}"
            )
        if not 0.5 <= self.min_direction_prob < 1.0:
            raise ValueError("min_direction_prob must be in [0.5, 1)")
        if not 0 <= self.min_setup_quality <= 3:
            raise ValueError("min_setup_quality must be in [0, 3]")


@dataclass(frozen=True)
class RiskConfig:
    max_drawdown: float = 0.15
    max_position_frac: float = 0.20
    max_gross_frac: float = 0.50
    max_daily_loss: float = 0.03
    near_limit_ratio: float = 0.75  # near_limit once 75% of a limit is used
    kill_switch_file: str = "KILL"
    max_snapshot_age_candles: int = 2

    def __post_init__(self) -> None:
        for name in ("max_drawdown", "max_position_frac", "max_gross_frac", "max_daily_loss"):
            v = getattr(self, name)
            if not 0.0 < v <= 1.0:
                raise ValueError(f"{name} must be in (0, 1], got {v}")
        if self.max_position_frac > self.max_gross_frac:
            raise ValueError("max_position_frac cannot exceed max_gross_frac")


@dataclass(frozen=True)
class CostConfig:
    taker_fee_bps: float = 6.0  # check your exchange tier; this is a placeholder
    slippage_bps: float = 2.0   # on top of half the spread


@dataclass(frozen=True)
class EscalationConfig:
    enabled: bool = True
    model: str = "claude-opus-5-5"
    cooldown_candles: int = 15
    max_per_day: int = 40
    timeout_s: float = 120.0


DECIDER_KINDS = ("heuristic", "claude", "jev")


@dataclass(frozen=True)
class DeciderConfig:
    kind: str = "heuristic"  # the decider that drives trades: "heuristic" (offline), "claude" or "jev"
    shadows: List[str] = field(default_factory=list)  # also scored on every candle, never trade
    claude_model: str = "claude-opus-5-5"
    claude_effort: str = "medium"  # low | medium | high | xhigh | max
    claude_timeout_s: float = 180.0
    jev_url: str = "https://api.typesafe.ai/v1/systemone"  # unverified, see decider.py
    jev_model: str = "jev-latest"
    timeout_s: float = 2.0  # Jev

    def __post_init__(self) -> None:
        for k in [self.kind, *self.shadows]:
            if k not in DECIDER_KINDS:
                raise ValueError(f"unknown decider {k!r}; choose from {DECIDER_KINDS}")
        if self.claude_effort not in ("low", "medium", "high", "xhigh", "max"):
            raise ValueError(f"claude_effort must be low, medium, high, xhigh or max, got {self.claude_effort!r}")


@dataclass(frozen=True)
class AgentConfig:
    granularity_s: int = 60
    gate: GateConfig = field(default_factory=GateConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    costs: CostConfig = field(default_factory=CostConfig)
    escalation: EscalationConfig = field(default_factory=EscalationConfig)
    decider: DeciderConfig = field(default_factory=DeciderConfig)

    @classmethod
    def load(cls, path: str | Path | None) -> "AgentConfig":
        if path is None or not Path(path).exists():
            return cls()
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict) -> "AgentConfig":
        sub = {
            "gate": GateConfig,
            "risk": RiskConfig,
            "costs": CostConfig,
            "escalation": EscalationConfig,
            "decider": DeciderConfig,
        }
        known = {f.name for f in fields(cls)}
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"unknown config keys: {sorted(unknown)}")
        kwargs = {}
        for k, v in raw.items():
            if k in sub:
                sub_known = {f.name for f in fields(sub[k])}
                bad = set(v) - sub_known
                if bad:
                    raise ValueError(f"unknown keys in {k}: {sorted(bad)}")
                kwargs[k] = sub[k](**v)
            else:
                kwargs[k] = v
        return cls(**kwargs)

    def to_dict(self) -> dict:
        return asdict(self)
