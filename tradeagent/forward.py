"""Forward test of the stocks-in-play scanner on live data. Paper only: fills are simulated by the
paper broker and no order is sent to any broker.

Each trading day (New York time):
  09:25  the pre-market scan (Alpaca's consolidated SIP data, 15 minutes delayed on the free plan,
         the same delay the backtest assumes) sets the day's list
  09:45, 10:00, ... every 15-minute candle close: the agents decide on live 15-minute candles
         (Alpaca's free IEX feed); in "scanner" mode the list is refreshed first
  after the close: trades.csv, report.json and a line for the day; the account's cash carries over

Modes:
  h2       the hypothesis fixed before the out-of-sample test: the 09:25 list's long names all day,
           long only, new entries before 12:00 (docs/scanner_backtest_results.md)
  scanner  the refreshed watchlist, both directions (the backtest's scanner arm)

The same rules as the backtest: setup templates following the list's bias, the offline heuristic
decider by default, the gate, risk-capped sizing, brackets, flat before the close, and a new entry
needs a quote from the last 30 minutes with a spread under the scanner's limit. The quote is the
latest SIP quote the plan allows (15+ minutes old on the free plan); fills pay half its spread.
"""
from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import json
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Sequence

from .backtest import _collect_trades, instantiate, scan_at
from .broker import PaperBroker
from .config import AgentConfig, ScannerConfig
from .decider import HeuristicDecider
from .escalation import Escalator
from .journal import Journal
from .loop import Agent
from .risk import RiskGuardedBroker
from .scanner import Quote, ny_date, ny_minute, ny_ts, scan_record, spread_pct
from .state_engine import BookSnapshot

MODES = ("h2", "scanner")
STEP_S = 900

# The first reason a setup did not fire, in plain words (numbers dropped so reasons can be counted)
REASONS = (("spread", "spread over the limit"), ("no quote", "no recent quote"),
           ("setup_quality", "setup quality under 2"), ("calibrated p", "probability not above 0.60"),
           ("direction neutral", "no clear direction"), ("direction", "direction not allowed (long only)"),
           ("no edge after costs", "no edge after costs"), ("H2:", "after 12:00 (H2 rule)"),
           ("not on the list", "not on the list"), ("risk_state", "risk limit"), ("toxic_flow", "one-sided order flow"),
           ("volatility unavailable", "not enough history"))


def reason_label(reason: str) -> str:
    for prefix, label in REASONS:
        if reason.startswith(prefix):
            return label
    return reason.split(" (")[0][:40]


@dataclass(frozen=True)
class ForwardSettings:
    mode: str = "h2"
    cash: float = 100_000.0
    quote_max_age_min: int = 30
    spread_check_top: int = 30
    h2_entry_end: str = "12:00"
    premarket_scan: str = "09:25"
    step_delay_s: int = 20  # after a 15-minute candle closes, so the feed has published it

    def __post_init__(self):
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")


class ForwardTest:
    def __init__(self, history, scfg: ScannerConfig, acfg: AgentConfig, templates: Sequence[dict],
                 fs: ForwardSettings, run_dir, feed_factory: Callable, decider_factory: Callable = HeuristicDecider,
                 log: Callable[[str], None] = print, scanner: Callable = scan_at, broker=None):
        from .cli import load_risk

        self.history, self.scfg, self.templates, self.fs = history, scfg, list(templates), fs
        self.acfg = dataclasses.replace(acfg, market="us_equity", granularity_s=STEP_S)
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.feed_factory, self.decider_factory, self.log, self.scanner = feed_factory, decider_factory, log, scanner
        self.arm = fs.mode
        self.risk = load_risk(self.acfg, self.run_dir)
        # simulated fills by default; or an order-taking broker (Alpaca's paper account), which keeps
        # its own cash and positions
        self.external = broker is not None
        if broker is None:
            cash = self._saved_cash()
            broker = PaperBroker(cash if cash is not None else fs.cash, self.acfg.costs)
        self.account = RiskGuardedBroker(broker, self.risk)
        self.agents: Dict[str, Agent] = {}
        self.feeds: Dict[str, object] = {}
        self.spreads: Dict[tuple, float] = {}  # (symbol, step time) -> quoted spread in bps
        self.day: Optional[str] = None
        self.close_ts: Optional[int] = None
        self.listed: Dict[str, str] = {}  # symbol -> bias, the names that may get a new entry
        self.last_step: Optional[int] = None
        self.finished_day: Optional[str] = None
        self.stats = {"entry_checks": 0, "entry_blocked_no_quote": 0, "entry_blocked_wide": 0}
        self.why_not: Dict[str, int] = {}  # today's no-trade reasons, for the progress line
        self.fired = 0

    # ---------------------------------------------------------------- state across restarts
    def _account_path(self) -> Path:
        return self.run_dir / "account.json"

    def _saved_cash(self) -> Optional[float]:
        p = self._account_path()
        return float(json.loads(p.read_text(encoding="utf-8"))["cash"]) if p.exists() else None

    def _save_cash(self) -> None:
        if self.external:
            return  # the broker keeps the account
        if any(p.qty for p in self.account.broker.positions.values()):
            return  # only when flat, so the saved cash is the whole account
        self._account_path().write_text(json.dumps({"cash": self.account.broker.cash, "day": self.day}),
                                        encoding="utf-8")

    # ---------------------------------------------------------------- the list
    def _record(self, res) -> None:
        with open(self.run_dir / "scans.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(scan_record(res, "forward", self.scfg.log_exclusions == "all"), sort_keys=True) + "\n")

    def _open_positions(self) -> List[str]:
        return sorted(s for s, a in self.agents.items() if a.bracket is not None)

    def start_day(self, D: str, close_hhmm: str) -> None:
        """The pre-market scan for D (it can run any time after its time: it only reads data
        stamped before its cutoff)."""
        self.day, self.close_ts, self.last_step, self.listed = D, ny_ts(D, close_hhmm), None, {}
        self.spreads.clear()
        res = self.scanner(self.history, self.scfg, ny_ts(D, self.fs.premarket_scan), self.fs.spread_check_top,
                           self._open_positions(), log=self.log)
        self._record(res)
        wl = [w for w in res.watchlist if not w["kept_for_position"]]
        if self.arm == "h2":
            self.listed = {w["symbol"]: "long" for w in wl if w["bias"] == "long"}
        else:
            self.listed = {w["symbol"]: w["bias"] for w in wl}
        self.log(f"{D} 09:25 list ({len(wl)}): " + ", ".join(f"{w['symbol']} {w['bias']}" for w in wl))
        if self.arm == "h2":
            self.log(f"  H2 trades the long names: {', '.join(sorted(self.listed)) or 'none today'}")

    def refresh(self, t: int) -> None:
        res = self.scanner(self.history, self.scfg, t, self.fs.spread_check_top, self._open_positions(), log=lambda *_: None)
        self._record(res)
        self.listed = {w["symbol"]: w["bias"] for w in res.watchlist if not w["kept_for_position"]}

    # ---------------------------------------------------------------- one trading step
    def _agent(self, sym: str, bias: str) -> Agent:
        a = self.agents.get(sym)
        if a is None:
            from .cli import write_run_meta

            run_dir = self.run_dir / sym
            a = Agent(self.acfg, sym, instantiate(self.templates, sym, bias), self.decider_factory(), self.account,
                      Escalator(None), Journal(run_dir / "journal"))
            feed = self.feeds.get(sym)
            if feed is not None and hasattr(feed, "ticker"):
                a.exec_price_fn = feed.ticker  # fills at the price after the decision, as in paper trading
            write_run_meta(run_dir, a, SimpleNamespace(exchange="alpaca"), sym)
            self.agents[sym] = a
        if a.bracket is None:
            a.setups = instantiate(self.templates, sym, bias)
        return a

    def _quote(self, sym: str, t: int) -> Optional[Quote]:
        q = self.history.quote_before(sym, t)
        return q if q is not None and q.bid > 0 and q.ask > q.bid and q.ts < t else None

    def step(self, t: int) -> None:
        from .cli import save_risk, summary_line

        b = self.account.broker
        if hasattr(b, "refresh"):
            try:
                b.refresh()  # positions and cash as the broker has them
            except Exception as e:
                self.log(f"  broker sync failed ({type(e).__name__}: {e}); skipped this step")
                return
        mtc = (self.close_ts - t) / 60 if self.close_ts else None
        session = {"is_open": True, "minutes_to_close": mtc}
        h2_end = ny_ts(self.day, self.fs.h2_entry_end)
        for sym in sorted(set(self.listed) | set(self._open_positions())):
            try:
                feed = self.feeds.get(sym) or self.feeds.setdefault(sym, self.feed_factory(sym, STEP_S))
                candles = feed.candles()
                q = self._quote(sym, t)
            except Exception as e:  # network: try again at the next step; brackets are re-checked then
                self.log(f"  {sym}: data error ({type(e).__name__}: {e}); skipped this step")
                continue
            a = self._agent(sym, self.listed.get(sym, "none"))
            if not a.has_new_candle(candles, t):
                continue
            book = BookSnapshot(q.ts, ((q.bid, 1.0),), ((q.ask, 1.0),)) if q else None
            if q:
                self.spreads[(sym, t)] = (q.ask - q.bid) / ((q.ask + q.bid) / 2) * 1e4
            block = None if sym in self.listed else "not on the list"
            if block is None and self.arm == "h2" and t >= h2_end:
                block = f"H2: no new entries from {self.fs.h2_entry_end}"
            if block is None and a.bracket is None:
                self.stats["entry_checks"] += 1
                if q is None or t - q.ts > self.fs.quote_max_age_min * 60:
                    self.stats["entry_blocked_no_quote"] += 1
                    block = f"no quote in the last {self.fs.quote_max_age_min} min (spread unknown)"
                elif spread_pct((q,)) > self.scfg.max_spread_pct:
                    self.stats["entry_blocked_wide"] += 1
                    block = f"spread {spread_pct((q,)):.3f}% > {self.scfg.max_spread_pct}%"
            a.session = session
            a.entry_block_reason = block
            try:
                rec = a.on_candle(t, candles, book)
            except Exception as e:  # a broker or network error: this name waits for the next step
                self.log(f"  {sym}: step failed ({type(e).__name__}: {e}); the next step tries again")
                continue
            save_risk(self.risk, self.run_dir)
            self.log(f"  {sym} " + summary_line(rec))
            for g in rec.get("gates", []):
                if g.get("fire"):
                    self.fired += 1
                else:
                    k = reason_label((g.get("reasons") or ["?"])[0])
                    self.why_not[k] = self.why_not.get(k, 0) + 1
        self.last_step = t
        if hasattr(b, "close_all") and self.close_ts and self.close_ts - t <= 15 * 60:
            left = b.close_all("safety close before the end of the day")  # the agents flatten first
            if left:
                self.log(f"  safety close: {', '.join(left)} were still open")
        if self.why_not or self.fired:
            why = ", ".join(f"{k} {v}" for k, v in sorted(self.why_not.items(), key=lambda kv: -kv[1]))
            self.log(f"  today so far: {self.fired} entries; setups not taken because: {why or 'none'}")

    # ---------------------------------------------------------------- after the close
    def end_day(self) -> dict:
        trades = _collect_trades(self.agents, self.acfg.costs.taker_fee_bps,
                                 {k: v for k, v in self.spreads.items()})
        all_trades = self._append_trades(trades)
        nets = [float(r["net_pct"]) for r in all_trades]
        n = len(nets)
        mean = sum(nets) / n if n else None
        se = ((sum((x - mean) ** 2 for x in nets) / (n - 1)) ** 0.5 / n ** 0.5) if n > 1 else None
        m = {"trades": n, "win_rate": (sum(x > 0 for x in nets) / n) if n else None,
             "avg_net_per_trade_pct": mean, "se_net_per_trade_pct": se}
        today = [r for r in trades if ny_date(r["entry_ts"]) == self.day]
        equity = self.account.broker.equity({})
        report = {"forward": True, "mode": self.arm, "last_day": self.day, "equity": equity,
                  "settings": {"slippage_pct": self.acfg.costs.slippage_bps / 100, "fee_bps": self.acfg.costs.taker_fee_bps,
                               "spread_costs": True, "entry_spread_check": True,
                               "quote_max_age_min": self.fs.quote_max_age_min, "mode": self.arm},
                  "arms": {self.arm: m},
                  "entry_checks_today": dict(self.stats),
                  "why_not_today": dict(self.why_not), "entries_today": self.fired}
        (self.run_dir / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        self.log(f"{self.day} done: {len(today)} trades today, net "
                 f"{sum(r['net'] for r in today) * 100:+.2f}% summed; equity ${equity:,.2f}; "
                 f"{len(all_trades)} trades so far")
        self._save_cash()
        self.agents.clear()  # tomorrow's agents read the same journal files
        self.feeds.clear()
        self.stats = {k: 0 for k in self.stats}
        self.why_not, self.fired = {}, 0
        self.finished_day = self.day
        return report

    def _append_trades(self, trades: List[dict]) -> List[dict]:
        """Add today's trades to trades.csv (same columns as the backtest, so inspect-backtest
        reads it) and return every trade so far."""
        path = self.run_dir / "trades.csv"
        header = ["arm", "symbol", "setup", "direction", "entry_utc", "entry_px", "exit_utc", "exit_px", "exit",
                  "ret_pct", "net_pct", "entry_spread_bps", "exit_spread_bps"]
        rows = list(csv.DictReader(open(path, encoding="utf-8"))) if path.exists() else []
        seen = {(r["symbol"], r["entry_utc"]) for r in rows}
        iso = lambda ts: dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M")  # noqa: E731
        for r in trades:
            key = (r["symbol"], iso(r["entry_ts"]))
            if key in seen:
                continue
            rows.append({"arm": self.arm, "symbol": r["symbol"], "setup": r["setup"], "direction": r["direction"],
                         "entry_utc": key[1], "entry_px": r["entry_px"], "exit_utc": iso(r["exit_ts"]),
                         "exit_px": r["exit_px"], "exit": r["exit"], "ret_pct": round(r["ret"] * 100, 4),
                         "net_pct": round(r["net"] * 100, 4),
                         "entry_spread_bps": "" if r.get("entry_spread_bps") is None else round(r["entry_spread_bps"], 2),
                         "exit_spread_bps": "" if r.get("exit_spread_bps") is None else round(r["exit_spread_bps"], 2)})
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=header)
            w.writeheader()
            w.writerows(rows)
        return rows

    # ---------------------------------------------------------------- the clock
    def next_action(self, now: float, session_close: Optional[str]) -> tuple:
        """What to do at `now`: ("start", close), ("step", t), ("end", None) or ("wait", seconds).
        session_close is today's close (HH:MM) when today is a trading day, else None."""
        D, m = ny_date(now), ny_minute(now)
        pre = int(self.fs.premarket_scan[:2]) * 60 + int(self.fs.premarket_scan[3:])
        if session_close is None:
            return ("wait", 1800.0)
        if self.day != D and self.finished_day != D:
            if now >= ny_ts(D, session_close):
                self.finished_day = D  # started after today's close: nothing to trade today
                return ("wait", 1800.0)
            if m >= pre:
                return ("start", session_close)
            return ("wait", min(1800.0, (pre - m) * 60 + 1))
        if self.day == D and self.finished_day != D:
            close_ts = ny_ts(D, session_close)
            open_ts = ny_ts(D, "09:30")
            last_t = min(int((now - open_ts) // STEP_S) * STEP_S + open_ts, close_ts)
            if now >= close_ts + self.fs.step_delay_s and (self.last_step or 0) >= close_ts:
                return ("end", None)
            if last_t > open_ts and (self.last_step is None or last_t > self.last_step) \
                    and now >= last_t + self.fs.step_delay_s:
                return ("step", last_t)
            nxt = max(open_ts + STEP_S, (self.last_step or open_ts) + STEP_S)
            return ("wait", max(1.0, min(1800.0, nxt + self.fs.step_delay_s - now)))
        return ("wait", 1800.0)

    def run(self, now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
            max_days: Optional[int] = None) -> None:
        days = 0
        while True:
            t = now()
            sessions = self.history.sessions(ny_date(t), ny_date(t))
            close = sessions[0].close if sessions and sessions[0].date == ny_date(t) else None
            kind, arg = self.next_action(t, close)
            if kind == "start":
                self.start_day(ny_date(t), arg)
            elif kind == "step":
                if self.arm == "scanner":
                    self.refresh(arg)
                self.step(arg)
            elif kind == "end":
                self.end_day()
                days += 1
                if max_days and days >= max_days:
                    return
            else:
                if arg < 1800 and self.day == ny_date(t) and self.finished_day != self.day:
                    nxt = t + arg - self.fs.step_delay_s
                    m = int(ny_minute(nxt))
                    self.log(f"  next decisions after the {m // 60:02d}:{m % 60:02d} New York candle closes "
                             f"({time.strftime('%H:%M', time.localtime(t + arg))} your time); waiting")
                sleep(arg)
