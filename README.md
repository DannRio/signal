# KuCoin Futures Signal Machine

A standalone KuCoin Futures research platform for USDT-margined perpetuals. It classifies markets, produces conditional long/short trade plans, scans liquid contracts, downloads multi-year history, backtests the same decision engine, and records evidence in a persistent journal. The internal market-data adapter remains modular, but every user-facing interface rejects non-KuCoin and spot requests.

It is deliberately **signal-only**. It does not submit orders, store exchange credentials, or claim that a backtest proves a profitable edge.

## Fixed venue scope

- CCXT exchange id: `kucoinfutures`
- Market type: `swap`
- Supported settlement: `USDT`
- Symbol format: `BTC/USDT:USDT` (the simpler `BTC/USDT` is normalized automatically)
- KuCoin raw IDs such as `XBTUSDTM` are intentionally rejected at the user boundary
- Public market data requires no API key; this project still does not place orders

KuCoin's futures Kline endpoint returns at most 500 candles per request, and a live CCXT request may return fewer rows than requested. The live adapter therefore paginates forward from a bounded timestamp, removes overlapping candles, and retains the latest requested closed-candle window. A public KuCoin Futures verification assembled 500 unique, ordered candles for each of 15m, 1h, and 4h and produced all three timeframe states.

Default backtests retain a conservative 10 bps fee estimate per side and 5 bps slippage per side; adjust the configuration after documenting your actual fee tier and observed fills. Supplying complete `futures_inputs` evidence enables historical settlement funding and contract-valid historical sizing; without it, those aspects remain explicitly unmodeled. The `maximum_notional_multiple` setting caps modeled notional relative to equity; it does not change exchange leverage or estimate liquidation. The scanner produces a separate contract-rounded plan. The standalone Live Signal model and legacy backtest mode retain base-quantity sizing.

## Major capabilities

- Explicit baseline, 30m, daily-context and weekly-context profiles with actual weights, history requirements and holding periods
- Recorded decision-stage explanations distinguishing candle signals from quote/contract-qualified candidates
- Frozen profile comparisons on identical markets and train/validation/test dates, with exploratory selection disclosures
- Multi-timeframe regimes: strong bullish, bullish, range, transition, bearish, and strong bearish
- Decisions: `LONG`, `SHORT`, `WATCH_LONG`, `WATCH_SHORT`, and `NO_TRADE`
- Breakout and pullback-continuation confirmation
- Entry zone, structural/ATR stop, TP1/TP2/TP3, break-even and trailing rules
- Risk-based sizing with fee and slippage estimates
- Uniform eligibility/liquidity screening for manual and automatic symbol lists
- Fresh BBO quotes, continuous closed-candle checks and expiring scan qualifications
- KuCoin contract/tick rounding with preserved risk and notional budgets
- Ranked multi-symbol scanning with rejection reasons and partial-failure diagnostics
- Paginated, resumable CCXT historical downloads with checksums and gap detection
- Closed-candle, next-bar, no-look-ahead backtesting
- Chronological train/validation/test evaluation
- Cost-stress and Monte Carlo robustness analysis
- A research gate that distinguishes working software from evidence suitable for paper validation
- Persistent SQLite journal for signals, scans, datasets, alerts, and backtests
- Console, JSONL, and generic webhook alerts with persistent event/sink deduplication and cooldowns
- Fenced single-owner monitoring, priority paper quote checks, persisted health and expiring alert retries
- Versioned shared paper/backtest exit management and sourced monitoring-gap reconciliation
- Bounded scan retention, compact metrics, sampled archives and verified online SQLite backups
- Frozen research campaigns with dependency identities, protected input blobs and block-bootstrap uncertainty
- Local browser dashboard with price chart, signal explanation, scanner, backtest charts, trade ledger, and journal
- FastAPI endpoints, Docker support, and automated Windows/Ubuntu CI on Python 3.11, 3.12 and 3.15

## Windows setup without PowerShell activation

Use **PowerShell** and the virtual environment's Python directly. For an existing
installation, use the backup-first [update instructions](docs/PRODUCTION_READINESS.md#windows-update-and-first-run).
For a new environment with Python 3.15 installed:

```powershell
Set-Location 'C:\Trading\Signal\signal'
py -3.15 -m venv .venv
& '.\.venv\Scripts\python.exe' -m pip install --upgrade pip
& '.\.venv\Scripts\python.exe' -m pip install -e '.[dev]'
& '.\.venv\Scripts\python.exe' -m pytest -q
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher storage-status
```

Check the reported SQLite runtime as well as Python. The SQLite WAL-reset fix
requires 3.51.3 or newer, or an explicitly verified fixed 3.50.7/3.44.6 branch;
package installation alone does not upgrade the SQLite library bundled in Python.
See the [SQLite WAL advisory](https://sqlite.org/wal.html#walresetbug).

## Start the real dashboard

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher dashboard
```

Open:

```text
http://127.0.0.1:8081
```

The dashboard has six sections:

1. **Live Signal** — regime, decision, rule alignment, timeframe alignment, price chart, entry, stop and targets.
2. **Market Scanner** — qualified/blocked/failed outcomes, uniform universe filters, contract quantities, funding context, data diagnostics, and expiry across explicit symbols or a liquid universe.
3. **Backtest & Validation** — automatic historical download, equity curve, yearly results, trade ledger, OOS testing, cost stress and Monte Carlo analysis.
4. **Paper outcomes** — hypothetical positions, shared exposure limits, skipped opportunities, outcomes and unresolved monitoring gaps.
5. **Journal** — persistent signals, datasets, research runs, complete decision replay inputs, measured scan workloads and frozen campaigns.
6. **Operations** — managed monitor controls, persisted health, storage usage, verified recovery and alert delivery status.

Commands below use installed console commands. Without activating the virtual environment,
replace `signal-machine` with `& '.\.venv\Scripts\python.exe' -m signal_bot.launcher` and
`signal-bot` with `& '.\.venv\Scripts\python.exe' -m signal_bot.cli` in PowerShell.

The developer API documentation remains available at:

```text
http://127.0.0.1:8081/docs
```

## Timeframe profiles and decision explanations

The baseline remains **15m execution with 1h and 4h context**. Changing to 30m,
adding daily context, or adding weekly context is a separately labeled experiment.
The dashboard previews each selection's actual weights, minimum closed history,
highest-context veto and maximum holding duration. Manual timeframe edits select
Custom; contradictory named-profile inputs are rejected.

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher profiles
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher profiles --profile intraday_30m
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher scan --profile intraday_15m --symbols 'BTC/USDT:USDT,ETH/USDT:USDT'
```

Each decision explains its recorded data, regime, agreement, setup, risk and
execution qualification stages. A Live Signal LONG/SHORT remains candle analysis;
it is not labeled an executable scanner candidate. Expired recorded qualifications
are not refreshed by opening their explanation. Scores are not win probabilities.

Use the [profile comparison guide](docs/TIMEFRAME_PROFILES.md) and
`examples/profile-comparison.json` to compare profiles on common markets and fixed
calendar windows. A comparison is exploratory and does not automatically promote
the best backtest into a deployed strategy.

## Live signal from PowerShell

```powershell
signal-bot analyze `
  --exchange kucoinfutures `
  --market-type swap `
  --symbol BTC/USDT:USDT `
  --execution-timeframe 15m `
  --context-timeframes 1h,4h `
  --equity 10000 `
  --risk-percent 0.5
```

Only closed candles are analyzed by default. A directional regime does not force an entry. Confirmed `LONG` or `SHORT` requires alignment, a valid trigger, volatility controls, and a valid risk plan.

## Scan markets

Explicit symbols:

```powershell
signal-machine scan `
  --exchange kucoinfutures `
  --market-type swap `
  --symbols BTC/USDT:USDT,ETH/USDT:USDT,SOL/USDT:USDT `
  --execution-timeframe 15m `
  --context-timeframes 1h,4h
```

Auto-discover a liquid universe:

```powershell
signal-machine scan `
  --exchange kucoinfutures `
  --market-type swap `
  --auto-universe `
  --quote-currencies USDT `
  --max-markets 20 `
  --minimum-quote-volume 5000000
```

Both modes enforce the same safety checks. Defaults include a 30-second quote age limit, 25-bps spread limit and 180-second scan budget. You can set `--maximum-quote-age-seconds`, `--maximum-spread-bps` and `--scan-timeout-seconds`. A qualified setup expires when its quote TTL or decision candle expires. The monitor alerts only currently qualified setups. Degraded/failed scans return CLI exit code 2.

Ticker spread is a quality screen, not a fill model. See [the scanner review and implemented safeguards](docs/SCANNER_REVIEW.md) for the audit, defaults and remaining live-futures limitations.

## Download historical data

```powershell
signal-machine download `
  --exchange kucoinfutures `
  --market-type swap `
  --symbol BTC/USDT:USDT `
  --timeframes 15m,1h,4h `
  --start 2023-01-01 `
  --end 2026-11-01
```

Data is stored under `data/history/`, deduplicated, checksummed, and registered in SQLite. Downloads resume from the latest stored candle.

## Run a backtest directly from the exchange

```powershell
signal-machine backtest-live `
  --exchange kucoinfutures `
  --market-type swap `
  --symbol BTC/USDT:USDT `
  --execution-timeframe 15m `
  --context-timeframes 1h,4h `
  --start 2023-01-01 `
  --end 2026-11-01 `
  --equity 10000 `
  --risk-percent 0.5
```

This project evaluates both long and short setups on KuCoin USDT-margined perpetual swaps.

Backtest safeguards include:

- signals after candle close only
- next-bar entries and regime exits
- higher-timeframe candles unavailable until fully closed
- fees and slippage
- conservative stop-first handling for ambiguous bars
- adverse open fills when price gaps through a stop
- partial exits, break-even, ATR trailing stops and time exits

## Full robustness validation

```powershell
signal-machine validate `
  --exchange kucoinfutures `
  --market-type swap `
  --symbol BTC/USDT:USDT `
  --execution-timeframe 15m `
  --context-timeframes 1h,4h `
  --start 2021-01-01 `
  --end 2026-11-01 `
  --monte-carlo 5000
```

The gate checks trade count, expectancy, profit factor, drawdown, untouched chronological test performance, maximum-cost stress, and Monte Carlo loss probability. A pass means **eligible for disciplined paper validation**, not permission to trade live.

## Continuous monitoring and alerts

```powershell
signal-machine monitor `
  --exchange kucoinfutures `
  --market-type swap `
  --symbols BTC/USDT:USDT,ETH/USDT:USDT,SOL/USDT:USDT `
  --execution-timeframe 15m `
  --context-timeframes 1h,4h `
  --interval-seconds 15 `
  --alert-sinks console,jsonl
```

Webhook delivery:

```powershell
$env:SIGNAL_ALERT_WEBHOOK_URL = "https://your-endpoint.example/signal"
signal-machine monitor --symbols BTC/USDT:USDT --alert-sinks console,webhook
```

## Optional local API key

The server binds to `127.0.0.1` by default. To require an API key for `/v1/*` endpoints:

```powershell
$env:SIGNAL_API_KEY = "use-a-long-random-secret"
signal-machine dashboard
```

Enter the same key in the dashboard header. Internet exposure additionally requires TLS, reverse-proxy authentication, rate limiting, request-size limits, logging, and process supervision.

## Project layout

```text
src/signal_bot/
  engine.py       market regime, setup and trade-plan logic
  indicators.py   EMA, RSI, ATR, ADX/DMI, MACD, volume and structure
  service.py      live public CCXT market data
  history.py      paginated, resumable historical data
  scanner.py      liquid-universe discovery and ranked scanning
  backtest.py     no-look-ahead simulator
  research.py     diagnostics, OOS, stress, Monte Carlo and validation gate
  storage.py      SQLite research journal
  alerts.py       persistent cooldown and alert sinks
  api.py          API and dashboard server
  machine_cli.py  operational command-line interface
  web/            dependency-free browser dashboard
```

See [Professional Architecture](docs/PROFESSIONAL_MACHINE.md), [Operations](docs/OPERATIONS.md), and [Validation Standard](docs/VALIDATION.md).

## Managed operations and reproducible research (v2.3)

Start a monitor from **Operations** using the Market Scanner settings, or use the CLI. New paper accounts use the same versioned scale-out policy as historical research; existing accounts keep their recorded policy. A scan or monitor keeps exclusive ownership of the venue inside the shared local database. This prevents separate local clients from competing with its rate limiter. Journal, stored outcomes and health remain available while the monitor owns live data.

```bat
.venv\Scripts\python.exe -m signal_bot.launcher monitor --auto-universe --max-markets 20 --paper --paper-account baseline-v3 --paper-policy-file examples\paper-policy.json
.venv\Scripts\python.exe -m signal_bot.launcher monitor-status
.venv\Scripts\python.exe -m signal_bot.launcher storage-status
.venv\Scripts\python.exe -m signal_bot.launcher backup --reason manual --verify-replays
.venv\Scripts\python.exe -m signal_bot.launcher paper-evaluate --account baseline-v3
```

The example policy adds explicit 2% daily-loss and 10% drawdown admission pauses. These are operational risk limits, not optimized strategy parameters. Adjust them before freezing a new experiment. Resuming admissions requires a recorded reason and never clears unresolved exposure.

The monitor schedules bounded retention and daily backups in a separate worker. A verified backup includes paper accounting, replay dependencies and frozen campaign inputs. Check **Operations** for SQLite runtime warnings, backup/restore receipts and maintenance failures. Protected research/account records are not deleted to force a size cap.

For a Windows current-user logon task, review `scripts\manage-monitor-task.cmd export --output data\monitor-task.xml -- --auto-universe --max-markets 20 --paper --paper-account baseline-v3`, then use the same options with `install`. It uses the project Python directly and does not require PowerShell activation. The computer must remain awake and the user logged in.

See [the production-readiness guide](docs/PRODUCTION_READINESS.md) for storage policy, installation, recovery, frozen research, evidence collection, and the remaining deployment and empirical gates. No result or health badge represents a guarantee of profitability or continuous availability.

## Scanner evidence and scaling (v2.2)

Scans now record detailed timings and complete replay inputs, reuse validated closed candles in SQLite, and update only due timeframes. The monitor rechecks quote qualification independently of unchanged candle analyses. Optional forward paper accounts track shared risk budgets, outcomes and unresolved gaps; supplied historical futures evidence enables funding and contract-lot accounting in research. Strategy thresholds are unchanged.

See [the v2.2 operating guide](docs/SCALING_AND_PAPER.md) for commands, API endpoints, evidence format, assumptions, backup and rollback. Network request concurrency remains one until representative measurements justify an increase.
