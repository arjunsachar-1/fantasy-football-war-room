/**
 * Lightweight, zero-dependency inline SVG charts for the War Room UI.
 */

import { esc, fmtNum } from "./utils.js";

export function sparklineSvg(weeklyScores = [], { width = 78, height = 24 } = {}) {
  const pts = weeklyScores.map((w) => (w && w.points !== null && w.points !== undefined ? Number(w.points) : null));
  const valid = pts.filter((v) => v !== null);
  if (valid.length < 2) {
    return `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}"><line x1="4" y1="${height / 2}" x2="${width - 4}" y2="${height / 2}" stroke="#334155" stroke-dasharray="3 3"/></svg>`;
  }
  const max = Math.max(...valid, 10);
  const min = Math.min(...valid, 0);
  const span = Math.max(1, max - min);
  const pad = 3;
  const step = (width - pad * 2) / Math.max(1, pts.length - 1);

  const coords = [];
  pts.forEach((v, idx) => {
    if (v === null) return;
    const x = pad + idx * step;
    const y = height - pad - ((v - min) / span) * (height - pad * 2);
    coords.push([x.toFixed(1), y.toFixed(1), v]);
  });

  const first = coords[0][2];
  const last = coords[coords.length - 1][2];
  const color = last >= first ? "#2dd4bf" : "#fb7185";
  const d = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c[0]},${c[1]}`).join(" ");
  const lastC = coords[coords.length - 1];

  return `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" aria-hidden="true">
    <path d="${d}" fill="none" stroke="${color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
    <circle cx="${lastC[0]}" cy="${lastC[1]}" r="2.5" fill="${color}"/>
  </svg>`;
}

export function rangeBarHtml(floor, proj, ceiling, { maxScale = 34 } = {}) {
  const f = Number(floor || 0);
  const p = Number(proj || 0);
  const c = Number(ceiling || 0);
  if (p <= 0 && c <= 0) {
    return `<div class="dim num" style="font-size:10.5px">0.0 – 0.0</div>`;
  }
  const left = Math.min(100, (f / maxScale) * 100);
  const width = Math.max(4, Math.min(100 - left, ((c - f) / maxScale) * 100));
  const dot = Math.min(98, (p / maxScale) * 100);
  return `<div title="Floor ${fmtNum(f, 1)} · Proj ${fmtNum(p, 1)} · Ceiling ${fmtNum(c, 1)}" style="width:76px">
    <div style="position:relative;height:6px;background:#1d2b45;border-radius:99px;margin-top:3px">
      <span style="position:absolute;left:${left.toFixed(1)}%;width:${width.toFixed(1)}%;top:1px;bottom:1px;background:rgba(45,212,191,0.45);border-radius:99px"></span>
      <span style="position:absolute;left:${dot.toFixed(1)}%;top:-1.5px;width:9px;height:9px;margin-left:-4.5px;border-radius:50%;background:#2dd4bf;border:1.5px solid #0b111d"></span>
    </div>
    <div class="dim num" style="font-size:9.5px;display:flex;justify-content:space-between;margin-top:2px">
      <span>${fmtNum(f, 0)}</span><span>${fmtNum(c, 0)}</span>
    </div>
  </div>`;
}

export function weeklyScoringChartSvg(weeklyScores = [], wk9Proj = 0) {
  const W = 440;
  const H = 148;
  const padL = 28;
  const padR = 10;
  const padT = 18;
  const padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const items = [
    ...weeklyScores,
    { week: 9, opponent: "WK9", points: null, projected: Number(wk9Proj || 0), status: "PROJ" },
  ];
  const maxVal = Math.max(
    18,
    ...items.map((x) => Math.max(Number(x.points || 0), Number(x.projected || 0)))
  );
  const ceilMax = Math.ceil(maxVal / 5) * 5;
  const slotW = plotW / items.length;
  const barW = Math.min(24, slotW * 0.56);

  const grid = [0, ceilMax / 2, ceilMax]
    .map((v) => {
      const y = padT + plotH - (v / ceilMax) * plotH;
      return `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="rgba(148,163,184,0.12)" stroke-dasharray="2 3"/>
        <text x="${padL - 5}" y="${(y + 3).toFixed(1)}" text-anchor="end" fill="#64748b" font-size="9" font-family="JetBrains Mono,monospace">${Math.round(v)}</text>`;
    })
    .join("");

  const bars = items
    .map((it, idx) => {
      const cx = padL + idx * slotW + slotW / 2;
      const x = cx - barW / 2;
      const lbl = `<text x="${cx.toFixed(1)}" y="${H - 9}" text-anchor="middle" fill="${it.status === "PROJ" ? "#2dd4bf" : "#94a3b8"}" font-size="9.5" font-weight="700" font-family="Inter,sans-serif">W${it.week}</text>`;
      if (it.status === "BYE" || it.status === "INJ") {
        return `${lbl}<text x="${cx.toFixed(1)}" y="${padT + plotH - 8}" text-anchor="middle" fill="${it.status === "BYE" ? "#a5b4fc" : "#f87171"}" font-size="8" font-weight="700">${esc(it.status)}</text>`;
      }
      if (it.status === "PROJ") {
        const h = (Number(it.projected || 0) / ceilMax) * plotH;
        const y = padT + plotH - h;
        return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(2, h).toFixed(1)}" rx="4" fill="rgba(45,212,191,0.22)" stroke="#2dd4bf" stroke-dasharray="3 2" stroke-width="1.3"/>
          <text x="${cx.toFixed(1)}" y="${(y - 4).toFixed(1)}" text-anchor="middle" fill="#2dd4bf" font-size="9" font-weight="700" font-family="JetBrains Mono,monospace">${fmtNum(it.projected, 1)}</text>${lbl}`;
      }
      const pts = Number(it.points || 0);
      const proj = Number(it.projected || 0);
      const h = (pts / ceilMax) * plotH;
      const y = padT + plotH - h;
      const py = padT + plotH - (proj / ceilMax) * plotH;
      const beat = pts >= proj;
      return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(2, h).toFixed(1)}" rx="4" fill="${beat ? "#10b981" : "#38bdf8"}" fill-opacity="0.82">
          <title>Week ${it.week} (${esc(it.opponent)}): ${fmtNum(pts, 1)} pts (proj ${fmtNum(proj, 1)})</title>
        </rect>
        <line x1="${(x - 2).toFixed(1)}" y1="${py.toFixed(1)}" x2="${(x + barW + 2).toFixed(1)}" y2="${py.toFixed(1)}" stroke="#fbbf24" stroke-width="1.6"/>
        <text x="${cx.toFixed(1)}" y="${(y - 4).toFixed(1)}" text-anchor="middle" fill="#e2e8f0" font-size="8.5" font-family="JetBrains Mono,monospace">${fmtNum(pts, 1)}</text>${lbl}`;
    })
    .join("");

  return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block">
    ${grid}
    ${bars}
  </svg>`;
}

export function fairnessGaugeSvg(deltaPct = 0, fairnessScore = 100) {
  // Clamp deltaPct to [-50, +50] and map onto a 180-degree semicircle (-90deg..+90deg).
  const clamped = Math.max(-50, Math.min(50, Number(deltaPct || 0)));
  const angleDeg = (clamped / 50) * 84; // 0 = straight up (even)
  const rad = ((angleDeg - 90) * Math.PI) / 180;
  const cx = 130;
  const cy = 102;
  const r = 74;
  const mx = cx + Math.cos(rad) * r;
  const my = cy + Math.sin(rad) * r;

  return `<svg viewBox="0 0 260 124" style="width:100%;max-width:250px;margin:0 auto;display:block" aria-label="Trade fairness gauge">
    <defs>
      <linearGradient id="fgGrad" x1="20" y1="0" x2="240" y2="0" gradientUnits="userSpaceOnUse">
        <stop offset="0%" stop-color="#ef4444"/>
        <stop offset="30%" stop-color="#f59e0b"/>
        <stop offset="50%" stop-color="#38bdf8"/>
        <stop offset="75%" stop-color="#10b981"/>
        <stop offset="100%" stop-color="#2dd4bf"/>
      </linearGradient>
    </defs>
    <path d="M ${cx - r} ${cy} A ${r} ${r} 0 0 1 ${cx + r} ${cy}" fill="none" stroke="#1d2b45" stroke-width="15" stroke-linecap="round"/>
    <path d="M ${cx - r} ${cy} A ${r} ${r} 0 0 1 ${cx + r} ${cy}" fill="none" stroke="url(#fgGrad)" stroke-width="12" stroke-linecap="round" stroke-opacity="0.92"/>
    <line x1="${cx}" y1="${cy - r - 8}" x2="${cx}" y2="${cy - r + 8}" stroke="#0b111d" stroke-width="2.2"/>
    <circle cx="${mx.toFixed(1)}" cy="${my.toFixed(1)}" r="8.5" fill="#f8fafc" stroke="#0b111d" stroke-width="3"/>
    <text x="${cx}" y="${cy - 18}" text-anchor="middle" fill="#f8fafc" font-size="30" font-weight="800" font-family="Inter,sans-serif">${Math.round(fairnessScore)}</text>
    <text x="${cx}" y="${cy - 2}" text-anchor="middle" fill="#94a3b8" font-size="8.5" font-weight="700" letter-spacing="1.1">FAIRNESS / 100</text>
    <text x="34" y="119" fill="#f87171" font-size="9" font-weight="700">OVERPAY</text>
    <text x="130" y="119" text-anchor="middle" fill="#94a3b8" font-size="9" font-weight="700">EVEN</text>
    <text x="226" y="119" text-anchor="end" fill="#34d399" font-size="9" font-weight="700">WIN</text>
  </svg>`;
}
