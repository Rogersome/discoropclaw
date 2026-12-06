"""Databento source: real DBN records built offline (no network), a fake client, budget and cache."""
import datetime as dt
import io
from types import SimpleNamespace as NS

import pytest

db = pytest.importorskip("databento")
dbn = pytest.importorskip("databento_dbn")

from tradeagent.databento_source import (BudgetExceeded, DatabentoHistory, aggregate_minutes, bbo_rows,  # noqa: E402
                                         daily_from_rows, detect_splits, ohlcv_rows)
from tradeagent.config import parse_utc  # noqa: E402
from tradeagent.scanner import DailyBar, ny_ts  # noqa: E402

PX = 1_000_000_000  # DBN fixed-point scale


def ns(ts):
    return int(ts) * 10 ** 9


def store(schema, records, symbols):
    """A DBNStore exactly as the SDK would return it, built from records."""
    iid = {s: 1000 + i for i, s in enumerate(symbols)}
    d0, d1 = dt.date(2026, 1, 1), dt.date(2027, 1, 1)
    maps = [NS(raw_symbol=s, intervals=[NS(start_date=d0, end_date=d1, symbol=str(iid[s]))]) for s in symbols]
    meta = dbn.Metadata(dataset="EQUS.MINI", start=ns(1.7e9), stype_in=dbn.SType.RAW_SYMBOL,
                        stype_out=dbn.SType.INSTRUMENT_ID, schema=schema, symbols=list(symbols), end=ns(1.9e9),
                        mappings=maps)
    buf = io.BytesIO()
    buf.write(bytes(meta))
    for r in records(iid):
        buf.write(bytes(r))
    return db.DBNStore.from_bytes(buf.getvalue())


def ohlcv(rtype, rows):
    """rows: (symbol, ts_s, o, h, l, c, v)"""
    def make(iid):
        return [dbn.OHLCVMsg(rtype=rtype, publisher_id=1, instrument_id=iid[s], ts_event=ns(t), open=int(o * PX),
                             high=int(h * PX), low=int(lo * PX), close=int(c * PX), volume=int(v))
                for s, t, o, h, lo, c, v in rows]
    return make


def bbo(rows):
    def make(iid):
        return [dbn.BBOMsg(rtype=dbn.RType.BBO_1M, publisher_id=1, instrument_id=iid[s], ts_event=ns(t),
                           price=int(b * PX), size=1, side=dbn.Side.NONE, ts_recv=ns(t),
                           levels=dbn.BidAskPair(bid_px=int(b * PX), ask_px=int(a * PX), bid_sz=1, ask_sz=1,
                                                 bid_ct=1, ask_ct=1))
                for s, t, b, a in rows]
    return make


DATES = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]


def utc_midnight(d):
    return int(dt.datetime.fromisoformat(d).replace(tzinfo=dt.timezone.utc).timestamp())


class FakeClient:
    """Answers get_range from fixtures, prices every request, records calls."""

    def __init__(self, cost=0.5):
        self.cost, self.calls, self.cost_calls = cost, [], 0
        daily = [(s, utc_midnight(d), 10, 11, 9, 10 + i * 0.1, 1e6) for s in ("SPY", "AAA", "OLD") for i, d in enumerate(DATES)
                 if not (s == "OLD" and d > "2026-12-02")]
        self.fixtures = {
            "ohlcv-1d": store(dbn.Schema.OHLCV_1D, ohlcv(dbn.RType.OHLCV_1D, daily), ["SPY", "AAA", "OLD"]),
            # SPY hourly: Dec 3 is a half day (nothing after 13:00)
            "ohlcv-1h": store(dbn.Schema.OHLCV_1H, ohlcv(dbn.RType.OHLCV_1H, [
                ("SPY", ny_ts(d, f"{h:02d}:00"), 1, 1, 1, 1, 0 if (d == "2026-12-03" and h >= 13) else 1000)
                for d in DATES for h in range(10, 16)]), ["SPY"]),
            "ohlcv-1m": store(dbn.Schema.OHLCV_1M, ohlcv(dbn.RType.OHLCV_1M, [
                ("AAA", ny_ts("2026-12-04", "09:30") + 60 * i, 10 + i, 10.5 + i, 9.5 + i, 10.2 + i, 100) for i in range(7)
            ] + [("AAA", ny_ts("2026-12-04", "08:00"), 9.9, 9.9, 9.9, 9.9, 50)]), ["AAA"]),
            "bbo-1m": store(dbn.Schema.BBO_1M, bbo([
                ("AAA", ny_ts("2026-12-04", "09:08"), 10.00, 10.02),
                ("AAA", ny_ts("2026-12-04", "09:09"), 10.01, 10.02),
                ("AAA", ny_ts("2026-12-04", "09:10"), 1.00, 99.0)]), ["AAA"]),  # at the cutoff: must be ignored
        }
        import pandas as pd
        self.definitions = pd.DataFrame({"raw_symbol": ["SPY", "AAA", "OLD"], "cfi": ["CEOGEU", "ESVUFR", "ESVUFR"],
                                         "security_type": ["", "", ""], "exchange": ["ARCX", "XNAS", "XNYS"]})
        self.timeseries = NS(get_range=self._get_range)
        self.available_end = "2026-12-05T00:00:00+00:00"  # like EQUS.SUMMARY on a weekend: through Friday
        self.metadata = NS(get_cost=self._get_cost, get_dataset_range=self._range,
                           list_schemas=lambda ds: ["ohlcv-1d", "ohlcv-1m", "ohlcv-1h", "bbo-1m", "definition"])

    def _range(self, dataset):
        return {"start": "2026-01-01T00:00:00+00:00", "end": self.available_end,
                "schema": {"ohlcv-1d": {"start": "2026-01-01T00:00:00+00:00", "end": self.available_end}}}

    def _get_cost(self, **p):
        self.cost_calls += 1
        return self.cost

    def _get_range(self, **p):
        self.calls.append(p)
        if parse_utc(p["end"]) > parse_utc(self.available_end):
            raise RuntimeError("422 data_end_after_available_end")  # what Databento does
        if p["schema"] == "definition":
            return NS(to_df=lambda: self.definitions)
        return self.fixtures[p["schema"]]


def provider(tmp_path, **kw):
    return DatabentoHistory(tmp_path / "cache", client=kw.pop("client", None) or FakeClient(), log=lambda *_: None,
                            reference_client=None, **kw)


def test_rows_from_real_dbn_records():
    c = FakeClient()
    rows = ohlcv_rows(c.fixtures["ohlcv-1m"].to_df())
    assert rows[0][0] == "AAA" and isinstance(rows[0][1], int)
    assert any(r[1] == ny_ts("2026-12-04", "09:30") and r[2] == pytest.approx(10.0) for r in rows)
    q = bbo_rows(c.fixtures["bbo-1m"].to_df())
    assert q[0] == ["AAA", ny_ts("2026-12-04", "09:08"), pytest.approx(10.0), pytest.approx(10.02)]


def test_aggregate_minutes_and_daily_dates():
    t = ny_ts("2026-12-04", "09:30")
    rows = [["A", t + 60 * i, 10 + i, 11 + i, 9 + i, 10.5 + i, 100] for i in range(7)]
    five = aggregate_minutes(rows, 5)["A"]
    assert [c.ts_open for c in five] == [t, t + 300]
    assert (five[0].open, five[0].high, five[0].low, five[0].close, five[0].volume) == (10, 15, 9, 14.5, 500)
    d = daily_from_rows([["A", utc_midnight("2026-12-04"), 1, 2, 0.5, 1.5, 10]])["A"][0]
    assert d.date == "2026-12-04" and d.available_ts == ny_ts("2026-12-04", "20:00")


def test_detect_splits_from_prices():
    bars = [DailyBar("2026-06-01", 100, 101, 99, 100, 1, 0), DailyBar("2026-06-02", 50.3, 51, 49, 50, 1, 0),
            DailyBar("2026-06-03", 50, 51, 49, 50, 1, 0), DailyBar("2026-06-04", 10.1, 10.2, 9.9, 10, 1, 0)]
    assert detect_splits(bars) == ["2026-06-02", "2026-06-04"]  # 2:1, then 5:1


def test_sessions_universe_and_cfi(tmp_path):
    p = provider(tmp_path)
    s = p.sessions("2026-11-30", "2026-12-04")
    assert [x.date for x in s] == DATES
    assert {x.date: x.close for x in s}["2026-12-03"] == "13:00" and s[0].close == "16:00"
    assets = {a.symbol: a for a in p.assets()}
    assert assets["OLD"].status == "inactive" and assets["AAA"].status == "active"  # point-in-time membership
    assert assets["SPY"].cfi == "CEOGEU" and assets["AAA"].cfi == "ESVUFR"
    assert p.point_in_time_universe


def test_day_data_quotes_and_cutoff(tmp_path):
    p = provider(tmp_path)
    p.sessions("2026-11-30", "2026-12-04")
    dd = p.day_data(["AAA"], "2026-12-04")["AAA"]
    assert dd.bars[0].ts_open == ny_ts("2026-12-04", "08:00")  # pre-market kept
    assert dd.candles15 and dd.candles15[0].ts_open == ny_ts("2026-12-04", "09:30")
    assert dd.profile[-1] == pytest.approx(750)
    q = p.quotes_before(["AAA", "ZZZ"], ny_ts("2026-12-04", "09:10"))
    assert (q["AAA"].bid, q["AAA"].ask) == (pytest.approx(10.01), pytest.approx(10.02)) and q["ZZZ"] is None


def test_budget_stops_before_downloading_and_cache_is_free(tmp_path):
    c = FakeClient(cost=15.0)
    p = provider(tmp_path, client=c, max_cost=20.0)
    with pytest.raises(BudgetExceeded, match="above the \\$20.00 limit"):
        p.sessions("2026-11-30", "2026-12-04")  # daily bars: $15; hourly bars would make it $30
    assert any(x["schema"] == "ohlcv-1d" for x in c.calls)
    assert not any(x["schema"] == "ohlcv-1h" for x in c.calls)  # stopped before paying for it
    assert p.estimated_cost == 15.0
    # a fresh provider on the same cache: the daily bars cost nothing the second time
    c2 = FakeClient(cost=15.0)
    p2 = provider(tmp_path, client=c2, max_cost=20.0)
    p2._load_daily("2026-11-30", "2026-12-04")
    assert not any(x["schema"] == "ohlcv-1d" for x in c2.calls) and p2.estimated_cost == 0


def test_splits_fall_back_to_prices_and_check(tmp_path):
    p = provider(tmp_path)
    p.sessions("2026-11-30", "2026-12-04")
    assert p.splits(["AAA"], "2026-11-30", "2026-12-04") == {}
    assert any("detected from prices" in n for n in p.notes)
    lines = p.check()
    assert all("all needed schemas available" in line for line in lines)
    assert all("published through 2026-12-05T00:00:00Z" in line for line in lines)


def test_requests_are_trimmed_to_the_published_range(tmp_path):
    """Asking for data through Saturday must not fail: Databento has published only through Friday."""
    c = FakeClient()
    p = provider(tmp_path, client=c)
    s = p.sessions("2026-11-30", "2026-12-05")  # 'yesterday' on a Sunday
    assert [x.date for x in s][-1] == "2026-12-04"
    daily_call = next(x for x in c.calls if x["schema"] == "ohlcv-1d")
    assert daily_call["end"] == "2026-12-05T00:00:00Z"
    p.day_data(["AAA"], "2026-12-04")  # Friday's 04:00-20:00 New York window ends after 00:00 UTC: trimmed
    minute_call = next(x for x in c.calls if x["schema"] == "ohlcv-1m")
    assert minute_call["end"] == "2026-12-05T00:00:00Z"
    assert not any(path.name for path in (tmp_path / "cache" / "minute").glob("*.json.gz"))  # trimmed: not cached
