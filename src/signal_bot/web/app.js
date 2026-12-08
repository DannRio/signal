"use strict";

const $ = (id) => document.getElementById(id);
const state = { lastSnapshot: null, lastScanReport: null, lastEquityCurve: null, autoTimer: null, chartFrame: null, monitorRunning: false, profiles: [], profileRequests: {}, profileTimers: {}, profileCatalogRequest: 0 };

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}
function number(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  return Number(value).toLocaleString(undefined, { maximumFractionDigits: digits });
}
function price(value) {
  if (value === null || value === undefined) return "—";
  const n = Number(value);
  const digits = Math.abs(n) >= 100 ? 2 : Math.abs(n) >= 1 ? 4 : 8;
  return n.toLocaleString(undefined, { maximumFractionDigits: digits });
}
function percent(value, digits = 1) { return `${number(value, digits)}%`; }
function apiHeaders() {
  const headers = { "Content-Type": "application/json" };
  const key = $("apiKey").value.trim();
  if (key) headers["X-API-Key"] = key;
  return headers;
}
async function api(path, options = {}) {
  const response = await fetch(path, { ...options, headers: { ...apiHeaders(), ...(options.headers || {}) } });
  let payload;
  try { payload = await response.json(); } catch { payload = { detail: await response.text() }; }
  if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
  return payload;
}
function setLoading(id, active) { $(id).classList.toggle("hidden", !active); }
function showError(id, error) {
  const element = $(id);
  element.textContent = error instanceof Error ? error.message : String(error);
  element.classList.remove("hidden");
}
function clearError(id) { $(id).classList.add("hidden"); $(id).textContent = ""; }
function actionClass(action) { return `action-${String(action || "").toLowerCase()}`; }

function profilePayload(prefix) {
  return {
    profile_id: $(`${prefix}Profile`).value || "custom",
    execution_timeframe: $(`${prefix}Execution`).value.trim(),
    context_timeframes: $(`${prefix}Contexts`).value.trim(),
  };
}
function historyDuration(row) {
  if (row.minimum_history_seconds == null) return "Unavailable";
  const days = Number(row.minimum_history_seconds) / 86400;
  if (String(row.timeframe).endsWith("w")) return `${number(days / 7, 1)} weeks (${number(days, 1)} days)`;
  return days >= 1 ? `${number(days, 1)} days` : `${number(days * 24, 1)} hours`;
}
function renderProfilePlan(prefix, result) {
  const profile = result.profile, plan = result.plan;
  if (!profile || !plan || !Array.isArray(plan.timeframes)) throw new Error("The server did not return a complete timeframe plan.");
  const tag = profile.id === "custom" ? "Custom configuration" : profile.experimental ? "Experiment" : "Baseline";
  const context = plan.context_timeframes?.length ? plan.context_timeframes.join(", ") : "none";
  const veto = plan.highest_timeframe_veto || {};
  const holding = plan.holding || {};
  const warnings = (plan.warnings || []).map((warning) => `<div class="message warning">${escapeHtml(warning)}</div>`).join("");
  const rows = plan.timeframes.map((row) => `<tr><td>${escapeHtml(row.timeframe)}</td><td>${escapeHtml(row.role)}</td><td>${percent(Number(row.weight) * 100, 1)}</td><td>${number(row.minimum_bars, 0)}</td><td>${escapeHtml(historyDuration(row))}</td></tr>`).join("");
  const vetoText = veto.description || (veto.enabled === false ? "No separate context timeframe selected." : `Highest context checked: ${veto.context_timeframe || plan.highest_timeframe}. Strong-conflict threshold: |score| > ${number(veto.score_threshold, 1)}.`);
  $(`${prefix}ProfilePlan`).innerHTML = `<div class="profile-heading"><strong>${escapeHtml(profile.label)}</strong><span class="badge ${profile.experimental || profile.id === "custom" ? "caution" : "neutral"}">${escapeHtml(tag)}</span></div>
    <p class="muted">Entry: <strong>${escapeHtml(plan.execution_timeframe)}</strong> · Context: <strong>${escapeHtml(context)}</strong></p>
    <p>${escapeHtml(plan.score_note || "Scores and rule alignment describe the strategy's rules; they are not win probabilities.")}</p>
    <details><summary>Weights, minimum history, and exit limits</summary><div class="table-wrap"><table><thead><tr><th>Timeframe</th><th>Role</th><th>Weight</th><th>Min. closed candles</th><th>Minimum history</th></tr></thead><tbody>${rows}</tbody></table></div>
    <div class="profile-facts"><p><strong>Highest-context veto:</strong> ${escapeHtml(vetoText)}</p><p><strong>Required timeframe agreement:</strong> ${percent(Number(plan.minimum_consensus) * 100, 1)}</p>
    <p><strong>Maximum holding period:</strong> ${number(holding.maximum_bars, 0)} ${escapeHtml(holding.timeframe || plan.execution_timeframe)} candles (${number(holding.maximum_hours, 1)} hours). A stop, target, or other exit rule can close a position earlier.</p>
    <p class="muted">Historical tests need this initial candle history before the evaluated interval. Changing the entry timeframe also changes the elapsed time represented by a bar-based holding limit.</p></div></details>${warnings}`;
}
function scheduleProfilePreview(prefix, delay = 0) {
  const request = (state.profileRequests[prefix] || 0) + 1;
  state.profileRequests[prefix] = request;
  clearTimeout(state.profileTimers[prefix]);
  $(`${prefix}ProfilePlan`).innerHTML = '<p class="muted">Checking the selected timeframe requirements…</p>';
  state.profileTimers[prefix] = setTimeout(async () => {
    try {
      const result = await api("/v1/strategy/preview", { method: "POST", body: JSON.stringify(profilePayload(prefix)) });
      if (state.profileRequests[prefix] === request) renderProfilePlan(prefix, result);
    } catch (error) {
      if (state.profileRequests[prefix] === request) {
        $(`${prefix}ProfilePlan`).innerHTML = `<div class="message error">Timeframe plan unavailable: ${escapeHtml(error.message)} Check the selected timeframes before running.</div>`;
      }
    }
  }, delay);
}
function setupProfiles() {
  const prefixes = ["live", "scan", "bt"];
  for (const prefix of prefixes) {
    $(`${prefix}Profile`).addEventListener("change", () => {
      const selected = state.profiles.find((profile) => profile.id === $(`${prefix}Profile`).value);
      if (selected) {
        const execution = $(`${prefix}Execution`);
        if (execution.tagName === "SELECT" && !Array.from(execution.options).some((option) => option.value === selected.execution_timeframe)) {
          execution.add(new Option(selected.execution_timeframe, selected.execution_timeframe));
        }
        execution.value = selected.execution_timeframe;
        $(`${prefix}Contexts`).value = selected.context_timeframes.join(",");
      }
      scheduleProfilePreview(prefix);
    });
    for (const suffix of ["Execution", "Contexts"]) {
      $(`${prefix}${suffix}`).addEventListener("input", () => {
        $(`${prefix}Profile`).value = "custom";
        scheduleProfilePreview(prefix, 250);
      });
    }
  }
  refreshProfileCatalog();
}
async function refreshProfileCatalog() {
  const prefixes = ["live", "scan", "bt"];
  const request = ++state.profileCatalogRequest;
  for (const prefix of prefixes) {
    state.profileRequests[prefix] = (state.profileRequests[prefix] || 0) + 1;
    clearTimeout(state.profileTimers[prefix]);
    $(`${prefix}Profile`).disabled = true;
  }
  try {
    const catalog = await api("/v1/strategy/profiles");
    if (request !== state.profileCatalogRequest) return;
    if (!Array.isArray(catalog.profiles) || !catalog.profiles.length) throw new Error("No strategy profiles were returned.");
    state.profiles = catalog.profiles;
    for (const prefix of prefixes) {
      const selector = $(`${prefix}Profile`), current = selector.value;
      selector.innerHTML = catalog.profiles.map((profile) => `<option value="${escapeHtml(profile.id)}">${escapeHtml(profile.label)}${profile.experimental ? " · experiment" : " · baseline"}</option>`).join("") + '<option value="custom">Custom</option>';
      selector.value = current === "custom" ? "custom" : (catalog.profiles.some((profile) => profile.id === current) ? current : catalog.default_profile_id);
      if (!selector.value) selector.value = "custom";
      selector.disabled = false;
      scheduleProfilePreview(prefix);
    }
  } catch (error) {
    if (request !== state.profileCatalogRequest) return;
    state.profiles = [];
    for (const prefix of prefixes) {
      const selector = $(`${prefix}Profile`);
      selector.innerHTML = '<option value="custom">Custom</option>';
      selector.disabled = false;
      $(`${prefix}ProfilePlan`).innerHTML = `<div class="message error">Profile catalog unavailable: ${escapeHtml(error.message)} Your explicit timeframe fields are preserved.</div>`;
    }
  }
}

function decisionExplanationHtml(explanation, expired = false) {
  if (!explanation) return '<p class="muted">Structured decision checks were not included in this recorded result. Review its original reasons and diagnostics.</p>';
  const outcomes = { actionable: "Actionable at observation", blocked: "Blocked", watch_long: "Watch long", watch_short: "Watch short", no_trade: "No trade", failed: "Data or evaluation failed", signal_only: "Signal only — execution checks pending" };
  const stageLabels = { passed: "Passed", blocked: "Blocked", waiting: "Waiting", not_evaluated: "Not evaluated", not_checked: "Not checked", failed: "Failed" };
  const stageClasses = { passed: "passed", blocked: "blocked", waiting: "watch", not_evaluated: "unchecked", not_checked: "unchecked", failed: "failed" };
  const stages = (explanation.stages || []).map((stage) => `<section class="decision-stage stage-${stageClasses[stage.status] || "unavailable"}"><h4>${escapeHtml(stage.label)}<span>${escapeHtml(stageLabels[stage.status] || stage.status)}</span></h4><p>${escapeHtml(stage.detail)}</p></section>`).join("");
  const contributions = (explanation.timeframes || []).map((row) => `<tr><td>${escapeHtml(row.timeframe)}${row.highest_context ? '<span class="baseline-label">Highest context</span>' : ""}</td><td>${row.weight == null ? "—" : percent(row.weight * 100, 1)}</td><td>${number(row.score, 2)}</td><td>${number(row.weighted_score, 2)}</td><td>${row.agrees_with_direction == null ? "Not directional" : row.agrees_with_direction ? "Agrees" : "Opposes / neutral"}</td></tr>`).join("");
  const limits = (explanation.limits || []).map((line) => `<li>${escapeHtml(line)}</li>`).join("");
  return `<p class="decision-summary"><strong>${expired ? "Expired recorded decision" : escapeHtml(outcomes[explanation.outcome] || explanation.outcome)}</strong><br>${escapeHtml(explanation.summary)}</p>
    ${expired ? '<div class="message warning">The quote or decision validity has expired. These are historical checks; run a new scan for current qualification.</div>' : ""}
    <div class="decision-stages">${stages}</div>
    ${contributions ? `<details class="scan-rejections"><summary>Recorded timeframe contributions</summary><div class="table-wrap"><table><thead><tr><th>Timeframe</th><th>Weight</th><th>Score</th><th>Weighted contribution</th><th>Direction</th></tr></thead><tbody>${contributions}</tbody></table></div></details>` : ""}
    ${limits ? `<ul class="decision-limits muted">${limits}</ul>` : ""}<p class="muted">Scores and rule alignment are not win probabilities.</p>`;
}
function evaluatedProfileText(value) {
  if (!value?.profile) return "";
  const profile = value.profile;
  return `Evaluated profile: ${profile.label} · entry ${profile.execution_timeframe} · context ${(profile.context_timeframes || []).join(", ") || "none"}`;
}
function evaluatedProfileHtml(value) {
  const description = evaluatedProfileText(value);
  return description ? `<p class="muted">${escapeHtml(description)}</p>` : "";
}

async function checkHealth() {
  try {
    const health = await fetch("/health").then((r) => r.json());
    $("healthBadge").textContent = `Web online · monitor ${health.monitor_state || "unknown"} · v${health.version}`;
    $("healthBadge").className = health.status === "ok" ? "badge good" : "badge bad";
  } catch {
    $("healthBadge").textContent = "Service unavailable";
    $("healthBadge").className = "badge bad";
  }
}

function livePayload() {
  return {
    ...profilePayload("live"),
    exchange_id: $("liveExchange").value.trim(),
    market_type: $("liveMarketType").value,
    symbol: $("liveSymbol").value.trim(),
    execution_timeframe: $("liveExecution").value.trim(),
    context_timeframes: $("liveContexts").value.trim(),
    equity: Number($("liveEquity").value),
    risk_percent: Number($("liveRisk").value),
    maximum_notional_multiple: Number($("liveLeverage").value),
    chart_bars: Number($("liveChartBars").value),
    limit: 500,
  };
}
async function analyzeMarket() {
  clearError("liveError"); setLoading("liveLoading", true); $("liveResults").classList.add("hidden");
  try {
    const snapshot = await api("/v1/market-snapshot", { method: "POST", body: JSON.stringify(livePayload()) });
    state.lastSnapshot = snapshot;
    $("liveResults").classList.remove("hidden");
    renderLive(snapshot);
  } catch (error) { showError("liveError", error); }
  finally { setLoading("liveLoading", false); }
}
function renderLive(snapshot) {
  const signal = snapshot.signal;
  $("regimeValue").textContent = signal.regime.replaceAll("_", " ").toUpperCase();
  $("actionValue").textContent = signal.action.replaceAll("_", " ").toUpperCase();
  $("actionValue").className = actionClass(signal.action);
  $("scoreValue").textContent = `${number(signal.score, 1)} / 100`;
  $("confidenceValue").textContent = percent(signal.confidence, 1);
  $("consensusValue").textContent = percent(signal.consensus * 100, 0);
  $("candleValue").textContent = new Date(signal.generated_at).toLocaleString();
  renderTradePlan(signal);
  renderReasons(signal);
  $("liveDecisionExplanation").innerHTML = `${evaluatedProfileHtml(snapshot.timeframe_profile)}${decisionExplanationHtml(snapshot.decision_explanation)}`;
  renderTimeframes(signal.timeframe_states || []);
  drawCandles($("priceChart"), snapshot.candles || [], signal.entry_plan);
}
function renderTradePlan(signal) {
  const plan = signal.entry_plan;
  if (!plan) {
    $("tradePlan").innerHTML = `<div class="message info" style="grid-column:1/-1">No confirmed entry plan. ${signal.trigger_price ? `Watch trigger: <strong>${price(signal.trigger_price)}</strong>` : "Wait for directional alignment and confirmation."}</div>`;
    return;
  }
  const entries = [
    ["Side", plan.side.toUpperCase()], ["Setup", plan.setup_type.toUpperCase()],
    ["Entry zone", `${price(plan.entry_low)} – ${price(plan.entry_high)}`], ["Reference", price(plan.reference_entry)],
    ["Stop loss", price(plan.stop_loss)], ["TP1", price(plan.take_profit_1)],
    ["TP2", price(plan.take_profit_2)], ["TP3", price(plan.take_profit_3)],
    ["Base-asset quantity", number(plan.position_size, 8)], ["Notional", number(plan.notional_value, 2)],
    ["Planned risk", number(plan.actual_risk_amount, 2)], ["Est. round-trip cost", number(plan.estimated_round_trip_cost, 2)],
  ];
  $("tradePlan").innerHTML = entries.map(([label, value]) => `<div class="plan-item"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join("");
}
function renderReasons(signal) {
  const reasons = (signal.reasons || []).map((text) => `<div class="reason">${escapeHtml(text)}</div>`);
  const warnings = (signal.warnings || []).map((text) => `<div class="reason warning">${escapeHtml(text)}</div>`);
  $("decisionReasons").innerHTML = [...reasons, ...warnings].join("") || '<p class="muted">No explanations returned.</p>';
}
function renderTimeframes(states) {
  $("timeframeRows").innerHTML = states.map((item) => `<tr>
    <td>${escapeHtml(item.timeframe)}</td><td>${escapeHtml(item.regime.replaceAll("_", " "))}</td>
    <td>${number(item.score, 1)}</td><td>${percent(item.confidence, 1)}</td><td>${number(item.adx, 1)}</td>
    <td>${number(item.rsi, 1)}</td><td>${percent(item.atr_percent * 100, 2)}</td><td>${number(item.volume_ratio, 2)}</td>
  </tr>`).join("");
}

function scannerPayload() {
  const mode = $("scanMode").value;
  return {
    ...profilePayload("scan"),
    exchange_id: $("scanExchange").value.trim(), market_type: $("scanMarketType").value,
    symbols: mode === "explicit" ? $("scanSymbols").value.trim() : "", auto_universe: mode === "auto",
    quote_currencies: $("scanQuotes").value.trim(), max_markets: Number($("scanMax").value),
    minimum_quote_volume: Number($("scanVolume").value), maximum_spread_bps: Number($("scanSpread").value),
    execution_timeframe: $("scanExecution").value.trim(), context_timeframes: $("scanContexts").value.trim(),
    equity: Number($("liveEquity").value), risk_percent: Number($("liveRisk").value),
    maximum_notional_multiple: Number($("liveLeverage").value), limit: 500,
    maximum_quote_age_seconds: Number($("scanQuoteAge").value), scan_timeout_seconds: Number($("scanTimeout").value),
    track_paper: $("scanPaper").value === "on", paper_account: $("scanPaperAccount").value.trim() || "default",
  };
}
async function runScan() {
  clearError("scanError"); setLoading("scanLoading", true); $("scanResults").classList.add("hidden");
  $("scanButton").disabled = true;
  $("scanLoading").textContent = "Checking markets and reusing validated candle history…";
  const progressTimer = setInterval(async () => {
    try {
      const status = await api("/v1/scanner/status");
      if (status.progress?.running) $("scanLoading").textContent = `${status.progress.completed_markets} / ${status.progress.requested_markets} markets checked${status.progress.current_symbol ? ` · ${status.progress.current_symbol}` : " · verifying quotes"}`;
    } catch { /* The scan response remains the authoritative outcome. */ }
  }, 1500);
  try {
    state.lastScanReport = await api("/v1/scan", { method: "POST", body: JSON.stringify(scannerPayload()) });
    renderScanReport(state.lastScanReport);
    $("scanResults").classList.remove("hidden");
  } catch (error) { showError("scanError", error); }
  finally { clearInterval(progressTimer); setLoading("scanLoading", false); $("scanButton").disabled = false; }
}
function scanItemIsCurrent(item, now = Date.now()) {
  return Boolean(item.actionable && item.valid_until && new Date(item.valid_until).getTime() > now);
}
function renderScanReport(report) {
  const currentCount = report.items.filter((item) => scanItemIsCurrent(item)).length;
  $("scanSummary").textContent = `${report.status.toUpperCase()} · ${currentCount} qualified now · ${report.analyzed_markets} analyzed · ${report.blocked_markets} blocked · ${report.failed_markets} failed · ${report.rejected_markets} rejected · ${number(report.duration_seconds, 1)}s`;
  $("scanAudit").textContent = `Snapshot ${new Date(report.started_at).toLocaleString()} · ${report.considered_markets} considered · ${report.excluded_by_limit} excluded by market limit · Run ${report.run_id || "not journaled"}${report.timeframe_profile ? ` · ${evaluatedProfileText(report.timeframe_profile)}` : ""}`;
  $("scanMessages").innerHTML = (report.errors || []).map((error) => `<div class="message error"><strong>${escapeHtml(error.code)}</strong>: ${escapeHtml(error.message)}</div>`).join("") || (report.status === "empty" ? '<div class="message info">No markets passed the filters. Review the rejection reasons below.</div>' : "");
  const counters = report.metrics?.counters || {};
  $("scanMetrics").innerHTML = [
    ["HTTP requests", number(counters.http_requests, 0)], ["Downloaded candles", number(counters.ohlcv_rows, 0)],
    ["Reused candle windows", number(counters.cache_hits || 0, 0)], ["Reused analyses", number(counters.signal_cache_hits || 0, 0)],
  ].map(([label, value]) => `<article class="metric-card"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");
  $("scanTiming").innerHTML = Object.entries(report.metrics?.timings_seconds || {}).map(([label, value]) => `<div>${escapeHtml(label.replaceAll("_", " "))}</div><div>${number(value, 3)}s</div>`).join("");
  if (report.paper) $("scanMessages").innerHTML += `<div class="message info">Paper observation recorded for ${escapeHtml(report.paper.summary?.account_id || "account")}. Open ${number(report.paper.summary?.open_positions, 0)}; unresolved ${number(report.paper.summary?.unresolved_positions, 0)}. See Paper outcomes.</div>` + (report.paper.errors || []).map((error) => `<div class="message error">${escapeHtml(error.message)}</div>`).join("");
  $("scanRows").innerHTML = report.items.map((item) => {
    const candidate = item.candidate;
    const signal = item.signal;
    if (!signal || item.status === "failed") return `<tr><td>${number(item.rank, 0)}</td><td>${escapeHtml(candidate.symbol)}</td><td colspan="7" class="negative-text">FAILED [${escapeHtml(item.error_code)}] ${escapeHtml(item.error)}</td><td><details><summary>Decision checks</summary><div class="scan-detail">${decisionExplanationHtml(item.decision_explanation)}</div></details></td></tr>`;
    const current = scanItemIsCurrent(item);
    const expired = item.actionable && !current;
    const label = item.status === "blocked" ? "BLOCKED" : expired ? "EXPIRED" : current ? `QUALIFIED ${signal.action.toUpperCase()}` : signal.action.replaceAll("_", " ").toUpperCase();
    const plan = item.contract_plan;
    const age = candidate.quote_timestamp ? Math.max(0, (Date.now() - new Date(candidate.quote_timestamp).getTime()) / 1000) : null;
    const details = [
      ...(item.blocked_reasons || []),
      ...(expired ? ["Quote or decision validity expired. Run a new scan."] : []),
      `Candle decision: ${new Date(signal.generated_at).toLocaleString()}`,
      `Quote age: ${number(age, 1)}s; bid ${price(candidate.bid)}, ask ${price(candidate.ask)}`,
      `Volume source: ${candidate.volume_source}; observed ${candidate.metadata_observed_at ? new Date(candidate.metadata_observed_at).toLocaleString() : "unknown"}`,
      `Funding: ${candidate.funding_rate == null ? "unavailable" : percent(candidate.funding_rate * 100, 5)}; interval ${number(candidate.funding_interval_hours, 1)}h; next ${candidate.next_funding_at ? new Date(candidate.next_funding_at).toLocaleString() : "unavailable"}`,
      `Mark ${price(candidate.mark_price)}; index ${price(candidate.index_price)}`,
      `Valid until: ${item.valid_until ? new Date(item.valid_until).toLocaleString() : "unavailable"}`,
    ];
    if (plan) details.push(`Rounded entry ${price(plan.entry_low)}–${price(plan.entry_high)}, stop ${price(plan.stop_loss)}, TP ${price(plan.take_profit_1)} / ${price(plan.take_profit_2)} / ${price(plan.take_profit_3)}`, `Quantity ${number(plan.contracts, 8)} contracts = ${number(plan.base_quantity, 8)} ${candidate.base}; notional ≤ ${number(plan.notional_value, 2)} USDT; modeled risk ≤ ${number(plan.actual_risk_amount, 2)} USDT`, `Net reward/risk at TP1 / TP2 / TP3: ${number(plan.net_reward_to_risk_1, 2)} / ${number(plan.net_reward_to_risk_2, 2)} / ${number(plan.net_reward_to_risk_3, 2)} (full exit at each target; funding excluded)`);
    for (const [timeframe, data] of Object.entries(item.data_quality || {})) details.push(`${timeframe}: ${data.rows} bars, closed through ${new Date(data.last_close).toLocaleString()}, SHA-256 ${data.sha256}`);
    return `<tr><td>${item.rank}</td><td><strong>${escapeHtml(candidate.symbol)}</strong></td>
      <td class="${current ? actionClass(signal.action) : ""}">${escapeHtml(label)}</td>
      <td>${escapeHtml(signal.regime.replaceAll("_", " "))}</td><td>${percent(signal.confidence, 1)}</td>
      <td>${percent(signal.consensus * 100, 0)}</td><td>${number(candidate.quote_volume, 0)}</td>
      <td>${number(candidate.spread_bps, 1)}</td><td>${plan ? number(plan.contracts, 8) : "—"}</td>
      <td><details><summary>Diagnostics</summary><div class="scan-detail">${decisionExplanationHtml(item.decision_explanation, expired)}${details.map((value) => `<p>${escapeHtml(value)}</p>`).join("")}${item.replay_id ? `<button type="button" data-replay="${escapeHtml(item.replay_id)}">Verify replay</button><button type="button" data-export-replay="${escapeHtml(item.replay_id)}">Export inputs</button>` : ""}</div></details></td></tr>`;
  }).join("") || '<tr><td colspan="10">No analyzed markets in this scan.</td></tr>';
  $("scanRejections").innerHTML = (report.rejections || []).map((item) => `<tr><td>${escapeHtml(item.symbol)}</td><td>${escapeHtml(item.code)}</td><td>${escapeHtml(item.reason)}</td></tr>`).join("") || '<tr><td colspan="3">No markets rejected.</td></tr>';
}
function updateScanExpiry() {
  const report = state.lastScanReport;
  if (!report) return;
  const expired = report.items.filter((item) => item.actionable && !scanItemIsCurrent(item)).length;
  if (expired !== (state.expiredScanItems || 0)) {
    state.expiredScanItems = expired;
    renderScanReport(report);
  }
}
setInterval(updateScanExpiry, 1000);

function backtestPayload() {
  return {
    ...profilePayload("bt"),
    exchange_id: $("btExchange").value.trim(), market_type: $("btMarketType").value,
    symbol: $("btSymbol").value.trim(), execution_timeframe: $("btExecution").value.trim(),
    context_timeframes: $("btContexts").value.trim(), start: $("btStart").value,
    end: $("btEnd").value, equity: Number($("btEquity").value), risk_percent: Number($("btRisk").value),
    maximum_notional_multiple: Number($("btLeverage").value),
    monte_carlo_simulations: Number($("btMonteCarlo").value), resume: true, strict_gaps: false,
  };
}
async function runBacktest(fullValidation = false) {
  clearError("btError"); setLoading("btLoading", true); $("btResults").classList.add("hidden");
  try {
    const endpoint = fullValidation ? "/v1/research/validate" : "/v1/backtest/live";
    const payload = backtestPayload();
    const evidence = $("futuresEvidenceFile").files[0];
    if (evidence) payload.futures_inputs = JSON.parse(await evidence.text());
    const response = await api(endpoint, { method: "POST", body: JSON.stringify(payload) });
    $("btResults").classList.remove("hidden");
    if (fullValidation) renderValidationResponse(response); else renderBacktestResponse(response);
  } catch (error) { showError("btError", error); }
  finally { setLoading("btLoading", false); }
}
function renderBacktestResponse(response) {
  const result = response.result;
  const diagnostics = response.diagnostics;
  renderBacktestCore(result, diagnostics);
  $("btEvaluatedProfile").textContent = evaluatedProfileText(response.timeframe_profile);
  $("validationGate").innerHTML = '<p class="muted">Run Full validation to test untouched data, cost stress, and Monte Carlo risk.</p>';
}
function renderValidationResponse(response) {
  const validation = response.validation;
  const base = validation.base;
  renderBacktestCore(base.summary, base);
  $("btEvaluatedProfile").textContent = evaluatedProfileText(response.timeframe_profile);
  renderGate(validation.gate, validation);
}
function renderBacktestCore(result, diagnostics) {
  const simulation = result.simulation_metadata || diagnostics.simulation_metadata || {};
  $("futuresSimulation").textContent = simulation.funding_modeled ? `Funding P&L: ${number(result.funding_pnl, 2)} USDT. Contract sizing uses supplied specifications; review the evidence assumptions. Margin and liquidation are not modeled.` : "Historical funding is not included in this result. Upload complete futures evidence to enable settlement and contract-lot accounting.";
  const pf = result.profit_factor == null ? (result.trades > 0 && result.net_pnl > 0 ? "∞" : "—") : number(result.profit_factor, 2);
  const metrics = [
    ["Total return", percent(result.total_return_percent, 2), result.total_return_percent >= 0],
    ["Net P&L", number(result.net_pnl, 2), result.net_pnl >= 0], ["Trades", number(result.trades, 0), null],
    ["Win rate", percent(result.win_rate_percent, 1), null], ["Profit factor", pf, (result.profit_factor == null ? result.trades > 0 && result.net_pnl > 0 : result.profit_factor >= 1)],
    ["Expectancy", `${number(result.expectancy_r, 3)}R`, result.expectancy_r >= 0],
    ["Max drawdown", percent(result.max_drawdown_percent, 2), result.max_drawdown_percent <= 25],
    ["Ending equity", number(result.ending_equity, 2), result.ending_equity >= result.starting_equity],
  ];
  $("btMetrics").innerHTML = metrics.map(([label, value, positive]) => `<article class="metric-card ${positive === null ? "" : positive ? "positive" : "negative"}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");
  state.lastEquityCurve = result.equity_curve || [];
  drawLineChart($("equityChart"), state.lastEquityCurve);
  const q = diagnostics.trade_quality || {};
  const quality = [
    ["Average win", `${number(q.average_win_r, 3)}R`], ["Average loss", `${number(q.average_loss_r, 3)}R`],
    ["Payoff ratio", number(q.payoff_ratio, 2)], ["Median trade", `${number(q.median_r, 3)}R`],
    ["SQN", number(q.system_quality_number, 2)], ["Longest loss streak", number(q.longest_loss_streak, 0)],
    ["Average holding", `${number(q.average_holding_bars, 1)} bars`], ["Largest loss", `${number(q.largest_loss_r, 2)}R`],
  ];
  $("tradeQuality").innerHTML = quality.map(([label, value]) => `<div>${escapeHtml(label)}</div><div><strong>${escapeHtml(value)}</strong></div>`).join("");
  const yearly = diagnostics.yearly || {};
  $("yearlyRows").innerHTML = Object.entries(yearly).sort().map(([year, item]) => `<tr><td>${escapeHtml(year)}</td><td>${item.trades}</td><td>${percent(item.win_rate_percent, 1)}</td><td class="${item.net_pnl >= 0 ? "positive-text" : "negative-text"}">${number(item.net_pnl, 2)}</td><td>${number(item.average_r, 3)}R</td><td>${item.profit_factor == null ? "∞" : number(item.profit_factor, 2)}</td></tr>`).join("") || '<tr><td colspan="6">No completed trades.</td></tr>';
  $("tradeRows").innerHTML = (result.trades_detail || []).slice().reverse().map((trade) => `<tr><td>${new Date(trade.entry_time).toLocaleString()}</td><td>${new Date(trade.exit_time).toLocaleString()}</td><td>${escapeHtml(trade.side)}</td><td>${escapeHtml(trade.setup_type)}</td><td>${price(trade.entry_price)}</td><td>${price(trade.exit_price)}</td><td class="${trade.net_pnl >= 0 ? "positive-text" : "negative-text"}">${number(trade.net_pnl, 2)}</td><td>${number(trade.r_multiple, 3)}R</td><td>${escapeHtml(trade.exit_reason)}</td></tr>`).join("") || '<tr><td colspan="9">No completed trades.</td></tr>';
}
function renderGate(gate, validation) {
  const statusClass = gate.status.startsWith("PASS") ? "positive-text" : gate.status === "FAIL" ? "negative-text" : "";
  const checks = gate.checks.map((check) => `<div class="gate-check"><span class="${check.passed ? "gate-pass" : "gate-fail"}">${check.passed ? "✓" : "✕"}</span><span>${escapeHtml(check.name.replaceAll("_", " "))}<small class="muted"><br>${escapeHtml(check.requirement)}</small></span><strong>${escapeHtml(check.available === false ? "Missing" : typeof check.value === "boolean" ? (check.value ? "Yes" : "No") : number(check.value, 3))}</strong></div>`).join("");
  const mc = validation.monte_carlo || {};
  $("validationGate").innerHTML = `<h3 class="${statusClass}">${escapeHtml(gate.status.replaceAll("_", " "))}</h3>${checks}<p class="muted">${escapeHtml((gate.limitations || []).join(" "))}</p><p class="muted">Monte Carlo chance of ending below start: ${mc.probability_ending_below_start == null ? "—" : percent(mc.probability_ending_below_start * 100, 1)}</p>`;
}

async function refreshJournal() {
  clearError("journalError");
  try {
    const [signals, backtests, datasets, snapshots, measured] = await Promise.all([
      api("/v1/journal/signals?limit=30"), api("/v1/journal/backtests?limit=20"), api("/v1/datasets?limit=50"),
      api("/v1/scanner/replays?limit=20"), api("/v1/scanner/metrics?limit=100")
    ]);
    $("journalMetrics").innerHTML = [
      ["Recent signals", signals.items.length], ["Recent backtests", backtests.items.length], ["Datasets", datasets.items.length]
    ].map(([label, value]) => `<article class="metric-card"><span>${label}</span><strong>${value}</strong></article>`).join("");
    $("signalJournal").innerHTML = signals.items.map((item) => `<div class="journal-item"><strong>${escapeHtml(item.symbol)} · <span class="${actionClass(item.action)}">${escapeHtml(item.action.toUpperCase())}</span></strong><div class="journal-meta">${escapeHtml(item.regime)} · score ${number(item.score, 1)} · ${new Date(item.generated_at).toLocaleString()}</div></div>`).join("") || '<p class="muted">No signals recorded yet.</p>';
    $("datasetJournal").innerHTML = datasets.items.map((item) => `<div class="journal-item"><strong>${escapeHtml(item.symbol)} · ${escapeHtml(item.timeframe)}</strong><div class="journal-meta">${number(item.rows, 0)} rows · ${item.gaps} gaps · ${escapeHtml(item.exchange_id)} · updated ${new Date(item.updated_at).toLocaleString()}</div></div>`).join("") || '<p class="muted">No historical datasets yet.</p>';
    $("backtestJournal").innerHTML = backtests.items.map((item) => {
      const result = item.result.summary || item.result.base?.summary || item.result.result || {};
      return `<div class="journal-item"><strong>${escapeHtml(item.request.symbol || "Unknown")} · ${escapeHtml(item.request.execution_timeframe || "")}</strong><div class="journal-meta">${new Date(item.created_at).toLocaleString()} · return ${number(result.total_return_percent, 2)}% · trades ${number(result.trades, 0)}</div></div>`;
    }).join("") || '<p class="muted">No backtests recorded yet.</p>';
    $("replayJournal").innerHTML = snapshots.items.map((item) => `<div class="journal-item"><strong>${escapeHtml(item.symbol)} · ${escapeHtml(item.action)}</strong><div class="journal-meta">${new Date(item.captured_at).toLocaleString()}</div><button type="button" data-replay="${escapeHtml(item.snapshot_id)}">Verify replay</button><button type="button" data-export-replay="${escapeHtml(item.snapshot_id)}">Export inputs</button><span class="replay-result muted"></span></div>`).join("") || '<p class="muted">Run a scan to capture complete input evidence.</p>';
    $("workloadMetrics").innerHTML = measured.groups.map((group) => `<div class="journal-item"><strong>${number(group.workload.symbols.length, 0)} markets · ${escapeHtml(group.cache_state.replaceAll("_", " "))}</strong><div class="journal-meta">${number(group.runs, 0)} runs · median ${number(group.duration_seconds.p50, 3)}s · 95th percentile ${number(group.duration_seconds.p95, 3)}s · coverage ${number(group.coverage_percent, 1)}%</div></div>`).join("") || '<p class="muted">No scan measurements yet.</p>';
  } catch (error) { showError("journalError", error); }
  refreshCampaigns();
}

function detailRows(rows) {
  return rows.map(([label, value]) => `<div>${escapeHtml(label)}</div><div><strong>${escapeHtml(value ?? "—")}</strong></div>`).join("");
}
function bytes(value) { return value == null ? "—" : `${number(value / 1024 ** 2, 1)} MiB`; }
function timestamp(value) { return value ? new Date(value).toLocaleString() : "No record"; }
function verifiedIsolatedRestore(receipt) {
  return receipt?.verified === true && Boolean(receipt.restored_to) && receipt.protected_records_match === true;
}
function restoreVerificationLabel(receipt) {
  if (!receipt) return "No record";
  if (receipt.verified !== true) return "Verification did not pass";
  if (!receipt.restored_to) return "Backup checked only; no isolated restore";
  if (receipt.protected_records_match !== true) return "Isolated copy recorded; protected records unverified";
  return timestamp(receipt.verified_at);
}
function downloadJSON(value, filename) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: "application/json" }));
  const link = document.createElement("a"); link.href = url; link.download = filename; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
async function selectedJSON(id) {
  const file = $(id).files[0];
  if (!file) throw new Error("Select the JSON evidence or specification file first.");
  if (file.size > 20 * 1024 ** 2) throw new Error("This dashboard upload is limited to 20 MiB; use the CLI for larger local evidence.");
  return JSON.parse(await file.text());
}

async function refreshOperations() {
  clearError("operationsError");
  try {
    const result = await api("/v1/operations/status");
    const monitor = result.monitor, storage = result.storage, counts = result.alerts.counts || {};
    state.monitorRunning = !!monitor.running;
    $("operationsMetrics").innerHTML = [["Monitor", monitor.state], ["Storage", storage.status], ["Pending alerts", result.alerts.pending], ["Backup", storage.backup_due ? "Due" : "Current"]].map(([label, value]) => `<article class="metric-card"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");
    $("monitorStatus").textContent = monitor.running ? `Monitor ${monitor.state}. Last heartbeat ${timestamp(monitor.heartbeat_at)}.` : `Monitor ${monitor.state}. The web dashboard can remain online while monitoring is stopped.`;
    $("monitorDetails").innerHTML = detailRows([["Last successful scan", timestamp(monitor.last_success_at)], ["Last verified quote", timestamp(monitor.last_quote_at)], ["Completed scans", number(monitor.scan_count || 0, 0)], ["Latest problem", monitor.last_error || "None recorded"]]);
    $("startMonitorButton").disabled = !!monitor.running;
    $("stopMonitorButton").disabled = !monitor.running;
    $("storageStatus").textContent = `${bytes(storage.database.physical_bytes)} database and WAL · ${number(storage.scans.count, 0)} retained reports · ${bytes(storage.database.free_space_bytes)} free. ${storage.scans.retention_backlog ? "Retention work remains pending." : "Retention is within the configured limits."}`;
    $("storageDetails").innerHTML = detailRows([["Latest backup", timestamp(storage.last_successful_backup?.created_at)], ["Isolated restore verified", restoreVerificationLabel(storage.last_verified_restore)], ["Oldest retained scan", timestamp(storage.scans.oldest_retained_at)], ["Database durability", `${storage.database.journal_mode} / ${storage.database.synchronous}`], ["SQLite runtime", storage.runtime.version], ["Maintenance problem", result.maintenance.local_error || result.maintenance.last_record?.error || "None recorded"]]);
    $("storageWarnings").innerHTML = storage.warnings.map((warning) => `<div class="message error">${escapeHtml(warning.message)}</div>`).join("");
    $("outboxStatus").innerHTML = Object.entries(counts).map(([status, count]) => `<div class="journal-item"><strong>${escapeHtml(status)}: ${number(count, 0)}</strong></div>`).join("") || '<p class="muted">No alert delivery records yet.</p>';
    checkHealth();
  } catch (error) { showError("operationsError", error); }
}

async function operationAction(action) {
  clearError("operationsError");
  const buttonId = {start: "startMonitorButton", stop: "stopMonitorButton", maintain: "maintainStorageButton", backup: "backupStorageButton"}[action];
  $(buttonId).disabled = true;
  try {
    if (action === "start") await api("/v1/monitor/start", { method: "POST", body: JSON.stringify(scannerPayload()) });
    if (action === "stop") await api("/v1/monitor/stop", { method: "POST" });
    if (action === "maintain") {
      const result = await api("/v1/storage/maintain", { method: "POST", body: JSON.stringify({ max_batches: 4 }) });
      $("storageResult").textContent = `Archived and pruned ${number(result.pruned_reports, 0)} reports. ${result.status.scans.retention_backlog ? "More bounded batches are needed." : "Current retention limits are satisfied."}`;
    }
    if (action === "backup") {
      $("storageResult").textContent = "Creating an online backup and verifying an isolated restore…";
      const result = await api("/v1/storage/backup", { method: "POST", body: JSON.stringify({ reason: "manual" }) });
      const verified = result.restore_verification;
      $("storageResult").textContent = verifiedIsolatedRestore(verified)
        ? `Backup verified: ${result.path}. An isolated restored copy and its protected records were verified. ${verified.replays?.checked ? `${number(verified.replays.checked, 0)} pinned replay(s) checked; ${number(verified.replays.remaining_unchecked || 0, 0)} remain unchecked.` : "No pinned replays were checked; replay recovery evidence is still unproven."}`
        : verified?.verified === true ? `Backup integrity verified: ${result.path}. An isolated restore with matching protected records has not been verified.`
          : "Restore verification did not pass. Review the recorded evidence.";
    }
    await refreshOperations();
  } catch (error) { showError("operationsError", error); }
  finally { $(buttonId).disabled = action === "start" ? state.monitorRunning : action === "stop" ? !state.monitorRunning : false; }
}

async function assessReadiness() {
  clearError("operationsError"); $("assessReadinessButton").disabled = true;
  try {
    const markets = $("scanMode").value === "explicit" ? Math.max(1, new Set($("scanSymbols").value.split(",").map(value => value.trim()).filter(Boolean)).size) : Number($("scanMax").value);
    const result = await api(`/v1/monitor/readiness?minimum_days=7&minimum_markets=${encodeURIComponent(markets)}`);
    $("readinessStatus").textContent = `${result.status.toUpperCase()} · ${number(result.actuals.healthy_recorded_days, 2)} healthy recorded days · ${number(result.actuals.minute_coverage_percent, 1)}% minute coverage. This evaluates the recorded workload; profitability remains a separate research question.`;
    $("readinessChecks").innerHTML = Object.entries(result.checks).map(([name, passed]) => `<div class="journal-item"><strong>${passed ? "Observed" : "Unproven / failed"}</strong> · ${escapeHtml(name.replaceAll("_", " "))}</div>`).join("");
  } catch (error) { showError("operationsError", error); }
  finally { $("assessReadinessButton").disabled = false; }
}

async function evaluatePaper() {
  clearError("paperError");
  try {
    const account = encodeURIComponent($("paperAccount").value.trim() || "default");
    const [result, controls] = await Promise.all([api(`/v1/paper/evaluation?account_id=${account}`), api(`/v1/paper/controls?account_id=${account}`)]);
    $("paperEvidence").textContent = `${number(result.closed_outcomes, 0)} closed outcomes · ${result.dependence.status.replaceAll("_", " ")} · ${result.mixed_policy_results ? "Mixed policies: evaluate separately." : "One observed policy."} Admissions ${controls.controls.paused ? "paused: " + controls.controls.reason : "not paused by loss controls"}. Funding remains incomplete.`;
    $("paperGroups").innerHTML = Object.entries(result.by_symbol).map(([symbol, row]) => `<div class="journal-item"><strong>${escapeHtml(symbol)} · ${number(row.trades, 0)} outcomes</strong><div class="journal-meta">${number(row.net_pnl, 2)} USDT before funding · ${number(row.expectancy_r, 3)}R average</div></div>`).join("");
  } catch (error) { showError("paperError", error); }
}

async function paperAction(kind) {
  clearError("paperError");
  try {
    const account_id = $("paperAccount").value.trim() || "default";
    const payload = kind === "resume" ? { account_id, reason: $("paperResumeReason").value.trim() } : { ...await selectedJSON("paperReconcileFile"), account_id };
    const result = await api(`/v1/paper/${kind}`, { method: "POST", body: JSON.stringify(payload) });
    if (kind === "reconcile") downloadJSON(result, "paper-reconciliation.json");
    await refreshPaper(); await evaluatePaper();
  } catch (error) { showError("paperError", error); }
}

async function refreshCampaigns() {
  try {
    const response = await api("/v1/research/campaigns");
    $("campaignJournal").innerHTML = response.items.map((row) => `<div class="journal-item"><strong>${escapeHtml(row.name)} · ${escapeHtml(row.status)}</strong><div class="journal-meta">${row.mode === "timeframe_profile_comparison" ? "Exploratory profile comparison · " : ""}Frozen ${timestamp(row.created_at)} · ${escapeHtml(row.manifest_sha256.slice(0, 12))}</div><button type="button" data-campaign-run="${escapeHtml(row.campaign_id)}" ${row.status === "running" ? "disabled" : ""}>${row.status === "completed" ? "View and export result" : "Run frozen evaluation"}</button></div>`).join("") || '<p class="muted">No frozen campaigns.</p>';
  } catch (error) { showError("journalError", error); }
}
async function freezeCampaign() {
  clearError("journalError");
  $("freezeCampaignButton").disabled = true;
  try {
    const result = await api("/v1/research/campaigns/freeze", { method: "POST", body: JSON.stringify(await selectedJSON("campaignSpecFile")) });
    $("campaignResult").textContent = `Campaign frozen: ${result.campaign_id}. Run its fixed evaluation when ready.`;
    await refreshCampaigns();
  } catch (error) { showError("journalError", error); }
  finally { $("freezeCampaignButton").disabled = false; }
}
function signedNumber(value, digits = 2, suffix = "") {
  return value == null ? "—" : `${Number(value) > 0 ? "+" : ""}${number(value, digits)}${suffix}`;
}
function renderCampaignComparison(result) {
  const container = $("campaignComparison");
  container.classList.toggle("hidden", result.mode !== "timeframe_profile_comparison");
  container.innerHTML = "";
  if (result.mode !== "timeframe_profile_comparison") return;
  const profiles = new Map((result.profiles || []).map((profile) => [profile.id, profile]));
  const test = result.calendar?.test || {};
  const rows = (result.comparisons || []).map((row) => {
    const metrics = row.heldout || {}, delta = row.baseline_delta || {}, costs = row.costs || {};
    const profile = profiles.get(row.profile_id);
    const profitFactor = metrics.profit_factor == null && metrics.profit_factor_status === "unbounded_no_losses" ? "∞ (no losing trades)" : number(metrics.profit_factor, 3);
    const costText = `${number(costs.fee_bps, 2)} bps fee; ${number(costs.slippage_bps, 2)} bps slippage per fill. Funding: ${costs.funding_accounted ? "included" : "not included"}. Contract rules: ${costs.contract_rules_accounted ? "included" : "not included"}.`;
    return `<tr><td><strong>${escapeHtml(profile?.label || row.profile_id)}</strong>${row.is_baseline ? '<span class="baseline-label">Baseline</span>' : ""}<div class="journal-meta">${escapeHtml(row.symbol)}</div><div class="journal-meta">Holding limit: ${number(row.holding_limit_hours, 1)}h</div></td>
      <td>${number(metrics.trades, 0)}</td><td>${number(metrics.net_pnl, 2)}</td><td>${percent(metrics.total_return_percent, 2)}</td><td>${escapeHtml(profitFactor)}</td><td>${number(metrics.average_r_multiple, 3)}R</td><td>${percent(metrics.max_drawdown_percent, 2)}</td>
      <td>${row.is_baseline ? "Baseline" : `${signedNumber(delta.net_pnl)} USDT<br>${signedNumber(delta.average_r_multiple, 3, "R")}<br><span class="journal-meta">Drawdown ${signedNumber(delta.max_drawdown_percent, 2, " pp")}</span>`}</td>
      <td>${escapeHtml(row.gate?.status || "Not available")}<details><summary>Costs and gate limits</summary><p>${escapeHtml(costText)}</p><p>Recorded fees: ${number(metrics.fees_paid, 2)} USDT · funding P&amp;L: ${costs.funding_accounted ? number(metrics.funding_pnl, 2) : "Not modeled"}</p>${(row.gate?.limitations || []).map((line) => `<p>${escapeHtml(line)}</p>`).join("")}</details></td></tr>`;
  }).join("");
  container.innerHTML = `<section class="comparison-report"><h3>Profile comparison on the frozen test interval</h3>
    <p class="muted">${escapeHtml(timestamp(test.start))} to ${escapeHtml(timestamp(test.end))} · Baseline: ${escapeHtml(profiles.get(result.baseline_profile)?.label || result.baseline_profile)}</p>
    <div class="message warning">Exploratory comparison across multiple profiles. No winning profile is selected and this comparison does not establish live readiness. A profile chosen after inspecting these results needs new, untouched evaluation data.</div>
    <div class="table-wrap"><table><thead><tr><th>Profile / market</th><th>Trades</th><th>Net P&amp;L (USDT)</th><th>Return</th><th>Profit factor</th><th>Average R</th><th>Max drawdown</th><th>Difference from baseline</th><th>Research gate</th></tr></thead><tbody>${rows || '<tr><td colspan="9">No comparison metrics were recorded.</td></tr>'}</tbody></table></div>
    <p class="muted">Differences compare the same market with the recorded baseline. Drawdown differences use percentage points; a positive difference means a larger drawdown. Independent market studies are not a shared portfolio.</p>
    ${(result.limitations || []).map((line) => `<p class="muted">${escapeHtml(line)}</p>`).join("")}</section>`;
}
async function runCampaign(event) {
  const button = event.target.closest("[data-campaign-run]");
  if (!button) return;
  button.disabled = true; clearError("journalError");
  $("campaignComparison").classList.add("hidden");
  $("campaignResult").textContent = "Verifying frozen inputs and evaluating historical windows. This may take several minutes…";
  try {
    const result = await api(`/v1/research/campaigns/${encodeURIComponent(button.dataset.campaignRun)}/run`, { method: "POST" });
    renderCampaignComparison(result);
    downloadJSON(result, `campaign-${result.campaign_id}.json`);
    $("campaignResult").textContent = "Recorded campaign result exported. Inspect each market's evidence and limitations; this result does not establish live readiness.";
    await refreshCampaigns();
  } catch (error) { showError("journalError", error); $("campaignResult").textContent = "Evaluation did not complete."; }
  finally { button.disabled = false; }
}
async function reconcileFunding() {
  clearError("operationsError");
  try {
    const result = await api("/v1/research/funding/reconcile", { method: "POST", body: JSON.stringify(await selectedJSON("fundingReconcileFile")) });
    $("fundingResult").textContent = result.complete ? "Supplied funding evidence is internally complete. Review its sources and fixed-contract assumptions." : `Incomplete evidence: ${(result.diagnostics || []).map((row) => row.message || row.code || String(row)).join("; ")}`;
    downloadJSON(result.complete ? result.futures_inputs : result, result.complete ? "futures-inputs.json" : "funding-evidence-review.json");
  } catch (error) { showError("operationsError", error); }
}

async function refreshPaper() {
  clearError("paperError");
  const query = `account_id=${encodeURIComponent($("paperAccount").value.trim() || "default")}`;
  try {
    const [summary, positions, events] = await Promise.all([api(`/v1/paper/status?${query}`), api(`/v1/paper/positions?${query}`), api(`/v1/paper/events?${query}`)]);
    $("paperStatus").textContent = summary.status === "not_started" ? "This paper account has not started. Enable paper tracking for a scan or run the monitor with --paper." : `Account ${summary.account_id} · assumed starting equity ${number(summary.assumed_equity, 2)} USDT · ${number(summary.overdue_observations, 0)} overdue observations. Funding coverage remains incomplete.`;
    $("paperMetrics").innerHTML = [["Open positions", summary.open_positions || 0], ["Unresolved", summary.unresolved_positions || 0], ["Closed outcomes", summary.closed_positions || 0], ["P&L before funding", number(summary.closed_pnl_before_funding, 2)]].map(([label, value]) => `<article class="metric-card"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");
    $("paperRows").innerHTML = positions.items.map((item) => `<tr><td>${escapeHtml(item.symbol)}</td><td>${escapeHtml(item.side)}</td><td>${escapeHtml(item.status)}${item.awaiting_exit_context ? " · awaiting closed context" : ""}</td><td>${price(item.entry_price)}</td><td>${price(item.exit_price)}</td><td>${number(item.remaining_contracts ?? (item.status === "closed" ? 0 : item.contracts), 8)} / ${number(item.original_contracts ?? item.contracts, 8)}</td><td>${number(item.pnl_before_funding, 2)}</td><td>${escapeHtml(item.exit_reason || item.unresolved_reason || "—")}${item.exit_fills?.length ? `<div class="muted">${number(item.exit_fills.length, 0)} recorded exit fills</div>` : ""}</td></tr>`).join("") || '<tr><td colspan="8">No paper positions.</td></tr>';
    $("paperEvents").innerHTML = events.items.map((item) => `<tr><td>${new Date(item.observed_at).toLocaleString()}</td><td>${escapeHtml(item.symbol)}</td><td>${escapeHtml(item.decision)}</td><td>${escapeHtml(item.reason)}</td></tr>`).join("") || '<tr><td colspan="4">No admission events.</td></tr>';
  } catch (error) { showError("paperError", error); }
}

async function replayAction(event) {
  const button = event.target.closest("[data-replay], [data-export-replay]");
  if (!button) return;
  const id = button.dataset.replay || button.dataset.exportReplay;
  button.disabled = true;
  let output = button.parentElement.querySelector(".replay-result");
  if (!output) { output = document.createElement("p"); output.className = "replay-result muted"; button.parentElement.appendChild(output); }
  try {
    if (button.dataset.exportReplay) {
      const snapshot = await api(`/v1/scanner/replays/${encodeURIComponent(id)}`);
      const url = URL.createObjectURL(new Blob([JSON.stringify(snapshot, null, 2)], { type: "application/json" }));
      const link = document.createElement("a"); link.href = url; link.download = `signal-replay-${id.slice(0, 12)}.json`; link.click(); URL.revokeObjectURL(url);
      output.textContent = "Complete input snapshot exported.";
    } else {
      const result = await api(`/v1/scanner/replays/${encodeURIComponent(id)}/verify`, { method: "POST" });
      output.textContent = result.passed ? "Replay matched: decision and quote qualification." : `Replay differs: ${result.differences.join("; ")}`;
    }
  } catch (error) { output.textContent = error.message; }
  finally { button.disabled = false; }
}

function sizeCanvas(canvas) {
  const rect = canvas.getBoundingClientRect();
  // Hidden panels have no drawable area. Keep the bitmap until the panel opens.
  if (rect.width <= 0 || rect.height <= 0) return null;
  const ratio = window.devicePixelRatio || 1;
  // CSS controls layout; width/height attributes control only the backing bitmap.
  // Never use a previously scaled attribute as the next logical chart height.
  canvas.width = Math.max(1, Math.round(rect.width * ratio));
  canvas.height = Math.max(1, Math.round(rect.height * ratio));
  const context = canvas.getContext("2d");
  if (!context) return null;
  context.setTransform(canvas.width / rect.width, 0, 0, canvas.height / rect.height, 0, 0);
  return { ctx: context, width: rect.width, height: rect.height };
}
function drawCandles(canvas, candles, plan) {
  const viewport = sizeCanvas(canvas);
  if (!viewport) return;
  const { ctx, width, height } = viewport;
  ctx.clearRect(0, 0, width, height); ctx.fillStyle = "#071323"; ctx.fillRect(0, 0, width, height);
  if (!candles.length) return;
  const pad = { left: 12, right: 72, top: 16, bottom: 28 };
  const values = candles.flatMap((c) => [c.low, c.high, c.ema_fast, c.ema_mid, c.ema_slow].filter((v) => v != null).map(Number));
  if (plan) values.push(plan.entry_low, plan.entry_high, plan.stop_loss, plan.take_profit_1, plan.take_profit_2, plan.take_profit_3);
  let min = Math.min(...values), max = Math.max(...values); const margin = (max - min || max * .01 || 1) * .07; min -= margin; max += margin;
  const x = (i) => pad.left + i * ((width - pad.left - pad.right) / Math.max(1, candles.length - 1));
  const y = (v) => pad.top + (max - v) / (max - min) * (height - pad.top - pad.bottom);
  ctx.strokeStyle = "rgba(255,255,255,.07)"; ctx.fillStyle = "#8395af"; ctx.font = "11px system-ui";
  for (let i = 0; i <= 5; i++) { const v = min + (max - min) * i / 5; const yy = y(v); ctx.beginPath(); ctx.moveTo(pad.left, yy); ctx.lineTo(width - pad.right, yy); ctx.stroke(); ctx.fillText(price(v), width - pad.right + 7, yy + 4); }
  const step = (width - pad.left - pad.right) / candles.length; const body = Math.max(1, Math.min(8, step * .62));
  candles.forEach((c, i) => { const xx = x(i), up = c.close >= c.open; ctx.strokeStyle = up ? "#35d39a" : "#ff6f7d"; ctx.fillStyle = ctx.strokeStyle; ctx.beginPath(); ctx.moveTo(xx, y(c.high)); ctx.lineTo(xx, y(c.low)); ctx.stroke(); const top = y(Math.max(c.open, c.close)), bottom = y(Math.min(c.open, c.close)); ctx.fillRect(xx - body / 2, top, body, Math.max(1, bottom - top)); });
  drawSeries(ctx, candles, "ema_fast", x, y, "#78b7ff"); drawSeries(ctx, candles, "ema_mid", x, y, "#f6bd60"); drawSeries(ctx, candles, "ema_slow", x, y, "#b591ff");
  if (plan) { drawLevel(ctx, y(plan.entry_low), width, pad, "#4ea1ff", "ENTRY"); drawLevel(ctx, y(plan.stop_loss), width, pad, "#ff6f7d", "STOP"); drawLevel(ctx, y(plan.take_profit_1), width, pad, "#35d39a", "TP1"); drawLevel(ctx, y(plan.take_profit_2), width, pad, "#35d39a", "TP2"); }
}
function drawSeries(ctx, candles, key, x, y, color) { ctx.strokeStyle = color; ctx.lineWidth = 1.35; ctx.beginPath(); let started = false; candles.forEach((c, i) => { if (c[key] == null) return; if (!started) { ctx.moveTo(x(i), y(c[key])); started = true; } else ctx.lineTo(x(i), y(c[key])); }); ctx.stroke(); }
function drawLevel(ctx, yy, width, pad, color, label) { ctx.strokeStyle = color; ctx.setLineDash([5, 4]); ctx.beginPath(); ctx.moveTo(pad.left, yy); ctx.lineTo(width - pad.right, yy); ctx.stroke(); ctx.setLineDash([]); ctx.fillStyle = color; ctx.fillText(label, pad.left + 4, yy - 4); }
function drawLineChart(canvas, points) {
  const viewport = sizeCanvas(canvas);
  if (!viewport) return;
  const { ctx, width, height } = viewport; ctx.clearRect(0, 0, width, height); ctx.fillStyle = "#071323"; ctx.fillRect(0, 0, width, height);
  if (!points.length) return; const values = points.map((p) => Number(p[1])); let min = Math.min(...values), max = Math.max(...values); const margin = (max - min || 1) * .08; min -= margin; max += margin;
  const pad = { left: 12, right: 72, top: 16, bottom: 26 }; const x = (i) => pad.left + i * ((width - pad.left - pad.right) / Math.max(1, points.length - 1)); const y = (v) => pad.top + (max - v) / (max - min) * (height - pad.top - pad.bottom);
  ctx.strokeStyle = "rgba(255,255,255,.07)"; ctx.fillStyle = "#8395af"; ctx.font = "11px system-ui"; for (let i = 0; i <= 4; i++) { const v = min + (max - min) * i / 4; const yy = y(v); ctx.beginPath(); ctx.moveTo(pad.left, yy); ctx.lineTo(width - pad.right, yy); ctx.stroke(); ctx.fillText(number(v, 0), width - pad.right + 7, yy + 4); }
  const gradient = ctx.createLinearGradient(0, pad.top, 0, height - pad.bottom); gradient.addColorStop(0, "rgba(78,161,255,.32)"); gradient.addColorStop(1, "rgba(78,161,255,0)"); ctx.beginPath(); ctx.moveTo(x(0), height - pad.bottom); points.forEach((p, i) => ctx.lineTo(x(i), y(Number(p[1])))); ctx.lineTo(x(points.length - 1), height - pad.bottom); ctx.closePath(); ctx.fillStyle = gradient; ctx.fill(); ctx.beginPath(); points.forEach((p, i) => i ? ctx.lineTo(x(i), y(Number(p[1]))) : ctx.moveTo(x(i), y(Number(p[1])))); ctx.strokeStyle = "#4ea1ff"; ctx.lineWidth = 2; ctx.stroke();
}

function scheduleChartRedraw() {
  if (state.chartFrame !== null) return;
  state.chartFrame = window.requestAnimationFrame(() => {
    state.chartFrame = null;
    if (state.lastSnapshot) drawCandles($("priceChart"), state.lastSnapshot.candles || [], state.lastSnapshot.signal.entry_plan);
    if (state.lastEquityCurve !== null) drawLineChart($("equityChart"), state.lastEquityCurve);
  });
}
function observeCharts() {
  const observer = new ResizeObserver(scheduleChartRedraw);
  observer.observe($("priceChart"));
  observer.observe($("equityChart"));
  window.addEventListener("resize", scheduleChartRedraw);
  // Moving between monitors can change pixel density without changing CSS size.
  function watchPixelRatio() {
    window.matchMedia(`(resolution: ${window.devicePixelRatio || 1}dppx)`)
      .addEventListener("change", () => { watchPixelRatio(); scheduleChartRedraw(); }, { once: true });
  }
  watchPixelRatio();
}

function setupTabs() {
  document.querySelectorAll(".tab").forEach((button) => button.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((item) => item.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((item) => item.classList.remove("active"));
    button.classList.add("active"); $(`tab-${button.dataset.tab}`).classList.add("active");
    scheduleChartRedraw();
    if (button.dataset.tab === "journal") refreshJournal();
    if (button.dataset.tab === "paper") refreshPaper();
    if (button.dataset.tab === "operations") refreshOperations();
  }));
}
function setDates() {
  const end = new Date(); const start = new Date(); start.setUTCFullYear(end.getUTCFullYear() - 2);
  $("btEnd").value = end.toISOString().slice(0, 10); $("btStart").value = start.toISOString().slice(0, 10);
}
function bootstrap() {
  setupTabs(); observeCharts(); setDates(); checkHealth();
  $("apiKey").value = localStorage.getItem("signalApiKey") || "";
  $("apiKey").addEventListener("change", () => { localStorage.setItem("signalApiKey", $("apiKey").value); refreshProfileCatalog(); });
  setupProfiles();
  $("analyzeButton").addEventListener("click", analyzeMarket); $("scanButton").addEventListener("click", runScan);
  $("backtestButton").addEventListener("click", () => runBacktest(false)); $("validateButton").addEventListener("click", () => runBacktest(true));
  $("refreshJournalButton").addEventListener("click", refreshJournal);
  $("refreshPaperButton").addEventListener("click", refreshPaper);
  $("refreshOperationsButton").addEventListener("click", refreshOperations);
  $("startMonitorButton").addEventListener("click", () => operationAction("start"));
  $("stopMonitorButton").addEventListener("click", () => operationAction("stop"));
  $("maintainStorageButton").addEventListener("click", () => operationAction("maintain"));
  $("backupStorageButton").addEventListener("click", () => operationAction("backup"));
  $("assessReadinessButton").addEventListener("click", assessReadiness);
  $("evaluatePaperButton").addEventListener("click", evaluatePaper);
  $("paperResumeButton").addEventListener("click", () => paperAction("resume"));
  $("paperReconcileButton").addEventListener("click", () => paperAction("reconcile"));
  $("freezeCampaignButton").addEventListener("click", freezeCampaign);
  $("fundingReconcileButton").addEventListener("click", reconcileFunding);
  document.addEventListener("click", replayAction);
  document.addEventListener("click", runCampaign);
  setInterval(() => { if ($("tab-operations").classList.contains("active")) refreshOperations(); }, 5000);
  $("scanMode").addEventListener("change", () => { $("scanSymbols").disabled = $("scanMode").value === "auto"; });
}
document.addEventListener("DOMContentLoaded", bootstrap);
