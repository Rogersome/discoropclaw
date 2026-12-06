"""The per-candle decision call: one request scores every setup on the current snapshot.

Three implementations:
- ClaudeDecider: Claude (Opus 5.5 by default) with schema-enforced JSON output.
- HeuristicDecider: offline, deterministic, no network. A plumbing baseline with NO claimed edge.
- JevDecider: TypeSafe Jev over HTTP. The wire format below is UNVERIFIED: the TypeSafe API was
  not reachable from the build environment, so `build_request` and `parse_answers` follow public
  third-party write-ups and must be checked against the official docs before use. Everything
  else in the system only sees validated JevDecision objects, so only these two functions change.

Any failure (timeout, HTTP error, malformed answer) raises DeciderError. The loop treats that as
"no new risk this candle".
"""
from __future__ import annotations

import math
import os
import time
import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Dict, List, Protocol, Sequence

from pydantic import ValidationError

from .schema import Direction, JevDecision, Regime, RiskState, SetupSpec, compile_questions
from .state_engine import LONG_WIN, Snapshot


class DeciderError(Exception):
    pass


class Decider(Protocol):
    """`name` identifies the model in the journal; `last_meta` describes the latest call
    (latency_ms, model, cost_usd, notes = {setup: rationale}), empty when not applicable."""

    name: str
    last_meta: dict

    def decide(self, snapshot: Snapshot, setups: Sequence[SetupSpec]) -> List[JevDecision]: ...


def _softmax(logits: Dict[str, float]) -> Dict[str, float]:
    m = max(logits.values())
    ex = {k: math.exp(v - m) for k, v in logits.items()}
    s = sum(ex.values())
    return {k: v / s for k, v in ex.items()}


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def p_no_barrier_hit(k: float, terms: int = 50) -> float:
    """Driftless Brownian motion: P(neither +-k*sigma*sqrt(T) barrier is hit by T)."""
    if k <= 0:
        return 0.0
    s = 0.0
    for n in range(terms):
        m = 2 * n + 1
        s += (-1) ** n / m * math.exp(-(m * m) * math.pi ** 2 / (8 * k * k))
    return min(1.0, max(0.0, 4 / math.pi * s))


@dataclass
class HeuristicDecider:
    """Deterministic baseline. Use it to exercise the system, not to make money."""

    name: str = "heuristic"
    last_meta: dict = field(default_factory=dict)

    def decide(self, snapshot: Snapshot, setups: Sequence[SetupSpec]) -> List[JevDecision]:
        s = snapshot
        sig_long = s.sig1 / s.vol_ratio if s.vol_ratio and s.vol_ratio > 0 else s.sig1
        z_dd = -s.dd_from_high / (sig_long * math.sqrt(LONG_WIN)) if sig_long > 0 else 0.0
        mom = s.mom60_z if s.mom60_z is not None else s.mom10_z
        vr = s.vol_ratio if math.isfinite(s.vol_ratio) else 1.0
        regime_p = _softmax({
            "trending": 2.0 * s.eff20 + 0.4 * min(abs(mom), 4.0),
            "mean_reverting": 2.0 * (1.0 - s.eff20),
            "high_vol": 2.5 * (vr - 1.0),
            "crisis": 2.5 * (vr - 1.6) + 1.5 * (z_dd - 2.0),
        })
        regime = max(regime_p, key=regime_p.get)

        tilt = regime_p["trending"] * math.tanh(0.5 * s.mom10_z) - regime_p["mean_reverting"] * math.tanh(
            2.0 * (s.range_pos20 - 0.5)
        )
        tilt = max(-0.95, min(0.95, tilt))

        flow = s.flow or 0.0
        toxic_p = _sigmoid(4.0 * (abs(flow) - 0.6) + 0.8 * max(s.vol_z, 0.0) - 1.5)

        if vr > 3.0 or s.dd_equity < -0.12:
            risk_p = {"safe": 0.05, "near_limit": 0.15, "halt": 0.80}
        elif vr > 2.0 or s.dd_equity < -0.08:
            risk_p = {"safe": 0.20, "near_limit": 0.65, "halt": 0.15}
        else:
            risk_p = {"safe": 0.85, "near_limit": 0.12, "halt": 0.03}
        risk = max(risk_p, key=risk_p.get)

        out = []
        for st in setups:
            p_neutral = p_no_barrier_hit(st.barrier_k)
            p_long = (1 - p_neutral) * (0.5 + 0.5 * tilt)
            p_short = (1 - p_neutral) * (0.5 - 0.5 * tilt)
            dir_p = {"long": p_long, "short": p_short, "neutral": p_neutral}
            direction = max(dir_p, key=dir_p.get)
            quality = (
                int(abs(tilt) > 0.3)
                + int(s.eff20 > 0.3 or regime == "mean_reverting")
                + int(s.spread_bps is None or s.spread_bps < 5.0)
            )
            out.append(JevDecision(
                setup=st.name,
                regime=Regime(regime), regime_probs=regime_p,
                direction=Direction(direction), direction_probs=dir_p,
                toxic_flow=toxic_p > 0.5, toxic_flow_prob=toxic_p,
                setup_quality=quality,
                risk_state=RiskState(risk), risk_state_probs=risk_p,
            ))
        return out


# ------------------------------------------------------------------ Jev (UNVERIFIED wire format)
def build_request(snapshot: Snapshot, setups: Sequence[SetupSpec], model: str) -> dict:
    questions = [q for st in setups for q in compile_questions(st)]
    return {"model": model, "state": snapshot.render(), "questions": questions}


def parse_answers(payload: dict) -> Dict[str, dict]:
    """Expected shape (unverified): {"answers": [{"id", "value", "probabilities"?}]}."""
    answers = payload.get("answers")
    if not isinstance(answers, list):
        raise DeciderError("response has no 'answers' list")
    out = {}
    for a in answers:
        if not isinstance(a, dict) or "id" not in a or "value" not in a:
            raise DeciderError(f"malformed answer: {a!r}")
        out[a["id"]] = a
    return out


def decisions_from_answers(setups: Sequence[SetupSpec], answers: Dict[str, dict]) -> List[JevDecision]:
    out = []
    try:
        for st in setups:
            def get(field: str) -> dict:
                key = f"{st.name}.{field}"
                if key not in answers:
                    raise DeciderError(f"missing answer {key}")
                return answers[key]

            reg, dirn, tox, qual, rsk = (get(f) for f in
                                         ("regime", "direction", "toxic_flow", "setup_quality", "risk_state"))
            tox_p = tox.get("probability", 1.0 if tox["value"] else 0.0)
            out.append(JevDecision(
                setup=st.name,
                regime=reg["value"], regime_probs=reg["probabilities"],
                direction=dirn["value"], direction_probs=dirn["probabilities"],
                toxic_flow=bool(tox["value"]), toxic_flow_prob=float(tox_p),
                setup_quality=int(qual["value"]),
                risk_state=rsk["value"], risk_state_probs=rsk["probabilities"],
            ))
    except (KeyError, TypeError, ValueError, ValidationError) as e:
        raise DeciderError(f"answer failed schema validation: {e}") from e
    return out


@dataclass
class JevDecider:
    url: str
    model: str = "jev-latest"
    timeout_s: float = 2.0
    api_key_env: str = "TYPESAFE_API_KEY"
    last_latency_ms: float = float("nan")
    name: str = "jev"
    last_meta: dict = field(default_factory=dict)

    def decide(self, snapshot: Snapshot, setups: Sequence[SetupSpec]) -> List[JevDecision]:
        import requests  # imported lazily so the offline path has no network dependency

        key = os.environ.get(self.api_key_env)
        if not key:
            raise DeciderError(f"{self.api_key_env} is not set")
        body = build_request(snapshot, setups, self.model)
        t0 = time.perf_counter()
        try:
            resp = requests.post(
                self.url, json=body, timeout=self.timeout_s,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
        except requests.RequestException as e:
            raise DeciderError(f"request failed: {e}") from e
        finally:
            self.last_latency_ms = (time.perf_counter() - t0) * 1000
            self.last_meta = {"latency_ms": self.last_latency_ms, "model": self.model}
        if resp.status_code != 200:
            raise DeciderError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            payload = resp.json()
        except ValueError as e:
            raise DeciderError("response is not JSON") from e
        return decisions_from_answers(setups, parse_answers(payload))


# ------------------------------------------------------------------ Claude
PRICES_PER_MTOK = {  # USD (input, output); output includes thinking tokens
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}

CLAUDE_SYSTEM = """You score trading setups for a paper-trading system (crypto or US stocks), once per \
closed candle. \
You only estimate probabilities. Code decides whether to trade, sizes positions, and enforces hard \
risk limits you cannot change, so give your honest estimate, not a recommendation.

For each setup, return:
- regime_probs: how likely the market is in each regime right now. trending = persistent \
directional moves; mean_reverting = moves tend to reverse inside a range; high_vol = volatility well \
above normal without a disorderly market; crisis = disorderly, liquidation-driven, gapping.
- direction_probs: over the setup's horizon, which is hit FIRST: the upper barrier (long), the \
lower barrier (short), or neither before the horizon ends (neutral). The user message gives the \
barrier prices and the random-walk reference probabilities for this exact bracket.
- toxic_flow_prob: probability that recent order flow is informed and one-sided enough to run over \
a late entry.
- setup_quality: 0 = the state does not match the setup at all, 1 = weak, 2 = clear, 3 = textbook. \
Judge it against the thesis and make sure no invalidation condition is visible in the state.
- risk_state_probs: safe = normal conditions for adding risk; near_limit = thin liquidity, \
extreme volatility, or equity drawdown that argues for caution; halt = adding risk now is \
clearly imprudent.
- rationale: at most 40 words, citing the specific numbers you relied on.

Calibration matters more than anything else. Your direction probabilities are scored against what \
actually happens and used for position sizing. Short-horizon price direction is close to a \
random walk, so start from the reference probabilities and move away from them only for a concrete \
reason you can see in the state. Most of the time the honest answer is close to the reference. \
Each group of probabilities must sum to 1.

Market state keys: t decision time (unix seconds); px last close; sig1 per-candle stdev of log \
returns over the last 30 candles; volr sig1 divided by its 240-candle value (above 1 = volatility \
rising); r1z last candle's return in sig1 units; m10z and m60z 10- and 60-candle log returns in \
volatility-scaled units (z-scores); eff20 trend efficiency over 20 candles (0 = choppy, 1 = straight \
line); rng20 position of the close in the 20-candle range (0 = low, 1 = high); ddhi close versus the \
highest high of the last 240 candles; volz last candle volume z-score; spr_bps bid-ask spread in basis \
points; imb order book imbalance in the top 10 levels (+1 all bids, -1 all asks); dep10 quote-currency \
depth within 10 bps of mid; flow taker buy minus sell volume over 5 candles divided by the total; ntr \
trade count in that window; pos position notional as a fraction of equity (+ long, - short); upnl \
unrealized P&L / equity; ddeq equity drawdown from peak; day P&L since the UTC day began; \
session (US stocks) whether the regular session is open; min_to_close minutes until the regular close. \
For US stocks, flow is estimated from price upticks and downticks (trade prints carry no side), and the \
book is the top of the IEX quote only. "na" means not available."""


def _probs_schema(options: Sequence[str]) -> dict:
    return {"type": "object", "properties": {o: {"type": "number"} for o in options},
            "required": list(options), "additionalProperties": False}


def claude_output_schema(setups: Sequence[SetupSpec]) -> dict:
    item = {
        "type": "object",
        "properties": {
            "setup": {"type": "string", "enum": [s.name for s in setups]},
            "regime_probs": _probs_schema([r.value for r in Regime]),
            "direction_probs": _probs_schema([d.value for d in Direction]),
            "toxic_flow_prob": {"type": "number"},
            "setup_quality": {"type": "integer", "enum": [0, 1, 2, 3]},
            "risk_state_probs": _probs_schema([r.value for r in RiskState]),
            "rationale": {"type": "string"},
        },
        "required": ["setup", "regime_probs", "direction_probs", "toxic_flow_prob", "setup_quality",
                     "risk_state_probs", "rationale"],
        "additionalProperties": False,
    }
    return {"type": "object", "properties": {"setups": {"type": "array", "items": item}},
            "required": ["setups"], "additionalProperties": False}


def claude_user_message(snapshot: Snapshot, setups: Sequence[SetupSpec], granularity_s: int,
                        market: str = "crypto") -> str:
    when = dt.datetime.fromtimestamp(snapshot.t, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    venue = ("US stock, regular session 09:30-16:00 New York only; candles do not run overnight, so a "
             "horizon can span the overnight gap") if market == "us_equity" else "crypto, trades 24/7"
    lines = [f"Decision time: {when}. Candle size: {granularity_s // 60} min. Symbol: {snapshot.symbol} ({venue}).",
             "", f"Market state: {snapshot.render()}", "", "Score each setup below, one entry per setup.", ""]
    for i, st in enumerate(setups, 1):
        b = st.barrier_k * snapshot.sig1 * math.sqrt(st.horizon_candles)
        up, dn = snapshot.price * math.exp(b), snapshot.price * math.exp(-b)
        p_n = p_no_barrier_hit(st.barrier_k)
        hours = st.horizon_candles * granularity_s / 3600
        span = f"{hours:g} trading hours" if market == "us_equity" else f"{hours:g} h"
        lines += [
            f"{i}. {st.name} (trades {', '.join(d.value for d in st.allowed_directions)} only)",
            f"   Horizon {st.horizon_candles} candles ({span}). Barriers at +/-{b:.2%}: "
            f"upper {up:,.2f}, lower {dn:,.2f}.",
            f"   Random-walk reference: neither {p_n:.0%}, long first {(1 - p_n) / 2:.0%}, "
            f"short first {(1 - p_n) / 2:.0%}.",
            f"   Thesis: {st.thesis}",
            f"   Invalidation: {st.invalidation}",
            "",
        ]
    return "\n".join(lines)


def _normalise(probs: Dict[str, float], what: str) -> Dict[str, float]:
    if any((not isinstance(v, (int, float))) or v < 0 for v in probs.values()):
        raise DeciderError(f"{what}: negative or non-numeric probability")
    total = sum(probs.values())
    if not 0.9 <= total <= 1.1:
        raise DeciderError(f"{what}: probabilities sum to {total:.3f}")
    return {k: v / total for k, v in probs.items()}


def decisions_from_claude(payload: dict, setups: Sequence[SetupSpec]) -> tuple:
    """Build validated decisions from Claude's JSON. The chosen value of each field is the most
    likely option, derived here, so the answer cannot contradict its own probabilities."""
    rows = {r.get("setup"): r for r in payload.get("setups", []) if isinstance(r, dict)}
    out, notes = [], {}
    try:
        for st in setups:
            r = rows.get(st.name)
            if r is None:
                raise DeciderError(f"no answer for setup {st.name}")
            reg = _normalise(r["regime_probs"], f"{st.name}.regime")
            dirn = _normalise(r["direction_probs"], f"{st.name}.direction")
            risk = _normalise(r["risk_state_probs"], f"{st.name}.risk_state")
            tox = float(r["toxic_flow_prob"])
            if not 0.0 <= tox <= 1.0:
                raise DeciderError(f"{st.name}.toxic_flow_prob out of range: {tox}")
            out.append(JevDecision(
                setup=st.name,
                regime=max(reg, key=reg.get), regime_probs=reg,
                direction=max(dirn, key=dirn.get), direction_probs=dirn,
                toxic_flow=tox > 0.5, toxic_flow_prob=tox,
                setup_quality=int(r["setup_quality"]),
                risk_state=max(risk, key=risk.get), risk_state_probs=risk,
            ))
            notes[st.name] = str(r.get("rationale", ""))[:600]
    except DeciderError:
        raise
    except (KeyError, TypeError, ValueError, ValidationError) as e:
        raise DeciderError(f"answer failed schema validation: {e}") from e
    return out, notes


@dataclass
class ClaudeDecider:
    """Claude scores every setup in one call. Credentials: `ant auth login` or ANTHROPIC_API_KEY."""

    model: str = "claude-opus-5-5"
    effort: str = "medium"
    timeout_s: float = 180.0
    granularity_s: int = 900
    market: str = "crypto"
    name: str = "claude"
    last_meta: dict = field(default_factory=dict)
    _client: object = None

    def _get_client(self):
        if self._client is None:
            try:
                import anthropic
            except ImportError as e:
                raise DeciderError("the 'anthropic' package is not installed (pip install -r requirements.txt)") from e
            self._client = anthropic.Anthropic(timeout=self.timeout_s, max_retries=1)
        return self._client

    def decide(self, snapshot: Snapshot, setups: Sequence[SetupSpec]) -> List[JevDecision]:
        self.last_meta = {}
        client = self._get_client()
        t0 = time.perf_counter()
        try:
            resp = client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=CLAUDE_SYSTEM,
                output_config={"effort": self.effort,
                               "format": {"type": "json_schema", "schema": claude_output_schema(setups)}},
                messages=[{"role": "user", "content": claude_user_message(snapshot, setups, self.granularity_s,
                                                                          self.market)}],
            )
        except Exception as e:  # auth, network, rate limit, server: no decision this candle
            raise DeciderError(f"Claude call failed: {type(e).__name__}: {e}") from e
        latency = (time.perf_counter() - t0) * 1000
        usage = getattr(resp, "usage", None)
        tin = getattr(usage, "input_tokens", 0) or 0
        tout = getattr(usage, "output_tokens", 0) or 0
        served = getattr(resp, "model", self.model) or self.model
        pin, pout = PRICES_PER_MTOK.get(self.model, (0.0, 0.0))
        self.last_meta = {"latency_ms": latency, "model": served, "input_tokens": tin, "output_tokens": tout,
                          "cost_usd": (tin * pin + tout * pout) / 1e6}
        if resp.stop_reason == "refusal":
            raise DeciderError("Claude declined the request")
        if resp.stop_reason == "max_tokens":
            raise DeciderError("Claude's answer was cut off (max_tokens)")
        text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), None)
        if text is None:
            raise DeciderError("no text in Claude's response")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as e:
            raise DeciderError(f"Claude's answer is not JSON: {e}") from e
        decisions, notes = decisions_from_claude(payload, setups)
        self.last_meta["notes"] = notes
        return decisions
