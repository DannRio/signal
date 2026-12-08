# Timeframe profiles and controlled comparisons

## What changed in 2.4.0

The scanner now records the chosen timeframe profile and a plan derived from the
actual configuration. Live Signal, Market Scanner and Backtest & Validation expose
the same selector and preview. The API and CLI use the same resolver.

The strategy is still directional regime classification followed by either a
breakout or pullback entry. Profiles do not add a different strategy, optimize
thresholds, or demonstrate a trading edge. The original 15m baseline remains the
default. Existing paper positions keep their frozen management policy.

| Profile ID | Entry candles | Required context | Weights in displayed order | Maximum holding at default 96 bars |
| --- | --- | --- | --- | --- |
| `intraday_15m` | 15m | 1h, 4h | 1/6, 2/6, 3/6 | 24 hours |
| `intraday_30m` | 30m | 1h, 4h | 1/6, 2/6, 3/6 | 48 hours |
| `intraday_15m_daily` | 15m | 1h, 4h, 1d | 1/10, 2/10, 3/10, 4/10 | 24 hours |
| `intraday_15m_weekly` | 15m | 1h, 4h, 1w | 1/10, 2/10, 3/10, 4/10 | 24 hours |

Daily and weekly are separate experiments. Selecting more timeframes changes all
normalized weights and may replace the highest-context veto. The preview shows
these consequences before the scan. Manual edits switch the UI to Custom.

Every required timeframe must have at least the configured minimum closed bars
(220 by default), complete indicator warm-up and valid data. With default settings:

| Timeframe | Minimum closed history span |
| --- | --- |
| 15m | 55 hours |
| 30m | 110 hours |
| 1h | 220 hours |
| 4h | 880 hours, about 36.7 days |
| 1d | 220 days |
| 1w | 1,540 days, about 4.2 years |

Those spans are warm-up requirements, not suggested evaluation durations. Weekly
context will exclude contracts without that much valid history. Required contexts
are never dropped to manufacture a usable signal. More historical rows may be
needed before a research evaluation starts, because only already closed context
candles can be used at each decision time.

## Input rules

- `7D` and `7d` mean exchange weekly candles and canonicalize to `1w`, using the
  existing Monday UTC weekly boundary. They do not mean a rolling seven-day window.
- `1D` canonicalizes to `1d`.
- `1M` is rejected as unsupported monthly input, rather than silently becoming
  one-minute `1m`.
- Contexts must be strictly higher than execution. Duplicate/equivalent durations
  such as `1h,60m` or `1w,7D` are rejected so a timeframe cannot vote twice.
- Named profiles reject contradictory explicit fields. Use `custom` for deliberate
  changes; an explicit empty context list means execution-only analysis.

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher profiles
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher profiles --profile intraday_30m
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher profiles --profile custom --execution-timeframe 15m --context-timeframes '30m,1h,4h'
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher scan --profile intraday_15m --symbols 'BTC/USDT:USDT,ETH/USDT:USDT'
```

The `profiles` command does not create a database or request market data. A named
selection also works with `monitor`, `benchmark`, `backtest-live` and `validate`.
API metadata is available through authenticated `GET /v1/strategy/profiles` and
`POST /v1/strategy/preview`; it remains available while a monitor owns market access.

## How to read the decision stages

| Stage | What the explanation establishes |
| --- | --- |
| Candle data | Requested timeframe states were produced, or required data/features were unavailable. Detailed original diagnostics remain attached. |
| Market regime | The recorded weighted classification is directional, ranging or transitioning. |
| Timeframe agreement | The engine recorded a direction permitted by consensus and the execution/highest-context vetoes, or recorded an alignment block. |
| Entry setup | The recorded setup is a breakout, pullback, or still waiting. Individual unrecorded candle checks are not invented. |
| Risk plan | The engine produced a plan, rejected its stop/size/risk requirements, or did not reach planning. |
| Quote and contract qualification | The scanner recorded executable quote, contract and validity checks; Live Signal has not performed this stage. |

An actionable scan is qualified **at its observation time**, subject to its recorded
expiry. Opening a saved decision does not fetch another quote or renew validity.
Live Signal LONG/SHORT remains `signal_only`; a watch candidate has not completed
the trigger or risk plan. Original reasons and warnings remain visible.

Explanations use the configuration saved with the scan. Older records without that
configuration do not substitute today's thresholds or weights. Contributions are
computed from recorded timeframe scores; their displayed rounded values are not
an independently calibrated prediction. Neither confidence nor consensus is a win
probability. Funding, liquidation, order-book depth and combined portfolio exposure
are outside scanner qualification.

## Compare profiles on a common research calendar

Start from `examples/profile-comparison.json`. It is an illustrative specification,
not evidence that its datasets exist or that the selected dates are unseen.
Record prior trials and prior inspection honestly before freezing it.

1. Select the same fixed market list for every profile. Include the baseline and
   only predeclared experiments. Obtain every timeframe in the union of those
   profiles for every market.
2. Set explicit UTC train, validation and test boundaries. Windows use inclusive
   start and exclusive end. The entire calendar is shared across profiles; boundaries
   must align with every execution grid.
3. Supply at least the configured closed history before train starts for every
   timeframe, plus continuous coverage through the test period. A missing daily or
   weekly history causes freeze to fail; no market or context is silently removed.
4. Use the same strategy config, equity, risk, fees, slippage and costs across all
   profiles. Supply complete historical contract/funding evidence per market when
   available. Missing funding remains unmodeled, not zero.
5. Freeze once, run offline, inspect every profile and market, then export the result.

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher campaign-freeze --spec examples\profile-comparison.json
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher campaign-run REPLACE_WITH_CAMPAIGN_ID
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher campaign-status REPLACE_WITH_CAMPAIGN_ID
```

The Journal can freeze and run the same JSON and display the comparison table.
Results include held-out trades, return, expectancy, profit factor, drawdown,
cost stress, uncertainty/gate evidence and deltas from the same-market baseline.
Frozen datasets, config, calendar, code/dependency identities and results use the
existing protected research records and backup mechanism. Changing code or the
environment after freeze requires a new campaign or the original environment.

Each split starts flat and closes at its own boundary. Contexts are as-of joined
only after their close; future context bars cannot affect earlier signals. Keeping
96 execution bars means 30m can hold for 48 hours while 15m can hold for 24 hours.
That difference is disclosed, not normalized away. A holding-duration-only experiment
would require another predeclared study.

All profile comparisons are exploratory. Comparing several profiles consumes the
test period for selection; choosing the best and calling that same sample unseen
would overstate the evidence. Favorable numerical screening can be reported as
`EXPLORATORY_SCREEN_ONLY`, never an automatic readiness pass. Failures and
insufficient evidence remain visible. `readiness_passed` and `live_ready` remain
false. Confirm any selected profile on new, untouched dates with a separately frozen
plan, then collect forward paper evidence under realistic costs and shared risk.

Independent market-study returns are not summed into a portfolio return. A current
watchlist does not establish a historical universe free of selection or survivorship
bias. Passing software tests verifies implementation behavior; it does not supply
the missing market evidence.
