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
