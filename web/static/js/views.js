/**
 * Pure HTML renderers for the 6 War Room dashboard views + HITL cards.
 */

import { franchiseCrestSvg, playerAvatar, weatherIcon } from "./avatars.js";
import { fairnessGaugeSvg, rangeBarHtml, sparklineSvg } from "./charts.js";
import {
  dvpBadge,
  esc,
  fmtNum,
  fmtOrdinal,
  fmtSigned,
  fmtTime,
  statusBadge,
  trapBadges,
  trendHtml,
  verdictLabel,
} from "./utils.js";

const POS_LIST = ["ALL", "QB", "RB", "WR", "TE", "K", "DEF"];
const FLEX_POS = new Set(["RB", "WR", "TE"]);

export function canSwapPlayers(a, b, irEligible = ["IR", "PUP"]) {
  if (!a || !b || a.player_id === b.player_id) return false;
  const ok = (slot, p) => {
    if (slot === "BN") return true;
    if (slot === "IR") return irEligible.includes(p.status);
    if (slot === "FLEX") return FLEX_POS.has(p.position);
    return p.position === slot;
  };
  return ok(b.roster_slot, a) && ok(a.roster_slot, b);
}

export function renderHitlCard(action, { compact = false } = {}) {
  const isPending = action.status === "pending";
  const statusCls =
    action.status === "pending"
      ? "st-QUESTIONABLE"
      : action.status === "executed" || action.status === "approved"
        ? "st-ACTIVE"
        : "st-OUT";
  const warns = (action.warnings || [])
    .map((w) => `<div>⚠ ${esc(typeof w === "string" ? w : w.message || JSON.stringify(w))}</div>`)
    .join("");
  const hashShort = (action.payload_hash || "").slice(0, 12);
  return `<div class="hitl-card ${isPending ? "" : "resolved"}">
    <div class="hitl-top">
      <div class="row" style="gap:6px">
        <span class="hitl-id">${esc(action.action_id)}</span>
        <span class="badge" style="background:var(--bg-4);color:var(--text-1)">${esc((action.action_type || "").replace("_", " ").toUpperCase())}</span>
      </div>
      <span class="badge ${statusCls}">${esc((action.status || "").toUpperCase())}</span>
    </div>
    <div class="hitl-summary">${esc(action.summary)}</div>
    ${warns ? `<div class="hitl-warns">${warns}</div>` : ""}
    ${!compact ? `<div class="hitl-meta">payload sha256:${esc(hashShort)}… · ${esc(fmtTime(action.created_at))}${action.decision_reason ? ` · ${esc(action.decision_reason)}` : ""}</div>` : ""}
    ${
      isPending
        ? `<div class="row" style="margin-top:2px">
            <button class="btn btn-primary btn-sm" type="button" data-hitl-approve="${esc(action.action_id)}">✓ Approve &amp; Execute</button>
            <button class="btn btn-danger btn-sm" type="button" data-hitl-reject="${esc(action.action_id)}">✕ Reject</button>
          </div>`
        : ""
    }
  </div>`;
}

function playerCellHtml(p, franchises, { showSlot = false, showTraps = false, untouchables = new Set() } = {}) {
  const jersey = p.insight?.jersey_number ? `#${p.insight.jersey_number}` : "";
  const isUntouch = untouchables.has(p.player_id);
  return `<div class="player-cell">
    ${playerAvatar(p, franchises, { size: "md" })}
    <div style="min-width:0">
      <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">
        <button class="player-link" type="button" data-open-player="${esc(p.player_id)}">${esc(p.name)}</button>
        ${statusBadge(p)}
        ${p.undroppable ? `<span title="Undroppable by league policy" style="font-size:11px;opacity:0.8">🔒</span>` : ""}
        ${isUntouch ? `<span class="badge" style="background:rgba(192,132,252,0.16);color:#d8b4fe;font-size:9px" title="Marked Untouchable in GM DNA">KEEP</span>` : ""}
      </div>
      <div class="player-meta">
        ${showSlot ? `<span class="pos-pill pos-${esc(p.position)}" style="min-width:26px;padding:0 4px;font-size:9.5px">${esc(p.position)}</span>` : `<span>${esc(p.position)}</span>`}
        <span>${esc(p.nfl_team)}${jersey ? ` ${esc(jersey)}` : ""}</span>
        <span>· Bye ${esc(p.bye_week ?? "—")}</span>
        ${p.valuation?.positional_rank ? `<span class="mono" style="color:var(--text-1)">${esc(p.valuation.positional_rank)}</span>` : ""}
      </div>
      ${showTraps && trapBadges(p) ? `<div style="margin-top:3px;display:flex;gap:4px;flex-wrap:wrap">${trapBadges(p)}</div>` : ""}
    </div>
  </div>`;
}

function weatherChip(wx) {
  if (!wx) return `<span class="dim">—</span>`;
  const title = `${wx.conditions} · ${wx.temp_f}°F · ${wx.wind_mph} mph wind · ${wx.precip_prob_pct}% precip`;
  const label =
    wx.venue_type === "dome" || wx.venue_type === "retractable_closed"
      ? "DOME"
      : wx.risk_level === "LOW"
        ? `${wx.temp_f}°`
        : `${wx.wind_mph}mph`;
  return `<span class="badge wx-${esc(wx.risk_level)}" title="${esc(title)}">${weatherIcon(wx)} ${esc(label)}</span>`;
}

/* ==========================================================================
   1. OVERVIEW (War Room Home)
   ========================================================================== */

export function renderOverview(state) {
  const { data } = state;
  const meta = data.meta;
  const rs = meta.roster_settings;
  const userTeam = data.teams.find((t) => t.team_id === meta.user_team_id) || data.teams[0];
  const pending = data.hitl_actions.filter((a) => a.status === "pending");
  const critAlerts = data.user_alerts.filter((a) => a.severity === "CRITICAL" || a.severity === "WARNING");
  const weeksToDeadline = Math.max(0, (rs.trade_deadline_week || 12) - meta.current_week);
  const faabPct = Math.min(100, Math.round((userTeam.faab_remaining / Math.max(1, rs.faab_budget)) * 100));

  // User's Week 9 H2H matchup
  const fm = data.fantasy_matchups.find(
    (m) => m.home_team_id === userTeam.team_id || m.away_team_id === userTeam.team_id
  );
  const isHome = fm && fm.home_team_id === userTeam.team_id;
  const oppId = fm ? (isHome ? fm.away_team_id : fm.home_team_id) : "team_06";
  const oppTeam = data.teams.find((t) => t.team_id === oppId) || data.teams[1];
  const userWinProb = fm ? (isHome ? fm.home_win_prob : fm.away_win_prob) : 50;
  const oppWinProb = 100 - userWinProb;
  const projDiff = userTeam.projected_starters_total - (oppTeam?.projected_starters_total || 0);

  // Pair starters by slot order for faceoff
  const slotSeq = ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "K", "DEF"];
  const pickStarters = (tm) => {
    const pool = (tm?.players || []).filter((p) => p.roster_slot !== "BN" && p.roster_slot !== "IR");
    const used = new Set();
    return slotSeq.map((sl) => {
      const hit = pool.find((p) => p.roster_slot === sl && !used.has(p.player_id));
      if (hit) used.add(hit.player_id);
      return { slot: sl, player: hit || null };
    });
  };
  const mySlots = pickStarters(userTeam);
  const oppSlots = pickStarters(oppTeam);

  const faceoffHtml = mySlots
    .map((ms, idx) => {
      const mp = ms.player;
      const op = oppSlots[idx]?.player;
      const mPts = mp ? mp.projected_points_week : 0;
      const oPts = op ? op.projected_points_week : 0;
      const mWarn = mp && (mp.status === "OUT" || mp.status === "IR" || mp.on_bye_this_week);
      return `<div class="faceoff-row">
        <div class="faceoff-side">
          ${mp ? playerAvatar(mp, data.franchises, { size: "sm" }) : ""}
          <div style="min-width:0">
            ${mp ? `<button class="player-link truncate" style="font-size:12px;max-width:100%" data-open-player="${esc(mp.player_id)}">${esc(mp.name)}</button>` : `<span class="dim">Empty</span>`}
            <div class="dim" style="font-size:10px">${mp ? `${esc(mp.nfl_team)} · ${esc(mp.matchup?.label || "")}` : ""} ${mp ? statusBadge(mp) : ""}</div>
          </div>
        </div>
        <div class="faceoff-pts ${mWarn ? "text-danger" : mPts >= oPts ? "text-ok" : "muted"}">${fmtNum(mPts, 1)}</div>
        <div class="text-center"><span class="pos-pill pos-${esc(ms.slot)}" style="min-width:36px;font-size:9.5px">${esc(ms.slot)}</span></div>
        <div class="faceoff-pts ${oPts > mPts ? "text-info" : "muted"}">${fmtNum(oPts, 1)}</div>
        <div class="faceoff-side right">
          ${op ? playerAvatar(op, data.franchises, { size: "sm" }) : ""}
          <div style="min-width:0">
            ${op ? `<button class="player-link truncate" style="font-size:12px;max-width:100%" data-open-player="${esc(op.player_id)}">${esc(op.name)}</button>` : `<span class="dim">Empty</span>`}
            <div class="dim" style="font-size:10px">${op ? `${esc(op.nfl_team)} · ${esc(op.matchup?.label || "")}` : ""}</div>
          </div>
        </div>
      </div>`;
    })
    .join("");

  const topWaivers = data.waiver_pool
    .filter((p) => p.status === "ACTIVE" && !p.on_bye_this_week && p.weather?.risk_level !== "SEVERE")
    .slice(0, 4);

  const myIds = new Set(userTeam.players.map((p) => p.player_id));
  const topNews = [...data.news]
    .sort((a, b) => {
      const am = (a.player_ids || []).some((id) => myIds.has(id)) ? 1 : 0;
      const bm = (b.player_ids || []).some((id) => myIds.has(id)) ? 1 : 0;
      return bm - am;
    })
    .slice(0, 4);

  const hasOverrides = Object.keys(data.lineup_overrides || {}).length > 0;

  return `<div class="view-wrap">
    <!-- KPI Strip -->
    <section class="kpi-grid">
      <div class="kpi-card">
        <span class="kpi-label">Record &amp; Rank</span>
        <span class="kpi-value">${esc(userTeam.record)} <span style="font-size:13px;color:var(--accent-2);font-weight:700">${fmtOrdinal(userTeam.standing_rank)}</span></span>
        <span class="kpi-meta">${fmtNum(userTeam.points_for, 1)} PF · Streak <strong>${esc(userTeam.streak)}</strong> · ${userTeam.playoff_odds_pct ?? "—"}% PO</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">Week ${meta.current_week} Projection</span>
        <span class="kpi-value">${fmtNum(userTeam.projected_starters_total, 1)} <span style="font-size:12px" class="${projDiff >= 0 ? "text-ok" : "text-danger"}">${fmtSigned(projDiff, 1)}</span></span>
        <span class="kpi-meta">Range ${fmtNum(userTeam.floor_starters_total, 0)}–${fmtNum(userTeam.ceiling_starters_total, 0)} · ${userWinProb}% win</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">FAAB Remaining</span>
        <span class="kpi-value">$${fmtNum(userTeam.faab_remaining)} <span style="font-size:12px;color:var(--text-3)">/ $${fmtNum(rs.faab_budget)}</span></span>
        <div class="mini-bar"><span style="width:${faabPct}%"></span></div>
        <span class="kpi-meta">Waiver priority #${userTeam.waiver_priority}</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">Roster &amp; Power</span>
        <span class="kpi-value">${userTeam.active_count}/${rs.max_active_roster} <span style="font-size:12px;color:var(--text-2)">IR ${userTeam.ir_count}/${rs.ir_slots}</span></span>
        <span class="kpi-meta">Power #${userTeam.power_rank} (${fmtNum(userTeam.power_score, 1)}) · ${fmtNum(userTeam.total_trade_value)} val</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">Trade Deadline</span>
        <span class="kpi-value">Wk ${rs.trade_deadline_week} <span style="font-size:12px;color:var(--warn)">${weeksToDeadline}w left</span></span>
        <span class="kpi-meta">${pending.length} pending HITL · ${data.transactions.length} submitted</span>
      </div>
    </section>

    <!-- Critical Action Banner -->
    <section class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title">
            <span>${critAlerts.length ? "🚨" : "✅"} GM Action Briefing</span>
            <span class="badge ${critAlerts.some((a) => a.severity === "CRITICAL") ? "st-OUT" : critAlerts.length ? "st-QUESTIONABLE" : "st-ACTIVE"}">${critAlerts.length} active ${critAlerts.length === 1 ? "alert" : "alerts"}</span>
            ${hasOverrides ? `<span class="badge" style="background:var(--info-bg);color:var(--info)">Lineup edited locally</span>` : ""}
          </h2>
          <div class="card-sub">Live deterministic check across injuries, IR eligibility, Week ${meta.current_week} byes, and severe weather.</div>
        </div>
        <div class="row">
          <button class="btn btn-primary btn-sm" type="button" data-quick-optimize="projected">⚡ Auto-Optimize Lineup</button>
          <button class="btn btn-ai btn-sm" type="button" data-ask="Give me a complete Week 9 GM briefing: audit my roster alerts, check my matchup vs ${esc(oppTeam.team_name)}, and recommend my #1 waiver move and #1 lineup swap.">Ask Scout Agent</button>
        </div>
      </div>
      ${
        critAlerts.length
          ? `<div class="alert-list">${critAlerts
              .map(
                (a) => `<div class="alert-item ${esc(a.severity)}">
                <div class="alert-left">
                  <span class="badge ${a.severity === "CRITICAL" ? "st-OUT" : "st-QUESTIONABLE"}">${esc(a.severity)}</span>
                  <span>${esc(a.message)}</span>
                </div>
                <div class="alert-actions">
                  ${a.player_id ? `<button class="btn btn-ghost btn-xs" type="button" data-open-player="${esc(a.player_id)}">Profile</button>` : ""}
                  <button class="btn btn-ai btn-xs" type="button" data-ask="Help me resolve this alert: ${esc(a.message)} Suggest the best bench swap or legal waiver replacement.">Fix with Scout</button>
                </div>
              </div>`
              )
              .join("")}</div>`
          : `<div class="policy-box ok">All starting slots are filled with active, non-bye players and no critical warnings remain. Check the Waiver Wire to push your Week ${meta.current_week} projection even higher.</div>`
      }
    </section>

    <!-- Main 2-column grid: Matchup + Right Stack -->
    <div class="grid-2">
      <section class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Week ${meta.current_week} Matchup</h2>
            <div class="card-sub">${esc(fm?.label || "Head-to-Head")} · Projected PPR starters</div>
          </div>
          <button class="btn btn-ghost btn-xs" type="button" data-nav="roster">Edit Lineup →</button>
        </div>
        <div class="matchup-hero">
          <div class="mh-team">
            <span class="mh-name">${esc(userTeam.team_name)}</span>
            <span class="dim" style="font-size:11px">${esc(userTeam.record)} · ${fmtOrdinal(userTeam.standing_rank)}</span>
            <span class="mh-score text-ok">${fmtNum(userTeam.projected_starters_total, 1)}</span>
          </div>
          <div class="mh-vs">VS<div style="font-size:10px;color:var(--text-2);margin-top:3px">WK ${meta.current_week}</div></div>
          <div class="mh-team right">
            <span class="mh-name">${esc(oppTeam.team_name)}</span>
            <span class="dim" style="font-size:11px">${esc(oppTeam.record)} · ${fmtOrdinal(oppTeam.standing_rank)}</span>
            <span class="mh-score text-info">${fmtNum(oppTeam.projected_starters_total, 1)}</span>
          </div>
        </div>
        <div class="winprob-bar">
          <div class="winprob-a" style="width:${userWinProb}%"></div>
          <div class="winprob-b" style="width:${oppWinProb}%"></div>
        </div>
        <div class="winprob-labels">
          <span class="text-ok"><strong>${userWinProb}%</strong> win probability</span>
          <span class="text-info"><strong>${oppWinProb}%</strong> ${esc(oppTeam.team_name)}</span>
        </div>
        <div>${faceoffHtml}</div>
      </section>

      <div class="stack">
        <!-- HITL Approvals Inbox -->
        <section class="card">
          <div class="card-head">
            <div>
              <h2 class="card-title">🛡️ HITL Approval Queue <span class="badge ${pending.length ? "st-QUESTIONABLE" : "st-ACTIVE"}">${pending.length} pending</span></h2>
              <div class="card-sub">Single-use, SHA-256 payload-bound human sign-off.</div>
            </div>
          </div>
          ${
            pending.length
              ? `<div class="stack" style="gap:8px">${pending.map((a) => renderHitlCard(a)).join("")}</div>`
              : `<div class="empty-state" style="padding:14px 10px">No moves awaiting approval. Stage a waiver claim or trade proposal (or ask the AI Copilot) to test the gate.</div>`
          }
        </section>

        <!-- Top Healthy Waiver Targets -->
        <section class="card">
          <div class="card-head">
            <div>
              <h2 class="card-title">🔥 Top Clean Waiver Targets</h2>
              <div class="card-sub">Active, non-bye, no severe weather traps</div>
            </div>
            <button class="btn btn-ghost btn-xs" type="button" data-nav="waivers">All ${data.waiver_pool.length} →</button>
          </div>
          <div class="stack" style="gap:8px">
            ${topWaivers
              .map(
                (p) => `<div class="row" style="justify-content:space-between;padding:6px 8px;background:var(--bg-3);border-radius:8px;border:1px solid var(--border)">
                <div class="row" style="gap:8px;min-width:0;flex:1;flex-wrap:nowrap">
                  ${playerAvatar(p, data.franchises, { size: "sm" })}
                  <div style="min-width:0">
                    <button class="player-link truncate" style="font-size:12.5px" data-open-player="${esc(p.player_id)}">${esc(p.name)}</button>
                    <div class="player-meta">
                      <span class="pos-pill pos-${esc(p.position)}" style="min-width:24px;padding:0 4px;font-size:9px">${esc(p.position)}</span>
                      <span>${esc(p.nfl_team)}</span>
                      ${dvpBadge(p.matchup, { compact: true })}
                    </div>
                  </div>
                </div>
                <div class="row" style="gap:8px;flex-shrink:0">
                  <div class="text-right">
                    <div class="num" style="font-weight:800;font-size:13px">${fmtNum(p.projected_points_week, 1)} <span class="dim" style="font-size:10px;font-weight:500">pts</span></div>
                    <div class="text-ok num" style="font-size:10.5px">~$${p.faab_suggested_bid} FAAB</div>
                  </div>
                  <button class="btn btn-primary btn-xs" type="button" data-claim="${esc(p.player_id)}">Claim</button>
                </div>
              </div>`
              )
              .join("")}
          </div>
        </section>

        <!-- Recent News + Transactions -->
        <section class="card">
          <div class="card-head">
            <h2 class="card-title">📰 Priority News Wire</h2>
            <button class="btn btn-ghost btn-xs" type="button" data-nav="intel">Full Wire →</button>
          </div>
          <div class="stack" style="gap:7px">
            ${topNews
              .map(
                (n) => `<div class="news-card impact-${esc(n.impact)}" style="padding:9px 11px">
                <div class="row" style="justify-content:space-between;font-size:10.5px">
                  <span class="badge" style="background:var(--bg-4);color:var(--accent-2)">${esc(n.tag.replace("_", " "))}</span>
                  <span class="dim">${esc(fmtTime(n.timestamp))}</span>
                </div>
                <div style="font-weight:600;font-size:12.2px">${esc(n.headline)}</div>
              </div>`
              )
              .join("")}
          </div>
        </section>

        ${
          data.transactions.length
            ? `<section class="card">
                <div class="card-head"><h2 class="card-title">📜 Submitted Transactions (${data.transactions.length})</h2></div>
                <div class="stack" style="gap:6px">
                  ${data.transactions
                    .slice(0, 5)
                    .map(
                      (tx) => `<div style="font-size:11.5px;padding:7px 9px;background:var(--bg-3);border-radius:7px;border:1px solid var(--border)">
                      <div class="row" style="justify-content:space-between">
                        <span class="mono text-ok">${esc(tx.claim_id || tx.proposal_id || "tx")}</span>
                        <span class="badge st-ACTIVE">${esc(tx.status)}</span>
                      </div>
                      <div class="muted" style="margin-top:2px">${
                        tx.type === "waiver_claim"
                          ? `Add ${esc(tx.add_player_id)}${tx.drop_player_id ? `, drop ${esc(tx.drop_player_id)}` : ""} · $${esc(tx.faab_bid)} FAAB (rem $${esc(tx.faab_remaining_after)})`
                          : `Trade to ${esc(tx.to_team_id)}: give ${esc((tx.give_player_ids || []).join(", "))} for ${esc((tx.receive_player_ids || []).join(", "))}`
                      }</div>
                    </div>`
                    )
                    .join("")}
                </div>
              </section>`
            : ""
        }
      </div>
    </div>
  </div>`;
}

/* ==========================================================================
   2. ROSTER & LINEUP (+ Optimizer + Bye/Playoff SOS Heatmap)
   ========================================================================== */

export function renderRoster(state) {
  const { data, ui } = state;
  const meta = data.meta;
  const rs = meta.roster_settings;
  const selectedId = ui.rosterTeamId || meta.user_team_id;
  const team = data.teams.find((t) => t.team_id === selectedId) || data.teams[0];
  const isUser = team.team_id === meta.user_team_id;
  const swapSource = isUser && ui.swapPlayerId ? team.players.find((p) => p.player_id === ui.swapPlayerId) : null;
  const untouchables = new Set(data.preferences.untouchables || []);
  const compareSet = new Set(ui.compareIds);
  const hasOverrides = isUser && Object.keys(data.lineup_overrides || {}).length > 0;

  const starters = team.players.filter((p) => p.roster_slot !== "BN" && p.roster_slot !== "IR");
  const bench = team.players.filter((p) => p.roster_slot === "BN");
  const ir = team.players.filter((p) => p.roster_slot === "IR");

  const renderRow = (p) => {
    const isStarter = p.roster_slot !== "BN" && p.roster_slot !== "IR";
    const isSelected = swapSource && swapSource.player_id === p.player_id;
    const isTarget = swapSource && canSwapPlayers(swapSource, p, rs.ir_eligible_statuses);
    const rowCls = isSelected
      ? "row-selected"
      : isTarget
        ? "row-swap-target"
        : isStarter && (p.status === "OUT" || p.status === "IR" || p.status === "PUP")
          ? "row-alert"
          : isStarter && p.on_bye_this_week
            ? "row-bye"
            : "";
    const ins = p.insight || {};
    const val = p.valuation?.value_1qb_ppr ?? p.trade_value;
    return `<tr class="${rowCls}">
      <td><span class="pos-pill pos-${esc(p.roster_slot)}">${esc(p.roster_slot)}</span></td>
      <td>${playerCellHtml(p, data.franchises, { untouchables: isUser ? untouchables : new Set() })}</td>
      <td>${dvpBadge(p.matchup)}</td>
      <td>${weatherChip(p.weather)}</td>
      <td>
        <div class="num" style="font-weight:800;font-size:13.5px;${p.projected_points_week === 0 && isStarter ? "color:var(--danger)" : ""}">${fmtNum(p.projected_points_week, 1)}</div>
        ${rangeBarHtml(ins.floor_week, p.projected_points_week, ins.ceiling_week)}
      </td>
      <td class="num">${fmtNum(p.season_avg_ppg, 1)}</td>
      <td>${sparklineSvg(ins.weekly_scores || [])}</td>
      <td>
        <div class="num" style="font-weight:700">${fmtNum(val)}</div>
        <div>${trendHtml(p.valuation?.trend_30d)}</div>
      </td>
      <td class="text-right">
        <div class="row" style="justify-content:flex-end;gap:4px;flex-wrap:nowrap">
          ${
            isUser
              ? `<button class="btn ${isSelected ? "btn-primary" : isTarget ? "btn-ai" : "btn-ghost"} btn-xs" type="button" data-swap="${esc(p.player_id)}" ${swapSource && !isSelected && !isTarget ? "disabled" : ""}>${isSelected ? "Cancel" : isTarget ? "Swap Here" : "Swap"}</button>`
              : `<button class="btn btn-ai btn-xs" type="button" data-add-trade="${esc(p.player_id)}">Trade For</button>`
          }
          <button class="btn ${compareSet.has(p.player_id) ? "btn-ai" : "btn-ghost"} btn-xs" type="button" data-compare="${esc(p.player_id)}" title="Add to Start/Sit compare">${compareSet.has(p.player_id) ? "✓" : "⇄"}</button>
          ${
            isUser && isStarter && (p.status === "OUT" || p.on_bye_this_week || p.status === "QUESTIONABLE")
              ? `<button class="btn btn-ai btn-xs" type="button" data-ask="Who should replace ${esc(p.name)} (${esc(p.player_id)}) in my Week 9 ${esc(p.roster_slot)} slot?">Scout</button>`
              : ""
          }
        </div>
      </td>
    </tr>`;
  };

  // Positional depth pills
  const depthHtml = ["QB", "RB", "WR", "TE", "K", "DEF"]
    .map((pos) => {
      const cnt = team.position_counts[pos] || 0;
      const min = rs.min_position_counts[pos] ?? 0;
      const max = rs.max_position_counts[pos] ?? "∞";
      const rank = team.position_ranks?.[pos];
      return `<div class="stat-box" style="display:flex;align-items:center;justify-content:space-between;gap:8px">
        <div>
          <span class="pos-pill pos-${pos}">${pos}</span>
          <div class="dim" style="font-size:10px;margin-top:3px">min ${min} · max ${max}</div>
        </div>
        <div class="text-right">
          <div class="num" style="font-size:16px;font-weight:800">${cnt}</div>
          <div class="num" style="font-size:10px;color:${rank <= 3 ? "var(--ok)" : rank >= 8 ? "var(--danger)" : "var(--text-2)"}">#${rank} in lg</div>
        </div>
      </div>`;
    })
    .join("");

  // Weeks 9-17 Bye & Playoff SOS Heatmap
  const weeks = [9, 10, 11, 12, 13, 14, 15, 16, 17];
  const hmRows = team.players
    .filter((p) => p.position !== "K" && p.position !== "DEF")
    .map((p) => {
      const sched = data.team_schedule?.[p.nfl_team] || {};
      const cells = weeks
        .map((wk) => {
          const sc = sched[String(wk)];
          const isPo = wk >= 15;
          if (!sc || sc.is_bye) {
            return `<td><div class="hm-cell bye">BYE</div></td>`;
          }
          const dvp = data.franchises?.[sc.opponent]?.dvp?.[p.position];
          const grade = dvp?.grade || "NEUTRAL";
          const lbl = `${sc.home ? "v" : "@"}${sc.opponent}`;
          return `<td><div class="hm-cell dvp-${esc(grade)} ${isPo ? "playoff" : ""}" title="Wk ${wk} ${sc.home ? "vs" : "@"} ${sc.opponent}: DvP #${dvp?.rank ?? "?"}/16 (${grade})">${esc(lbl)}<div style="font-size:8.5px;opacity:0.8">#${dvp?.rank ?? "—"}</div></div></td>`;
        })
        .join("");
      const poGrade = p.insight?.playoff_sos_grade || "NEUTRAL";
      return `<tr>
        <td class="hm-name"><span class="pos-pill pos-${esc(p.position)}" style="min-width:24px;padding:0 4px;font-size:9px;margin-right:5px">${esc(p.position)}</span><button class="player-link" style="font-size:11.5px" data-open-player="${esc(p.player_id)}">${esc(p.name)}</button></td>
        ${cells}
        <td><div class="hm-cell dvp-${esc(poGrade)}">${fmtNum(p.insight?.playoff_sos_avg, 1)}</div></td>
      </tr>`;
    })
    .join("");

  const opt = ui.optPreview;

  return `<div class="view-wrap">
    <div class="toolbar">
      <div class="row">
        <select id="roster-team-select" class="select" aria-label="Select fantasy team">
          ${data.teams
            .map(
              (t) => `<option value="${esc(t.team_id)}" ${t.team_id === team.team_id ? "selected" : ""}>${esc(t.team_name)} (${esc(t.record)})${t.team_id === meta.user_team_id ? " ★ You" : ""}</option>`
            )
            .join("")}
        </select>
        <span class="badge" style="background:var(--bg-2);border:1px solid var(--border);color:var(--text-1)">Proj ${fmtNum(team.projected_starters_total, 1)} pts</span>
        <span class="badge" style="background:var(--bg-2);border:1px solid var(--border);color:var(--text-2)">Active ${team.active_count}/${rs.max_active_roster} · IR ${team.ir_count}/${rs.ir_slots} · FAAB $${team.faab_remaining}</span>
      </div>
      ${
        isUser
          ? `<div class="row">
              <div class="seg" aria-label="Optimizer mode">
                <button type="button" class="${ui.optMode === "projected" ? "active" : ""}" data-opt-mode="projected">Projected</button>
                <button type="button" class="${ui.optMode === "floor" ? "active" : ""}" data-opt-mode="floor">Safe Floor</button>
                <button type="button" class="${ui.optMode === "ceiling" ? "active" : ""}" data-opt-mode="ceiling">High Ceiling</button>
              </div>
              <button class="btn btn-primary btn-sm" type="button" data-opt-preview="1">⚡ Optimize</button>
              ${hasOverrides ? `<button class="btn btn-ghost btn-sm" type="button" data-lineup-reset="1">Reset Lineup</button>` : ""}
            </div>`
          : `<button class="btn btn-ai btn-sm" type="button" data-trade-partner="${esc(team.team_id)}">Open in Trade Builder →</button>`
      }
    </div>

    ${
      swapSource
        ? `<div class="policy-box warn" style="flex-direction:row;align-items:center;justify-content:space-between">
            <span>Select a highlighted eligible player to swap with <strong>${esc(swapSource.name)}</strong> (${esc(swapSource.roster_slot)}).</span>
            <button class="btn btn-ghost btn-xs" type="button" data-swap="${esc(swapSource.player_id)}">Cancel</button>
          </div>`
        : ""
    }

    ${
      isUser && opt
        ? `<div class="policy-box ${opt.changes.length ? "ok" : "warn"}" style="gap:8px">
            <div class="row" style="justify-content:space-between">
              <div><strong>${esc(opt.mode.toUpperCase())} Optimizer:</strong> ${fmtNum(opt.before_total, 1)} → <strong>${fmtNum(opt.after_total, 1)}</strong> (${fmtSigned(opt.delta, 1)} pts)</div>
              <div class="row">
                ${opt.changes.length ? `<button class="btn btn-primary btn-xs" type="button" data-opt-apply="1">Apply ${opt.changes.length} Moves</button>` : ""}
                <button class="btn btn-ghost btn-xs" type="button" data-opt-dismiss="1">Dismiss</button>
              </div>
            </div>
            ${
              opt.changes.length
                ? `<div class="row" style="gap:6px">${opt.changes
                    .map((c) => `<span class="badge" style="background:var(--bg-1);color:var(--text-0)">${esc(c.name)}: ${esc(c.from_slot)} → ${esc(c.to_slot)}</span>`)
                    .join("")}</div>`
                : `<div>Your current starting lineup is already optimal for ${esc(opt.mode)} mode!</div>`
            }
          </div>`
        : ""
    }

    <!-- Positional Depth Strip -->
    <div style="display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:8px">${depthHtml}</div>

    <!-- Roster Table -->
    <section class="card card-flush">
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>Slot</th>
              <th>Player</th>
              <th>Wk ${meta.current_week} Matchup</th>
              <th>Weather</th>
              <th>Proj / Range</th>
              <th>PPG</th>
              <th>Wks 1–8</th>
              <th>Value (30d)</th>
              <th class="text-right">Actions</th>
            </tr>
          </thead>
          <tbody>
            <tr class="section-row"><td colspan="9">Starters (${starters.length}) · Projected ${fmtNum(team.projected_starters_total, 1)} PPR</td></tr>
            ${starters.map(renderRow).join("")}
            <tr class="section-row"><td colspan="9">Bench (${bench.length})</td></tr>
            ${bench.map(renderRow).join("")}
            <tr class="section-row"><td colspan="9">Injured Reserve (${ir.length}/${rs.ir_slots}) · Eligible: ${esc(rs.ir_eligible_statuses.join(", "))}</td></tr>
            ${ir.length ? ir.map(renderRow).join("") : `<tr><td colspan="9" class="dim" style="padding:10px 14px">Empty IR slot</td></tr>`}
          </tbody>
        </table>
      </div>
    </section>

    <!-- Bye-Week & Playoff SOS Heatmap -->
    ${
      Object.keys(data.team_schedule || {}).length
        ? `<section class="card">
            <div class="card-head">
              <div>
                <h2 class="card-title">📅 Bye-Week &amp; Playoff SOS Heatmap (Weeks 9–17)</h2>
                <div class="card-sub">Opponent Defense-vs-Position rank: <strong>#1 = toughest</strong> (red), <strong>#16 = easiest</strong> (green). Weeks 15–17 are fantasy playoffs.</div>
              </div>
            </div>
            <div class="table-wrap">
              <table class="heatmap-table">
                <thead>
                  <tr>
                    <th style="text-align:left">Player</th>
                    ${weeks.map((w) => `<th class="${w >= 15 ? "playoff-col" : ""}">W${w}${w >= 15 ? "★" : ""}</th>`).join("")}
                    <th class="playoff-col">PO Avg</th>
                  </tr>
                </thead>
                <tbody>${hmRows}</tbody>
              </table>
            </div>
          </section>`
        : ""
    }
  </div>`;
}

/* ==========================================================================
   3. WAIVER WIRE & FAAB LAB
   ========================================================================== */

export function renderWaivers(state) {
  const { data, ui } = state;
  const meta = data.meta;
  const userTeam = data.teams.find((t) => t.team_id === meta.user_team_id) || data.teams[0];
  const watchlist = new Set(data.preferences.watchlist || []);
  const compareSet = new Set(ui.compareIds);
  const f = ui.waiverFilter;
  const q = (f.search || "").trim().toLowerCase();

  let list = [...data.waiver_pool];
  if (f.pos !== "ALL") list = list.filter((p) => p.position === f.pos);
  if (f.hideTraps) {
    list = list.filter((p) => !["IR", "PUP", "OUT"].includes(p.status) && !p.on_bye_this_week && p.weather?.risk_level !== "SEVERE");
  }
  if (f.watchOnly) list = list.filter((p) => watchlist.has(p.player_id));
  if (q) {
    list = list.filter(
      (p) => p.name.toLowerCase().includes(q) || p.nfl_team.toLowerCase().includes(q) || p.player_id.toLowerCase().includes(q)
    );
  }
  const sorters = {
    proj: (a, b) => b.projected_points_week - a.projected_points_week,
    value: (a, b) => (b.valuation?.value_1qb_ppr || 0) - (a.valuation?.value_1qb_ppr || 0),
    ppg: (a, b) => b.season_avg_ppg - a.season_avg_ppg,
    trend: (a, b) => (b.insight?.trend_7d_adds_pct || 0) - (a.insight?.trend_7d_adds_pct || 0),
    faab: (a, b) => (b.faab_suggested_bid || 0) - (a.faab_suggested_bid || 0),
  };
  list.sort(sorters[f.sort] || sorters.proj);

  const faabSorted = [...data.teams].sort((a, b) => b.faab_remaining - a.faab_remaining);
  const maxFaab = meta.roster_settings.faab_budget || 100;
  const teamsAbove = faabSorted.filter((t) => t.faab_remaining > userTeam.faab_remaining).length;

  return `<div class="view-wrap">
    <!-- FAAB Budget Pacer -->
    <section class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title">💰 League FAAB Budget Pacer</h2>
          <div class="card-sub">You hold <strong>$${userTeam.faab_remaining}</strong> (${teamsAbove} ${teamsAbove === 1 ? "manager" : "managers"} can outbid you) · ${Math.max(1, 17 - meta.current_week)} weeks remaining.</div>
        </div>
        <button class="btn btn-ai btn-sm" type="button" data-ask="Given my $${userTeam.faab_remaining} FAAB and Week 9 roster needs, rank my top 3 waiver-wire pickups with recommended FAAB bids and safe legal drops.">Ask Scout for FAAB Plan</button>
      </div>
      <div style="display:grid;grid-template-columns:repeat(10,minmax(0,1fr));gap:6px;align-items:end">
        ${faabSorted
          .map((t) => {
            const isMe = t.team_id === userTeam.team_id;
            const pct = Math.max(4, Math.round((t.faab_remaining / maxFaab) * 100));
            return `<div style="display:flex;flex-direction:column;align-items:center;gap:4px" title="${esc(t.team_name)}: $${t.faab_remaining} remaining">
              <span class="num" style="font-size:10.5px;font-weight:700;color:${isMe ? "var(--accent-2)" : "var(--text-2)"}">$${t.faab_remaining}</span>
              <div style="width:100%;height:46px;background:var(--bg-1);border-radius:6px;display:flex;align-items:flex-end;overflow:hidden;border:1px solid ${isMe ? "var(--accent-border)" : "var(--border)"}">
                <div style="width:100%;height:${pct}%;background:${isMe ? "linear-gradient(180deg,#2dd4bf,#10b981)" : "#263654"}"></div>
              </div>
              <span class="truncate" style="font-size:9.5px;max-width:100%;color:${isMe ? "var(--text-0)" : "var(--text-3)"};font-weight:${isMe ? "700" : "500"}">${isMe ? "YOU" : esc(t.team_id.replace("team_", "T"))}</span>
            </div>`;
          })
          .join("")}
      </div>
    </section>

    <!-- Filters -->
    <div class="toolbar">
      <div class="row">
        <input id="waiver-search" class="input" type="search" placeholder="Filter by name or team…" value="${esc(f.search)}" style="width:200px" />
        <div class="seg">
          ${POS_LIST.map((pos) => `<button type="button" class="${f.pos === pos ? "active" : ""}" data-wpos="${pos}">${pos}</button>`).join("")}
        </div>
        <label class="toggle-chip ${f.hideTraps ? "on" : ""}">
          <input id="waiver-hide-traps" type="checkbox" ${f.hideTraps ? "checked" : ""} />
          Hide Bye / IR / Severe Wx Traps
        </label>
        <label class="toggle-chip ${f.watchOnly ? "on" : ""}">
          <input id="waiver-watch-only" type="checkbox" ${f.watchOnly ? "checked" : ""} />
          ★ Watchlist (${watchlist.size})
        </label>
      </div>
      <select id="waiver-sort" class="select" aria-label="Sort waiver players">
        <option value="proj" ${f.sort === "proj" ? "selected" : ""}>Sort: Wk 9 Projection</option>
        <option value="value" ${f.sort === "value" ? "selected" : ""}>Sort: Trade Value</option>
        <option value="ppg" ${f.sort === "ppg" ? "selected" : ""}>Sort: Season PPG</option>
        <option value="trend" ${f.sort === "trend" ? "selected" : ""}>Sort: 7d Add Trend</option>
        <option value="faab" ${f.sort === "faab" ? "selected" : ""}>Sort: Suggested FAAB</option>
      </select>
    </div>

    <!-- Waiver Table -->
    <section class="card card-flush">
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th style="width:28px"></th>
              <th>Player &amp; Trap Flags</th>
              <th>Matchup</th>
              <th>Wx</th>
              <th>Wk 9 Proj</th>
              <th>PPG / Trend</th>
              <th>Rost % (7d)</th>
              <th>Value</th>
              <th>Sugg. FAAB</th>
              <th class="text-right">Action</th>
            </tr>
          </thead>
          <tbody>
            ${
              list.length
                ? list
                    .map((p) => {
                      const add7 = Number(p.insight?.trend_7d_adds_pct || 0);
                      const isTrap = ["IR", "PUP", "OUT"].includes(p.status);
                      return `<tr class="${isTrap ? "row-alert" : p.on_bye_this_week ? "row-bye" : ""}">
                      <td><button class="star-btn ${watchlist.has(p.player_id) ? "active" : ""}" type="button" data-watch="${esc(p.player_id)}" title="Toggle watchlist">${watchlist.has(p.player_id) ? "★" : "☆"}</button></td>
                      <td>${playerCellHtml(p, data.franchises, { showSlot: true, showTraps: true })}</td>
                      <td>${dvpBadge(p.matchup)}</td>
                      <td>${weatherChip(p.weather)}</td>
                      <td>
                        <div class="num" style="font-weight:800;font-size:13.5px">${fmtNum(p.projected_points_week, 1)}</div>
                        ${rangeBarHtml(p.insight?.floor_week, p.projected_points_week, p.insight?.ceiling_week)}
                      </td>
                      <td>
                        <div class="num" style="font-weight:600">${fmtNum(p.season_avg_ppg, 1)}</div>
                        ${sparklineSvg(p.insight?.weekly_scores || [], { width: 66, height: 20 })}
                      </td>
                      <td class="num">
                        <div>${fmtNum(p.roster_pct, 1)}%</div>
                        <div style="font-size:10.5px" class="${add7 >= 0 ? "text-ok" : "text-danger"}">${fmtSigned(add7, 1)}%</div>
                      </td>
                      <td class="num">
                        <div style="font-weight:700">${fmtNum(p.valuation?.value_1qb_ppr ?? p.trade_value)}</div>
                        ${trendHtml(p.valuation?.trend_30d)}
                      </td>
                      <td class="num"><strong class="text-ok">$${fmtNum(p.faab_suggested_bid)}</strong></td>
                      <td class="text-right">
                        <div class="row" style="justify-content:flex-end;gap:4px;flex-wrap:nowrap">
                          <button class="btn btn-primary btn-xs" type="button" data-claim="${esc(p.player_id)}">Claim</button>
                          <button class="btn ${compareSet.has(p.player_id) ? "btn-ai" : "btn-ghost"} btn-xs" type="button" data-compare="${esc(p.player_id)}" title="Compare">${compareSet.has(p.player_id) ? "✓" : "⇄"}</button>
                          <button class="btn btn-ai btn-xs" type="button" data-ask="Scout waiver player ${esc(p.name)} (${esc(p.player_id)}) for my Week 9 roster. Should I claim them and for how much FAAB?">Ask</button>
                        </div>
                      </td>
                    </tr>`;
                    })
                    .join("")
                : `<tr><td colspan="10" class="empty-state">No waiver players match your current filters.</td></tr>`
            }
          </tbody>
        </table>
      </div>
    </section>
  </div>`;
}

/* ==========================================================================
   4. TRADE CENTER & TRADE FINDER
   ========================================================================== */

export function renderTrades(state) {
  const { data, ui, playerIndex } = state;
  const meta = data.meta;
  const userTeam = data.teams.find((t) => t.team_id === meta.user_team_id) || data.teams[0];
  const rivals = data.teams.filter((t) => t.team_id !== userTeam.team_id);
  const partner = rivals.find((t) => t.team_id === ui.trade.partnerId) || rivals[0];
  const fmt = ui.trade.format;
  const giveSet = new Set(ui.trade.giveIds);
  const recvSet = new Set(ui.trade.receiveIds);
  const untouchables = new Set(data.preferences.untouchables || []);
  const valKey = fmt === "2qb_ppr" ? "value_2qb_ppr" : "value_1qb_ppr";

  const renderPickList = (team, pickedSet, side) => {
    const posF = ui.trade.posFilter;
    const rows = team.players
      .filter((p) => posF === "ALL" || p.position === posF)
      .sort((a, b) => (b.valuation?.[valKey] || 0) - (a.valuation?.[valKey] || 0));
    return rows
      .map((p) => {
        const picked = pickedSet.has(p.player_id);
        const cls = picked ? (side === "give" ? "picked-give" : "picked-recv") : "";
        return `<button class="trade-pick-row ${cls}" type="button" data-trade-toggle="${side}:${esc(p.player_id)}">
          <div class="row" style="gap:8px;min-width:0;flex-wrap:nowrap">
            ${playerAvatar(p, data.franchises, { size: "sm" })}
            <div style="min-width:0">
              <div class="truncate" style="font-weight:600;font-size:12.2px">
                ${esc(p.name)} ${statusBadge(p)}
                ${side === "give" && untouchables.has(p.player_id) ? `<span class="badge" style="background:rgba(192,132,252,0.16);color:#d8b4fe;font-size:8.5px">KEEP</span>` : ""}
              </div>
              <div class="dim" style="font-size:10.5px">${esc(p.position)} · ${esc(p.nfl_team)} · ${esc(p.valuation?.positional_rank || "")} · ${fmtNum(p.projected_points_week, 1)} proj</div>
            </div>
          </div>
          <div class="text-right" style="flex-shrink:0">
            <div class="num" style="font-weight:800;font-size:12.5px">${fmtNum(p.valuation?.[valKey] ?? p.trade_value)}</div>
            <div style="font-size:10px;color:${picked ? (side === "give" ? "var(--danger)" : "var(--ok)") : "var(--text-3)"}">${picked ? (side === "give" ? "✓ SENDING" : "✓ GETTING") : "T" + (p.valuation?.tier ?? "?")}</div>
          </div>
        </button>`;
      })
      .join("");
  };

  const ev = ui.trade.evalResult;
  const val = ev?.valuation?.status === "ok" ? ev.valuation : null;
  const pol = ev?.policy || null;
  const hasLopsidedBlock = (pol?.violations || []).some((v) => v.code === "EXTREMELY_LOPSIDED_TRADE");

  const centerHtml =
    ui.trade.giveIds.length === 0 || ui.trade.receiveIds.length === 0
      ? `<div class="empty-state" style="padding:26px 10px">
          <div style="font-size:24px;margin-bottom:6px">⚖️</div>
          <strong>Select at least 1 player on each side</strong>
          <div class="dim" style="margin-top:4px;font-size:11.5px">Or click <em>Load in Builder</em> on any suggested deal above for instant fairness, 2-for-1 consolidation math, and policy checks.</div>
        </div>`
      : ui.trade.loading
        ? `<div class="loading-state" style="padding:36px 10px"><div class="spinner"></div><span>Calculating value &amp; policy…</span></div>`
        : val
          ? `
            <div class="verdict-pill verdict-${esc(val.verdict)}">${esc(verdictLabel(val.verdict))}</div>
            ${fairnessGaugeSvg(val.delta_pct, val.fairness_score)}
            <div class="val-compare-box">
              <div class="vcb-side">
                <span class="sug-side-lbl">You Give (Adj.)</span>
                <span class="vcb-num text-danger">${fmtNum(val.give.adjusted_value)}</span>
                <span class="dim num" style="font-size:10px">Raw ${fmtNum(val.give.raw_value)}${val.give.roster_spot_adjustment || val.give.stud_premium_adjustment ? ` · +${fmtNum(val.give.roster_spot_adjustment + val.give.stud_premium_adjustment)} adj` : ""}</span>
              </div>
              <div class="vcb-side text-right">
                <span class="sug-side-lbl">You Get (Adj.)</span>
                <span class="vcb-num text-ok">${fmtNum(val.receive.adjusted_value)}</span>
                <span class="dim num" style="font-size:10px">Raw ${fmtNum(val.receive.raw_value)}${val.receive.roster_spot_adjustment || val.receive.stud_premium_adjustment ? ` · +${fmtNum(val.receive.roster_spot_adjustment + val.receive.stud_premium_adjustment)} adj` : ""}</span>
              </div>
            </div>
            <div class="row" style="justify-content:space-between;font-size:12px;padding:0 2px">
              <span class="muted">Net Delta</span>
              <strong class="num ${val.adjusted_delta >= 0 ? "text-ok" : "text-danger"}">${fmtSigned(val.adjusted_delta)} (${fmtSigned(val.delta_pct, 1)}%)</strong>
            </div>
            <div class="row" style="justify-content:space-between;font-size:12px;padding:0 2px">
              <span class="muted">Post-Trade Active Roster</span>
              <strong class="num ${val.positional_impact.roster_legal_after ? "text-ok" : "text-danger"}">${val.positional_impact.active_roster_after}/${val.positional_impact.max_active_roster} ${val.positional_impact.roster_legal_after ? "✓ Legal" : "✕ Illegal"}</strong>
            </div>
            ${
              pol && !pol.allowed
                ? `<div class="policy-box block">
                    <strong>Blocked by Roster Policy</strong>
                    ${pol.violations.map((v) => `<div>• ${esc(v.message)}</div>`).join("")}
                  </div>`
                : pol && pol.warnings?.length
                  ? `<div class="policy-box warn">
                      ${pol.warnings.map((w) => `<div>⚠ ${esc(w.message)}</div>`).join("")}
                    </div>`
                  : `<div class="policy-box ok">✓ Passes deterministic roster-legality &amp; fairness checks.</div>`
            }
            ${
              hasLopsidedBlock || ui.trade.ackLopsided
                ? `<label class="toggle-chip ${ui.trade.ackLopsided ? "on" : ""}" style="font-size:11px">
                    <input id="trade-ack-lopsided" type="checkbox" ${ui.trade.ackLopsided ? "checked" : ""} />
                    Acknowledge extreme overpay (still requires HITL)
                  </label>`
                : ""
            }
            <div class="stack" style="gap:6px">
              <button id="trade-stage-btn" class="btn btn-primary btn-block" type="button" ${pol && !pol.allowed ? "disabled" : ""}>🛡️ Stage Proposal (HITL Gate)</button>
              <button class="btn btn-ai btn-block btn-sm" type="button" data-ask="Evaluate a ${fmt === "2qb_ppr" ? "2QB" : "1QB"} PPR trade where ${esc(userTeam.team_id)} gives ${esc(ui.trade.giveIds.map((id) => `${playerIndex[id]?.name || id} (${id})`).join(" + "))} to ${esc(partner.team_id)} for ${esc(ui.trade.receiveIds.map((id) => `${playerIndex[id]?.name || id} (${id})`).join(" + "))}. Include roster fit, injuries, playoff SOS, and any better counter-offers.">Deep-Dive with Trade Agent</button>
              <button id="trade-clear-btn" class="btn btn-ghost btn-xs btn-block" type="button">Clear Selection</button>
            </div>
          `
          : `<div class="policy-box block">${esc(ev?.valuation?.error_message || "Could not evaluate trade.")}</div>`;

  const sugs = ui.trade.suggestions || [];

  return `<div class="view-wrap">
    <!-- Auto-Suggested Potential Trades -->
    <section class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title">🤝 Trade Finder — Suggested Deals</h2>
          <div class="card-sub">Scanned all 9 rival rosters for balanced, roster-legal surplus-vs-need fits (respecting your GM DNA untouchables).</div>
        </div>
        <div class="row">
          <div class="seg">
            <button type="button" class="${fmt === "1qb_ppr" ? "active" : ""}" data-tfmt="1qb_ppr">1QB PPR</button>
            <button type="button" class="${fmt === "2qb_ppr" ? "active" : ""}" data-tfmt="2qb_ppr">2QB PPR</button>
          </div>
          <button id="refresh-sugs-btn" class="btn btn-ghost btn-xs" type="button">↻ Refresh</button>
        </div>
      </div>
      ${
        sugs.length
          ? `<div class="sug-grid">${sugs
              .map((s) => {
                const gPlayers = s.give_player_ids.map((id) => playerIndex[id]).filter(Boolean);
                const rPlayers = s.receive_player_ids.map((id) => playerIndex[id]).filter(Boolean);
                return `<div class="sug-card">
                  <div class="row" style="justify-content:space-between">
                    <span class="badge" style="background:var(--accent-soft);color:var(--accent-2)">${esc(s.angle)}</span>
                    <span class="mono" style="font-size:10.5px;color:${s.adjusted_delta >= 0 ? "var(--ok)" : "var(--warn)"}">${fmtSigned(s.adjusted_delta)} (${s.fairness_score}/100)</span>
                  </div>
                  <div class="dim" style="font-size:10.5px">with <strong style="color:var(--text-1)">${esc(s.partner_team_name)}</strong> (${esc(s.partner_record)})</div>
                  <div class="sug-sides">
                    <div class="sug-side">
                      <span class="sug-side-lbl">Give</span>
                      ${gPlayers.map((p) => `<div class="sug-p">${playerAvatar(p, data.franchises, { size: "sm", showDot: false })}<span class="truncate">${esc(p.name)}</span></div>`).join("")}
                    </div>
                    <span class="dim" style="font-size:13px">⇄</span>
                    <div class="sug-side">
                      <span class="sug-side-lbl">Get</span>
                      ${rPlayers.map((p) => `<div class="sug-p">${playerAvatar(p, data.franchises, { size: "sm", showDot: false })}<span class="truncate">${esc(p.name)}</span></div>`).join("")}
                    </div>
                  </div>
                  <div class="row" style="margin-top:auto;gap:6px">
                    <button class="btn btn-primary btn-xs" style="flex:1" type="button" data-load-sug="${esc(s.id)}">Load in Builder</button>
                    <button class="btn btn-ai btn-xs" type="button" data-ask="Evaluate this suggested trade with ${esc(s.partner_team_id)}: give ${esc(s.give_player_ids.join(", "))} for ${esc(s.receive_player_ids.join(", "))}.">Ask AI</button>
                  </div>
                </div>`;
              })
              .join("")}</div>`
          : `<div class="empty-state">Loading trade suggestions…</div>`
      }
    </section>

    <!-- Interactive Trade Builder -->
    <div class="toolbar">
      <div class="row">
        <strong style="font-size:13.5px">Interactive Trade Builder</strong>
        <span class="dim" style="font-size:11.5px">Includes replacement-level (${fmtNum(meta.replacement_level_value)}) + 10% stud premium on uneven deals</span>
      </div>
      <div class="seg">
        ${["ALL", "QB", "RB", "WR", "TE"].map((pos) => `<button type="button" class="${ui.trade.posFilter === pos ? "active" : ""}" data-tpos="${pos}">${pos}</button>`).join("")}
      </div>
    </div>

    <div class="trade-builder">
      <div class="trade-col">
        <div class="trade-col-head">
          <div class="row" style="justify-content:space-between">
            <strong>You Send · ${esc(userTeam.team_name)}</strong>
            <span class="badge st-OUT">${ui.trade.giveIds.length} selected</span>
          </div>
        </div>
        <div class="trade-roster-list">${renderPickList(userTeam, giveSet, "give")}</div>
      </div>

      <div class="trade-center-panel">${centerHtml}</div>

      <div class="trade-col">
        <div class="trade-col-head">
          <div class="row" style="justify-content:space-between">
            <strong>You Receive</strong>
            <span class="badge st-ACTIVE">${ui.trade.receiveIds.length} selected</span>
          </div>
          <select id="trade-partner-select" class="select" aria-label="Trade partner team">
            ${rivals.map((t) => `<option value="${esc(t.team_id)}" ${t.team_id === partner.team_id ? "selected" : ""}>${esc(t.team_name)} (${esc(t.record)} · ${t.active_count}/${meta.roster_settings.max_active_roster})</option>`).join("")}
          </select>
        </div>
        <div class="trade-roster-list">${renderPickList(partner, recvSet, "recv")}</div>
      </div>
    </div>
  </div>`;
}

/* ==========================================================================
   5. RANKINGS, TIERS & LEAGUE POWER RANKINGS
   ========================================================================== */

export function renderRankings(state) {
  const { data, ui, allPlayers } = state;
  const meta = data.meta;
  const r = ui.rankFilter;
  const watchlist = new Set(data.preferences.watchlist || []);
  const compareSet = new Set(ui.compareIds);
  const teamNames = Object.fromEntries(data.teams.map((t) => [t.team_id, t.team_name]));

  if (r.tab === "league") {
    const sorted = [...data.teams].sort((a, b) => a.power_rank - b.power_rank);
    const rankCls = (rk) => (rk <= 2 ? "dvp-SMASH" : rk <= 4 ? "dvp-FAVORABLE" : rk <= 6 ? "dvp-NEUTRAL" : rk <= 8 ? "dvp-TOUGH" : "dvp-BRUTAL");
    return `<div class="view-wrap">
      <div class="toolbar">
        <div class="seg">
          <button type="button" data-rtab="players">Player Rankings &amp; Tiers</button>
          <button type="button" class="active" data-rtab="league">Standings &amp; Power Rankings</button>
        </div>
        <span class="dim" style="font-size:11.5px">Power Score = 40% PF + 35% Roster Trade Value + 25% Win %</span>
      </div>

      <section class="card card-flush">
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>Pwr</th>
                <th>Team</th>
                <th>Record</th>
                <th>PF / PA</th>
                <th>Streak</th>
                <th>PO Odds</th>
                <th>Wk 9 Proj</th>
                <th>FAAB</th>
                <th>Roster Value</th>
                <th>Power</th>
              </tr>
            </thead>
            <tbody>
              ${sorted
                .map((t) => {
                  const isMe = t.team_id === meta.user_team_id;
                  return `<tr class="${isMe ? "row-user" : ""}">
                    <td class="mono"><strong>#${t.power_rank}</strong></td>
                    <td>
                      <button class="player-link" type="button" data-view-team="${esc(t.team_id)}">${esc(t.team_name)} ${isMe ? `<span class="badge st-ACTIVE">YOU</span>` : ""}</button>
                      <div class="dim" style="font-size:10.5px">Standings ${fmtOrdinal(t.standing_rank)} · ${esc(t.team_id)}</div>
                    </td>
                    <td class="num"><strong>${esc(t.record)}</strong></td>
                    <td class="num">${fmtNum(t.points_for, 1)} <span class="dim">/ ${fmtNum(t.points_against, 1)}</span></td>
                    <td><span class="badge ${String(t.streak).startsWith("W") ? "st-ACTIVE" : "st-OUT"}">${esc(t.streak)}</span></td>
                    <td class="num">${t.playoff_odds_pct ?? "—"}%</td>
                    <td class="num"><strong>${fmtNum(t.projected_starters_total, 1)}</strong></td>
                    <td class="num">$${t.faab_remaining}</td>
                    <td class="num">${fmtNum(t.total_trade_value)}</td>
                    <td class="num"><strong class="text-ok">${fmtNum(t.power_score, 1)}</strong></td>
                  </tr>`;
                })
                .join("")}
            </tbody>
          </table>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">🧩 10-Team Positional Strength Matrix</h2>
            <div class="card-sub">League rank by total positional trade value (#1 = strongest). Spot rival surpluses &amp; needs for trades.</div>
          </div>
        </div>
        <div class="table-wrap">
          <table class="heatmap-table">
            <thead>
              <tr>
                <th style="text-align:left">Team</th>
                ${["QB", "RB", "WR", "TE", "K", "DEF"].map((p) => `<th>${p}</th>`).join("")}
              </tr>
            </thead>
            <tbody>
              ${sorted
                .map(
                  (t) => `<tr>
                  <td class="hm-name">${esc(t.team_name)} ${t.team_id === meta.user_team_id ? "★" : ""}</td>
                  ${["QB", "RB", "WR", "TE", "K", "DEF"]
                    .map((pos) => {
                      const rk = t.position_ranks[pos];
                      const v = t.position_values[pos] || 0;
                      return `<td><div class="hm-cell ${rankCls(rk)}">#${rk}<div style="font-size:8.5px;opacity:0.8">${fmtNum(v)}</div></div></td>`;
                    })
                    .join("")}
                </tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
      </section>
    </div>`;
  }

  // Player Rankings & Tiers
  const valKey = r.format === "2qb_ppr" ? "value_2qb_ppr" : "value_1qb_ppr";
  const risers = [...allPlayers].sort((a, b) => (b.valuation?.trend_30d || 0) - (a.valuation?.trend_30d || 0)).slice(0, 4);
  const fallers = [...allPlayers].sort((a, b) => (a.valuation?.trend_30d || 0) - (b.valuation?.trend_30d || 0)).slice(0, 4);

  const q = (r.search || "").trim().toLowerCase();
  let list = [...allPlayers];
  if (r.pos === "FLEX") list = list.filter((p) => FLEX_POS.has(p.position));
  else if (r.pos !== "ALL") list = list.filter((p) => p.position === r.pos);
  if (r.scope === "mine") list = list.filter((p) => p.owner_team_id === meta.user_team_id);
  else if (r.scope === "fa") list = list.filter((p) => !p.owner_team_id);
  else if (r.scope === "watch") list = list.filter((p) => watchlist.has(p.player_id));
  if (q) list = list.filter((p) => p.name.toLowerCase().includes(q) || p.nfl_team.toLowerCase().includes(q));

  const sorters = {
    value: (a, b) => (b.valuation?.[valKey] || 0) - (a.valuation?.[valKey] || 0),
    proj: (a, b) => b.projected_points_week - a.projected_points_week,
    ppg: (a, b) => b.season_avg_ppg - a.season_avg_ppg,
    playoff_sos: (a, b) => (b.insight?.playoff_sos_avg || 0) - (a.insight?.playoff_sos_avg || 0),
    ros_sos: (a, b) => (b.insight?.ros_sos_avg || 0) - (a.insight?.ros_sos_avg || 0),
  };
  list.sort(sorters[r.sort] || sorters.value);

  let lastTier = null;
  const rowsHtml = list
    .slice(0, 80)
    .map((p, idx) => {
      const tier = p.valuation?.tier ?? 6;
      let tierBanner = "";
      if (r.sort === "value" && tier !== lastTier) {
        lastTier = tier;
        tierBanner = `<tr class="section-row"><td colspan="9">Tier ${tier}</td></tr>`;
      }
      const ownerLbl = !p.owner_team_id
        ? `<span class="badge st-ACTIVE">FA</span>`
        : p.owner_team_id === meta.user_team_id
          ? `<span class="badge" style="background:var(--accent-soft);color:var(--accent-2)">MY TEAM</span>`
          : `<span class="dim" style="font-size:11px">${esc(teamNames[p.owner_team_id] || p.owner_team_id)}</span>`;
      const sosTag = p.insight?.sos_tag;
      return `${tierBanner}<tr class="${p.owner_team_id === meta.user_team_id ? "row-user" : ""}">
        <td class="mono dim">${idx + 1}</td>
        <td>${playerCellHtml(p, data.franchises, { showSlot: true })}</td>
        <td>${ownerLbl}</td>
        <td>${dvpBadge(p.matchup, { compact: true })}</td>
        <td class="num"><strong>${fmtNum(p.projected_points_week, 1)}</strong></td>
        <td class="num">${fmtNum(p.season_avg_ppg, 1)}</td>
        <td>
          <span class="badge dvp-${esc(p.insight?.playoff_sos_grade || "NEUTRAL")}">${fmtNum(p.insight?.playoff_sos_avg, 1)}</span>
          ${sosTag === "BUY_LOW_SOS" ? `<span class="dim" style="font-size:9.5px;color:var(--ok)"> BUY</span>` : sosTag === "SELL_HIGH_SOS" ? `<span class="dim" style="font-size:9.5px;color:var(--danger)"> HARD</span>` : ""}
        </td>
        <td class="num">
          <strong>${fmtNum(p.valuation?.[valKey] ?? p.trade_value)}</strong>
          <div>${trendHtml(p.valuation?.trend_30d)}</div>
        </td>
        <td class="text-right">
          <button class="btn ${compareSet.has(p.player_id) ? "btn-ai" : "btn-ghost"} btn-xs" type="button" data-compare="${esc(p.player_id)}">${compareSet.has(p.player_id) ? "✓ Comparing" : "+ Compare"}</button>
        </td>
      </tr>`;
    })
    .join("");

  const moverCard = (title, items) => `<div class="card">
    <div class="card-title" style="margin-bottom:8px;font-size:12.5px">${title}</div>
    <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px">
      ${items
        .map(
          (p) => `<button class="trade-pick-row" type="button" data-open-player="${esc(p.player_id)}" style="padding:6px 8px">
          <div class="row" style="gap:7px;min-width:0;flex-wrap:nowrap">
            ${playerAvatar(p, data.franchises, { size: "sm", showDot: false })}
            <div class="truncate" style="font-size:11.5px;font-weight:600">${esc(p.name)}<div class="dim" style="font-size:10px">${esc(p.position)} · ${esc(p.nfl_team)}</div></div>
          </div>
          ${trendHtml(p.valuation?.trend_30d)}
        </button>`
        )
        .join("")}
    </div>
  </div>`;

  return `<div class="view-wrap">
    <div class="toolbar">
      <div class="seg">
        <button type="button" class="active" data-rtab="players">Player Rankings &amp; Tiers</button>
        <button type="button" data-rtab="league">Standings &amp; Power Rankings</button>
      </div>
      <div class="row">
        <div class="seg">
          <button type="button" class="${r.format === "1qb_ppr" ? "active" : ""}" data-rfmt="1qb_ppr">1QB</button>
          <button type="button" class="${r.format === "2qb_ppr" ? "active" : ""}" data-rfmt="2qb_ppr">2QB</button>
        </div>
        ${ui.compareIds.length >= 2 ? `<button class="btn btn-primary btn-sm" type="button" data-open-compare="1">Compare (${ui.compareIds.length})</button>` : ""}
      </div>
    </div>

    <div class="grid-2-eq">
      ${moverCard("📈 30-Day Risers", risers)}
      ${moverCard("📉 30-Day Fallers", fallers)}
    </div>

    <div class="toolbar">
      <div class="row">
        <input id="rank-search" class="input" type="search" placeholder="Search 151 players…" value="${esc(r.search)}" style="width:185px" />
        <div class="seg">
          ${["ALL", "QB", "RB", "WR", "TE", "FLEX", "K", "DEF"].map((pos) => `<button type="button" class="${r.pos === pos ? "active" : ""}" data-rpos="${pos}">${pos}</button>`).join("")}
        </div>
        <div class="seg">
          ${[
            ["all", "All"],
            ["mine", "My Team"],
            ["fa", "Free Agents"],
            ["watch", "Watchlist"],
          ]
            .map(([k, lbl]) => `<button type="button" class="${r.scope === k ? "active" : ""}" data-rscope="${k}">${lbl}</button>`)
            .join("")}
        </div>
      </div>
      <select id="rank-sort" class="select">
        <option value="value" ${r.sort === "value" ? "selected" : ""}>Sort: Trade Value (Tiers)</option>
        <option value="proj" ${r.sort === "proj" ? "selected" : ""}>Sort: Wk 9 Projection</option>
        <option value="ppg" ${r.sort === "ppg" ? "selected" : ""}>Sort: Season PPG</option>
        <option value="playoff_sos" ${r.sort === "playoff_sos" ? "selected" : ""}>Sort: Playoff SOS (W15–17)</option>
        <option value="ros_sos" ${r.sort === "ros_sos" ? "selected" : ""}>Sort: ROS SOS (W10–17)</option>
      </select>
    </div>

    <section class="card card-flush">
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>#</th>
              <th>Player</th>
              <th>Owner</th>
              <th>Wk 9</th>
              <th>Proj</th>
              <th>PPG</th>
              <th>PO SOS</th>
              <th>Value (30d)</th>
              <th class="text-right">Compare</th>
            </tr>
          </thead>
          <tbody>${rowsHtml || `<tr><td colspan="9" class="empty-state">No players match these filters.</td></tr>`}</tbody>
        </table>
      </div>
    </section>
  </div>`;
}

/* ==========================================================================
   6. NEWS, INJURY & WEATHER HUB
   ========================================================================== */

export function renderIntel(state) {
  const { data, ui, playerIndex } = state;
  const meta = data.meta;
  const userTeam = data.teams.find((t) => t.team_id === meta.user_team_id) || data.teams[0];
  const myIds = new Set(userTeam.players.map((p) => p.player_id));
  const waiverIds = new Set(data.waiver_pool.map((p) => p.player_id));
  const watchlist = new Set(data.preferences.watchlist || []);
  const nf = ui.newsFilter;

  let news = [...data.news];
  if (nf.scope === "mine") news = news.filter((n) => (n.player_ids || []).some((id) => myIds.has(id)));
  else if (nf.scope === "waivers") news = news.filter((n) => (n.player_ids || []).some((id) => waiverIds.has(id)));
  else if (nf.scope === "watch") news = news.filter((n) => (n.player_ids || []).some((id) => watchlist.has(id)));
  if (nf.tag !== "ALL") news = news.filter((n) => n.tag === nf.tag);

  const gameById = Object.fromEntries((data.week9_games || []).map((g) => [g.game_id, g]));

  return `<div class="view-wrap">
    <!-- Week 9 Slate & Weather Board -->
    <section>
      <div class="card-head" style="margin-bottom:10px">
        <div>
          <h2 class="card-title">🌦️ Week ${meta.current_week} Game Slate &amp; Weather Board</h2>
          <div class="card-sub">Bye teams: ${data.bye_teams.map((b) => `<span class="badge st-BYE" style="margin-left:3px">${esc(b)}</span>`).join("")}</div>
        </div>
      </div>
      <div class="wx-grid">
        ${data.weather_reports
          .map((wx) => {
            const g = gameById[wx.game_id] || {};
            const myInGame = userTeam.players.filter((p) => p.nfl_team === wx.home_team || p.nfl_team === wx.away_team);
            return `<div class="wx-card ${esc(wx.risk_level)}">
              <div class="row" style="justify-content:space-between">
                <div class="row" style="gap:6px;font-weight:800;font-size:13.5px">
                  ${franchiseCrestSvg(data.franchises, wx.away_team, 20)} ${esc(wx.away_team)}
                  <span class="dim">@</span>
                  ${franchiseCrestSvg(data.franchises, wx.home_team, 20)} ${esc(wx.home_team)}
                </div>
                <span class="badge wx-${esc(wx.risk_level)}">${weatherIcon(wx)} ${esc(wx.risk_level)}</span>
              </div>
              <div class="row" style="justify-content:space-between;font-size:11px;color:var(--text-2)">
                <span>${esc(g.kickoff || "Sunday")} · ${esc(g.stadium || wx.venue_type)}</span>
                ${g.over_under ? `<span class="mono">${esc(g.spread_label)} · O/U ${g.over_under}</span>` : ""}
              </div>
              <div class="wx-stats">
                <div><div class="wx-stat-v">${wx.temp_f}°F</div><div class="wx-stat-l">Temp</div></div>
                <div><div class="wx-stat-v">${wx.wind_mph} mph</div><div class="wx-stat-l">Wind</div></div>
                <div><div class="wx-stat-v">${wx.precip_prob_pct}%</div><div class="wx-stat-l">Precip</div></div>
              </div>
              <div style="font-size:11.5px;color:var(--text-1)"><strong>${esc(wx.conditions)}.</strong> <span class="muted">${esc(wx.fantasy_impact)}</span></div>
              ${
                myInGame.length
                  ? `<div class="row" style="gap:4px;margin-top:auto">
                      <span class="dim" style="font-size:10px">Yours:</span>
                      ${myInGame.map((p) => `<button class="badge" style="background:var(--accent-soft);color:var(--accent-2);border:none;cursor:pointer" data-open-player="${esc(p.player_id)}">${esc(p.name.split(" ").slice(-1)[0])} (${esc(p.roster_slot)})</button>`).join("")}
                    </div>`
                  : `<div class="dim" style="font-size:10.5px;margin-top:auto">No players from your roster</div>`
              }
            </div>`;
          })
          .join("")}
      </div>
    </section>

    <div class="grid-2">
      <!-- News Wire -->
      <section class="card">
        <div class="card-head">
          <h2 class="card-title">📰 Synthetic Beat-Writer News Wire</h2>
          <div class="seg">
            ${[
              ["all", "All"],
              ["mine", "My Roster"],
              ["waivers", "Waivers"],
              ["watch", "Watchlist"],
            ]
              .map(([k, lbl]) => `<button type="button" class="${nf.scope === k ? "active" : ""}" data-nscope="${k}">${lbl}</button>`)
              .join("")}
          </div>
        </div>
        <div class="row" style="margin-bottom:10px">
          <div class="seg">
            ${["ALL", "INJURY", "WAIVER", "WEATHER", "ROLE_CHANGE", "TRADE_BUZZ", "BYE"]
              .map((t) => `<button type="button" class="${nf.tag === t ? "active" : ""}" data-ntag="${t}">${t.replace("_", " ")}</button>`)
              .join("")}
          </div>
        </div>
        <div class="stack" style="gap:9px">
          ${
            news.length
              ? news
                  .map(
                    (n) => `<article class="news-card impact-${esc(n.impact)}">
                    <div class="row" style="justify-content:space-between;font-size:10.5px">
                      <div class="row" style="gap:6px">
                        <span class="badge" style="background:var(--bg-4);color:var(--accent-2)">${esc(n.tag.replace("_", " "))}</span>
                        <span class="dim">${esc(n.source)}</span>
                      </div>
                      <span class="dim">${esc(fmtTime(n.timestamp))}</span>
                    </div>
                    <div class="news-headline">${esc(n.headline)}</div>
                    <div class="news-summary">${esc(n.summary)}</div>
                    <div class="row" style="justify-content:space-between;margin-top:2px">
                      <div class="row" style="gap:4px">
                        ${(n.player_ids || [])
                          .map((id) => playerIndex[id])
                          .filter(Boolean)
                          .map((p) => `<button class="badge" style="background:var(--bg-1);color:var(--text-1);border:1px solid var(--border);cursor:pointer" data-open-player="${esc(p.player_id)}">${esc(p.name)}</button>`)
                          .join("")}
                      </div>
                      <button class="btn btn-ai btn-xs" type="button" data-ask="${esc(n.suggested_prompt || `How does this news affect my team: ${n.headline}`)}">Ask Scout</button>
                    </div>
                  </article>`
                  )
                  .join("")
              : `<div class="empty-state">No news items match this filter.</div>`
          }
        </div>
      </section>

      <!-- Injury Tracker -->
      <section class="card card-flush" style="align-self:start">
        <div class="card-head">
          <div>
            <h2 class="card-title">🏥 Injury &amp; IR Eligibility Tracker</h2>
            <div class="card-sub">Only <strong>IR</strong> and <strong>PUP</strong> qualify for an IR slot.</div>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>Player</th>
                <th>Status</th>
                <th>Prac</th>
                <th>Est. Ret</th>
                <th>IR?</th>
              </tr>
            </thead>
            <tbody>
              ${data.injuries
                .map((inj) => {
                  const p = playerIndex[inj.player_id];
                  const isMine = myIds.has(inj.player_id);
                  const pracCls = inj.practice_status === "FP" ? "st-ACTIVE" : inj.practice_status === "LP" ? "st-QUESTIONABLE" : "st-OUT";
                  return `<tr class="${isMine ? "row-user" : ""}" title="${esc(inj.notes)}">
                    <td>
                      <button class="player-link" style="font-size:12px" data-open-player="${esc(inj.player_id)}">${esc(inj.player_name)}</button>
                      <div class="dim" style="font-size:10.5px">${esc(inj.position)} · ${esc(inj.nfl_team)} · ${esc(inj.injury_type)}${!p?.owner_team_id ? " · FA" : isMine ? " · YOU" : ""}</div>
                    </td>
                    <td><span class="badge st-${esc(inj.status)}">${esc(inj.status)}</span></td>
                    <td><span class="badge ${pracCls}">${esc(inj.practice_status)}</span></td>
                    <td class="mono" style="font-size:11px">${inj.estimated_return_week ? `Wk ${inj.estimated_return_week}` : "2027"}</td>
                    <td>${inj.ir_eligible ? `<span class="badge st-ACTIVE">YES</span>` : `<span class="badge" style="background:var(--bg-3);color:var(--text-3)">NO</span>`}</td>
                  </tr>`;
                })
                .join("")}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  </div>`;
}
