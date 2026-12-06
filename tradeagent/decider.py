"""The fast "reflex" decision call: one request scores every setup on the current snapshot.

Two implementations:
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
from dataclasses import dataclass
from typing import Dict, List, Protocol, Sequence

from pydantic import ValidationError

from .schema import Direction, JevDecision, Regime, RiskState, SetupSpec, compile_questions
from .state_engine import LONG_WIN, Snapshot


class DeciderError(Exception):
    pass


class Decider(Protocol):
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
        if resp.status_code != 200:
            raise DeciderError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            payload = resp.json()
        except ValueError as e:
            raise DeciderError("response is not JSON") from e
        return decisions_from_answers(setups, parse_answers(payload))
