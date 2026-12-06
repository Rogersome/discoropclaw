"""Paper broker: market orders filled at mid +/- half spread +/- slippage, with taker fees.

There is deliberately no live exchange implementation here. See docs/SPEC.md, "Live gate".
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Protocol

from .config import CostConfig


@dataclass(frozen=True)
class Order:
    symbol: str
    qty: float  # signed base units: + buy, - sell
    reason: str
    setup: str = ""


@dataclass(frozen=True)
class Fill:
    ts: int
    symbol: str
    qty: float
    price: float
    fee: float
    mid: float
    reason: str
    setup: str


@dataclass
class Position:
    qty: float = 0.0
    avg_price: float = 0.0


class Broker(Protocol):
    def submit(self, order: Order, ts: int, mid: float, spread_bps: Optional[float]) -> Optional[Fill]: ...
    def position(self, symbol: str) -> Position: ...
    def equity(self, marks: Dict[str, float]) -> float: ...
    def gross_notional(self, marks: Dict[str, float]) -> float: ...


@dataclass
class PaperBroker:
    cash: float
    costs: CostConfig = field(default_factory=CostConfig)
    positions: Dict[str, Position] = field(default_factory=dict)
    fills: List[Fill] = field(default_factory=list)
    realized_pnl: float = 0.0
    fees_paid: float = 0.0

    def position(self, symbol: str) -> Position:
        return self.positions.setdefault(symbol, Position())

    def submit(self, order: Order, ts: int, mid: float, spread_bps: Optional[float]) -> Optional[Fill]:
        if order.qty == 0 or mid <= 0:
            return None
        half_spread = (spread_bps or 0.0) / 2 / 1e4
        slip = self.costs.slippage_bps / 1e4
        side = 1 if order.qty > 0 else -1
        price = mid * (1 + side * (half_spread + slip))
        fee = abs(order.qty) * price * self.costs.taker_fee_bps / 1e4

        pos = self.position(order.symbol)
        new_qty = pos.qty + order.qty
        if pos.qty == 0 or (pos.qty > 0) == (order.qty > 0):
            # opening or adding
            pos.avg_price = (pos.avg_price * abs(pos.qty) + price * abs(order.qty)) / abs(new_qty)
        else:
            closed = min(abs(order.qty), abs(pos.qty))
            self.realized_pnl += closed * (price - pos.avg_price) * (1 if pos.qty > 0 else -1)
            if abs(order.qty) > abs(pos.qty):  # flipped through zero
                pos.avg_price = price
            elif new_qty == 0:
                pos.avg_price = 0.0
        pos.qty = new_qty if abs(new_qty) > 1e-12 else 0.0
        self.cash -= order.qty * price + fee
        self.fees_paid += fee
        fill = Fill(ts, order.symbol, order.qty, price, fee, mid, order.reason, order.setup)
        self.fills.append(fill)
        return fill

    def equity(self, marks: Dict[str, float]) -> float:
        return self.cash + sum(p.qty * marks.get(s, p.avg_price) for s, p in self.positions.items())

    def gross_notional(self, marks: Dict[str, float]) -> float:
        return sum(abs(p.qty) * marks.get(s, p.avg_price) for s, p in self.positions.items())

    def unrealized(self, marks: Dict[str, float]) -> float:
        return sum(p.qty * (marks.get(s, p.avg_price) - p.avg_price) for s, p in self.positions.items())
