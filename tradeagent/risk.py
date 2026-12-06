"""Hard risk layer. Deterministic, checked before every order, never takes model input.

The only object the agent loop can send orders through is RiskGuardedBroker, so there is no
path around these checks. The kill switch latches: once tripped by drawdown it stays tripped
until an operator calls reset_kill_switch() (or deletes the state and restarts deliberately).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .broker import Broker, Fill, Order
from .config import RiskConfig
from .schema import RiskState


def utc_day(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d")


@dataclass
class RiskDecision:
    allowed: bool
    qty: float
    reason: str


@dataclass
class RiskLayer:
    cfg: RiskConfig
    run_dir: Path = field(default_factory=lambda: Path("."))
    peak_equity: float = 0.0
    day: str = ""
    day_start_equity: float = 0.0
    kill_latched: bool = False
    kill_reason: str = ""
    events: List[str] = field(default_factory=list)

    # ---- state updates (call once per candle with marked-to-market equity)
    def update(self, ts: int, equity: float) -> None:
        d = utc_day(ts)
        if d != self.day:
            self.day = d
            self.day_start_equity = equity
        self.peak_equity = max(self.peak_equity, equity)
        if self.drawdown(equity) >= self.cfg.max_drawdown and not self.kill_latched:
            self.kill_latched = True
            self.kill_reason = f"max drawdown {self.cfg.max_drawdown:.0%} hit at equity {equity:.2f}"
            self.events.append(f"{ts} KILL {self.kill_reason}")

    def drawdown(self, equity: float) -> float:
        return 1.0 - equity / self.peak_equity if self.peak_equity > 0 else 0.0

    def daily_loss(self, equity: float) -> float:
        return 1.0 - equity / self.day_start_equity if self.day_start_equity > 0 else 0.0

    def kill_file_present(self) -> bool:
        return (self.run_dir / self.cfg.kill_switch_file).exists()

    def killed(self) -> bool:
        return self.kill_latched or self.kill_file_present()

    def reset_kill_switch(self, operator_note: str) -> None:
        if not operator_note.strip():
            raise ValueError("an operator note is required to reset the kill switch")
        self.kill_latched = False
        self.kill_reason = ""
        self.events.append(f"RESET by operator: {operator_note}")

    def state(self, equity: float, snapshot_age_candles: Optional[int] = None) -> RiskState:
        if self.killed():
            return RiskState.HALT
        if self.daily_loss(equity) >= self.cfg.max_daily_loss:
            return RiskState.HALT
        if snapshot_age_candles is not None and snapshot_age_candles > self.cfg.max_snapshot_age_candles:
            return RiskState.HALT
        r = self.cfg.near_limit_ratio
        if self.drawdown(equity) >= r * self.cfg.max_drawdown or self.daily_loss(equity) >= r * self.cfg.max_daily_loss:
            return RiskState.NEAR_LIMIT
        return RiskState.SAFE

    # ---- the order check
    def check(
        self,
        order: Order,
        current_qty: float,
        mark: float,
        equity: float,
        gross_notional: float,
        snapshot_age_candles: Optional[int] = None,
    ) -> RiskDecision:
        new_qty = current_qty + order.qty
        reduces = abs(new_qty) < abs(current_qty) and (new_qty == 0 or (new_qty > 0) == (current_qty > 0))
        if reduces:
            return RiskDecision(True, order.qty, "reduce-only: always allowed")
        st = self.state(equity, snapshot_age_candles)
        if st != RiskState.SAFE:
            why = self.kill_reason or ("kill file present" if self.kill_file_present() else st.value)
            return RiskDecision(False, 0.0, f"no new risk: {why}")
        if equity <= 0 or mark <= 0:
            return RiskDecision(False, 0.0, "no equity or no price")

        # Clamp the resulting position to the per-symbol cap...
        cap_qty = self.cfg.max_position_frac * equity / mark
        target = max(-cap_qty, min(cap_qty, new_qty))
        # ...and the added exposure to the gross cap.
        added_notional = (abs(target) - abs(current_qty)) * mark
        room = self.cfg.max_gross_frac * equity - gross_notional
        if added_notional > room:
            if room <= 0:
                return RiskDecision(False, 0.0, "gross exposure cap reached")
            sign = 1 if target > 0 else -1
            target = sign * (abs(current_qty) + room / mark)
        qty = target - current_qty
        if abs(qty) < 1e-12:
            return RiskDecision(False, 0.0, "clamped to zero by position caps")
        reason = "ok" if abs(qty - order.qty) < 1e-12 else f"clamped from {order.qty:.8f} to {qty:.8f}"
        return RiskDecision(True, qty, reason)


@dataclass
class RiskGuardedBroker:
    """The only order path the agent gets. Every submit goes through RiskLayer.check."""

    broker: Broker
    risk: RiskLayer
    rejected: List[dict] = field(default_factory=list)

    def submit(
        self,
        order: Order,
        ts: int,
        mid: float,
        spread_bps: Optional[float],
        marks: Dict[str, float],
        snapshot_age_candles: Optional[int] = None,
    ) -> Optional[Fill]:
        equity = self.broker.equity(marks)
        pos = self.broker.position(order.symbol)
        verdict = self.risk.check(
            order, pos.qty, mid, equity, self.broker.gross_notional(marks), snapshot_age_candles
        )
        if not verdict.allowed:
            self.rejected.append({"ts": ts, "order": order.__dict__, "reason": verdict.reason})
            return None
        clamped = Order(order.symbol, verdict.qty, f"{order.reason} [{verdict.reason}]", order.setup)
        return self.broker.submit(clamped, ts, mid, spread_bps)

    def position(self, symbol: str):
        return self.broker.position(symbol)

    def equity(self, marks: Dict[str, float]) -> float:
        return self.broker.equity(marks)
