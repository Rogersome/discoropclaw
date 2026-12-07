# tradeagent: spec, architecture and build plan

Status: paper trading only. There is no live exchange adapter in this repo, on purpose (see "Live gate").
For US stocks, `tradeagent/alpaca_broker.py` sends orders to Alpaca's **paper** account (fake
money, real order handling). It is fixed to the paper endpoint and refuses live keys.

The original brief asked for this to be built through AgenKit (agenkit.xyz). That site did not
resolve from the build environment and a web search could not confirm what it is, so nothing was
installed from it. The six phases it describes (spec, architecture, plan, test-first build, review,
ship) are followed by hand below. Each phase maps to files you can read and check.

## Phase 1: Spec

### What the system does

1. **Research (slow, the "brain").** A person or Claude Opus 5.5 reads the market and writes
   finalists (setups) to `config/setups.json`. Each setup has a thesis, allowed directions,
   a horizon and an invalidation. See `research/`.
2. **Reflex (fast, every candle).** On each closed candle the agent builds a compact snapshot of
   the market state and asks a fast typed decision model (TypeSafe Jev, or the offline heuristic)
   to score every setup in one call.
3. **Gate (code, deterministic).** Code decides whether to fire. The model never places orders.
4. **Risk (code, deterministic, last word).** Every order passes the risk layer. The model cannot
   change, skip or loosen it.
5. **Escalation (slow, rare).** In a crisis regime, or when confidence in an open position drops,
   the decision goes to Claude Opus 5.5, which can only approve, shrink or veto. It can never add
   size.
6. **Nightly review.** Brier score, calibration table, fills, misses. Proposed changes are
   written to a file and only take effect when the operator approves them.

### Decision schema (what the fast model returns per setup)

| Field | Type | Values |
|---|---|---|
| `regime` | choice | `trending`, `mean_reverting`, `high_vol`, `crisis` |
| `direction` | choice | `long`, `short`, `neutral` |
| `toxic_flow` | bool | `true` / `false` |
| `setup_quality` | score | integer 0 to 3 |
| `risk_state` | choice | `safe`, `near_limit`, `halt` |

Each choice comes with a probability for every option. The **direction question has a precise,
checkable meaning**, so its probability can be used for Kelly sizing and scored later:

> Over the next `horizon` candles, which is hit first: price up by `barrier_k × σ_h` (long wins),
> price down by `barrier_k × σ_h` (short wins), or neither before the horizon ends (neutral)?

`σ_h` is the per-candle realized volatility times `sqrt(horizon)`, computed by the state engine.
This is a triple-barrier label: the review can compute the true answer for every past decision
from candle data alone.

### Gate (all must hold to open a position)

- `setup_quality >= 2`
- `direction` is `long` or `short`, is allowed by the setup, and its calibrated probability `> 0.60`
- `risk_state` is `safe`, where risk_state is the **worse** of the model's answer and the
  deterministic risk layer's answer (the model can make it stricter, never looser)
- `toxic_flow` is false (an addition to the original brief: trading into adverse flow is a known
  way to get picked off)
- Kelly size after costs is positive

### Sizing

Fractional Kelly on the three barrier outcomes (win, loss, timeout), with fees and slippage taken
out of each outcome, solved exactly for the growth-optimal fraction and then multiplied by
`kelly_multiplier`, which is capped at 0.25 (quarter Kelly). Notional = risk fraction × equity ÷
(stop distance + costs), then clamped by the risk layer.

### Hard risk layer (defaults, `config/agent.json`)

| Limit | Default | Effect |
|---|---|---|
| Max drawdown from equity peak | 15% | Trips the kill switch. Latching: needs an operator reset |
| Max position notional per symbol | 20% of equity | Orders are clamped |
| Max gross notional | 50% of equity | Orders are clamped |
| Max daily loss | 3% of start-of-day equity | No new risk until the next UTC day |
| Kill switch file | `KILL` in the run directory | No new risk while it exists |
| Stale data | snapshot older than 2 candles | No new risk |

Reduce-only orders (closing or shrinking a position) are always allowed, even when halted, so the
system can always get flat.

### Escalation to Claude Opus 5.5

Triggered when:
- the model says `regime = crisis` and the gate would otherwise fire (a new entry needs approval), or
- a position is open and the model's calibrated probability for that position's direction falls
  below 0.60 (thesis weakening: hold, reduce or exit?)

Low confidence with no position is not escalated: it is simply no trade. That keeps the expensive
call for moments that matter. Escalations are rate limited per setup and per day. Any failure
(timeout, refusal, bad output, no credentials) is treated as **veto** for entries and **hold** for
open positions, whose hard stop, target and time barriers stay active in code.

### Out of scope (deliberately)

- Live order placement (see "Live gate").
- Automatic self-modification. The nightly review writes proposals; the operator approves them.

## Phase 2: Architecture

```
            slow (minutes to hours)                     fast (every candle)
┌──────────────────────────────────┐      ┌───────────────────────────────────────────┐
│ research/*.md  →  config/setups.json ──▶ │ data.py  →  state_engine.py  →  decider.py │
│ (Opus 5.5 / operator)            │      │  candles     snapshot <400 tok   Jev or     │
└──────────────────────────────────┘      │  book                           heuristic   │
                 ▲                        │                ↓                            │
                 │                        │  policy.py (calibrate, gate, Kelly)         │
                 │                        │                ↓            ↘ escalation.py │
                 │                        │  risk.py (RiskGuardedBroker) ←  Opus 5.5     │
                 │                        │                ↓              approve/shrink │
                 │                        │  broker.py (PaperBroker)        /veto only   │
                 │                        │                ↓                            │
                 │                        │  journal.py (decisions, fills, candles)     │
                 │                        └───────────────────────────────────────────┘
                 │                                         ↓
        operator approves ◀── review.py (nightly: Brier, calibration, fills, misses, proposal)
```

Module boundaries:

| Module | Pure? | Depends on |
|---|---|---|
| `config.py` | yes | nothing |
| `schema.py` | yes | pydantic |
| `state_engine.py` | yes | numpy |
| `policy.py` | yes | schema, config |
| `risk.py` | yes (plus a file check for the kill switch) | config |
| `broker.py` | yes | nothing |
| `decider.py` | heuristic: yes; Jev: HTTP | schema, state_engine |
| `escalation.py` | no (Anthropic API) | schema |
| `loop.py` | orchestration | all of the above |
| `review.py` | yes (reads journal files) | schema |
| `data.py` | no (Coinbase public REST) | requests |

The risk layer is enforced at the broker boundary: `loop.py` only ever holds a
`RiskGuardedBroker`, so there is no code path that sends an order without the check.

## Phase 3: Build plan

| Step | Files | Done when |
|---|---|---|
| 1 | `config.py`, `schema.py` | Schema round-trips; invalid values rejected |
| 2 | `state_engine.py` | Causality test passes (appending future data never changes a past snapshot); snapshot under 400 tokens |
| 3 | `policy.py` | Gate truth table; Kelly matches closed form for two outcomes; quarter-Kelly cap holds |
| 4 | `risk.py`, `broker.py` | Drawdown trips kill switch and latches; reduce-only always allowed; clamps |
| 5 | `decider.py`, `escalation.py` | Fail-closed on every error path; Opus cannot raise size |
| 6 | `loop.py`, `journal.py` | End-to-end replay on synthetic data; every decision journaled |
| 7 | `review.py` | Brier score and calibration correct on known inputs; proposal file written |
| 8 | `data.py`, `cli.py` | Coinbase payload parsing on fixtures; CLI runs replay and review |

## Phase 4: Test-first build

`tests/` holds one test file per module. Run `python -m pytest -q`.

## Phase 5: Review

See "What could I be wrong about?" in `README.md` and the open questions in `research/`.

## Phase 6: Ship

Paper only. To run: see `README.md`.

### Live gate (what has to be true before real money)

1. At least 30 days of paper trading with the real Jev endpoint and real Coinbase data.
2. Direction Brier score better than the climatology baseline (always predicting the base rates)
   on that paper period, per setup.
3. Paper P&L positive **after** fees and modelled slippage, and realized slippage within 2× the model.
4. A live `Broker` implementation written, reviewed and tested against the exchange sandbox.
5. The operator signs off in writing on the risk limits.

None of these are met today. For US stocks, item 4 has a paper-only step: the Alpaca paper broker
(`paper-scanner --broker alpaca-paper`), approved by the operator on 2026-12-07 for paper use.
Pointing it at a live account is a separate change that needs a new review.
