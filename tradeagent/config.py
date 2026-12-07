"""All thresholds in one place. Loaded from JSON; defaults match docs/SPEC.md."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Dict, List, Optional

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


MARKETS = ("crypto", "us_equity")


def parse_utc(s: str) -> int:
    """ISO 8601 / RFC 3339 to unix seconds. Accepts 'Z' and up to nanosecond fractions."""
    import datetime as dt
    import re

    s = s.strip().replace("Z", "+00:00")
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)  # Python may reject more than 6 fractional digits
    t = dt.datetime.fromisoformat(s)
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return int(t.timestamp())


@dataclass(frozen=True)
class AgentConfig:
    granularity_s: int = 60
    market: str = "crypto"  # "crypto" (24/7) or "us_equity" (regular session only)
    entry_cutoff_minutes: int = 15  # us_equity: no new positions this close to the close
    flatten_minutes_before_close: Optional[int] = None  # us_equity day trading: exit this close to the close
    blackouts: List[dict] = field(default_factory=list)  # [{"start", "end", "label"}]: no new positions
    gate: GateConfig = field(default_factory=GateConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    costs: CostConfig = field(default_factory=CostConfig)
    escalation: EscalationConfig = field(default_factory=EscalationConfig)
    decider: DeciderConfig = field(default_factory=DeciderConfig)

    def __post_init__(self) -> None:
        if self.market not in MARKETS:
            raise ValueError(f"market must be one of {MARKETS}, got {self.market!r}")
        for b in self.blackouts:
            if set(b) - {"start", "end", "label"} or not {"start", "end"} <= set(b):
                raise ValueError(f"blackout needs start and end (and optional label): {b}")
            if parse_utc(b["end"]) <= parse_utc(b["start"]):
                raise ValueError(f"blackout ends before it starts: {b}")

    def blackout_at(self, ts: int) -> Optional[str]:
        for b in self.blackouts:
            if parse_utc(b["start"]) <= ts < parse_utc(b["end"]):
                return b.get("label") or "event blackout"
        return None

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


# ---------------------------------------------------------------- stocks-in-play scanner
def _hhmm(s: str) -> int:
    h, m = s.split(":")
    if not (0 <= int(h) < 24 and 0 <= int(m) < 60):
        raise ValueError(f"bad time {s!r}")
    return int(h) * 60 + int(m)


@dataclass(frozen=True)
class ScannerConfig:
    """Every threshold, weight, toggle and schedule of the scanner. Percent fields are in percent
    (0.3 means 0.3%). Times are New York clock times "HH:MM"."""

    # Stage 1: universe filters
    min_price: float = 2.0
    max_price: float = 200.0
    min_dollar_vol: float = 20_000_000.0
    adv_days: int = 20
    max_daily_staleness_days: int = 5  # last daily bar older than this (calendar days): stale or delisted
    max_spread_pct: float = 0.3
    spread_missing: str = "fail"  # no quote available: "fail" or "pass" (logged as unknown either way)
    # Before the open, spreads are wide and often unquoted, so by default the pre-market list does
    # not filter on spread: the spread is checked when a trade would be placed (backtest: the
    # latest quote before the entry must be under max_spread_pct). A number here filters the
    # pre-market list with its own, usually wider, limit.
    premarket_max_spread_pct: Optional[float] = None
    atr_days: int = 14
    min_atr_pct: float = 1.5
    max_atr_pct: float = 12.0
    exclude_etf: bool = True
    exclude_leveraged_etf: bool = True
    exclude_otc: bool = True
    exclude_halted: bool = True
    halt_stale_min: int = 10  # regular session: no trades for this long counts as halted
    # Alpaca has no ETF flag, so funds are recognised by name. Approximate: extend the lists below,
    # or force a symbol either way with include_symbols / exclude_symbols.
    etf_name_patterns: List[str] = field(default_factory=lambda: [
        r"\bETF\b", r"\bETN\b", r"\bETP\b", r"\bFund\b", r"\biShares\b", r"\bSPDR\b", r"\bQQQ\b",
        r"\bProShares\b", r"\bDirexion\b", r"\bGraniteShares\b", r"\bVanEck\b", r"\bWisdomTree\b",
        r"\bGrayscale\b.*\bTrust\b", r"\bShares\b.*\bTrust\b", r"\bSelect Sector\b"])
    # Only checked on names that already look like funds: a leveraged or inverse fund.
    leveraged_name_patterns: List[str] = field(default_factory=lambda: [
        r"\b-?[1-5](\.\d+)?x\b", r"\bUltra(Pro|Short)?\b", r"\bLeveraged\b", r"\bInverse\b", r"\bBull\b",
        r"\bBear\b", r"\bShort\b(?![- ]Term)", r"\bDaily Target\b"])
    # With an exchange listing (Databento + Nasdaq symbol directory) the security name separates
    # common shares and ADRs from warrants, units, rights, preferreds and notes. A name that says
    # common/ordinary/depositary shares wins over the exclusions ("Preferred Bank Common Stock").
    common_name_patterns: List[str] = field(default_factory=lambda: [
        r"\bCommon (Stock|Shares)\b", r"\bOrdinary Shares?\b", r"\bAmerican Depositary\b", r"\bADS\b",
        r"\bClass [A-Z] (Common|Ordinary)\b"])
    non_common_name_patterns: List[str] = field(default_factory=lambda: [
        r"\bWarrants?\b", r"\bRights?\b", r"\bUnits?\b", r"\bPreferred\b", r"\bNotes?\b", r"\bDebentures?\b",
        r"\bDepositary Shares\b.*\bSeries\b", r"\bTest\b"])
    include_symbols: List[str] = field(default_factory=list)  # always considered (still filtered)
    exclude_symbols: List[str] = field(default_factory=list)  # never considered

    # Stage 2: pre-market ranking
    rvol_days: int = 20
    rvol_min_days: int = 10
    # Relative volume is unknown, not a huge ratio, when the usual volume in the same clock window
    # is below this many shares (thin pre-market history makes ratios of tiny numbers).
    rvol_min_baseline_volume: float = 10_000.0
    premarket_start: str = "04:00"
    premarket_scan_times: List[str] = field(default_factory=lambda: [
        "09:00", "09:05", "09:10", "09:15", "09:20", "09:25"])
    catalyst_lookback_hours: float = 24.0
    premarket_weights: Dict[str, float] = field(default_factory=lambda: {
        "gap": 0.5, "rvol": 0.4, "catalyst": 0.1})
    top_n: int = 15

    # Stage 3: intraday refresh
    refresh_min: int = 5
    intraday_end: str = "15:45"
    intraday_weights: Dict[str, float] = field(default_factory=lambda: {
        "change": 0.4, "rvol": 0.4, "gap": 0.1, "catalyst": 0.1})

    # Data
    bar_minutes: int = 5
    data_feed: str = "sip"
    data_lag_min: int = 15  # a scan at T uses only data timestamped before T - lag

    # Live trading cost control: how many watchlist names the decider scores each candle
    decide_top_n: int = 5

    # Audit log: "all" records every excluded symbol with its reason; "counts" only the totals
    log_exclusions: str = "all"

    PREMARKET_FEATURES = ("gap", "rvol", "catalyst")
    INTRADAY_FEATURES = ("change", "rvol", "gap", "catalyst")

    def __post_init__(self) -> None:
        import re

        if not 0 < self.min_price < self.max_price:
            raise ValueError("need 0 < min_price < max_price")
        if self.min_dollar_vol < 0 or not 0 < self.max_spread_pct < 100:
            raise ValueError("min_dollar_vol must be >= 0 and max_spread_pct in (0, 100)")
        if not 0 <= self.min_atr_pct < self.max_atr_pct:
            raise ValueError("need 0 <= min_atr_pct < max_atr_pct")
        if self.log_exclusions not in ("all", "counts"):
            raise ValueError("log_exclusions must be 'all' or 'counts'")
        if self.spread_missing not in ("fail", "pass"):
            raise ValueError("spread_missing must be 'fail' or 'pass'")
        for name in ("adv_days", "atr_days", "rvol_days", "rvol_min_days", "top_n", "refresh_min",
                     "bar_minutes", "decide_top_n", "max_daily_staleness_days"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1")
        if self.rvol_min_days > self.rvol_days:
            raise ValueError("rvol_min_days cannot exceed rvol_days")
        if self.data_lag_min < 0:
            raise ValueError("data_lag_min must be >= 0")
        if self.premarket_max_spread_pct is not None and self.premarket_max_spread_pct <= 0:
            raise ValueError("premarket_max_spread_pct must be > 0, or null to check spreads at entry")
        if self.rvol_min_baseline_volume < 0:
            raise ValueError("rvol_min_baseline_volume must be >= 0")
        if self.data_feed not in ("sip", "iex", "delayed_sip"):
            raise ValueError("data_feed must be sip, iex or delayed_sip")
        for t in [self.premarket_start, self.intraday_end, *self.premarket_scan_times]:
            _hhmm(t)
        if any(_hhmm(t) >= 9 * 60 + 30 or _hhmm(t) <= _hhmm(self.premarket_start)
               for t in self.premarket_scan_times):
            raise ValueError("premarket_scan_times must fall between premarket_start and 09:30")
        for label, weights, allowed in (("premarket_weights", self.premarket_weights, self.PREMARKET_FEATURES),
                                        ("intraday_weights", self.intraday_weights, self.INTRADAY_FEATURES)):
            bad = set(weights) - set(allowed)
            if bad:
                raise ValueError(f"{label}: unknown features {sorted(bad)}; allowed {allowed}")
            if any(w < 0 for w in weights.values()) or sum(weights.values()) <= 0:
                raise ValueError(f"{label}: weights must be >= 0 and not all zero")
        for p in [*self.etf_name_patterns, *self.leveraged_name_patterns]:
            re.compile(p)

    @classmethod
    def load(cls, path: str | Path | None) -> "ScannerConfig":
        if path is None:
            return cls()
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        known = {f.name for f in fields(cls)}
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"unknown scanner config keys: {sorted(unknown)}")
        return cls(**raw)

    def to_dict(self) -> dict:
        return asdict(self)

    def fingerprint(self) -> str:
        import hashlib

        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True).encode()).hexdigest()[:12]
