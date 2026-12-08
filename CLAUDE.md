# Standing rules for Claude Code sessions in this repository

- Paper trading and backtests only. Do not change order-execution or live-trading code without the
  owner's review, and never use live (AK) Alpaca keys. Live trading needs a new review first.
- Never print, log, commit or ask for API keys. They live in environment variables: Windows user
  variables on the laptop, `~/.config/tradeagent/env` on a server (`deploy/ta` loads it).
- Ask the owner before anything that spends money: Databento downloads (run `--estimate-only` and
  show the estimate first), Claude API deciders, paid cloud resources.
- Hypotheses H1–H4 and their decision rules are pre-registered in
  `docs/scanner_backtest_results.md`. Report verdicts by those rules; don't change them after
  seeing results.
- On Windows use `.venv\Scripts\python`, not plain `python`. On a server use `deploy/ta ...`.
- Run `python -m pytest -q` before committing.
