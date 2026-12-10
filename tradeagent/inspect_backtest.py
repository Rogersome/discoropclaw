"""Break a scanner backtest down: what filled the watchlists, how good the pre-market data was,
and where the trades made or lost money. Reads only the run's files (no network, no cost).

    python -m tradeagent inspect-backtest runs/bt-db-60d
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .scanner import ny_date, ny_minute


def _q(values: List[float], p: float) -> Optional[float]:
    v = sorted(x for x in values if x is not None and math.isfinite(x))
    if not v:
        return None
    k = (len(v) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _f(x, nd=2, suffix=""):
    return "n/a" if x is None else f"{x:,.{nd}f}{suffix}"


def _reason_kind(reason: str) -> str:
    """'spread_pct: no quote (spread unknown)' -> 'spread_pct: no quote'; numbers dropped."""
    name, _, why = reason.partition(": ")
    if name == "spread_pct":
        return "spread_pct: no quote" if "no quote" in why else "spread_pct: too wide"
    return name


def scans_summary(path: Path) -> dict:
    pre_sizes, intra_sizes = [], []
    pre_reasons, intra_reasons = Counter(), Counter()
    pre_ranked, intra_ranked = [], []
    picks: List[dict] = []
    first_list: Dict[str, set] = {}
    intraday_names: Dict[str, set] = defaultdict(set)
    gap_missing = gap_total = 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            wl = [w for w in r["watchlist"] if not w.get("kept_for_position")]
            reasons = Counter(_reason_kind(x) for x in r.get("excluded", {}).values())
            if r["phase"] == "premarket":
                pre_sizes.append(len(wl))
                pre_reasons.update(reasons)
                pre_ranked.append(len(r["candidates"]))
                first_list[r["scan_date"]] = {w["symbol"] for w in wl}
                detail = {c["symbol"]: c for c in r["candidates"]}
                for w in wl:
                    c = detail.get(w["symbol"], {})
                    rv = (c.get("detail") or {}).get("rvol") or {}
                    picks.append({"gap": (w.get("features") or {}).get("gap"),
                                  "rvol": (w.get("features") or {}).get("rvol"),
                                  "base": rv.get("baseline_mean"), "today": rv.get("today_volume"),
                                  "price": ((c.get("filters") or {}).get("price"))})
                for c in r["candidates"]:
                    gap_total += 1
                    gap_missing += (c.get("features") or {}).get("gap") is None
            else:
                intra_sizes.append(len(wl))
                intra_reasons.update(reasons)
                intra_ranked.append(len(r["candidates"]))
                intraday_names[r["scan_date"]] |= {w["symbol"] for w in wl}
    return {"pre_sizes": pre_sizes, "intra_sizes": intra_sizes, "pre_reasons": pre_reasons,
            "intra_reasons": intra_reasons, "pre_ranked": pre_ranked, "intra_ranked": intra_ranked,
            "picks": picks, "first_list": first_list, "intraday_names": intraday_names,
            "gap_missing": gap_missing, "gap_total": gap_total}


def load_trades(path: Path) -> List[dict]:
    rows = []
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            ts = dt.datetime.strptime(r["entry_utc"], "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
            te = dt.datetime.strptime(r["exit_utc"], "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
            sp = [float(r[k]) for k in ("entry_spread_bps", "exit_spread_bps") if r.get(k) not in (None, "")]
            rows.append({**r, "entry_ts": ts, "hold_min": (te - ts) / 60, "date": ny_date(ts),
                         "minute": ny_minute(ts), "ret": float(r["ret_pct"]), "net": float(r["net_pct"]),
                         "entry_px": float(r["entry_px"]),
                         "entry_spread": float(r["entry_spread_bps"]) if r.get("entry_spread_bps") else None,
                         # half the spread is paid on each side, in percent
                         "spread_cost": sum(sp) / 2 / 100})
    return rows


def _stats(rows: List[dict], cost_rt: float) -> str:
    n = len(rows)
    if not n:
        return "0 trades"
    net = [r["net"] for r in rows]
    cost_rt = cost_rt + sum(r["spread_cost"] for r in rows) / n
    mean = sum(net) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in net) / (n - 1)) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n > 1 else None
    win = sum(x > 0 for x in net) / n
    t = (mean / se) if se else None
    return (f"{n:4d} trades  win {win:5.1%}  avg net {mean:+.3f}%  (before costs {mean + cost_rt:+.3f}%)  "
            f"t {_f(t)}  sum {sum(net):+.2f}%")


def _bucket(rows: Iterable[dict], key) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = defaultdict(list)
    for r in rows:
        out[key(r)].append(r)
    return dict(sorted(out.items()))


def _time_bucket(minute: float) -> str:
    for end, name in ((630, "09:30-10:30"), (720, "10:30-12:00"), (840, "12:00-14:00")):
        if minute < end:
            return name
    return "14:00-16:00"


def _price_bucket(px: float) -> str:
    return "< $10" if px < 10 else "$10-50" if px < 50 else "$50-200" if px <= 200 else "> $200"


def _spread_bucket(bps: Optional[float]) -> str:
    if bps is None:
        return "no quote"
    return "< 5 bps" if bps < 5 else "5-15 bps" if bps < 15 else "15-30 bps" if bps <= 30 else "> 30 bps"


def inspect(run: Path) -> str:
    report = json.loads((run / "report.json").read_text(encoding="utf-8"))
    st = report.get("settings", {})
    slip_used = float(st.get("slippage_pct", 0.05))
    cost_rt = 2 * (slip_used + float(st.get("fee_bps", 0.5)) / 100)  # plus each trade's spread, if recorded
    out: List[str] = [f"# Backtest breakdown: {run}", ""]
    timing_path = run / "timing.json"
    if timing_path.exists():
        from .timing import fmt_duration

        tm = json.loads(timing_path.read_text(encoding="utf-8"))
        parts = ", ".join(f"{k} {fmt_duration(v)}" for k, v in tm.get("parts_s", {}).items() if v >= 0.05)
        out += [f"Run time: {fmt_duration(tm.get('total_s'))} ({fmt_duration(tm.get('per_session_s'))} per session"
                + (f"; {parts}" if parts else "") + ")", ""]

    s = scans_summary(run / "scans.jsonl")
    out += ["## Watchlists", ""]
    for label, sizes, ranked, reasons in (("09:25 pre-market list", s["pre_sizes"], s["pre_ranked"], s["pre_reasons"]),
                                         ("Intraday refreshes", s["intra_sizes"], s["intra_ranked"], s["intra_reasons"])):
        if not sizes:
            continue
        scans = len(sizes)
        out.append(f"- {label}: {scans} scans; names on the list: mean {sum(sizes) / scans:.1f}, median "
                   f"{_f(_q(sizes, .5), 0)}, max {max(sizes)}; names passing every filter: mean "
                   f"{sum(ranked) / scans:.1f}")
        top = ", ".join(f"{k} {v / scans:.1f}" for k, v in reasons.most_common(8))
        out.append(f"  excluded per scan, by first failed filter: {top}")
    if s["first_list"]:
        added = [len(s["intraday_names"].get(d, set()) - names) for d, names in s["first_list"].items()]
        out.append(f"- Names added by the intraday refreshes, per day: mean {sum(added) / len(added):.1f}")
    out.append("")

    p = s["picks"]
    out += ["## Pre-market picks (09:25 list)", ""]
    if p:
        out.append(f"- {len(p)} picks. |gap| median {_f(_q([abs(x['gap']) for x in p if x['gap'] is not None], .5), 2, '%')}"
                   f"; gap unknown for {sum(x['gap'] is None for x in p)}")
        rv = [x["rvol"] for x in p if x["rvol"] is not None]
        out.append(f"- Relative volume: median {_f(_q(rv, .5))}, 90th pct {_f(_q(rv, .9))}, max {_f(max(rv) if rv else None)}"
                   f"; unknown for {len(p) - len(rv)}")
        base = [x["base"] for x in p if x["base"] is not None]
        out.append(f"- Usual volume in the same pre-market window (baseline, shares): median {_f(_q(base, .5), 0)}; "
                   f"under 1,000 shares for {sum(b < 1000 for b in base)} of {len(base)} picks")
    out.append(f"- Ranked names at 09:25 with no pre-market price (gap unknown): {s['gap_missing']} of {s['gap_total']}")
    out.append("")

    trades = load_trades(run / "trades.csv")
    spread_note = " plus half the quoted spread on each side" if st.get("spread_costs") else ""
    out += ["## Trades", f"(costs per round trip in this run: fee and slippage {cost_rt:.3f}%{spread_note})", ""]
    for arm in [a for a in ("current", "scanner", "h2", "orb", "orb15") if a == "current" or any(r["arm"] == a for r in trades)]:
        rows = [r for r in trades if r["arm"] == arm]
        out.append(f"### {arm}")
        out.append(f"- all: {_stats(rows, cost_rt)}")
        if not rows:
            out.append("")
            continue
        out.append(f"- holding time: median {_f(_q([r['hold_min'] for r in rows], .5), 0)} min")
        for title, key in (("direction", lambda r: r["direction"]), ("exit", lambda r: r["exit"]),
                           ("entry time (New York)", lambda r: _time_bucket(r["minute"])),
                           ("entry price", lambda r: _price_bucket(r["entry_px"])),
                           *((("quoted spread at entry", lambda r: _spread_bucket(r["entry_spread"])),)
                             if st.get("spread_costs") else ())):
            out.append(f"- by {title}:")
            for k, g in _bucket(rows, key).items():
                out.append(f"    {k:<14} {_stats(g, cost_rt)}")
        if arm == "scanner" and s["first_list"]:
            src = _bucket(rows, lambda r: "09:25 list" if r["symbol"] in s["first_list"].get(r["date"], ())
                          else "added intraday")
            out.append("- by where the name came from:")
            for k, g in src.items():
                out.append(f"    {k:<14} {_stats(g, cost_rt)}")
        by_sym = Counter(r["symbol"] for r in rows)
        out.append(f"- distinct symbols {len(by_sym)}; most traded: "
                   + ", ".join(f"{k} {v}" for k, v in by_sym.most_common(8)))
        ranked = sorted(rows, key=lambda r: r["net"])
        out.append("- worst 5: " + ", ".join(f"{r['symbol']} {r['date']} {r['net']:+.2f}%" for r in ranked[:5]))
        out.append("- best 5: " + ", ".join(f"{r['symbol']} {r['date']} {r['net']:+.2f}%" for r in ranked[-5:][::-1]))
        extra = " on top of the spread" if st.get("spread_costs") else ""
        for slip in (0.0, 0.01, 0.05, 0.10, 0.15):
            net = [r["net"] + 2 * (slip_used - slip) for r in rows]
            out.append(f"- with {slip:.2f}% slippage per side{extra}: avg net {sum(net) / len(net):+.3f}%")
        out.append("")
    return "\n".join(out)
