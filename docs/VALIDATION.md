# Validation Standard

This software should not be described as profitable until it survives all of the following with frozen rules and realistic costs.

## Minimum research gates

1. Multiple years covering bull, bear, range, crash, and high-volatility regimes.
2. Chronological train, validation, and untouched test periods.
3. Fixed-configuration rolling evaluation. If parameters are selected in a later research program, select them using training windows only and record every trial.
4. KuCoin fees, spread, slippage, and historical funding stress tests.
5. Results separated by asset, year, direction, setup type, timeframe, and regime.
6. A large enough out-of-sample trade count to estimate uncertainty; a few attractive trades are not evidence.
7. Dependence-aware block bootstrap alongside trade-order Monte Carlo. Calendar clusters keep simultaneous portfolio positions together; empty days do not create more informative evidence.
8. Continuous paper trading using the same signal and cost assumptions.

## Metrics that matter

- expectancy in R after all modeled costs
- profit factor
- maximum drawdown and drawdown duration
- trade count and exposure
- stability across assets and periods
- sensitivity to reasonable parameter changes
- degradation from training to validation to test

## Promotion rule

No parameter set should be promoted because it wins a broad grid search. Prefer broad stable regions over isolated peaks. Any rule changed after viewing test results invalidates that test period and requires a new untouched period.

## Current status

The repository contains a deterministic KuCoin Futures signal engine, a causal backtester, shared versioned paper/backtest trade-management rules, venue guardrails, frozen research campaigns, and automated tests. It does not establish positive expectancy in live trading.

Historical funding and contract-lot/tick rounding are modeled when a complete, validated futures evidence bundle is supplied. The public rate collector alone is insufficient: independently sourced settlement schedules and exact historical mark valuations are also required. A fixed contract specification remains an explicit historical assumption. Maintenance margin, margin mode and liquidation are outside the simulation.

Campaigns freeze input data, configuration, thresholds, code and dependency identities before evaluation. Inputs are retained in SQLite and included in verified backups. Full validation uses a chronological 60/20/20 split and applies cost stress and uncertainty analysis to the final test slice. The rolling evaluation is fixed-configuration, without optimization. The campaign's nonoverlapping windows prevent duplicated periods from being counted as independent evidence.

Paper evaluation uses the actual shared-account admissions, including admission limits and skips. Independent single-market backtests are never labeled a shared-capital portfolio. Policy versions, exact policy settings and strategy provenance must be separated when interpreting outcomes. Current fixed-watchlist studies do not establish a point-in-time historical universe, including delisted markets.

Software checks, a short public-market integration pilot, a sustained operational soak, and a demonstrated trading edge are separate requirements. No software test or local checksum can prove that data were unseen, establish an unseen tail-risk bound, or guarantee future profitability.
