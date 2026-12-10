# Stocks-in-play scanner: backtest results and data limitations

Period: 60 sessions, 2026-09-11 to 2026-12-04, Databento data. Paper/backtest only: no
order-execution or live-trading code was changed.

| Run | Folder | What changed |
|---|---|---|
| v1 | `runs/bt-db-60d` | first run: flat 0.05% slippage, spread filter on the 09:25 list |
| v2 | `runs/bt-db-60d-v2` | the three fixes below ([v2 section](#v2-after-the-three-fixes)) |

**Status: no demonstrated edge anywhere.**
- v1: the scanner arm lost money.
- v2: it was slightly positive but within noise.
- Fresh period (2026-06-16 to 09-10, hypotheses fixed beforehand): H1 and H2 were both
  **not shown** ([out-of-sample section](#out-of-sample-test-2026-06-16-to-2026-09-10)).
- One-year Alpaca run (2025-06-16 to 2026-06-12): H1, H2, H3 and H4 all **not shown**; SPY + QQQ
  and the opening-range breakout lost money reliably
  ([results](#one-year-alpaca-run-2025-06-16-to-2026-06-12-results)).
- H5, a 15-minute opening-range breakout with a wider stop, was fixed on 2026-12-10 before any run
  ([H5](#h5-15-minute-opening-range-breakout-written-2026-12-10-before-any-run)); not run yet.
- Live trading is not justified by any of these results.

The sections up to "Recommendations" describe v1.

## Question

Does trading the scanner's watchlist beat the current selection (SPY + QQQ) when both use the same
entry/exit logic, net of costs?

Both arms use the same setup templates (following the day's direction), the offline heuristic
decider, the gate, risk-capped sizing, stop/target/time exits, and are flat 15 minutes before the
close. Costs are 0.5 bp fee plus 0.05% slippage per side (0.11% per round trip).

## Answer: no, not with this entry/exit logic

| | Current (SPY + QQQ) | Scanner watchlist |
|---|---|---|
| Trades | 22 | 244 |
| Win rate (net) | 68.2% | 47.1% |
| Avg net per trade (± se) | +0.095% (± 0.089%), t 1.06 | −0.182% (± 0.088%), t −2.06 |
| Avg before costs | +0.205% | −0.072% |
| Total P&L on $100k | +$417 (+0.42%) | −$7,364 (−7.36%) |
| Max drawdown | 0.19% | 7.88% |
| Avg regular-session range of names traded | 1.42% | 5.20% |

- **Selection works:** the scanner's names moved about 3.7× as much intraday as SPY and QQQ.
- **The trading logic loses on them.** The scanner arm loses even before costs (−0.07% per trade),
  and its −0.18% net is about two standard errors below zero.
- **Comparing the arms:** the difference per trade is −0.28% (t ≈ −2.2, treating the arms as
  independent). SPY + QQQ's own +0.095% is not distinguishable from zero.
- **Interpretation:** a generic bracket strategy with no proven edge, applied to more volatile
  names, does not create an edge. It produces larger losses and more cost drag.

## Where the scanner arm lost

| Slice | Trades | Avg net | Note |
|---|---|---|---|
| Long | 131 | −0.095% (t −0.8) | about break-even before costs (+0.015%) |
| Short | 113 | −0.281% (t −2.3) | most of the loss; no borrow cost was even charged |
| Entries 09:30–10:30 | 13 | −0.381% | few trades (the 09:25 list was nearly empty) |
| Entries 10:30–12:00 | 115 | −0.188% | |
| Entries 12:00–14:00 | 64 | +0.007% | |
| Entries 14:00–16:00 | 52 | −0.350% (t −2.5) | late entries have little time to work |
| Price < $10 | 102 | −0.255% | |
| Price $10–50 | 122 | −0.160% | |
| Price $50–200 | 20 | +0.067% | |
| From the 09:25 list | 15 | −0.809% | too few trades to judge |
| Added by intraday refreshes | 229 | −0.140% | 94% of all trades |

- **Stops cost more than targets paid:** stops averaged −1.67% before costs (68 trades) and
  targets +1.50% (58 trades). On volatile small caps, price often jumps past the stop. The worst
  trade, GLND on 09-25, lost 7.9%.
- **No single name dominates:** 164 different symbols were traded; the most active, RXRX, had 5 trades.
- **Slippage sensitivity:**

  | Slippage per side | Scanner avg net | SPY + QQQ avg net |
  |---|---|---|
  | 0% | −0.082% | +0.195% |
  | 0.05% (used) | −0.182% | +0.095% |
  | 0.10% | −0.282% | −0.005% |
  | 0.15% | −0.382% | −0.105% |

  A flat rate favours the scanner: SPY and QQQ trade at about 0.01%, while in-play small caps
  often cost 0.1–0.3%.

## The pre-market stage was effectively not tested

- **The 09:25 list held 1.8 names on average, not 15.** Of the 30 top-ranked names checked at
  09:25 (quote window 08:40–09:10, because of the 15-minute data lag), on average:
  - about 18 had no quote at all;
  - about 10 had a spread above 0.3%;
  - about 2 passed.

  Two causes:
  - EQUS.MINI carries few pre-market quotes.
  - Pre-market spreads are naturally wide, so a 0.3% limit, sensible during regular hours,
    rejects most names before the open.
- **Thin pre-market volume:** pre-market volume appeared for only 33% of candidate stock-days.
- **Unreliable relative volume:** for 49 of the 110 names picked at 09:25, the usual pre-market
  volume in the same window was under 1,000 shares. Their relative volume is a ratio of tiny
  numbers (median 4, 90th percentile 77, maximum 3.5 million).

So this backtest mostly measures the intraday refreshes (12.9 names on the list on average, 23
names added per day) combined with generic entry/exit rules.

## Data limitations

1. **Pre-market data** (EQUS.MINI): sparse trades and quotes before 09:30 (above). Gap and
   relative volume at 09:25 rest on few prints.
2. **Spreads**: checked only for top-ranked names, from 1-minute top-of-book samples, at the
   time a name first reached the list. A name with no quote in the 30 minutes before the cutoff
   counts as "spread unknown" and is excluded.
3. **Slippage**: a flat 0.05% per side for every name. This is optimistic for in-play small
   caps and pessimistic for SPY and QQQ.
4. **Shorting**: no borrow fee, locate or short-sale restriction (the uptick rule after a 10%
   drop) is modelled. This flatters the short side, which lost anyway.
5. **Fills**: the simulation runs on 15-minute candles. When one candle touches both stop and
   target, the stop is assumed (conservative). A stop fills at the stop price, or at the
   candle's open if it opened beyond the stop, with no extra impact for size.
6. **Halts**: no halt history. A name with no regular-session trade for 10 minutes counts as halted.
7. **Splits**: corporate-actions data is not on this Databento plan, so splits are inferred from
   price jumps near whole ratios. A real ~50% move can be mistaken for a split (its gap is then
   ignored), and odd ratios are missed.
8. **Asset types**: Databento's definitions have no CFI codes, so ETFs, warrants, units and
   preferreds come from today's Nasdaq symbol directory. 713 symbols could not be typed and were
   kept as stocks; 706 of them stopped trading in the window.
9. **Survivorship**: handled. The universe is every symbol that traded each day (point in time),
   including 1,341 that later stopped trading; one of those was ever selected.
10. **News catalyst**: off (no news source in this run), so it did not affect ranks.
11. **Decider**: the offline heuristic, not Opus. Results describe the selection under fixed
    simple rules, not the live agent.
12. **Sample**: 60 sessions in one market regime. With 244 trades the standard error is about
    0.09% per trade, so edges smaller than about 0.2% cannot be seen.
13. **Data quality**: Databento marks 2026-08-31 as degraded (a history day before the test window).
14. **Cost**: about $33 of Databento usage across all runs, including about $2.30 re-bought
    after the first failed run. Everything is cached, so reruns with other settings are free
    unless the candidate list changes.

## Recommendations (for review: nothing below has been changed)

1. **Do not connect the scanner to paper trading yet.**
2. **Fix what the data showed is broken, by reasoning, not by tuning on these 60 days:**
   - Move the spread check from list membership to the entry decision: check the spread when a
     trade would be placed, during regular hours. Alternatively, use a separate, wider
     pre-market limit.
   - Treat relative volume as unknown when the usual volume is too small to divide by (for
     example under 10,000 shares or a small fraction of daily volume).
   - Make slippage depend on the spread (half the spread plus a little), so SPY and small caps
     are charged realistically.
3. **Trading-logic questions the breakdown raises** (each is a hypothesis, not a finding):
   - Long-only, or shorts only with borrow available.
   - No new entries after about 14:00.
   - A minimum price (e.g. $5–10).
   - Setups built for momentum names (opening-range breakout, VWAP holds) instead of the
     generic templates.
4. **Test any change on a period not used to choose it.** For example, the 60 sessions before
   2026-09-11 would cost roughly another $25–30 of data.
5. **For the pre-market stage**, either:
   - use a dataset with complete extended-hours trades and quotes (check Databento's other US
     equities products and their prices), or
   - make the first list at about 09:45 from regular-session data, which EQUS.MINI covers well.

## v2: after the three fixes

Changes (reasoned from v1's data problems, not tuned on its results):
1. **Spread check moved to entry.** Pre-market lists are no longer filtered on spread. A new
   entry, in either arm, needs a quote from the last 30 minutes with a spread under 0.3%.
2. **Relative volume is unknown** when the usual volume in the window is under 10,000 shares.
3. **Fills pay half the quoted spread plus 0.01% slippage per side** (the paper broker's existing
   model, fed the latest quote) instead of a flat 0.05%.

Side effects:
- The offline decider gives one quality point only for spreads under 5 bps (a rule written for
  crypto). Seeing real spreads, most small caps lose that point, so the gate passes far fewer of
  their setups.
- The gate's cost estimate now includes the spread.

Runtime fell from about 3.5 hours to 23 minutes, with identical trades. The refreshes between
15-minute trading steps cannot change a trade and are skipped, and each day's quotes come in one
request.

| | v1 SPY + QQQ | v2 SPY + QQQ | v1 Scanner | v2 Scanner |
|---|---|---|---|---|
| Trades | 22 | 37 | 244 | 119 |
| Avg net per trade (± se) | +0.095% (± 0.089) | +0.098% (± 0.057) | −0.182% (± 0.088) | +0.135% (± 0.169) |
| t | 1.1 | 1.7 | −2.1 | 0.8 |
| Total / max drawdown | +0.42% / 0.19% | +0.72% / 0.15% | −7.36% / 7.88% | +2.48% / 3.36% |
| Names on the 09:25 list | 2.0 | 2.0 | 1.8 | 15.0 |
| Median quoted spread at entry | | 0.5 bps | | 14 bps |

### Reading v2

- **No difference between the arms:** the scanner leads by +0.04% per trade, about 0.2 standard errors.
- **The flip from v1 cannot be attributed.** Five things changed together. The fewer, stricter
  trades (244 to 119, plus 1,704 entries blocked for wide spreads) may explain more than the
  selection fixes.
- **Costs are realistic now and fall on the scanner:** about 0.19% per round trip against 0.035%
  for SPY + QQQ. With 0.10% extra slippage per side the scanner arm turns negative.

Slices of the v2 scanner arm:

| Slice | Trades | Avg net | t |
|---|---|---|---|
| Long | 67 | +0.41% | 1.7 |
| Short | 52 | −0.21% | −1.0 |
| From the 09:25 list | 23 | +0.97% | 1.8 |
| Added by intraday refreshes | 96 | −0.06% | −0.4 |
| Entries 09:30–10:30 | 25 | +0.72% | 1.4 |
| Entries after 14:00 | 15 | −0.22% | −1.0 |

- **Shorts, intraday additions and late entries were also the weak slices in v1.**
- **Slicing one sample many ways finds patterns by chance.** None of these is significant on
  its own.
- **The 09:25-list result rests on 23 trades.** One of them, LAES on 12-03, made +9.9%; without
  it the slice averages about +0.56%.

### Pre-market data is thinner than v1 suggested

- 71% of the names ranked at 09:25 (72,542 of 101,912) had no pre-market trade in EQUS.MINI before
  the 09:10 cutoff. Their gap is unknown and ranks at the bottom.
- The usual pre-market volume of a 09:25 pick in the same window was a median of 173 shares, so
  relative volume was unknown for 734 of 900 picks. The 09:25 list is in effect ranked by gap
  among the minority of names with any pre-market print.
- A gap measured from a few odd-lot prints can be a bad price.
- Alpaca's free data comes from the full consolidated feed (all exchanges plus off-exchange
  trades) and should be much fuller before the open. This is worth checking before trusting
  anything about the 09:25 list.
- Intraday, half of each refreshed top 15 (7.5 names on average) failed the 0.3% spread limit.

## Hypotheses for the next test (fixed before running it)

To be tested on sessions not used so far (for example the 60 before 2026-09-11), with the v2
settings unchanged:

- **H1:** the scanner arm's average net per trade is above SPY + QQQ's.
- **H2:** a single variant chosen now from v1 and v2: long only, names from the 09:25 list only,
  entries before 12:00. Its average net per trade is above zero.

Exact definitions and decision rule (written before the run; the backtest computes the verdicts
and prints them in report.md):
- **H2 arm:** its own $100k paper account. It trades the names on the 09:25 list whose bias is
  long, for the whole day whatever later refreshes say, long setups only, with new entries only
  while the 15-minute candle closes before 12:00 New York. Exits, sizing, costs, the gate and the
  entry spread check are the same as the other arms.
- **Verdict:** a hypothesis holds only if t ≥ 1.65 (one-sided, about 5%) on the average net
  return per trade and the tested arm has at least 30 trades. For H1, t is the difference in means
  over the combined standard error. Otherwise it is "not shown" (or "too few trades").

Nothing else is evaluated, so the result cannot be another pick among many slices. If H2 holds
on fresh data, it would be worth paper trading. If it fails, the scanner's value lies in finding
movers, not in this entry/exit logic.

## Out-of-sample test: 2026-06-16 to 2026-09-10

Command: `backtest --source databento --days 60 --end 2026-09-10 --out runs/bt-db-oos`.

This period was not used to form any hypothesis. The v2 settings and the pre-registered H2 arm
were unchanged.

| | SPY + QQQ | Scanner | H2 (long, 09:25 list, before 12:00) |
|---|---|---|---|
| Trades | 55 | 99 | 45 |
| Avg net per trade (± se) | +0.052% (± 0.041) | −0.077% (± 0.175) | +0.051% (± 0.254) |
| t | 1.27 | −0.44 | 0.20 |
| Total / max drawdown | +0.57% / 0.25% | −0.72% / 4.21% | +0.52% / 2.64% |

- **H1**, scanner beats SPY + QQQ per trade: **not shown** (difference −0.129% ± 0.180%, t −0.72).
- **H2**, the long, 09:25-list, before-noon variant makes money per trade: **not shown**
  (+0.051% ± 0.254%, t 0.20, 45 trades).

H2's in-sample figure (+0.97% per trade on 23 trades) did not repeat. It was most likely noise,
which is why it was tested on fresh data before being trusted.

The scanner still finds movers: its names ranged 8.7% a day against 1.1% for SPY and QQQ. But
these entry and exit rules, with the offline decider, do not make money on them. 21% of entry
checks on flat names were blocked for spreads over 0.3%.

## H3 (written 2026-12-07, before the one-year Alpaca results were seen)

The SPY + QQQ arm was small and positive in both independent periods run with the same settings:
- v2: +0.098% per trade, 37 trades
- the out-of-sample test: +0.052%, 55 trades

Pooled, that is about +0.07% per trade, t about 2.1. This was noticed after many arms and periods
had been looked at, so it is only a hypothesis.

- **H3:** on the one-year Alpaca run (`runs/bt-alpaca-1y`, 2025-06-16 to 2026-06-12, settings
  unchanged), the SPY + QQQ arm's average net return per trade is above zero, with t ≥ 1.65 and at
  least 30 trades.
- **Caveat even if it holds:** +0.07% per trade at about one trade a day is a thin edge. It turns
  negative with about 0.05% more slippage per side, and is worth about 2–3% a year at the
  current sizing.

## H4: opening-range breakout on stocks in play (written 2026-12-07, before any run)

Step 3 replaces the generic setups with a strategy built for in-play stocks.

**Source.** The design follows Zarattini, Barbon & Aziz, "A Profitable Day Trading Strategy for
the U.S. Equity Market" (2024), as recalled. It was not tuned on this project's data, so every
period here is a fresh test. Code: `tradeagent/orb.py`, the backtest's "orb" arm.

**Rules (fixed):**
- **Universe:** the backtest's daily candidates (price $2–200, $20M+ daily dollar volume, ATR
  1.5–12%), keeping those with a previous close above $5, 14-day average volume above 1,000,000
  shares and a 14-day ATR above $0.50.
- **In play:** first-5-minute relative volume of at least 1.0. That is 09:30–09:35 volume over
  its average in the previous 14 sessions, with at least 10 of them. The top 20 by that ratio.
- **Direction:** an up first candle trades long, a down one short, a flat one not at all.
- **Entry:** a stop order at the opening range's high (long) or low (short), from 09:35. A bar
  that opens beyond the level fills at its open.
- **Stop:** 10% of the 14-day ATR from the entry. A bar opening beyond the stop fills at its open.
  Entry and stop in the same 5-minute bar count as stopped.
- **Exit:** the stop, or the close of the last regular-session bar.
- **Costs:** half the quoted spread at entry and exit, plus 0.01% slippage and 0.5 bp fee per
  side. 0.25% a side when there is no quote. There is no spread filter, as published.
- **Size:** 20% of start-of-day equity per trade.

**Decision rule.** The primary test is the one-year Alpaca run (2025-06-16 to 2026-06-12).
- H4 **holds** if the average net return per trade there has t ≥ 1.65 with at least 30 trades,
  and the average over the two Databento periods (2026-06-16 to 09-10 and 09-11 to 12-04) is
  above zero.
- Anything else is "not shown".
- H3 (SPY + QQQ) is judged on the Alpaca year only. The other periods are where it was noticed.

**Differences from the paper, decided now:**
- The universe is limited to names the backtest has intraday data for.
- Fills happen at the breakout level plus costs, with no queue or impact model.
- Selection at 09:35 assumes real-time data. Live, that needs real-time consolidated volume; the
  free Alpaca plan gives only IEX volume in real time.

## One-year Alpaca run (2025-06-16 to 2026-06-12): results

Run 2026-12-10 on the laptop: `backtest --source alpaca --days 250 --end 2026-06-12 --out
runs/bt-alpaca-1y`, settings as fixed above, about 12 hours. Verdicts by the pre-registered rule
(t ≥ 1.65 one-sided, at least 30 trades):

| Hypothesis | Average net per trade | t | Trades | Verdict |
|---|---|---|---|---|
| H1: scanner beats SPY + QQQ | -0.346% ± 0.267% (difference) | -1.30 | 96 vs 185 | not shown |
| H2: long, 09:25 list, entries before 12:00 | -0.134% ± 0.180% | -0.74 | 172 | not shown |
| H3: SPY + QQQ makes money | -0.038% ± 0.016% | -2.27 | 185 | not shown |
| H4: opening-range breakout makes money | -0.685% ± 0.022% | -31.35 | 3923 | not shown |

H4's average result in units of its stop distance (R) was -0.554. Because H4 failed its primary
test, the two Databento runs it would also have needed cannot change the verdict and were not run.

**Reading:**
- **H3 reversed sign.** SPY + QQQ was slightly positive in the two shorter periods and reliably
  (if slightly) negative over the year. Its round-trip costs are about 0.03%, so before costs it
  made roughly nothing: the offline decider's entries and exits have no edge on these two ETFs.
- **H1 and H2:** the scanner and its H2 variant lost money, within noise. Three independent tests
  now agree: no edge.
- **H4 lost on almost every trade, before costs too.** R is measured on prices alone, so -0.554 R
  is not a cost effect.

**A flaw in the H4 test, found after seeing the result (post hoc):** the stop is 10% of the daily
ATR, and the backtest uses 5-minute bars. For stocks in play at the open, one 5-minute bar often
spans more than that, and the rule "entry and stop inside the same bar count as stopped" then
books a full loss whenever a bar touches both, whatever their real order. A faithful simulation
needs bars much finer than the stop (1-minute bars at least). So this run is a fair test of "ORB on
5-minute bars", not of the paper's strategy. The verdict stands as recorded. A re-test on 1-minute bars would be a new
hypothesis, to be fixed in writing and run on sessions no test has used (before 2025-06-16).

## H5: 15-minute opening-range breakout (written 2026-12-10, before any run)

**Why.** H4's stop (10% of the ATR) was often narrower than one 5-minute bar at the open, so
5-minute bars could not say whether the entry or the stop came first (see the flaw note above).
Testing the same rules on longer bars would make that worse: a longer bar touches both levels even
more often. H5 changes the strategy instead. It uses a longer opening range, and puts the stop at the
range's other side. That stop is usually several 5-minute bars away, so 5-minute bars can simulate
it, and entries start after the first 15 minutes, when spreads are narrower.

This idea came after seeing H4's result on 2025-06-16 to 2026-06-12, so it is tested only on
sessions no test has used.

**Rules (fixed).** As H4 (universe, top 20, costs, size, exit at the close), except:
- **Opening range:** 09:30–09:45, the first three 5-minute bars as one candle.
- **In play:** 09:30–09:45 volume over its average in the previous 14 sessions (at least 10 of
  them), at least 1.0. The top 20 by that ratio.
- **Direction:** the range candle up (close above open) trades long, down short, flat not at all.
- **Entry:** a stop order at the range high (long) or low (short), from 09:45. A bar that opens
  beyond the level fills at its open.
- **Stop:** the other side of the opening range (its low for a long, its high for a short), fixed
  for the day. A bar opening beyond it fills at its open. Entry and stop in the same 5-minute bar
  count as stopped; such exits are labelled `stop_same_bar` so their share can be seen.
- **Exit:** the stop, or the close of the last regular-session bar.
- **Costs and size:** as H4: half the quoted spread at entry and exit, plus 0.01% slippage and
  0.5 bp fee per side (0.25% a side with no quote); 20% of start-of-day equity per trade.

Code: `tradeagent/orb.py` (`SPEC15`), the backtest's `orb15` arm.

**Decision rule.**
- Test period: the 250 sessions ending 2025-06-13 (about 2024-06-14 to 2025-06-13), Alpaca data.
  Command: `backtest --source alpaca --days 250 --end 2025-06-13 --out runs/bt-alpaca-h5`.
- H5 **holds** if the average net return per trade there has t ≥ 1.65 (one-sided) with at least
  30 trades. Anything else is "not shown".
- This is the only test of H5. No other range length, stop rule or period will be reported as its
  result. Any further variant needs its own written hypothesis and sessions before 2024-06-14.
- The same run also produces H1–H4 figures for these sessions. They are extra out-of-sample
  evidence only; the verdicts recorded above stand.
- If H5 holds, the next step is a paper forward test, not live trading. Live, the 09:45 selection
  needs real-time consolidated volume, which the free Alpaca plan does not give (IEX only).

