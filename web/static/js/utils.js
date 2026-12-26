/**
 * Shared formatting, XSS-safe escaping, lightweight Markdown, and API helpers.
 */

export function esc(value) {
  if (value === null || value === undefined) return "";
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export function fmtNum(n, digits = 0) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
  return Number(n).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function fmtSigned(n, digits = 0) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
  const v = Number(n);
  const sign = v > 0 ? "+" : "";
  return `${sign}${fmtNum(v, digits)}`;
}

export function fmtOrdinal(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return "—";
  const s = ["th", "st", "nd", "rd"];
  const m = v % 100;
  return v + (s[(m - 20) % 10] || s[m] || s[0]);
}

export function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

export function statusBadge(player) {
  if (player.on_bye_this_week && player.status === "ACTIVE") {
    return `<span class="badge st-BYE">BYE</span>`;
  }
  const st = player.status || "ACTIVE";
  if (st === "ACTIVE") return "";
  const short = st === "QUESTIONABLE" ? "Q" : st === "DOUBTFUL" ? "D" : st;
  return `<span class="badge st-${esc(st)}" title="${esc(st)}">${esc(short)}</span>`;
}

export function dvpBadge(matchup, { compact = false } = {}) {
  if (!matchup) return `<span class="dim">—</span>`;
  if (matchup.is_bye) return `<span class="badge st-BYE">BYE</span>`;
  const dvp = matchup.dvp;
  if (!dvp) return `<span class="muted">${esc(matchup.label)}</span>`;
  const title = `DvP #${dvp.rank}/16 (1=toughest, 16=easiest) · ${dvp.pts_allowed_avg} avg pts allowed · ${dvp.grade}`;
  if (compact) {
    return `<span class="badge dvp-${esc(dvp.grade)}" title="${esc(title)}">${esc(matchup.label)} · #${dvp.rank}</span>`;
  }
  return `<div style="display:flex;flex-direction:column;gap:2px;align-items:flex-start">
    <span style="font-weight:600;font-size:12px">${esc(matchup.label)}</span>
    <span class="badge dvp-${esc(dvp.grade)}" title="${esc(title)}">${esc(dvp.grade)} · #${dvp.rank}</span>
  </div>`;
}

export function trendHtml(delta) {
  const v = Number(delta || 0);
  if (v > 0) return `<span class="text-ok num" style="font-size:11px;font-weight:600">▲ +${fmtNum(v)}</span>`;
  if (v < 0) return `<span class="text-danger num" style="font-size:11px;font-weight:600">▼ ${fmtNum(v)}</span>`;
  return `<span class="dim num" style="font-size:11px">—</span>`;
}

export function trapBadges(player) {
  const out = [];
  if (player.status === "IR") out.push(`<span class="trap-badge">IR TRAP</span>`);
  else if (player.status === "PUP") out.push(`<span class="trap-badge">PUP</span>`);
  else if (player.status === "OUT") out.push(`<span class="trap-badge">OUT · NO IR</span>`);
  if (player.on_bye_this_week) out.push(`<span class="trap-badge bye">BYE STASH</span>`);
  const wx = player.weather?.risk_level;
  if (wx === "SEVERE") out.push(`<span class="trap-badge">SEVERE WX</span>`);
  else if (wx === "HIGH") out.push(`<span class="trap-badge wx">HIGH WX</span>`);
  return out.join(" ");
}

export function verdictLabel(v) {
  const map = {
    STRONG_ACCEPT: "STRONG ACCEPT",
    FAIR_ACCEPT: "FAIR ACCEPT",
    EVEN: "EVEN TRADE",
    SLIGHT_OVERPAY: "SLIGHT OVERPAY",
    LOPSIDED_REJECT: "LOPSIDED · REJECT",
  };
  return map[v] || v || "—";
}

function inlineMd(escaped) {
  return escaped
    .replace(/``([^`]+)``/g, "<code>$1</code>")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[\s(])\*([^*\n]+)\*(?=$|[\s).,;:!?])/g, "$1<em>$2</em>");
}

/**
 * XSS-safe lightweight Markdown renderer (escapes raw HTML before formatting).
 */
export function renderMarkdown(raw) {
  const safe = esc(raw || "");
  const lines = safe.split(/\r?\n/);
  const html = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i++;
      continue;
    }
    if (/^---+$/.test(trimmed)) {
      html.push("<hr/>");
      i++;
      continue;
    }
    const hm = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hm) {
      const lvl = hm[1].length;
      html.push(`<h${lvl}>${inlineMd(hm[2])}</h${lvl}>`);
      i++;
      continue;
    }
    // Markdown table
    if (trimmed.startsWith("|") && i + 1 < lines.length && /^\|[\s:|-]+\|/.test(lines[i + 1].trim())) {
      const splitRow = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const headers = splitRow(trimmed);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        rows.push(splitRow(lines[i]));
        i++;
      }
      html.push(
        `<div class="md-table-wrap"><table><thead><tr>${headers.map((h) => `<th>${inlineMd(h)}</th>`).join("")}</tr></thead><tbody>${rows
          .map((r) => `<tr>${r.map((c) => `<td>${inlineMd(c)}</td>`).join("")}</tr>`)
          .join("")}</tbody></table></div>`
      );
      continue;
    }
    // Unordered list
    if (/^[-*]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push(`<li>${inlineMd(lines[i].replace(/^\s*[-*]\s+/, ""))}</li>`);
        i++;
      }
      html.push(`<ul>${items.join("")}</ul>`);
      continue;
    }
    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${inlineMd(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
        i++;
      }
      html.push(`<ol>${items.join("")}</ol>`);
      continue;
    }
    // Paragraph
    html.push(`<p>${inlineMd(trimmed)}</p>`);
    i++;
  }
  return html.join("");
}

export async function apiGet(path) {
  const res = await fetch(path, { headers: { Accept: "application/json" } });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
  return data;
}

export async function apiPost(path, body = {}) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
  return data;
}
