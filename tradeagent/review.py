"""Nightly review: label every past decision, score calibration, look at fills and misses,
and write a proposal. Nothing here changes the running config; the operator approves proposals.
"""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .journal import Journal

CLASSES = ("long", "short", "neutral")


# ------------------------------------------------------------------ labelling
def label_decision(t: int, price: float, sig1: float, horizon: int, barrier_k: float,
                   candles: Sequence[dict]) -> Optional[str]:
    """Triple-barrier outcome for a decision made at the close of the candle ending at t.

    Returns long / short / neutral, "ambiguous" if both barriers fall inside one candle, or None
    if there are not yet `horizon` candles after t.
    """
    if not (sig1 > 0 and price > 0):
        return None
    b = barrier_k * sig1 * math.sqrt(horizon)
    up, dn = price * math.exp(b), price * math.exp(-b)
    future = sorted((c for c in candles if c["ts_open"] >= t), key=lambda c: c["ts_open"])[:horizon]
    if len(future) < horizon:
        return None
    for c in future:
        hit_up, hit_dn = c["high"] >= up, c["low"] <= dn
        if hit_up and hit_dn:
            return "ambiguous"
        if hit_up:
            return "long"
        if hit_dn:
            return "short"
    return "neutral"


_REASON_PREFIXES = (
    ("setup_quality", "setup_quality"), ("direction neutral", "neutral"),
    ("direction", "direction_not_allowed"), ("calibrated", "low_confidence"),
    ("risk_state", "risk_state"), ("toxic_flow", "toxic_flow"),
    ("volatility", "no_volatility"), ("no edge", "no_edge_after_costs"),
)


def _reason_key(reason: str) -> str:
    for prefix, key in _REASON_PREFIXES:
        if reason.startswith(prefix):
            return key
    return "other"


def infer_granularity(candles: Sequence[dict]) -> int:
    opens = sorted({c["ts_open"] for c in candles})
    diffs = Counter(b - a for a, b in zip(opens, opens[1:]))
    return diffs.most_common(1)[0][0] if diffs else 60


def anchor_ts(rec: dict, granularity_s: int) -> int:
    """The close of the candle a decision was made on. Live decisions are stamped a few seconds
    after that close, and the next candle opens exactly at it, so labelling must start there."""
    if rec.get("candle_close") is not None:
        return int(rec["candle_close"])
    t = int(rec["t"])
    return t - t % granularity_s


def brier(probs: Dict[str, float], outcome: str) -> float:
    return sum((probs[k] - (1.0 if k == outcome else 0.0)) ** 2 for k in CLASSES)


# ------------------------------------------------------------------ calibration
def calibration_table(pairs: Sequence[Tuple[float, int]], bins: int = 10) -> List[dict]:
    """pairs: (predicted probability, 1 if it happened else 0)."""
    buckets: Dict[int, List[Tuple[float, int]]] = defaultdict(list)
    for p, y in pairs:
        buckets[min(int(p * bins), bins - 1)].append((p, y))
    rows = []
    for i in range(bins):
        b = buckets.get(i, [])
        if b:
            rows.append({"bin": f"{i / bins:.1f}-{(i + 1) / bins:.1f}", "n": len(b),
                         "mean_pred": sum(p for p, _ in b) / len(b),
                         "observed": sum(y for _, y in b) / len(b)})
    return rows


def fit_calibrator(table: Sequence[dict], min_count: int = 30) -> Optional[List[List[float]]]:
    """Monotone (pool-adjacent-violators) piecewise-linear map through the well-populated bins."""
    pts = [[r["mean_pred"], r["observed"], r["n"]] for r in table if r["n"] >= min_count]
    if len(pts) < 2:
        return None
    blocks = [[x, y, n] for x, y, n in pts]
    i = 0
    while i < len(blocks) - 1:
        if blocks[i][1] > blocks[i + 1][1]:
            a, b = blocks[i], blocks[i + 1]
            n = a[2] + b[2]
            blocks[i] = [(a[0] * a[2] + b[0] * b[2]) / n, (a[1] * a[2] + b[1] * b[2]) / n, n]
            del blocks[i + 1]
            i = max(i - 1, 0)
        else:
            i += 1
    knots = [[0.0, 0.0]]
    for x, y, _ in blocks:
        if 0.0 < x < 1.0 and x > knots[-1][0]:
            knots.append([round(x, 6), round(max(y, knots[-1][1]), 6)])
    knots.append([1.0, max(1.0, knots[-1][1])])
    return knots if len(knots) >= 3 else None


# ------------------------------------------------------------------ the review
@dataclass
class ReviewResult:
    metrics: dict
    proposal: dict

    def to_markdown(self) -> str:
        m = self.metrics
        lines = [f"# Nightly review ({m['period']})", ""]
        lines.append(f"Decisions: {m['decisions']} total, {m['resolved']} resolved, "
                     f"{m['ambiguous']} ambiguous, {m['unresolved']} not yet resolvable.")
        if m["resolved"]:
            lines += ["", "## Direction forecasts (triple-barrier)", "",
                      "| Setup | n | Brier | Climatology Brier | Skill | Outcome mix (L/S/N) |",
                      "|---|---|---|---|---|---|"]
            for name, s in sorted(m["per_setup"].items()):
                mix = "/".join(f"{s['base_rates'][k]:.2f}" for k in CLASSES)
                lines.append(f"| {name} | {s['n']} | {s['brier']:.4f} | {s['brier_climatology']:.4f} | "
                             f"{s['skill']:+.3f} | {mix} |")
            lines += ["", "Skill above 0 means better than always forecasting the observed base rates.",
                      "", "## Calibration (P(long) and P(short) pooled)", "",
                      "| Bin | n | Mean forecast | Observed |", "|---|---|---|---|"]
            for r in m["calibration"]:
                lines.append(f"| {r['bin']} | {r['n']} | {r['mean_pred']:.3f} | {r['observed']:.3f} |")
        mc = m.get("model_comparison") or {}
        if mc.get("per_setup"):
            models = mc["models"]
            lines += ["", "## Model comparison (same candles, raw probabilities)", "",
                      "| Setup | n | Climatology | " + " | ".join(f"{x} Brier (skill)" for x in models) + " |",
                      "|---|---|---|" + "---|" * len(models)]
            for name, r in sorted(mc["per_setup"].items()):
                cells = [f"{r['models'][x]['brier']:.4f} ({r['models'][x]['skill']:+.3f})" for x in models]
                lines.append(f"| {name} | {r['n']} | {r['climatology']:.4f} | " + " | ".join(cells) + " |")
            lines += ["", "Lower Brier is better; skill above 0 beats always forecasting the base rates. "
                      "Differences on fewer than a few hundred decisions are mostly noise."]
        lines += what_if_markdown(m.get("what_if") or {}, m.get("what_if_settings") or {})
        f = m["fills"]
        lines += ["", f"Model spend recorded in this journal: ${m.get('model_cost_usd', 0):.2f} (estimate).",
                  "", "## Fills and trades", "",
                  f"Fills: {f['count']}, fees paid: {f['fees']:.2f}, "
                  f"mean slippage vs mid: {f['mean_slippage_bps']:.2f} bps.",
                  f"Closed trades: {m['trades']['count']}, win rate: {m['trades']['win_rate']}, "
                  f"mean return: {m['trades']['mean_ret']}, mean forecast p at entry: "
                  f"{m['trades']['mean_entry_p']}."]
        lines += ["", "## Misses", ""]
        for reason, s in sorted(m["blocked"].items(), key=lambda kv: -kv[1]["n"]):
            lines.append(f"- Blocked by `{reason}`: {s['n']} times; the model's direction was right "
                         f"{s['would_have_won']} times ({s['hit_rate']}).")
        lines += ["", "## Proposal (needs operator approval)", "", "```json",
                  json.dumps(self.proposal, indent=2), "```"]
        return "\n".join(lines)


# ------------------------------------------------------------------ what-if
WHATIF_THRESHOLDS = (0.0, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70)


def simulate_trade(direction: str, t: int, price: float, sig1: float, horizon: int, barrier_k: float,
                   future: Sequence[dict]) -> Optional[Tuple[int, float]]:
    """Play out a bracket trade opened at `price` when the candle ending at t closed, with the
    agent's own rules: stop checked first inside a candle, gap-through stops fill at the open,
    time exit at the close of the last candle. Returns (exit_ts, gross return) or None if the
    horizon has not finished yet."""
    if not (sig1 > 0 and price > 0) or len(future) < horizon:
        return None
    b = barrier_k * sig1 * math.sqrt(horizon)
    up, dn = price * math.exp(b), price * math.exp(-b)
    sign = 1 if direction == "long" else -1
    tp, sl = (up, dn) if sign > 0 else (dn, up)
    for c in future[:horizon]:
        if sign > 0:
            if c["low"] <= sl:
                return c["ts_open"], min(c["open"], sl) / price - 1
            if c["high"] >= tp:
                return c["ts_open"], tp / price - 1
        else:
            if c["high"] >= sl:
                return c["ts_open"], -(max(c["open"], sl) / price - 1)
            if c["low"] <= tp:
                return c["ts_open"], -(tp / price - 1)
    last = future[horizon - 1]
    return last["ts_open"], sign * (last["close"] / price - 1)


def what_if(records: Sequence[dict], candles: Sequence[dict], allowed: Dict[str, Sequence[str]],
            round_trip_cost: float, min_quality: int = 2,
            thresholds: Sequence[float] = WHATIF_THRESHOLDS) -> Dict[str, List[dict]]:
    """For each setup and confidence threshold: the trades a gate with that threshold would have
    taken, one at a time (no new trade until the previous one closed, as the agent does), with
    fees and slippage charged. Probabilities are each model's raw ones."""
    import bisect

    cs = sorted(candles, key=lambda c: c["ts_open"])
    opens = [c["ts_open"] for c in cs]
    by_setup: Dict[str, List[dict]] = defaultdict(list)
    for r in records:
        by_setup[r["setup"]].append(r)
    out: Dict[str, List[dict]] = {}
    for setup, recs in sorted(by_setup.items()):
        recs = sorted(recs, key=lambda r: r["t"])
        dirs = [d for d in allowed.get(setup, ("long", "short")) if d in ("long", "short")]
        rows = []
        for thr in thresholds:
            res = {}
            for variant, need_quality in (("any", False), ("quality", True)):
                rets, busy_until = [], -1
                for r in recs:
                    t0 = r.get("t0", r["t"])
                    if t0 <= busy_until:
                        continue
                    probs = r["raw_direction_probs"]
                    d = max(dirs, key=lambda x: probs[x])
                    if thr > 0 and not probs[d] > thr:
                        continue
                    if need_quality and r["decision"]["setup_quality"] < min_quality:
                        continue
                    future = cs[bisect.bisect_left(opens, t0):]
                    sim = simulate_trade(d, t0, r["price"], r["sig1"], r["horizon"], r["barrier_k"], future)
                    if sim is None:
                        break  # later decisions cannot be resolved either
                    exit_ts, gross = sim
                    cost = round_trip_cost + (r.get("spread_bps") or 0.0) / 1e4
                    rets.append(gross - cost)
                    busy_until = exit_ts
                n = len(rets)
                mean = sum(rets) / n if n else 0.0
                sd = (sum((x - mean) ** 2 for x in rets) / (n - 1)) ** 0.5 if n > 1 else 0.0
                res[variant] = {"trades": n, "wins": sum(x > 0 for x in rets), "mean": mean,
                                "se": sd / n ** 0.5 if n > 1 else 0.0, "total": sum(rets)}
            rows.append({"threshold": thr, **res})
        bs = sorted(r["barrier_k"] * r["sig1"] * math.sqrt(r["horizon"]) for r in recs if r["sig1"] > 0)
        med = bs[len(bs) // 2] if bs else 0.0
        out[setup] = {"rows": rows, "median_bracket": med,
                      "target_net": math.exp(med) - 1 - round_trip_cost,
                      "stop_net": math.exp(-med) - 1 - round_trip_cost}
    return out


def _what_if_all(decisions, shadows, candles, allowed, cost, min_quality) -> Dict[str, dict]:
    by_model: Dict[str, List[dict]] = defaultdict(list)
    for d in decisions:
        by_model[d.get("decider", "heuristic")].append(d)
    for d in shadows:
        by_model[d["decider"]].append(d)
    return {m: what_if(recs, candles, allowed, cost, min_quality) for m, recs in sorted(by_model.items())}


def what_if_markdown(wi: Dict[str, dict], settings: dict) -> List[str]:
    if not wi:
        return []
    cur = settings.get("current_threshold", 0.6)
    lines = ["", "## What-if: other confidence thresholds", "",
             f"Every forecast replayed as the trade a gate with that threshold would have opened, one "
             f"trade at a time per setup, using the real later prices, with "
             f"{settings.get('round_trip_cost', 0):.2%} round-trip fees and slippage (plus the spread, "
             f"where recorded). \"Always\" trades every chance in the setup's best direction: it "
             f"shows what fees cost with no skill at all. \"+ quality\" also requires setup quality "
             f">= {settings.get('min_quality', 2)}.", ""]
    for model, per_setup in wi.items():
        for setup, info in per_setup.items():
            rows = info["rows"]
            lines += [f"**{model} · {setup}**: typical bracket ±{info['median_bracket']:.2%}, so a trade "
                      f"that hits its target nets {info['target_net']:+.2%} and one that hits its stop nets "
                      f"{info['stop_net']:+.2%} after costs." + (" Even winners lose money at this size."
                                                                 if info["target_net"] <= 0 else ""), "",
                      "| Min confidence | Trades | Profitable after costs | Avg net per trade (± se) | Total | "
                      "+ quality: trades | avg net | total |",
                      "|---|---|---|---|---|---|---|---|"]
            for r in rows:
                a, q = r["any"], r["quality"]
                label = "always" if r["threshold"] == 0 else f"> {r['threshold']:.0%}"
                if abs(r["threshold"] - cur) < 1e-9:
                    label += " (current)"
                win = f"{a['wins'] / a['trades']:.0%}" if a["trades"] else "-"
                avg = f"{a['mean']:+.2%} (± {a['se']:.2%})" if a["trades"] else "-"
                lines.append(f"| {label} | {a['trades']} | {win} | {avg} | {a['total']:+.2%} | {q['trades']} | "
                             + (f"{q['mean']:+.2%}" if q["trades"] else "-") + f" | {q['total']:+.2%} |")
            lines.append("")
    lines += ["Read this with care: with fewer than about 50 trades in a row, the differences are mostly "
              "noise, and picking the best-looking threshold from this table overfits. Look for a "
              "pattern that holds across days and across both setups.", ""]
    return lines


def compare_models(decisions: Sequence[dict], shadows: Sequence[dict], candles: Sequence[dict]) -> dict:
    """Brier score of every model's raw direction probabilities, per setup, on the candles that
    ALL models scored and that have resolved. Raw (not calibrated) so the comparison is fair."""
    by_key: Dict[Tuple[int, str], Dict[str, dict]] = defaultdict(dict)
    for d in decisions:
        by_key[(d["t"], d["setup"])][d.get("decider", "unknown")] = d
    for d in shadows:
        by_key[(d["t"], d["setup"])][d["decider"]] = d
    models = sorted({m for v in by_key.values() for m in v})
    if len(models) < 2:
        return {"models": models, "per_setup": {}}
    per_setup: Dict[str, dict] = {}
    for (t, setup), recs in sorted(by_key.items()):
        if set(recs) != set(models):
            continue  # not every model scored this candle
        any_rec = next(iter(recs.values()))
        y = label_decision(any_rec.get("t0", t), any_rec["price"], any_rec["sig1"], any_rec["horizon"], any_rec["barrier_k"], candles)
        if y in (None, "ambiguous"):
            continue
        row = per_setup.setdefault(setup, {"n": 0, "outcomes": [], "bs": defaultdict(float)})
        row["n"] += 1
        row["outcomes"].append(y)
        for m, r in recs.items():
            row["bs"][m] += brier(r["raw_direction_probs"], y)
    out = {}
    for setup, row in per_setup.items():
        n = row["n"]
        counts = Counter(row["outcomes"])
        base = {k: counts.get(k, 0) / n for k in CLASSES}
        clim = sum(brier(base, y) for y in row["outcomes"]) / n
        out[setup] = {"n": n, "climatology": clim,
                      "models": {m: {"brier": row["bs"][m] / n,
                                     "skill": 1 - (row["bs"][m] / n) / clim if clim > 0 else 0.0}
                                 for m in models}}
    return {"models": models, "per_setup": out}


def run_review(journal: Journal, min_resolved_for_calibration: int = 200,
               allowed: Optional[Dict[str, Sequence[str]]] = None, round_trip_cost: float = 0.0016,
               current_threshold: float = 0.60, min_quality: int = 2) -> ReviewResult:
    """`allowed` maps setup -> allowed directions (from setups.json); `round_trip_cost` is
    2 x (taker fee + slippage) as a fraction, from the agent config."""
    decisions = list(journal.read("decisions"))
    # De-duplicate: a restarted agent re-journals the candles it was handed.
    candles = list({c["ts_open"]: c for c in journal.read("candles")}.values())
    fills = list(journal.read("fills"))
    trades = list(journal.read("trades"))
    shadows = list(journal.read("shadows"))
    g = infer_granularity(candles)
    for r in (*decisions, *shadows):
        r["t0"] = anchor_ts(r, g)

    per_setup: Dict[str, dict] = defaultdict(lambda: {"bs": [], "outcomes": [], "probs": []})
    pairs: List[Tuple[float, int]] = []
    blocked: Dict[str, Dict[str, int]] = defaultdict(lambda: {"n": 0, "would_have_won": 0})
    resolved = ambiguous = unresolved = 0

    for d in decisions:
        y = label_decision(d["t0"], d["price"], d["sig1"], d["horizon"], d["barrier_k"], candles)
        if y is None:
            unresolved += 1
            continue
        if y == "ambiguous":
            ambiguous += 1
            continue
        resolved += 1
        probs = d["cal_direction_probs"]
        s = per_setup[d["setup"]]
        s["bs"].append(brier(probs, y))
        s["outcomes"].append(y)
        pairs.append((probs["long"], int(y == "long")))
        pairs.append((probs["short"], int(y == "short")))
        g = d["gate"]
        if not g["fire"]:
            chosen = d["decision"]["direction"]
            for r in g["reasons"]:
                key = _reason_key(r)
                blocked[key]["n"] += 1
                blocked[key]["would_have_won"] += int(chosen != "neutral" and chosen == y)

    setup_metrics = {}
    for name, s in per_setup.items():
        n = len(s["outcomes"])
        counts = Counter(s["outcomes"])
        base = {k: counts.get(k, 0) / n for k in CLASSES}
        clim = sum(brier(base, y) for y in s["outcomes"]) / n
        bs = sum(s["bs"]) / n
        setup_metrics[name] = {"n": n, "brier": bs, "brier_climatology": clim,
                               "skill": 1 - bs / clim if clim > 0 else 0.0, "base_rates": base}

    table = calibration_table(pairs)
    slips = [abs(f["price"] / f["mid"] - 1) * 1e4 for f in fills if f.get("mid")]
    rets = [t["ret"] for t in trades]
    entry_p = [d["gate"]["prob"] for d in decisions if d.get("fill")]
    blocked_out = {k: {**v, "hit_rate": f"{v['would_have_won'] / v['n']:.0%}" if v["n"] and k != "neutral"
                       else "n/a: no direction to score"}
                   for k, v in blocked.items()}
    ts = [d["t"] for d in decisions]
    metrics = {
        "period": f"{min(ts)}..{max(ts)}" if ts else "empty",
        "decisions": len(decisions), "resolved": resolved, "ambiguous": ambiguous,
        "unresolved": unresolved, "per_setup": setup_metrics, "calibration": table,
        "fills": {"count": len(fills), "fees": sum(f["fee"] for f in fills),
                  "mean_slippage_bps": sum(slips) / len(slips) if slips else 0.0},
        "trades": {"count": len(rets),
                   "win_rate": f"{sum(r > 0 for r in rets) / len(rets):.0%}" if rets else "n/a",
                   "mean_ret": f"{sum(rets) / len(rets):+.4%}" if rets else "n/a",
                   "mean_entry_p": f"{sum(entry_p) / len(entry_p):.3f}" if entry_p else "n/a"},
        "blocked": blocked_out,
        "model_comparison": compare_models(decisions, shadows, candles),
        "what_if": _what_if_all(decisions, shadows, candles, allowed or {},
                                round_trip_cost, min_quality),
        "what_if_settings": {"round_trip_cost": round_trip_cost, "current_threshold": current_threshold,
                             "min_quality": min_quality},
        "model_cost_usd": sum((r.get("decider_cost_usd") or 0) for r in journal.read("steps"))
        + sum((e.get("cost_usd") or 0) for e in journal.read("escalations")),
    }

    proposal: dict = {"calibrator_knots": None, "notes": []}
    if resolved >= min_resolved_for_calibration:
        knots = fit_calibrator(table)
        if knots:
            proposal["calibrator_knots"] = knots
            proposal["notes"].append("Install the fitted calibrator so gate and Kelly use calibrated p.")
    else:
        proposal["notes"].append(
            f"Only {resolved} resolved decisions; need {min_resolved_for_calibration} before fitting a calibrator.")
    for name, s in setup_metrics.items():
        if s["n"] >= 100 and s["skill"] <= 0:
            proposal["notes"].append(
                f"Setup '{name}' has no skill over climatology ({s['skill']:+.3f} on {s['n']}): consider disabling it.")
    return ReviewResult(metrics, proposal)


def write_review(result: ReviewResult, out_dir: Path, stamp: str) -> Tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    md = out_dir / f"review-{stamp}.md"
    prop = out_dir / f"proposal-{stamp}.json"
    md.write_text(result.to_markdown(), encoding="utf-8")
    prop.write_text(json.dumps(result.proposal, indent=2), encoding="utf-8")
    return md, prop
