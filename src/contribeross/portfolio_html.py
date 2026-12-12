"""Zero-CDN standalone interactive HTML Graph Portfolio exporter.

Single-source-of-truth UI state machine (`state = { filter, layout, search, selectedId }`)
keeping the Relate graph canvas and right-hand narrative panel strictly in sync.
Backed by exact population metrics (GitHub GraphQL) and canonical verified
`(:Repo)-[:SHIPS]->(:Artifact)` nodes.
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
    --author: #58a6ff;
    --upstream: #f59e0b;
    --pkg: #10b981;
    --project: #38bdf8;
    --merged: #a855f7;
    --open: #84cc16;
    --issue: #ef4444;
    --reviewer: #e2e8f0;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; overflow: hidden; }
  body {
    display: flex; flex-direction: column;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
  }
  header {
    flex: 0 0 auto;
    display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
    padding: 10px 18px; background: var(--panel); border-bottom: 1px solid var(--border);
  }
  .hero-left { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  .avatar-badge {
    width: 36px; height: 36px; border-radius: 10px;
    background: linear-gradient(135deg, #2563eb, #9333ea);
    display: flex; align-items: center; justify-content: center;
    font-weight: 800; font-size: 16px; color: #fff; flex-shrink: 0;
  }
  .hero-title { font-size: 16px; font-weight: 700; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .hero-title a { color: var(--text); text-decoration: none; }
  .hero-title a:hover { color: var(--author); text-decoration: underline; }
  .hero-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .pill {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600;
    background: rgba(168,85,247,0.16); color: #d8b4fe; border: 1px solid rgba(168,85,247,0.35);
    cursor: default;
  }
  .kpi-strip { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .kpi {
    background: var(--panel2); border: 1px solid var(--border); border-radius: 8px;
    padding: 5px 10px; text-align: center; min-width: 78px;
  }
  .kpi-val { font-size: 15px; font-weight: 800; color: var(--text); line-height: 1.1; }
  .kpi-val.upstream { color: var(--upstream); }
  .kpi-val.pkg { color: var(--pkg); }
  .kpi-val.merged { color: var(--merged); }
  .kpi-val.project { color: var(--project); }
  .kpi-lbl { font-size: 10px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; margin-top: 2px; }
  .toolbar {
    flex: 0 0 auto;
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    padding: 8px 18px; background: #0c121e; border-bottom: 1px solid var(--border); font-size: 12px;
  }
  .btn-group { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  .segmented {
    display: inline-flex; border: 1px solid var(--border); border-radius: 6px; overflow: hidden;
  }
  .segmented button {
    border: 0; border-radius: 0; border-right: 1px solid var(--border);
  }
  .segmented button:last-child { border-right: 0; }
  button {
    background: var(--panel2); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 10px; font-size: 11.5px; font-weight: 600; cursor: pointer;
  }
  button:hover { border-color: var(--author); color: #fff; }
  button.active { background: #1f6feb; border-color: #388bfd; color: #fff; }
  button.icon-btn { min-width: 30px; padding: 5px 8px; font-size: 13px; }
  main { flex: 1 1 auto; display: flex; min-height: 0; overflow: hidden; }
  #stage-wrap {
    flex: 1 1 auto; position: relative; min-width: 0; min-height: 0;
    background: radial-gradient(circle at 30% 25%, #111b2e 0%, #080d16 70%);
  }
  canvas { width: 100%; height: 100%; display: block; cursor: grab; }
  canvas:active { cursor: grabbing; }
  .stage-hud {
    position: absolute; top: 12px; left: 14px; z-index: 6;
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap; max-width: calc(100% - 28px);
    background: rgba(15,22,35,0.92); border: 1px solid var(--border); border-radius: 8px;
    padding: 6px 10px; font-size: 11.5px; color: var(--muted); pointer-events: auto;
  }
  .stage-hud.locked {
    background: rgba(16,30,56,0.96); border-color: #388bfd; color: #e6edf3;
    box-shadow: 0 8px 24px rgba(0,0,0,0.48);
  }
  .lock-badge {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 2px 7px; border-radius: 999px; font-size: 10px; font-weight: 800; letter-spacing: 0.04em;
    background: #1f6feb; color: #fff; flex-shrink: 0;
  }
  .hud-title { font-weight: 600; color: #e6edf3; }
  .hud-btn {
    padding: 3px 8px; font-size: 11px; border-radius: 5px;
    background: #1b2840; border: 1px solid #364d73; color: #e6edf3; cursor: pointer;
  }
  .hud-btn:hover { border-color: var(--author); background: #243757; }
  .hud-btn.active { background: #1f6feb; border-color: #58a6ff; color: #fff; }
  .hud-btn.unlock { border-color: rgba(239,68,68,0.55); color: #fca5a5; }
  .hud-btn.unlock:hover { background: rgba(239,68,68,0.2); border-color: #ef4444; color: #fff; }
  .stage-legend {
    position: absolute; bottom: 12px; left: 14px; display: flex; gap: 10px; flex-wrap: wrap;
    background: rgba(15,22,35,0.9); border: 1px solid var(--border); border-radius: 8px;
    padding: 6px 10px; font-size: 11px; color: var(--muted); pointer-events: none;
  }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 3px; margin-right: 4px; vertical-align: middle; }
  #drawer {
    position: absolute; bottom: 54px; right: 14px; z-index: 7; width: 330px; max-width: calc(100% - 28px);
    max-height: 46%; overflow-y: auto;
    background: rgba(15,22,35,0.97); border: 1px solid var(--author); border-radius: 10px;
    padding: 12px; font-size: 12px; display: none; box-shadow: 0 12px 32px rgba(0,0,0,0.55);
  }
  #drawer h4 { margin: 0 0 6px; font-size: 13px; color: #fff; word-break: break-word; }
  #drawer .muted { color: var(--muted); font-size: 11.5px; margin-bottom: 6px; }
  #drawer a { color: var(--author); font-weight: 600; text-decoration: none; }
  #drawer a:hover { text-decoration: underline; }
  aside {
    flex: 0 0 420px; width: 420px; max-width: 43vw; height: 100%;
    background: var(--panel); border-left: 1px solid var(--border);
    overflow-y: auto; overflow-x: hidden; display: block; padding: 14px;
    -webkit-overflow-scrolling: touch;
  }
  .sidebar-search {
    position: sticky; top: -14px; z-index: 4; background: var(--panel);
    padding: 10px 0 10px; margin: -10px 0 10px; border-bottom: 1px solid var(--border);
  }
  .sidebar-search input {
    width: 100%; padding: 7px 10px; border-radius: 7px; border: 1px solid var(--border);
    background: var(--panel2); color: var(--text); font-size: 12px; outline: none;
  }
  .sidebar-search input:focus { border-color: var(--author); }
  aside section { margin-bottom: 18px; }
  .sec-title {
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em;
    color: var(--muted); margin: 0 0 8px; display: flex; justify-content: space-between;
  }
  .card {
    background: var(--panel2); border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 11px; margin-bottom: 8px; transition: border-color 0.15s;
  }
  .card.selected { border-color: var(--author); background: #19263d; }
  .card.clickable { cursor: pointer; }
  .card.clickable:hover { border-color: var(--author); }
  .card-hdr { display: flex; justify-content: space-between; align-items: baseline; gap: 6px; flex-wrap: wrap; }
  .card-hdr a { color: var(--text); font-weight: 700; font-size: 13px; text-decoration: none; }
  .card-hdr a:hover { color: var(--author); text-decoration: underline; }
  .card-meta { font-size: 11px; color: var(--muted); margin-top: 3px; line-height: 1.4; }
  .sample-note { font-size: 10.5px; color: #7e92b0; font-style: italic; margin-top: 5px; }
  .topic-row { display: flex; gap: 5px; flex-wrap: wrap; margin-top: 6px; }
  .pr-list { margin: 5px 0 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 5px; }
  .pr-list li { font-size: 11.5px; line-height: 1.35; display: flex; gap: 6px; align-items: baseline; }
  .pr-list a { color: #c9d6e8; text-decoration: none; }
  .pr-list a:hover { color: var(--author); text-decoration: underline; }
  .tag {
    display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 10px; font-weight: 700;
    background: rgba(56,189,248,0.16); color: var(--project); flex-shrink: 0; cursor: default;
    text-decoration: none; border: 1px solid transparent;
  }
  a.tag, button.tag { cursor: pointer; }
  a.tag:hover, button.tag:hover { border-color: currentColor; filter: brightness(1.15); }
  .tag.upstream { background: rgba(245,158,11,0.18); color: var(--upstream); }
  .tag.pkg { background: rgba(16,185,129,0.18); color: var(--pkg); }
  .tag.merged { background: rgba(168,85,247,0.22); color: #d8b4fe; }
  .tag.open { background: rgba(132,204,22,0.2); color: var(--open); }
  .tag.issue { background: rgba(239,68,68,0.22); color: #f87171; }
  .tag.gov { background: rgba(226,232,240,0.16); color: var(--reviewer); border: 1px solid rgba(226,232,240,0.28); }
  .tag.rel { background: rgba(88,166,255,0.18); color: var(--author); }
  .repro {
    background: #0a101b; border: 1px dashed var(--border); border-radius: 8px; padding: 10px;
    font-size: 11px; color: var(--muted); margin-top: 10px;
  }
  .repro code {
    display: block; margin-top: 6px; padding: 6px 8px; border-radius: 5px;
    background: #060a11; color: var(--pkg); font-family: ui-monospace, SFMono-Regular, monospace;
    font-size: 10.5px; overflow-x: auto;
  }
  @media (max-width: 900px) {
    main { flex-direction: column; }
    aside { flex: 0 0 46vh; width: 100%; max-width: 100%; height: 46vh; border-left: 0; border-top: 1px solid var(--border); }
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
    <button data-filter="external">Upstream OSS</button>
    <button data-filter="merged">Merged PRs + Reviewers</button>
    <button data-filter="own">Own Projects</button>
    <button data-filter="packaged">Packages &amp; MCPs</button>
  </div>
  <div class="btn-group">
    <div class="segmented" id="layout-group" role="group" aria-label="Graph Layout">
      <button class="active" data-layout="layered">Layered</button>
      <button data-layout="force">Force</button>
    </div>
    <button id="btn-zoom-in" class="icon-btn" title="Zoom In (+)">+</button>
    <button id="btn-zoom-out" class="icon-btn" title="Zoom Out (-)">−</button>
    <button id="btn-fit" title="Auto-Fit Graph (0)">Fit</button>
    <button id="btn-reset" title="Reset Filter & Focus">Reset</button>
  </div>
</div>

<main>
  <div id="stage-wrap">
    <canvas id="graph"></canvas>
    <div class="stage-hud" id="stage-hud"></div>
    <div id="drawer"></div>
    <div class="stage-legend">
      <span><i class="dot" style="background:#58a6ff"></i>Author</span>
      <span><i class="dot" style="background:#f59e0b"></i>Upstream OSS</span>
      <span><i class="dot" style="background:#10b981"></i>Verified Pkg / MCP</span>
      <span><i class="dot" style="background:#38bdf8"></i>Own Project</span>
      <span><i class="dot" style="background:#a855f7"></i>Merged PR</span>
      <span><i class="dot" style="background:#84cc16"></i>Open PR</span>
      <span><i class="dot" style="background:#ef4444"></i>Issue</span>
      <span><i class="dot" style="background:#e2e8f0"></i>Reviewer / Governance</span>
    </div>
  </div>
  <aside id="sidebar">
    <div class="sidebar-search">
      <input id="sidebar-filter" type="search" placeholder="Search repos, PRs, artifacts, or reviewers..." />
    </div>
    <section id="sec-ext">
      <div class="sec-title"><span>Upstream Open-Source Contributions</span><span id="ext-cnt"></span></div>
      <div id="ext-list"></div>
    </section>
    <section id="sec-rev">
      <div class="sec-title"><span>Verified Upstream Reviewers &amp; Maintainers</span><span id="rev-cnt"></span></div>
      <div id="rev-list"></div>
    </section>
    <section id="sec-own">
      <div class="sec-title"><span>Curated Own Projects &amp; Verified Packages</span><span id="own-cnt"></span></div>
      <div id="own-list"></div>
    </section>
    <section id="sec-schema">
      <div class="sec-title"><span>Data Contract &amp; Inclusion Rules</span><span id="exc-cnt"></span></div>
      <div class="card" id="schema-box"></div>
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

// Single Source of Truth UI State
const state = {
  filter: "all",       // "all" | "external" | "merged" | "own" | "packaged"
  layout: "layered",   // "layered" | "force"
  search: "",
  selectedId: null,
  isolate: false,      // true => show only locked lineage path cleanly laid out
};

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
function makeFocusPill(text, cls, targetNodeId, fallbackNodeId) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "tag" + (cls ? " " + cls : "");
  b.textContent = text;
  b.title = "Focus this item in the graph";
  b.addEventListener("click", (ev) => {
    ev.stopPropagation();
    focusNodeById(targetNodeId, fallbackNodeId);
  });
  return b;
}

// 1. Header & KPIs (exact population metrics)
document.getElementById("avatar-init").textContent = (REPORT.login || "G").slice(0, 1).toUpperCase();
const ht = document.getElementById("hero-title");
ht.appendChild(makeLink("@" + REPORT.login + (REPORT.name ? " — " + REPORT.name : ""), REPORT.url));
const badge = document.createElement("span");
badge.className = "pill";
badge.textContent = "Powered by Relate by Neo4j";
ht.appendChild(badge);

const langs = Object.entries(REPORT.languages || {}).slice(0, 4).map(([k, v]) => k + " (" + v + ")").join(" · ");
const spanTxt = REPORT.earliest_activity ? ("Active " + REPORT.earliest_activity + " → " + (REPORT.latest_activity || REPORT.generated_at)) : "";
document.getElementById("hero-sub").textContent = [REPORT.bio, spanTxt, langs].filter(Boolean).join("  ·  ");

const t = REPORT.totals || {};
const kpis = [
  { v: t.upstream_merged_prs || 0, l: "Upstream Merged", c: "upstream" },
  { v: t.upstream_open_prs || 0, l: "Upstream Open", c: "upstream" },
  { v: t.published_packages || 0, l: "Verified Pkgs/MCP", c: "pkg" },
  { v: t.own_merged_prs || 0, l: "Own Merged PRs", c: "merged" },
  { v: (REPORT.own_repos || []).length, l: "Curated Projects", c: "project" },
  { v: t.upstream_reviewers || 0, l: "Reviewers", c: "" },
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

// 2. Canvas Engine
const canvas = document.getElementById("graph");
const ctx = canvas.getContext("2d");
const CARD_W = 222, CARD_H = 58;
const COL_LABELS = ["AUTHOR", "REPOSITORIES", "PRs & ISSUES (HIGHLIGHTS)", "UPSTREAM REVIEWERS"];
let width = 800, height = 600, dpr = window.devicePixelRatio || 1, panX = 0, panY = 0, scale = 1;
let nodes = [], edges = [], colMeta = [];
let hovered = null, selected = null;
let dragCandidate = null, dragging = null, dragMoved = false, dragStartX = 0, dragStartY = 0, dragOffX = 0, dragOffY = 0;
let panning = false, panMoved = false, lastX = 0, lastY = 0;
let forceAlpha = 0, needsRedraw = true;

function activeLineage() {
  return computeLineage(selected, edges);
}

function updateStageHud() {
  const hud = document.getElementById("stage-hud");
  if (!hud) return;
  hud.textContent = "";
  if (selected) {
    hud.classList.add("locked");
    const badge = document.createElement("span");
    badge.className = "lock-badge";
    badge.textContent = "LOCKED";
    hud.appendChild(badge);

    const ttl = document.createElement("span");
    ttl.className = "hud-title";
    ttl.textContent = selected.title.slice(0, 34);
    hud.appendChild(ttl);

    const isoBtn = document.createElement("button");
    isoBtn.type = "button";
    isoBtn.className = "hud-btn" + (state.isolate ? " active" : "");
    isoBtn.textContent = state.isolate ? "Isolated ✓" : "Isolate Path";
    isoBtn.title = "Hide unrelated cards and center only this path";
    isoBtn.addEventListener("click", (ev) => { ev.stopPropagation(); toggleIsolate(); });
    hud.appendChild(isoBtn);

    const fitBtn = document.createElement("button");
    fitBtn.type = "button";
    fitBtn.className = "hud-btn";
    fitBtn.textContent = "Fit Path";
    fitBtn.title = "Zoom to frame the full highlighted path";
    fitBtn.addEventListener("click", (ev) => { ev.stopPropagation(); fitLockedPath(); });
    hud.appendChild(fitBtn);

    const unBtn = document.createElement("button");
    unBtn.type = "button";
    unBtn.className = "hud-btn unlock";
    unBtn.textContent = "Unlock ×";
    unBtn.title = "Unlock path (Esc)";
    unBtn.addEventListener("click", (ev) => { ev.stopPropagation(); unlockSelection(); });
    hud.appendChild(unBtn);
  } else {
    hud.classList.remove("locked");
    hud.textContent = nodes.length + " nodes · " + edges.length + " edges · Click any card to lock path · Drag canvas to pan";
  }
}

function resize() {
  dpr = window.devicePixelRatio || 1;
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
  if (n.label === "Repo") {
    if (n.external) return "#f59e0b";
    return n.tier === "published_package" ? "#10b981" : "#38bdf8";
  }
  if (n.label === "PullRequest") return n.state === "merged" ? "#a855f7" : "#84cc16";
  if (n.label === "Issue") return "#ef4444";
  if (n.label === "Person") return "#e2e8f0";
  return "#58a6ff";
}

function repoMatchesFilter(r, isExt, mode) {
  if (mode === "all") return true;
  if (mode === "external") return isExt;
  if (mode === "own") return !isExt;
  if (mode === "packaged") return !isExt && r.tier === "published_package";
  if (mode === "merged") return (r.total_merged_prs || r.merged_prs || 0) > 0;
  return true;
}

function buildGraphFromState() {
  const mode = state.filter;
  const rawNodes = (REPORT.subgraph && REPORT.subgraph.nodes) || [];
  const rawEdges = (REPORT.subgraph && REPORT.subgraph.edges) || [];
  const keepIds = new Set();

  rawNodes.forEach((n) => {
    if (n.focus) { keepIds.add(n.id); return; }
    if (mode === "all") keepIds.add(n.id);
    else if (mode === "external" && n.scope === "external") keepIds.add(n.id);
    else if (mode === "own" && n.scope === "own") keepIds.add(n.id);
    else if (mode === "packaged" && n.packaged) keepIds.add(n.id);
    else if (mode === "merged") {
      if (n.label === "PullRequest" && n.state === "merged") keepIds.add(n.id);
      if (n.label === "Repo" && (n.merged_prs || 0) > 0) keepIds.add(n.id);
      if (n.label === "Person" && !n.focus) keepIds.add(n.id);
    }
  });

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

  selected = state.selectedId ? (map.get(state.selectedId) || null) : null;
  if (!selected) { state.selectedId = null; state.isolate = false; hideDrawer(); }
  updateStageHud();
  applyLayout();
}

function layoutNodeList(listToPlace) {
  const cols = new Map();
  listToPlace.forEach((n) => {
    const c = Number.isInteger(n.column) ? n.column : 1;
    if (!cols.has(c)) cols.set(c, []);
    cols.get(c).push(n);
  });
  const sortedCols = Array.from(cols.keys()).sort((a, b) => a - b);
  const MAX_ROWS = 6;
  const subGapX = CARD_W + 34;
  const colGapX = 116;
  const rowGapY = CARD_H + 20;

  colMeta = [];
  let cursorX = 0;
  sortedCols.forEach((cIdx) => {
    const list = cols.get(cIdx);
    const subCols = Math.max(1, Math.ceil(list.length / MAX_ROWS));
    const perSub = Math.ceil(list.length / subCols);
    const groupW = (subCols - 1) * subGapX + CARD_W;
    const groupStartX = cursorX + CARD_W / 2;
    colMeta.push({ col: cIdx, cx: cursorX + groupW / 2 });

    list.forEach((n, idx) => {
      const sc = Math.floor(idx / perSub);
      const row = idx % perSub;
      const rowsInThisSub = Math.min(perSub, list.length - sc * perSub);
      const totalH = (rowsInThisSub - 1) * rowGapY;
      n.x = groupStartX + sc * subGapX;
      n.y = row * rowGapY - totalH / 2;
      n.vx = 0; n.vy = 0;
    });
    cursorX += groupW + colGapX;
  });

  if (listToPlace.length) {
    let minX = Infinity, maxX = -Infinity;
    listToPlace.forEach((n) => { minX = Math.min(minX, n.x); maxX = Math.max(maxX, n.x); });
    const mid = (minX + maxX) / 2;
    listToPlace.forEach((n) => { n.x -= mid; });
    colMeta.forEach((m) => { m.cx -= mid; });
  }
}

function applyLayout() {
  if (state.isolate && selected) {
    const { litNodes } = computeLineage(selected, edges);
    const subset = nodes.filter((n) => litNodes.has(n.id));
    layoutNodeList(subset);
    forceAlpha = 0;
    fitNodesToView(subset);
    return;
  }
  layoutNodeList(nodes);
  forceAlpha = state.layout === "force" ? 1.0 : 0;
  fitNodesToView(nodes);
}

function fitNodesToView(targetNodes) {
  const list = (targetNodes && targetNodes.length) ? targetNodes : nodes;
  if (!list.length) return;
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  list.forEach((n) => {
    minX = Math.min(minX, n.x - CARD_W / 2);
    maxX = Math.max(maxX, n.x + CARD_W / 2);
    minY = Math.min(minY, n.y - CARD_H / 2 - 34);
    maxY = Math.max(maxY, n.y + CARD_H / 2);
  });
  const padTop = 64, padBottom = 56, padX = 64;
  const availW = Math.max(240, width - padX * 2);
  const availH = Math.max(180, height - padTop - padBottom);
  const bw = Math.max(260, maxX - minX);
  const bh = Math.max(160, maxY - minY);
  scale = Math.max(0.28, Math.min(1.12, Math.min(availW / bw, availH / bh)));
  panX = width / 2 - ((minX + maxX) / 2) * scale;
  panY = padTop + availH / 2 - ((minY + maxY) / 2) * scale;
  needsRedraw = true;
}

function fitToView() {
  if (state.isolate && selected) {
    fitLockedPath();
  } else {
    fitNodesToView(nodes);
  }
}

function fitLockedPath() {
  if (!selected) { fitNodesToView(nodes); return; }
  const { litNodes } = computeLineage(selected, edges);
  const subset = nodes.filter((n) => litNodes.has(n.id));
  fitNodesToView(subset.length ? subset : [selected]);
}

function zoomBy(factor) {
  const cx = width / 2, cy = height / 2;
  const ns = Math.max(0.22, Math.min(2.6, scale * factor));
  panX = cx - (cx - panX) * (ns / scale);
  panY = cy - (cy - panY) * (ns / scale);
  scale = ns;
  needsRedraw = true;
}

function toWorld(sx, sy) { return { x: (sx - panX) / scale, y: (sy - panY) / scale }; }
function hitTest(wx, wy) {
  const lockedLit = selected ? computeLineage(selected, edges).litNodes : null;
  for (let i = nodes.length - 1; i >= 0; i--) {
    const n = nodes[i];
    if (lockedLit && !lockedLit.has(n.id)) continue;
    if (Math.abs(wx - n.x) <= CARD_W / 2 && Math.abs(wy - n.y) <= CARD_H / 2) return n;
  }
  return null;
}

function computeLineage(spot, edgeList) {
  const litNodes = new Set();
  const litEdges = new Set();
  if (!spot) return { litNodes, litEdges };
  litNodes.add(spot.id);

  // 1. Walk upstream (incoming edges) all the way back to origin (Author)
  const upVisited = new Set([spot.id]);
  const upQueue = [spot];
  while (upQueue.length) {
    const cur = upQueue.shift();
    edgeList.forEach((e) => {
      if (e.dst === cur) {
        litEdges.add(e);
        litNodes.add(e.src.id);
        if (!upVisited.has(e.src.id)) {
          upVisited.add(e.src.id);
          upQueue.push(e.src);
        }
      }
    });
  }

  // 2. Walk downstream (outgoing edges) to illuminate full child branch
  const downVisited = new Set([spot.id]);
  const downQueue = [spot];
  while (downQueue.length) {
    const cur = downQueue.shift();
    edgeList.forEach((e) => {
      if (e.src === cur) {
        litEdges.add(e);
        litNodes.add(e.dst.id);
        if (!downVisited.has(e.dst.id)) {
          downVisited.add(e.dst.id);
          downQueue.push(e.dst);
        }
      }
    });
  }

  return { litNodes, litEdges };
}

function lineagePathToOrigin(spot, edgeList) {
  if (!spot || spot.focus) return [];
  const chain = [spot];
  const seen = new Set([spot.id]);
  let cur = spot;
  for (let step = 0; step < 8; step++) {
    const inc = edgeList.find((e) => e.dst === cur && !seen.has(e.src.id));
    if (!inc) break;
    seen.add(inc.src.id);
    chain.push(inc.src);
    cur = inc.src;
    if (cur.focus) break;
  }
  return chain.reverse();
}

function showDrawer(n) {
  const el = document.getElementById("drawer");
  el.textContent = "";
  const topRow = document.createElement("div");
  topRow.style.display = "flex"; topRow.style.justifyContent = "space-between"; topRow.style.alignItems = "flex-start"; topRow.style.gap = "8px";
  const h = document.createElement("h4"); h.textContent = n.title; topRow.appendChild(h);
  const closeBtn = document.createElement("button");
  closeBtn.type = "button"; closeBtn.textContent = "×"; closeBtn.title = "Unlock selection (Esc)";
  closeBtn.style.padding = "1px 6px"; closeBtn.style.fontSize = "13px"; closeBtn.style.flexShrink = "0";
  closeBtn.addEventListener("click", unlockSelection);
  topRow.appendChild(closeBtn);
  el.appendChild(topRow);
  const path = lineagePathToOrigin(n, edges);
  if (path.length > 1) {
    const lp = document.createElement("div"); lp.className = "muted";
    lp.textContent = "Path: " + path.map((p) => p.focus ? ("@" + REPORT.login) : p.title.split(":")[0]).join(" → ");
    el.appendChild(lp);
  }
  const sub = document.createElement("div"); sub.className = "muted";
  const bits = [n.label];
  if (n.external) bits.push("Upstream OSS");
  if (n.language) bits.push(n.language);
  if (n.stars) bits.push("★ " + n.stars);
  if (n.merged_prs) bits.push(n.merged_prs + " merged PRs");
  if (n.total_commits) bits.push(n.total_commits + " commits");
  if (n.latest_tag) bits.push(n.latest_tag);
  if (n.state) bits.push(n.state.toUpperCase());
  if (n.governance_role) bits.push(n.governance_role);
  if (n.first_date) bits.push("since " + n.first_date);
  if (n.created_at) bits.push(n.created_at);
  if (n.approvals) bits.push(n.approvals + " approval(s)");
  sub.textContent = bits.join(" · ");
  el.appendChild(sub);

  if (n.artifacts && n.artifacts.length) {
    const ar = document.createElement("div"); ar.className = "topic-row"; ar.style.marginBottom = "6px";
    n.artifacts.forEach((a) => {
      const lbl = a.kind.toUpperCase() + ": " + a.name;
      if (a.registry_url && safeUrl(a.registry_url)) {
        const lnk = makeLink(lbl + " ↗", a.registry_url);
        lnk.className = "tag pkg";
        ar.appendChild(lnk);
      } else {
        ar.appendChild(makeTag(lbl, "pkg"));
      }
    });
    el.appendChild(ar);
  }
  if (n.inclusion_reason) {
    const inc = document.createElement("div"); inc.className = "muted";
    inc.textContent = "Included via: " + n.inclusion_reason;
    el.appendChild(inc);
  }
  if (n.description) {
    const desc = document.createElement("div"); desc.className = "muted";
    desc.textContent = n.description; el.appendChild(desc);
  }
  if (n.url && safeUrl(n.url)) {
    el.appendChild(makeLink("Verify live on GitHub ↗", n.url));
  }
  el.style.display = "block";
}
function hideDrawer() { document.getElementById("drawer").style.display = "none"; }

function lockNode(target, opts) {
  if (!target) return;
  const o = opts || {};
  state.selectedId = target.id;
  selected = target;
  hovered = null;
  showDrawer(target);
  highlightSelectedCard();
  if (state.isolate) {
    applyLayout();
  } else if (o.fit) {
    fitLockedPath();
  }
  updateStageHud();
  needsRedraw = true;
}

function unlockSelection() {
  const wasIsolated = state.isolate;
  selected = null;
  hovered = null;
  state.selectedId = null;
  state.isolate = false;
  hideDrawer();
  highlightSelectedCard();
  if (wasIsolated) {
    applyLayout();
  }
  updateStageHud();
  needsRedraw = true;
}

function toggleIsolate() {
  if (!selected) return;
  state.isolate = !state.isolate;
  applyLayout();
  updateStageHud();
  needsRedraw = true;
}

function focusNodeById(nid, fallbackId) {
  let target = nodes.find((n) => n.id === nid);
  if (!target) {
    const existsInAll = ((REPORT.subgraph && REPORT.subgraph.nodes) || []).some((n) => n.id === nid);
    if (existsInAll) {
      state.filter = "all";
      state.isolate = false;
      syncToolbarButtons();
      buildGraphFromState();
      renderSidebar();
      target = nodes.find((n) => n.id === nid);
    }
  }
  if (!target && fallbackId) {
    target = nodes.find((n) => n.id === fallbackId);
  }
  if (!target) return;
  lockNode(target, { fit: true });
}

function highlightSelectedCard() {
  document.querySelectorAll("#sidebar .card[data-node-id]").forEach((c) => {
    c.classList.toggle("selected", c.dataset.nodeId === state.selectedId);
  });
}

canvas.addEventListener("mousedown", (ev) => {
  const r = canvas.getBoundingClientRect();
  const w = toWorld(ev.clientX - r.left, ev.clientY - r.top);
  const hit = hitTest(w.x, w.y);
  lastX = ev.clientX; lastY = ev.clientY;
  dragStartX = ev.clientX; dragStartY = ev.clientY;
  panMoved = false; dragMoved = false;
  if (hit) {
    dragCandidate = hit;
    dragOffX = hit.x - w.x;
    dragOffY = hit.y - w.y;
  } else {
    dragCandidate = null;
    panning = true;
    canvas.style.cursor = "grabbing";
  }
});
window.addEventListener("mousemove", (ev) => {
  const r = canvas.getBoundingClientRect();
  if (dragCandidate) {
    if (!dragMoved && Math.hypot(ev.clientX - dragStartX, ev.clientY - dragStartY) > 5) {
      dragMoved = true;
      dragging = dragCandidate;
    }
    if (dragging) {
      const w = toWorld(ev.clientX - r.left, ev.clientY - r.top);
      dragging.x = w.x + dragOffX;
      dragging.y = w.y + dragOffY;
      needsRedraw = true;
    }
  } else if (panning) {
    const dx = ev.clientX - lastX, dy = ev.clientY - lastY;
    if (Math.hypot(dx, dy) > 2) panMoved = true;
    panX += dx; panY += dy;
    lastX = ev.clientX; lastY = ev.clientY; needsRedraw = true;
  } else if (ev.target === canvas) {
    const w = toWorld(ev.clientX - r.left, ev.clientY - r.top);
    const hit = hitTest(w.x, w.y);
    canvas.style.cursor = hit ? "pointer" : "grab";
    if (!selected && hit !== hovered) {
      hovered = hit;
      needsRedraw = true;
    }
  }
});
window.addEventListener("mouseup", () => {
  if (dragCandidate && !dragMoved) {
    lockNode(dragCandidate, { fit: false });
  }
  dragCandidate = null; dragging = null; dragMoved = false;
  panning = false; panMoved = false;
  canvas.style.cursor = "grab";
});
canvas.addEventListener("mouseleave", () => {
  if (hovered) { hovered = null; needsRedraw = true; }
});
canvas.addEventListener("dblclick", (ev) => {
  const r = canvas.getBoundingClientRect();
  const w = toWorld(ev.clientX - r.left, ev.clientY - r.top);
  if (!hitTest(w.x, w.y) && selected) {
    unlockSelection();
  }
});
canvas.addEventListener("wheel", (ev) => {
  ev.preventDefault();
  const r = canvas.getBoundingClientRect();
  const mx = ev.clientX - r.left, my = ev.clientY - r.top;
  const f = ev.deltaY < 0 ? 1.12 : 0.89;
  const ns = Math.max(0.22, Math.min(2.6, scale * f));
  panX = mx - (mx - panX) * (ns / scale);
  panY = my - (my - panY) * (ns / scale);
  scale = ns; needsRedraw = true;
}, { passive: false });

window.addEventListener("keydown", (ev) => {
  if (document.activeElement && document.activeElement.tagName === "INPUT") return;
  if (ev.key === "+" || ev.key === "=") zoomBy(1.2);
  else if (ev.key === "-") zoomBy(0.83);
  else if (ev.key === "0") fitToView();
  else if (ev.key === "Escape" && selected) unlockSelection();
});

function roundRect(x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y); ctx.lineTo(x + w - r, y); ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r); ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h); ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r); ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

function stepForce() {
  if (state.layout !== "force" || state.isolate || forceAlpha < 0.015) return;
  for (let i = 0; i < nodes.length; i++) {
    for (let j = i + 1; j < nodes.length; j++) {
      const a = nodes[i], b = nodes[j];
      const dx = b.x - a.x, dy = b.y - a.y, dist = Math.hypot(dx, dy) || 1;
      const rep = (dist < 250 ? 48000 : 18000) / (dist * dist);
      const fx = (dx / dist) * rep * forceAlpha, fy = (dy / dist) * rep * forceAlpha;
      a.vx -= fx; a.vy -= fy; b.vx += fx; b.vy += fy;
    }
  }
  edges.forEach((e) => {
    const dx = e.dst.x - e.src.x, dy = e.dst.y - e.src.y, dist = Math.hypot(dx, dy) || 1;
    const f = (dist - 270) * 0.025 * forceAlpha;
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

function drawEdgeCurve(e, isLit, hasSpot) {
  const sx = e.src.x + (e.dst.x >= e.src.x ? CARD_W / 2 : -CARD_W / 2);
  const sy = e.src.y;
  const tx = e.dst.x + (e.dst.x >= e.src.x ? -CARD_W / 2 : CARD_W / 2);
  const ty = e.dst.y;
  const midX = (sx + tx) / 2;
  ctx.beginPath();
  ctx.moveTo(sx, sy);
  ctx.bezierCurveTo(midX, sy, midX, ty, tx, ty);
  ctx.strokeStyle = e.type === "APPROVED" ? "#10b981" : (e.type === "MERGED" ? "#a855f7" : (e.type === "REPORTED" ? "#ef4444" : "#445b82"));
  ctx.lineWidth = (hasSpot && isLit) ? 2.5 : 1.25;
  ctx.stroke();

  if (isLit) {
    const angle = Math.atan2(ty - sy, tx - midX);
    const ah = 6.5;
    ctx.beginPath();
    ctx.moveTo(tx, ty);
    ctx.lineTo(tx - ah * Math.cos(angle - 0.45), ty - ah * Math.sin(angle - 0.45));
    ctx.lineTo(tx - ah * Math.cos(angle + 0.45), ty - ah * Math.sin(angle + 0.45));
    ctx.closePath();
    ctx.fillStyle = ctx.strokeStyle;
    ctx.fill();
  }
}

function drawNodeCard(n) {
  const x = n.x - CARD_W / 2, y = n.y - CARD_H / 2;
  const acc = nodeAccent(n);

  roundRect(x, y, CARD_W, CARD_H, 8);
  ctx.fillStyle = (n === selected || (!selected && n === hovered)) ? "#19263d" : "#111a2b";
  ctx.fill();
  ctx.lineWidth = (n === selected || n.focus) ? 2.2 : 1.1;
  ctx.strokeStyle = (n === selected || (!selected && n === hovered)) ? acc : "#2a3b58";
  ctx.stroke();

  roundRect(x, y, 5, CARD_H, 3);
  ctx.fillStyle = acc; ctx.fill();

  ctx.font = "700 9.5px -apple-system, sans-serif";
  ctx.fillStyle = acc;
  let badgeTxt = n.label.toUpperCase();
  if (n.label === "Repo") {
    if (n.external) badgeTxt = "UPSTREAM OSS";
    else if (n.tier === "published_package") badgeTxt = "VERIFIED PKG / MCP";
    else badgeTxt = "PORTFOLIO PROJECT";
  }
  if (n.label === "PullRequest") badgeTxt = "PR · " + (n.state || "").toUpperCase();
  if (n.label === "Person" && n.governance_role) badgeTxt = "REVIEWER · " + n.governance_role.toUpperCase();
  ctx.fillText(badgeTxt.slice(0, 28), x + 13, y + 16);

  ctx.font = "600 11.5px -apple-system, sans-serif";
  ctx.fillStyle = "#e6edf3";
  const tStr = n.title.length > 27 ? n.title.slice(0, 25) + "…" : n.title;
  ctx.fillText(tStr, x + 13, y + 34);

  ctx.font = "500 10px -apple-system, sans-serif";
  ctx.fillStyle = "#8b9bb4";
  let sub = "";
  if (n.label === "Repo") {
    sub = [
      n.latest_tag || n.language,
      n.merged_prs ? (n.merged_prs + " PRs") : (n.total_commits ? (n.total_commits + " commits") : ""),
      n.first_date ? ("since " + n.first_date) : "",
    ].filter(Boolean).join(" · ");
  } else if (n.created_at) sub = n.created_at;
  else if (n.prs_reviewed) sub = n.prs_reviewed + " PR(s) reviewed" + (n.approvals ? (" · " + n.approvals + " approved") : "");
  ctx.fillText(sub.slice(0, 34), x + 13, y + 49);
}

function draw() {
  if (state.layout === "force" && !state.isolate && forceAlpha >= 0.015) stepForce();
  if (!needsRedraw) { requestAnimationFrame(draw); return; }
  needsRedraw = false;

  // Hovering NEVER dims the graph or switches paths — only explicit click/selection locks a path!
  const spot = selected;
  const { litNodes, litEdges } = computeLineage(spot, edges);
  const isolated = !!(state.isolate && selected);

  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.save();
  ctx.translate(panX, panY);
  ctx.scale(scale, scale);

  const visibleNodes = isolated ? nodes.filter((n) => litNodes.has(n.id)) : nodes;
  if ((state.layout === "layered" || isolated) && visibleNodes.length) {
    let topY = Infinity;
    visibleNodes.forEach((n) => { topY = Math.min(topY, n.y - CARD_H / 2); });
    ctx.globalAlpha = 1.0;
    ctx.font = "700 11px -apple-system, sans-serif";
    ctx.fillStyle = "rgba(139,155,180,0.85)";
    ctx.textAlign = "center";
    colMeta.forEach((m) => {
      const lbl = COL_LABELS[m.col] || "";
      if (lbl) ctx.fillText(lbl, m.cx, topY - 18);
    });
    ctx.textAlign = "left";
  }

  // Pass 1: Dimmed background edges & nodes (skipped when isolated!)
  if (spot && !isolated) {
    ctx.globalAlpha = 0.07;
    edges.forEach((e) => { if (!litEdges.has(e)) drawEdgeCurve(e, false, true); });
    ctx.globalAlpha = 0.09;
    nodes.forEach((n) => { if (!litNodes.has(n.id)) drawNodeCard(n); });
  }

  // Pass 2: Lit edges
  ctx.globalAlpha = 0.94;
  edges.forEach((e) => {
    const isLit = !spot || litEdges.has(e);
    if (isLit) drawEdgeCurve(e, true, !!spot);
  });

  // Pass 3: Lit cards
  ctx.globalAlpha = 1.0;
  nodes.forEach((n) => {
    const isLit = !spot || litNodes.has(n.id);
    if (isLit) drawNodeCard(n);
  });

  // Pass 4: Edge label pills rendered ON TOP of everything (never hidden behind cards!)
  ctx.globalAlpha = 1.0;
  edges.forEach((e) => {
    const isLit = !spot || litEdges.has(e);
    if (!isLit) return;
    if (!spot && edges.length > 20) return;
    const sx = e.src.x + (e.dst.x >= e.src.x ? CARD_W / 2 : -CARD_W / 2);
    const tx = e.dst.x + (e.dst.x >= e.src.x ? -CARD_W / 2 : CARD_W / 2);
    const lx = (sx + tx) / 2, ly = (e.src.y + e.dst.y) / 2;
    ctx.font = "700 9.5px -apple-system, sans-serif";
    const tw = ctx.measureText(e.type).width + 10;
    roundRect(lx - tw / 2, ly - 8.5, tw, 17, 4);
    ctx.fillStyle = "#0b111d"; ctx.fill();
    ctx.strokeStyle = e.type === "APPROVED" ? "#10b981" : (e.type === "MERGED" ? "#a855f7" : "rgba(88,166,255,0.55)");
    ctx.lineWidth = 1.0; ctx.stroke();
    ctx.fillStyle = e.type === "APPROVED" ? "#10b981" : (e.type === "MERGED" ? "#d8b4fe" : "#dce6f5");
    ctx.textAlign = "center"; ctx.fillText(e.type, lx, ly + 3.2); ctx.textAlign = "left";
  });

  ctx.restore();
  requestAnimationFrame(draw);
}

// 3. Synchronized Right Sidebar (always reflects state.filter + state.search!)
function renderRepoCard(r, isExt) {
  const card = document.createElement("div");
  card.className = "card clickable";
  card.dataset.nodeId = "Repo:" + r.full_name;
  card.addEventListener("click", () => focusNodeById("Repo:" + r.full_name));

  const hdr = document.createElement("div"); hdr.className = "card-hdr";
  const lnk = makeLink(r.full_name, r.url);
  lnk.addEventListener("click", (e) => e.stopPropagation());
  hdr.appendChild(lnk);
  if (r.language) hdr.appendChild(makeTag(r.language, isExt ? "upstream" : (r.tier === "published_package" ? "pkg" : "")));
  card.appendChild(hdr);

  // Exact population metrics (never truncated!)
  const meta = document.createElement("div"); meta.className = "card-meta";
  const parts = [];
  const totMerged = r.total_merged_prs || r.merged_prs || 0;
  const totOpen = r.total_open_prs || r.open_prs || 0;
  const totCommits = r.total_commits || r.commit_count || 0;
  if (totMerged) parts.push(totMerged + " merged PRs");
  if (totOpen) parts.push(totOpen + " open PRs");
  if (r.issues_authored) parts.push(r.issues_authored + " issue(s)");
  if (totCommits) parts.push(totCommits + " commits");
  if (r.stars) parts.push("★ " + r.stars);
  const dt = (r.started_at || r.first_commit_at || r.first_activity || r.created_at || "").slice(0, 10);
  if (dt) parts.push((isExt ? "first PR/issue: " : "since ") + dt);
  meta.textContent = parts.join(" · ");
  card.appendChild(meta);

  // Clickable verified artifacts + latest release tag
  const hasPills = (r.artifacts && r.artifacts.length) || r.latest_tag;
  if (hasPills) {
    const ar = document.createElement("div"); ar.className = "topic-row";
    if (r.latest_tag) {
      if (r.latest_release_url && safeUrl(r.latest_release_url)) {
        const tl = makeLink(r.latest_tag + " ↗", r.latest_release_url);
        tl.className = "tag rel";
        tl.addEventListener("click", (e) => e.stopPropagation());
        ar.appendChild(tl);
      } else {
        ar.appendChild(makeTag(r.latest_tag, "rel"));
      }
    }
    (r.artifacts || []).forEach((a) => {
      const lbl = a.kind.toUpperCase() + ": " + a.name;
      if (a.registry_url && safeUrl(a.registry_url)) {
        const al = makeLink(lbl + " ↗", a.registry_url);
        al.className = "tag pkg";
        al.addEventListener("click", (e) => e.stopPropagation());
        ar.appendChild(al);
      } else {
        ar.appendChild(makeTag(lbl, "pkg"));
      }
    });
    card.appendChild(ar);
  }

  // PR/Issue highlight items (each badge focuses that exact node in the graph!)
  const prCap = isExt ? 5 : 2;
  const prsAll = r.prs || [];
  const prsShown = (state.filter === "merged" ? prsAll.filter((p) => p.state === "merged") : prsAll).slice(0, prCap);
  const issuesShown = (isExt && state.filter !== "merged") ? (r.issues || []).slice(0, 3) : [];
  if (prsShown.length || issuesShown.length) {
    if (!isExt && (totMerged + totOpen) > prsShown.length) {
      const sn = document.createElement("div"); sn.className = "sample-note";
      sn.textContent = "Showing latest " + prsShown.length + " highlight(s) of " + (totMerged + totOpen) + " total PRs:";
      card.appendChild(sn);
    }
    const ul = document.createElement("ul"); ul.className = "pr-list";
    prsShown.forEach((p) => {
      const li = document.createElement("li");
      li.appendChild(makeFocusPill(p.state.toUpperCase(), p.state === "merged" ? "merged" : "open", "PR:" + p.key, "Repo:" + r.full_name));
      const a = makeLink("#" + p.number + " " + p.title, p.url);
      a.addEventListener("click", (e) => e.stopPropagation());
      li.appendChild(a); ul.appendChild(li);
    });
    issuesShown.forEach((iss) => {
      const li = document.createElement("li");
      li.appendChild(makeFocusPill("ISSUE", "issue", "Issue:" + iss.key, "Repo:" + r.full_name));
      const a = makeLink("#" + iss.number + " " + iss.title, iss.url);
      a.addEventListener("click", (e) => e.stopPropagation());
      li.appendChild(a); ul.appendChild(li);
    });
    card.appendChild(ul);
  }
  return card;
}

function matchesSearch(hay) {
  return !state.search || hay.toLowerCase().includes(state.search);
}

function renderSidebar() {
  const mode = state.filter;

  // Upstream section
  const showExt = (mode === "all" || mode === "external" || mode === "merged");
  document.getElementById("sec-ext").style.display = showExt ? "" : "none";
  const extList = document.getElementById("ext-list");
  extList.textContent = "";
  const exts = (REPORT.external_repos || []).filter((r) =>
    repoMatchesFilter(r, true, mode) &&
    matchesSearch([r.full_name, r.language, r.description, (r.prs || []).map((p) => p.title).join(" ")].join(" "))
  );
  document.getElementById("ext-cnt").textContent = exts.length + " repo(s)";
  if (!exts.length) extList.textContent = "No matching upstream repositories.";
  else exts.forEach((r) => extList.appendChild(renderRepoCard(r, true)));

  // Reviewers section
  const showRev = (mode === "all" || mode === "external" || mode === "merged");
  document.getElementById("sec-rev").style.display = showRev ? "" : "none";
  const revList = document.getElementById("rev-list");
  revList.textContent = "";
  const revs = (REPORT.reviewers || []).filter((rv) =>
    matchesSearch([rv.login, rv.name, rv.governance_role, (rv.repos || []).join(" ")].join(" "))
  );
  document.getElementById("rev-cnt").textContent = revs.length + " person(s)";
  if (!revs.length) revList.textContent = "No matching reviewers.";
  else revs.forEach((rv) => {
    const card = document.createElement("div");
    card.className = "card clickable";
    card.dataset.nodeId = "Reviewer:" + rv.login;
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

  // Own Projects section
  const showOwn = (mode === "all" || mode === "own" || mode === "packaged" || mode === "merged");
  document.getElementById("sec-own").style.display = showOwn ? "" : "none";
  const ownList = document.getElementById("own-list");
  ownList.textContent = "";
  const owns = (REPORT.own_repos || []).filter((r) =>
    repoMatchesFilter(r, false, mode) &&
    matchesSearch([
      r.full_name, r.language, r.description, r.latest_tag,
      (r.topics || []).join(" "),
      (r.artifacts || []).map((a) => a.kind + " " + a.name).join(" "),
    ].join(" "))
  );
  document.getElementById("own-cnt").textContent = owns.length + " project(s)";
  if (!owns.length) ownList.textContent = "No matching projects for this filter.";
  else owns.forEach((r) => ownList.appendChild(renderRepoCard(r, false)));

  highlightSelectedCard();
}

// Render static Schema & Inclusion Rules once
(function initSchemaBox() {
  const schemaBox = document.getElementById("schema-box");
  const excList = REPORT.excluded_repos || [];
  document.getElementById("exc-cnt").textContent = excList.length + " excluded";
  const ulRules = document.createElement("ul"); ulRules.className = "pr-list";
  (REPORT.schema_rules || []).forEach((rule) => {
    const li = document.createElement("li"); li.className = "card-meta"; li.textContent = "• " + rule;
    ulRules.appendChild(li);
  });
  schemaBox.appendChild(ulRules);
  if (excList.length) {
    const det = document.createElement("details"); det.style.marginTop = "8px";
    const sum = document.createElement("summary"); sum.className = "card-meta"; sum.style.cursor = "pointer";
    sum.textContent = "Show " + excList.length + " excluded repo(s) (coursework / untagged)";
    det.appendChild(sum);
    const ulExc = document.createElement("ul"); ulExc.className = "pr-list";
    excList.forEach((ex) => {
      const li = document.createElement("li"); li.className = "card-meta";
      li.textContent = ex.full_name + " — " + ex.reason;
      ulExc.appendChild(li);
    });
    det.appendChild(ulExc);
    schemaBox.appendChild(det);
  }
})();

function syncToolbarButtons() {
  document.querySelectorAll("#filter-group button").forEach((b) => {
    b.classList.toggle("active", b.dataset.filter === state.filter);
  });
  document.querySelectorAll("#layout-group button").forEach((b) => {
    b.classList.toggle("active", b.dataset.layout === state.layout);
  });
}

function renderAll() {
  syncToolbarButtons();
  buildGraphFromState();
  renderSidebar();
}

// 4. Event Wiring
document.querySelectorAll("#filter-group button").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.filter = btn.dataset.filter;
    state.selectedId = null;
    state.isolate = false;
    renderAll();
  });
});
document.querySelectorAll("#layout-group button").forEach((btn) => {
  btn.addEventListener("click", () => {
    if (state.layout === btn.dataset.layout) return;
    state.layout = btn.dataset.layout;
    state.isolate = false;
    syncToolbarButtons();
    applyLayout();
    updateStageHud();
  });
});
document.getElementById("sidebar-filter").addEventListener("input", (ev) => {
  state.search = ev.target.value.trim().toLowerCase();
  renderSidebar();
});
document.getElementById("btn-zoom-in").addEventListener("click", () => zoomBy(1.22));
document.getElementById("btn-zoom-out").addEventListener("click", () => zoomBy(0.82));
document.getElementById("btn-fit").addEventListener("click", fitToView);
document.getElementById("btn-reset").addEventListener("click", () => {
  state.filter = "all";
  state.layout = "layered";
  state.search = "";
  state.selectedId = null;
  state.isolate = false;
  document.getElementById("sidebar-filter").value = "";
  hideDrawer();
  renderAll();
});

renderAll();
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
