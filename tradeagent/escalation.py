"""Escalation to the slow "brain" (Claude Opus 5.5) for the decisions that matter.

The brain can approve, shrink or veto. It can never add size: the multiplier is clamped to
[0, 1] in code, after parsing, whatever the model returns. Every failure path (no credentials,
timeout, refusal, malformed output, rate limit) returns the fail-safe verdict: veto for a new
entry, hold for an open position (whose hard stop/target/time barriers stay active in code).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Dict, Literal, Optional, Protocol

from pydantic import BaseModel, Field, ValidationError

Kind = Literal["entry", "position"]

SYSTEM_PROMPT = """You are the risk-review step of a crypto trading system. A fast model scores \
every candle; you are called only when the regime is crisis or confidence in an open position \
has dropped. You see the setup's thesis and invalidation, a compact market snapshot, the fast \
model's typed answer, and what the code proposes.

You cannot add size. Your options:
- approve: keep the proposal as is (for an open position: hold it)
- reduce: keep it at a fraction of the proposed size (size_multiplier between 0 and 1)
- veto: do not enter (for an open position: exit it)

Judge whether the thesis still holds given the invalidation condition, whether the fast model's \
answer is coherent with the snapshot, and whether the costs and the regime make the trade \
reasonable. When the evidence is thin or contradictory, prefer reduce or veto. Keep reasoning \
under 120 words and name the specific numbers you relied on."""

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["approve", "reduce", "veto"]},
        "size_multiplier": {"type": "number"},
        "reasoning": {"type": "string"},
    },
    "required": ["action", "size_multiplier", "reasoning"],
    "additionalProperties": False,
}


class Verdict(BaseModel):
    action: Literal["approve", "reduce", "veto"]
    size_multiplier: float = Field(ge=0.0, le=1.0)
    reasoning: str
    source: str = "brain"

    @classmethod
    def from_model_json(cls, text: str) -> "Verdict":
        data = json.loads(text)
        m = float(data.get("size_multiplier", 0.0))
        data["size_multiplier"] = min(max(m, 0.0), 1.0)  # never allow more size than proposed
        v = cls(**data)
        if v.action == "veto":
            v = v.model_copy(update={"size_multiplier": 0.0})
        elif v.action == "approve":
            v = v.model_copy(update={"size_multiplier": 1.0})
        elif v.size_multiplier >= 1.0:
            v = v.model_copy(update={"action": "approve"})
        return v


def fail_safe(kind: Kind, why: str) -> Verdict:
    if kind == "entry":
        return Verdict(action="veto", size_multiplier=0.0, reasoning=f"fail-safe veto: {why}", source="fail_safe")
    return Verdict(action="approve", size_multiplier=1.0, reasoning=f"fail-safe hold: {why}", source="fail_safe")


@dataclass(frozen=True)
class EscalationContext:
    kind: Kind
    setup_name: str
    thesis: str
    invalidation: str
    snapshot_text: str
    decision_json: str
    proposal: str
    reason: str

    def render(self) -> str:
        return (
            f"Escalation: {self.kind} for setup '{self.setup_name}'\n"
            f"Why you are being asked: {self.reason}\n\n"
            f"Thesis: {self.thesis}\nInvalidation: {self.invalidation}\n\n"
            f"Snapshot: {self.snapshot_text}\n\n"
            f"Fast model answer: {self.decision_json}\n\n"
            f"Code proposal: {self.proposal}"
        )


class Brain(Protocol):
    def review(self, ctx: EscalationContext) -> Verdict: ...


@dataclass
class OpusBrain:
    """Claude Opus 5.5 via the Anthropic API, with structured JSON output."""

    model: str = "claude-opus-5-5"
    timeout_s: float = 120.0
    effort: str = "high"
    last_cost_usd: float = 0.0
    _client: object = None

    def _get_client(self):
        if self._client is None:
            import anthropic  # lazy: the offline path does not need the SDK

            self._client = anthropic.Anthropic(timeout=self.timeout_s, max_retries=1)
        return self._client

    def review(self, ctx: EscalationContext) -> Verdict:
        self.last_cost_usd = 0.0
        client = self._get_client()
        resp = client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM_PROMPT,
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": VERDICT_SCHEMA}},
            messages=[{"role": "user", "content": ctx.render()}],
        )
        usage = getattr(resp, "usage", None)
        if usage is not None:
            from .decider import PRICES_PER_MTOK

            pin, pout = PRICES_PER_MTOK.get(self.model, (0.0, 0.0))
            self.last_cost_usd = ((usage.input_tokens or 0) * pin + (usage.output_tokens or 0) * pout) / 1e6
        if resp.stop_reason == "refusal":
            return fail_safe(ctx.kind, "model declined the request")
        if resp.stop_reason == "max_tokens":
            return fail_safe(ctx.kind, "model output was cut off")
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if text is None:
            return fail_safe(ctx.kind, "no text block in response")
        return Verdict.from_model_json(text)


@dataclass
class Escalator:
    """Rate limits, fail-safes and bookkeeping around a Brain."""

    brain: Optional[Brain]
    cooldown_candles: int = 15
    max_per_day: int = 40
    last_call: Dict[str, int] = field(default_factory=dict)  # setup -> candle index
    day: str = ""
    calls_today: int = 0

    def review(self, ctx: EscalationContext, candle_index: int, day: str) -> Verdict:
        if day != self.day:
            self.day, self.calls_today = day, 0
        if self.brain is None:
            return fail_safe(ctx.kind, "escalation disabled")
        last = self.last_call.get(ctx.setup_name)
        if last is not None and candle_index - last < self.cooldown_candles:
            return fail_safe(ctx.kind, "cooldown")
        if self.calls_today >= self.max_per_day:
            return fail_safe(ctx.kind, "daily escalation budget used")
        self.last_call[ctx.setup_name] = candle_index
        self.calls_today += 1
        try:
            return self.brain.review(ctx)
        except (ValidationError, json.JSONDecodeError, ValueError) as e:
            return fail_safe(ctx.kind, f"bad output: {e}")
        except Exception as e:  # network, auth, SDK errors: never let them place or keep risk silently
            return fail_safe(ctx.kind, f"{type(e).__name__}: {e}")
