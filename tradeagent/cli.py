"""Command line: replay, paper, review, approve, reset-kill.

    python -m tradeagent replay --synthetic 3000 --run-dir runs/demo
    python -m tradeagent replay --candles data/btc_1m.csv --run-dir runs/btc
    python -m tradeagent paper --product BTC-USD --run-dir runs/paper
    python -m tradeagent paper --product BTC-USD --exchange kraken --run-dir runs/paper
    python -m tradeagent ui --run-dir runs/paper --exchange kraken
    python -m tradeagent review --run-dir runs/paper
    python -m tradeagent approve --proposal runs/paper/review/proposal-2026-12-06.json --note "looks right"
    python -m tradeagent reset-kill --run-dir runs/paper --note "reviewed drawdown, resuming"
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import datetime as dt
import json
import sys
import time
from pathlib import Path

from .broker import PaperBroker
from .config import AgentConfig
from .decider import ClaudeDecider, DeciderError, HeuristicDecider, JevDecider
from .escalation import Escalator, OpusBrain
from .journal import Journal
from .loop import Agent
from .policy import Calibrator
from .review import run_review, write_review
from .risk import RiskGuardedBroker, RiskLayer
from .schema import load_setups
from .state_engine import LONG_WIN

ROOT = Path(__file__).resolve().parent.parent
CALIBRATION_FILE = ROOT / "config" / "calibration.json"


def load_calibrator() -> Calibrator:
    if CALIBRATION_FILE.exists():
        knots = json.loads(CALIBRATION_FILE.read_text(encoding="utf-8"))["knots"]
        return Calibrator(tuple(tuple(k) for k in knots))
    return Calibrator()


def risk_state_path(run_dir: Path) -> Path:
    return run_dir / "risk_state.json"


def load_risk(cfg: AgentConfig, run_dir: Path) -> RiskLayer:
    risk = RiskLayer(cfg.risk, run_dir)
    p = risk_state_path(run_dir)
    if p.exists():
        s = json.loads(p.read_text(encoding="utf-8"))
        risk.peak_equity = s["peak_equity"]
        risk.day = s["day"]
        risk.day_start_equity = s["day_start_equity"]
        risk.kill_latched = s["kill_latched"]
        risk.kill_reason = s["kill_reason"]
    return risk


def save_risk(risk: RiskLayer, run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    risk_state_path(run_dir).write_text(json.dumps({
        "peak_equity": risk.peak_equity, "day": risk.day, "day_start_equity": risk.day_start_equity,
        "kill_latched": risk.kill_latched, "kill_reason": risk.kill_reason,
    }, indent=2), encoding="utf-8")


def make_decider(kind: str, cfg: AgentConfig):
    d = cfg.decider
    if kind == "claude":
        return ClaudeDecider(d.claude_model, d.claude_effort, d.claude_timeout_s, cfg.granularity_s)
    if kind == "jev":
        return JevDecider(d.jev_url, d.jev_model, d.timeout_s)
    return HeuristicDecider()


def build_agent(args, symbol: str, offline: bool = False) -> Agent:
    cfg = AgentConfig.load(args.config)
    if getattr(args, "granularity", None):
        cfg = dataclasses.replace(cfg, granularity_s=args.granularity)
    if getattr(args, "decider", None):
        cfg = dataclasses.replace(cfg, decider=dataclasses.replace(cfg.decider, kind=args.decider))
    setups = load_setups(args.setups)
    run_dir = Path(args.run_dir)
    shadows = []
    if offline:
        decider = HeuristicDecider()
    else:
        decider = make_decider(cfg.decider.kind, cfg)
        for kind in cfg.decider.shadows:
            if kind == cfg.decider.kind:
                continue
            if kind == "jev" and not os.environ.get("TYPESAFE_API_KEY"):
                print("Shadow 'jev' skipped: TYPESAFE_API_KEY is not set.")
                continue
            shadows.append(make_decider(kind, cfg))
    brain = None
    if cfg.escalation.enabled and not args.no_brain:
        brain = OpusBrain(cfg.escalation.model, cfg.escalation.timeout_s)
    risk = load_risk(cfg, run_dir)
    broker = RiskGuardedBroker(PaperBroker(cash=args.cash, costs=cfg.costs), risk)
    return Agent(cfg, symbol, setups, decider, broker,
                 Escalator(brain, cfg.escalation.cooldown_candles, cfg.escalation.max_per_day),
                 Journal(run_dir / "journal"), load_calibrator(), shadows=shadows)


AUTH_HINT = """\
To let Claude decide, give this machine Anthropic API credentials (billed to a Claude Console
account, separate from a claude.ai subscription):
  - create a key at https://platform.claude.com/settings/keys and set ANTHROPIC_API_KEY, or
  - sign in with the `ant` CLI: ant auth login
Or run without Claude for now: --decider heuristic"""


def summary_line(rec: dict) -> str:
    when = time.strftime("%H:%M", time.localtime(rec["t"]))
    if "skip" in rec:
        return f"{when} skipped: {rec['skip']}"
    head = f"{when} px {rec.get('price', 0):,.2f}"
    if "decider_latency_ms" in rec:
        head += f" | {rec.get('decider')} {rec['decider_latency_ms'] / 1000:.1f}s"
        if rec.get("decider_cost_usd") is not None:
            head += f" ${rec['decider_cost_usd']:.3f}"
    if "decider_error" in rec:
        return f"{head} | NO DECISION: {rec['decider_error']}"
    parts = []
    for g in rec.get("gates", []):
        parts.append(f"{g['setup']}: " + ("FIRE" if g["fire"] else "no trade (" + (g["reasons"] or ["?"])[0] + ")"))
    pos = rec.get("position_qty") or 0
    if pos:
        parts.append(f"position {pos:+.6f}")
    return head + " | " + " | ".join(parts)


def cmd_replay(args) -> int:
    from .data import read_candles_csv
    from .synth import synthetic_candles

    agent = build_agent(args, args.symbol, offline=True)
    print("Replay uses the offline heuristic: language-model deciders would cost money on every candle,\n"
          "and on historical data they may remember what the price did next.")
    g = agent.cfg.granularity_s
    if args.synthetic:
        candles = synthetic_candles(args.synthetic, granularity_s=g)
        print("Synthetic data: this exercises the plumbing and says nothing about edge.")
    else:
        candles = read_candles_csv(args.candles, g)
    if not agent.setups:
        print(f"No enabled setups for {args.symbol} in {args.setups}", file=sys.stderr)
        return 2
    window = LONG_WIN + 5
    for i in range(len(candles)):
        agent.on_candle(candles[i].ts_close, candles[max(0, i - window):i + 1])
    b = agent.broker.broker
    eq = b.equity({args.symbol: candles[-1].close})
    save_risk(agent.broker.risk, Path(args.run_dir))
    print(f"candles={len(candles)} fills={len(b.fills)} fees={b.fees_paid:.2f} "
          f"equity={eq:.2f} ({eq / args.cash - 1:+.2%}) rejected_orders={len(agent.broker.rejected)} "
          f"kill={agent.broker.risk.kill_latched}")
    return 0


def cmd_paper(args) -> int:
    from .data import FEEDS

    agent = build_agent(args, args.product)
    if not agent.setups:
        print(f"No enabled setups for {args.product}", file=sys.stderr)
        return 2
    feed = FEEDS[args.exchange](args.product, agent.cfg.granularity_s)
    g = agent.cfg.granularity_s
    name = args.exchange.capitalize()
    # Fail fast: check the data feed now rather than after the first candle closes.
    try:
        n = len(feed.candles())
    except Exception as e:
        print(f"Cannot reach {name}: {e}", file=sys.stderr)
        if "CERTIFICATE_VERIFY_FAILED" in str(e) or "SSLCertVerificationError" in str(e):
            print(SSL_HINT, file=sys.stderr)
        return 1
    print(f"{name} OK: {n} candles received.")
    agent.exec_price_fn = feed.ticker  # paper entries fill at the price after the decision, not before
    if not isinstance(agent.decider, HeuristicDecider):
        if not preflight_decision(agent, feed, args.product):
            return 1
    else:
        print("Decider: offline heuristic (no edge; plumbing only).")
    if agent.shadows:
        print("Shadow models (scored, never trade): " + ", ".join(sd.name for sd in agent.shadows))
    print(f"Paper trading {args.product} every {g}s. Create {Path(args.run_dir) / 'KILL'} to stop adding risk.")
    while True:
        now = time.time()
        time.sleep(g - (now % g) + 2)  # 2s after the candle closes, to let the exchange publish it
        try:
            candles, book, trades = feed.candles(), feed.book(), feed.trades()
        except Exception as e:  # network: skip the candle, barriers are re-checked next time
            print(f"data error: {e}", file=sys.stderr)
            continue
        rec = agent.on_candle(int(time.time()), candles, book, trades)
        save_risk(agent.broker.risk, Path(args.run_dir))
        print(summary_line(rec), flush=True)
        if args.max_candles and agent.candle_index >= args.max_candles:
            return 0


def preflight_decision(agent: Agent, feed, product: str) -> bool:
    """One real decision on current data before the loop starts, so problems show up now."""
    from .state_engine import build_snapshot

    now = int(time.time())
    candles = feed.candles()
    try:  # same inputs as a real candle, so the test sees what the loop will see
        book, trades = feed.book(), feed.trades()
    except Exception as e:
        print(f"(order book / trades unavailable for the test: {e})")
        book, trades = None, ()
    last = max((c for c in candles if c.ts_close <= now), key=lambda c: c.ts_close)
    snap = build_snapshot(now, product, candles, agent._portfolio(last.close), book, trades,
                          granularity_s=agent.cfg.granularity_s)
    print(f"Test decision with {agent.decider.name} (one paid call)...", flush=True)
    try:
        ds = agent.decider.decide(snap, agent.setups)
    except DeciderError as e:
        print(f"{agent.decider.name} is not working: {e}", file=sys.stderr)
        if agent.decider.name == "claude":
            print(AUTH_HINT, file=sys.stderr)
        return False
    meta = agent.decider.last_meta or {}
    cost = f", about ${meta['cost_usd']:.3f}" if meta.get("cost_usd") is not None else ""
    print(f"{agent.decider.name} OK ({meta.get('model', '')}): {meta.get('latency_ms', 0) / 1000:.1f}s{cost}")
    for d in ds:
        p = d.direction_probs
        print(f"  {d.setup}: long {p['long']:.0%} / short {p['short']:.0%} / neither {p['neutral']:.0%}"
              f" - {(meta.get('notes') or {}).get(d.setup, '')}")
    return True


def cmd_ui(args) -> int:
    from .dashboard import DashboardData, Ticker, serve
    from .data import FEEDS

    cfg = AgentConfig.load(args.config)
    run_dir = Path(args.run_dir)
    steps = run_dir / "journal" / "steps.jsonl"
    if args.granularity:
        cfg = dataclasses.replace(cfg, granularity_s=args.granularity)
    elif steps.exists():  # follow whatever candle size the agent in this run directory uses
        from .dashboard import tail_jsonl

        last = tail_jsonl(steps, 1)
        if last and last[0].get("granularity_s"):
            cfg = dataclasses.replace(cfg, granularity_s=int(last[0]["granularity_s"]))
    ticker = None
    if args.exchange != "none":
        ticker = Ticker(FEEDS[args.exchange](args.product, 60 if args.exchange == "coinbase" else 900))
    data = DashboardData(run_dir, cfg, load_setups(args.setups), args.product,
                         None if args.exchange == "none" else args.exchange.capitalize(), ticker)
    serve(data, args.port, not args.no_browser)
    return 0


def cmd_review(args) -> int:
    from .review import what_if_markdown

    run_dir = Path(args.run_dir)
    cfg = AgentConfig.load(args.config)
    allowed = {s.name: [d.value for d in s.allowed_directions] for s in load_setups(args.setups)}
    rt_cost = 2 * (cfg.costs.taker_fee_bps + cfg.costs.slippage_bps) / 1e4
    result = run_review(Journal(run_dir / "journal"), args.min_resolved, allowed, rt_cost,
                        cfg.gate.min_direction_prob, cfg.gate.min_setup_quality)
    print("\n".join(what_if_markdown(result.metrics["what_if"], result.metrics["what_if_settings"])))
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    md, prop = write_review(result, run_dir / "review", stamp)
    print(f"wrote {md}\nwrote {prop}")
    return 0


def cmd_approve(args) -> int:
    proposal = json.loads(Path(args.proposal).read_text(encoding="utf-8"))
    knots = proposal.get("calibrator_knots")
    if not knots:
        print("Proposal has no calibrator to install.", file=sys.stderr)
        return 1
    Calibrator(tuple(tuple(k) for k in knots))  # validates
    CALIBRATION_FILE.parent.mkdir(parents=True, exist_ok=True)
    CALIBRATION_FILE.write_text(json.dumps({
        "knots": knots, "approved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "note": args.note, "source": str(args.proposal),
    }, indent=2), encoding="utf-8")
    print(f"Installed calibrator into {CALIBRATION_FILE}. Restart the agent to use it.")
    return 0


def cmd_reset_kill(args) -> int:
    run_dir = Path(args.run_dir)
    risk = load_risk(AgentConfig.load(args.config), run_dir)
    risk.reset_kill_switch(args.note)
    risk.peak_equity = 0.0  # restart the drawdown clock from the next mark
    save_risk(risk, run_dir)
    print(f"Kill switch reset with note: {args.note!r}. The KILL file, if present, still blocks new risk.")
    return 0


SSL_HINT = """\
The certificate for this exchange is not trusted. Two common causes:
  - The network blocks the exchange (a DNS filter answers with a "blocked" page; its certificate
    often has a name like "rpz...-landing"). Use another exchange: --exchange kraken
  - Antivirus HTTPS scanning, a work VPN or a proxy re-signs HTTPS traffic. Make sure 'truststore'
    is installed (pip install -r requirements.txt) so Python uses the operating system's
    certificate store, and check in a browser that the issuer is something you recognise.
Do not disable certificate verification."""


def use_system_certificates() -> None:
    """Verify TLS against the OS certificate store (Windows, macOS, Linux) when truststore is installed.

    This keeps verification on while trusting the same roots as the browser, which matters on
    machines where antivirus or a corporate proxy inspects HTTPS.
    """
    try:
        import truststore
    except ImportError:
        return
    truststore.inject_into_ssl()


def main(argv=None) -> int:
    use_system_certificates()
    p = argparse.ArgumentParser(prog="tradeagent")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, run_dir_default):
        sp.add_argument("--config", default=str(ROOT / "config" / "agent.json"))
        sp.add_argument("--setups", default=str(ROOT / "config" / "setups.json"))
        sp.add_argument("--run-dir", default=run_dir_default)
        sp.add_argument("--cash", type=float, default=10_000.0)
        sp.add_argument("--no-brain", action="store_true", help="disable Opus escalation (fail-safe veto)")

    r = sub.add_parser("replay")
    common(r, "runs/replay")
    src = r.add_mutually_exclusive_group(required=True)
    src.add_argument("--candles")
    src.add_argument("--synthetic", type=int)
    r.add_argument("--symbol", default="BTC-USD")
    r.set_defaults(fn=cmd_replay)

    pp = sub.add_parser("paper")
    common(pp, "runs/paper")
    pp.add_argument("--product", default="BTC-USD")
    pp.add_argument("--exchange", choices=["coinbase", "kraken"], default="coinbase",
                    help="public market data source (no account or key needed)")
    pp.add_argument("--max-candles", type=int, default=0)
    pp.add_argument("--decider", choices=["claude", "heuristic", "jev"],
                    help="override the decider that drives trades (default from config)")
    pp.add_argument("--granularity", type=int, choices=[60, 300, 900, 1800, 3600],
                    help="candle size in seconds (default from config: 900). Setup horizons are in "
                         "candles, so a smaller size also shortens every horizon; use its own --run-dir")
    pp.set_defaults(fn=cmd_paper)

    ui = sub.add_parser("ui", help="live dashboard in your browser")
    ui.add_argument("--run-dir", default="runs/paper")
    ui.add_argument("--config", default=str(ROOT / "config" / "agent.json"))
    ui.add_argument("--setups", default=str(ROOT / "config" / "setups.json"))
    ui.add_argument("--product", default="BTC-USD")
    ui.add_argument("--exchange", choices=["none", "coinbase", "kraken"], default="none",
                    help="show a live price from this exchange (display only)")
    ui.add_argument("--granularity", type=int, default=0, help="override; normally read from the run")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--no-browser", action="store_true")
    ui.set_defaults(fn=cmd_ui)

    rv = sub.add_parser("review")
    rv.add_argument("--run-dir", required=True)
    rv.add_argument("--min-resolved", type=int, default=200)
    rv.add_argument("--config", default=str(ROOT / "config" / "agent.json"))
    rv.add_argument("--setups", default=str(ROOT / "config" / "setups.json"))
    rv.set_defaults(fn=cmd_review)

    ap = sub.add_parser("approve")
    ap.add_argument("--proposal", required=True)
    ap.add_argument("--note", required=True)
    ap.set_defaults(fn=cmd_approve)

    rk = sub.add_parser("reset-kill")
    rk.add_argument("--run-dir", required=True)
    rk.add_argument("--config", default=str(ROOT / "config" / "agent.json"))
    rk.add_argument("--note", required=True)
    rk.set_defaults(fn=cmd_reset_kill)

    args = p.parse_args(argv)
    return args.fn(args)
