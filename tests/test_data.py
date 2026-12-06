from tradeagent.data import parse_book, parse_candles, parse_trades, read_candles_csv, write_candles_csv
from tradeagent.synth import synthetic_candles


def test_parse_candles_column_order():
    # Coinbase Exchange: [time, low, high, open, close, volume], newest first
    payload = [[1_765_000_060, 99.0, 103.0, 100.0, 102.0, 5.0], [1_765_000_000, 98.0, 101.0, 99.5, 100.0, 4.0]]
    c = parse_candles(payload, 60)
    assert [x.ts_open for x in c] == [1_765_000_000, 1_765_000_060]
    assert (c[1].open, c[1].high, c[1].low, c[1].close, c[1].volume) == (100.0, 103.0, 99.0, 102.0, 5.0)
    assert c[1].ts_close == 1_765_000_120


def test_parse_trades_flips_maker_side_to_taker():
    payload = [{"time": "2026-12-05T10:00:01.5Z", "trade_id": 1, "price": "44000", "size": "0.1", "side": "buy"},
               {"time": "2026-12-05T10:00:00Z", "trade_id": 2, "price": "44001", "size": "0.2", "side": "sell"}]
    t = parse_trades(payload)
    assert [x.taker_side for x in t] == ["buy", "sell"]  # sorted by time: maker sell -> taker buy first


def test_parse_book():
    b = parse_book({"bids": [["100", "1.5", 3]], "asks": [["101", "2", 1]], "sequence": 9}, 123)
    assert b.ts == 123 and b.bids[0] == (100.0, 1.5) and b.asks[0] == (101.0, 2.0)


def test_csv_round_trip(tmp_path):
    cs = synthetic_candles(10)
    p = tmp_path / "c.csv"
    write_candles_csv(p, cs)
    assert read_candles_csv(p, 60) == cs


# ---- Kraken
from tradeagent.data import (KrakenFeed, kraken_pair, parse_kraken_depth, parse_kraken_ohlc,  # noqa: E402
                             parse_kraken_trades)


def test_kraken_pair_names():
    assert kraken_pair("BTC-USD") == "XBTUSD"
    assert kraken_pair("eth-usd") == "ETHUSD"


def test_parse_kraken_ohlc():
    payload = {"error": [], "result": {"XXBTZUSD": [
        [1765000000, "100.0", "103.0", "99.0", "102.0", "101.1", "5.5", 42],
        [1765000900, "102.0", "104.0", "101.0", "103.5", "102.9", "3.0", 17],
    ], "last": 1765000000}}
    c = parse_kraken_ohlc(payload, 900)
    assert [x.ts_open for x in c] == [1765000000, 1765000900]
    assert (c[0].open, c[0].high, c[0].low, c[0].close, c[0].volume) == (100.0, 103.0, 99.0, 102.0, 5.5)
    assert c[0].ts_close == 1765000900


def test_parse_kraken_depth_and_trades():
    depth = {"error": [], "result": {"XXBTZUSD": {"asks": [["101.0", "2.0", 1765000000]],
                                                  "bids": [["100.0", "1.5", 1765000000]]}}}
    b = parse_kraken_depth(depth, 7)
    assert b.ts == 7 and b.bids[0] == (100.0, 1.5) and b.asks[0] == (101.0, 2.0)
    trades = {"error": [], "result": {"XXBTZUSD": [
        ["100.5", "0.1", 1765000001.5, "s", "m", "", 2],
        ["100.4", "0.2", 1765000000.2, "b", "l", "", 1],
    ], "last": "1765000001500000000"}}
    t = parse_kraken_trades(trades)
    assert [(x.ts, x.taker_side) for x in t] == [(1765000000, "buy"), (1765000001, "sell")]


def test_kraken_errors_and_bad_interval():
    import pytest

    with pytest.raises(ValueError):
        parse_kraken_ohlc({"error": ["EQuery:Unknown asset pair"], "result": {}}, 900)
    with pytest.raises(ValueError):
        KrakenFeed("BTC-USD", granularity_s=120)


def test_tickers():
    from tradeagent.data import parse_coinbase_ticker, parse_kraken_ticker

    assert parse_coinbase_ticker({"trade_id": 1, "price": "44123.45", "size": "0.1"}) == 44123.45
    k = {"error": [], "result": {"XXBTZUSD": {"a": ["44124.0", "1", "1.0"], "b": ["44123.0", "1", "1.0"],
                                              "c": ["44123.5", "0.01"]}}}
    assert parse_kraken_ticker(k) == 44123.5
