"""Nasdaq Trader symbol directory: parsing, lookups, caching, and the asset typing it feeds."""
import os
import time

import pytest

from tradeagent.config import ScannerConfig
from tradeagent.scanner import AssetInfo, classify_asset, filter_asset_type
from tradeagent.symbol_directory import load_directory, lookup, parse_directory

NASDAQ = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N
QQQ|Invesco QQQ Trust, Series 1|G|N|N|100|Y|N
TQQQ|ProShares UltraPro QQQ|G|N|N|100|Y|N
ABCDW|ABCD Acquisition Corp. - Warrant|S|N|N|100|N|N
ABCDU|ABCD Acquisition Corp. - Unit|S|N|N|100|N|N
PFBC|Preferred Bank - Common Stock|Q|N|N|100|N|N
ZVZZT|NASDAQ TEST STOCK|G|Y|N|100|N|N
File Creation Time: 1204202618:01|||||||
"""
OTHER = """ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
BRK.B|Berkshire Hathaway Inc. Class B Common Stock|N|BRK.B|N|100|N|BRK.B
SPY|SPDR S&P 500 ETF Trust|P|SPY|Y|100|N|SPY
BABA|Alibaba Group Holding Limited American Depositary Shares each representing eight Ordinary share|N|BABA|N|100|N|BABA
ABR$D|Arbor Realty Trust 6.375% Series D Cumulative Redeemable Preferred Stock|N|ABRpD|N|100|N|ABR-D
VXX|iPath Series B S&P 500 VIX Short-Term Futures ETN|Z|VXX|N|100|N|VXX
File Creation Time: 1204202618:01|||||||
"""


def test_parse_both_files_and_lookup():
    d = parse_directory(NASDAQ)
    d.update(parse_directory(OTHER))
    assert lookup(d, "QQQ").etf and not lookup(d, "AAPL").etf
    assert lookup(d, "AAPL").exchange == "XNAS" and lookup(d, "SPY").exchange == "ARCX"
    assert lookup(d, "ZVZZT").test_issue
    for spelling in ("BRK.B", "BRK B", "BRK/B", "BRK-B"):  # share-class separators differ between feeds
        assert lookup(d, spelling).name.startswith("Berkshire")
    assert lookup(d, "ABRpD") is lookup(d, "ABR-D") is lookup(d, "ABR$D")
    assert lookup(d, "NOPE") is None
    with pytest.raises(ValueError):
        parse_directory("<html>not the file</html>")


def kinds(d, sym, cfg=ScannerConfig()):
    listing = lookup(d, sym)
    return AssetInfo(sym, listing.name, listing.exchange, fund=listing.etf)


def test_typing_from_listings():
    d = parse_directory(NASDAQ)
    d.update(parse_directory(OTHER))
    cfg = ScannerConfig()
    reasons = {s: filter_asset_type(kinds(d, s), cfg).reason or "pass"
               for s in ("AAPL", "QQQ", "TQQQ", "ABCDW", "ABCDU", "PFBC", "BRK.B", "SPY", "BABA", "ABR$D", "VXX")}
    assert reasons["AAPL"] == reasons["PFBC"] == reasons["BRK.B"] == reasons["BABA"] == "pass"
    assert reasons["QQQ"] == reasons["SPY"] == "ETF/ETN (by listing)"
    assert reasons["TQQQ"] == "leveraged ETF (by listing)"
    assert reasons["VXX"] == "ETF/ETN (by listing)"  # an ETN not flagged as an ETF: caught by its name
    assert all(reasons[s].startswith("not a common stock") for s in ("ABCDW", "ABCDU", "ABR$D"))
    # ETFs allowed: plain funds pass, leveraged ones are still excluded
    allow = ScannerConfig(exclude_etf=False)
    assert filter_asset_type(kinds(d, "QQQ"), allow).passed and not filter_asset_type(kinds(d, "TQQQ"), allow).passed
    assert classify_asset(AssetInfo("X", "", fund=None), cfg)["common"]  # unknown: kept


def test_load_directory_caches_and_falls_back(tmp_path):
    calls = []

    def get(url):
        calls.append(url)
        return NASDAQ if url.endswith("nasdaqlisted.txt") else OTHER

    d, notes = load_directory(tmp_path, get=get)
    assert len(calls) == 2 and not notes and lookup(d, "SPY").etf
    d, notes = load_directory(tmp_path, get=get)  # fresh copies on disk: no download
    assert len(calls) == 2 and lookup(d, "AAPL")
    old = time.time() - 10 * 86400
    for f in tmp_path.iterdir():
        os.utime(f, (old, old))

    def down(url):
        raise OSError("blocked")

    d, notes = load_directory(tmp_path, get=down)  # stale but usable
    assert lookup(d, "SPY").etf and len(notes) == 2 and "using the copy saved" in notes[0]
    d, notes = load_directory(tmp_path / "empty", get=down)
    assert d == {} and all("could not download" in n for n in notes)
