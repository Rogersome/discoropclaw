"""A small deterministic US stock market for backtest tests (no network)."""
import datetime as dt
import random
from typing import Dict, List, Optional

from tradeagent.scanner import AssetInfo, DailyBar, NewsItem, Quote, ny_date, ny_minute, ny_ts
from tradeagent.state_engine import Candle
from tradeagent.universe import DayData, Session, to_day_data


def weekdays(start: str, n: int) -> List[str]:
    d, out = dt.date.fromisoformat(start), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


class SyntheticHistory:
    """Stocks with occasional 'in play' days (a pre-market gap with heavy volume and a trending
    session), quiet index funds, plus an ETF, an OTC name, an inactive name and a split."""

    def __init__(self, n_sessions=45, n_stocks=16, start="2026-09-01", seed=7, future_override=None):
        self.dates = weekdays(start, n_sessions)
        self.calls = 0
        self.seed = seed
        self.future_override = future_override  # (date, after_ts) -> multiply later bars, to test look-ahead
        self.assets_list = [AssetInfo(f"S{i:02d}", f"Stock {i} Corp", "NASDAQ") for i in range(n_stocks)]
        self.assets_list += [AssetInfo("SPY", "SPDR S&P 500 ETF Trust", "ARCA"),
                             AssetInfo("QQQ", "Invesco QQQ Trust, Series 1", "NASDAQ"),
                             AssetInfo("XLF", "Financial Select Sector SPDR Fund", "ARCA"),
                             AssetInfo("PINK", "Pink Sheet Co", "OTC"),
                             AssetInfo("GONE", "Delisted Inc", "NASDAQ", "inactive", False)]
        self.prices = {a.symbol: (400.0 if a.symbol in ("SPY", "QQQ") else 20.0 + 5 * i)
                       for i, a in enumerate(self.assets_list)}
        self._days: Dict[str, Dict[str, DayData]] = {}
        self._daily: Dict[str, List[DailyBar]] = {a.symbol: [] for a in self.assets_list}
        self._build()

    def _in_play(self, sym, date):
        r = random.Random(f"{self.seed}-{sym}-{date}-event")
        return sym.startswith("S") and r.random() < 0.12

    def _build(self):
        for a in self.assets_list:
            px = self.prices[a.symbol]
            sigma = 0.0006 if a.symbol in ("SPY", "QQQ", "XLF") else 0.0025
            for date in self.dates:
                if a.symbol == "GONE" and date > self.dates[min(30, len(self.dates) - 1) - 5]:
                    continue  # delisted mid-way
                if a.symbol == "S03" and date == self.dates[min(20, len(self.dates) - 1)]:
                    px = px / 2  # 2:1 split
                r = random.Random(f"{self.seed}-{a.symbol}-{date}")
                play = self._in_play(a.symbol, date)
                drift = (0.0015 if r.random() < 0.5 else -0.0015) if play else 0.0
                gap = (8 * drift * 10) if play else r.gauss(0, 0.002)
                bars, t, end = [], ny_ts(date, "04:00"), ny_ts(date, "20:00")
                p = px * (1 + gap * 0.3)
                while t < end:
                    m = ny_minute(t)
                    pre = m < 570
                    reg = 570 <= m < 960
                    if pre and m >= 480:
                        p = px * (1 + gap) if play else p
                    step = r.gauss(drift if reg else 0.0, sigma)
                    o = p
                    p = max(0.5, p * (1 + step))
                    vol = (60000 if reg else 3000) * (r.random() + 0.5) * ((6 if pre else 2.5) if play else 1)
                    if a.symbol in ("SPY", "QQQ"):
                        vol *= 40
                    bars.append(Candle(t, t + 300, o, max(o, p) * 1.0005, min(o, p) * 0.9995, p, vol))
                    t += 300
                if self.future_override and date == self.future_override[0]:
                    cut = self.future_override[1]
                    bars = [Candle(b.ts_open, b.ts_close, b.open * 1.5, b.high * 1.5, b.low * 1.5, b.close * 1.5,
                                   b.volume * 30) if b.ts_open >= cut else b for b in bars]
                regbars = [b for b in bars if ny_ts(date, "09:30") <= b.ts_open < ny_ts(date, "16:00")]
                self._daily[a.symbol].append(DailyBar(
                    date, regbars[0].open, max(b.high for b in regbars), min(b.low for b in regbars),
                    regbars[-1].close, sum(b.volume for b in bars), ny_ts(date, "20:00")))
                self._days.setdefault(date, {})[a.symbol] = to_day_data(bars, date, 5, Session(date))
                px = regbars[-1].close

    # HistoryProvider
    def sessions(self, start, end):
        return [Session(d) for d in self.dates if start <= d <= end]

    def assets(self):
        return list(self.assets_list)

    def daily_bars(self, symbols, start, end):
        self.calls += 1
        return {s: [b for b in self._daily.get(s, []) if start <= b.date <= end] for s in symbols if s in self._daily}

    def day_data(self, symbols, date):
        self.calls += 1
        return {s: self._days[date][s] for s in symbols if s in self._days.get(date, {})}

    def quote_before(self, symbol, ts) -> Optional[Quote]:
        self.calls += 1
        dd = self._days.get(ny_date(ts), {})
        if symbol not in dd:
            return None
        bars = [b for b in dd[symbol].bars if b.ts_close < ts]
        if not bars:
            return None
        px = bars[-1].close
        half = 0.004 if symbol == "S05" else 0.0002
        return Quote(bars[-1].ts_close, px * (1 - half), px * (1 + half))

    def session_quotes(self, symbols, date):
        """The day's quotes, one per 5-minute bar close from 08:30 (like Databento's bbo-1m series)."""
        self.calls += 1
        dd = self._days.get(date, {})
        out = {}
        for s in symbols:
            half = 0.004 if s == "S05" else 0.0002
            out[s] = [Quote(b.ts_close, b.close * (1 - half), b.close * (1 + half))
                      for b in (dd[s].bars if s in dd else ()) if b.ts_close >= ny_ts(date, "08:30")]
        return out

    def splits(self, symbols, start, end):
        return {"S03": [self.dates[min(20, len(self.dates) - 1)]]} if "S03" in symbols else {}

    def news(self, symbols, start_ts, end_ts) -> Optional[Dict[str, List[NewsItem]]]:
        return None
