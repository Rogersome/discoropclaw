"""Stocks-in-play scanner: filters, measurements, scoring, schedule, audit log and no look-ahead."""
import dataclasses
import datetime as dt
import json

import pytest

from tradeagent.config import ScannerConfig
from tradeagent.scanner import (AssetInfo, DailyBar, NewsItem, Quote, TickerData, atr_pct, avg_dollar_volume,
                                bias, classify_asset, filter_asset_type, filter_atr, filter_dollar_volume,
                                filter_history,
                                filter_halted, filter_price, filter_spread, filter_symbol_lists, ny_date,
                                ny_minute, ny_ts, percentile_ranks, run_scan, scan_record, scan_schedule,
                                score_candidates, spread_pct, time_of_day_rvol, truncate, volume_profile)
from tradeagent.state_engine import Candle

SCAN_DATE = "2026-12-04"  # a Friday; New York is UTC-5
CFG = ScannerConfig()


def weekdays_before(date: str, n: int):
    d = dt.date.fromisoformat(date)
    out = []
    while len(out) < n:
        d -= dt.timedelta(days=1)
        if d.weekday() < 5:
            out.append(d.isoformat())
    return sorted(out)


def day_bars(date, price, pm_vol, reg_vol, post_vol=0.0, bm=5, pm_move=0.0):
    """5-minute bars for one session: pre-market (04:00-09:30), regular, post-market (16:00-20:00)."""
    out = []
    t = ny_ts(date, "04:00")
    end = ny_ts(date, "20:00")
    while t < end:
        m = ny_minute(t)
        if m < 570:
            v, px = pm_vol, price * (1 + pm_move)
        elif m < 960:
            v, px = reg_vol, price * (1 + pm_move)
        else:
            v, px = post_vol, price * (1 + pm_move)
        out.append(Candle(t, t + bm * 60, px, px * 1.001, px * 0.999, px, v))
        t += bm * 60
    return out


def make_stock(sym, price=50.0, daily_dollar=60e6, rng_pct=4.0, name="Acme Corp", exchange="NASDAQ",
               pm_vol=1000.0, reg_vol=20000.0, today_pm_vol=None, today_move=0.0, days=25, news=(),
               quotes=None, split_dates=(), tradable=True, post_vol=0.0):
    dates = weekdays_before(SCAN_DATE, days)
    daily = []
    for d in dates:
        h, lo = price * (1 + rng_pct / 200), price * (1 - rng_pct / 200)
        daily.append(DailyBar(d, price, h, lo, price, daily_dollar / price, ny_ts(d, "20:00")))
    bars = []
    for d in dates[-21:]:
        bars += day_bars(d, price, pm_vol, reg_vol, post_vol)
    bars += day_bars(SCAN_DATE, price, pm_vol if today_pm_vol is None else today_pm_vol, reg_vol, post_vol,
                     pm_move=today_move)
    if quotes is None:
        quotes = (Quote(ny_ts(SCAN_DATE, "08:00"), price * 0.9995, price * 1.0005),)
    return TickerData(AssetInfo(sym, name, exchange, "active", tradable), tuple(daily), tuple(bars),
                      tuple(quotes), tuple(news), tuple(split_dates), has_news_source=True)


AS_OF = ny_ts(SCAN_DATE, "09:25")


# ------------------------------------------------------------------ time helpers
def test_new_york_time_helpers_handle_daylight_saving():
    assert ny_ts("2026-12-04", "09:30") == int(dt.datetime(2026, 12, 4, 14, 30, tzinfo=dt.timezone.utc).timestamp())
    assert ny_ts("2026-07-06", "09:30") == int(dt.datetime(2026, 7, 6, 13, 30, tzinfo=dt.timezone.utc).timestamp())
    t = ny_ts("2026-03-09", "09:31") + 30  # first weekday after the March switch
    assert ny_date(t) == "2026-03-09" and ny_minute(t) == pytest.approx(9 * 60 + 31.5)


# ------------------------------------------------------------------ measurements
def test_avg_dollar_volume_atr_and_spread_math():
    bars = [DailyBar(f"2026-11-{i:02d}", 10, 11, 9, 10 + i % 2, 1000, 0) for i in range(1, 6)]
    assert avg_dollar_volume(bars, 2) == pytest.approx(((10 + 4 % 2) * 1000 + (10 + 5 % 2) * 1000) / 2)
    assert avg_dollar_volume(bars, 6) is None
    # true ranges: high-low = 2 every day; last close 11 -> 2/11
    assert atr_pct(bars, 3) == pytest.approx(2 / 11 * 100)
    assert atr_pct(bars, 5) is None  # only 4 true ranges from 5 bars
    gap = [DailyBar("2026-11-01", 10, 10, 10, 10, 1, 0), DailyBar("2026-11-02", 5, 5.1, 4.9, 5, 1, 0)]
    assert atr_pct(gap, 1) == pytest.approx(5.1 / 5 * 100)  # |low - prev close| dominates
    assert atr_pct(gap, 1, split_dates=["2026-11-02"]) is None  # 2:1 split day is skipped
    assert spread_pct([Quote(1, 99.9, 100.1), Quote(2, 0, 0)]) == pytest.approx(0.2)
    assert spread_pct([]) is None


# ------------------------------------------------------------------ filters
@pytest.mark.parametrize("price,ok", [(2.0, True), (200.0, True), (1.99, False), (200.01, False), (None, False)])
def test_filter_price(price, ok):
    assert filter_price(price, CFG).passed is ok


@pytest.mark.parametrize("adv,ok", [(20e6, True), (19.9e6, False), (None, False)])
def test_filter_dollar_volume(adv, ok):
    assert filter_dollar_volume(adv, CFG).passed is ok


@pytest.mark.parametrize("atr,ok", [(1.5, True), (12.0, True), (1.49, False), (12.1, False), (None, False)])
def test_filter_atr(atr, ok):
    assert filter_atr(atr, CFG).passed is ok


@pytest.mark.parametrize("spread,missing,ok", [(0.3, "fail", True), (0.31, "fail", False), (None, "fail", False),
                                               (None, "pass", True)])
def test_filter_spread(spread, missing, ok):
    r = filter_spread(spread, dataclasses.replace(CFG, spread_missing=missing))
    assert r.passed is ok
    if spread is None:
        assert "unknown" in r.reason


@pytest.mark.parametrize("name,etf,lev", [
    ("SPDR S&P 500 ETF Trust", True, False),
    ("Invesco QQQ Trust, Series 1", True, False),
    ("Direxion Daily Semiconductor Bull 3X Shares", True, True),
    ("ProShares UltraPro QQQ", True, True),
    ("T-Rex 2X Long NVIDIA Daily Target ETF", True, True),
    ("Grayscale Bitcoin Trust ETF", True, False),
    ("Northern Trust Corporation", False, False),
    ("Ultra Clean Holdings, Inc.", False, False),
    ("Invesco Ltd.", False, False),
    ("NVIDIA Corporation", False, False),
])
def test_etf_classification_by_name(name, etf, lev):
    k = classify_asset(AssetInfo("X", name, "NASDAQ"), CFG)
    assert (k["etf"], k["leveraged_etf"]) == (etf, lev)


def test_filter_asset_type_toggles_and_overrides():
    etf = AssetInfo("SPY", "SPDR S&P 500 ETF Trust", "ARCA")
    lev = AssetInfo("SOXL", "Direxion Daily Semiconductor Bull 3X Shares", "ARCA")
    otc = AssetInfo("ABCD", "Some Company", "OTC")
    assert not filter_asset_type(etf, CFG).passed
    assert filter_asset_type(etf, dataclasses.replace(CFG, exclude_etf=False)).passed
    keep_lev = dataclasses.replace(CFG, exclude_etf=False, exclude_leveraged_etf=True)
    assert not filter_asset_type(lev, keep_lev).passed and "leveraged" in filter_asset_type(lev, keep_lev).reason
    assert not filter_asset_type(otc, CFG).passed
    assert filter_asset_type(otc, dataclasses.replace(CFG, exclude_otc=False)).passed
    assert filter_asset_type(etf, dataclasses.replace(CFG, include_symbols=["SPY"])).passed
    assert not filter_symbol_lists(etf, dataclasses.replace(CFG, exclude_symbols=["SPY"])).passed


def test_filter_halted():
    live = make_stock("A")
    in_session = ny_ts(SCAN_DATE, "11:00")
    cut = truncate(live, in_session, SCAN_DATE)
    assert filter_halted(cut, in_session, SCAN_DATE, CFG).passed
    # no trades since 10:30 -> halted by the heuristic
    stale = dataclasses.replace(live, bars=tuple(b for b in live.bars if b.ts_close <= ny_ts(SCAN_DATE, "10:30")))
    assert not filter_halted(stale, in_session, SCAN_DATE, CFG).passed
    assert filter_halted(stale, in_session, SCAN_DATE, dataclasses.replace(CFG, exclude_halted=False)).passed
    # pre-market quiet is not a halt
    assert filter_halted(truncate(live, AS_OF, SCAN_DATE), AS_OF, SCAN_DATE, CFG).passed
    not_tradable = dataclasses.replace(live, asset=dataclasses.replace(live.asset, tradable=False))
    assert not filter_halted(not_tradable, AS_OF, SCAN_DATE, CFG).passed


# ------------------------------------------------------------------ time-of-day relative volume
def test_rvol_compares_the_same_clock_window_not_full_days():
    # every past day: 1,000 shares per pre-market bar but a huge afternoon; today: 2,000 per bar
    td = make_stock("A", pm_vol=1000, reg_vol=10_000_000, today_pm_vol=2000)
    cutoff = ny_ts(SCAN_DATE, "09:10")
    rvol, info = time_of_day_rvol(truncate(td, cutoff, SCAN_DATE), SCAN_DATE, cutoff, "04:00", 20, 10)
    assert rvol == pytest.approx(2.0)  # the regular session's volume never enters the comparison
    assert info["window"] == "04:00-09:10" and info["baseline_days"] == 20
    # with only 5 past sessions of bars, fewer than rvol_min_days -> unknown
    short = dataclasses.replace(td, bars=tuple(b for b in td.bars if ny_date(b.ts_open) >= weekdays_before(SCAN_DATE, 5)[0]))
    assert time_of_day_rvol(truncate(short, cutoff, SCAN_DATE), SCAN_DATE, cutoff, "04:00", 20, 10)[0] is None


def test_volume_profiles_give_the_same_rvol_as_bars():
    td = make_stock("A", pm_vol=1500, reg_vol=30000, today_pm_vol=4500)
    profiles = tuple((d, volume_profile(td.bars, d, 5)) for d in weekdays_before(SCAN_DATE, 21))
    lean = dataclasses.replace(td, bars=tuple(b for b in td.bars if ny_date(b.ts_open) == SCAN_DATE), profiles=profiles)
    for hhmm, start in (("09:10", "04:00"), ("11:35", "09:30"), ("15:20", "09:30")):
        cutoff = ny_ts(SCAN_DATE, hhmm)
        a = time_of_day_rvol(truncate(td, cutoff, SCAN_DATE), SCAN_DATE, cutoff, start, 20, 10)[0]
        b = time_of_day_rvol(truncate(lean, cutoff, SCAN_DATE), SCAN_DATE, cutoff, start, 20, 10)[0]
        assert a == pytest.approx(b)


# ------------------------------------------------------------------ scoring
def test_percentile_ranks_ties_and_missing():
    r = percentile_ranks({"A": 1.0, "B": 3.0, "C": 3.0, "D": None, "E": 5.0})
    assert r == {"A": 0.0, "B": pytest.approx(0.5), "C": pytest.approx(0.5), "D": 0.0, "E": 1.0}
    assert percentile_ranks({"A": 2.0}) == {"A": 1.0}


def test_score_uses_weights_absolute_gaps_and_keeps_sign_for_bias():
    feats = {"UP": {"gap": 8.0, "rvol": 1.0, "catalyst": 0.0},
             "DOWN": {"gap": -9.0, "rvol": 2.0, "catalyst": 0.0},
             "FLAT": {"gap": 0.5, "rvol": 3.0, "catalyst": 1.0}}
    s = score_candidates(feats, {"gap": 1.0})
    assert s["DOWN"]["score"] == 1.0 and s["UP"]["score"] == 0.5 and s["FLAT"]["score"] == 0.0
    s = score_candidates(feats, {"gap": 0.5, "rvol": 0.5})
    assert s["DOWN"]["score"] == pytest.approx((1.0 + 0.5) / 2)
    assert bias(feats["DOWN"], "premarket") == "short" and bias(feats["UP"], "premarket") == "long"
    assert bias({"gap": None}, "premarket") == "none" and bias({"change": -1}, "intraday") == "short"


def test_identical_scores_break_ties_by_symbol():
    u = {s: make_stock(s) for s in ("ZZZ", "AAA", "MMM")}
    res = run_scan(AS_OF, u, CFG)
    assert res.symbols() == ["AAA", "MMM", "ZZZ"]


# ------------------------------------------------------------------ the scan
def universe():
    return {
        "GAPUP": make_stock("GAPUP", today_pm_vol=8000, today_move=0.08),
        "GAPDN": make_stock("GAPDN", today_pm_vol=3000, today_move=-0.06,
                            news=(NewsItem(ny_ts(SCAN_DATE, "07:00"), "guidance cut"),)),
        "QUIET": make_stock("QUIET", today_move=0.001),
        "THIN": make_stock("THIN", daily_dollar=5e6),
        "PENNY": make_stock("PENNY", price=1.2),
        "WIDE": make_stock("WIDE", quotes=(Quote(ny_ts(SCAN_DATE, "08:00"), 49.5, 50.5),)),
        "SPY": make_stock("SPY", name="SPDR S&P 500 ETF Trust", exchange="ARCA"),
        "CALM": make_stock("CALM", rng_pct=0.5),
    }


def test_run_scan_ranks_filters_and_explains():
    res = run_scan(AS_OF, universe(), dataclasses.replace(CFG, top_n=2, premarket_max_spread_pct=0.3))
    assert res.phase == "premarket" and res.cutoff == AS_OF - 15 * 60
    assert res.symbols() == ["GAPUP", "GAPDN"]
    w = {x["symbol"]: x for x in res.watchlist}
    assert w["GAPUP"]["bias"] == "long" and w["GAPDN"]["bias"] == "short"
    assert w["GAPUP"]["features"]["gap"] == pytest.approx(8.0)
    assert w["GAPUP"]["features"]["rvol"] == pytest.approx(8.0)
    assert w["GAPDN"]["features"]["catalyst"] == 1.0 and w["GAPUP"]["features"]["catalyst"] == 0.0
    assert res.excluded["THIN"].startswith("dollar_volume")
    assert res.excluded["PENNY"].startswith("price")
    assert res.excluded["WIDE"].startswith("spread_pct")
    assert res.excluded["SPY"].startswith("asset_type")
    assert res.excluded["CALM"].startswith("atr_pct")
    assert res.excluded_counts == {"asset_type": 1, "atr_pct": 1, "dollar_volume": 1, "price": 1, "spread_pct": 1}


def test_open_positions_stay_on_the_list():
    res = run_scan(AS_OF, universe(), dataclasses.replace(CFG, top_n=1), open_positions=["QUIET", "THIN"])
    assert res.symbols() == ["GAPUP", "QUIET", "THIN"]
    kept = {w["symbol"]: w for w in res.watchlist if w["kept_for_position"]}
    assert kept["QUIET"]["rank"] == 3 and kept["THIN"]["rank"] is None
    assert kept["THIN"]["excluded_by"].startswith("dollar_volume")


def test_intraday_refresh_uses_change_and_intraday_rvol():
    u = universe()
    t = ny_ts(SCAN_DATE, "11:00")
    res = run_scan(t, u, CFG)
    assert res.phase == "intraday"
    g = next(c for c in res.candidates if c["symbol"] == "GAPUP")
    assert g["features"]["change"] == pytest.approx(8.0) and g["features"]["gap"] == pytest.approx(8.0)
    assert g["features"]["rvol"] == pytest.approx(1.0)  # regular-session volume is normal for everyone
    assert g["detail"]["rvol"]["window"] == "09:30-10:45"  # 11:00 minus the 15-minute data lag


def future_version(td: TickerData, cutoff: int, as_of: int) -> TickerData:
    """The same ticker with data stamped at or after the cutoff added everywhere it could leak
    in: later bars changed, inside the data-lag window too, plus future days, quotes, news,
    splits and volume profiles."""
    extra_bars = tuple(Candle(b.ts_open, b.ts_close, b.open * 3, b.high * 3, b.low * 3, b.close * 3, b.volume * 50)
                       for b in day_bars("2026-12-07", 80.0, 99999, 99999))
    bumped_today = tuple(dataclasses.replace(b, volume=b.volume * 40, close=b.close * 2)
                         if b.ts_close > cutoff else b for b in td.bars)
    return dataclasses.replace(
        td,
        daily=td.daily + (DailyBar(SCAN_DATE, 1, 500, 1, 400, 9e9, ny_ts(SCAN_DATE, "20:00")),
                          DailyBar("2026-12-07", 1, 500, 1, 400, 9e9, ny_ts("2026-12-07", "20:00"))),
        bars=bumped_today + extra_bars,
        quotes=td.quotes + (Quote(cutoff, 1.0, 99.0), Quote(as_of - 1, 1.0, 99.0), Quote(as_of + 3600, 1.0, 99.0)),
        news=td.news + (NewsItem(cutoff, "takeover bid"), NewsItem(as_of - 60, "fda approval")),
        split_dates=td.split_dates + ("2026-12-07",),
        profiles=td.profiles + ((SCAN_DATE, (1e12,) * 192), ("2026-12-07", (1e12,) * 192)),
    )


@pytest.mark.parametrize("hhmm", ["09:00", "09:25", "10:05", "15:40"])
def test_no_look_ahead_future_data_never_changes_a_scan(hhmm):
    """Feed bars, daily bars, quotes, news, splits and volume profiles stamped at or after the
    cutoff (including the 15 minutes of data lag before the scan): the output must not move."""
    as_of = ny_ts(SCAN_DATE, hhmm)
    cutoff = as_of - CFG.data_lag_min * 60
    base = universe()
    leaky = {s: future_version(td, cutoff, as_of) for s, td in base.items()}
    a = scan_record(run_scan(as_of, base, CFG))
    b = scan_record(run_scan(as_of, leaky, CFG))
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert a["watchlist"]  # the scan found something, so the comparison is meaningful


def test_the_look_ahead_test_can_fail():
    """Guard against a vacuous test: the same injected data placed BEFORE the cutoff does change
    the scan."""
    as_of = ny_ts(SCAN_DATE, "09:25")
    early = as_of - 3 * 3600
    base = universe()
    leaky = {s: future_version(td, early, early + 60) for s, td in base.items()}
    assert scan_record(run_scan(as_of, base, CFG)) != scan_record(run_scan(as_of, leaky, CFG))


def test_scan_record_is_deterministic_and_auditable():
    u = universe()
    r1 = json.dumps(scan_record(run_scan(AS_OF, u, CFG), "abc123"), sort_keys=True)
    r2 = json.dumps(scan_record(run_scan(AS_OF, dict(reversed(list(u.items()))), CFG), "abc123"), sort_keys=True)
    assert r1 == r2
    rec = json.loads(r1)
    assert rec["as_of_utc"] == "2026-12-04T14:25:00Z" and rec["cutoff_utc"] == "2026-12-04T14:10:00Z"
    assert rec["config_fingerprint"] == CFG.fingerprint() and rec["code_version"] == "abc123"
    top = rec["candidates"][0]
    assert set(top) >= {"symbol", "rank", "score", "pct", "features", "filters", "detail", "bias"}
    assert top["filters"]["dollar_volume"] == pytest.approx(60e6)
    assert rec["excluded"]["THIN"].startswith("dollar_volume")
    assert scan_record(run_scan(AS_OF, u, CFG), log_exclusions=False)["excluded"] == {}


def test_split_day_has_no_gap():
    td = make_stock("SPLIT", today_move=-0.5, split_dates=(SCAN_DATE,))
    res = run_scan(AS_OF, {"SPLIT": td}, CFG)
    assert res.candidates[0]["features"]["gap"] is None and res.candidates[0]["bias"] == "none"


def test_schedule():
    sched = scan_schedule(SCAN_DATE, CFG)
    assert [p for _, p in sched[:6]] == ["premarket"] * 6 and sched[0][0] == ny_ts(SCAN_DATE, "09:00")
    assert sched[6] == (ny_ts(SCAN_DATE, "09:35"), "intraday") and sched[-1][0] == ny_ts(SCAN_DATE, "15:45")
    assert len(sched) == 6 + 75
    early = scan_schedule("2026-11-27", CFG, close_hhmm="13:00")  # day after Thanksgiving
    assert early[-1][0] == ny_ts("2026-11-27", "13:00")


def test_config_validation_and_loading(tmp_path):
    with pytest.raises(ValueError):
        ScannerConfig(premarket_weights={"gap": 1.0, "momentum": 1.0})
    with pytest.raises(ValueError):
        ScannerConfig(premarket_scan_times=["09:45"])
    with pytest.raises(ValueError):
        ScannerConfig(min_price=10, max_price=5)
    with pytest.raises(ValueError):
        ScannerConfig(intraday_weights={"change": 0.0})
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"top_n": 7, "min_price": 5}))
    assert ScannerConfig.load(p).top_n == 7
    p.write_text(json.dumps({"topn": 7}))
    with pytest.raises(ValueError):
        ScannerConfig.load(p)
    from pathlib import Path
    assert ScannerConfig.load(Path(__file__).resolve().parent.parent / "config" / "scanner_us.json") == ScannerConfig()


@pytest.mark.parametrize("last,ok", [("2026-12-03", True), ("2026-11-29", True), ("2026-11-28", False), (None, False)])
def test_filter_history_rejects_stale_or_missing_daily_data(last, ok):
    daily = [DailyBar(last, 1, 1, 1, 1, 1, 0)] if last else []
    assert filter_history(daily, SCAN_DATE, CFG).passed is ok


def test_delisted_name_with_old_data_is_excluded():
    td = make_stock("GONE")
    stale = dataclasses.replace(td, daily=tuple(b for b in td.daily if b.date < "2026-11-20"))
    res = run_scan(AS_OF, {"GONE": stale}, CFG)
    assert res.excluded["GONE"].startswith("history")


@pytest.mark.parametrize("cfi,passes,why", [
    ("ESVUFR", True, ""),            # common shares
    ("EDSXFR", True, ""),            # depositary receipt (ADR)
    ("CEOGEU", False, "ETF/ETN"),    # exchange-traded fund
    ("DAFNFR", False, "ETF/ETN"),    # debt, e.g. an ETN
    ("EPNXXR", False, "not a common stock"),  # preferred shares
    ("RWSNCA", False, "not a common stock"),  # warrant
])
def test_asset_type_uses_cfi_when_known(cfi, passes, why):
    r = filter_asset_type(AssetInfo("X", "", "NASDAQ", cfi=cfi), CFG)
    assert r.passed is passes and why in r.reason
    if not passes and cfi.startswith(("C", "D")):
        assert "by CFI" in r.reason


def test_premarket_spreads_are_checked_at_entry_by_default():
    """Before the open spreads are wide and often unquoted: by default the pre-market list does
    not filter on them (the backtest checks the spread when a trade would be placed)."""
    res = run_scan(AS_OF, universe(), CFG)
    assert "WIDE" not in res.excluded
    c = next(c for c in res.candidates if c["symbol"] == "WIDE")
    assert c["filters"]["spread_pct"] > CFG.max_spread_pct  # still measured and logged
    r = filter_spread(None, CFG, "premarket")
    assert r.passed and r.reason.startswith("not checked before the open")
    assert not filter_spread(0.5, CFG, "intraday").passed  # during the session the limit applies
    assert not filter_spread(0.5, dataclasses.replace(CFG, premarket_max_spread_pct=0.4), "premarket").passed
    assert filter_spread(0.35, dataclasses.replace(CFG, premarket_max_spread_pct=0.4), "premarket").passed


def test_rvol_is_unknown_when_the_usual_volume_is_tiny():
    """A ratio of tiny numbers is noise: under rvol_min_baseline_volume the feature is unknown."""
    td = make_stock("THINPM", pm_vol=10.0, today_pm_vol=5000.0)
    cutoff = AS_OF - 15 * 60
    t = truncate(td, cutoff, SCAN_DATE)
    rv, info = time_of_day_rvol(t, SCAN_DATE, cutoff, "04:00", 20, 10)
    assert rv is not None and rv > 100  # without the guard: a huge ratio
    rv, info = time_of_day_rvol(t, SCAN_DATE, cutoff, "04:00", 20, 10, min_baseline=10_000)
    assert rv is None and "under 10,000 shares" in info["unknown_because"]
