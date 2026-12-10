# discoropclaw

Two things live here:

1. **`tradeagent/`**: a two-speed crypto trading agent. Slow research and nightly review
   (Claude Opus 5.5) sit on top of a fast typed decision model scored on every candle (TypeSafe
   Jev, or an offline heuristic). A gate in code decides when to fire, and a hard risk layer in
   code has the last word on every order. **Paper trading only.**
2. **`bot.py`**: the original BTC RSI signal script that posts to Discord (described at the end).

| Read this | For |
|---|---|
| [`docs/SPEC.md`](docs/SPEC.md) | Spec, architecture, build plan, and the "live gate" checklist before real money |
| [`research/2026-12-06-market-research.md`](research/2026-12-06-market-research.md) | Current regime (crisis), finalists with theses, catalysts, bear cases and invalidations, all with dated sources |
| [`config/setups.json`](config/setups.json) | The finalists compiled into setups the live agent scores |
| [`config/agent.json`](config/agent.json) | Every threshold: gate, risk limits, costs, escalation, decider |

## Quick start

```bash
pip install -r requirements.txt
python -m pytest -q                                   # 213 tests, offline

# End-to-end on synthetic data (plumbing only; says nothing about edge)
python -m tradeagent replay --synthetic 4000 --no-brain --run-dir runs/demo
python -m tradeagent review --run-dir runs/demo       # writes runs/demo/review/*.md and a proposal

# Paper trade on live public market data (no exchange account or key needed)
python -m tradeagent paper --product BTC-USD --run-dir runs/paper                    # Coinbase
python -m tradeagent paper --product BTC-USD --exchange kraken --run-dir runs/paper  # Kraken
```

If your network blocks one exchange (a certificate named like `rpz...-landing` means a DNS filter
is serving a "blocked" page), use the other with `--exchange`.

Fees: `costs.taker_fee_bps` in `config/agent.json` is set to a conservative 40 bps per side, closer
to what a small retail account pays than to institutional rates. Set it to your actual tier.

The paper loop wakes 2 seconds after each candle closes (15-minute candles by default), so leave it
running under `tmux`, `systemd` or similar. Run `review` once a day. To run it on a cloud server
(Google Cloud free trial or any Ubuntu VPS), see [docs/server_google_cloud.md](docs/server_google_cloud.md)
and the scripts in `deploy/`. To leave the laptop running unattended (Windows kept awake, the
one-year Alpaca backtest plus the forward test, restarted after network drops, logs in `runs/logs/`):
`.venv\Scripts\python deploy\laptop_day.py`. Plug the laptop in and keep the lid open.

**`CERTIFICATE_VERIFY_FAILED` / "self-signed certificate"?** Antivirus HTTPS scanning, a work VPN or
a proxy is re-signing HTTPS traffic. `pip install -r requirements.txt` installs `truststore`, which
makes the agent verify against your operating system's certificate store (the one your browser
uses). Check in a browser that the certificate's issuer is something you recognise. Never turn
verification off.

## Live dashboard

Run the agent in one terminal and the dashboard in another:

```bash
python -m tradeagent paper --product BTC-USD --exchange kraken --run-dir runs/paper
python -m tradeagent ui    --run-dir runs/paper --exchange kraken     # opens http://127.0.0.1:8765
```

It shows, for the latest candle, each setup's probabilities (long first / short first / neither),
every gate check with a pass or fail and the value behind it, the risk layer's state, the open
position with its stop and target, and what Opus decided when it was asked. Below that: the price
with entries and exits, each setup's confidence over time against the 60% fire line, an activity
feed, the full decision log, and the exact state text sent to the model. It updates every 3
seconds and has a **Stop new risk** button that creates the `KILL` file.

The dashboard only reads the journal. It listens on `127.0.0.1` only, and the stop/resume button
needs a token that is embedded in the page, so other websites cannot press it. To watch decisions
more often, run the agent with `--granularity 60` and its own `--run-dir`: setup horizons are
counted in candles, so a shorter candle also shortens every horizon.

## US stocks (SPY and QQQ)

The same agent trades US stocks with data from [Alpaca](https://alpaca.markets)'s free plan
(the IEX feed). It needs keys from a free paper-trading account; a paper-only account needs just an
email address. Set them as user environment variables `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY`.

```bash
python -m tradeagent paper --product SPY,QQQ --exchange alpaca \
    --config config/agent_us.json --setups config/setups_us.json --run-dir runs/us
```

- **One process, several symbols:** each symbol gets its own folder (`runs/us/SPY`, `runs/us/QQQ`)
  with its own paper account, risk limits and journal.
- **Regular session only:** decisions happen only on 09:30-16:00 New York candles. Outside those
  hours the agent waits without calling the model, so there is no cost overnight or at weekends.
- **Time exits count trading candles**, so a 16-candle horizon is 4 trading hours even across a
  night. Overnight gaps can jump past a stop; the paper fill then happens at the next open.
- **No new positions in the last 15 minutes** before the close (`entry_cutoff_minutes`), and none
  inside `blackouts` (the Fed decision and Broadcom earnings on Dec 9 are preset in
  `config/agent_us.json`).
- **Costs:** about 0.5 bps fees and 1 bp slippage per side, plus the quoted spread. This is far
  below crypto's ~42 bps, which is why stocks may be the fairer test of whether the model has an edge.
- **Order flow** for stocks is estimated from price upticks and downticks, because trade prints
  carry no buy/sell side.
- Research: `research/2026-12-06-us-equities.md`.

## Stocks-in-play scanner (US)

`tradeagent/scanner.py` picks the tickers to trade each day; `config/scanner_us.json` holds every
threshold, weight, toggle and schedule.

1. **Universe filters:** price $2-$200, 20-day average dollar volume >= $20M, spread <= 0.3%,
   14-day ATR% within 1.5-12%, daily data current, and ETFs / leveraged ETFs / OTC / halted names
   excluded (each toggleable).
2. **Pre-market ranking (09:00-09:25 New York):** gap vs the previous regular-session close (the
   absolute value is scored, the sign is the long/short bias), time-of-day relative volume (volume
   since 04:00 against the average over the same clock window on the last 20 sessions, never
   against full days) and an optional news flag. Each feature becomes a percentile rank across
   candidates, combined with configurable weights; the top 15 make the list.
3. **Intraday refresh** every 5 minutes with intraday relative volume and % change; tickers with an
   open position stay on the list.

**No look-ahead:** every scan cuts all its inputs at `scan time - data_lag_min` (15 min, matching
the free plan's SIP delay) before anything else; tests feed future data at four scan times and
prove the output does not change, and a guard test proves that check can fail. **Audit:** each
scan appends a deterministic record to `scans.jsonl`: inputs, filter values, percentile ranks,
scores, the list, every exclusion with its reason, the config fingerprint and the code version.

```bash
python -m tradeagent scan --at "2026-12-04 09:25"          # or --at now
python -m tradeagent backtest --days 5                       # quick check first
python -m tradeagent backtest --days 60                      # SPY+QQQ vs the watchlist
```

**Data sources:** `--source alpaca` (free paper-account keys) or `--source databento` (API key in
`DATABENTO_API_KEY`; new accounts get free credit). Databento gives a point-in-time universe (every
symbol that traded each day, including later-delisted ones). Its US equity definitions carry no
CFI codes, so ETFs, warrants, units and preferreds are typed with Nasdaq Trader's public symbol
directory (downloaded to `cache/databento/symdir`, refreshed every 3 days). That list is today's:
symbols delisted since cannot be typed and are kept as stocks (counted in the run notes).
Every Databento download is priced first and the run stops before `--max-cost` (default $20);
a paid download is saved before it is processed, so nothing is bought twice. `--estimate-only`
prices a run without downloading the intraday data, and `--check` verifies the datasets and the
symbol directory. Example: `python -m tradeagent backtest --source databento --days 60 --estimate-only`.

Results of the 60-session Databento run, with its data limitations: [docs/scanner_backtest_results.md](docs/scanner_backtest_results.md). `python -m tradeagent inspect-backtest <run>` breaks any run down.

Costs and spreads (since the first results): fills pay half the latest quoted spread plus 0.01% slippage per side, a new entry needs a quote from the last 30 minutes with a spread under the scanner's limit, pre-market lists are not filtered on spread (`premarket_max_spread_pct` to change that), and relative volume is unknown when the usual volume in the window is under `rvol_min_baseline_volume` shares. `--flat-slippage` and `--no-entry-spread-check` restore the first version's cost model.

**Forward test (live, paper only).** With Alpaca keys set, run this before the US open
(09:25 New York is 22:25 Taiwan time in winter):

```
python -m tradeagent paper-scanner                 # H2: the 09:25 list's long names, entries before 12:00
python -m tradeagent paper-scanner --mode scanner  # the watchlist refreshed every 15 minutes
python -m tradeagent paper-scanner --broker alpaca-paper  # orders to your Alpaca PAPER account
```

With `--broker alpaca-paper` the orders go to Alpaca's paper account: fake money, real order
handling, whole shares, and the account's own cash and positions.
- It is fixed to the paper endpoint and refuses live keys (`AK...`).
- Every order still passes the risk layer and the kill switch.
- It treats the paper account as its own: positions it did not open are closed at start, and a
  safety close runs at the 15:45 step.
- Results go to `runs/forward-<mode>-alpaca`.

- Each day it scans at 09:25 with Alpaca's consolidated SIP data. The free plan delays that data
  by 15 minutes, the same delay the backtest assumes.
- It decides at every 15-minute candle close on live IEX candles, with the backtest's rules and
  the offline heuristic decider (`--decider claude` costs API credits).
- After the close it writes `runs/forward-<mode>/trades.csv`, which
  `python -m tradeagent inspect-backtest runs/forward-<mode>` breaks down.
- Fills are simulated; no order is sent to any broker.
- Leave it running across days. A restart continues with the same cash, but a position open at
  that moment is dropped.

The backtest compares the current selection (SPY + QQQ) with the scanner's watchlist using the
same entry and exit logic (`config/setups_scanner.json` templates, the offline heuristic decider,
the gate, risk limits, flat 15 minutes before the close) and 0.05% slippage per side (configurable).
It writes `report.md`, `report.json`, `trades.csv` and every scan's audit record. Data is cached in
`cache/alpaca`, so re-runs are fast. Known data limits are listed at the end of every report:
today's asset list (survivorship), spreads checked only for top-ranked names, no halt history,
ETFs recognised by name.

## One dashboard for every run

`python -m tradeagent ui --run-dir runs` finds every run under `runs/` (for example `opus`,
`opus-1h`, `us/SPY`, `us/QQQ`) and shows a selector. Each run's `run_meta.json`, written when the
agent starts, tells the dashboard and the review which config, setups and data source the run used.
For runs started before `run_meta.json` existed, add `--exchange kraken` for their live price.

## How a candle is handled

1. **Snapshot** (`state_engine.py`): candles, order book and trades become one compact line of
   well under 100 tokens by a conservative estimate (limit 400). Only data timestamped at or before the decision time is used;
   a test checks that adding future data never changes a snapshot.
2. **Decide** (`decider.py`): one call scores every setup: `regime`, `direction`, `toxic_flow`,
   `setup_quality` (0-3), `risk_state`, with a probability for each option. The direction
   probability means "which of ±k·σ is hit first within the horizon", so it can be scored later.
3. **Gate** (`policy.py`): fire only if quality ≥ 2, calibrated direction probability > 0.60,
   risk state `safe` (the worse of the model's and the code's view), no toxic flow, and a positive
   Kelly size after fees and slippage. Size = quarter Kelly, capped by the risk layer.
4. **Escalate** (`escalation.py`): in a crisis regime, or when confidence in an open position
   drops below 0.60, Claude Opus 5.5 reviews it and can approve, shrink or veto. It can never add
   size. Any failure counts as a veto for entries and a hold for open positions.
5. **Risk** (`risk.py`): 15% max drawdown (latching kill switch), 20% max position, 50% max
   gross, 3% max daily loss, a `KILL` file, and a stale-data check. Closing orders are always
   allowed.
6. **Journal** (`journal.py`): every decision, escalation, fill, trade and candle is saved as JSONL
   under `<run-dir>/journal/`.

## Who makes the decision

`config/agent.json` → `decider`:

| Setting | Default | Meaning |
|---|---|---|
| `kind` | `claude` | The model whose answers drive trades: `claude`, `heuristic` (offline) or `jev` |
| `claude_model` | `claude-opus-5-5` | Opus 5.5. `claude-sonnet-5-5` and `claude-haiku-5-5` also work and cost less |
| `claude_effort` | `medium` | How hard it thinks: `low` to `max`. Higher costs more and takes longer |
| `shadows` | `heuristic`, `jev` | Also scored on every candle and journaled, but never trade. `jev` is skipped until `TYPESAFE_API_KEY` is set |

**Credentials for Claude.** A Claude Console account (platform.claude.com) with API credits, which
is separate from a claude.ai subscription. Either create a key at
https://platform.claude.com/settings/keys and set `ANTHROPIC_API_KEY`, or sign in with the `ant`
CLI (`ant auth login`). On Windows the key is simplest:

```powershell
[Environment]::SetEnvironmentVariable("ANTHROPIC_API_KEY", "<your key>", "User")   # then open a new window
```

**What it costs.** Opus 5.5 is $4 per million input tokens and $20 per million output tokens
(output includes its thinking). One decision is roughly 2-3K tokens in and 1-3K out, so about
$0.03-0.07, or roughly $3-7 a day on 15-minute candles (estimate; the dashboard and the review
show what was actually recorded). Opus escalations are separate and capped at 24 a day.

**What happens at startup.** `paper` makes one real test decision and prints the model's answer,
its speed and its cost, or the error and how to fix it. Each candle prints one summary line.
Paper entries fill at the live price after the model has answered, not the price before it.

**What-if thresholds.** `review` replays every forecast, traded or not, as the trade a gate with
another confidence threshold (always, 40% ... 70%) would have opened, one at a time, with fees and
slippage charged, and prints the result. Each table starts with the typical bracket size against the
round-trip cost: when a trade that hits its target still loses money, no threshold can help, and the
fix is a longer horizon (bigger moves) or lower fees. This is how the system learns from the trades it
did not take.

**Comparing models.** `review` adds a table with every model's Brier score on the same candles.
Whichever model beats the base rates over a few hundred resolved decisions earns the right to
drive trades; possibly none will.

**Replays always use the offline heuristic.** A language model would cost money on every
historical candle, and it may remember what the price did next, which makes a backtest look better
than reality.

**TypeSafe Jev.** Set `TYPESAFE_API_KEY`. The request and response format in `decider.py`
(`build_request`, `parse_answers`) is **unverified**: the TypeSafe API was not reachable from the
build environment. Check it against TypeSafe's documentation first.

## Operator controls

| To | Do |
|---|---|
| Stop adding risk now | `touch <run-dir>/KILL` (delete it to resume) |
| Resume after the drawdown kill switch | `python -m tradeagent reset-kill --run-dir <run-dir> --note "why"` |
| Install a calibration the review proposed | `python -m tradeagent approve --proposal <file> --note "why"`, then restart |
| Change limits | Edit `config/agent.json`; unknown keys are rejected; Kelly multiplier above 0.25 is rejected |

Nothing changes the live configuration without one of these steps. The nightly review proposes
changes; it does not apply them.

## What could I be wrong about?

Ranked by how much each one could hurt. The design aims for a system that survives over one that
looks profitable.

1. **There is no demonstrated edge.** The offline heuristic has none: on 7,892 resolved synthetic
   decisions its Brier skill against the base rates was −0.004 and +0.010. Jev's edge is untested
   because its API was unreachable. The speed and calibration claims in the original brief
   ("81 ms", "calibrated probability") are the vendor's, unverified here; TypeSafe's own material
   reportedly says about 100 ms. Treat every number as unproven until 30 days of paper trading
   beat the base rates (see the live gate in `docs/SPEC.md`).
2. **Probabilities are uncalibrated at the start, and they drive sizing.** The calibrator starts as
   the identity map and needs 200+ resolved decisions before the review will fit one. Until then,
   overconfidence goes straight into Kelly. Mitigation: quarter Kelly plus the 20% cap. Consider
   setting `kelly_multiplier` to 0.1 for the first weeks.
3. **Kelly is not really what sizes trades.** With brackets of one or two σ, quarter Kelly asks
   for something like 25× leverage, so the 20% position cap almost always binds. The tests caught
   that this made an Opus "reduce" useless, which is now fixed by applying the cap first, but it
   means the cap, not Kelly, is your real risk dial.
4. **Slippage is modelled as 2 bps.** In a liquidation cascade it can be ten times that. A market
   order's real cost in a crisis is the biggest gap between paper and live results.
5. **The catalysts may already be priced in.** A Dec 9 hike is ~85-94% priced. "Buy record-low
   sentiment" is a widely reported, crowded idea. The long setup's edge, if any, has to come from
   the timing of when forced selling ends, not from the headline.
6. **Value accrual is weak in both live setups.** BTC has no cash flows, so both BTC setups are
   about flows and positioning. HYPE has real buybacks, but sources disagree on whether they
   cover the unlocks.
7. **The research has data gaps.** No December stablecoin, funding or open-interest readings; ETF
   flows for only one December day; conflicting ETH figures. See the table in the research note.
8. **The labels in the review favour stops.** When one candle touches both barriers, the
   backtest assumes the stop hit first and the review marks the decision ambiguous. That is
   conservative, but it is still a bias.
9. **The nightly loop can overfit.** One day of data is not enough to recalibrate. That is why the
   review needs 200 resolved decisions and an operator approval before anything is installed.
10. **AgenKit was not used.** The brief asked for the build to go through agenkit.xyz. The site
    did not resolve and its identity could not be confirmed, so nothing was installed from it. The
    six-phase discipline it describes was followed by hand in `docs/SPEC.md`.

## Layout

```
tradeagent/   config, schema, state_engine, decider, policy, risk, broker, escalation,
              loop, journal, review, data (Coinbase, Kraken, Alpaca, CSV), synth, cli,
              scanner (stocks in play), universe (Alpaca history + cache), databento_source, backtest,
              dashboard (.py server + .html page)
tests/        one test file per module (213 tests)
config/       agent.json + setups.json (crypto), agent_us.json + setups_us.json (US stocks),
              scanner_us.json + setups_scanner.json (stocks-in-play scanner and its templates),
              calibration.json (after approval)
research/     dated market research behind the setups
docs/SPEC.md  spec, architecture, build plan, live gate
bot.py        legacy RSI → Discord alert script
```

---

## Legacy: BTC RSI signal bot (`bot.py`)

Checks the BTC-USD spot price on Coinbase, computes RSI(14) on 1-minute candles, and posts BUY
(RSI < 30), SELL (RSI > 70) or HOLD to a Discord webhook. It prompts for the webhook URL with
`getpass`, so the URL is not echoed or saved.

```bash
pip install requests pandas ta
python bot.py
```

Limitations: the signal is a bare RSI threshold, the "confidence" values are hardcoded, it does
not place trades, and it runs a single cycle per invocation. It is informational only.
