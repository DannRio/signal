const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

const baseURL = process.env.SIGNAL_UI_BASE_URL || 'http://127.0.0.1:8861';
const unsafe = 'recorded source <img src=x onerror=alert(1)>';
const profiles = [
  { id: 'intraday_15m', label: '15m baseline', experimental: false, execution_timeframe: '15m', context_timeframes: ['1h', '4h'] },
  { id: 'intraday_30m', label: '30m experiment', experimental: true, execution_timeframe: '30m', context_timeframes: ['1h', '4h'] },
  { id: 'intraday_15m_daily', label: '15m with daily context', experimental: true, execution_timeframe: '15m', context_timeframes: ['1h', '4h', '1d'] },
  { id: 'intraday_15m_weekly', label: '15m with weekly context', experimental: true, execution_timeframe: '15m', context_timeframes: ['1h', '4h', '1w'] },
];
function plan(profile) {
  const intervals = { '5m': 300, '15m': 900, '30m': 1800, '1h': 3600, '4h': 14400, '1d': 86400, '1w': 604800 };
  const timeframes = [profile.execution_timeframe, ...profile.context_timeframes];
  // Deliberately distinctive metadata proves the UI uses the returned plan,
  // rather than reproducing the engine's default weights or holding limit.
  const weights = timeframes.length === 4 ? [.07, .13, .29, .51] : [.12, .23, .65];
  return {
    execution_timeframe: profile.execution_timeframe, context_timeframes: profile.context_timeframes,
    timeframes: timeframes.map((timeframe, i) => ({ timeframe, role: i ? 'context' : 'execution', weight: weights[i], candle_seconds: intervals[timeframe], minimum_bars: 220, minimum_history_seconds: 220 * intervals[timeframe], minimum_history_days: 220 * intervals[timeframe] / 86400 })),
    highest_timeframe: timeframes.at(-1),
    highest_timeframe_veto: { execution_timeframe: profile.execution_timeframe, context_timeframe: timeframes.at(-1), score_threshold: 17, enabled: true, description: `Backend veto description for ${timeframes.at(-1)}. ${unsafe}` },
    holding: { maximum_bars: 37, timeframe: profile.execution_timeframe, maximum_seconds: 37 * intervals[profile.execution_timeframe], maximum_hours: 37 * intervals[profile.execution_timeframe] / 3600 },
    minimum_consensus: .63, score_note: 'Rule alignment is not a win probability.',
    warnings: profile.context_timeframes.includes('1w') ? ['Weekly context needs 220 weeks of closed history.'] : [],
  };
}
function resolved(payload) {
  const profile = payload.profile_id === 'custom'
    ? { id: 'custom', label: 'Custom configuration', experimental: true, execution_timeframe: payload.execution_timeframe, context_timeframes: payload.context_timeframes.split(',').map(x => x.trim()).filter(Boolean) }
    : profiles.find(item => item.id === payload.profile_id);
  assert.ok(profile, `Unknown requested profile ${payload.profile_id}`);
  return { profile, plan: plan(profile) };
}
function explanation(outcome) {
  return {
    schema_version: 1, outcome, recorded_checks: true, rule_alignment_is_probability: false,
    summary: `${outcome}: ${unsafe}`,
    stages: [
      { id: 'data', label: 'Candle data', status: outcome === 'failed' ? 'failed' : 'passed', detail: 'Recorded closed-candle continuity check.' },
      { id: 'regime', label: 'Market regime', status: 'passed', detail: 'Recorded weighted trend classification.' },
      { id: 'alignment', label: 'Timeframe agreement', status: 'passed', detail: unsafe },
      { id: 'setup', label: 'Entry setup', status: outcome === 'watch_long' ? 'waiting' : 'passed', detail: 'Recorded breakout or pullback confirmation.' },
      { id: 'risk', label: 'Risk and costs', status: 'passed', detail: 'Recorded risk plan with configured costs.' },
      { id: 'execution', label: 'Quote and contracts', status: outcome === 'signal_only' ? 'not_checked' : outcome === 'blocked' ? 'blocked' : 'passed', detail: outcome === 'signal_only' ? 'Fresh bid/ask and contract qualification were not checked.' : unsafe },
    ],
    timeframes: [{ timeframe: '15m', weight: .12, score: 50, weighted_score: 6, rule_alignment: 70, regime: 'bullish', highest_context: false, agrees_with_direction: true }, { timeframe: '4h', weight: .65, score: -10, weighted_score: -6.5, rule_alignment: 35, regime: 'range', highest_context: true, agrees_with_direction: false }],
    limits: ['Recorded checks do not prove future profitability.', unsafe], reasons: [], warnings: [], valid_until: null,
  };
}
function snapshot(profile) {
  return {
    timeframe_profile: profile, decision_explanation: explanation('signal_only'), candles: [],
    signal: { symbol: 'BTC/USDT:USDT', action: 'long', regime: 'bullish', score: 62, confidence: 68, consensus: .75, generated_at: '2026-12-01T10:00:00Z', entry_plan: null, reasons: [unsafe], warnings: [], timeframe_states: [] },
  };
}
function scanResult(profile) {
  const stamp = new Date().toISOString();
  const items = ['actionable', 'blocked', 'watch_long', 'failed', 'expired'].map((status, i) => {
    const raw = status === 'expired' ? 'actionable' : status;
    const signal = snapshot(profile).signal;
    signal.action = status === 'watch_long' ? 'watch_long' : 'long';
    return {
      rank: i + 1, status: ['actionable', 'watch_long'].includes(raw) ? 'analyzed' : raw,
      actionable: raw === 'actionable', valid_until: new Date(Date.now() + (status === 'expired' ? -10000 : 600000)).toISOString(),
      candidate: { symbol: `TEST${i}/USDT:USDT`, base: `TEST${i}`, quote_timestamp: stamp, metadata_observed_at: stamp, bid: 100, ask: 101, quote_volume: 25000000, spread_bps: 10, volume_source: unsafe },
      signal: status === 'failed' ? null : signal, decision_explanation: explanation(raw),
      contract_plan: null, data_quality: {}, blocked_reasons: status === 'blocked' ? [unsafe] : [],
      error_code: status === 'failed' ? 'candle_gap' : null, error: status === 'failed' ? unsafe : null,
    };
  });
  return { status: 'degraded', items, started_at: stamp, considered_markets: 5, analyzed_markets: 4, actionable_markets: 2, blocked_markets: 1, failed_markets: 1, rejected_markets: 0, excluded_by_limit: 0, duration_seconds: 1, run_id: 'profile-ui-fixture', metrics: { counters: {}, timings_seconds: {} }, errors: [], rejections: [], timeframe_profile: profile };
}
function comparison() {
  return {
    campaign_id: 'profile-comparison', mode: 'timeframe_profile_comparison', baseline_profile: 'intraday_15m', profiles: profiles.slice(0, 3), exploratory: true, multiple_trials: true, live_ready: false, winner_selected: false,
    calendar: { test: { start: '2026-11-01T00:00:00Z', end: '2026-12-01T00:00:00Z' } }, limitations: [unsafe, 'Separate market studies are not a shared portfolio.'],
    comparisons: profiles.slice(0, 3).map((profile, i) => ({ profile_id: profile.id, symbol: 'BTC/USDT:USDT', is_baseline: i === 0, holding_limit_hours: i === 1 ? 18.5 : 9.25,
      heldout: { trades: 24 - i, profit_factor: .8 + i / 100, net_pnl: -100 + i * 10, total_return_percent: -1 + i / 10, average_r_multiple: -.08 + i / 100, max_drawdown_percent: 5 + i, fees_paid: 20 + i, funding_pnl: 0 },
      costs: { fee_bps: 10, slippage_bps: 5, funding_accounted: false, contract_rules_accounted: false }, gate: { status: 'FAIL', limitations: [unsafe] },
      baseline_delta: { net_pnl: i * 10, average_r_multiple: i / 100, max_drawdown_percent: i },
    })),
  };
}
async function assertNoHorizontalOverflow(page) {
  const dimensions = await page.evaluate(() => ({ viewport: innerWidth, page: document.documentElement.scrollWidth }));
  assert.ok(dimensions.page <= dimensions.viewport + 1, JSON.stringify(dimensions));
}

(async () => {
  const browser = await chromium.launch({ headless: true, ...(process.env.SIGNAL_CHROMIUM_PATH ? { executablePath: process.env.SIGNAL_CHROMIUM_PATH } : {}) });
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 1100 }, acceptDownloads: true, timezoneId: 'America/Halifax' });
    const page = await context.newPage(), errors = [], sent = [], previews = [];
    page.on('pageerror', error => errors.push(error.message));
    let delayedPreview = null, releasePreview, frozen = false;
    await page.route('**/v1/strategy/profiles', route => route.fulfill({ json: { profiles: profiles.map(profile => ({ ...profile, plan: plan(profile) })), default_profile_id: 'intraday_15m' } }));
    await page.route('**/v1/strategy/preview', async route => {
      const payload = route.request().postDataJSON(); previews.push(payload);
      if (payload.execution_timeframe === 'bad') return route.fulfill({ status: 422, json: { detail: `Unsupported timeframe. ${unsafe}` } });
      if (delayedPreview && payload.profile_id === 'custom' && payload.context_timeframes === '1h,4h,1w') {
        delayedPreview.resolve(); await new Promise(resolve => { releasePreview = resolve; });
      }
      await route.fulfill({ json: resolved(payload) });
    });
    await page.route('**/v1/market-snapshot', route => { const payload = route.request().postDataJSON(); sent.push({ kind: 'live', payload }); return route.fulfill({ json: snapshot(resolved(payload)) }); });
    await page.route('**/v1/scan', route => { const payload = route.request().postDataJSON(); sent.push({ kind: 'scan', payload }); return route.fulfill({ json: scanResult(resolved(payload)) }); });
    await page.route('**/v1/backtest/live', route => { const payload = route.request().postDataJSON(); sent.push({ kind: 'backtest', payload }); return route.fulfill({ json: { timeframe_profile: resolved(payload), result: { trades: 0, net_pnl: 0, starting_equity: 10000, ending_equity: 10000, total_return_percent: 0, max_drawdown_percent: 0, trades_detail: [], equity_curve: [] }, diagnostics: { trade_quality: {}, yearly: {} } } }); });
    await page.route('**/v1/research/campaigns', route => route.fulfill({ json: { items: frozen ? [{ campaign_id: 'profile-comparison', mode: 'timeframe_profile_comparison', name: unsafe, status: 'frozen', created_at: '2026-12-01T00:00:00Z', manifest_sha256: 'a'.repeat(64) }] : [] } }));
    await page.route('**/v1/research/campaigns/freeze', route => { const payload = route.request().postDataJSON(); assert.equal(payload.mode, 'timeframe_profile_comparison'); frozen = true; return route.fulfill({ json: { campaign_id: 'profile-comparison', status: 'frozen' } }); });
    await page.route('**/v1/research/campaigns/profile-comparison/run', route => route.fulfill({ json: comparison() }));

    await page.goto(baseURL);
    await page.waitForFunction(() => document.getElementById('liveProfile').options.length === 5 && !document.getElementById('liveProfile').disabled);
    await page.waitForFunction(() => document.getElementById('liveProfilePlan').textContent.includes('37'));
    for (const prefix of ['live', 'scan', 'bt']) assert.equal(await page.locator(`#${prefix}Profile`).inputValue(), 'intraday_15m');
    assert.match(await page.locator('#liveProfilePlan').textContent(), /12%.*23%.*65%/s);
    assert.match(await page.locator('#liveProfilePlan').textContent(), /63%/);
    assert.equal(await page.locator('#liveProfilePlan img').count(), 0);

    await page.locator('#liveProfile').selectOption('intraday_30m');
    await page.waitForFunction(() => document.getElementById('liveProfilePlan').textContent.includes('18.5 hours'));
    assert.equal(await page.locator('#liveExecution').inputValue(), '30m');
    assert.equal(await page.locator('#liveContexts').inputValue(), '1h,4h');
    assert.equal(await page.locator('#scanExecution').inputValue(), '15m');
    await page.click('#analyzeButton');
    await page.waitForSelector('#liveResults:not(.hidden)');
    assert.equal(sent.at(-1).payload.profile_id, 'intraday_30m');
    assert.equal(sent.at(-1).payload.execution_timeframe, '30m');
    assert.match(await page.locator('#liveDecisionExplanation').textContent(), /Signal only — execution checks pending/);
    assert.match(await page.locator('#liveDecisionExplanation').textContent(), /Not checked/);
    assert.equal(await page.locator('#liveDecisionExplanation .decision-stage').count(), 6);
    assert.equal(await page.locator('#liveDecisionExplanation img,#decisionReasons img').count(), 0);
    await page.locator('#liveDecisionExplanation summary').click();
    assert.match(await page.locator('#liveDecisionExplanation').textContent(), /-6.5/);

    await page.locator('#liveProfile').selectOption('intraday_15m_weekly');
    await page.waitForFunction(() => document.getElementById('liveProfilePlan').textContent.includes('220 weeks'));
    assert.equal(await page.locator('#liveContexts').inputValue(), '1h,4h,1w');
    await page.locator('#liveContexts').fill('1h,4h');
    assert.equal(await page.locator('#liveProfile').inputValue(), 'custom');
    await page.waitForFunction(() => document.getElementById('liveProfilePlan').textContent.includes('Custom configuration'));

    // A slow response for old custom fields must not overwrite a newer selection.
    const pending = new Promise(resolve => { delayedPreview = { resolve }; });
    await page.locator('#liveContexts').fill('1h,4h,1w');
    await pending;
    await page.locator('#liveProfile').selectOption('intraday_15m');
    await page.waitForFunction(() => document.getElementById('liveProfilePlan').textContent.includes('15m baseline'));
    const oldResponse = page.waitForResponse(response => response.url().endsWith('/strategy/preview') && response.request().postDataJSON().profile_id === 'custom' && response.request().postDataJSON().context_timeframes.endsWith('1w'));
    releasePreview(); delayedPreview = null;
    await oldResponse;
    assert.match(await page.locator('#liveProfilePlan').textContent(), /15m baseline/);
    assert.doesNotMatch(await page.locator('#liveProfilePlan').textContent(), /220 weeks/);

    await page.click('[data-tab="scanner"]');
    await page.locator('#scanProfile').selectOption('intraday_15m_daily');
    await page.waitForFunction(() => document.getElementById('scanProfilePlan').textContent.includes('daily context'));
    assert.equal(await page.locator('#scanContexts').inputValue(), '1h,4h,1d');
    await page.locator('#scanExecution').fill('bad');
    await page.waitForFunction(() => document.getElementById('scanProfilePlan').textContent.includes('Unsupported timeframe'));
    assert.equal(await page.locator('#scanProfile').inputValue(), 'custom');
    assert.equal(await page.locator('#scanProfilePlan img').count(), 0);
    await page.locator('#scanExecution').fill('30m');
    await page.waitForFunction(() => document.getElementById('scanProfilePlan').textContent.includes('Custom configuration'));
    await page.click('#scanButton');
    await page.waitForSelector('#scanResults:not(.hidden)');
    const scanner = sent.find(item => item.kind === 'scan').payload;
    assert.equal(scanner.profile_id, 'custom');
    assert.equal(scanner.execution_timeframe, '30m');
    assert.equal(scanner.context_timeframes, '1h,4h,1d');
    for (const row of await page.locator('#scanRows > tr').all()) await row.locator('details > summary').first().click();
    assert.match(await page.locator('#scanRows').textContent(), /BLOCKED/);
    assert.match(await page.locator('#scanRows').textContent(), /WATCH LONG/);
    assert.match(await page.locator('#scanRows').textContent(), /Expired recorded decision/);
    assert.match(await page.locator('#scanRows').textContent(), /Data or evaluation failed/);
    assert.equal(await page.locator('#scanRows img').count(), 0);

    await page.click('[data-tab="backtest"]');
    await page.locator('#btProfile').selectOption('intraday_30m');
    await page.waitForFunction(() => document.getElementById('btProfilePlan').textContent.includes('30m experiment'));
    await page.click('#backtestButton');
    await page.waitForSelector('#btResults:not(.hidden)');
    assert.equal(sent.find(item => item.kind === 'backtest').payload.profile_id, 'intraday_30m');
    assert.match(await page.locator('#btEvaluatedProfile').textContent(), /entry 30m/);

    await page.click('[data-tab="journal"]');
    await page.locator('#campaignSpecFile').setInputFiles({ name: 'profile-comparison.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify({ mode: 'timeframe_profile_comparison', name: 'Browser fixture', profiles: profiles.slice(0, 3).map(profile => profile.id), baseline_profile: 'intraday_15m' })) });
    await page.click('#freezeCampaignButton');
    await page.waitForSelector('[data-campaign-run="profile-comparison"]');
    const downloaded = page.waitForEvent('download');
    await page.click('[data-campaign-run="profile-comparison"]');
    assert.equal((await downloaded).suggestedFilename(), 'campaign-profile-comparison.json');
    await page.waitForSelector('#campaignComparison:not(.hidden)');
    assert.equal(await page.locator('#campaignComparison tbody tr').count(), 3);
    assert.match(await page.locator('#campaignComparison').textContent(), /No winning profile is selected/);
    assert.match(await page.locator('#campaignComparison').textContent(), /\+10 USDT/);
    assert.match(await page.locator('#campaignComparison').textContent(), /\+0.01R/);
    assert.match(await page.locator('#campaignComparison').textContent(), /Drawdown \+1 pp/);
    assert.match(await page.locator('#campaignComparison').textContent(), /Funding: not included/);
    assert.equal(await page.locator('#campaignComparison img,#campaignJournal img').count(), 0);

    const artifacts = path.resolve('artifacts/ui'); await fs.mkdir(artifacts, { recursive: true });
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: path.join(artifacts, 'profiles-comparison-desktop.png'), fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await assertNoHorizontalOverflow(page);
    await page.click('[data-tab="live"]');
    await page.locator('#liveProfile').selectOption('intraday_15m_weekly');
    await page.waitForFunction(() => document.getElementById('liveProfilePlan').textContent.includes('220 weeks'));
    await page.locator('#liveProfilePlan summary').click();
    await assertNoHorizontalOverflow(page);
    await page.locator('#liveProfile').selectOption('intraday_30m');
    await page.waitForFunction(() => document.getElementById('liveProfilePlan').textContent.includes('30m experiment'));
    assert.equal(await page.locator('#liveContexts').inputValue(), '1h,4h');
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: path.join(artifacts, 'profiles-mobile.png'), fullPage: true });

    const unavailable = await context.newPage();
    await unavailable.route('**/v1/strategy/profiles', route => route.request().headers()['x-api-key'] === 'fixture-key'
      ? route.fulfill({ json: { profiles, default_profile_id: 'intraday_15m' } })
      : route.fulfill({ status: 401, json: { detail: unsafe } }));
    await unavailable.route('**/v1/strategy/preview', route => route.fulfill({ json: resolved(route.request().postDataJSON()) }));
    await unavailable.goto(baseURL);
    await unavailable.waitForFunction(() => document.getElementById('liveProfilePlan').textContent.includes('Profile catalog unavailable'));
    assert.equal(await unavailable.locator('#liveProfile').inputValue(), 'custom');
    assert.equal(await unavailable.locator('#liveExecution').inputValue(), '15m');
    assert.equal(await unavailable.locator('#liveContexts').inputValue(), '1h,4h');
    assert.equal(await unavailable.locator('#liveProfilePlan img').count(), 0);
    await unavailable.locator('#apiKey').fill('fixture-key');
    await unavailable.locator('#liveSymbol').focus();
    await unavailable.waitForFunction(() => document.getElementById('liveProfile').options.length === 5 && !document.getElementById('liveProfile').disabled);
    await unavailable.waitForFunction(() => document.getElementById('liveProfilePlan').textContent.includes('Custom configuration'));
    assert.equal(await unavailable.locator('#liveProfile').inputValue(), 'custom');
    assert.equal(await unavailable.locator('#liveContexts').inputValue(), '1h,4h');
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({ profileSelection: 'passed', customFields: 'passed', backendPlan: 'passed', previewRace: 'passed', decisionStages: 'passed', expiredQualification: 'passed', frozenComparison: 'passed', escaping: 'passed', mobile: 'passed', catalogAuthenticationRecovery: 'passed', pageErrors: errors, previewRequests: previews.length }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
