/**
 * Hybrid player avatar & synthetic franchise crest renderer.
 *
 * - Uses AI-generated studio portraits (/static/avatars/<player_id>.jpg) for
 *   featured stars (or Sleeper CDN thumbnails in DATA_MODE=sleeper).
 * - Renders a cohesive, deterministic SVG jersey-portrait (or armored shield
 *   crest for DEF) behind every image and for all remaining synthetic players.
 */

import { esc } from "./utils.js";

const FALLBACK_FRANCHISE = {
  code: "FA",
  name: "Free Agent",
  primary: "#334155",
  secondary: "#111827",
  accent: "#94A3B8",
};

const SKIN_TONES = ["#5C3A28", "#7A4E35", "#9C6B4E", "#B9896B", "#D2A689", "#E0B99E"];

function hashStr(s) {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return Math.abs(h);
}

export function getFranchise(franchises, code) {
  return (franchises && franchises[code]) || { ...FALLBACK_FRANCHISE, code: code || "FA" };
}

export function franchiseCrestSvg(franchises, code, size = 18) {
  const f = getFranchise(franchises, code);
  const gid = `cr_${esc(f.code)}_${size}`;
  return `<svg class="crest-inline" width="${size}" height="${size}" viewBox="0 0 32 32" fill="none" aria-hidden="true">
    <defs>
      <linearGradient id="${gid}" x1="4" y1="2" x2="28" y2="30" gradientUnits="userSpaceOnUse">
        <stop stop-color="${esc(f.primary)}"/>
        <stop offset="1" stop-color="${esc(f.secondary)}"/>
      </linearGradient>
    </defs>
    <path d="M16 2.5 27.5 6.8v8.4c0 6.8-4.8 11.7-11.5 14.3C9.3 26.9 4.5 22 4.5 15.2V6.8L16 2.5Z" fill="url(#${gid})" stroke="${esc(f.accent)}" stroke-width="1.8"/>
    <path d="M9.5 10.5 16 14l6.5-3.5" stroke="${esc(f.accent)}" stroke-width="1.4" stroke-opacity="0.7"/>
    <text x="16" y="21.5" text-anchor="middle" fill="#F8FAFC" font-size="8.2" font-weight="800" font-family="Inter,sans-serif" letter-spacing="0.4">${esc((f.code || "").slice(0, 3))}</text>
  </svg>`;
}

function jerseyAvatarSvg(player, franchise) {
  const pid = player.player_id || player.name || "p";
  const h = hashStr(pid);
  const uid = `av_${h.toString(36)}`;
  const isDef = player.position === "DEF";

  if (isDef) {
    return `<svg class="av-svg" viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <defs>
        <radialGradient id="${uid}_bg" cx="50%" cy="35%" r="70%">
          <stop stop-color="${esc(franchise.primary)}" stop-opacity="0.65"/>
          <stop offset="1" stop-color="#0B101B"/>
        </radialGradient>
        <linearGradient id="${uid}_sh" x1="12" y1="8" x2="52" y2="56" gradientUnits="userSpaceOnUse">
          <stop stop-color="${esc(franchise.primary)}"/>
          <stop offset="1" stop-color="${esc(franchise.secondary)}"/>
        </linearGradient>
      </defs>
      <rect width="64" height="64" fill="url(#${uid}_bg)"/>
      <path d="M32 9 51 16v14c0 11.2-7.8 19.3-19 24-11.2-4.7-19-12.8-19-24V16L32 9Z" fill="url(#${uid}_sh)" stroke="${esc(franchise.accent)}" stroke-width="2.4"/>
      <path d="M21 23 32 29 43 23" stroke="${esc(franchise.accent)}" stroke-width="2" stroke-linecap="round"/>
      <text x="32" y="42" text-anchor="middle" fill="#F8FAFC" font-size="12" font-weight="800" font-family="Inter,sans-serif" letter-spacing="0.8">${esc(franchise.code)}</text>
    </svg>`;
  }

  const jersey = player.insight?.jersey_number ?? ((h % 88) + 1);
  const initials = (player.name || "??")
    .split(/\s+/)
    .slice(0, 2)
    .map((s) => s[0] || "")
    .join("")
    .toUpperCase();
  const skin = SKIN_TONES[h % SKIN_TONES.length];

  return `<svg class="av-svg" viewBox="0 0 64 64" fill="none" aria-hidden="true">
    <defs>
      <radialGradient id="${uid}_bg" cx="50%" cy="28%" r="72%">
        <stop stop-color="${esc(franchise.accent)}" stop-opacity="0.28"/>
        <stop offset="0.65" stop-color="#111827"/>
        <stop offset="1" stop-color="#090D16"/>
      </radialGradient>
      <linearGradient id="${uid}_j" x1="10" y1="36" x2="54" y2="64" gradientUnits="userSpaceOnUse">
        <stop stop-color="${esc(franchise.primary)}"/>
        <stop offset="1" stop-color="${esc(franchise.secondary)}"/>
      </linearGradient>
    </defs>
    <rect width="64" height="64" fill="url(#${uid}_bg)"/>
    <!-- Stylized jersey & shoulder pads -->
    <path d="M4 64v-9c0-9 8.5-15.5 19-17.2L32 43l9-5.2C51.5 39.5 60 46 60 55v9H4Z" fill="url(#${uid}_j)" stroke="${esc(franchise.accent)}" stroke-width="1.2" stroke-opacity="0.6"/>
    <!-- Shoulder stripes -->
    <path d="M11 45.5 19 41.5M13 49 20.5 45" stroke="${esc(franchise.accent)}" stroke-width="2.2" stroke-linecap="round"/>
    <path d="M53 45.5 45 41.5M51 49 43.5 45" stroke="${esc(franchise.accent)}" stroke-width="2.2" stroke-linecap="round"/>
    <!-- Collar V -->
    <path d="M24 38l8 6 8-6" stroke="${esc(franchise.accent)}" stroke-width="2.2" stroke-linejoin="round"/>
    <!-- Stylized portrait medallion with initials -->
    <circle cx="32" cy="23" r="12" fill="${skin}" fill-opacity="0.22" stroke="${esc(franchise.accent)}" stroke-opacity="0.55" stroke-width="1.4"/>
    <text x="32" y="27.2" text-anchor="middle" fill="#F1F5F9" font-size="11.5" font-weight="800" font-family="Inter,sans-serif" letter-spacing="0.4">${esc(initials)}</text>
    <!-- Jersey number -->
    <text x="32" y="58.5" text-anchor="middle" fill="#FFFFFF" font-size="13.5" font-weight="800" font-family="JetBrains Mono,monospace">${esc(jersey)}</text>
  </svg>`;
}

export function playerAvatar(player, franchises, { size = "md", showDot = true } = {}) {
  const f = getFranchise(franchises, player.nfl_team);
  const img = player.avatar_url
    ? `<img src="${esc(player.avatar_url)}" alt="${esc(player.name)}" loading="lazy" onerror="this.style.display='none'" />`
    : "";
  const dotStatus =
    player.status && player.status !== "ACTIVE"
      ? player.status
      : player.on_bye_this_week
        ? "BYE"
        : null;
  const dot =
    showDot && dotStatus
      ? `<span class="avatar-status-dot ${esc(dotStatus)}" title="${esc(dotStatus)}"></span>`
      : "";
  return `<span class="avatar-wrap">
    <span class="avatar avatar-${esc(size)}" style="--av-ring:${esc(f.accent)}66">
      ${jerseyAvatarSvg(player, f)}
      ${img}
    </span>
    ${dot}
  </span>`;
}

export function weatherIcon(wx) {
  if (!wx) return "";
  if (wx.venue_type === "dome" || wx.venue_type === "retractable_closed") return "🏟️";
  const r = wx.risk_level;
  if (r === "SEVERE") return "❄️";
  if (r === "HIGH") return "🌧️";
  if (r === "MODERATE") return "💨";
  return "☀️";
}
