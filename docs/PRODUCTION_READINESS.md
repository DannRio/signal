# Production readiness and operations

## Release boundary

Version **2.4.1** is a local KuCoin USDT perpetual **signal and research system**.
It does not send exchange orders or require private exchange credentials. A tested
software release, a healthy running deployment and a profitable strategy are
separate claims. Version 2.4 introduced explicit timeframe profiles, recorded decision
explanations and controlled profile comparisons. The 2.4.1 maintenance release adds
cooperative research lease renewal and preserves original research failures during
cleanup; it does not certify a trading edge or promise 100% uptime.

The existing strategy thresholds are unchanged. New quote-mode paper accounts use
`scale_out_v1`, the shared exit policy used by the backtester: configured TP1/TP2
partial exits, TP3, break-even, ATR trailing, maximum holding time and regime exits.
Historical accounts without a policy version remain `full_target_v1`. A position
keeps its recorded policy after restart or a later account-policy change.

## Windows update and first run

Use **PowerShell 5.1 or later**. No environment activation or security-policy
change is needed. Stop existing scanner/monitor/dashboard processes with Ctrl+C
before changing the installed environment. From an existing v2.3 or v2.4 installation:

```powershell
& {
    $ErrorActionPreference = 'Stop'
    Set-Location 'C:\Trading\Signal\signal'
    $signalBranch = git branch --show-current
    if ($LASTEXITCODE -ne 0 -or $signalBranch -ne 'main') { throw 'Expected the main branch. Preserve your current checkout before updating.' }
    git rev-parse HEAD
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read the current Git revision.' }
    & '.\.venv\Scripts\python.exe' -m signal_bot.launcher backup --reason preupgrade --verify-replays
    if ($LASTEXITCODE -ne 0) { throw 'Backup verification failed. Stop before updating.' }
    git pull --ff-only origin main
    if ($LASTEXITCODE -ne 0) { throw 'Git update failed. Preserve local changes before continuing.' }
    & '.\.venv\Scripts\python.exe' -m pip install -e '.[dev]'
    if ($LASTEXITCODE -ne 0) { throw 'Installation failed.' }
    & '.\.venv\Scripts\python.exe' -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw 'Tests failed. Do not start the monitor.' }
    & '.\.venv\Scripts\python.exe' -m signal_bot.launcher profiles --profile intraday_15m
    if ($LASTEXITCODE -ne 0) { throw 'Profile inspection failed.' }
    & '.\.venv\Scripts\python.exe' -m signal_bot.launcher storage-status
    if ($LASTEXITCODE -ne 0) { throw 'Storage inspection failed.' }
    & '.\.venv\Scripts\python.exe' -m signal_bot.launcher dashboard
}
```

Keep the printed old revision and the backup/manifest paths. Preserve the old
environment if changing Python. Code rollback does not require replacing the
database: stop all workers, return to the recorded revision in a separate clean
checkout, and verify it against an isolated copy before selecting that deployment.
Never overwrite the active database with an unverified restore.

If the runtime still reports an unpatched SQLite WAL library, updating this package
will not fix Python's bundled SQLite. Install a supported Windows Python containing
the SQLite fix, create a new virtual environment, reinstall and rerun the tests.
Do not delete the previous environment or database. Python 3.15 is included in this
release's Windows/Linux CI; inspect the actual SQLite version in `storage-status`.

If Git reports local changes or a diverged branch, preserve those changes and
resolve them rather than resetting the checkout. Open `http://127.0.0.1:8081` and
press Ctrl+F5. Confirm v2.4.1 and inspect **Operations**, especially runtime and
backup warnings. Leave the server bound to its default loopback address unless
you intentionally configure and secure remote access; `SIGNAL_API_KEY` protects
the `/v1` API when configured.

The dashboard and `backup` CLI now perform an actual isolated restore, verify its
integrity and protected records, and remove the temporary drill copy. The receipt
retains the checked destination and marks `temporary_restore_removed: true`.
`verify-backup` without `--restore-to` remains a backup-only verification; the UI
does not count that as an isolated restore. Zero pinned replay checks do not prove
replay recovery. A backup on the database's physical drive still does not protect
against that drive failing.

### Research test reports an expired lease

If `test_real_frozen_evaluation_remains_insufficient_for_flat_data` failed with
`Monitor lease expired or was replaced; this worker is fenced out.`, keep the
monitor stopped and install this maintenance release using the update procedure
above. The test uses its own temporary database, so that failure alone does not
indicate damage to your saved trading database. Dependency deprecation warnings
are separate from the failing assertion.

Research retains a 60-second ownership lease. A background heartbeat and throttled
checkpoints within backtests, rolling windows, cost stress and bootstrap calculations
renew the same ownership. Expired or replaced workers still cannot renew or publish.
Lease timestamps are sampled after obtaining the database write lock; time spent
waiting for a lock cannot be used to revive an expired owner. Cleanup no longer
replaces an original calculation error with a secondary ownership error.

For a focused diagnostic, run the original endpoint test and the controlled-time
ownership regressions before the complete suite:

```powershell
& '.\.venv\Scripts\python.exe' -m pytest -q tests/test_research_ownership.py tests/test_production_endpoints.py --tb=long
if ($LASTEXITCODE -ne 0) { throw 'Research ownership tests failed. Keep the monitor stopped.' }
```

These checks model a delayed background heartbeat and lock waits without relying
on long sleeps. They do not establish why a particular Windows process first lost
ownership. If a machine sleeps, the clock advances, or database work prevents both
renewal paths for the entire lease, the worker must still stop. Preserve the full
failure output for diagnosis rather than bypassing the ownership check.

## Profile selection and controlled comparisons

See [Timeframe profiles](TIMEFRAME_PROFILES.md) for all four named profiles, custom
selections, exact warm-up/holding implications, decision stages and the fixed-calendar
comparison procedure. Profiles select candle inputs; the baseline thresholds,
cost assumptions, risk limits and 96-execution-bar holding rule remain unchanged.

## Managed monitor and priority observations

The **Operations** start button uses the current **Market Scanner** settings,
including its explicit paper-tracking selection. Starting the dashboard alone does
not start a monitor. Closing the browser tab does not stop a monitor owned by the
running dashboard process; stopping that process does. The separate CLI is useful
for long-running monitoring:

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher monitor --auto-universe --max-markets 20 --paper --paper-account baseline-v3 --paper-policy-file examples\paper-policy.json
```

The example policy freezes a 2% shared open-risk budget, five-position cap,
1×equity gross-notional budget, 2% daily-loss admission pause and 10% drawdown
admission pause. These are model limits; they do not set KuCoin leverage or estimate
liquidation. The optional loss controls default to disabled unless explicitly
supplied, so existing experiments are not silently redefined.

Without `--paper-policy-file`, an existing account restores its recorded settings.
A new account takes its exit rules and fee/slippage estimates from the strategy
configuration. Use a new account name for a materially different experiment and
record its assumptions before observing results. The scan's starting-equity input
must match the account's recorded starting baseline.

One persisted lease owns the venue in the shared database. A second monitor,
one-off scan, download or separate live analysis is rejected while that ownership
is active. Keep all local processes pointed at the same database. This does not
coordinate unrelated applications or another computer with a different database.
Read-only journal/outcome/status views remain available.

The market-data client is serial and shares one exchange limiter. Open paper
positions get priority at cooperative checkpoints between HTTP calls and market
analyses. An already-running synchronous HTTP request cannot be preempted. A slow
request, unavailable candle or monitoring gap remains visible; the application
does not infer a continuous price path from sparse quotes. Required closed-bar
management context must be observed before a new quote can use its stop/regime
state. Late scan quotes do not overwrite a newer priority observation.

The default scan interval is 15 seconds after a completed scan, and the quote
target is 15 seconds, bounded by the account's freshness requirements. Unchanged
closed inputs reuse cached analyses. A larger universe must be accepted using
measured latency, coverage and observation gaps, not a nominal supported-coin
number. Network concurrency remains one until measurements justify a change.

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher monitor-status
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher monitor-stop
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher metrics --limit 100
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher benchmark --auto-universe --max-markets 20 --repetitions 2
```

Run the benchmark with the monitor stopped. It freezes the discovered market list
before comparing uncached and cached scans. Quotes and candle boundaries can still
change between trials, so exact decision equality uses frozen offline replay.

The public integration check preserves the benchmark's original statuses and
coverage. A liquid listing can still have missing candles, an excessive spread,
a stale quote or an expired decision. Known candle gaps must remain nonactionable; unexpected
transport, integrity or execution errors fail the check. Safely rejecting a market
does not count as successfully analyzing it, and four measurement runs cannot
certify the sustained capacity of your deployment.

### Windows startup

Review the task XML, then install using the same monitor arguments:

```powershell
& '.\scripts\manage-monitor-task.cmd' export --output data\monitor-task.xml -- --auto-universe --max-markets 20 --paper --paper-account baseline-v3
& '.\scripts\manage-monitor-task.cmd' install -- --auto-universe --max-markets 20 --paper --paper-account baseline-v3
& '.\scripts\manage-monitor-task.cmd' status
```

The task uses the current user's interactive logon, least privilege, the project's
`.venv\Scripts\python.exe`, and an explicit working directory. It ignores duplicate
task instances and retries a failed process up to three times at one-minute
intervals. It requires the computer to remain awake and the user logged in.
Installation is an explicit command on that Windows computer; building this
release does not install a task remotely. Remove it with
`scripts\manage-monitor-task.cmd uninstall`, and stop an existing worker with
`monitor-stop`.

### Alert delivery

The CLI supports console/JSONL sinks and an explicitly configured generic webhook.
Dashboard-started monitors use a local JSONL journal. Signals enter a durable
outbox before delivery. Sink claims are fenced, retries use backoff, pending work is
bounded, and expired signals are terminal rather than sent late. Each delivery has
a stable event ID. Receivers should deduplicate that ID because a remote service
may accept a request whose acknowledgement is lost; a sender cannot guarantee
exactly-once external side effects.

No external webhook is sent by the automated regression or public-market checks.
The dashboard distinguishes pending, retry, delivered, failed and expired records.
Check `/v1/alerts/outbox` for recorded attempts and errors.

## Paper evidence and gap recovery

Paper cash, partial exits, fees, funding records and remaining exposure are durable.
Unresolved gaps reserve risk and block new admissions. Administrative exclusion
does not manufacture a close or release unknown capital. Funding records are
explicitly sourced; a few verified payments do not establish complete coverage.

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher paper-status --account baseline-v3
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher paper-evaluate --account baseline-v3
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher paper-reconcile --account baseline-v3 --file data\reconciliation.json
```

A reconciliation file contains `position_id`, `source`, `reason`, and a chronological
`observations` list. Observation records use the account's recorded quote or bar
mode. The replay must bridge the entire missing interval with the necessary
management context; incomplete or conflicting evidence leaves the original
unresolved state intact. The original uncertainty and supplied evidence remain
auditable. These are verified model observations, never claims of exchange fills.

Loss-control pauses use observed marked equity, UTC daily reference values and a
persisted high-water reference. An explicit audited reset is available:

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher paper-resume --account baseline-v3 --reason "Reviewed the experiment and approved a new risk reference"
```

That reset does not change old outcomes or bypass unresolved exposure. Portfolio
evaluation uses actual admitted positions and their original risk denominators.
It separates market/direction/setup/regime and full policy/configuration cohorts.
Contemporaneous entries are clustered by UTC day for block resampling. A sparse
calendar does not create additional independent evidence. Before-funding results,
mixed policies and missing observations cannot become a positive live-readiness
claim.

## Frozen research campaigns

Download history with explicit dates, inspect data-quality reports, and copy
`examples/research-campaign.json` to a new specification. It names local CSVs and
predeclares equity, risk, window length, simulation count and prior-inspection
status. Add a `futures_inputs` map from each symbol to its complete evidence JSON
when available. Do not mark an already inspected period unseen.

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher campaign-freeze --spec examples\research-campaign.json
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher campaign-status
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher campaign-run REPLACE_WITH_CAMPAIGN_ID
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher campaign-status REPLACE_WITH_CAMPAIGN_ID
```

Freezing verifies raw data before normalizing it: conflicting duplicates, gaps,
misaligned bars, duplicate timeframes and insufficient warm-up are rejected. It
records strategy/thresholds, dataset and evidence hashes, source module hashes,
Python/dependency versions, and a fixed seed. Compressed inputs and result copies
are stored inside SQLite as protected campaign records. Working files are checksummed
and can be recovered from a database-only restore.

Running uses only frozen inputs. Code, Python or dependency changes require the
recorded environment or a new campaign. A per-campaign lease excludes concurrent
workers; an interrupted process can be rerun after its lease expires. Completed
results are reused. Local checksums detect changes relative to the recorded audit
trail; they are not external notarization and cannot prove a researcher never saw
the test period.

Full validation uses chronological 60/20/20 windows, prior-data warm-up, flat starts,
test-only cost stress, IID trade-order diagnostics and a circular moving-block
expectancy bootstrap with predeclared blocks of 5/10/20 trades, 95% intervals,
and at least 20 informative blocks. A favorable full-validation screening verdict
requires all three block sizes to meet that sample requirement and have finite,
positive lower confidence bounds, alongside the held-out and cost checks. These
predeclared screening thresholds are recommendations, not empirically calibrated
guarantees. Fixed-configuration rolling windows use
`step_bars == window_bars`; there is no parameter optimization. No block bootstrap
recreates unseen regimes or tail events.

Each historical market is a separate capital study. Their returns are not summed
into a shared portfolio, and a current fixed watchlist is not a point-in-time
historical universe. Delisted-market/eligibility evidence remains a separate
requirement for universe-selection claims. The forward paper account provides
actual shared-budget admission evidence.

## Funding evidence collection

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher collect-funding --symbol BTC/USDT:USDT --start 2026-11-01T00:00:00Z --end 2026-12-01T00:00:00Z --output data\btc-funding-rates-nov2026.json
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher reconcile-funding --file data\funding-reconciliation.json --output data\btc-futures-inputs.json
```

The collector uses public KuCoin Futures rate history through the shared bounded
retry/limiter path. It preserves request windows, raw payloads, normalized rates,
timestamps and checksums. Download success remains `complete=false` until
reconciliation. Its default operating bounds are seven-day overlapping windows,
120 request operations, 10,000 records, a 366-day requested span and a 180-second
deadline; those are application limits, not asserted exchange endpoint limits.

The reconciliation JSON has `rate_collection`, `marks`, `schedule`, `contract_spec`,
`contract_spec_source`, and `contract_spec_assumption` fields. `marks` supplies the
same symbol/coverage, a source, and exact `timestamp`/`mark_price` events.
`schedule` supplies the same symbol/coverage, its independent source,
`independent_of_rates: true`, and `expected_settlement_timestamps`. The specification
acknowledges `fixed_over_backtest_window` until historical rule changes are modeled.

Reconciliation requires exact settlement coverage, including zero rates. It
rejects missing/conflicting events, altered raw/normalized data, wrong symbols,
timestamp interpolation and current-mark substitution. An independent-source flag
is a supplier attestation, not proof of authenticity. KuCoin's public history
provides rates and timepoints; its current-mark endpoint does not supply a
historical settlement-mark tape. See the official
[funding-history endpoint](https://www.kucoin.com/docs-new/rest/futures-trading/funding-fees/get-public-funding-history)
and [current-mark endpoint](https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-mark-price).

## Deployment acceptance

Run the target workload for at least 7–14 days on the intended always-on computer.
Check heartbeat continuity, closed-candle coverage, quote/context delays, scan
latency percentiles, rate-limit events, disk growth, alert retries/expiry and
unresolved paper exposure. Exercise process restart, network interruption and
an isolated backup restore. Confirm the selected universe fits its observation
budget before increasing market count. A short CI pilot is not this soak.

The automated public pilot uses three current markets for managed scanning and
a bounded BTC historical campaign in the user's 15m/1h/4h configuration. Its
purpose is integration verification. Its short fixed-watchlist sample, missing
settlement-mark evidence and unproven forward results remain explicit. Historical
gates may correctly fail even when the software pipeline passes.

The monitor retains at most one operational sample per UTC minute for 90 days.
Use **Operations → Assess recorded run** or the CLI to inspect actual evidence:

```powershell
& '.\.venv\Scripts\python.exe' -m signal_bot.launcher monitor-readiness --minimum-days 7 --minimum-markets 20
```

The assessor groups the recorded workload/configuration, counts healthy sampled
duration, checks cadence/failed scans, requires actual open-position quote
observations, verifies absence of unresolved exposure, and checks a recent isolated
restore/replay receipt. A short run or a monitor that never observed an open
position remains unproven. Run an isolated `verify-backup --restore-to ...
--verify-replays` drill with an unused destination to supply the restore evidence;
a checksum by itself does not satisfy that check. Any unchecked pinned replays
remain visible. An operational pass does not validate trading profitability.

The release tests do not establish your installed Windows task, another disk's
backup availability, multi-year out-of-sample performance, or exchange eligibility
for a particular account/jurisdiction. Those deployment/evidence facts must be
verified in their actual setting.

## Storage, retention, backup, and recovery

The live application keeps one SQLite database on local storage. Candle caching,
paper accounting, alert receipts, research records, replay evidence, and operational
state share that database. Increasing the number of markets does not, by itself,
require a database server. The maintenance layer keeps routine diagnostics bounded
while preserving records used to calculate balances or prevent duplicate actions.

### Runtime and durability checks

File-backed writer connections use `journal_mode=WAL`, `synchronous=FULL`, foreign
keys, and a busy timeout. `FULL` adds a WAL synchronization at transaction commit;
it does not protect against a failed disk, an incorrect filesystem, or a known
SQLite engine defect. See the [SQLite synchronous documentation](https://sqlite.org/pragma.html#pragma_synchronous).

Check the engine bundled with the Python interpreter actually running the app:

```console
python -c "import sqlite3; print(sqlite3.sqlite_version)"
signal-machine --db data/signal_machine.db storage-status
```

SQLite documents the WAL-reset corruption fix in **3.51.3 and later**, with
backports in the **3.50.7+ branch** and **3.44.6+ branch**. For example, 3.50.6 and
3.45.6 do not qualify merely because another maintenance branch has a fix. The
application reports an explicit degraded runtime warning when the version is not
verified against these ranges. Supported older Python installations still start;
the warning must be resolved before treating the runtime as ready for sustained
operation. A distributor's unversioned backport is not silently assumed present.
Consult the [official WAL-reset advisory](https://sqlite.org/wal.html#walresetbug)
and [3.51.3 release notes](https://sqlite.org/releaselog/3_51_3.html).

Keep the live database on the same local computer as its SQLite clients. Copy
completed backups to another disk or a backed-up destination. Synchronizing only
the live `.db` file can omit committed WAL content; copying live database and WAL
files independently is not this application's backup procedure.

### Implemented default retention

| Data | Default policy |
|---|---|
| Full routine scan request/result payloads | Keep up to 72 hours, 20,000 reports, or 2 GiB of UTF-8 payloads, whichever limit is reached first. |
| Compact per-scan observations | 90 days. |
| UTC daily workload summaries | 365 days. |
| Routine diagnostic archives | 30 days or 10 GiB, whichever limit is reached first; the budget includes manifests. |
| Paper accounts, positions, exit/funding records, risk controls, and admission IDs | Preserved; routine retention does not remove them. |
| Alert cooldowns, delivery receipts, and outbox records | Preserved by storage maintenance; outbox lifecycle rules remain separate. |
| Research records and frozen campaign blobs | Protected from routine scan retention. They can grow intentionally. |
| Replay snapshots and candle dependencies | Existing replay-ring policy remains separate. Paper-pinned evidence is protected from replay pruning and included in backups. |
| Database plus WAL | 5 GiB soft warning; no forced page limit or automatic deletion of protected records. |
| Free disk reserve | 256 MiB warning/reserve, plus the space required for the pending archive or backup copies. |

The 2 GiB scan cap measures serialized request/result payloads, not the entire
SQLite file. Indexes, reusable pages, candles, paper records, research blobs, and
other tables consume additional space. Deleting rows makes pages available for
reuse; the physical file need not shrink immediately. Maintenance does not run a
disruptive full `VACUUM` or impose `max_page_count`.

`storage-status` reports the actual oldest and newest retained scan times, payload
bytes, metadata-backfill backlog, DB/WAL size, reusable pages, free disk space,
archive usage, backup due state, and the last verification receipt. Inspect those
values instead of assuming every workload retains the full nominal 72 hours.

Maintenance is bounded: a default batch contains at most 250 reports and 64 MiB
of source payloads. The managed worker normally requests four batches per cycle;
manual invocations can request 1–100 batches. A 30-second maintenance budget is
checked between batches. The result reports unfinished backlog rather than
claiming all retention limits were immediately satisfied. A report exceeding the
configured byte limit is preserved with an explicit `oversized_scan_archive`
error until the operator chooses a sufficient batch budget.

```console
signal-machine --db data/signal_machine.db storage-maintain --max-batches 4
```

Old six-column scan tables are upgraded additively. Legacy timestamp/size/metric
metadata is backfilled in bounded batches. Existing source records are retained
until that work and archive verification complete.

### What routine archives contain

For the default database, archives are written beneath:

```text
data/signal_machine_maintenance/archives/routine_scans/
```

Each archive consists of `scan-ID.jsonl.gz` and `scan-ID.manifest.json`. A batch
contains the first full request/result for each stable decision/configuration
state within its UTC day, then compact observations for subsequent unchanged
states. Every batch includes its own representative raw reports; it does not rely
on a separate archive that may expire first.

Full and compact records are explicitly distinguished. Compact-only records keep
the original run ID, timestamp, workload/counters, original row hash, and an
omission reason. They cannot reconstruct an omitted quote or full raw report.
This is deliberate diagnostic sampling, and must not be described as a complete
historical tape.

Manifests record exact source IDs/hashes, full and compact counts, compressed and
uncompressed checksums, byte counts, format version, and SQLite runtime identity.
A completed file is read back and verified before pruning. The journal records
the pending batch, so interruption after publication can resume without exporting
or deleting a different set of rows. Pruning rechecks each exact ID and hash inside
a transaction: reports changed in the meantime are preserved. Corrupt or missing
archive evidence blocks pruning.

Only registered routine archive files are eligible for automatic expiry. Unknown
files and separate research/export directories are untouched. Manifests explicitly
state that diagnostic scan archives do **not** contain the replay dependency
graph. To reproduce a decision, retain its complete replay export or the database
backup containing its snapshot and candle windows.

### Daily and pre-upgrade backups

The SQLite online backup API creates a consistent standalone snapshot, including
committed WAL data. File-backed backup reads use an independent connection rather
than holding the application's writer lock for the entire copy. SQLite can accept
other writes between backup page batches. A continually changing or blocked source
can exhaust the configured 120-second copy/check budget; that failure does not
promote a partial file to a verified recovery point. See the
[official online backup documentation](https://sqlite.org/backup.html).

The snapshot passes SQLite integrity and foreign-key checks before publication.
Its manifest contains the file checksum, table counts, schema fingerprint,
protected-record fingerprints, and paper-account financial profile. The profile
uses the same accounting function as the paper tracker, including realized
partial exits and fees, verified funding, remaining notional, and unresolved or
administratively excluded exposure.

Default destination layout:

```text
data/signal_machine_maintenance/backups/daily/
data/signal_machine_maintenance/backups/weekly/
data/signal_machine_maintenance/backups/preupgrade/
data/signal_machine_maintenance/backups/manual/
data/signal_machine_maintenance/staging/
```

Retention keeps **7 daily**, **4 weekly**, and **2 pre-upgrade** recovery points.
Manual backups have a separate 7-copy limit. A UTC daily run is idempotent for its
destination; the first daily recovery point in an ISO week also creates a weekly
copy. Pre-upgrade copies are separate so a post-upgrade daily copy does not
immediately displace the pre-upgrade state. Successful work keeps only one local
staging snapshot. Copy/publication failures are reported rather than treated as
successful backups.

```console
signal-machine --db data/signal_machine.db backup --reason daily --verify-replays
signal-machine --db data/signal_machine.db backup --reason preupgrade --verify-replays
```

To use a separate Windows disk, for example:

```console
signal-machine --db data/signal_machine.db backup --reason daily --destination "E:/SignalBackups" --verify-replays
```

Choose the destination appropriate to the computer. A destination on the same
device produces a visible warning: it helps with accidental changes, but cannot
recover a failed device. No cloud credentials, remote uploads, or provider
retention policies are configured by this implementation.

### Verification and a recovery drill

The `backup` command verifies the completed standalone snapshot. The verification
checks checksums, SQLite integrity, foreign keys, protected-record fingerprints,
and paper balances without replacing the working database. `--verify-replays`
also executes a bounded sample of up to 20 pinned replay snapshots offline; the
result reports how many remain unchecked. Deterministic replay differences are
returned as a failed verification rather than silently accepted.

To also write and verify an isolated restored copy, use the actual path printed
by `backup`, replacing the example ID below:

```console
signal-machine --db data/signal_machine.db verify-backup "E:/SignalBackups/daily/signal-backup-REPLACE_WITH_ID.sqlite3" --restore-to "restore-check/signal_machine.sqlite3" --verify-replays
signal-machine --db restore-check/signal_machine.sqlite3 paper-status --account default
```

The restore destination must be unused and separate from both the live database
and the backup. Existing files and SQLite sidecars are never overwritten. Compare
account balances, positions, partial exits, funding, reserved exposure, and replay
results before considering recovery complete. Verification records a small audit
receipt in the working database; it does not change its paper/accounting state.

For an actual rollback, stop all writers first. Keep the failed/current database
and its sidecars together for investigation. Restore to a new path, verify it,
and configure the application to use that verified path. Do not replace an open
database or remove its WAL to force it to start. Restore the matching application
release/configuration as well; replay differences after a code change require
investigation.

### Backup scope and remaining operational limits

Every table in SQLite is copied, including protected `research_` tables. Frozen
campaign inputs, manifests, and result copies stored in `research_campaign_files`
therefore survive an online backup; their materialized working directories can
be recovered from the protected database. Routine scan retention does not remove
those blobs.

An SQLite backup does not copy arbitrary files merely because a table contains
their paths. Original history CSVs, loose funding-evidence files, user exports,
source checkouts, installed dependencies, and independent external documents
still need their own backup when required. Preserve the application release and
configuration needed to interpret a recovery point.

Automated retention deliberately preserves paper and deduplication records for
the account lifetime. If those protected records dominate storage, archive an
experiment as a complete verified bundle or establish an explicit migration plan;
deleting closed positions would change balances and admission history. Daily
backups can lose observations recorded since the latest successful recovery
point. This code has unit/integration checks for failure recovery and restoration;
it does not claim a measured production recovery-time guarantee or a demonstrated
trading edge.
