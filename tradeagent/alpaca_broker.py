"""Orders to Alpaca's PAPER trading account: fake money, real order handling (Alpaca fills market
orders against the live market and reports the price). It implements the same Broker interface as
PaperBroker, so it sits behind RiskGuardedBroker like any broker: every order still passes the
risk layer and the kill switch first.

Paper only, by construction:
  - the endpoint is fixed to paper-api.alpaca.markets; there is no setting for another one
  - keys that look like live keys (Alpaca live key IDs start with "AK") are refused
Moving to a live account is a separate change, to be made only after the operator's review
(docs/SPEC.md, "Live gate").

Notes:
  - orders are market orders for whole shares (Alpaca allows no fractional short orders); a size
    that rounds to zero shares sends nothing
  - commissions are zero; the small regulatory fees on sales are not modelled
  - the bot assumes the paper account is its own: positions it did not open are closed at start
"""
from __future__ import annotations

import math
import os
import time
from typing import Callable, Dict, List, Optional

from .broker import Fill, Order, Position

PAPER_BASE = "https://paper-api.alpaca.markets"
DONE = ("filled", "canceled", "expired", "rejected", "done_for_day", "replaced", "stopped", "suspended")


class AlpacaRejected(RuntimeError):
    pass


class AlpacaPaperBroker:
    def __init__(self, session=None, poll_s: float = 0.5, fill_timeout_s: float = 20.0,
                 log: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep):
        key, secret = os.environ.get("APCA_API_KEY_ID", ""), os.environ.get("APCA_API_SECRET_KEY", "")
        if not key or not secret:
            raise ValueError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY (your Alpaca PAPER account's keys)")
        if key.upper().startswith("AK"):
            raise ValueError("these look like LIVE Alpaca keys (they start with AK): this broker is for the paper "
                             "account only. Use the keys from the paper dashboard (they start with PK).")
        if session is None:
            import requests

            session = requests.Session()
        session.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
        self.http, self.poll_s, self.fill_timeout_s, self.log, self.sleep = session, poll_s, fill_timeout_s, log, sleep
        self.positions: Dict[str, Position] = {}
        self.fills: List[Fill] = []
        self.cash = 0.0
        self.account_equity = 0.0
        self.rejected: List[dict] = []
        acct = self._req("GET", "/v2/account")
        if acct.get("trading_blocked") or acct.get("account_blocked") or acct.get("status") != "ACTIVE":
            raise ValueError(f"the Alpaca paper account cannot trade (status {acct.get('status')})")
        self.refresh()

    # ---------------------------------------------------------------- plumbing
    def _req(self, method: str, path: str, **kw):
        for attempt in range(4):  # the rate limit is shared with the data requests of other runs
            r = self.http.request(method, PAPER_BASE + path, timeout=15, **kw)
            if r.status_code not in (429, 500, 502, 503, 504) or attempt == 3:
                break
            self.sleep(min(2.0 ** attempt * 2, 15.0))
        if r.status_code in (401, 403) and path == "/v2/account":
            raise ValueError(f"Alpaca refused the keys (HTTP {r.status_code}): {r.text[:200]}")
        if r.status_code == 404:
            return None
        if r.status_code in (403, 422):  # an order Alpaca will not take (buying power, not shortable, ...)
            raise AlpacaRejected(r.text[:300])
        r.raise_for_status()
        return r.json() if r.content else None

    def refresh(self) -> None:
        """Cash and positions as Alpaca has them (the source of truth)."""
        acct = self._req("GET", "/v2/account")
        self.cash = float(acct["cash"])
        self.account_equity = float(acct.get("equity") or acct["cash"])
        mirror: Dict[str, Position] = {}
        for p in self._req("GET", "/v2/positions") or []:
            qty = float(p["qty"])
            if p.get("side") == "short" and qty > 0:
                qty = -qty
            mirror[p["symbol"]] = Position(qty, float(p["avg_entry_price"]))
        self.positions = mirror

    # ---------------------------------------------------------------- Broker interface
    def position(self, symbol: str) -> Position:
        return self.positions.setdefault(symbol, Position())

    def equity(self, marks: Dict[str, float]) -> float:
        return self.cash + sum(p.qty * marks.get(s, p.avg_price) for s, p in self.positions.items())

    def gross_notional(self, marks: Dict[str, float]) -> float:
        return sum(abs(p.qty) * marks.get(s, p.avg_price) for s, p in self.positions.items())

    def submit(self, order: Order, ts: int, mid: float, spread_bps: Optional[float]) -> Optional[Fill]:
        pos = self.position(order.symbol)
        closing = pos.qty != 0 and (pos.qty > 0) != (order.qty > 0) and abs(order.qty) >= abs(pos.qty) - 1e-9
        qty = -pos.qty if closing else math.copysign(math.floor(abs(order.qty)), order.qty)
        if qty == 0:
            return None
        cid = f"ta-{order.symbol}-{ts}-{order.reason.split(' ')[0]}"[:48]
        body = {"symbol": order.symbol, "qty": str(abs(int(qty)) if qty == int(qty) else abs(qty)),
                "side": "buy" if qty > 0 else "sell", "type": "market", "time_in_force": "day",
                "client_order_id": cid}
        try:
            o = self._req("POST", "/v2/orders", json=body)
        except AlpacaRejected as e:
            self.rejected.append({"ts": ts, "order": body, "reason": str(e)})
            self.log(f"  Alpaca refused {body['side']} {body['qty']} {order.symbol}: {e}")
            return None
        o = self._wait(o)
        filled = float(o.get("filled_qty") or 0)
        if filled <= 0:
            self.log(f"  Alpaca did not fill {body['side']} {body['qty']} {order.symbol} (status {o.get('status')})")
            return None
        price = float(o["filled_avg_price"])
        signed = math.copysign(filled, qty)
        self._apply(order.symbol, signed, price)
        fill = Fill(ts, order.symbol, signed, price, 0.0, mid, order.reason, order.setup)
        self.fills.append(fill)
        return fill

    def _wait(self, o: dict) -> dict:
        """Poll until the order is done; past the timeout cancel what is left and keep what filled."""
        deadline = self.fill_timeout_s
        waited = 0.0
        while o.get("status") not in DONE and waited < deadline:
            self.sleep(self.poll_s)
            waited += self.poll_s
            o = self._req("GET", f"/v2/orders/{o['id']}") or o
        if o.get("status") not in DONE:
            try:
                self._req("DELETE", f"/v2/orders/{o['id']}")
            except AlpacaRejected:
                pass
            o = self._req("GET", f"/v2/orders/{o['id']}") or o
        return o

    def _apply(self, symbol: str, qty: float, price: float) -> None:
        """The local mirror between refreshes, with PaperBroker's average-price rules."""
        pos = self.position(symbol)
        new_qty = pos.qty + qty
        if pos.qty == 0 or (pos.qty > 0) == (qty > 0):
            pos.avg_price = (pos.avg_price * abs(pos.qty) + price * abs(qty)) / abs(new_qty)
        elif abs(qty) > abs(pos.qty):
            pos.avg_price = price
        elif new_qty == 0:
            pos.avg_price = 0.0
        pos.qty = new_qty if abs(new_qty) > 1e-9 else 0.0
        self.cash -= qty * price

    # ---------------------------------------------------------------- housekeeping
    def close_all(self, why: str) -> List[str]:
        """Close every position and cancel open orders (Alpaca: DELETE /v2/positions)."""
        self.refresh()
        held = [s for s, p in self.positions.items() if p.qty]
        if held:
            self.log(f"  closing {', '.join(held)} on Alpaca's paper account ({why})")
            self._req("DELETE", "/v2/positions", params={"cancel_orders": "true"})
            self.sleep(2.0)
            self.refresh()
        return held
