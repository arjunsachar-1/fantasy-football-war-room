/**
 * Main client controller for the Fantasy Football War Room UI.
 *
 * Manages state, view routing, SSE-streamed AI Copilot chat, HITL approvals,
 * AgentOps (OpenTelemetry waterfall + JSON intent/outcome logs), GM DNA memory,
 * Player Profile drawer, Waiver Claim modal (with live policy preview),
 * Start/Sit Compare modal, and the ⌘K Command Palette.
 */

import { franchiseCrestSvg, getFranchise, playerAvatar, weatherIcon } from "./avatars.js";
import { weeklyScoringChartSvg } from "./charts.js";
import {
  apiGet,
  apiPost,
  dvpBadge,
  esc,
  fmtNum,
  fmtOrdinal,
  fmtSigned,
  fmtTime,
  renderMarkdown,
  statusBadge,
  trapBadges,
  trendHtml,
} from "./utils.js";
import {
  renderHitlCard,
  renderIntel,
  renderOverview,
  renderRankings,
  renderRoster,
  renderTrades,
  renderWaivers,
} from "./views.js";

const VIEW_META = {
  overview: ["War Room Overview", "Weekly GM briefing, H2H matchup, alerts & HITL inbox"],
  roster: ["Roster & Lineup", "Lineup optimizer, starter/bench swaps & Weeks 9–17 SOS heatmap"],
  waivers: ["Waiver Wire & FAAB Lab", "Trap-flagged free agents, FAAB pacer & policy-checked claims"],
  trades: ["Trade Center & Finder", "Live valuation, 2-for-1 consolidation math & rival trade finder"],
  rankings: ["Rankings & League", "Visual tiers, 30-day movers, Start/Sit compare & power rankings"],
  intel: ["News, Injury & Weather", "Week 9 slate, stadium weather, beat-writer wire & IR tracker"],
};

const state = {
  data: null,
  allPlayers: [],
  playerIndex: {},
  telemetry: null,
  chat: {
    messages: [],
    streaming: false,
  },
  ui: {
    view: "overview",
    copilotOpen: window.innerWidth >= 1480,
    copilotTab: "chat",
    rosterTeamId: null,
    swapPlayerId: null,
    optMode: "projected",
    optPreview: null,
    compareIds: [],
    waiverFilter: { search: "", pos: "ALL", hideTraps: false, watchOnly: false, sort: "proj" },
    rankFilter: { tab: "players", search: "", pos: "ALL", scope: "all", sort: "value", format: "1qb_ppr" },
    newsFilter: { scope: "all", tag: "ALL" },
    logFilter: "ALL",
    traceFilter: null,
    trade: {
      partnerId: "team_02",
      format: "1qb_ppr",
      posFilter: "ALL",
      giveIds: [],
      receiveIds: [],
      ackLopsided: false,
      evalResult: null,
      loading: false,
      suggestions: [],
    },
  },
};

const $ = (sel) => document.querySelector(sel);

function toast(message, kind = "ok") {
  const stack = $("#toast-stack");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.2s";
    setTimeout(() => el.remove(), 220);
  }, 3400);
}

function rebuildPlayerIndex() {
  const idx = {};
  const all = [];
  for (const t of state.data.teams || []) {
    for (const p of t.players || []) {
      idx[p.player_id] = p;
      all.push(p);
    }
  }
  for (const p of state.data.waiver_pool || []) {
    idx[p.player_id] = p;
    all.push(p);
  }
  state.playerIndex = idx;
  state.allPlayers = all;
}

async function refreshBootstrap({ silent = false } = {}) {
  try {
    state.data = await apiGet("/api/bootstrap");
    rebuildPlayerIndex();
    if (!state.ui.rosterTeamId) state.ui.rosterTeamId = state.data.meta.user_team_id;
    renderChrome();
    renderMainView();
    renderCopilotSidePanels();
  } catch (err) {
    if (!silent) {
      $("#main-view").innerHTML = `<div class="empty-state"><strong class="text-danger">Failed to load War Room data:</strong> ${esc(err.message)}</div>`;
    }
    toast(`Load error: ${err.message}`, "err");
  }
}

/* ==========================================================================
   Chrome & View Rendering
   ========================================================================== */

function renderChrome() {
  const { data, ui } = state;
  if (!data) return;
  const meta = data.meta;
  const userTeam = data.teams.find((t) => t.team_id === meta.user_team_id) || data.teams[0];
  const pendingCount = data.hitl_actions.filter((a) => a.status === "pending").length;
  const critCount = data.user_alerts.filter((a) => a.severity === "CRITICAL").length;
  const severeWx = data.weather_reports.filter((w) => w.risk_level === "SEVERE" || w.risk_level === "HIGH").length;

  $("#app-shell").classList.toggle("copilot-open", ui.copilotOpen);
  $("#brand-sub").textContent = `Week ${meta.current_week} · ${meta.roster_settings.scoring} · ${data.teams.length}-Team`;

  const [title, sub] = VIEW_META[ui.view] || VIEW_META.overview;
  $("#view-title").textContent = title;
  $("#view-subtitle").textContent = `${userTeam.team_name} · ${sub}`;

  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === ui.view);
  });

  const setBadge = (id, val) => {
    const el = $(id);
    if (!el) return;
    if (val > 0) {
      el.textContent = String(val);
      el.classList.remove("hidden");
    } else {
      el.classList.add("hidden");
    }
  };
  setBadge("#nav-badge-overview", pendingCount);
  setBadge("#nav-badge-roster", critCount);
  setBadge("#nav-badge-waivers", data.waiver_pool.length);
  setBadge("#nav-badge-intel", severeWx);

  $("#mode-label").textContent = meta.is_synthetic ? "MOCK · SYNTHETIC" : `${meta.data_mode.toUpperCase()} · READ-ONLY`;
  const srcLabel =
    meta.api_key_source === "secret_manager"
      ? "Secret Manager ✓"
      : meta.has_llm_credentials
        ? `Env (${meta.api_key_source})`
        : "Offline (no LLM key)";
  $("#cred-status").textContent = `Auth: ${srcLabel}`;
  $("#copilot-models-sub").textContent = `${meta.models.scout_agent} · ${meta.models.trade_agent}`;

  $("#topbar-kpis").innerHTML = `
    <div class="tkpi"><span class="tkpi-l">Rec</span><span class="tkpi-v">${esc(userTeam.record)} (${fmtOrdinal(userTeam.standing_rank)})</span></div>
    <div class="tkpi"><span class="tkpi-l">Proj</span><span class="tkpi-v text-ok">${fmtNum(userTeam.projected_starters_total, 1)}</span></div>
    <div class="tkpi"><span class="tkpi-l">FAAB</span><span class="tkpi-v">$${fmtNum(userTeam.faab_remaining)}</span></div>
  `;

  const appBtn = $("#approvals-btn");
  appBtn.classList.toggle("has-pending", pendingCount > 0);
  $("#hitl-badge").textContent = String(pendingCount);
  const cCount = $("#ctab-hitl-count");
  cCount.textContent = String(pendingCount);
  cCount.classList.toggle("hot", pendingCount > 0);

  // Compare tray
  const tray = $("#compare-tray");
  if (ui.compareIds.length > 0) {
    tray.classList.remove("hidden");
    $("#compare-count").textContent = String(ui.compareIds.length);
    $("#compare-chips").innerHTML = ui.compareIds
      .map((id) => state.playerIndex[id])
      .filter(Boolean)
      .map(
        (p) => `<div class="compare-chip"><span class="truncate">${esc(p.name)} <span class="dim">(${esc(p.position)})</span></span><button type="button" data-compare="${esc(p.player_id)}" aria-label="Remove">×</button></div>`
      )
      .join("");
    $("#compare-open-btn").disabled = ui.compareIds.length < 2;
  } else {
    tray.classList.add("hidden");
  }
}

function renderMainView() {
  if (!state.data) return;
  const root = $("#main-view");
  const v = state.ui.view;
  if (v === "overview") root.innerHTML = renderOverview(state);
  else if (v === "roster") root.innerHTML = renderRoster(state);
  else if (v === "waivers") root.innerHTML = renderWaivers(state);
  else if (v === "trades") root.innerHTML = renderTrades(state);
  else if (v === "rankings") root.innerHTML = renderRankings(state);
  else if (v === "intel") root.innerHTML = renderIntel(state);
}

function navigate(view) {
  if (!VIEW_META[view]) return;
  state.ui.view = view;
  $("#app-shell").classList.remove("menu-open");
  renderChrome();
  renderMainView();
  $("#main-view").scrollTop = 0;
  if (view === "trades" && state.ui.trade.suggestions.length === 0) {
    loadTradeSuggestions();
  }
}

/* ==========================================================================
   Copilot Drawer (Chat SSE, HITL, AgentOps, GM DNA)
   ========================================================================== */

function openCopilot(tab = null) {
  state.ui.copilotOpen = true;
  if (tab) state.ui.copilotTab = tab;
  $("#app-shell").classList.add("copilot-open");
  document.querySelectorAll(".ctab").forEach((b) => b.classList.toggle("active", b.dataset.ctab === state.ui.copilotTab));
  document.querySelectorAll(".cpanel").forEach((p) => p.classList.toggle("active", p.id === `cpanel-${state.ui.copilotTab}`));
  if (state.ui.copilotTab === "agentops") loadTelemetry();
  renderCopilotSidePanels();
}

function closeCopilot() {
  state.ui.copilotOpen = false;
  $("#app-shell").classList.remove("copilot-open");
}

function renderChatMessages() {
  const box = $("#chat-messages");
  if (!state.chat.messages.length) {
    const m = state.data?.meta?.models || {};
    box.innerHTML = `<div class="msg assistant">
      <div class="msg-bubble md">
        <h3>Welcome to the War Room</h3>
        <p>I coordinate three ADK specialists over your synthetic Week 9 league:</p>
        <ul>
          <li><strong>scout_agent</strong> (<code>${esc(m.scout_agent || "fast")}</code>) — rosters, waivers, injuries, byes, weather, DvP &amp; news.</li>
          <li><strong>trade_agent</strong> (<code>${esc(m.trade_agent || "reasoning")}</code>) — trade valuation, 2-for-1 math &amp; counter-offers.</li>
          <li><strong>roster_agent</strong> (<code>${esc(m.roster_agent || "fast")}</code>) — policy checks &amp; mandatory HITL approval gate.</li>
        </ul>
        <p class="muted">Click any quick prompt below, or click <strong>Ask Scout</strong> / <strong>Fix with Scout</strong> anywhere in the dashboard.</p>
      </div>
    </div>`;
    return;
  }

  const pendingById = Object.fromEntries(
    (state.data?.hitl_actions || []).filter((a) => a.status === "pending").map((a) => [a.action_id, a])
  );

  box.innerHTML = state.chat.messages
    .map((msg) => {
      if (msg.role === "user") {
        return `<div class="msg user">
          <div class="msg-bubble">${esc(msg.text)}</div>
          ${msg.piiRedacted ? `<div class="msg-meta"><span class="badge st-ACTIVE">🔒 PII detected &amp; scrubbed in logs/memory</span></div>` : ""}
        </div>`;
      }
      const stepsHtml =
        msg.steps && msg.steps.length
          ? `<div class="step-pills">${msg.steps
              .map(
                (s, idx) => `<div class="step-pill ${msg.loading && idx === msg.steps.length - 1 ? "live" : ""}">
                ${msg.loading && idx === msg.steps.length - 1 ? `<span class="spinner xs"></span>` : `<span>✓</span>`}
                <span class="truncate">${esc(s)}</span>
              </div>`
              )
              .join("")}</div>`
          : "";
      const inlineHitl = (msg.pendingIds || [])
        .map((id) => pendingById[id])
        .filter(Boolean)
        .map((a) => renderHitlCard(a, { compact: true }))
        .join("");
      const metaHtml = !msg.loading
        ? `<div class="msg-meta">
            ${msg.author ? `<span class="agent-badge ${esc(msg.author)}">${esc(msg.author)}</span>` : ""}
            ${msg.model ? `<span class="mono">${esc(msg.model)}</span>` : ""}
            ${msg.durationMs ? `<span class="mono">${fmtNum(msg.durationMs / 1000, 1)}s</span>` : ""}
            ${msg.traceId ? `<button class="link-btn mono" style="font-size:10px" type="button" data-inspect-trace="${esc(msg.traceId)}">trace:${esc(msg.traceId.slice(0, 8))}</button>` : ""}
          </div>`
        : "";
      return `<div class="msg assistant">
        ${stepsHtml}
        ${msg.text ? `<div class="msg-bubble md">${renderMarkdown(msg.text)}</div>` : ""}
        ${msg.error ? `<div class="policy-box block">${esc(msg.error)}</div>` : ""}
        ${inlineHitl}
        ${metaHtml}
      </div>`;
    })
    .join("");
  box.scrollTop = box.scrollHeight;
}

async function sendChat(promptText) {
  const text = (promptText || "").trim();
  if (!text || state.chat.streaming) return;
  openCopilot("chat");

  const userMsg = { role: "user", text, piiRedacted: false };
  const botMsg = { role: "assistant", text: "", steps: ["Connecting to War Room…"], loading: true, pendingIds: [] };
  state.chat.messages.push(userMsg, botMsg);
  state.chat.streaming = true;
  $("#chat-send-btn").disabled = true;
  renderChatMessages();

  try {
    const res = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify({ message: text }),
    });
    if (!res.ok || !res.body) {
      throw new Error(`Chat request failed (${res.status})`);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    const handleFrame = (frame) => {
      let evName = "message";
      const dataLines = [];
      for (const ln of frame.split(/\r?\n/)) {
        if (ln.startsWith("event:")) evName = ln.slice(6).trim();
        else if (ln.startsWith("data:")) dataLines.push(ln.slice(5).trim());
      }
      if (!dataLines.length) return;
      let payload;
      try {
        payload = JSON.parse(dataLines.join("\n"));
      } catch {
        return;
      }
      if (evName === "status") {
        if (payload.pii_redacted_input) userMsg.piiRedacted = true;
        if (payload.label && botMsg.steps[botMsg.steps.length - 1] !== payload.label) {
          if (botMsg.steps.length === 1 && botMsg.steps[0] === "Connecting to War Room…") {
            botMsg.steps = [payload.label];
          } else {
            botMsg.steps.push(payload.label);
          }
        }
        renderChatMessages();
      } else if (evName === "done") {
        botMsg.loading = false;
        botMsg.text = payload.reply || "";
        botMsg.author = payload.final_author;
        botMsg.model = payload.model_used;
        botMsg.durationMs = payload.duration_ms;
        botMsg.traceId = payload.trace_id;
        botMsg.pendingIds = (payload.pending_actions || []).map((a) => a.action_id);
        if (payload.pii_redacted_input) userMsg.piiRedacted = true;
        renderChatMessages();
      } else if (evName === "error") {
        botMsg.loading = false;
        botMsg.error = payload.error || "Unknown error";
        botMsg.traceId = payload.trace_id;
        renderChatMessages();
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";
      for (const part of parts) {
        if (part.trim()) handleFrame(part);
      }
    }
    if (buffer.trim()) handleFrame(buffer);
    botMsg.loading = false;
  } catch (err) {
    botMsg.loading = false;
    botMsg.error = err.message;
  } finally {
    state.chat.streaming = false;
    $("#chat-send-btn").disabled = false;
    await refreshBootstrap({ silent: true });
    renderChatMessages();
  }
}

async function loadTelemetry() {
  try {
    const params = new URLSearchParams({ limit_traces: "15", limit_logs: "80" });
    if (state.ui.traceFilter) params.set("trace_id", state.ui.traceFilter);
    if (state.ui.logFilter && state.ui.logFilter !== "ALL") params.set("event_type", state.ui.logFilter);
    state.telemetry = await apiGet(`/api/telemetry?${params.toString()}`);
    renderAgentOpsPanel();
  } catch (err) {
    $("#copilot-agentops-body").innerHTML = `<div class="policy-box block">${esc(err.message)}</div>`;
  }
}

function renderAgentOpsPanel() {
  const el = $("#copilot-agentops-body");
  const tel = state.telemetry;
  if (!tel) {
    el.innerHTML = `<div class="loading-state" style="padding:30px"><div class="spinner"></div></div>`;
    return;
  }
  const traces = tel.traces || [];
  const logs = tel.logs || [];
  const mem = tel.memory || {};

  el.innerHTML = `
    <div class="row" style="justify-content:space-between">
      <strong style="font-size:12px">OpenTelemetry &amp; JSON Logs</strong>
      <div class="row" style="gap:5px">
        ${state.ui.traceFilter ? `<button class="btn btn-ghost btn-xs" type="button" id="clear-trace-filter">Clear trace</button>` : ""}
        <button class="btn btn-ghost btn-xs" type="button" id="refresh-telemetry-btn">↻ Refresh</button>
      </div>
    </div>
    <div class="stat-grid-4" style="grid-template-columns:repeat(3,1fr)">
      <div class="stat-box"><div class="stat-box-l">Traces</div><div class="stat-box-v" style="font-size:14px">${traces.length}</div></div>
      <div class="stat-box"><div class="stat-box-l">JSON Logs</div><div class="stat-box-v" style="font-size:14px">${logs.length}</div></div>
      <div class="stat-box"><div class="stat-box-l">Mem Msgs</div><div class="stat-box-v" style="font-size:14px">${mem.active_messages ?? 0}/${mem.total_messages ?? 0}</div></div>
    </div>

    <div class="dim" style="font-size:10.5px">All span attributes and JSON logs are scrubbed by <code>pii_redactor.py</code> before emission.</div>

    <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;color:var(--text-3);margin-top:4px">Trace Waterfalls</div>
    ${
      traces.length
        ? traces
            .slice(0, 6)
            .map((tr) => {
              const total = Math.max(0.1, tr.duration_ms);
              return `<div class="trace-card">
                <div class="row" style="justify-content:space-between;font-size:10.5px">
                  <span class="mono" style="color:var(--accent-2)">${esc(tr.trace_id.slice(0, 12))}…</span>
                  <span class="mono ${tr.has_error ? "text-danger" : "muted"}">${tr.span_count} spans · ${fmtNum(tr.duration_ms, 1)}ms</span>
                </div>
                ${tr.spans
                  .slice(0, 14)
                  .map((sp) => {
                    const left = Math.min(96, (sp.offset_ms / total) * 100);
                    const width = Math.max(2, Math.min(100 - left, (sp.duration_ms / total) * 100));
                    const cls = sp.status === "ERROR" ? "err" : sp.kind;
                    return `<div class="span-row" title="${esc(sp.name)} (${sp.duration_ms}ms)">
                      <span class="truncate">${esc(sp.name)}</span>
                      <div class="span-track"><div class="span-bar ${esc(cls)}" style="left:${left.toFixed(1)}%;width:${width.toFixed(1)}%"></div></div>
                      <span class="text-right dim">${sp.duration_ms >= 1000 ? fmtNum(sp.duration_ms / 1000, 1) + "s" : Math.round(sp.duration_ms) + "ms"}</span>
                    </div>`;
                  })
                  .join("")}
              </div>`;
            })
            .join("")
        : `<div class="empty-state" style="padding:12px">No spans recorded yet. Run a chat query or evaluate a trade.</div>`
    }

    <div class="row" style="justify-content:space-between;margin-top:6px">
      <span style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;color:var(--text-3)">Structured Logs</span>
      <div class="seg">
        ${["ALL", "intent", "outcome", "policy_decision"].map((k) => `<button type="button" class="${state.ui.logFilter === k ? "active" : ""}" data-logf="${k}">${k === "policy_decision" ? "policy" : k}</button>`).join("")}
      </div>
    </div>
    ${
      logs.length
        ? logs
            .slice(0, 25)
            .map((lg) => {
              const et = lg.event_type || "log";
              const badgeCls =
                lg.level === "ERROR" ? "st-OUT" : et === "intent" ? "wx-MODERATE" : et === "outcome" ? "st-ACTIVE" : "st-QUESTIONABLE";
              return `<details class="log-item">
                <summary>
                  <span class="badge ${badgeCls}" style="font-size:9px">${esc(et)}</span>
                  <span class="truncate" style="flex:1">${esc(lg.message)}</span>
                </summary>
                <pre>${esc(JSON.stringify(lg, null, 2))}</pre>
              </details>`;
            })
            .join("")
        : `<div class="empty-state" style="padding:12px">No matching log records.</div>`
    }
  `;
}

function renderCopilotSidePanels() {
  if (!state.data) return;
  // Approvals tab
  const actions = state.data.hitl_actions || [];
  const pending = actions.filter((a) => a.status === "pending");
  const history = actions.filter((a) => a.status !== "pending");
  $("#copilot-approvals-body").innerHTML = `
    <div class="dim" style="font-size:11px">Every waiver claim and trade proposal pauses here. Approvals issue a single-use, SHA-256 payload-bound token that the LLM never receives.</div>
    <div style="font-size:11px;font-weight:700;text-transform:uppercase;color:var(--text-3)">Pending (${pending.length})</div>
    ${pending.length ? pending.map((a) => renderHitlCard(a)).join("") : `<div class="empty-state" style="padding:14px">No pending approvals.</div>`}
    ${
      history.length
        ? `<div style="font-size:11px;font-weight:700;text-transform:uppercase;color:var(--text-3);margin-top:6px">History (${history.length})</div>
           ${history.slice(0, 12).map((a) => renderHitlCard(a)).join("")}`
        : ""
    }
  `;

  // GM DNA / Memory tab
  const prefs = state.data.preferences || {};
  const notes = state.data.memory_notes || [];
  const untouch = prefs.untouchables || [];
  const watch = prefs.watchlist || [];
  const segOpts = (key, opts, cur) =>
    `<div class="seg" style="width:100%">${opts
      .map(
        ([v, lbl]) => `<button type="button" style="flex:1" class="${cur === v ? "active" : ""}" data-pref="${key}:${v}">${lbl}</button>`
      )
      .join("")}</div>`;

  $("#copilot-memory-body").innerHTML = `
    <div class="dim" style="font-size:11px">Persisted in <code>SQLiteSessionStore</code> and injected into every agent turn via <code>{user_memory_context?}</code>.</div>
    <div class="field">
      <label>Team Strategy</label>
      ${segOpts("strategy", [["win_now", "Win-Now"], ["balanced", "Balanced"], ["rebuild", "Rebuild"]], prefs.strategy)}
    </div>
    <div class="field">
      <label>FAAB Aggressiveness</label>
      ${segOpts("faab_style", [["conservative", "Conservative"], ["balanced", "Balanced"], ["aggressive", "Aggressive"]], prefs.faab_style)}
    </div>
    <div class="field">
      <label>Risk Tolerance</label>
      ${segOpts("risk_tolerance", [["conservative", "Safe Floor"], ["balanced", "Balanced"], ["aggressive", "High Upside"]], prefs.risk_tolerance)}
    </div>
    <div class="field">
      <label>Untouchable Players (${untouch.length})</label>
      <div class="row" style="gap:5px">
        ${
          untouch.length
            ? untouch
                .map((id) => {
                  const p = state.playerIndex[id];
                  return `<button class="badge" style="background:rgba(192,132,252,0.16);color:#d8b4fe;border:none;cursor:pointer" data-untouch="${esc(id)}">${esc(p?.name || id)} ×</button>`;
                })
                .join("")
            : `<span class="dim" style="font-size:11.5px">None yet — mark any of your players in their profile drawer.</span>`
        }
      </div>
    </div>
    <div class="field">
      <label>Watchlist (${watch.length})</label>
      <div class="row" style="gap:5px">
        ${
          watch.length
            ? watch
                .map((id) => {
                  const p = state.playerIndex[id];
                  return `<button class="badge" style="background:var(--warn-bg);color:var(--warn);border:none;cursor:pointer" data-open-player="${esc(id)}">★ ${esc(p?.name || id)}</button>`;
                })
                .join("")
            : `<span class="dim" style="font-size:11.5px">Star players on the Waiver Wire to track them.</span>`
        }
      </div>
    </div>
    <form id="memory-note-form" class="field">
      <label>Add Persistent GM Note (PII auto-scrubbed)</label>
      <div class="row" style="flex-wrap:nowrap">
        <input id="memory-note-input" class="input" style="flex:1" placeholder="e.g., Avoid trading for WRs on Week 12 bye" maxlength="400" />
        <button class="btn btn-primary btn-sm" type="submit">Save</button>
      </div>
    </form>
    <div class="field">
      <label>Saved Memory Notes (${notes.length})</label>
      <div class="stack" style="gap:6px">
        ${
          notes.length
            ? notes
                .slice(0, 10)
                .map(
                  (n) => `<div style="background:var(--bg-2);border:1px solid var(--border);border-radius:7px;padding:7px 9px;font-size:11.5px">
                  <div class="row" style="justify-content:space-between;font-size:10px;color:var(--text-3)">
                    <span>${esc(n.category || "note")}</span>
                    <span>${esc(fmtTime(n.created_at))}</span>
                  </div>
                  <div style="margin-top:2px">${esc(n.note || n.content || "")}</div>
                </div>`
                )
                .join("")
            : `<span class="dim" style="font-size:11.5px">Notes from <code>async_memory</code> and HITL decisions appear here.</span>`
        }
      </div>
    </div>
  `;
}

/* ==========================================================================
   Player Profile Drawer & Modals
   ========================================================================== */

function closeOverlays() {
  $("#player-drawer").classList.add("hidden");
  $("#modal-root").classList.add("hidden");
  $("#modal-root").innerHTML = "";
  $("#overlay-backdrop").classList.add("hidden");
}

function openPlayerDrawer(playerId) {
  const p = state.playerIndex[playerId];
  if (!p) return;
  const { data } = state;
  const f = getFranchise(data.franchises, p.nfl_team);
  const ins = p.insight || {};
  const u = ins.usage || {};
  const isMine = p.owner_team_id === data.meta.user_team_id;
  const isFA = !p.owner_team_id;
  const isWatched = (data.preferences.watchlist || []).includes(p.player_id);
  const isUntouch = (data.preferences.untouchables || []).includes(p.player_id);
  const isCompared = state.ui.compareIds.includes(p.player_id);
  const ownerTeam = data.teams.find((t) => t.team_id === p.owner_team_id);
  const sched = data.team_schedule?.[p.nfl_team] || {};
  const relatedNews = (data.news || []).filter((n) => (n.player_ids || []).includes(p.player_id));

  const upcomingHtml = [9, 10, 11, 12, 13, 14, 15, 16, 17]
    .map((wk) => {
      const sc = sched[String(wk)];
      if (!sc || sc.is_bye) {
        return `<div class="hm-cell bye" style="padding:6px 4px">W${wk}<div>BYE</div></div>`;
      }
      const dvp = data.franchises?.[sc.opponent]?.dvp?.[p.position];
      return `<div class="hm-cell dvp-${esc(dvp?.grade || "NEUTRAL")}" style="padding:6px 4px" title="DvP #${dvp?.rank}/16 (${dvp?.grade})">
        <div style="font-size:8.5px;opacity:0.75">W${wk}${wk >= 15 ? "★" : ""}</div>
        <div>${sc.home ? "v" : "@"}${esc(sc.opponent)}</div>
        <div style="font-size:8.5px">#${dvp?.rank ?? "—"}</div>
      </div>`;
    })
    .join("");

  const drawer = $("#player-drawer");
  drawer.innerHTML = `
    <div class="pd-hero" style="background:linear-gradient(135deg, ${esc(f.primary)}55, var(--bg-1) 70%)">
      <button class="icon-btn pd-close" type="button" data-close-overlay="1" aria-label="Close">✕</button>
      <div class="row" style="gap:14px;align-items:center;flex-wrap:nowrap">
        ${playerAvatar(p, data.franchises, { size: "xl" })}
        <div style="min-width:0">
          <div class="row" style="gap:6px">
            <span class="pos-pill pos-${esc(p.position)}">${esc(p.position)}</span>
            ${statusBadge(p) || `<span class="badge st-ACTIVE">ACTIVE</span>`}
            <span class="mono dim" style="font-size:11px">${esc(p.player_id)}</span>
          </div>
          <h2 style="margin:5px 0 2px;font-size:20px;font-weight:800">${esc(p.name)}</h2>
          <div class="muted" style="font-size:12px;display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            ${franchiseCrestSvg(data.franchises, p.nfl_team, 16)}
            <span>${esc(f.name)}</span>
            ${ins.jersey_number ? `<span>#${ins.jersey_number}</span>` : ""}
            ${p.age ? `<span>· Age ${p.age}</span>` : ""}
            <span>· Bye ${p.bye_week ?? "—"}</span>
          </div>
          <div class="dim" style="font-size:11px;margin-top:3px">
            ${isFA ? "Free Agent (Waiver Wire)" : isMine ? `Your Roster (${p.roster_slot})` : `Owned by ${esc(ownerTeam?.team_name || p.owner_team_id)}`}
            ${p.undroppable ? " · 🔒 Undroppable" : ""}
          </div>
        </div>
      </div>
      ${trapBadges(p) ? `<div class="row" style="margin-top:10px;gap:5px">${trapBadges(p)}</div>` : ""}
      <div class="row" style="margin-top:12px;gap:6px">
        ${isFA ? `<button class="btn btn-primary btn-sm" type="button" data-claim="${esc(p.player_id)}">+ Stage Waiver Claim</button>` : `<button class="btn btn-primary btn-sm" type="button" data-add-trade="${esc(p.player_id)}">⇄ Add to Trade</button>`}
        <button class="btn btn-ai btn-sm" type="button" data-ask="Give me a concise scouting &amp; matchup report on ${esc(p.name)} (${esc(p.player_id)}), including Week 9 DvP, weather, injury status, and playoff SOS.">Ask War Room</button>
        <button class="btn btn-ghost btn-sm" type="button" data-compare="${esc(p.player_id)}">${isCompared ? "✓ Comparing" : "Compare"}</button>
        <button class="btn btn-ghost btn-sm" type="button" data-watch="${esc(p.player_id)}">${isWatched ? "★ Watched" : "☆ Watch"}</button>
        ${isMine ? `<button class="btn btn-ghost btn-sm" type="button" data-untouch="${esc(p.player_id)}">${isUntouch ? "★ Untouchable" : "Mark Keep"}</button>` : ""}
      </div>
    </div>

    <div class="pd-body">
      <div class="stat-grid-4">
        <div class="stat-box"><div class="stat-box-l">Wk 9 Proj</div><div class="stat-box-v text-ok">${fmtNum(p.projected_points_week, 1)}</div><div class="dim num" style="font-size:10px">${fmtNum(ins.floor_week, 1)}–${fmtNum(ins.ceiling_week, 1)}</div></div>
        <div class="stat-box"><div class="stat-box-l">Season PPG</div><div class="stat-box-v">${fmtNum(p.season_avg_ppg, 1)}</div><div class="dim" style="font-size:10px">Grade ${esc(u.consistency_grade || "—")}</div></div>
        <div class="stat-box"><div class="stat-box-l">Rank / Tier</div><div class="stat-box-v">${esc(p.valuation?.positional_rank || "—")}</div><div class="dim" style="font-size:10px">Tier ${p.valuation?.tier ?? "—"}</div></div>
        <div class="stat-box"><div class="stat-box-l">1QB Value</div><div class="stat-box-v">${fmtNum(p.valuation?.value_1qb_ppr ?? p.trade_value)}</div><div>${trendHtml(p.valuation?.trend_30d)}</div></div>
      </div>

      ${
        p.injury
          ? `<div class="policy-box ${p.injury.status === "ACTIVE" ? "ok" : p.injury.status === "QUESTIONABLE" ? "warn" : "block"}">
              <div class="row" style="justify-content:space-between">
                <strong>🏥 ${esc(p.injury.injury_type)} (${esc(p.injury.status)})</strong>
                <span class="mono" style="font-size:10.5px">Practice: ${esc(p.injury.practice_status)} · ${p.injury.ir_eligible ? "IR-Eligible" : "NOT IR-Eligible"}</span>
              </div>
              <div>${esc(p.injury.notes)}</div>
            </div>`
          : ""
      }

      ${
        p.weather && !p.on_bye_this_week
          ? `<div class="card" style="padding:10px 12px">
              <div class="row" style="justify-content:space-between">
                <span style="font-weight:700;font-size:12px">Week 9: ${esc(p.matchup?.label || "")}</span>
                <div class="row" style="gap:5px">${dvpBadge(p.matchup, { compact: true })}<span class="badge wx-${esc(p.weather.risk_level)}">${weatherIcon(p.weather)} ${p.weather.temp_f}°F · ${p.weather.wind_mph}mph</span></div>
              </div>
              <div class="dim" style="font-size:11px;margin-top:4px">${esc(p.weather.conditions)} — ${esc(p.weather.fantasy_impact)}</div>
            </div>`
          : ""
      }

      <div class="card" style="padding:12px">
        <div class="row" style="justify-content:space-between;margin-bottom:6px">
          <strong style="font-size:12.5px">Weeks 1–8 Scoring vs. Projection</strong>
          <span class="dim" style="font-size:10px"><span class="text-ok">■</span> Beat · <span class="text-info">■</span> Under · <span class="text-warn">—</span> Proj</span>
        </div>
        ${weeklyScoringChartSvg(ins.weekly_scores || [], p.projected_points_week)}
      </div>

      ${
        u.snap_pct !== undefined
          ? `<div class="stat-grid-4">
              <div class="stat-box"><div class="stat-box-l">Snap %</div><div class="stat-box-v" style="font-size:14px">${fmtNum(u.snap_pct, 1)}%</div></div>
              <div class="stat-box"><div class="stat-box-l">${esc(u.primary_label)}</div><div class="stat-box-v" style="font-size:14px">${esc(u.primary_value)}</div></div>
              <div class="stat-box"><div class="stat-box-l">${esc(u.secondary_label)}</div><div class="stat-box-v" style="font-size:14px">${esc(u.secondary_value)}</div></div>
              <div class="stat-box"><div class="stat-box-l">Boom Rate</div><div class="stat-box-v" style="font-size:14px">${u.boom_rate_pct ?? 0}%</div></div>
            </div>`
          : ""
      }

      <div class="card" style="padding:12px">
        <div class="row" style="justify-content:space-between;margin-bottom:8px">
          <strong style="font-size:12.5px">Upcoming Schedule (DvP)</strong>
          <span class="dim" style="font-size:10.5px">ROS ${fmtNum(ins.ros_sos_avg, 1)} · Playoffs ${fmtNum(ins.playoff_sos_avg, 1)}</span>
        </div>
        <div style="display:grid;grid-template-columns:repeat(9,1fr);gap:4px">${upcomingHtml}</div>
      </div>

      ${p.scouting_note ? `<div class="card" style="padding:11px 12px;font-size:12px"><strong>Scouting Note:</strong> <span class="muted">${esc(p.scouting_note)}</span></div>` : ""}

      ${
        relatedNews.length
          ? `<div class="stack" style="gap:6px">
              <strong style="font-size:12px">Related News</strong>
              ${relatedNews.map((n) => `<div class="news-card impact-${esc(n.impact)}" style="padding:9px 11px"><div style="font-weight:700;font-size:12px">${esc(n.headline)}</div><div class="muted" style="font-size:11.5px">${esc(n.summary)}</div></div>`).join("")}
            </div>`
          : ""
      }
    </div>
  `;
  $("#overlay-backdrop").classList.remove("hidden");
  drawer.classList.remove("hidden");
}

function openWaiverModal(playerId) {
  const p = state.playerIndex[playerId];
  if (!p) return;
  $("#player-drawer").classList.add("hidden");
  const { data } = state;
  const userTeam = data.teams.find((t) => t.team_id === data.meta.user_team_id) || data.teams[0];
  const defaultBid = Math.min(userTeam.faab_remaining, p.faab_suggested_bid || 0);
  const defaultDrop =
    userTeam.players
      .filter((x) => x.roster_slot === "BN" && !x.undroppable)
      .sort((a, b) => a.trade_value - b.trade_value)[0]?.player_id || "";
  const defaultSlot = p.status === "IR" || p.status === "PUP" ? "IR" : "BN";

  const root = $("#modal-root");
  root.innerHTML = `<div class="modal-card">
    <div class="row" style="justify-content:space-between">
      <h3 style="margin:0;font-size:15px">Stage Waiver Claim (HITL-Gated)</h3>
      <button class="icon-btn" type="button" data-close-overlay="1">✕</button>
    </div>
    <div class="row" style="gap:11px;padding:10px;background:var(--bg-2);border-radius:10px;border:1px solid var(--border)">
      ${playerAvatar(p, data.franchises, { size: "lg" })}
      <div>
        <div style="font-weight:800;font-size:14px">${esc(p.name)} <span class="pos-pill pos-${esc(p.position)}">${esc(p.position)}</span> ${statusBadge(p)}</div>
        <div class="dim" style="font-size:11.5px">${esc(p.nfl_team)} · Wk 9 Proj ${fmtNum(p.projected_points_week, 1)} · Sugg. FAAB $${p.faab_suggested_bid ?? 0}</div>
        ${trapBadges(p) ? `<div style="margin-top:4px">${trapBadges(p)}</div>` : ""}
      </div>
    </div>

    <div class="grid-2-eq" style="gap:10px">
      <div class="field">
        <label>FAAB Bid ($0 – $${userTeam.faab_remaining} avail.)</label>
        <div class="row" style="flex-wrap:nowrap">
          <input id="wm-bid-range" type="range" min="0" max="${Math.max(userTeam.faab_remaining, 100)}" value="${defaultBid}" style="flex:1;accent-color:var(--accent)" />
          <input id="wm-bid-num" class="input num" type="number" min="0" max="1000" value="${defaultBid}" style="width:72px" />
        </div>
      </div>
      <div class="field">
        <label>Target Slot</label>
        <select id="wm-slot" class="select">
          <option value="BN" ${defaultSlot === "BN" ? "selected" : ""}>BN (Bench)</option>
          <option value="ACTIVE">ACTIVE (Start this week)</option>
          <option value="IR" ${defaultSlot === "IR" ? "selected" : ""}>IR (IR/PUP only)</option>
        </select>
      </div>
    </div>

    <div class="field">
      <label>Drop Player (Roster ${userTeam.active_count}/${data.meta.roster_settings.max_active_roster})</label>
      <select id="wm-drop" class="select">
        <option value="">— No drop —</option>
        ${userTeam.players
          .slice()
          .sort((a, b) => a.trade_value - b.trade_value)
          .map(
            (x) => `<option value="${esc(x.player_id)}" ${x.player_id === defaultDrop ? "selected" : ""}>${esc(x.name)} (${esc(x.position)}, ${esc(x.roster_slot)}) · val ${fmtNum(x.trade_value)}${x.undroppable ? " · 🔒 UNDROPPABLE" : ""}</option>`
          )
          .join("")}
      </select>
    </div>

    <div id="wm-preview" class="policy-box warn">Checking roster-legality policy…</div>

    <div class="row" style="justify-content:flex-end">
      <button class="btn btn-ghost" type="button" data-close-overlay="1">Cancel</button>
      <button id="wm-submit" class="btn btn-primary" type="button">🛡️ Stage for Approval</button>
    </div>
  </div>`;
  $("#overlay-backdrop").classList.remove("hidden");
  root.classList.remove("hidden");

  const runPreview = async () => {
    const bid = Math.max(0, parseInt($("#wm-bid-num").value || "0", 10) || 0);
    const slot = $("#wm-slot").value;
    const drop = $("#wm-drop").value || null;
    try {
      const res = await apiPost("/api/waivers/preview", {
        add_player_id: p.player_id,
        drop_player_id: drop,
        faab_bid: bid,
        target_slot: slot,
      });
      const box = $("#wm-preview");
      const btn = $("#wm-submit");
      if (!box || !btn) return;
      if (!res.allowed) {
        box.className = "policy-box block";
        box.innerHTML = `<strong>Blocked by Policy</strong>${res.violations.map((v) => `<div>• <code>${esc(v.code)}</code>: ${esc(v.message)}</div>`).join("")}`;
        btn.disabled = true;
      } else if (res.warnings?.length) {
        box.className = "policy-box warn";
        box.innerHTML = `<strong>Allowed with Warnings</strong> (FAAB after: $${res.faab_after})${res.warnings.map((w) => `<div>⚠ ${esc(w.message)}</div>`).join("")}`;
        btn.disabled = false;
      } else {
        box.className = "policy-box ok";
        box.innerHTML = `<strong>✓ Legal Move</strong> — FAAB after approval: <strong>$${res.faab_after}</strong>. Will pause in the HITL queue until you approve.`;
        btn.disabled = false;
      }
    } catch (err) {
      $("#wm-preview").textContent = err.message;
    }
  };

  $("#wm-bid-range").addEventListener("input", (e) => {
    $("#wm-bid-num").value = e.target.value;
    runPreview();
  });
  $("#wm-bid-num").addEventListener("input", (e) => {
    $("#wm-bid-range").value = e.target.value;
    runPreview();
  });
  $("#wm-slot").addEventListener("change", runPreview);
  $("#wm-drop").addEventListener("change", runPreview);
  $("#wm-submit").addEventListener("click", async () => {
    const bid = Math.max(0, parseInt($("#wm-bid-num").value || "0", 10) || 0);
    const slot = $("#wm-slot").value;
    const drop = $("#wm-drop").value || null;
    try {
      const res = await apiPost("/api/waivers/stage", {
        add_player_id: p.player_id,
        drop_player_id: drop,
        faab_bid: bid,
        target_slot: slot,
        reason: "Staged from War Room UI",
      });
      if (res.status === "pending_approval") {
        closeOverlays();
        toast(`Staged ${res.action_id} — awaiting your HITL approval.`, "warn");
        await refreshBootstrap({ silent: true });
        openCopilot("approvals");
      } else {
        toast(res.error_message || "Claim blocked by policy.", "err");
      }
    } catch (err) {
      toast(err.message, "err");
    }
  });
  runPreview();
}

function openCompareModal() {
  const players = state.ui.compareIds.map((id) => state.playerIndex[id]).filter(Boolean);
  if (players.length < 2) return;
  const cols = players.length;
  const metrics = [
    ["Wk 9 Projection", (p) => fmtNum(p.projected_points_week, 1), (p) => p.projected_points_week],
    ["Safe Floor", (p) => fmtNum(p.insight?.floor_week, 1), (p) => p.insight?.floor_week || 0],
    ["High Ceiling", (p) => fmtNum(p.insight?.ceiling_week, 1), (p) => p.insight?.ceiling_week || 0],
    ["Season PPG", (p) => fmtNum(p.season_avg_ppg, 1), (p) => p.season_avg_ppg],
    ["Wk 9 Matchup", (p) => dvpBadge(p.matchup, { compact: true }), (p) => p.matchup?.dvp?.rank || 0, true],
    ["Weather", (p) => (p.weather ? `${weatherIcon(p.weather)} ${esc(p.weather.risk_level)} (${p.weather.wind_mph}mph)` : "—"), null, true],
    ["Snap %", (p) => `${fmtNum(p.insight?.usage?.snap_pct, 1)}%`, (p) => p.insight?.usage?.snap_pct || 0],
    ["Boom Rate", (p) => `${p.insight?.usage?.boom_rate_pct ?? 0}%`, (p) => p.insight?.usage?.boom_rate_pct || 0],
    ["ROS SOS (1–16)", (p) => fmtNum(p.insight?.ros_sos_avg, 1), (p) => p.insight?.ros_sos_avg || 0],
    ["Playoff SOS", (p) => fmtNum(p.insight?.playoff_sos_avg, 1), (p) => p.insight?.playoff_sos_avg || 0],
    ["1QB Trade Value", (p) => fmtNum(p.valuation?.value_1qb_ppr ?? p.trade_value), (p) => p.valuation?.value_1qb_ppr ?? p.trade_value],
  ];

  const root = $("#modal-root");
  root.innerHTML = `<div class="modal-card wide">
    <div class="row" style="justify-content:space-between">
      <h3 style="margin:0;font-size:15px">⇄ Start / Sit &amp; Player Comparison</h3>
      <div class="row">
        <button class="btn btn-ai btn-xs" type="button" data-ask="Give me a Start/Sit decision comparing ${esc(players.map((p) => `${p.name} (${p.player_id})`).join(" vs "))} for Week 9, considering floor, ceiling, DvP matchup, and weather.">Ask Scout to Decide</button>
        <button class="icon-btn" type="button" data-close-overlay="1">✕</button>
      </div>
    </div>
    <div class="table-wrap">
      <table class="data-table">
        <thead>
          <tr>
            <th>Metric</th>
            ${players
              .map(
                (p) => `<th><div class="row" style="gap:8px;text-transform:none;letter-spacing:0">
                ${playerAvatar(p, state.data.franchises, { size: "md" })}
                <div><div style="color:var(--text-0);font-size:13px">${esc(p.name)}</div><div class="dim" style="font-size:10.5px">${esc(p.position)} · ${esc(p.nfl_team)} · ${esc(p.valuation?.positional_rank || "")}</div></div>
              </div></th>`
              )
              .join("")}
          </tr>
        </thead>
        <tbody>
          ${metrics
            .map(([label, fmtFn, scoreFn, isHtml]) => {
              const scores = scoreFn ? players.map(scoreFn) : null;
              const best = scores ? Math.max(...scores) : null;
              return `<tr>
                <td class="muted" style="font-weight:600">${esc(label)}</td>
                ${players
                  .map((p, i) => {
                    const isBest = scores && best > 0 && scores[i] === best && cols > 1;
                    const rendered = isHtml ? fmtFn(p) : esc(fmtFn(p));
                    return `<td class="num ${isBest ? "text-ok" : ""}" style="${isBest ? "font-weight:800" : ""}">${rendered}</td>`;
                  })
                  .join("")}
              </tr>`;
            })
            .join("")}
        </tbody>
      </table>
    </div>
  </div>`;
  $("#overlay-backdrop").classList.remove("hidden");
  root.classList.remove("hidden");
}

function openCommandPalette() {
  const root = $("#modal-root");
  root.innerHTML = `<div class="modal-card cmdk">
    <div class="cmdk-input-wrap">
      <span class="dim">⌘</span>
      <input id="cmdk-input" type="text" placeholder="Search any player, view, or type a question for the AI War Room…" autocomplete="off" />
      <button class="btn btn-ghost btn-xs" type="button" data-close-overlay="1">ESC</button>
    </div>
    <div id="cmdk-results" class="cmdk-results"></div>
  </div>`;
  $("#overlay-backdrop").classList.remove("hidden");
  root.classList.remove("hidden");
  const input = $("#cmdk-input");
  const results = $("#cmdk-results");

  const render = () => {
    const q = input.value.trim().toLowerCase();
    const viewHits = Object.entries(VIEW_META)
      .filter(([k, [t]]) => !q || k.includes(q) || t.toLowerCase().includes(q))
      .slice(0, q ? 3 : 6)
      .map(
        ([k, [t, s]]) => `<button class="cmdk-item" type="button" data-cmd-nav="${k}"><span><strong>${esc(t)}</strong> <span class="dim" style="font-size:11px">· ${esc(s)}</span></span><span class="badge" style="background:var(--bg-4)">View</span></button>`
      );
    const playerHits = state.allPlayers
      .filter((p) => !q ? p.avatar_url : p.name.toLowerCase().includes(q) || p.nfl_team.toLowerCase().includes(q) || p.player_id.toLowerCase().includes(q) || p.position.toLowerCase() === q)
      .slice(0, 8)
      .map(
        (p) => `<button class="cmdk-item" type="button" data-cmd-player="${esc(p.player_id)}">
          <span class="row" style="gap:8px">${playerAvatar(p, state.data.franchises, { size: "sm" })}<span><strong>${esc(p.name)}</strong> <span class="dim" style="font-size:11px">${esc(p.position)} · ${esc(p.nfl_team)} · ${p.owner_team_id ? esc(p.owner_team_id) : "FA"}</span></span></span>
          <span class="mono dim" style="font-size:11px">${fmtNum(p.valuation?.value_1qb_ppr ?? p.trade_value)}</span>
        </button>`
      );
    const askHit = q
      ? [`<button class="cmdk-item" type="button" data-cmd-ask="${esc(input.value.trim())}"><span>✨ Ask AI War Room: <strong>"${esc(input.value.trim())}"</strong></span><span class="badge st-ACTIVE">AI</span></button>`]
      : [];
    results.innerHTML = [...askHit, ...playerHits, ...viewHits].join("") || `<div class="empty-state">No matches.</div>`;
  };
  input.addEventListener("input", render);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const first = results.querySelector(".cmdk-item");
      if (first) first.click();
    }
  });
  render();
  input.focus();
}

/* ==========================================================================
   Trade & Preference Actions
   ========================================================================== */

async function loadTradeSuggestions() {
  try {
    const res = await apiGet(`/api/trades/suggestions?trade_format=${encodeURIComponent(state.ui.trade.format)}`);
    state.ui.trade.suggestions = res.suggestions || [];
    if (state.ui.view === "trades") renderMainView();
  } catch (err) {
    toast(`Trade finder error: ${err.message}`, "err");
  }
}

async function evaluateCurrentTrade() {
  const tr = state.ui.trade;
  if (!tr.giveIds.length || !tr.receiveIds.length) {
    tr.evalResult = null;
    tr.loading = false;
    if (state.ui.view === "trades") renderMainView();
    return;
  }
  tr.loading = true;
  if (state.ui.view === "trades") renderMainView();
  try {
    tr.evalResult = await apiPost("/api/trades/evaluate", {
      give_player_ids: tr.giveIds,
      receive_player_ids: tr.receiveIds,
      team_id: state.data.meta.user_team_id,
      partner_team_id: tr.partnerId,
      trade_format: tr.format,
      acknowledge_lopsided: tr.ackLopsided,
    });
  } catch (err) {
    tr.evalResult = { valuation: { status: "error", error_message: err.message } };
  } finally {
    tr.loading = false;
    if (state.ui.view === "trades") renderMainView();
  }
}

async function updatePrefs(patch, msg = null) {
  try {
    const res = await apiPost("/api/preferences", patch);
    state.data.preferences = res.preferences;
    state.data.memory_notes = res.memory_notes;
    renderMainView();
    renderCopilotSidePanels();
    if (msg) toast(msg, "ok");
  } catch (err) {
    toast(err.message, "err");
  }
}

async function handleHitl(actionId, decision) {
  try {
    const res = await apiPost(`/api/hitl/${encodeURIComponent(actionId)}/${decision}`, {});
    const r = res.result || {};
    if (r.status === "submitted") {
      toast(`Approved & submitted (${r.claim_id || r.proposal_id})!`, "ok");
    } else if (r.status === "rejected") {
      toast(`Rejected ${actionId}. No changes made.`, "warn");
    } else {
      toast(r.error_message || "Could not complete HITL action.", "err");
    }
    await refreshBootstrap({ silent: true });
    renderChatMessages();
    if (state.ui.copilotTab === "agentops") loadTelemetry();
  } catch (err) {
    toast(err.message, "err");
  }
}

/* ==========================================================================
   Global Event Delegation
   ========================================================================== */

function bindEvents() {
  document.addEventListener("click", async (e) => {
    const t = e.target;
    if (!(t instanceof Element)) return;

    if (t.closest("[data-close-overlay]") || t.id === "overlay-backdrop") {
      closeOverlays();
      return;
    }

    const navBtn = t.closest("[data-view], [data-nav], [data-cmd-nav]");
    if (navBtn) {
      const v = navBtn.dataset.view || navBtn.dataset.nav || navBtn.dataset.cmdNav;
      if (navBtn.dataset.cmdNav) closeOverlays();
      navigate(v);
      return;
    }

    const viewTeam = t.closest("[data-view-team]");
    if (viewTeam) {
      state.ui.rosterTeamId = viewTeam.dataset.viewTeam;
      navigate("roster");
      return;
    }

    const openP = t.closest("[data-open-player], [data-cmd-player]");
    if (openP) {
      const pid = openP.dataset.openPlayer || openP.dataset.cmdPlayer;
      if (openP.dataset.cmdPlayer) closeOverlays();
      openPlayerDrawer(pid);
      return;
    }

    const askBtn = t.closest("[data-ask], [data-prompt], [data-cmd-ask]");
    if (askBtn) {
      const prompt = askBtn.dataset.ask || askBtn.dataset.prompt || askBtn.dataset.cmdAsk;
      closeOverlays();
      sendChat(prompt);
      return;
    }

    const claimBtn = t.closest("[data-claim]");
    if (claimBtn) {
      openWaiverModal(claimBtn.dataset.claim);
      return;
    }

    const watchBtn = t.closest("[data-watch]");
    if (watchBtn) {
      const pid = watchBtn.dataset.watch;
      const cur = new Set(state.data.preferences.watchlist || []);
      if (cur.has(pid)) cur.delete(pid);
      else cur.add(pid);
      await updatePrefs({ watchlist: [...cur] }, cur.has(pid) ? "Added to watchlist" : "Removed from watchlist");
      if (!$("#player-drawer").classList.contains("hidden")) openPlayerDrawer(pid);
      return;
    }

    const untBtn = t.closest("[data-untouch]");
    if (untBtn) {
      const pid = untBtn.dataset.untouch;
      const cur = new Set(state.data.preferences.untouchables || []);
      if (cur.has(pid)) cur.delete(pid);
      else cur.add(pid);
      await updatePrefs({ untouchables: [...cur] }, cur.has(pid) ? "Marked untouchable in GM DNA" : "Removed untouchable tag");
      state.ui.trade.suggestions = [];
      if (!$("#player-drawer").classList.contains("hidden")) openPlayerDrawer(pid);
      return;
    }

    const cmpBtn = t.closest("[data-compare]");
    if (cmpBtn) {
      const pid = cmpBtn.dataset.compare;
      const list = state.ui.compareIds;
      const i = list.indexOf(pid);
      if (i >= 0) list.splice(i, 1);
      else if (list.length < 3) list.push(pid);
      else {
        toast("Compare supports up to 3 players at once.", "warn");
        return;
      }
      renderChrome();
      renderMainView();
      if (!$("#player-drawer").classList.contains("hidden")) openPlayerDrawer(pid);
      return;
    }

    if (t.closest("[data-open-compare]") || t.closest("#compare-open-btn")) {
      openCompareModal();
      return;
    }
    if (t.closest("#compare-clear-btn")) {
      state.ui.compareIds = [];
      renderChrome();
      renderMainView();
      return;
    }

    const swapBtn = t.closest("[data-swap]");
    if (swapBtn) {
      const pid = swapBtn.dataset.swap;
      if (!state.ui.swapPlayerId) {
        state.ui.swapPlayerId = pid;
        renderMainView();
      } else if (state.ui.swapPlayerId === pid) {
        state.ui.swapPlayerId = null;
        renderMainView();
      } else {
        try {
          const res = await apiPost("/api/lineup/swap", {
            player_a_id: state.ui.swapPlayerId,
            player_b_id: pid,
          });
          state.ui.swapPlayerId = null;
          state.ui.optPreview = null;
          toast(res.message, "ok");
          await refreshBootstrap({ silent: true });
        } catch (err) {
          toast(err.message, "err");
        }
      }
      return;
    }

    const optModeBtn = t.closest("[data-opt-mode]");
    if (optModeBtn) {
      state.ui.optMode = optModeBtn.dataset.optMode;
      state.ui.optPreview = null;
      renderMainView();
      return;
    }
    if (t.closest("[data-opt-preview]")) {
      state.ui.optPreview = await apiPost("/api/lineup/optimize", { mode: state.ui.optMode, apply: false });
      renderMainView();
      return;
    }
    if (t.closest("[data-opt-apply]")) {
      const res = await apiPost("/api/lineup/optimize", { mode: state.ui.optMode, apply: true });
      state.ui.optPreview = null;
      toast(`Lineup optimized (${res.mode}): ${fmtSigned(res.delta, 1)} pts`, "ok");
      await refreshBootstrap({ silent: true });
      return;
    }
    if (t.closest("[data-opt-dismiss]")) {
      state.ui.optPreview = null;
      renderMainView();
      return;
    }
    const qOpt = t.closest("[data-quick-optimize]");
    if (qOpt) {
      const res = await apiPost("/api/lineup/optimize", { mode: qOpt.dataset.quickOptimize, apply: true });
      toast(res.changes.length ? `Optimized lineup (${fmtSigned(res.delta, 1)} pts, ${res.changes.length} moves)` : "Lineup is already optimal!", "ok");
      await refreshBootstrap({ silent: true });
      return;
    }
    if (t.closest("[data-lineup-reset]")) {
      await apiPost("/api/lineup/reset", {});
      state.ui.optPreview = null;
      state.ui.swapPlayerId = null;
      toast("Lineup restored to original Week 9 slots.", "ok");
      await refreshBootstrap({ silent: true });
      return;
    }

    // Filters
    const wpos = t.closest("[data-wpos]");
    if (wpos) { state.ui.waiverFilter.pos = wpos.dataset.wpos; renderMainView(); return; }
    const rtab = t.closest("[data-rtab]");
    if (rtab) { state.ui.rankFilter.tab = rtab.dataset.rtab; renderMainView(); return; }
    const rpos = t.closest("[data-rpos]");
    if (rpos) { state.ui.rankFilter.pos = rpos.dataset.rpos; renderMainView(); return; }
    const rscope = t.closest("[data-rscope]");
    if (rscope) { state.ui.rankFilter.scope = rscope.dataset.rscope; renderMainView(); return; }
    const rfmt = t.closest("[data-rfmt]");
    if (rfmt) { state.ui.rankFilter.format = rfmt.dataset.rfmt; renderMainView(); return; }
    const nscope = t.closest("[data-nscope]");
    if (nscope) { state.ui.newsFilter.scope = nscope.dataset.nscope; renderMainView(); return; }
    const ntag = t.closest("[data-ntag]");
    if (ntag) { state.ui.newsFilter.tag = ntag.dataset.ntag; renderMainView(); return; }

    // Trade Center
    const tfmt = t.closest("[data-tfmt]");
    if (tfmt) {
      state.ui.trade.format = tfmt.dataset.tfmt;
      loadTradeSuggestions();
      evaluateCurrentTrade();
      return;
    }
    const tpos = t.closest("[data-tpos]");
    if (tpos) { state.ui.trade.posFilter = tpos.dataset.tpos; renderMainView(); return; }
    const tPartner = t.closest("[data-trade-partner]");
    if (tPartner) {
      state.ui.trade.partnerId = tPartner.dataset.tradePartner;
      state.ui.trade.receiveIds = [];
      state.ui.trade.evalResult = null;
      navigate("trades");
      return;
    }
    const addTrade = t.closest("[data-add-trade]");
    if (addTrade) {
      const p = state.playerIndex[addTrade.dataset.addTrade];
      if (!p) return;
      closeOverlays();
      if (p.owner_team_id === state.data.meta.user_team_id) {
        if (!state.ui.trade.giveIds.includes(p.player_id)) state.ui.trade.giveIds.push(p.player_id);
      } else if (p.owner_team_id) {
        if (state.ui.trade.partnerId !== p.owner_team_id) {
          state.ui.trade.partnerId = p.owner_team_id;
          state.ui.trade.receiveIds = [];
        }
        if (!state.ui.trade.receiveIds.includes(p.player_id)) state.ui.trade.receiveIds.push(p.player_id);
      }
      navigate("trades");
      evaluateCurrentTrade();
      return;
    }
    const tTog = t.closest("[data-trade-toggle]");
    if (tTog) {
      const [side, pid] = tTog.dataset.tradeToggle.split(":");
      const arr = side === "give" ? state.ui.trade.giveIds : state.ui.trade.receiveIds;
      const idx = arr.indexOf(pid);
      if (idx >= 0) arr.splice(idx, 1);
      else if (arr.length < 5) arr.push(pid);
      state.ui.trade.ackLopsided = false;
      evaluateCurrentTrade();
      return;
    }
    const loadSug = t.closest("[data-load-sug]");
    if (loadSug) {
      const s = state.ui.trade.suggestions.find((x) => x.id === loadSug.dataset.loadSug);
      if (s) {
        state.ui.trade.partnerId = s.partner_team_id;
        state.ui.trade.giveIds = [...s.give_player_ids];
        state.ui.trade.receiveIds = [...s.receive_player_ids];
        state.ui.trade.ackLopsided = false;
        evaluateCurrentTrade();
      }
      return;
    }
    if (t.closest("#refresh-sugs-btn")) { loadTradeSuggestions(); return; }
    if (t.closest("#trade-clear-btn")) {
      state.ui.trade.giveIds = [];
      state.ui.trade.receiveIds = [];
      state.ui.trade.evalResult = null;
      state.ui.trade.ackLopsided = false;
      renderMainView();
      return;
    }
    if (t.closest("#trade-stage-btn")) {
      try {
        const res = await apiPost("/api/trades/stage", {
          from_team_id: state.data.meta.user_team_id,
          to_team_id: state.ui.trade.partnerId,
          give_player_ids: state.ui.trade.giveIds,
          receive_player_ids: state.ui.trade.receiveIds,
          acknowledge_lopsided: state.ui.trade.ackLopsided,
          message: "Staged from War Room UI Trade Builder",
        });
        if (res.status === "pending_approval") {
          toast(`Trade staged (${res.action_id}) — awaiting HITL approval.`, "warn");
          await refreshBootstrap({ silent: true });
          openCopilot("approvals");
        } else {
          toast(res.error_message || "Trade blocked by policy.", "err");
        }
      } catch (err) {
        toast(err.message, "err");
      }
      return;
    }

    // HITL
    const hApp = t.closest("[data-hitl-approve]");
    if (hApp) { handleHitl(hApp.dataset.hitlApprove, "approve"); return; }
    const hRej = t.closest("[data-hitl-reject]");
    if (hRej) { handleHitl(hRej.dataset.hitlReject, "reject"); return; }

    // Copilot tabs & controls
    const ctab = t.closest("[data-ctab]");
    if (ctab) { openCopilot(ctab.dataset.ctab); return; }
    if (t.closest("#copilot-toggle-btn")) {
      if (state.ui.copilotOpen) closeCopilot();
      else openCopilot();
      return;
    }
    if (t.closest("#copilot-close-btn")) { closeCopilot(); return; }
    if (t.closest("#approvals-btn")) { openCopilot("approvals"); return; }
    if (t.closest("#cmdk-trigger")) { openCommandPalette(); return; }
    if (t.closest("#mobile-menu-btn")) { $("#app-shell").classList.toggle("menu-open"); return; }

    const inspTrace = t.closest("[data-inspect-trace]");
    if (inspTrace) {
      state.ui.traceFilter = inspTrace.dataset.inspectTrace;
      openCopilot("agentops");
      return;
    }
    if (t.closest("#clear-trace-filter")) { state.ui.traceFilter = null; loadTelemetry(); return; }
    if (t.closest("#refresh-telemetry-btn")) { loadTelemetry(); return; }
    const logf = t.closest("[data-logf]");
    if (logf) { state.ui.logFilter = logf.dataset.logf; loadTelemetry(); return; }

    const prefBtn = t.closest("[data-pref]");
    if (prefBtn) {
      const [k, v] = prefBtn.dataset.pref.split(":");
      updatePrefs({ [k]: v }, `Saved ${k.replace("_", " ")} = ${v.replace("_", " ")}`);
      return;
    }

    if (t.closest("#reset-sandbox-btn")) {
      try {
        const res = await apiPost("/api/sandbox/reset", {});
        state.ui.swapPlayerId = null;
        state.ui.optPreview = null;
        state.ui.traceFilter = null;
        state.telemetry = null;
        toast(res.message, "ok");
        await refreshBootstrap({ silent: true });
        renderChatMessages();
      } catch (err) {
        toast(err.message, "err");
      }
    }
  });

  document.addEventListener("change", (e) => {
    const t = e.target;
    if (!(t instanceof HTMLElement)) return;
    if (t.id === "roster-team-select") {
      state.ui.rosterTeamId = t.value;
      state.ui.swapPlayerId = null;
      state.ui.optPreview = null;
      renderMainView();
    } else if (t.id === "waiver-hide-traps") {
      state.ui.waiverFilter.hideTraps = t.checked;
      renderMainView();
    } else if (t.id === "waiver-watch-only") {
      state.ui.waiverFilter.watchOnly = t.checked;
      renderMainView();
    } else if (t.id === "waiver-sort") {
      state.ui.waiverFilter.sort = t.value;
      renderMainView();
    } else if (t.id === "rank-sort") {
      state.ui.rankFilter.sort = t.value;
      renderMainView();
    } else if (t.id === "trade-partner-select") {
      state.ui.trade.partnerId = t.value;
      state.ui.trade.receiveIds = [];
      state.ui.trade.evalResult = null;
      renderMainView();
    } else if (t.id === "trade-ack-lopsided") {
      state.ui.trade.ackLopsided = t.checked;
      evaluateCurrentTrade();
    }
  });

  document.addEventListener("input", (e) => {
    const t = e.target;
    if (!(t instanceof HTMLInputElement)) return;
    if (t.id === "waiver-search") {
      const pos = t.selectionStart;
      state.ui.waiverFilter.search = t.value;
      renderMainView();
      const next = $("#waiver-search");
      if (next) { next.focus(); next.setSelectionRange(pos, pos); }
    } else if (t.id === "rank-search") {
      const pos = t.selectionStart;
      state.ui.rankFilter.search = t.value;
      renderMainView();
      const next = $("#rank-search");
      if (next) { next.focus(); next.setSelectionRange(pos, pos); }
    }
  });

  document.addEventListener("submit", async (e) => {
    if (e.target.id === "chat-form") {
      e.preventDefault();
      const input = $("#chat-input");
      const val = input.value;
      input.value = "";
      sendChat(val);
    } else if (e.target.id === "memory-note-form") {
      e.preventDefault();
      const input = $("#memory-note-input");
      const note = input.value.trim();
      if (!note) return;
      input.value = "";
      await updatePrefs({ note }, "Saved note to persistent memory (PII scrubbed).");
    }
  });

  $("#chat-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      $("#chat-form").requestSubmit();
    }
  });

  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      openCommandPalette();
    } else if (e.key === "Escape") {
      closeOverlays();
    }
  });
}

async function init() {
  bindEvents();
  await refreshBootstrap();
  renderChatMessages();
  loadTradeSuggestions();
}

init();
