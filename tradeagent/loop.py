"""The per-candle loop: snapshot -> manage open bracket -> decide -> gate -> (escalate) -> risk -> fill.

One Agent trades one symbol. At most one bracket (position) is open per symbol; when several
setups would fire on the same candle, the first in config order wins.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Optional, Sequence

from .broker import Order
from .config import AgentConfig
from .decider import Decider, DeciderError
from .escalation import EscalationContext, Escalator
from .journal import Journal
from .policy import Calibrator, evaluate_entry, position_needs_review
from .risk import RiskGuardedBroker, utc_day
from .schema import Direction, JevDecision, SetupSpec
from .state_engine import (BookSnapshot, Candle, NotEnoughData, PortfolioView, Snapshot, Trade,
                           build_snapshot)


@dataclass
class Bracket:
    setup: str
    direction: Direction
    entry_ts: int
    entry_px: float
    tp: float
    sl: float
    expiry_ts: int


@dataclass
class Agent:
    cfg: AgentConfig
    symbol: str
    setups: Sequence[SetupSpec]
    decider: Decider
    broker: RiskGuardedBroker
    escalator: Escalator
    journal: Journal
    calibrator: Calibrator = field(default_factory=Calibrator)
    bracket: Optional[Bracket] = None
    candle_index: int = 0
    last_exit_ts: Optional[int] = None
    journaled_candle_ts: Optional[int] = None

    def __post_init__(self):
        self.setups = [s for s in self.setups if s.enabled and s.symbol == self.symbol]

    # ------------------------------------------------------------------ helpers
    def _portfolio(self, price: float) -> PortfolioView:
        marks = {self.symbol: price}
        b = self.broker.broker
        pos = b.position(self.symbol)
        risk = self.broker.risk
        eq = b.equity(marks)
        return PortfolioView(
            equity=eq,
            peak_equity=max(risk.peak_equity, eq),
            day_start_equity=risk.day_start_equity or eq,
            position_notional=pos.qty * price,
            unrealized_pnl=pos.qty * (price - pos.avg_price) if pos.qty else 0.0,
        )

    def _submit(self, qty: float, reason: str, setup: str, now: int, mid: float,
                spread_bps: Optional[float], age: Optional[int]):
        fill = self.broker.submit(Order(self.symbol, qty, reason, setup), now, mid, spread_bps,
                                  {self.symbol: mid}, age)
        if fill is not None:
            self.journal.write("fills", asdict(fill))
        return fill

    def _close_bracket(self, now: int, px: float, why: str, spread_bps: Optional[float]) -> None:
        pos = self.broker.position(self.symbol)
        if pos.qty == 0 or self.bracket is None:
            self.bracket = None
            return
        b = self.bracket
        self.last_exit_ts = now
        fill = self._submit(-pos.qty, f"exit:{why}", b.setup, now, px, spread_bps, None)
        if fill is not None:
            sign = 1 if b.direction == Direction.LONG else -1
            self.journal.write("trades", {
                "setup": b.setup, "direction": b.direction.value, "entry_ts": b.entry_ts,
                "entry_px": b.entry_px, "exit_ts": now, "exit_px": fill.price, "exit": why,
                "ret": sign * (fill.price / b.entry_px - 1.0),
            })
        if self.broker.position(self.symbol).qty == 0:
            self.bracket = None

    def _check_barriers(self, candles: Sequence[Candle], now: int, spread_bps: Optional[float]) -> None:
        b = self.bracket
        if b is None:
            return
        for c in sorted(candles, key=lambda c: c.ts_open):
            if c.ts_open < b.entry_ts or c.ts_close > now:
                continue
            if b.direction == Direction.LONG:
                if c.low <= b.sl:  # stop checked first: if both hit inside one candle, assume the worse
                    self._close_bracket(c.ts_close, min(c.open, b.sl), "stop", spread_bps)
                elif c.high >= b.tp:
                    self._close_bracket(c.ts_close, b.tp, "target", spread_bps)
            else:
                if c.high >= b.sl:
                    self._close_bracket(c.ts_close, max(c.open, b.sl), "stop", spread_bps)
                elif c.low <= b.tp:
                    self._close_bracket(c.ts_close, b.tp, "target", spread_bps)
            if self.bracket is None:
                return
            if c.ts_close >= b.expiry_ts:
                self._close_bracket(c.ts_close, c.close, "time", spread_bps)
                return

    # ------------------------------------------------------------------ main step
    def on_candle(self, now: int, candles: Sequence[Candle], book: Optional[BookSnapshot] = None,
                  trades: Sequence[Trade] = ()) -> dict:
        """One decision cycle. Every cycle is also journaled as a "steps" record for the dashboard."""
        rec = self._step(now, candles, book, trades)
        pos = self.broker.position(self.symbol)
        b = self.bracket
        rec.update(
            candle_index=self.candle_index,
            position_qty=pos.qty,
            position_avg_price=pos.avg_price,
            bracket=None if b is None else {**asdict(b), "direction": b.direction.value},
            kill_latched=self.broker.risk.kill_latched,
            kill_reason=self.broker.risk.kill_reason,
            kill_file=self.broker.risk.kill_file_present(),
            granularity_s=self.cfg.granularity_s,
        )
        self.journal.write("steps", rec)
        return rec

    def _journal_new_candles(self, candles: Sequence[Candle], now: int) -> None:
        for c in sorted((c for c in candles if c.ts_close <= now), key=lambda c: c.ts_close):
            if self.journaled_candle_ts is None or c.ts_close > self.journaled_candle_ts:
                self.journal.write("candles", {"ts_close": c.ts_close, "ts_open": c.ts_open, "open": c.open,
                                               "high": c.high, "low": c.low, "close": c.close,
                                               "volume": c.volume})
                self.journaled_candle_ts = c.ts_close

    def _step(self, now: int, candles: Sequence[Candle], book: Optional[BookSnapshot],
              trades: Sequence[Trade]) -> dict:
        self.candle_index += 1
        rec: dict = {"t": now, "symbol": self.symbol}
        last_px = max((c for c in candles if c.ts_close <= now), key=lambda c: c.ts_close).close
        # Barriers first, using only candles that have closed: protects open risk even if the
        # snapshot or the decider fails below.
        self._check_barriers(candles, now, None)

        try:
            snap = build_snapshot(now, self.symbol, candles, self._portfolio(last_px), book, trades,
                                  self.cfg.granularity_s)
        except NotEnoughData as e:
            rec["skip"] = str(e)
            return rec
        price, spread = snap.price, snap.spread_bps
        equity = self.broker.equity({self.symbol: price})
        self.broker.risk.update(now, equity)
        age = int((now - snap.last_close_ts) // self.cfg.granularity_s)
        det_risk = self.broker.risk.state(equity, age)
        rec.update(price=price, equity=equity, det_risk=det_risk.value, tokens=snap.approx_tokens(),
                   snapshot=snap.render(), last_close_ts=snap.last_close_ts,
                   peak_equity=self.broker.risk.peak_equity,
                   day_start_equity=self.broker.risk.day_start_equity)
        self._journal_new_candles(candles, now)

        try:
            decisions = self.decider.decide(snap, self.setups)
        except DeciderError as e:
            rec["decider_error"] = str(e)
            self.journal.write("errors", {"t": now, "error": str(e)})
            return rec
        by_name = {d.setup: d for d in decisions}
        day = utc_day(now)

        # open position: does it need a second opinion?
        if self.bracket is not None and self.bracket.setup in by_name:
            d = by_name[self.bracket.setup]
            why = position_needs_review(d, self.bracket.direction, self.cfg.gate, self.calibrator)
            if why:
                setup = next(s for s in self.setups if s.name == self.bracket.setup)
                v = self.escalator.review(self._ctx("position", setup, snap, d, "hold open bracket", why),
                                          self.candle_index, day)
                rec["position_review"] = v.model_dump()
                self.journal.write("escalations", {"t": now, "setup": setup.name, "kind": "position",
                                                   "reason": why, "verdict": v.model_dump()})
                pos = self.broker.position(self.symbol)
                if v.action == "veto":
                    self._close_bracket(now, price, "brain_exit", spread)
                elif v.action == "reduce" and pos.qty:
                    self._submit(-pos.qty * (1 - v.size_multiplier), "brain_reduce", setup.name, now,
                                 price, spread, age)

        gates = []
        for setup in self.setups:
            d = by_name.get(setup.name)
            if d is None:
                continue
            g = evaluate_entry(d, setup, det_risk, snap.sig1, spread, self.cfg.gate, self.cfg.costs,
                               self.calibrator)
            entry = {"t": now, "setup": setup.name, "price": price, "sig1": snap.sig1,
                     "horizon": setup.horizon_candles, "barrier_k": setup.barrier_k,
                     "raw_direction_probs": d.direction_probs,
                     "cal_direction_probs": self.calibrator.direction_probs(d.direction_probs),
                     "decision": d.model_dump(mode="json"), "gate": asdict(g)}
            reentry_blocked = self.last_exit_ts is not None and self.last_exit_ts >= snap.last_close_ts
            if g.fire and self.bracket is None and reentry_blocked:
                entry["skipped"] = "position closed on this candle; no re-entry until the next one"
            elif g.fire and self.bracket is None:
                # Cap first, then let the brain shrink: a multiplier applied to an uncapped Kelly
                # size would be clamped straight back to the cap and have no effect.
                frac = min(g.notional_frac, self.cfg.risk.max_position_frac)
                entry["size"] = {"quarter_kelly_frac": g.notional_frac, "frac": frac,
                                 "cap_binding": g.notional_frac > frac}
                mult = 1.0
                if g.escalate:
                    proposal = (f"open {g.direction.value}, notional {frac:.3f} x equity "
                                f"(quarter Kelly {g.notional_frac:.3f}, capped), bracket +-{g.barrier:.4%}")
                    v = self.escalator.review(self._ctx("entry", setup, snap, d, proposal, g.escalate_reason),
                                              self.candle_index, day)
                    entry["escalation"] = v.model_dump()
                    self.journal.write("escalations", {"t": now, "setup": setup.name, "kind": "entry",
                                                       "reason": g.escalate_reason, "verdict": v.model_dump()})
                    mult = v.size_multiplier
                if mult > 0:
                    sign = 1 if g.direction == Direction.LONG else -1
                    qty = sign * frac * mult * equity / price
                    fill = self._submit(qty, "entry", setup.name, now, price, spread, age)
                    entry["fill"] = asdict(fill) if fill else None
                    if fill is not None:
                        # Anchor on the decision candle's close, not wall-clock `now`: live, `now`
                        # is a few seconds later, and the next candle opens at that close.
                        anchor = snap.last_close_ts
                        self.bracket = Bracket(
                            setup=setup.name, direction=g.direction, entry_ts=anchor, entry_px=fill.price,
                            tp=price * math.exp(sign * g.barrier), sl=price * math.exp(-sign * g.barrier),
                            expiry_ts=anchor + setup.horizon_candles * self.cfg.granularity_s,
                        )
            self.journal.write("decisions", entry)
            gates.append({"setup": setup.name, "fire": g.fire, "reasons": g.reasons})
        rec["gates"] = gates
        rec["rejected_orders"] = len(self.broker.rejected)
        return rec

    def _ctx(self, kind, setup: SetupSpec, snap: Snapshot, d: JevDecision, proposal: str, why: str):
        return EscalationContext(kind=kind, setup_name=setup.name, thesis=setup.thesis,
                                 invalidation=setup.invalidation, snapshot_text=snap.render(),
                                 decision_json=d.model_dump_json(), proposal=proposal, reason=why)

