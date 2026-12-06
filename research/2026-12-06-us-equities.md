# US equities: regime and setups for SPY and QQQ, as of Sunday 6 December 2026

Research for the US stock version of the paper-trading agent. It trades only SPY (S&P 500 ETF) and
QQQ (Nasdaq-100 ETF): the most heavily traded US funds, with tight spreads and no single-company
earnings risk. **Labels:** *Reported* = stated by the cited source. *Inference* = my reasoning.
*Speculation* = a possible catalyst with no confirmed outcome. Not investment advice.

## 1. Where the market stands

| Signal | Reading | Date | Label | Source |
|---|---|---|---|---|
| Index moves | S&P 500 −1.47% to 7,297.07; Nasdaq Composite −2.37% to 24,186.78; Dow −0.77% | Fri Dec 4 | Reported | [N環球](https://nglobenews.com/en/article/us-stocks-close-dec4-ai-selloff-wipes-week-gains-2026-12-04), [Chip Dispatch](https://chipdispatch.com/articles/nvidia-falls-7-8-as-ai-selloff-erases-wall-street-s-weekly-gains) |
| What fell | Nvidia −7.8% after saying it would miss its quarterly filing deadline (about $270B of value); CoreWeave −12%, Oracle −9.4%, AMD −8%, Broadcom −7.8%, Microsoft −3.7%; semiconductor ETFs −6% | Dec 4 | Reported | same |
| Why | Reports that OpenAI is struggling to meet internal Q4 revenue targets fed doubts about returns on AI spending | Dec 4 | Reported | same, [Yahoo Finance](https://finance.yahoo.com/markets/stocks/articles/u-stock-futures-flat-amid-023100991.html) |
| Breadth | 277 of 502 S&P 500 stocks **rose** on the day: the selling was concentrated in AI names | Dec 4 | Reported | N環球 (above) |
| The week | S&P 500 −0.01%, Nasdaq +0.24%: the week's gains erased in one day | Week to Dec 4 | Reported | same |
| Rates | Weak jobs data pushed the 10-year Treasury yield down to 5.01% | Dec 4 | Reported | same |
| November | S&P 500 −3.1% to 7,344.73, Nasdaq −3.8%; closing lows on Nov 20 | Nov | Reported | [Tapeboard](https://tapeboard.com/blog/monthly-recap-2026-11), [INDmoney](https://www.indmoney.com/blog/us-stocks/us-stock-market-review-november-2026) |
| Volatility | VIX near 40 intraday on Nov 20; closed 18.38 on Dec 2; about 19.7 on Dec 3, close to its long-run average of ~19.5 | Nov 20 – Dec 3 | Reported | [24/7 Wall St.](https://247wallst.com/investing/2026/12/03/vix-today-what-wall-streets-fear-gauge-is-telling-investors-after-the-opening-bell/) |
| Earnings | S&P 500 companies' reported earnings beat estimates by 3.5% in aggregate; Q4 guidance mixed (43 positive, 32 negative) | Nov 2026 | Reported | [FactSet Earnings Insight](https://advantage.factset.com/hubfs/Website/Resources%20Section/Research%20Desk/Earnings%20Insight/EarningsInsight_112026.pdf) |
| Fed | A 25 bp **hike** on Wed Dec 9 priced at about 92%; options price an S&P 500 move of about 1.7% that day | Dec 4 | Reported | [Kitco / Reuters week ahead](https://www.kitco.com/news/off-the-wire/2026-12-04/wall-st-week-ahead-fed-interest-rate-outlook-set-test-us-stock-markets) |
| Calendar | Broadcom reports after the close on Wed Dec 9; November CPI on Thu Dec 10 | — | Reported | N環球, Kitco (above) |

**Regime (Inference): high volatility around a narrow AI-led selloff, not a broad crisis.** The
index fell, but more than half of its members rose, and the VIX is near normal. QQQ is more exposed
than SPY, because Nvidia, Broadcom and Microsoft are among its largest weights.

## 2. Setups (in `config/setups_us.json`)

### `qqq_ai_unwind_short`: short QQQ (enabled)
- **Thesis:** Doubts about AI spending are hitting QQQ's biggest weights directly. Short rallies
  that fail while the AI group stays weak.
- **Confirmed catalysts:** Broadcom earnings Dec 9 after the close; Fed decision Dec 9 at 14:00
  New York time.
- **Bear case for the short:** Breadth is healthy, so money is rotating rather than leaving
  stocks. Falling yields (5.01% on Dec 4) help long-duration tech. Nvidia's filing delay may turn
  out to be administrative. Sharp one-day drops in megacaps often partly reverse.
- **Invalidation:** Broadcom reassures on AI demand and QQQ recovers its Dec 4 loss; Nvidia files;
  semiconductors lead a broad rebound.

### `spy_dip_long`: buy SPY weakness (enabled)
- **Thesis:** The selloff was narrow, earnings are beating, and volatility has normalised. Buy dips
  in the broad index while the selling stays confined to AI names.
- **Bear case:** The Fed is hiking, with 10-year yields around 5%, which is a high bar for stock
  valuations. AI names carry so much index weight that the "narrow" selloff still drags SPY. A
  hawkish surprise on Dec 9 (more hikes signalled) could broaden the selling.
- **Invalidation:** Most S&P 500 stocks start falling alongside the AI names; SPY closes below its
  Nov 20 low; the Fed signals more hikes than the one priced.

### `qqq_ai_rebound_long`: watch only (disabled)
- Speculation: if Broadcom's results reassure on AI demand, the AI group could rebound sharply.
  Enable it only after Dec 9's results, if they support it.

## 3. Event handling

`config/agent_us.json` blocks new positions on **Dec 9 from 13:30 to 16:00 New York time**,
covering the Fed statement (14:00), the press conference, and the run-up to Broadcom's results
after the close. Positions already open keep their stops and targets. Overnight gaps (for example
after Broadcom's results or the Dec 10 CPI release before the open) can jump past a stop. The
paper broker then fills at the next open, as a real stop order would.

## 4. How this differs from the crypto version

| | Crypto (BTC) | US stocks (SPY, QQQ) |
|---|---|---|
| Hours | 24/7 | 09:30–16:00 New York on weekdays (22:30–05:00 Taiwan time in winter) |
| Costs per side | ~0.42% (retail taker fee + slippage) | ~0.015% plus the spread (commission-free broker, SEC/FINRA fees) |
| Bracket vs costs | Costs eat most of a short bracket | Costs are small against a 4-hour or 1-day bracket |
| Order flow data | Exchange reports the taker side | Estimated from price ticks (trade prints carry no side) |
| Gaps | Rare | Every night, and around earnings and data releases |

Much lower costs are the main reason the stock version may be the better test of whether the
model has any edge: a small advantage isn't eaten by fees.

## 5. Gaps
- No intraday VIX or futures positioning data after Dec 3.
- The FactSet forward P/E and the November earnings figures are aggregates from earlier in the month.
- Alpaca's free data is the IEX exchange only (a few percent of US volume). Prices track the full
  market closely for SPY and QQQ, but volumes and the order book are partial.
