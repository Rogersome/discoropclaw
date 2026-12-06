# Market regime and finalists, as of Saturday 6 December 2026

Written by the research ("brain") step. Every figure has a source and a date. Where sources
disagree or are thin, it says so. **Labels:** *Reported* = stated by the cited source.
*Estimate* = a projection or tracker estimate. *Inference* = my reasoning, not a sourced fact.
*Speculation* = a possible catalyst with no confirmed date or outcome.

This is research for a paper-trading system, not investment advice.

## 1. Regime: **crisis**

| Signal | Reading | Date | Label | Source |
|---|---|---|---|---|
| BTC price | Fell below ~$41-42k, lowest since January 2024; briefly ~$41.7k then ~$44.6k | Dec 4-5 | Reported | [CoinDesk](https://coindesk.com/business/2026/12/04/bitcoin-falls-below-usd42-000-leaving-leveraged-traders-and-bitcoin-backed-borrowers-exposed), [Yahoo Finance](https://finance.yahoo.com/technology/article/bitcoin-crashes-below-42000-as-quantum-stocks-big-week-runs-into-an-openai-rumor-014623435.html) |
| Weekly trend | Down ~15% on the week, heading for a 9th straight weekly loss, matching the record streak from May 2022 | Dec 4 | Reported | [CoinDesk](https://www.coindesk.com/markets/2026/12/04/bitcoin-extends-decline-tests-usd50-000-amid-ai-stock-selloff-quantum-resistant-tokens-rally) |
| Sentiment | CoinMarketCap Fear & Greed at a record low of 4; Alternative.me at 6 | Dec 4-5 | Reported | [Decrypt](https://decrypt.co/384578/bitcoin-price-crashes-below-50k-crypto-fear-hits-record-low), CoinDesk (above) |
| Who sold | ~$8.3B net futures selling vs ~$349M net spot selling since Thursday morning (CoinGlass data) | Dec 4-5 | Reported | CoinDesk (above) |
| Dominance | BTC dominance 56%, down from 59% on Tuesday; total crypto market cap ~$1.6T, −9% on the day | Dec 4-5 | Reported | CoinDesk / CoinMarketCap (above) |
| Year to date | BTC down more than 50% in 2026 | 2026 report | Reported | [Henley & Partners](https://www.henleyglobal.com/publications/crypto-wealth-report-2026/bitcoin-treasury-companies-lesson-leverage) |
| Narrative | A quantum-computing rumor (denied by OpenAI) plus an AI-stock selloff; quantum-resistant tokens rallied | Dec 4-5 | Reported | CoinDesk, Yahoo (above), [BabyPips](https://www.babypips.com/news/headline-bitcoin-price-drop-december-2026-quantum-encryption-liquidations) |

*Inference:* Falling BTC dominance during a crash is partly mechanical: stablecoins count in
total market cap, so their share rises when everything else falls. It is not, on its own,
evidence of altcoin strength.

### Inputs I could not pin down for December 2026

| Input | Best available | Gap |
|---|---|---|
| Stablecoin supply | ~$310B (DefiLlama, Jan 16 2026) and a reported record ~$313B (Mar 2026) | No December figure found. A ~$420B "Dec 2026" number exists, but it is a projection, not a reading. Sources: [KuCoin](https://www.kucoin.com/news/flash/stablecoin-market-hits-310-4b-all-time-high-in-early-2026), [Stocktwits](https://stocktwits.com/news-articles/markets/cryptocurrency/stablecoin-market-cap-hits-record-313-billion-amid-us-iran-war/cZdVW32RIII) |
| Funding and open interest | Aggregate crypto OI at a 12-month low ~$284B on Nov 1, longs still paying elevated funding ([CoinMarketCap via CoinStats](https://coinstats.app/news/c91accd8018b3e0304b336eb8e463eb4886c0da2f518227ad2b8916ceee86f3e_CoinMarketCap-says-Bitcoin-leverage-reset-is-complete-as-funding-costs-remain-elevated/)); funding rising inside shrinking OI as of Nov 4 ([Axel Adler Jr.](https://axeladlerjr.com/open-interest-is-falling-funding-rate-has-doubled-pressure-on-longs-is-rising.md)) | Nothing after the Dec 4-5 crash. Whether funding is now negative is the key unknown for the long setup |
| Spot BTC ETF flows | −$314.4M net on Dec 1, the only December day tracked; IBIT −$398.4M ([TFTC tracker](https://www.tftc.io/bitcoin-etf-flows/december-2026)) | No data for Dec 2-5, the crash days |
| ETH price and ETH/BTC | ETH/BTC 0.0284 on Nov 8, weakest since July ([Webull](https://www.webull.com/news/15896443842249728)); ~0.028 "start of December" ([Coinpaper](https://coinpaper.com/39669/ethereum-price-prediction-can-eth-outperform-bitcoin-in-december)) | Coinpaper also has BTC "above $60,000" in early December, which conflicts with CoinDesk's ~$50k on Dec 4. I do not have a reliable ETH price for Dec 5 |
| Macro | Fed funds 3.75-4.00% after a September 2026 hike ([Morningstar, Oct preview](https://www.morningstar.com/markets/what-expect-october-2026-fed-meeting)); Dec 9 FOMC with a 25 bp hike priced at ~85% (CME, late Oct, [Norada](https://www.noradarealestate.com/blog/tag/fed-rate-hike-odds/)) to ~94% ([Kalshi](https://kalshi.com/economics/fed-rate-odds?cb=20261126a), snapshot undated, likely late Nov); November CPI on Dec 10, the day after the decision ([Axis Intelligence](https://axis-intelligence.com/fed-rate-hike-odds-statistics/)) | No post-crash pricing. A hiking Fed in 2026 is a strong macro headwind; verify on CME FedWatch before the meeting |

**Regime verdict: crisis** (*Inference*). The move is fast, record-setting on sentiment and streak
length, and driven by forced derivatives selling. Under the system's own rules, crisis means every
new entry needs the brain's approval and the reflex layer should mostly sit out.
**The correct default this week is flat.**

## 2. Finalists

Five candidates were screened. Two are compiled into live setups, two are watch-only, and one
was rejected.

### F1. BTC capitulation long (setup `btc_capitulation_long`, enabled, long only)

- **Thesis:** Selling was ~24× heavier in futures than in spot (Reported, above). Forced
  liquidation is finite; when it ends, price can snap back quickly, while the downside from a
  flushed market is smaller than before the flush. *Inference.*
- **Asymmetry:** In the setup's own units: the bracket is symmetric (±1σ over 8 hours on 15-minute
  candles), so the asymmetry has to come from the probability. The gate only fires if the fast
  model puts the up-barrier first above 60% after costs.
- **Supply:** No unlocks. *Conditional supply:* Bitcoin treasury companies and Bitcoin-backed
  borrowers can be forced to sell. One reported loan (USBC, 479 BTC with Kraken) had its
  liquidation trigger at **$45,094** ([CryptoSlate](https://cryptoslate.com/kraken-holds-the-instant-liquidation-switch-on-a-crypto-firms-479-bitcoin-if-price-drops-to-45094/)),
  above where BTC traded on Dec 4-5. I do not know whether it was cured or liquidated.
- **Value accrual:** BTC has no cash flows. The case is purely about flows and positioning.
- **Confirmed catalysts:** FOMC decision Dec 9 and CPI Dec 10 (dates Reported). The outcome is
  not confirmed: a hike is ~85-94% priced, so a hold would be a dovish surprise, and a hike with
  more hikes signalled would be a hawkish one.
- **Bear case (built aggressively):** (1) The Fed is hiking into a crash; liquidity is
  tightening, not easing. (2) Spot ETF flows were negative going into the crash, and the
  Dec 2-5 flows are unknown. (3) Treasury-company and collateral selling is conditional supply
  that only shows up *below* trigger prices, and BTC is now below at least one known trigger.
  (4) Record-low sentiment is widely reported, so "buy extreme fear" is a crowded idea.
  (5) Nine straight weekly losses can become ten. A trend this persistent is the base case, not
  the exception.
- **Invalidation:** a new low under the Dec 4-5 low (~$41k) led by spot rather than futures
  volume; renewed spot ETF outflows; a hawkish Dec 9.

### F2. BTC trend short (setup `btc_trend_short`, enabled, short only)

- **Thesis:** Continuation. Every input in the bear case above, plus the regime itself: short
  failed rallies inside a falling trend. *Inference.*
- **Asymmetry:** Weak. Shorting after a −15% week into record-low sentiment is the side of the
  trade most exposed to a squeeze. This setup exists so the system is not structurally long-only
  into a downtrend; expect the gate to block it most of the time.
- **Bear case for the short:** funding may already be negative after the crash (unknown), any
  dovish Fed surprise, and the quantum rumor was denied, so a narrative-driven leg could reverse.
- **Invalidation:** BTC reclaims and holds ~$50k (the Dec 4 level before the drop) on spot
  volume; spot ETF inflows for several days; deeply negative funding.

### F3. ETH/BTC mean reversion (setup `eth_btc_mean_reversion`, watch only)

- **Thesis:** ETH/BTC ~0.028, near multi-month lows (Reported, sources above).
- **Catalyst:** Glamsterdam upgrade. **Speculation:** no confirmed mainnet date; "late January or
  early February 2027" at the earliest per developers ([CoinStats](https://coinstats.app/news/851c6b21ee7fd4bbfde7da91d6b2e70631b48a5dc47c43119d7049f30e666045_Blockchain-Upgrades-to-Watch-in-2027-Ethereum-Cardano-and-More/)).
- **Value accrual:** fee burn, which has been weak since activity moved to L2s. *Inference.*
- **Bear case:** ETH/BTC has trended down for years; in risk-off phases ETH usually falls more
  than BTC; upgrades slip.
- **Why watch only:** it is a relative-value trade and the agent trades one symbol at a time.
- **Invalidation:** a weekly close below ~0.026, or Glamsterdam slipping past Q1 2027.

### F4. HYPE unlock vs buyback (setup `hype_unlock_absorption`, watch only)

- **Supply (confirmed schedule):** 9.92M HYPE to core contributors on the 6th of each month,
  including **today, Dec 6**, estimated at ~$610-660M ([The Coin Republic](https://www.thecoinrepublic.com/2026/11/29/crypto-token-unlocks-750m-in-altcoin-releases-loom-in-december/), [CoinGabbar](https://www.coingabbar.com/en/december-2026-token-unlocks)). *Estimate* (depends on price).
- **Value accrual:** real. Trading fees fund buybacks; ~$58-80M of monthly revenue has been
  reported at various points in 2026 ([dev.to analysis](https://dev.to/mrnasdog/hyperliquid-hype-the-buyback-is-bigger-than-the-unlock-8eg), [Invezz, Sep 2026](https://invezz.com/news/2026/09/09/why-is-hyperliquid-price-still-rising-after-an-820-million-token-unlock/)).
  Crash weeks raise perp volume and therefore fees. *Inference.*
- **Bear case:** at that revenue rate, monthly buybacks are an order of magnitude smaller than
  the monthly unlock's dollar value; one analyst calls HYPE net inflationary unless volume rises
  an order of magnitude. Other analysis points to a buyback fund several times the size of a
  single unlock ([DEXTools](https://www.dextools.io/news/hyperliquid-hype-unlock-july-2026-buyback-fund-onchain-data)). The sources disagree.
- **Why watch only:** I have no December price, and the venue and data feed for HYPE are not
  verified on Coinbase.

### F5. Quantum-resistant tokens: **rejected**

- Rallied on a rumor that OpenAI denied (Reported, above). The earlier quantum rally of April 2026
  ([CoinDesk](https://www.coindesk.com/markets/2026/04/01/the-first-winners-of-the-quantum-crypto-debate-are-already-clear-and-some-of-them-are-up-50))
  was also narrative-driven.
- No evidence of usage, fees or value accrual found. The rally is narrative and flow, and the
  tokens are thin. The obvious trade is a short, but borrow and liquidity are unverified. It does
  not pass the "does value accrue to the token" test.

## 3. Other dated items (not traded)

- **GENIUS Act takes effect January 18, 2027.** Reported by one aggregator calendar
  ([CoinStats](https://coinstats.app/news/e938c09c386be3a7ff219cc6de5b681313f6bd31f44c4e08708edc7ee3e1eb29_Crypto-Calender-2027-Key-Dates-for-Bitcoin-Ethereum-and-New-Rules/)); verify against the statute.
- **Other December unlocks:** Bitway (BTW, Dec 2, ~$134-157M), plus HBAR, ZRO, CRO and
  PIEVERSE. *Estimates* from trackers (sources in F4).

## 4. What the live system does with this

`config/setups.json` holds F1-F4, with F3 and F4 disabled. On 15-minute candles the fast model
scores F1 and F2 every candle. Because the regime is crisis, any entry must also pass Claude Opus
5.5's review, and the hard risk layer caps any position at 20% of equity. The expected behaviour
this week is very few trades.
