"""Command line: replay, paper, review, approve, reset-kill.

    python -m tradeagent replay --synthetic 3000 --run-dir runs/demo
    python -m tradeagent replay --candles data/btc_1m.csv --run-dir runs/btc
    python -m tradeagent paper --product BTC-USD --run-dir runs/paper
    python -m tradeagent paper --product BTC-USD --exchange kraken --run-dir runs/paper
    python -m tradeagent paper --product SPY,QQQ --exchange alpaca --config config/agent_us.json \\
        --setups config/setups_us.json --run-dir runs/us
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
        return ClaudeDecider(d.claude_model, d.claude_effort, d.claude_timeout_s, cfg.granularity_s, cfg.market)
    if kind == "jev":
        return JevDecider(d.jev_url, d.jev_model, d.timeout_s)
    return HeuristicDecider()


def build_agent(args, symbol: str, offline: bool = False, run_dir: Path = None) -> Agent:
    cfg = AgentConfig.load(args.config)
    if getattr(args, "granularity", None):
        cfg = dataclasses.replace(cfg, granularity_s=args.granularity)
    if getattr(args, "decider", None):
        cfg = dataclasses.replace(cfg, decider=dataclasses.replace(cfg.decider, kind=args.decider))
    setups = load_setups(args.setups)
    run_dir = Path(run_dir or args.run_dir)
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


def write_run_meta(run_dir: Path, agent: Agent, args, product: str) -> None:
    """Describe the run for the dashboard and the review (config, setups, data source, models)."""
    run_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "product": product, "exchange": args.exchange, "market": agent.cfg.market,
        "granularity_s": agent.cfg.granularity_s,
        "config": agent.cfg.to_dict(),
        "setups": [st.model_dump(mode="json") for st in agent.setups],
        "decider": agent.decider.name,
        "decider_model": getattr(agent.decider, "model", ""),
        "shadows": [sd.name for sd in agent.shadows],
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (run_dir / "run_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")


def read_run_meta(run_dir: Path):
    p = Path(run_dir) / "run_meta.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


ALPACA_HINT = """\
Alpaca needs keys from a free paper-trading account (https://app.alpaca.markets/signup):
set APCA_API_KEY_ID and APCA_API_SECRET_KEY as user environment variables, then open a new window."""


def cmd_paper(args) -> int:
    from .data import FEEDS, approx_us_session

    products = [p.strip() for p in args.product.split(",") if p.strip()]
    if args.exchange == "alpaca":
        products = [p.upper() for p in products]
    base = Path(args.run_dir)
    name = args.exchange.capitalize()
    runs = []
    for product in products:
        run_dir = base / product if len(products) > 1 else base
        agent = build_agent(args, product, run_dir=run_dir)
        if not agent.setups:
            print(f"No enabled setups for {product} in {args.setups}", file=sys.stderr)
            return 2
        if agent.cfg.market == "us_equity" and args.exchange != "alpaca":
            print("This config is for US stocks (market: us_equity): use --exchange alpaca", file=sys.stderr)
            return 2
        # Fail fast: check the data feed now rather than after the first candle closes.
        try:
            feed = FEEDS[args.exchange](product, agent.cfg.granularity_s)
            n = len(feed.candles())
        except Exception as e:
            print(f"Cannot reach {name} for {product}: {e}", file=sys.stderr)
            if "CERTIFICATE_VERIFY_FAILED" in str(e) or "SSLCertVerificationError" in str(e):
                print(SSL_HINT, file=sys.stderr)
            if args.exchange == "alpaca":
                print(ALPACA_HINT, file=sys.stderr)
            return 1
        print(f"{name} OK for {product}: {n} candles received.")
        agent.exec_price_fn = feed.ticker  # paper entries fill at the price after the decision, not before
        write_run_meta(run_dir, agent, args, product)
        runs.append((agent, feed, run_dir))

    for agent, feed, _ in runs:
        if agent.cfg.market == "us_equity":
            agent.session = _session(feed, approx_us_session)
        if not isinstance(agent.decider, HeuristicDecider):
            if not preflight_decision(agent, feed, agent.symbol):
                return 1
        else:
            print("Decider: offline heuristic (no edge; plumbing only).")
    first = runs[0][0]
    if first.shadows:
        print("Shadow models (scored, never trade): " + ", ".join(sd.name for sd in first.shadows))
    g = first.cfg.granularity_s
    kills = ", ".join(str(rd / "KILL") for _, _, rd in runs)
    print(f"Paper trading {', '.join(products)} every {g}s. Create {kills} to stop adding risk.")
    if first.cfg.market == "us_equity":
        print("US stocks: decisions only on regular-session candles (09:30-16:00 New York); "
              "the agent waits quietly while the market is closed.")
    waiting = {}
    while True:
        now = time.time()
        time.sleep(g - (now % g) + 2)  # 2s after the candle closes, to let the exchange publish it
        for agent, feed, run_dir in runs:
            try:
                candles = feed.candles()
                if agent.cfg.market == "us_equity":
                    agent.session = _session(feed, approx_us_session)
                now_i = int(time.time())
                if not agent.has_new_candle(candles, now_i):
                    if not waiting.get(agent.symbol):
                        print(f"{time.strftime('%H:%M')} {agent.symbol}: no new candle (market closed?); waiting",
                              flush=True)
                        waiting[agent.symbol] = True
                    continue
                waiting[agent.symbol] = False
                book, trades = feed.book(), feed.trades()
            except Exception as e:  # network: skip the candle, barriers are re-checked next time
                print(f"{agent.symbol} data error: {e}", file=sys.stderr)
                continue
            rec = agent.on_candle(now_i, candles, book, trades)
            save_risk(agent.broker.risk, run_dir)
            print((f"{agent.symbol} " if len(runs) > 1 else "") + summary_line(rec), flush=True)
        if args.max_candles and first.candle_index >= args.max_candles:
            return 0


def _session(feed, fallback) -> dict:
    try:
        return feed.clock()
    except Exception:
        return fallback(time.time())  # weekday hours only: holidays are not known offline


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
    from .dashboard import RunCatalog, serve
    from .data import FEEDS

    cfg = AgentConfig.load(args.config)
    if args.granularity:
        cfg = dataclasses.replace(cfg, granularity_s=args.granularity)
    catalog = RunCatalog(
        Path(args.run_dir), cfg, load_setups(args.setups), args.product,
        None if args.exchange == "none" else args.exchange,
        feed_factory=lambda ex, product, g: FEEDS[ex](product, g),
    )
    serve(catalog, args.port, not args.no_browser)
    return 0


def _ny_moment(text: str) -> int:
    """'YYYY-MM-DD HH:MM' in New York time, or 'now'."""
    if text == "now":
        return int(time.time())
    from .scanner import ny_ts

    day, hhmm = text.replace("T", " ").split(" ")
    return ny_ts(day, hhmm[:5])


def make_history(args, scfg, log=print):
    """The market-data source for scan/backtest: Alpaca or Databento."""
    if args.source == "databento":
        from .databento_source import DatabentoHistory

        return DatabentoHistory(args.cache or "cache/databento", scfg.bar_minutes, args.max_cost, log=log)
    from .universe import AlpacaHistory

    return AlpacaHistory(args.cache or "cache/alpaca", scfg.data_feed, scfg.bar_minutes,
                         per_minute=getattr(args, "alpaca_per_minute", None) or 180)


DATABENTO_HINT = """\
Databento needs an API key: sign in at databento.com, open API keys, and set DATABENTO_API_KEY as a
user environment variable (then open a new window). New accounts get free credit; every download is
priced first and stops at --max-cost."""


def _source_hint(args):
    print(DATABENTO_HINT if args.source == "databento" else ALPACA_HINT, file=sys.stderr)


def cmd_scan(args) -> int:
    from .backtest import scan_at, _git_version
    from .config import ScannerConfig
    from .scanner import scan_record

    scfg = ScannerConfig.load(args.scanner)
    try:
        provider = make_history(args, scfg)
    except (ValueError, ImportError) as e:
        print(e, file=sys.stderr)
        _source_hint(args)
        return 1
    as_of = _ny_moment(args.at)
    res = scan_at(provider, scfg, as_of, args.spread_check_top, news=args.news)
    rec = scan_record(res, _git_version(), scfg.log_exclusions == "all")
    Journal(Path(args.run_dir) / "journal").write("scans", rec)
    print(f"\nScan {rec['as_of_utc']} ({res.phase}; data before {rec['cutoff_utc']}; config {res.config_fingerprint})")
    print(f"{'#':>3} {'symbol':<8} {'score':>6} {'bias':<6} " + " ".join(f"{k:>9}" for k in
          (scfg.PREMARKET_FEATURES if res.phase == 'premarket' else scfg.INTRADAY_FEATURES)))
    for w in res.watchlist:
        feats = scfg.PREMARKET_FEATURES if res.phase == "premarket" else scfg.INTRADAY_FEATURES
        vals = " ".join(f"{w['features'].get(k):>9.2f}" if isinstance(w['features'].get(k), (int, float)) else f"{'n/a':>9}"
                        for k in feats)
        print(f"{w['rank'] or '-':>3} {w['symbol']:<8} {w['score'] if w['score'] is not None else 0:>6.3f} {w['bias']:<6} {vals}")
    print(f"\nExcluded: {res.excluded_counts}. Full audit record appended to {Path(args.run_dir) / 'journal' / 'scans.jsonl'}"
          f" ({provider.calls} API calls).")
    return 0


def cmd_paper_scanner(args) -> int:
    """Forward test of the scanner on live Alpaca data: paper only, no orders are sent anywhere."""
    from .backtest import load_templates
    from .config import ScannerConfig
    from .data import AlpacaFeed
    from .forward import ForwardSettings, ForwardTest
    from .universe import AlpacaHistory

    scfg = ScannerConfig.load(args.scanner)
    acfg = AgentConfig.load(args.config)
    templates = load_templates(args.setups)
    run_dir = Path(args.run_dir or f"runs/forward-{args.mode}" + ("-alpaca" if args.broker == "alpaca-paper" else ""))
    try:
        history = AlpacaHistory(args.cache or "cache/alpaca", feed="sip", bar_minutes=scfg.bar_minutes)
        n = len(AlpacaFeed("SPY", 900).candles())
    except Exception as e:
        print(f"Cannot use Alpaca: {e}", file=sys.stderr)
        print(ALPACA_HINT, file=sys.stderr)
        return 1
    print(f"Alpaca OK ({n} SPY candles from the live IEX feed).")
    broker = None
    if args.broker == "alpaca-paper":
        from .alpaca_broker import AlpacaPaperBroker

        try:
            broker = AlpacaPaperBroker()
        except Exception as e:
            print(f"Cannot use the Alpaca paper account: {e}", file=sys.stderr)
            return 1
        print(f"Orders go to Alpaca's PAPER account (fake money, real order handling): equity "
              f"${broker.account_equity:,.2f}. The bot treats that paper account as its own.")
        left = broker.close_all("left over from an earlier run")
        if left:
            print("  (outside market hours these closing orders wait for the next open)")
    if args.decider == "heuristic":
        decider_factory = HeuristicDecider
        print("Decider: offline heuristic (free; the same as in the backtest).")
    else:
        decider_factory = lambda: make_decider(args.decider, acfg)  # noqa: E731
        print(f"Decider: {args.decider}. Each listed name asks it once per 15-minute candle: with 15 names "
              f"that is about 400 calls a day, billed to your API account.")
    ft = ForwardTest(history, scfg, acfg, templates, ForwardSettings(mode=args.mode, cash=args.cash), run_dir,
                     AlpacaFeed, decider_factory, broker=broker)
    rules = ("the 09:25 list's long names, long only, new entries before 12:00 (hypothesis H2)" if args.mode == "h2"
             else "the watchlist refreshed every 15 minutes, both directions")
    where = ("orders go to Alpaca's paper account" if broker is not None
             else "fills are simulated and no order is sent")
    print(f"Forward test in {run_dir}: {rules}. Paper only: {where}.\n"
          f"Times are New York. It scans at 09:25 and decides at each 15-minute candle close; after the close it "
          f"writes {run_dir / 'trades.csv'}. Ctrl+C to stop, the same command to continue. "
          f"Create {run_dir / 'KILL'} to stop new entries.")
    try:
        ft.run(max_days=args.days)
    except KeyboardInterrupt:
        print("\nStopped. Closed trades are in the journals; a paper position open right now is not kept "
              "across a restart. Run the same command to continue.")
    return 0


def cmd_inspect_backtest(args) -> int:
    from .inspect_backtest import inspect

    run = Path(args.run)
    text = inspect(run)
    (run / "breakdown.md").write_text(text, encoding="utf-8")
    print(text)
    print(f"\n(saved to {run / 'breakdown.md'})")
    return 0


def cmd_backtest(args) -> int:
    from .backtest import BacktestSettings, load_templates, run_backtest
    from .config import ScannerConfig

    scfg = ScannerConfig.load(args.scanner)
    acfg = AgentConfig.load(args.config)
    try:
        provider = make_history(args, scfg)
    except (ValueError, ImportError) as e:
        print(e, file=sys.stderr)
        _source_hint(args)
        return 1
    if args.check:
        if not hasattr(provider, "check"):
            print("This source has no check.")
            return 0
        print("\n".join(provider.check()))
        return 0
    bs = BacktestSettings(days=args.days, end=args.end, slippage_pct=args.slippage_pct, fee_bps=args.fee_bps,
                          refresh_min=args.refresh_min, news=args.news, spread_check_top=args.spread_check_top,
                          estimate_only=args.estimate_only, spread_costs=not args.flat_slippage,
                          entry_spread_check=not args.no_entry_spread_check, all_refreshes=args.all_refreshes)
    try:
        report = run_backtest(provider, scfg, acfg, load_templates(args.setups), bs, args.out)
    except Exception as e:
        if type(e).__name__ == "BudgetExceeded":
            print(f"\nStopped before spending more: {e}", file=sys.stderr)
            return 3
        if any(c.__module__.split(".")[0] in ("requests", "urllib3", "databento") for c in type(e).__mro__):
            print(f"\nThe connection to the data source failed ({type(e).__name__}: {e}).\nEverything "
                  f"downloaded so far is cached: run the same command again to continue (nothing is paid twice).",
                  file=sys.stderr)
            return 4
        raise
    if report.get("estimate_only"):
        print(json.dumps(report, indent=2))
        print("\nNothing was downloaded beyond daily bars, the calendar and definitions. Run again without "
              "--estimate-only (and with --max-cost above the estimate) to run the backtest.")
        return 0
    print((Path(args.out) / "report.md").read_text(encoding="utf-8"))
    print(f"Files: {args.out}/report.md, report.json, trades.csv, scans.jsonl")
    return 0


def cmd_review(args) -> int:
    from .review import what_if_markdown

    run_dir = Path(args.run_dir)
    meta = read_run_meta(run_dir)
    if meta:  # the config and setups this run actually used
        cfg = AgentConfig.from_dict(meta["config"])
        allowed = {s["name"]: s["allowed_directions"] for s in meta["setups"]}
    else:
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
    pp.add_argument("--product", default="BTC-USD",
                    help="symbol, or several separated by commas (each gets its own folder in --run-dir)")
    pp.add_argument("--exchange", choices=["coinbase", "kraken", "alpaca"], default="coinbase",
                    help="market data: coinbase or kraken (crypto, no key) or alpaca (US stocks, free paper keys)")
    pp.add_argument("--max-candles", type=int, default=0)
    pp.add_argument("--decider", choices=["claude", "heuristic", "jev"],
                    help="override the decider that drives trades (default from config)")
    pp.add_argument("--granularity", type=int, choices=[60, 300, 900, 1800, 3600],
                    help="candle size in seconds (default from config: 900). Setup horizons are in "
                         "candles, so a smaller size also shortens every horizon; use its own --run-dir")
    pp.set_defaults(fn=cmd_paper)

    ui = sub.add_parser("ui", help="live dashboard in your browser")
    ui.add_argument("--run-dir", default="runs",
                    help="a run folder, or a folder of runs (shows a selector); default: runs")
    ui.add_argument("--config", default=str(ROOT / "config" / "agent.json"))
    ui.add_argument("--setups", default=str(ROOT / "config" / "setups.json"))
    ui.add_argument("--product", default="BTC-USD")
    ui.add_argument("--exchange", choices=["none", "coinbase", "kraken", "alpaca"], default="none",
                    help="live price for runs started before run_meta.json existed (newer runs know their own)")
    ui.add_argument("--granularity", type=int, default=0, help="override; normally read from the run")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--no-browser", action="store_true")
    ui.set_defaults(fn=cmd_ui)

    sc = sub.add_parser("scan", help="stocks-in-play scan (US, Alpaca); prints the watchlist and logs an audit record")
    sc.add_argument("--at", default="now", help="'now' or 'YYYY-MM-DD HH:MM' New York time")
    sc.add_argument("--scanner", default=str(ROOT / "config" / "scanner_us.json"))
    sc.add_argument("--run-dir", default="runs/scanner")
    sc.add_argument("--source", choices=["alpaca", "databento"], default="alpaca")
    sc.add_argument("--max-cost", type=float, default=20.0, help="Databento: stop before spending more (USD)")
    sc.add_argument("--cache", default=None, help="default: cache/<source>")
    sc.add_argument("--spread-check-top", type=int, default=30)
    sc.add_argument("--news", action="store_true", help="use Alpaca news for the catalyst flag")
    sc.set_defaults(fn=cmd_scan)

    bt = sub.add_parser("backtest", help="current SPY+QQQ selection vs the scanner watchlist (US, Alpaca data)")
    bt.add_argument("--days", type=int, default=60)
    bt.add_argument("--end", default=None, help="last session YYYY-MM-DD (default: yesterday)")
    bt.add_argument("--slippage-pct", type=float, default=None,
                    help="per side, percent, on top of half the quoted spread (default 0.01; 0.05 with --flat-slippage)")
    bt.add_argument("--flat-slippage", action="store_true",
                    help="the first version's cost model: a flat slippage per side, no spread")
    bt.add_argument("--all-refreshes", action="store_true",
                    help="also run and log the 5-minute refreshes between trading steps (they cannot change a trade)")
    bt.add_argument("--no-entry-spread-check", action="store_true",
                    help="enter without checking the latest quote's spread (pre-market lists are still not filtered)")
    bt.add_argument("--fee-bps", type=float, default=0.5)
    bt.add_argument("--refresh-min", type=int, default=None, help="override the scanner's refresh interval")
    bt.add_argument("--spread-check-top", type=int, default=30)
    bt.add_argument("--news", action="store_true")
    bt.add_argument("--scanner", default=str(ROOT / "config" / "scanner_us.json"))
    bt.add_argument("--config", default=str(ROOT / "config" / "agent_us.json"))
    bt.add_argument("--setups", default=str(ROOT / "config" / "setups_scanner.json"))
    bt.add_argument("--source", choices=["alpaca", "databento"], default="alpaca")
    bt.add_argument("--max-cost", type=float, default=20.0, help="Databento: stop before spending more (USD)")
    bt.add_argument("--estimate-only", action="store_true", help="Databento: price the run, download only daily data")
    bt.add_argument("--check", action="store_true", help="check the data source's datasets and schemas, then stop")
    bt.add_argument("--cache", default=None, help="default: cache/<source>")
    bt.add_argument("--alpaca-per-minute", type=int, default=180,
                    help="Alpaca requests per minute (the free plan allows about 200 for the whole account; "
                         "lower it while a forward test shares the account)")
    bt.add_argument("--out", default="runs/backtest-scanner")
    bt.set_defaults(fn=cmd_backtest)

    fw = sub.add_parser("paper-scanner", help="forward-test the scanner on live Alpaca data (paper only)")
    fw.add_argument("--mode", choices=["h2", "scanner"], default="h2",
                    help="h2: long names of the 09:25 list, entries before 12:00; scanner: the refreshed list")
    fw.add_argument("--run-dir", default=None, help="default: runs/forward-<mode>")
    fw.add_argument("--cash", type=float, default=100_000.0)
    fw.add_argument("--decider", choices=["heuristic", "claude"], default="heuristic")
    fw.add_argument("--broker", choices=["simulated", "alpaca-paper"], default="simulated",
                    help="alpaca-paper: send the orders to your Alpaca PAPER account (never a live one)")
    fw.add_argument("--scanner", default=str(ROOT / "config" / "scanner_us.json"))
    fw.add_argument("--config", default=str(ROOT / "config" / "agent_us.json"))
    fw.add_argument("--setups", default=str(ROOT / "config" / "setups_scanner.json"))
    fw.add_argument("--cache", default=None, help="default: cache/alpaca")
    fw.add_argument("--days", type=int, default=None, help="stop after this many trading days")
    fw.set_defaults(fn=cmd_paper_scanner)

    ib = sub.add_parser("inspect-backtest", help="break a scanner backtest down (reads its files; no network)")
    ib.add_argument("run", help="the backtest's --out folder, e.g. runs/bt-db-60d")
    ib.set_defaults(fn=cmd_inspect_backtest)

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
    if args.fn in (cmd_paper, cmd_ui, cmd_backtest, cmd_paper_scanner):  # runs until stopped, or times itself
        return args.fn(args)
    from .timing import fmt_duration

    t0 = time.monotonic()
    try:
        return args.fn(args)
    finally:
        print(f"Finished in {fmt_duration(time.monotonic() - t0)}", file=sys.stderr)
