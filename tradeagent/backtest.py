"""Backtest: today's fixed ticker selection (SPY + QQQ) against the stocks-in-play watchlist.

Both arms use the SAME entry/exit logic: setup templates (direction follows the ticker's gap or
intraday move), the offline heuristic decider (language models are not backtested: cost, and
they may remember history), the gate, Kelly sizing capped by the risk layer, stop/target/time
brackets, no entries in the last minutes and a flatten before the close. Costs: a fee, half the
quoted spread and a small slippage per side (or a flat slippage, with spread_costs off). A new entry
needs a recent quote with a spread under the scanner's limit.

Each arm has its own paper account. The scanner arm trades only names on the latest watchlist
(open positions keep being managed after a name drops off). Every scan is logged with the same
audit record as live scans.
"""
from __future__ import annotations

import bisect
import csv
import dataclasses
import datetime as dt
import json
import re
import subprocess
import threading
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .broker import PaperBroker
from .config import AgentConfig, CostConfig, ScannerConfig
from .decider import HeuristicDecider
from .escalation import Escalator
from .journal import Journal
from .loop import Agent
from .risk import RiskGuardedBroker, RiskLayer
from .scanner import (AssetInfo, DailyBar, Quote, TickerData, atr_pct, avg_dollar_volume, features,
                      filter_asset_type, filter_atr, filter_dollar_volume, filter_history, filter_price,
                      filter_symbol_lists,
                      ny_ts, run_scan, scan_record, scan_schedule, spread_pct, truncate)
from .schema import Direction, SetupSpec
from .state_engine import BookSnapshot
from .timing import Eta, Stopwatch, fmt_duration
from . import orb
from .universe import HistoryProvider, Session, minutes_to_close

AGENT_ARMS = ("current", "scanner", "h2")  # the agent (decider, gate, brackets) trades these
ORB_SPECS = {"orb": orb.SPEC, "orb15": orb.SPEC15}  # rule-based opening-range breakouts (orb.py, H4 and H5)
ARMS = AGENT_ARMS + tuple(ORB_SPECS)
ARM_TITLES = {"current": "Current (SPY + QQQ)", "scanner": "Scanner watchlist",
              "h2": "H2: long, 09:25 list, before 12:00", "orb": "H4: opening-range breakout",
              "orb15": "H5: 15-minute opening range, range stop"}
# H2 was fixed in docs/scanner_backtest_results.md before any test of it: the names on the 09:25
# list with a long bias, long only, new entries before 12:00 New York; otherwise the same logic.
H2_ENTRY_END = "12:00"
VERDICT_T = 1.65  # one-sided, about 5%
VERDICT_MIN_TRADES = 30


@dataclass(frozen=True)
class BacktestSettings:
    days: int = 60
    end: Optional[str] = None  # last session (default: the most recent completed one)
    # Fills pay half the quoted spread (latest quote before the fill) plus slippage_pct per side.
    # Off: a flat slippage_pct per side and no spread (the first version of this backtest).
    spread_costs: bool = True
    # A new entry needs a quote from the last quote_max_age_min minutes with a spread under the
    # scanner's max_spread_pct (both arms). Pre-market lists no longer filter on spread.
    entry_spread_check: bool = True
    quote_max_age_min: int = 30
    # Trades are decided every 15 minutes; only the refresh that leaves the list at a trading step
    # can change a trade, so the ones in between are skipped. True: run and log every refresh.
    all_refreshes: bool = False
    slippage_pct: Optional[float] = None  # per side, percent; default 0.01 with spread_costs, else 0.05
    fee_bps: float = 0.5
    cash: float = 100_000.0
    baseline: Tuple[str, ...] = ("SPY", "QQQ")
    flatten_minutes_before_close: int = 15
    spread_check_top: int = 30  # quotes are fetched only for this many top-ranked names per scan
    news: bool = False
    refresh_min: Optional[int] = None  # override the scanner's refresh interval (speed)
    history_sessions: int = 10  # days of 15-minute candles given to the trading agent
    estimate_only: bool = False  # price the intraday downloads (where the source supports it) and stop
    # Download the next day's bars while this one is simulated. None: when the data source says it
    # is safe to call from two threads. Changes only the speed, never the results.
    prefetch: Optional[bool] = None

    def __post_init__(self):
        if self.slippage_pct is None:
            object.__setattr__(self, "slippage_pct", 0.01 if self.spread_costs else 0.05)
        if self.quote_max_age_min < 1:
            raise ValueError("quote_max_age_min must be >= 1")
        if self.days < 1 or self.slippage_pct < 0 or self.fee_bps < 0 or self.cash <= 0:
            raise ValueError("days >= 1, slippage_pct >= 0, fee_bps >= 0 and cash > 0 required")


# ------------------------------------------------------------------ setup templates
def load_templates(path: str | Path) -> List[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    out = []
    for t in raw["templates"]:
        if t.get("direction") not in ("follow_bias", "long", "short", "both"):
            raise ValueError(f"template {t.get('name')}: direction must be follow_bias, long, short or both")
        out.append(t)
    return out


def instantiate(templates: Sequence[dict], symbol: str, bias: str) -> List[SetupSpec]:
    """Concrete setups for one ticker. follow_bias trades only the side of the gap / move; a
    ticker without a bias gets no follow_bias setups."""
    tag = re.sub(r"[^a-z0-9]+", "_", symbol.lower()).strip("_")
    out = []
    for t in templates:
        d = t["direction"]
        if d == "follow_bias":
            if bias not in ("long", "short"):
                continue
            dirs = [Direction(bias)]
        elif d == "both":
            dirs = [Direction.LONG, Direction.SHORT]
        else:
            dirs = [Direction(d)]
        out.append(SetupSpec(name=f"{t['name']}_{tag}", symbol=symbol, thesis=t["thesis"], allowed_directions=dirs,
                             horizon_candles=t["horizon_candles"], barrier_k=t["barrier_k"],
                             invalidation=t["invalidation"], enabled=True))
    return out


# ------------------------------------------------------------------ daily pre-filter
@dataclass
class DailyIndex:
    bars: List[DailyBar]
    dates: List[str]

    def before(self, date: str, n: int) -> List[DailyBar]:
        i = bisect.bisect_left(self.dates, date)
        return self.bars[max(0, i - n):i]


def prefilter(sym: str, asset: AssetInfo, idx: DailyIndex, date: str, splits: Sequence[str],
              cfg: ScannerConfig) -> Optional[str]:
    """Daily-data filters before the open (price at the previous close, dollar volume, ATR%).
    Returns the failing reason, or None. The scan re-applies every filter with intraday data."""
    for r in (filter_symbol_lists(asset, cfg), filter_asset_type(asset, cfg)):
        if not r.passed:
            return f"{r.name}: {r.reason}"
    past = idx.before(date, max(cfg.adv_days, cfg.atr_days + 1) + 5)
    for r in (filter_history(past, date, cfg), filter_price(past[-1].close if past else None, cfg), filter_dollar_volume(avg_dollar_volume(past, cfg.adv_days), cfg),
              filter_atr(atr_pct(past, cfg.atr_days, splits), cfg)):
        if not r.passed:
            return f"{r.name}: {r.reason}"
    return None


def regular_close_daily(bars: Sequence[DailyBar], c15_by_date: Dict[str, tuple]) -> Tuple[DailyBar, ...]:
    """Daily bars whose close is the regular-session (16:00) close from intraday data, when that
    data exists. Keeps 'gap vs previous close' unambiguous whatever the daily bar's close includes."""
    out = []
    for b in bars:
        c = c15_by_date.get(b.date)
        out.append(dataclasses.replace(b, close=c[-1].close) if c else b)
    return tuple(out)


# ------------------------------------------------------------------ results
def _drawdown(equity: Sequence[float]) -> float:
    peak, worst = float("-inf"), 0.0
    for e in equity:
        peak = max(peak, e)
        worst = max(worst, 1 - e / peak if peak > 0 else 0.0)
    return worst


def arm_metrics(trades: List[dict], equity_by_day: List[Tuple[str, float]], cash: float, names_per_day: List[int],
                fee_bps: float) -> dict:
    nets = [t["net"] for t in trades]
    n = len(nets)
    final = equity_by_day[-1][1] if equity_by_day else cash
    mean = sum(nets) / n if n else 0.0
    sd = (sum((x - mean) ** 2 for x in nets) / (n - 1)) ** 0.5 if n > 1 else 0.0
    return {
        "trades": n,
        "win_rate": sum(x > 0 for x in nets) / n if n else None,
        "avg_net_per_trade_pct": mean * 100 if n else None,
        "se_net_per_trade_pct": sd / n ** 0.5 * 100 if n > 1 else None,
        "total_pnl": final - cash,
        "total_return_pct": (final / cash - 1) * 100,
        "max_drawdown_pct": _drawdown([cash] + [e for _, e in equity_by_day]) * 100,
        "avg_names_per_day": sum(names_per_day) / len(names_per_day) if names_per_day else 0,
        "exits": dict(sorted(_count(t["exit"] for t in trades).items())),
        "fee_bps_per_side": fee_bps,
    }


def _count(items):
    out: Dict[str, int] = defaultdict(int)
    for i in items:
        out[i] += 1
    return out


def _git_version() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except Exception:
        return ""


# ------------------------------------------------------------------ the backtest
def run_backtest(provider: HistoryProvider, scfg: ScannerConfig, acfg: AgentConfig, templates: Sequence[dict],
                 bs: BacktestSettings, out_dir: str | Path, log: Callable[[str], None] = print) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    sw = Stopwatch()
    result = _run(provider, scfg, acfg, templates, bs, out, log, sw)
    if result.get("estimate_only"):
        log(f"Finished in {sw.describe()}")
        return result
    report, trades = result["report"], result["trades"]
    with sw.part("writing the report"):
        _write_outputs(out, report, trades)
    timing = {**sw.summary(), "sessions": report["sessions"],
              "per_session_s": round(sw.elapsed() / max(1, report["sessions"]), 3)}
    (out / "timing.json").write_text(json.dumps(timing, indent=2), encoding="utf-8")  # kept out of report.json:
    log(f"Finished in {sw.describe()}")  # the report stays identical from run to run
    return report


def _run(provider: HistoryProvider, scfg: ScannerConfig, acfg: AgentConfig, templates: Sequence[dict],
         bs: BacktestSettings, out: Path, log: Callable[[str], None], sw: Stopwatch) -> dict:
    version = _git_version()
    if bs.refresh_min:
        scfg = dataclasses.replace(scfg, refresh_min=bs.refresh_min)
    cfg_pass = dataclasses.replace(scfg, spread_missing="pass")
    cfg_fail = dataclasses.replace(scfg, spread_missing="fail")
    acfg = dataclasses.replace(acfg, market="us_equity", flatten_minutes_before_close=bs.flatten_minutes_before_close,
                               entry_cutoff_minutes=max(acfg.entry_cutoff_minutes, bs.flatten_minutes_before_close + 15),
                               costs=CostConfig(taker_fee_bps=bs.fee_bps, slippage_bps=bs.slippage_pct * 100))

    # 1. sessions and lookback
    end = bs.end or (dt.date.today() - dt.timedelta(days=1)).isoformat()
    need_sessions = bs.days + max(scfg.rvol_days, bs.history_sessions) + max(scfg.adv_days, scfg.atr_days) + 5
    start = (dt.date.fromisoformat(end) - dt.timedelta(days=int(need_sessions * 7 / 5) + 10)).isoformat()
    sessions = provider.sessions(start, end)
    dates = [s.date for s in sessions]
    sess = {s.date: s for s in sessions}
    test_dates = dates[-bs.days:]
    log(f"Backtest {test_dates[0]} .. {test_dates[-1]} ({len(test_dates)} sessions); data from {dates[0]}")

    # 2. universe (today's asset list, active and inactive: see the survivorship note)
    assets = provider.assets()
    # Alpaca's `tradable` describes today: applied to the past it would drop every delisted name.
    amap = {a.symbol: dataclasses.replace(a, tradable=True) for a in assets}
    for b in bs.baseline:
        amap.setdefault(b, AssetInfo(b, b, "ARCA"))
    stage0, excluded = [], defaultdict(int)
    for a in assets:
        r = filter_symbol_lists(a, scfg)
        r = filter_asset_type(a, scfg) if r.passed else r
        if r.passed:
            stage0.append(a.symbol)
        else:
            excluded[r.reason if "(by " in r.reason else r.reason.split(" (")[0]] += 1  # group: drop names, CFI codes
    log(f"Universe: {len(assets)} assets ({sum(a.status == 'inactive' for a in assets)} inactive); "
        f"{len(stage0)} left after asset-type filters")
    if excluded:
        log("  excluded: " + ", ".join(f"{n} {k}" for k, n in sorted(excluded.items(), key=lambda kv: -kv[1])))

    # 3. daily bars, splits and the daily pre-filter
    daily = provider.daily_bars(sorted(set(stage0) | set(bs.baseline)), start, end)
    index = {s: DailyIndex(b, [x.date for x in b]) for s, b in daily.items() if b}
    splits = provider.splits(sorted(index), start, end)
    cand: Dict[str, List[str]] = {}
    for D in test_dates:
        cand[D] = [s for s in stage0 if s in index and prefilter(s, amap[s], index[s], D, splits.get(s, ()), scfg) is None]
    union = sorted(set().union(*cand.values()))
    log(f"Daily pre-filter: {min(map(len, cand.values()))}-{max(map(len, cand.values()))} candidates a day, "
        f"{len(union)} distinct")

    # 4. which dates need intraday data, for which symbols
    hist_n = max(scfg.rvol_days, bs.history_sessions)
    need: Dict[str, set] = defaultdict(set)
    for D in test_dates:
        i = dates.index(D)
        for d in dates[max(0, i - hist_n):i + 1]:
            need[d] |= set(cand[D]) | set(bs.baseline)

    if hasattr(provider, "estimate_day_data_cost"):
        est = provider.estimate_day_data_cost(need)
        spent = getattr(provider, "estimated_cost", 0.0)
        log(f"Estimated cost: ${spent:.2f} so far (daily bars, calendar, definitions) + ${est:.2f} for intraday bars "
            f"({sum(len(v) for v in need.values())} symbol-days), plus a little for spread checks")
        if bs.estimate_only:
            return {"estimate_only": True, "estimated_cost_so_far": spent, "estimated_intraday_cost": est,
                    "sessions": len(test_dates), "candidates_per_day": {d: len(c) for d, c in cand.items()},
                    "distinct_candidates": len(union), "asset_type_exclusions": dict(excluded),
                    "notes": list(getattr(provider, "notes", []))}
    elif bs.estimate_only:
        log("This data source has no cost estimate; nothing to do")
        return {"estimate_only": True}

    profiles: Dict[str, Dict[str, tuple]] = defaultdict(dict)
    c15: Dict[str, Dict[str, tuple]] = defaultdict(dict)
    accounts = {arm: RiskGuardedBroker(PaperBroker(bs.cash, acfg.costs), RiskLayer(acfg.risk, out / arm))
                for arm in AGENT_ARMS}
    agents: Dict[str, Dict[str, Agent]] = {arm: {} for arm in AGENT_ARMS}
    orb_state = {arm: {"equity": bs.cash, "trades": []} for arm in ORB_SPECS}
    equity_by_day: Dict[str, List[Tuple[str, float]]] = {arm: [] for arm in ARMS}
    names_per_day: Dict[str, List[int]] = {arm: [] for arm in ARMS}
    diagnostics: List[dict] = []
    stats = {"quotes_fetched": 0, "spread_checked": 0, "scans": 0, "symbol_days": 0, "premarket_symbol_days": 0,
             "entry_checks": 0, "entry_blocked_no_quote": 0, "entry_blocked_wide": 0}
    spread_log: Dict[str, Dict[Tuple[str, int], float]] = {arm: {} for arm in AGENT_ARMS}  # quoted spread per step
    scans_path = out / "scans.jsonl"
    scans_path.write_text("", encoding="utf-8")
    news_all = None
    if bs.news:
        news_all = provider.news(union, ny_ts(test_dates[0], "00:00") - 2 * 86400, ny_ts(test_dates[-1], "16:00"))

    prefetch = bs.prefetch if bs.prefetch is not None else bool(getattr(provider, "thread_safe", False))
    day_list = sorted(need)
    sw.parts["setup (calendar, universe, daily bars)"] += sw.elapsed()  # no part is running yet
    load = (lambda d: _Background(provider.day_data, sorted(need[d]), d)) if prefetch else None
    pending = load(day_list[0]) if prefetch and day_list else None
    eta: Optional[Eta] = None  # paced on test days only: history days just load data
    last_calls: Optional[int] = None
    for k, d in enumerate(day_list):
        with sw.part("waiting for bar data"):
            if prefetch:
                dd = pending.result()
                pending = load(day_list[k + 1]) if k + 1 < len(day_list) else None
            else:
                dd = provider.day_data(sorted(need[d]), d)
        for sym, x in dd.items():
            profiles[sym][d] = x.profile
            c15[sym][d] = x.candles15
        if d in test_dates:
            eta = eta or Eta(len(test_dates))
            spent = getattr(provider, "estimated_cost", None)
            left = eta.left()
            calls = getattr(provider, "calls", None)
            requests_note = ""
            if calls is not None:  # requests since the previous day's line (rate-limited sources)
                requests_note = f", {calls - last_calls} requests" if last_calls is not None else ""
                last_calls = calls
            log(f"  {d}: {len(cand[d])} candidates" + (f" (${spent:.2f} spent so far)" if spent is not None else "")
                + f" | day {test_dates.index(d) + 1}/{len(test_dates)}, {fmt_duration(sw.elapsed())} elapsed"
                + (f", about {fmt_duration(left)} left" if left else "") + requests_note)
            _simulate_day(d, sess[d], dates, dd, cand[d], amap, index, splits, profiles, c15, news_all, provider,
                          cfg_pass, cfg_fail, acfg, templates, bs, accounts, agents, equity_by_day, names_per_day,
                          diagnostics, stats, scans_path, version, spread_log, sw, orb_state)
            eta.step()

    # 5. report
    trades = {arm: _collect_trades(agents[arm], bs.fee_bps, spread_log[arm]) for arm in AGENT_ARMS}
    for arm in ORB_SPECS:
        trades[arm] = sorted(orb_state[arm]["trades"], key=lambda r: (r["entry_ts"], r["symbol"]))
    report = {
        "period": [test_dates[0], test_dates[-1]], "sessions": len(test_dates),
        "settings": {k: v for k, v in dataclasses.asdict(bs).items() if k != "prefetch"},
        "scanner_config_fingerprint": scfg.fingerprint(), "code_version": version,
        "arms": {arm: {**arm_metrics(trades[arm], equity_by_day[arm], bs.cash, names_per_day[arm], bs.fee_bps),
                       "kill_switch_tripped": accounts[arm].risk.kill_latched if arm in accounts else False}
                 for arm in ARMS},
        "orb_avg_r": _avg_r(trades["orb"]),
        "orb15_avg_r": _avg_r(trades["orb15"]),
        "selection": _selection_summary(diagnostics),
        "hypotheses": None,  # filled below
        "spread_at_entry_bps": {arm: _median([r["entry_spread_bps"] for r in trades[arm]]) for arm in ARMS},
        "data": {
            "assets_active": sum(a.status == "active" for a in assets),
            "assets_inactive": sum(a.status == "inactive" for a in assets),
            "inactive_with_daily_data": sum(1 for s in index if amap.get(s) and amap[s].status == "inactive"),
            "inactive_ever_selected": sorted({x["symbol"] for x in diagnostics if x["arm"] == "scanner"
                                              and amap.get(x["symbol"]) and amap[x["symbol"]].status == "inactive"}),
            "feed": scfg.data_feed, "data_lag_min": scfg.data_lag_min, "news": bs.news, **stats,
            "api_calls": getattr(provider, "calls", None),
            "source": type(provider).__name__,
            "point_in_time_universe": bool(getattr(provider, "point_in_time_universe", False)),
            "estimated_cost_usd": getattr(provider, "estimated_cost", None),
            "source_notes": list(getattr(provider, "notes", [])),
        },
    }
    report["hypotheses"] = hypotheses(report["arms"])
    return {"report": report, "trades": trades}


class _DayQuotes:
    """One day's top-of-book quotes per symbol. With a source that returns the day's series
    (session_quotes) each symbol is downloaded once; otherwise every lookup asks the source for the
    latest quote before that time. Lookups only ever use quotes stamped strictly before the time
    asked, and skip records without a valid bid and ask."""

    def __init__(self, provider, date: str, stats: dict, sw: Optional[Stopwatch] = None):
        self.provider, self.date, self.stats = provider, date, stats
        self.sw = sw or Stopwatch()
        self.series: Dict[str, Tuple[List[int], List[Quote]]] = {}
        self.asked: Dict[Tuple[str, int], Optional[Quote]] = {}

    @staticmethod
    def _valid(q: Optional[Quote]) -> bool:
        return q is not None and q.bid > 0 and q.ask > q.bid

    def load(self, symbols: Sequence[str]) -> None:
        if not hasattr(self.provider, "session_quotes"):
            return
        missing = sorted({s for s in symbols if s not in self.series})
        if not missing:
            return
        with self.sw.part("quote downloads"):
            got = self.provider.session_quotes(missing, self.date)
        for s in missing:
            qs = sorted((q for q in got.get(s, ()) if self._valid(q)), key=lambda q: q.ts)
            self.series[s] = ([q.ts for q in qs], qs)
            self.stats["quotes_fetched"] += 1

    def latest(self, sym: str, ts: int, max_age: Optional[int] = None) -> Optional[Quote]:
        return self.latest_many([sym], ts, max_age).get(sym)

    def latest_many(self, symbols: Sequence[str], ts: int, max_age: Optional[int] = None) -> Dict[str, Optional[Quote]]:
        if not symbols:
            return {}
        out: Dict[str, Optional[Quote]] = {}
        if hasattr(self.provider, "session_quotes"):
            self.load(symbols)
            for s in symbols:
                times, qs = self.series[s]
                k = bisect.bisect_left(times, ts) - 1  # strictly before ts
                out[s] = qs[k] if k >= 0 else None
        else:
            ask = [s for s in symbols if (s, ts) not in self.asked]
            if ask:
                with self.sw.part("quote downloads"):
                    got = (self.provider.quotes_before(ask, ts) if hasattr(self.provider, "quotes_before")
                           else {s: self.provider.quote_before(s, ts) for s in ask})
                for s in ask:
                    q = got.get(s)
                    self.asked[(s, ts)] = q if self._valid(q) and q.ts < ts else None
                    self.stats["quotes_fetched"] += 1
            out = {s: self.asked[(s, ts)] for s in symbols}
        if max_age is not None:
            out = {s: (q if q is not None and ts - q.ts <= max_age else None) for s, q in out.items()}
        return out


class _Background:
    """One call run in a daemon thread, so Ctrl+C is not held up by a download in flight."""

    def __init__(self, fn, *args):
        self._out, self._err = None, None
        self._thread = threading.Thread(target=self._run, args=(fn, args), daemon=True)
        self._thread.start()

    def _run(self, fn, args):
        try:
            self._out = fn(*args)
        except BaseException as e:  # handed to the caller by result()
            self._err = e

    def result(self):
        while self._thread.is_alive():
            self._thread.join(0.5)  # short waits: Ctrl+C still works on Windows
        if self._err is not None:
            raise self._err
        return self._out


def _avg_r(rows: List[dict]) -> Optional[float]:
    """Average result per trade in units of the stop distance (prices only, before costs)."""
    return sum(r["r"] for r in rows) / len(rows) if rows else None


def _simulate_day(D, session: Session, dates, dd, syms, amap, index, splits, profiles, c15, news_all, provider,
                  cfg_pass, cfg_fail, acfg, templates, bs, accounts, agents, equity_by_day, names_per_day,
                  diagnostics, stats, scans_path, version, spread_log=None, sw: Optional[Stopwatch] = None,
                  orb_state=None):
    spread_log = spread_log if spread_log is not None else {arm: {} for arm in AGENT_ARMS}
    sw = sw or Stopwatch()
    i = dates.index(D)
    hist_dates = dates[max(0, i - max(cfg_pass.rvol_days, bs.history_sessions)):i]
    candle_hist = dates[max(0, i - bs.history_sessions):i]
    dq = _DayQuotes(provider, D, stats, sw)
    max_age = bs.quote_max_age_min * 60
    pre_slots = (9 * 60 + 30 - 4 * 60) // cfg_pass.bar_minutes  # 04:00-09:30 in the volume profile
    for s in syms:
        x = dd.get(s)
        if x is not None:
            stats["symbol_days"] += 1
            stats["premarket_symbol_days"] += int(bool(x.profile) and x.profile[pre_slots - 1] > 0)

    cur: Dict[str, TickerData] = {}  # each symbol's data for the day, without quotes (built once)

    def td_for(sym: str) -> TickerData:
        td = cur.get(sym)
        if td is None:
            x = dd.get(sym)
            td = cur[sym] = TickerData(
                asset=amap[sym],
                daily=regular_close_daily(index[sym].before(D, 60), c15.get(sym, {})) if sym in index else (),
                bars=x.bars if x else (), quotes=(),
                news=tuple((news_all or {}).get(sym, ())), split_dates=tuple(splits.get(sym, ())),
                has_news_source=news_all is not None,
                profiles=tuple((d, profiles[sym][d]) for d in hist_dates if d in profiles.get(sym, {})))
        return td

    def first_pass(as_of: int, phase: str):
        """Rank with spreads unknown. Needs neither quotes nor the open positions (which only add
        'kept' entries to the list), so every scan of the day can be ranked before trading starts
        and all the quotes they will check fetched in one request."""
        memo: dict = {}  # the second pass reuses the work for every symbol that got no quote
        uni = {s: td_for(s) for s in syms}
        first = run_scan(as_of, uni, cfg_pass, (), phase, memo=memo)
        checks = phase != "premarket" or cfg_pass.premarket_max_spread_pct is not None
        top = [c["symbol"] for c in (first.candidates[:bs.spread_check_top] if phase == "premarket"
                                     else first.candidates[:cfg_pass.top_n])] if checks else []
        listed = [c["symbol"] for c in first.candidates[:cfg_pass.top_n]]  # the list if no spread check
        return uni, first, memo, top, listed

    def scan(as_of: int, phase: str, open_pos):
        """Take the latest quote before the cutoff for the top names of the first pass, then rank
        again with the spread filter enforced (names not checked fail it as 'spread unknown').
        Before the open the spread is not filtered by default: it is checked at entry."""
        uni, first, memo, top, _ = planned.pop(as_of)
        got = dq.latest_many(top, first.cutoff, max_age)
        stats["spread_checked"] += len(top)
        quoted = {s: dataclasses.replace(uni[s], quotes=(got[s],)) for s in top if got.get(s) is not None}
        res = run_scan(as_of, {**uni, **quoted}, cfg_fail, open_pos, phase, memo=memo)
        stats["scans"] += 1
        rec = scan_record(res, version, cfg_pass.log_exclusions == "all")
        rec["backtest_note"] = ("spread checked for the top-ranked names only (others excluded as 'spread unknown'), "
                                f"from the latest quote in the {bs.quote_max_age_min} min before the cutoff; "
                                "pre-market lists are not filtered on spread unless premarket_max_spread_pct is set")
        with open(scans_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        return res

    # scans: the last pre-market scan sets the opening list; intraday refreshes after that
    schedule = scan_schedule(D, cfg_pass, close_hhmm=session.close)
    pre = [x for x in schedule if x[1] == "premarket"][-1:]
    intra = [x for x in schedule if x[1] == "intraday"]
    o_min, c_min = (int(t.split(":")[0]) * 60 + int(t.split(":")[1]) for t in (session.open, session.close))
    trade_times = [ny_ts(D, session.open) + k * 900 for k in range(1, (c_min - o_min) // 15 + 1)]
    if not bs.all_refreshes:  # a refresh matters only through the list it leaves at a trading step
        feeding = {max((x for x in intra if x[0] <= t), default=None) for t in trade_times} - {None}
        intra = [x for x in intra if x in feeding]
    scans = pre + intra
    with sw.part("scans"):
        planned = {t: first_pass(t, p) for t, p in scans}
    # every quote the day's scans and trades can need, in one request per day (lookups by time
    # are unaffected by which request brought a quote)
    dq.load(sorted({s for _, _, _, top, listed in planned.values() for s in (*top, *listed)}
                   | {s for s in bs.baseline if s in dd}))

    events = sorted([(t, 0, "scan", p) for t, p in scans] + [(t, 1, "trade", None) for t in trade_times])
    watch: Dict[str, str] = {}  # symbol -> bias, latest scan
    first_list: List[str] = []
    h2_names: List[str] = []
    h2_end = ny_ts(D, H2_ENTRY_END)
    for t, _, kind, phase in events:
        if kind == "scan":
            open_pos = sorted(s for s, a in agents["scanner"].items() if a.bracket is not None)
            with sw.part("scans"):
                res = scan(t, phase, open_pos)
                watch = {w["symbol"]: w["bias"] for w in res.watchlist}
                dq.load(sorted(watch))  # their quotes are needed at the next trading step
            if phase == "premarket":
                first_list = [w["symbol"] for w in res.watchlist if not w["kept_for_position"]]
                h2_names = [w["symbol"] for w in res.watchlist if not w["kept_for_position"] and w["bias"] == "long"]
                for w in res.watchlist:
                    diagnostics.append(_diag(D, "scanner", w["symbol"], dd, session, w["features"]))
            continue
        mtc = minutes_to_close(t, session)
        sess_info = {"is_open": True, "minutes_to_close": mtc}

        def market(arm: str, sym: str, block: Optional[str]):
            """The quote the agent sees at t (its spread is paid on fills) and the entry check."""
            q = dq.latest(sym, t) if (bs.spread_costs or bs.entry_spread_check) else None
            book = None
            if q is not None and bs.spread_costs:
                book = BookSnapshot(q.ts, ((q.bid, 1.0),), ((q.ask, 1.0),))
                spread_log[arm][(sym, t)] = (q.ask - q.bid) / ((q.ask + q.bid) / 2) * 1e4
            a = agents[arm].get(sym)
            if block is None and bs.entry_spread_check and (a is None or a.bracket is None):
                stats["entry_checks"] += 1
                if q is None or t - q.ts > max_age:
                    stats["entry_blocked_no_quote"] += 1
                    block = f"no quote in the last {bs.quote_max_age_min} min (spread unknown)"
                else:
                    sp = spread_pct((q,))
                    if sp is None or sp > cfg_pass.max_spread_pct:
                        stats["entry_blocked_wide"] += 1
                        block = f"spread {sp:.3f}% > {cfg_pass.max_spread_pct}%" if sp is not None else "no valid quote"
            return book, block

        with sw.part("trading"):
            # one quote request for every name this step may need (sources without a day's quote
            # series answer each lookup separately otherwise)
            dq.latest_many(sorted(set(watch) | set(h2_names) | {s for s in bs.baseline if s in dd}
                                  | {s for arm in AGENT_ARMS for s, a in agents[arm].items() if a.bracket is not None}), t)
            # scanner arm: names on the latest watchlist, plus any open position
            for sym in sorted(set(watch) | {s for s, a in agents["scanner"].items() if a.bracket is not None}):
                book, block = market("scanner", sym, None if sym in watch else "not on the watchlist")
                _step(agents["scanner"], accounts["scanner"], sym, watch.get(sym, "none"), t, D, candle_hist, c15,
                      dd, acfg, templates, sess_info, block, book)
            # H2: the 09:25 list's long names all day, long only, new entries before 12:00
            for sym in sorted(set(h2_names) | {s for s, a in agents["h2"].items() if a.bracket is not None}):
                book, block = market("h2", sym, None if t < h2_end else f"H2: no new entries from {H2_ENTRY_END}")
                _step(agents["h2"], accounts["h2"], sym, "long" if sym in h2_names else "none", t, D, candle_hist,
                      c15, dd, acfg, templates, sess_info, block, book)
            # current arm: the fixed tickers, direction from their own move today
            for sym in bs.baseline:
                if sym not in dd:
                    continue
                td = truncate(td_for(sym), t - cfg_pass.data_lag_min * 60, D)
                f, _ = features(td, D, t - cfg_pass.data_lag_min * 60, "intraday", cfg_pass)
                b = "none" if f.get("change") in (None, 0) else ("long" if f["change"] > 0 else "short")
                book, block = market("current", sym, None)
                _step(agents["current"], accounts["current"], sym, b, t, D, candle_hist, c15, dd, acfg, templates,
                      sess_info, block, book)
    for sym in bs.baseline:
        if sym in dd:
            diagnostics.append(_diag(D, "current", sym, dd, session, {}))
    names_per_day["scanner"].append(len(first_list))
    names_per_day["h2"].append(len(h2_names))
    names_per_day["current"].append(len([s for s in bs.baseline if s in dd]))
    for arm, spec in (ORB_SPECS.items() if orb_state is not None else ()):
        st = orb_state[arm]
        with sw.part("ORB arms"):
            orb_dates = dates[max(0, i - spec.rvol_days):i]
            chosen, rows = orb.day_trades(
                D, session.close, syms, {s: dd[s].bars for s in syms if s in dd},
                {s: index[s].before(D, 60) for s in syms if s in index}, splits,
                {s: [(d, profiles[s][d]) for d in orb_dates if d in profiles.get(s, {})] for s in syms},
                cfg_pass.bar_minutes, lambda sym, ts: dq.latest(sym, ts, max_age), bs.slippage_pct / 100,
                bs.fee_bps / 1e4, load_quotes=dq.load,
                quotes_many=lambda syms, ts: dq.latest_many(syms, ts, max_age), spec=spec)
            notional = spec.position_frac * st["equity"]
            st["equity"] += sum(notional * r["net"] for r in rows)
            st["trades"].extend(rows)
            names_per_day[arm].append(len(chosen))
            equity_by_day[arm].append((D, st["equity"]))
    for arm in AGENT_ARMS:
        marks = {s: (dd[s].candles15[-1].close if s in dd and dd[s].candles15 else 0.0) for s in agents[arm]}
        equity_by_day[arm].append((D, accounts[arm].broker.equity({k: v for k, v in marks.items() if v})))


def _step(agents, account, sym, bias, t, D, candle_hist, c15, dd, acfg, templates, sess_info, block, book=None):
    a = agents.get(sym)
    if a is None:
        a = Agent(acfg, sym, instantiate(templates, sym, bias), HeuristicDecider(), account, Escalator(None),
                  Journal(None))
        agents[sym] = a
    if a.bracket is None:  # direction can follow the latest bias while flat
        a.setups = instantiate(templates, sym, bias)
    if not a.setups and a.bracket is None:
        return
    candles = [c for d in candle_hist for c in c15.get(sym, {}).get(d, ())]
    candles += [c for c in (dd[sym].candles15 if sym in dd else ()) if c.ts_close <= t]
    if not candles or candles[-1].ts_close != t:
        return  # no candle closed at t for this name (no trades in that window)
    a.session = sess_info
    a.entry_block_reason = block
    a.on_candle(t, candles, book)


def _diag(D, arm, sym, dd, session, feats) -> dict:
    x = dd.get(sym)
    reg = x.candles15 if x else ()
    rng = ((max(c.high for c in reg) - min(c.low for c in reg)) / reg[0].open * 100) if reg and reg[0].open else None
    return {"date": D, "arm": arm, "symbol": sym, "range_pct": rng, "gap": feats.get("gap"), "rvol": feats.get("rvol")}


def _selection_summary(diag: List[dict]) -> dict:
    out = {}
    for arm in ARMS:
        rows = [r for r in diag if r["arm"] == arm and r["range_pct"] is not None]
        out[arm] = {"name_days": len(rows),
                    "avg_intraday_range_pct": sum(r["range_pct"] for r in rows) / len(rows) if rows else None}
        if arm == "scanner":
            g = [abs(r["gap"]) for r in rows if r["gap"] is not None]
            v = [r["rvol"] for r in rows if r["rvol"] is not None]
            out[arm]["avg_abs_gap_pct_at_0925"] = sum(g) / len(g) if g else None
            out[arm]["avg_rvol_at_0925"] = sum(v) / len(v) if v else None
            # a few names with almost no usual pre-market volume give ratios in the thousands: the
            # median says more about a typical pick
            out[arm]["median_rvol_at_0925"] = sorted(v)[len(v) // 2] if v else None
            out[arm]["median_abs_gap_pct_at_0925"] = sorted(g)[len(g) // 2] if g else None
    return out


def _collect_trades(agents: Dict[str, Agent], fee_bps: float,
                    spreads: Optional[Dict[Tuple[str, int], float]] = None) -> List[dict]:
    rows = []
    spreads = spreads or {}
    for sym, a in sorted(agents.items()):
        for t in a.journal.read("trades"):
            rows.append({"symbol": sym, **t, "net": t["ret"] - 2 * fee_bps / 1e4,
                         "entry_spread_bps": spreads.get((sym, t["entry_ts"])),
                         "exit_spread_bps": spreads.get((sym, t["exit_ts"]))})
    return sorted(rows, key=lambda r: (r["entry_ts"], r["symbol"]))


def _write_outputs(out: Path, report: dict, trades: Dict[str, List[dict]]) -> None:
    (out / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    with open(out / "trades.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["arm", "symbol", "setup", "direction", "entry_utc", "entry_px", "exit_utc", "exit_px", "exit",
                    "ret_pct", "net_pct", "entry_spread_bps", "exit_spread_bps"])
        for arm, rows in trades.items():
            for r in rows:
                iso = lambda ts: dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
                w.writerow([arm, r["symbol"], r["setup"], r["direction"], iso(r["entry_ts"]), r["entry_px"],
                            iso(r["exit_ts"]), r["exit_px"], r["exit"], round(r["ret"] * 100, 4),
                            round(r["net"] * 100, 4), _r2(r.get("entry_spread_bps")), _r2(r.get("exit_spread_bps"))])
    (out / "report.md").write_text(report_markdown(report), encoding="utf-8")


def _median(values):
    v = sorted(x for x in values if x is not None)
    return v[len(v) // 2] if v else None


def _r2(x):
    return "" if x is None else round(x, 2)


def _premarket_note(d: dict) -> str:
    n, pre = d.get("symbol_days") or 0, d.get("premarket_symbol_days") or 0
    if not n:
        return ""
    share = pre / n
    msg = f"- Pre-market volume found for {share:.0%} of candidate symbol-days."
    if share < 0.2:
        msg += (" WARNING: the data has little or no pre-market trading, so pre-market relative volume is "
                "mostly unknown and the opening list is ranked mainly by gap.")
    return msg


def _fmt(x, nd=2, suffix=""):
    return "n/a" if x is None else f"{x:,.{nd}f}{suffix}"


def _row(label: str, arms: Sequence[str], r: dict, cell) -> str:
    return f"| {label} | " + " | ".join(cell(r["arms"][k]) for k in arms) + " |"


def hypotheses(arms: dict) -> dict:
    """The verdicts fixed before the out-of-sample test (docs/scanner_backtest_results.md):
    H1 scanner beats SPY + QQQ per trade; H2 the long / 09:25-list / before-noon variant makes money
    per trade. Each holds only with t >= VERDICT_T (one-sided) and at least VERDICT_MIN_TRADES trades."""
    def stat(m):
        return (m.get("avg_net_per_trade_pct"), m.get("se_net_per_trade_pct"), m.get("trades", 0))

    out = {}
    (ms, ss, ns), (mc, sc, nc) = stat(arms["scanner"]), stat(arms["current"])
    if None in (ms, ss, mc, sc) or not (ss or sc):
        out["H1"] = {"verdict": "not enough trades", "trades": [ns, nc]}
    else:
        diff, se = ms - mc, (ss ** 2 + sc ** 2) ** 0.5
        t = diff / se if se else 0.0
        ok = t >= VERDICT_T and ns >= VERDICT_MIN_TRADES
        out["H1"] = {"diff_pct": diff, "se_pct": se, "t": t, "trades": [ns, nc],
                     "verdict": "holds" if ok else ("too few trades" if ns < VERDICT_MIN_TRADES else "not shown")}
    for key, arm in (("H2", "h2"), ("H3", "current"), ("H4", "orb"), ("H5", "orb15")):
        if arm not in arms:
            continue
        mh, sh, nh = stat(arms[arm])
        if mh is None or not sh:
            out[key] = {"verdict": "not enough trades", "trades": nh}
        else:
            t = mh / sh
            ok = t >= VERDICT_T and nh >= VERDICT_MIN_TRADES
            out[key] = {"mean_pct": mh, "se_pct": sh, "t": t, "trades": nh,
                        "verdict": "holds" if ok else ("too few trades" if nh < VERDICT_MIN_TRADES else "not shown")}
    return out


def _hypotheses_lines(r: dict) -> List[str]:
    h = r.get("hypotheses") or {}
    if not h:
        return []
    lines = ["## Hypotheses fixed before testing (docs/scanner_backtest_results.md)", "",
             f"A hypothesis holds only with t >= {VERDICT_T} (one-sided, about 5%) and at least "
             f"{VERDICT_MIN_TRADES} trades. Only meaningful on sessions not used to form it: H1 and H2 were "
             "formed on sessions after 2026-09-10 and H3 on sessions after 2026-06-15; H4 comes from a "
             "published paper; H5 was formed after seeing 2025-06-16 to 2026-06-12, so it is judged on "
             "sessions before 2025-06-16.", ""]
    h1 = h.get("H1")
    if h1:
        lines.append(f"- **H1**, scanner beats SPY + QQQ per trade: **{h1['verdict']}**"
                     + (f" (difference {h1['diff_pct']:+.3f}% ± {h1['se_pct']:.3f}%, t {h1['t']:.2f}, "
                        f"{h1['trades'][0]} vs {h1['trades'][1]} trades)" if "t" in h1 else ""))
    for key, text in (("H2", "long / 09:25 list / entries before 12:00 makes money per trade"),
                      ("H3", "SPY + QQQ makes money per trade"),
                      ("H4", "opening-range breakout on stocks in play makes money per trade"),
                      ("H5", "15-minute opening-range breakout with the stop at the range's other side "
                             "makes money per trade")):
        x = h.get(key)
        if x:
            lines.append(f"- **{key}**, {text}: **{x['verdict']}**"
                         + (f" ({x['mean_pct']:+.3f}% ± {x['se_pct']:.3f}%, t {x['t']:.2f}, {x['trades']} trades)"
                            if "t" in x else ""))
    for key, field in (("H4", "orb_avg_r"), ("H5", "orb15_avg_r")):
        if r.get(field) is not None:
            lines.append(f"- {key} average result per trade in units of its stop distance (R): {r[field]:+.3f}")
    return lines + [""]


def report_markdown(r: dict) -> str:
    arms = [k for k in ARMS if k in r["arms"]]
    s = r["settings"]
    lines = [
        f"# Scanner backtest: {r['period'][0]} to {r['period'][1]} ({r['sessions']} sessions)", "",
        "Same entry/exit logic in every arm: setup templates following the day's direction, the offline "
        "heuristic decider, the gate, risk-capped sizing, stop/target/time exits, flat "
        f"{s['flatten_minutes_before_close']} min before the close. Costs: {s['fee_bps']} bps fee + "
        + (f"half the quoted spread + {s['slippage_pct']}% slippage per side." if s.get("spread_costs")
           else f"{s['slippage_pct']}% slippage per side (flat, no spread).")
        + (f" A new entry needs a quote from the last {s.get('quote_max_age_min', 30)} min with a spread under the "
           f"scanner's limit." if s.get("entry_spread_check") else ""), "",
        "| | " + " | ".join(ARM_TITLES[k] for k in arms) + " |", "|---" * (len(arms) + 1) + "|",
        _row("Trades", arms, r, lambda m: str(m["trades"])),
        _row("Win rate (net)", arms, r, lambda m: _fmt(m["win_rate"] and m["win_rate"] * 100, 1, "%")),
        _row("Avg net per trade (± se)", arms, r, lambda m: f"{_fmt(m['avg_net_per_trade_pct'], 3, '%')} "
                                                            f"(± {_fmt(m['se_net_per_trade_pct'], 3, '%')})"),
        _row("Total P&L", arms, r, lambda m: f"${_fmt(m['total_pnl'])} ({_fmt(m['total_return_pct'], 2, '%')})"),
        _row("Max drawdown", arms, r, lambda m: _fmt(m["max_drawdown_pct"], 2, "%")),
        _row("Names on the list per day", arms, r, lambda m: _fmt(m["avg_names_per_day"], 1)),
        _row("Exits", arms, r, lambda m: str(m["exits"])), "",
        *_hypotheses_lines(r),
        "## Is the scanner finding names in play?", "",
        f"- Average regular-session range: current {_fmt(r['selection']['current']['avg_intraday_range_pct'], 2, '%')}, "
        f"scanner {_fmt(r['selection']['scanner']['avg_intraday_range_pct'], 2, '%')}.",
        f"- Scanner picks at 09:25: median |gap| {_fmt(r['selection']['scanner'].get('median_abs_gap_pct_at_0925'), 2, '%')}, "
        f"median time-of-day relative volume {_fmt(r['selection']['scanner'].get('median_rvol_at_0925'), 2)} "
        f"(averages {_fmt(r['selection']['scanner'].get('avg_abs_gap_pct_at_0925'), 2, '%')} and "
        f"{_fmt(r['selection']['scanner'].get('avg_rvol_at_0925'), 2)}).", "",
        "## Data notes", "",
        (f"- Survivorship: point-in-time universe from {r['data']['source']}: every symbol that traded in the "
         f"window, including {r['data']['assets_inactive']} that stopped trading before it ended; "
         f"{len(r['data']['inactive_ever_selected'])} of those were ever selected."
         if r["data"].get("point_in_time_universe") else
         f"- Survivorship: the universe is today's asset list ({r['data']['assets_active']} active, "
         f"{r['data']['assets_inactive']} inactive). Inactive names with data in the window: "
         f"{r['data']['inactive_with_daily_data']}; ever selected: {len(r['data']['inactive_ever_selected'])}. "
         "This is not a point-in-time universe, so stocks that were delisted earlier are missing; results are "
         "biased toward survivors."),
        *[f"- {n}" for n in r["data"].get("source_notes", [])],
        (f"- Estimated data cost of this run: ${r['data']['estimated_cost_usd']:.2f}."
         if r["data"].get("estimated_cost_usd") is not None else ""),
        f"- Feed: {r['data']['feed']}, with a {r['data']['data_lag_min']}-minute data lag in every scan.",
        ("- Intraday refreshes: every one was simulated and logged." if r["settings"].get("all_refreshes") else
         "- Intraday refreshes: simulated at each trading step (every 15 minutes); the refreshes in between "
         "cannot change a trade, so they were skipped (--all-refreshes runs and logs them)."),
        f"- Spreads: checked at each scan for the top-ranked names ({r['data'].get('spread_checked', 0)} checks)"
        + (f"; at entry, {r['data'].get('entry_checks', 0)} checks of flat names blocked "
           f"{r['data'].get('entry_blocked_no_quote', 0)} for no recent quote and "
           f"{r['data'].get('entry_blocked_wide', 0)} for a wide spread"
           if r["settings"].get("entry_spread_check") else "")
        + (f". Median quoted spread at entry: current {_fmt(r.get('spread_at_entry_bps', {}).get('current'), 1)} bps, "
           f"scanner {_fmt(r.get('spread_at_entry_bps', {}).get('scanner'), 1)} bps." if r["settings"].get("spread_costs")
           else "."),
        _premarket_note(r["data"]),
        "- Halts are not modelled (no halt history on the free plan), and today's 'tradable' flag is ignored "
        "for past dates (it would remove every delisted name).",
        f"- News catalyst: {'on' if r['data']['news'] else 'off (feature unknown for all names, so it does not change ranks)'}.",
        "- The decider is the offline heuristic, which has no demonstrated edge: compare the arms, not the absolute P&L.",
        f"- API calls this run: {r['data']['api_calls']}.", "",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ one scan, for the `scan` command
def scan_at(provider: HistoryProvider, scfg: ScannerConfig, as_of: int, spread_check_top: int = 30,
            open_positions: Sequence[str] = (), news: bool = False, log: Callable[[str], None] = print):
    """Run one scan at `as_of` (now, or any past moment) on Alpaca data, with the same daily
    pre-filter and spread checks as the backtest. Returns the ScanResult."""
    from .scanner import ny_date

    D = ny_date(as_of)
    hist_n = scfg.rvol_days
    start = (dt.date.fromisoformat(D) - dt.timedelta(days=int((hist_n + max(scfg.adv_days, scfg.atr_days) + 10) * 7 / 5) + 10)).isoformat()
    sessions = provider.sessions(start, D)
    dates = [x.date for x in sessions if x.date <= D]
    if not dates or dates[-1] != D:
        log(f"{D} is not a trading day; scanning with the latest available data anyway")
    assets = provider.assets()
    if getattr(provider, "point_in_time_universe", False):
        amap = {a.symbol: a for a in assets}  # membership must not depend on trading on the scan day
    else:
        amap = {a.symbol: a for a in assets if a.status == "active"}  # live: today's tradable names
    stage0 = [s for s, a in amap.items() if filter_symbol_lists(a, scfg).passed and filter_asset_type(a, scfg).passed]
    log(f"{len(amap)} active assets, {len(stage0)} after asset-type filters; loading daily bars...")
    # the scan reads only finished days: through the previous session, which can be cached
    prev = max((d for d in dates if d < D), default=D)
    daily = provider.daily_bars(stage0, start, prev)
    index = {s: DailyIndex(b, [x.date for x in b]) for s, b in daily.items() if b}
    splits = provider.splits(sorted(index), start, D)
    cand = [s for s in stage0 if s in index and prefilter(s, amap[s], index[s], D, splits.get(s, ()), scfg) is None]
    cand = sorted(set(cand) | (set(open_positions) & set(index)))
    log(f"{len(cand)} candidates after the daily pre-filter; loading intraday bars for {len(dates[-hist_n - 1:])} sessions...")
    prof: Dict[str, Dict[str, tuple]] = defaultdict(dict)
    regc: Dict[str, Dict[str, tuple]] = defaultdict(dict)
    today: Dict[str, object] = {}
    for d in dates[-hist_n - 1:]:
        for sym, x in provider.day_data(cand, d).items():
            prof[sym][d] = x.profile
            if d < D:
                regc[sym][d] = x.candles15
            if d == D:
                today[sym] = x
    news_all = provider.news(cand, as_of - 2 * 86400, as_of) if news else None
    quotes: Dict[str, Quote] = {}

    def uni():
        return {s: TickerData(amap[s], regular_close_daily(index[s].before(D, 60), regc[s]),
                              today[s].bars if s in today else (),
                              (quotes[s],) if s in quotes else (), tuple((news_all or {}).get(s, ())),
                              tuple(splits.get(s, ())), news_all is not None,
                              tuple((d, prof[s][d]) for d in dates if d < D and d in prof[s]))
                for s in cand}

    first = run_scan(as_of, uni(), dataclasses.replace(scfg, spread_missing="pass"), open_positions)
    if first.phase == "premarket" and scfg.premarket_max_spread_pct is None:
        top = []  # the pre-market list is not filtered on spread: nothing to check
    else:
        top = [c["symbol"] for c in first.candidates[:spread_check_top if first.phase == "premarket" else scfg.top_n]]
    got = (provider.quotes_before(top, first.cutoff) if hasattr(provider, "quotes_before")
           else {s: provider.quote_before(s, first.cutoff) for s in top})
    for s in top:
        q = got.get(s)
        quotes[s] = q if q is not None else Quote(first.cutoff - 1, 0.0, 0.0)
    return run_scan(as_of, uni(), dataclasses.replace(scfg, spread_missing="fail"), open_positions)
