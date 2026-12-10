"""Zero-CDN standalone interactive HTML Graph Portfolio exporter.

Produces a single self-contained `.html` file backed by a Relate `.rl`
Contributor Graph Portfolio (`PortfolioProfileReport`) that can be hosted
directly on GitHub Pages (e.g. `rctruta.github.io/graph/`), linked from a
resume or README badge, and explored interactively by hiring managers or
engineers with zero login, zero server, and zero external CDN requests.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from contribeross.profile import PortfolioProfileReport


def _safe_embed_json(obj: Any) -> str:
    return (
        json.dumps(obj, ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


_PORTFOLIO_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  :root {
    --bg: #080d16;
    --panel: #0f1623;
    --panel2: #151f31;
    --border: #25334d;
    --text: #e6edf3;
    --muted: #8b9bb4;
    --blue: #58a6ff;
    --green: #3fb950;
    --purple: #bc8cff;
    --orange: #f0883e;
    --pink: #f778ba;
    --teal: #2dd4bf;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; height: 100vh; display: flex; flex-direction: column; overflow: hidden;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
  }
  header {
    display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
    padding: 12px 18px; background: var(--panel); border-bottom: 1px solid var(--border);
  }
  .hero-left { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  .avatar-badge {
    width: 36px; height: 36px; border-radius: 10px;
    background: linear-gradient(135deg, #1f6feb, #8957e5);
    display: flex; align-items: center; justify-content: center;
    font-weight: 800; font-size: 16px; color: #fff; flex-shrink: 0;
  }
  .hero-title { font-size: 16px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
  .hero-title a { color: var(--text); text-decoration: none; }
  .hero-title a:hover { color: var(--blue); text-decoration: underline; }
  .hero-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .pill {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600;
    background: rgba(88,166,255,0.14); color: var(--blue); border: 1px solid rgba(88,166,255,0.3);
  }
  .pill.green { background: rgba(63,185,80,0.14); color: var(--green); border-color: rgba(63,185,80,0.35); }
  .pill.purple { background: rgba(188,140,255,0.14); color: var(--purple); border-color: rgba(188,140,255,0.35); }
  .pill.orange { background: rgba(240,136,62,0.14); color: var(--orange); border-color: rgba(240,136,62,0.35); }
  .kpi-strip {
    display: flex; gap: 8px; flex-wrap: wrap; align-items: center;
  }
  .kpi {
    background: var(--panel2); border: 1px solid var(--border); border-radius: 8px;
    padding: 5px 10px; text-align: center; min-width: 78px;
  }
  .kpi-val { font-size: 15px; font-weight: 800; color: var(--text); line-height: 1.1; }
  .kpi-val.green { color: var(--green); }
  .kpi-val.purple { color: var(--purple); }
  .kpi-val.blue { color: var(--blue); }
  .kpi-lbl { font-size: 10px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; margin-top: 2px; }
  .toolbar {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    padding: 8px 18px; background: #0c121e; border-bottom: 1px solid var(--border); font-size: 12px;
  }
  .btn-group { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  button {
    background: var(--panel2); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 10px; font-size: 11.5px; font-weight: 600; cursor: pointer;
  }
  button:hover { border-color: var(--blue); color: #fff; }
  button.active { background: #1f6feb; border-color: #388bfd; color: #fff; }
  main { flex: 1; display: flex; min-height: 0; }
  #stage-wrap { flex: 1; position: relative; min-width: 0; background: radial-gradient(circle at 30% 25%, #111b2e 0%, #080d16 70%); }
  canvas { width: 100%; height: 100%; display: block; cursor: grab; }
  canvas:active { cursor: grabbing; }
  .stage-legend {
    position: absolute; bottom: 12px; left: 14px; display: flex; gap: 10px; flex-wrap: wrap;
    background: rgba(15,22,35,0.88); border: 1px solid var(--border); border-radius: 8px;
    padding: 6px 10px; font-size: 11px; color: var(--muted); pointer-events: none;
  }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 3px; margin-right: 4px; vertical-align: middle; }
  #drawer {
    position: absolute; top: 12px; right: 12px; width: 320px; max-width: calc(100% - 24px);
    background: rgba(15,22,35,0.96); border: 1px solid var(--blue); border-radius: 10px;
    padding: 12px; font-size: 12px; display: none; box-shadow: 0 12px 32px rgba(0,0,0,0.55);
  }
  #drawer h4 { margin: 0 0 6px; font-size: 13px; color: #fff; word-break: break-word; }
  #drawer .muted { color: var(--muted); font-size: 11.5px; margin-bottom: 6px; }
  #drawer a { color: var(--blue); font-weight: 600; text-decoration: none; }
  #drawer a:hover { text-decoration: underline; }
  aside {
    width: 390px; max-width: 42vw; background: var(--panel); border-left: 1px solid var(--border);
    overflow-y: auto; padding: 14px; display: flex; flex-direction: column; gap: 14px;
  }
  .sec-title {
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em;
    color: var(--muted); margin: 0 0 8px; display: flex; justify-content: space-between;
  }
  .card {
    background: var(--panel2); border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 11px; margin-bottom: 8px; transition: border-color 0.15s;
  }
  .card.clickable { cursor: pointer; }
  .card.clickable:hover { border-color: var(--blue); }
  .card-hdr { display: flex; justify-content: space-between; align-items: baseline; gap: 6px; }
  .card-hdr a { color: var(--text); font-weight: 700; font-size: 13px; text-decoration: none; }
  .card-hdr a:hover { color: var(--blue); text-decoration: underline; }
  .card-meta { font-size: 11px; color: var(--muted); margin-top: 3px; }
  .pr-list { margin: 6px 0 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 4px; }
  .pr-list li { font-size: 11.5px; line-height: 1.35; display: flex; gap: 6px; align-items: baseline; }
  .pr-list a { color: #c9d6e8; text-decoration: none; }
  .pr-list a:hover { color: var(--blue); text-decoration: underline; }
  .tag {
    display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 10px; font-weight: 700;
    background: rgba(88,166,255,0.16); color: var(--blue); flex-shrink: 0;
  }
  .tag.merged { background: rgba(188,140,255,0.2); color: var(--purple); }
  .tag.open { background: rgba(63,185,80,0.18); color: var(--green); }
  .tag.issue { background: rgba(240,136,62,0.18); color: var(--orange); }
  .tag.gov { background: rgba(247,120,186,0.2); color: var(--pink); }
  .repro {
    background: #0a101b; border: 1px dashed var(--border); border-radius: 8px; padding: 10px;
    font-size: 11px; color: var(--muted);
  }
  .repro code {
    display: block; margin-top: 6px; padding: 6px 8px; border-radius: 5px;
    background: #060a11; color: var(--teal); font-family: ui-monospace, SFMono-Regular, monospace;
    font-size: 10.5px; overflow-x: auto;
  }
  @media (max-width: 900px) {
    main { flex-direction: column; }
    aside { width: 100%; max-width: 100%; height: 45vh; border-left: 0; border-top: 1px solid var(--border); }
  }
</style>
</head>
<body>
<header>
  <div class="hero-left">
    <div class="avatar-badge" id="avatar-init">G</div>
    <div>
      <div class="hero-title" id="hero-title"></div>
      <div class="hero-sub" id="hero-sub"></div>
    </div>
  </div>
  <div class="kpi-strip" id="kpi-strip"></div>
</header>

<div class="toolbar">
  <div class="btn-group" id="filter-group">
    <button class="active" data-filter="all">All Contributions</button>
    <button data-filter="external">Upstream OSS Only</button>
    <button data-filter="merged">Merged PRs + Reviewers</button>
    <button data-filter="own">Own Flagship Projects</button>
  </div>
  <div class="btn-group">
    <button id="btn-layout">Layout: Layered</button>
    <button id="btn-fit">Auto-Fit</button>
    <button id="btn-clear">Clear Focus</button>
  </div>
</div>

<main>
  <div id="stage-wrap">
    <canvas id="graph"></canvas>
    <div id="drawer"></div>
    <div class="stage-legend">
      <span><i class="dot" style="background:#58a6ff"></i>Author</span>
      <span><i class="dot" style="background:#2dd4bf"></i>Upstream Repo</span>
      <span><i class="dot" style="background:#3fb950"></i>Own Project</span>
      <span><i class="dot" style="background:#bc8cff"></i>Merged PR</span>
      <span><i class="dot" style="background:#388bfd"></i>Open PR</span>
      <span><i class="dot" style="background:#f0883e"></i>Issue</span>
      <span><i class="dot" style="background:#f778ba"></i>Reviewer / Governance</span>
    </div>
  </div>
  <aside>
    <section>
      <div class="sec-title"><span>Upstream Open-Source Contributions</span><span id="ext-cnt"></span></div>
      <div id="ext-list"></div>
    </section>
    <section>
      <div class="sec-title"><span>Verified Upstream Reviewers &amp; Maintainers</span><span id="rev-cnt"></span></div>
      <div id="rev-list"></div>
    </section>
    <section>
      <div class="sec-title"><span>Flagship Own Projects &amp; Lineage</span><span id="own-cnt"></span></div>
      <div id="own-list"></div>
    </section>
    <div class="repro">
      <strong>100% Verifiable Embedded Graph</strong> — Generated from a single portable
      <strong>Relate by Neo4j</strong> (<code>.rl</code>) database via <strong>contribeross</strong>.
      Zero backend, zero login. Regenerate live for any GitHub handle:
      <code id="repro-cmd"></code>
    </div>
  </aside>
</main>

<script>
const REPORT = __PAYLOAD_JSON__;

function safeUrl(u) {
  if (!u || typeof u !== "string") return "";
  return (u.startsWith("https://") || u.startsWith("http://")) ? u : "";
}
function makeLink(text, url) {
  const clean = safeUrl(url);
  if (!clean) {
    const s = document.createElement("span");
    s.textContent = text;
    return s;
  }
  const a = document.createElement("a");
  a.href = clean; a.target = "_blank"; a.rel = "noopener noreferrer";
  a.textContent = text;
  return a;
}
function makeTag(text, cls) {
  const s = document.createElement("span");
  s.className = "tag" + (cls ? " " + cls : "");
  s.textContent = text;
  return s;
}

// 1. Header & KPIs
document.getElementById("avatar-init").textContent = (REPORT.login || "G").slice(0, 1).toUpperCase();
const ht = document.getElementById("hero-title");
ht.appendChild(makeLink("@" + REPORT.login + (REPORT.name ? " — " + REPORT.name : ""), REPORT.url));
const badge = document.createElement("span");
badge.className = "pill purple";
badge.textContent = "Powered by Relate by Neo4j";
ht.appendChild(badge);

const langs = Object.entries(REPORT.languages || {}).slice(0, 4).map(([k, v]) => k + " (" + v + ")").join(" · ");
const spanTxt = REPORT.earliest_activity ? ("Active " + REPORT.earliest_activity + " → " + (REPORT.latest_activity || REPORT.generated_at)) : "";
document.getElementById("hero-sub").textContent = [REPORT.bio, spanTxt, langs].filter(Boolean).join("  ·  ");

const t = REPORT.totals || {};
const kpis = [
  { v: t.upstream_merged_prs || 0, l: "Upstream Merged", c: "purple" },
  { v: t.upstream_open_prs || 0, l: "Upstream Open", c: "green" },
  { v: t.upstream_issues || 0, l: "Upstream Issues", c: "blue" },
  { v: t.external_repos || 0, l: "External Repos", c: "blue" },
  { v: t.own_repos || 0, l: "Own Projects", c: "" },
  { v: t.upstream_reviewers || 0, l: "Reviewers", c: "purple" },
];
const kpiEl = document.getElementById("kpi-strip");
kpis.forEach((k) => {
  const box = document.createElement("div"); box.className = "kpi";
  const val = document.createElement("div"); val.className = "kpi-val " + k.c; val.textContent = String(k.v);
  const lbl = document.createElement("div"); lbl.className = "kpi-lbl"; lbl.textContent = k.l;
  box.appendChild(val); box.appendChild(lbl); kpiEl.appendChild(box);
});
document.getElementById("repro-cmd").textContent =
  "uvx contribeross profile " + REPORT.login + " --out " + REPORT.login + ".rl --html " + REPORT.login + "-graph.html";

// 2. Interactive Canvas Engine
const canvas = document.getElementById("graph");
const ctx = canvas.getContext("2d");
const CARD_W = 216, CARD_H = 54;
const COL_LABELS = ["AUTHOR", "REPOSITORIES", "PRs & ISSUES", "UPSTREAM REVIEWERS"];
let width = 800, height = 600, panX = 0, panY = 0, scale = 1;
let nodes = [], edges = [], activeFilter = "all", layoutMode = "layered";
let hovered = null, selected = null, dragging = null, panning = false, lastX = 0, lastY = 0;
let forceAlpha = 0, needsRedraw = true;

function resize() {
  const dpr = window.devicePixelRatio || 1;
  const r = canvas.parentElement.getBoundingClientRect();
  width = r.width; height = r.height;
  canvas.width = Math.max(1, Math.floor(width * dpr));
  canvas.height = Math.max(1, Math.floor(height * dpr));
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  needsRedraw = true;
}
window.addEventListener("resize", resize);
resize();

function nodeAccent(n) {
  if (n.focus) return "#58a6ff";
  if (n.label === "Repo") return n.external ? "#2dd4bf" : "#3fb950";
  if (n.label === "PullRequest") return n.state === "merged" ? "#bc8cff" : "#388bfd";
  if (n.label === "Issue") return "#f0883e";
  if (n.label === "Person") return "#f778ba";
  return "#58a6ff";
}

function buildFilteredGraph(mode) {
  activeFilter = mode;
  const rawNodes = (REPORT.subgraph && REPORT.subgraph.nodes) || [];
  const rawEdges = (REPORT.subgraph && REPORT.subgraph.edges) || [];
  const keepIds = new Set();

  rawNodes.forEach((n) => {
    if (n.focus) { keepIds.add(n.id); return; }
    if (mode === "all") keepIds.add(n.id);
    else if (mode === "external" && n.scope === "external") keepIds.add(n.id);
    else if (mode === "own" && n.scope === "own") keepIds.add(n.id);
    else if (mode === "merged") {
      if (n.label === "PullRequest" && n.state === "merged") keepIds.add(n.id);
      if (n.label === "Repo" && n.merged_prs > 0) keepIds.add(n.id);
      if (n.label === "Person" && !n.focus) keepIds.add(n.id);
    }
  });

  // Drop orphan reviewers/repos in merged mode
  const filteredEdges = rawEdges.filter((e) => keepIds.has(e.source) && keepIds.has(e.target));
  if (mode === "merged") {
    const connected = new Set();
    filteredEdges.forEach((e) => { connected.add(e.source); connected.add(e.target); });
    rawNodes.forEach((n) => { if (!n.focus && !connected.has(n.id)) keepIds.delete(n.id); });
  }

  const map = new Map();
  nodes = rawNodes.filter((n) => keepIds.has(n.id)).map((n) => {
    const copy = Object.assign({}, n, { x: 0, y: 0, vx: 0, vy: 0 });
    map.set(copy.id, copy);
    return copy;
  });
  edges = filteredEdges
    .filter((e) => map.has(e.source) && map.has(e.target))
    .map((e) => ({ src: map.get(e.source), dst: map.get(e.target), type: e.type }));

  selected = null;
  hideDrawer();
  applyLayout();
}

function applyLayout() {
  const cols = new Map();
  nodes.forEach((n) => {
    const c = Number.isInteger(n.column) ? n.column : 1;
    if (!cols.has(c)) cols.set(c, []);
    cols.get(c).push(n);
  });
  const sortedCols = Array.from(cols.keys()).sort((a, b) => a - b);
  const colGap = 290, rowGap = 72;
  sortedCols.forEach((cIdx, idx) => {
    const list = cols.get(cIdx);
    const totalH = (list.length - 1) * rowGap;
    list.forEach((n, rIdx) => {
      n.x = (idx - (sortedCols.length - 1) / 2) * colGap;
      n.y = rIdx * rowGap - totalH / 2;
      n.vx = 0; n.vy = 0;
    });
  });
  forceAlpha = layoutMode === "force" ? 1.0 : 0;
  fitToView();
}

function fitToView() {
  if (!nodes.length) return;
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  nodes.forEach((n) => {
    minX = Math.min(minX, n.x - CARD_W / 2);
    maxX = Math.max(maxX, n.x + CARD_W / 2);
    minY = Math.min(minY, n.y - CARD_H / 2 - 28);
    maxY = Math.max(maxY, n.y + CARD_H / 2);
  });
  const bw = Math.max(260, maxX - minX + 90);
  const bh = Math.max(200, maxY - minY + 90);
  scale = Math.max(0.35, Math.min(1.15, Math.min(width / bw, height / bh)));
  panX = width / 2 - ((minX + maxX) / 2) * scale;
  panY = height / 2 - ((minY + maxY) / 2) * scale;
  needsRedraw = true;
}

function toWorld(sx, sy) { return { x: (sx - panX) / scale, y: (sy - panY) / scale }; }
function hitTest(wx, wy) {
  for (let i = nodes.length - 1; i >= 0; i--) {
    const n = nodes[i];
    if (Math.abs(wx - n.x) <= CARD_W / 2 && Math.abs(wy - n.y) <= CARD_H / 2) return n;
  }
  return null;
}

function showDrawer(n) {
  const el = document.getElementById("drawer");
  el.textContent = "";
  const h = document.createElement("h4"); h.textContent = n.title; el.appendChild(h);
  const sub = document.createElement("div"); sub.className = "muted";
  const bits = [n.label];
  if (n.external) bits.push("Upstream OSS");
  if (n.language) bits.push(n.language);
  if (n.stars) bits.push("★ " + n.stars);
  if (n.state) bits.push(n.state.toUpperCase());
  if (n.governance_role) bits.push(n.governance_role);
  if (n.first_date) bits.push("since " + n.first_date);
  if (n.created_at) bits.push(n.created_at);
  if (n.approvals) bits.push(n.approvals + " approval(s)");
  sub.textContent = bits.join(" · ");
  el.appendChild(sub);
  if (n.description) {
    const desc = document.createElement("div"); desc.className = "muted";
    desc.textContent = n.description; el.appendChild(desc);
  }
  if (n.url && safeUrl(n.url)) {
    const lnk = makeLink("Verify live on GitHub ↗", n.url);
    el.appendChild(lnk);
  }
  el.style.display = "block";
}
function hideDrawer() { document.getElementById("drawer").style.display = "none"; }

function focusNodeById(nid) {
  const target = nodes.find((n) => n.id === nid);
  if (!target) {
    buildFilteredGraph("all");
    const retry = nodes.find((n) => n.id === nid);
    if (!retry) return;
    selected = retry;
    showDrawer(retry);
    needsRedraw = true;
    return;
  }
  selected = target;
  showDrawer(target);
  needsRedraw = true;
}

canvas.addEventListener("mousedown", (ev) => {
  const r = canvas.getBoundingClientRect();
  const w = toWorld(ev.clientX - r.left, ev.clientY - r.top);
  const hit = hitTest(w.x, w.y);
  lastX = ev.clientX; lastY = ev.clientY;
  if (hit) { dragging = hit; selected = hit; showDrawer(hit); needsRedraw = true; }
  else { panning = true; selected = null; hideDrawer(); needsRedraw = true; }
});
window.addEventListener("mousemove", (ev) => {
  const r = canvas.getBoundingClientRect();
  if (dragging) {
    const w = toWorld(ev.clientX - r.left, ev.clientY - r.top);
    dragging.x = w.x; dragging.y = w.y; needsRedraw = true;
  } else if (panning) {
    panX += ev.clientX - lastX; panY += ev.clientY - lastY;
    lastX = ev.clientX; lastY = ev.clientY; needsRedraw = true;
  } else {
    const w = toWorld(ev.clientX - r.left, ev.clientY - r.top);
    const hit = hitTest(w.x, w.y);
    if (hit !== hovered) { hovered = hit; canvas.style.cursor = hit ? "pointer" : "grab"; needsRedraw = true; }
  }
});
window.addEventListener("mouseup", () => { dragging = null; panning = false; });
canvas.addEventListener("wheel", (ev) => {
  ev.preventDefault();
  const r = canvas.getBoundingClientRect();
  const mx = ev.clientX - r.left, my = ev.clientY - r.top;
  const f = ev.deltaY < 0 ? 1.1 : 0.9;
  const ns = Math.max(0.25, Math.min(2.4, scale * f));
  panX = mx - (mx - panX) * (ns / scale);
  panY = my - (my - panY) * (ns / scale);
  scale = ns; needsRedraw = true;
}, { passive: false });

function roundRect(x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y); ctx.lineTo(x + w - r, y); ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r); ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h); ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r); ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

function stepForce() {
  if (layoutMode !== "force" || forceAlpha < 0.015) return;
  for (let i = 0; i < nodes.length; i++) {
    for (let j = i + 1; j < nodes.length; j++) {
      const a = nodes[i], b = nodes[j];
      const dx = b.x - a.x, dy = b.y - a.y, dist = Math.hypot(dx, dy) || 1;
      const rep = (dist < 240 ? 40000 : 14000) / (dist * dist);
      const fx = (dx / dist) * rep * forceAlpha, fy = (dy / dist) * rep * forceAlpha;
      a.vx -= fx; a.vy -= fy; b.vx += fx; b.vy += fy;
    }
  }
  edges.forEach((e) => {
    const dx = e.dst.x - e.src.x, dy = e.dst.y - e.src.y, dist = Math.hypot(dx, dy) || 1;
    const f = (dist - 250) * 0.025 * forceAlpha;
    e.src.vx += (dx / dist) * f; e.src.vy += (dy / dist) * f;
    e.dst.vx -= (dx / dist) * f; e.dst.vy -= (dy / dist) * f;
  });
  nodes.forEach((n) => {
    if (n === dragging) return;
    n.vx = (n.vx - n.x * 0.005 * forceAlpha) * 0.78;
    n.vy = (n.vy - n.y * 0.005 * forceAlpha) * 0.78;
    n.x += n.vx; n.y += n.vy;
  });
  forceAlpha *= 0.96;
  needsRedraw = true;
}

function draw() {
  if (layoutMode === "force" && forceAlpha >= 0.015) stepForce();
  if (!needsRedraw) { requestAnimationFrame(draw); return; }
  needsRedraw = false;

  const spot = hovered || selected;
  const lit = new Set();
  if (spot) {
    lit.add(spot.id);
    edges.forEach((e) => {
      if (e.src === spot) lit.add(e.dst.id);
      if (e.dst === spot) lit.add(e.src.id);
    });
  }

  ctx.clearRect(0, 0, width, height);
  ctx.save();
  ctx.translate(panX, panY);
  ctx.scale(scale, scale);

  // Subtle column headers in layered mode
  if (layoutMode === "layered" && nodes.length) {
    const colXs = new Map();
    let topY = Infinity;
    nodes.forEach((n) => {
      const c = Number.isInteger(n.column) ? n.column : 1;
      colXs.set(c, n.x);
      topY = Math.min(topY, n.y - CARD_H / 2);
    });
    ctx.font = "700 10.5px -apple-system, sans-serif";
    ctx.fillStyle = "rgba(139,155,180,0.75)";
    ctx.textAlign = "center";
    colXs.forEach((cx, c) => {
      const lbl = COL_LABELS[c] || "";
      if (lbl) ctx.fillText(lbl, cx, topY - 16);
    });
    ctx.textAlign = "left";
  }

  // Curved Bezier edges
  edges.forEach((e) => {
    const isLit = !spot || e.src === spot || e.dst === spot;
    ctx.globalAlpha = isLit ? 0.9 : 0.12;
    const sx = e.src.x + (e.dst.x >= e.src.x ? CARD_W / 2 : -CARD_W / 2);
    const tx = e.dst.x + (e.dst.x >= e.src.x ? -CARD_W / 2 : CARD_W / 2);
    const midX = (sx + tx) / 2;
    ctx.beginPath();
    ctx.moveTo(sx, e.src.y);
    ctx.bezierCurveTo(midX, e.src.y, midX, e.dst.y, tx, e.dst.y);
    ctx.strokeStyle = e.type === "APPROVED" ? "#3fb950" : (e.type === "MERGED" ? "#bc8cff" : "#445b82");
    ctx.lineWidth = (spot && isLit) ? 2.2 : 1.3;
    ctx.stroke();

    if ((spot && isLit) || edges.length <= 24) {
      const lx = midX, ly = (e.src.y + e.dst.y) / 2;
      ctx.font = "600 9.5px -apple-system, sans-serif";
      const tw = ctx.measureText(e.type).width + 8;
      roundRect(lx - tw / 2, ly - 8, tw, 16, 4);
      ctx.fillStyle = "#0b111d"; ctx.fill();
      ctx.strokeStyle = "rgba(68,91,130,0.65)"; ctx.lineWidth = 0.8; ctx.stroke();
      ctx.fillStyle = e.type === "APPROVED" ? "#3fb950" : "#b8c7de";
      ctx.textAlign = "center"; ctx.fillText(e.type, lx, ly + 3.2); ctx.textAlign = "left";
    }
  });

  // Rounded Node Cards
  nodes.forEach((n) => {
    const isLit = !spot || lit.has(n.id);
    ctx.globalAlpha = isLit ? 1.0 : 0.16;
    const x = n.x - CARD_W / 2, y = n.y - CARD_H / 2;
    const acc = nodeAccent(n);

    roundRect(x, y, CARD_W, CARD_H, 8);
    ctx.fillStyle = (n === selected || n === hovered) ? "#19263d" : "#111a2b";
    ctx.fill();
    ctx.lineWidth = (n === selected || n.focus) ? 2 : 1.1;
    ctx.strokeStyle = (n === selected || n === hovered) ? acc : "#2a3b58";
    ctx.stroke();

    roundRect(x, y, 5, CARD_H, 3);
    ctx.fillStyle = acc; ctx.fill();

    ctx.font = "700 9.5px -apple-system, sans-serif";
    ctx.fillStyle = acc;
    let badgeTxt = n.label.toUpperCase();
    if (n.label === "Repo") badgeTxt = n.external ? "UPSTREAM OSS" : "OWN PROJECT";
    if (n.label === "PullRequest") badgeTxt = "PR · " + (n.state || "").toUpperCase();
    if (n.label === "Person" && n.governance_role) badgeTxt = "REVIEWER · " + n.governance_role.toUpperCase();
    ctx.fillText(badgeTxt.slice(0, 28), x + 13, y + 16);

    ctx.font = "600 11.5px -apple-system, sans-serif";
    ctx.fillStyle = "#e6edf3";
    const tStr = n.title.length > 27 ? n.title.slice(0, 25) + "…" : n.title;
    ctx.fillText(tStr, x + 13, y + 33);

    ctx.font = "500 10px -apple-system, sans-serif";
    ctx.fillStyle = "#8b9bb4";
    let sub = "";
    if (n.label === "Repo") sub = [n.language, n.stars ? ("★" + n.stars) : "", n.first_date ? ("since " + n.first_date) : ""].filter(Boolean).join(" · ");
    else if (n.created_at) sub = n.created_at;
    else if (n.prs_reviewed) sub = n.prs_reviewed + " PR(s) reviewed" + (n.approvals ? (" · " + n.approvals + " approved") : "");
    ctx.fillText(sub.slice(0, 32), x + 13, y + 47);
  });

  ctx.restore();
  requestAnimationFrame(draw);
}

// 3. Populate Narrative Sidebar
function renderRepoCard(r, isExt) {
  const card = document.createElement("div");
  card.className = "card clickable";
  card.addEventListener("click", () => focusNodeById("Repo:" + r.full_name));

  const hdr = document.createElement("div"); hdr.className = "card-hdr";
  const lnk = makeLink(r.full_name, r.url);
  lnk.addEventListener("click", (e) => e.stopPropagation());
  hdr.appendChild(lnk);
  if (r.language) hdr.appendChild(makeTag(r.language, isExt ? "open" : ""));
  card.appendChild(hdr);

  const meta = document.createElement("div"); meta.className = "card-meta";
  const parts = [];
  if (r.merged_prs) parts.push(r.merged_prs + " merged PR(s)");
  if (r.open_prs) parts.push(r.open_prs + " open PR(s)");
  if (r.issues_authored) parts.push(r.issues_authored + " issue(s)");
  if (r.stars) parts.push("★ " + r.stars);
  const dt = (r.first_commit_at || r.first_activity || r.created_at || "").slice(0, 10);
  if (dt) parts.push("first: " + dt);
  meta.textContent = parts.join(" · ");
  card.appendChild(meta);

  const items = (r.prs || []).slice(0, isExt ? 5 : 2);
  const issues = isExt ? (r.issues || []).slice(0, 3) : [];
  if (items.length || issues.length) {
    const ul = document.createElement("ul"); ul.className = "pr-list";
    items.forEach((p) => {
      const li = document.createElement("li");
      li.appendChild(makeTag(p.state.toUpperCase(), p.state === "merged" ? "merged" : "open"));
      const a = makeLink("#" + p.number + " " + p.title, p.url);
      a.addEventListener("click", (e) => e.stopPropagation());
      li.appendChild(a); ul.appendChild(li);
    });
    issues.forEach((iss) => {
      const li = document.createElement("li");
      li.appendChild(makeTag("ISSUE", "issue"));
      const a = makeLink("#" + iss.number + " " + iss.title, iss.url);
      a.addEventListener("click", (e) => e.stopPropagation());
      li.appendChild(a); ul.appendChild(li);
    });
    card.appendChild(ul);
  }
  return card;
}

const extList = document.getElementById("ext-list");
const exts = REPORT.external_repos || [];
document.getElementById("ext-cnt").textContent = exts.length + " repo(s)";
if (!exts.length) extList.textContent = "No external upstream repositories in this snapshot.";
else exts.forEach((r) => extList.appendChild(renderRepoCard(r, true)));

const revList = document.getElementById("rev-list");
const revs = REPORT.reviewers || [];
document.getElementById("rev-cnt").textContent = revs.length + " person(s)";
if (!revs.length) revList.textContent = "No upstream reviewers ingested.";
else revs.slice(0, 12).forEach((rv) => {
  const card = document.createElement("div"); card.className = "card clickable";
  card.addEventListener("click", () => focusNodeById("Reviewer:" + rv.login));
  const hdr = document.createElement("div"); hdr.className = "card-hdr";
  const a = makeLink("@" + rv.login + (rv.name ? " (" + rv.name + ")" : ""), rv.url);
  a.addEventListener("click", (e) => e.stopPropagation());
  hdr.appendChild(a);
  if (rv.governance_role) hdr.appendChild(makeTag(rv.governance_role, "gov"));
  card.appendChild(hdr);
  const meta = document.createElement("div"); meta.className = "card-meta";
  meta.textContent = rv.prs_reviewed + " PR(s) reviewed" + (rv.approvals ? (" · " + rv.approvals + " APPROVED") : "") + " · " + (rv.repos || []).join(", ");
  card.appendChild(meta);
  revList.appendChild(card);
});

const ownList = document.getElementById("own-list");
const owns = REPORT.own_repos || [];
document.getElementById("own-cnt").textContent = owns.length + " project(s)";
if (!owns.length) ownList.textContent = "No own projects included.";
else owns.slice(0, 10).forEach((r) => ownList.appendChild(renderRepoCard(r, false)));

// 4. Toolbar wiring
document.querySelectorAll("#filter-group button").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#filter-group button").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    buildFilteredGraph(btn.dataset.filter);
  });
});
document.getElementById("btn-layout").addEventListener("click", (ev) => {
  layoutMode = layoutMode === "layered" ? "force" : "layered";
  ev.target.textContent = "Layout: " + (layoutMode === "layered" ? "Layered" : "Force");
  applyLayout();
});
document.getElementById("btn-fit").addEventListener("click", fitToView);
document.getElementById("btn-clear").addEventListener("click", () => { selected = null; hideDrawer(); needsRedraw = true; });

buildFilteredGraph("all");
requestAnimationFrame(draw);
</script>
</body>
</html>
"""


def render_portfolio_html(report: PortfolioProfileReport) -> str:
    """Render a standalone zero-CDN interactive HTML Graph Portfolio for a contributor."""
    title = f"@{report.login} — Open-Source Contribution Graph (Relate by Neo4j)"
    safe_title = html.escape(title)
    safe_json = _safe_embed_json(report.model_dump())
    return _PORTFOLIO_TEMPLATE.replace("__TITLE__", safe_title).replace("__PAYLOAD_JSON__", safe_json)


def write_portfolio_html(report: PortfolioProfileReport, out_path: str | Path) -> Path:
    """Write a standalone interactive Graph Portfolio HTML file."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_portfolio_html(report), encoding="utf-8")
    return target
