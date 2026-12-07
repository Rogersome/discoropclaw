"""The Alpaca paper broker against a fake Alpaca (no network): paper only, whole shares, fills,
rejections, partial fills and the forward test end to end."""
import json
from types import SimpleNamespace as NS

import pytest

from tradeagent.alpaca_broker import PAPER_BASE, AlpacaPaperBroker
from tradeagent.broker import Order


class FakeAlpaca:
    """Answers the paper trading API: account, positions, orders that fill after a poll."""

    def __init__(self, price=lambda sym: 10.0, reject=(), partial=(), cash=100_000.0):
        self.headers, self.calls = {}, []
        self.price, self.reject, self.partial = price, set(reject), set(partial)
        self.cash, self.pos, self.orders = cash, {}, {}

    def request(self, method, url, timeout=None, json=None, params=None):
        assert url.startswith(PAPER_BASE + "/v2/")
        path = url[len(PAPER_BASE):]
        self.calls.append((method, path, json))
        if path == "/v2/account":
            return resp({"status": "ACTIVE", "cash": str(self.cash), "equity": str(self.cash)})
        if path == "/v2/positions" and method == "GET":
            return resp([{"symbol": s, "qty": str(abs(q)), "side": "long" if q > 0 else "short",
                          "avg_entry_price": str(p)} for s, (q, p) in self.pos.items() if q])
        if path == "/v2/positions" and method == "DELETE":
            for s, (q, p) in list(self.pos.items()):
                self._fill(s, -q, self.price(s))
            return resp([])
        if path == "/v2/orders" and method == "POST":
            if json["symbol"] in self.reject:
                return resp({"message": "asset is not shortable"}, 422)
            oid = f"o{len(self.orders) + 1}"
            self.orders[oid] = {"id": oid, "status": "new", "json": json, "polls": 0}
            return resp({"id": oid, "status": "new"})
        if path.startswith("/v2/orders/") and method == "GET":
            o = self.orders[path.rsplit("/", 1)[1]]
            o["polls"] += 1
            qty = float(o["json"]["qty"]) * (1 if o["json"]["side"] == "buy" else -1)
            if o["json"]["symbol"] in self.partial:
                if o["status"] == "canceled":
                    return resp({"id": o["id"], "status": "canceled", "filled_qty": str(abs(qty) / 2),
                                 "filled_avg_price": str(self.price(o["json"]["symbol"]))})
                return resp({"id": o["id"], "status": "partially_filled", "filled_qty": str(abs(qty) / 2),
                             "filled_avg_price": str(self.price(o["json"]["symbol"]))})
            if o["polls"] >= 1 and o["status"] != "filled":
                o["status"] = "filled"
                self._fill(o["json"]["symbol"], qty, self.price(o["json"]["symbol"]))
            return resp({"id": o["id"], "status": o["status"], "filled_qty": str(abs(qty)),
                         "filled_avg_price": str(self.price(o["json"]["symbol"]))})
        if path.startswith("/v2/orders/") and method == "DELETE":
            o = self.orders[path.rsplit("/", 1)[1]]
            o["status"] = "canceled"
            q = float(o["json"]["qty"]) / 2 * (1 if o["json"]["side"] == "buy" else -1)
            self._fill(o["json"]["symbol"], q, self.price(o["json"]["symbol"]))
            return resp(None, 204)
        raise AssertionError(f"unexpected {method} {path}")

    def _fill(self, sym, qty, px):
        q, p = self.pos.get(sym, (0.0, 0.0))
        nq = q + qty
        self.pos[sym] = (nq, px if q == 0 else p)
        self.cash -= qty * px


def resp(body, status=200):
    raw = b"" if body is None else json.dumps(body).encode()
    return NS(status_code=status, content=raw, text=raw.decode(), json=lambda: body,
              raise_for_status=lambda: None if status < 400 else (_ for _ in ()).throw(RuntimeError(status)))


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("APCA_API_KEY_ID", "PKTEST1234")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "secret")


def broker(fake):
    return AlpacaPaperBroker(session=fake, log=lambda *_: None, sleep=lambda s: None)


def test_paper_only(monkeypatch):
    monkeypatch.setenv("APCA_API_KEY_ID", "AKLIVE123")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "secret")
    with pytest.raises(ValueError, match="LIVE"):
        broker(FakeAlpaca())
    monkeypatch.delenv("APCA_API_KEY_ID")
    with pytest.raises(ValueError, match="APCA_API_KEY_ID"):
        broker(FakeAlpaca())


def test_whole_shares_fills_and_the_mirror(keys):
    fake = FakeAlpaca(price=lambda s: 25.0)
    b = broker(fake)
    f = b.submit(Order("AAA", 12.7, "entry", "s"), 1000, 24.9, 5.0)
    posted = [c for c in fake.calls if c[0] == "POST"][-1][2]
    assert posted["qty"] == "12" and posted["side"] == "buy" and posted["type"] == "market"
    assert (f.qty, f.price, f.fee) == (12.0, 25.0, 0.0)
    assert b.position("AAA").qty == 12 and b.cash == 100_000 - 12 * 25.0
    b.refresh()
    assert b.position("AAA").qty == 12  # Alpaca agrees
    f = b.submit(Order("AAA", -12.0000001, "exit:target", "s"), 2000, 26.0, 5.0)
    assert f.qty == -12 and b.position("AAA").qty == 0
    assert b.submit(Order("BBB", 0.6, "entry", "s"), 3000, 10.0, 5.0) is None  # rounds to no shares
    assert not [c for c in fake.calls if c[0] == "POST" and c[2]["symbol"] == "BBB"]


def test_rejections_and_partial_fills(keys):
    fake = FakeAlpaca(reject={"HTB"}, partial={"SLOW"})
    b = broker(fake)
    assert b.submit(Order("HTB", -10, "entry", "s"), 1, 10.0, 5.0) is None
    assert b.rejected and "shortable" in b.rejected[0]["reason"]
    f = b.submit(Order("SLOW", 10, "entry", "s"), 2, 10.0, 5.0)  # times out: the rest is cancelled
    assert f.qty == 5 and ("DELETE", "/v2/orders/o1", None) in fake.calls


def test_close_all_and_leftovers(keys):
    fake = FakeAlpaca()
    fake.pos["OLD"] = (7.0, 9.0)
    b = broker(fake)
    assert b.close_all("left over") == ["OLD"] and b.position("OLD").qty == 0


def test_forward_test_trades_through_alpaca_paper(tmp_path, keys):
    """The forward test's day with orders sent to (a fake) Alpaca: same decisions, Alpaca's fills,
    nothing open after the day."""
    import csv

    from tradeagent.forward import ForwardSettings, ForwardTest
    from tradeagent.scanner import ny_ts

    from .test_forward import ACFG, DAY, SCFG, TEMPLATES, Clock, FakeFeed, FakeHistory, fake_scanner, price

    clock = Clock(ny_ts(DAY, "08:00"))
    fake = FakeAlpaca(price=lambda s: price(s, clock()))
    b = broker(fake)
    ft = ForwardTest(FakeHistory(), SCFG, ACFG, TEMPLATES, ForwardSettings(), tmp_path,
                     lambda sym, g: FakeFeed(clock, sym, g), log=lambda *_: None, scanner=fake_scanner([]), broker=b)
    ft.run(now=clock, sleep=clock.sleep, max_days=1)
    rows = list(csv.DictReader(open(tmp_path / "trades.csv", encoding="utf-8")))
    assert rows and all(r["symbol"] == "AAA" and r["direction"] == "long" for r in rows)
    posted = [c[2] for c in fake.calls if c[0] == "POST"]
    assert posted and all(p["symbol"] == "AAA" for p in posted)
    assert not any(q for q, _ in fake.pos.values())  # flat after the day
    assert not (tmp_path / "account.json").exists()  # Alpaca keeps the account


def test_busy_answers_are_retried(keys):
    fake = FakeAlpaca()
    b = broker(fake)
    real = fake.request
    busy = {"n": 2}

    def flaky(method, url, **kw):
        if method == "POST" and busy["n"]:
            busy["n"] -= 1
            return resp({"message": "rate limit exceeded"}, 429)
        return real(method, url, **kw)

    fake.request = flaky
    f = b.submit(Order("AAA", 5, "entry", "s"), 1, 10.0, 5.0)
    assert f is not None and f.qty == 5 and busy["n"] == 0
