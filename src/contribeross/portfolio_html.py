"""Zero-CDN standalone interactive HTML Graph Portfolio exporter.

Powered by the unified declarative SVG `ContriberossGraphViewer` engine
(`contribeross.graph_viewer`) with a single-source-of-truth UI state machine
(`state = { filter, layout, search, selectedId }`) keeping the graph and right
narrative panel strictly synchronized.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from contribeross.graph_viewer import GRAPH_VIEWER_CSS, GRAPH_VIEWER_JS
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
  .segmented button { border: 0; border-radius: 0; border-right: 1px solid var(--border); }
  .segmented button:last-child { border-right: 0; }
  button {
    background: var(--panel2); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 10px; font-size: 11.5px; font-weight: 600; cursor: pointer;
  }
  button:hover { border-color: var(--author); color: #fff; }
  button.active { background: #1f6feb; border-color: #388bfd; color: #fff; }
  button.icon-btn { min-width: 30px; padding: 5px 8px; font-size: 13px; }
  main { flex: 1 1 auto; display: flex; min-height: 0; overflow: hidden; }
  #stage-wrap { flex: 1 1 auto; position: relative; min-width: 0; min-height: 0; }
__GRAPH_VIEWER_CSS__
  .stage-legend {
    position: absolute; bottom: 12px; left: 14px; z-index: 6; display: flex; gap: 10px; flex-wrap: wrap;
    background: rgba(15,22,35,0.92); border: 1px solid var(--border); border-radius: 8px;
    padding: 6px 10px; font-size: 11px; color: var(--muted); pointer-events: none;
  }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 3px; margin-right: 4px; vertical-align: middle; }
  #drawer {
    display: none; margin: 0 0 14px;
    background: #141e30; border: 1px solid var(--author); border-radius: 10px;
    padding: 11px 12px; font-size: 12px; box-shadow: 0 6px 18px rgba(0,0,0,0.32);
  }
  #drawer .drawer-kicker {
    font-size: 10px; font-weight: 800; letter-spacing: 0.06em; text-transform: uppercase;
    color: var(--author); margin-bottom: 4px;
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
    <div id="drawer"></div>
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

__GRAPH_VIEWER_JS__

// Single Source of Truth UI State
const state = {
  filter: "all",       // "all" | "external" | "merged" | "own" | "packaged"
  layout: "layered",   // "layered" | "force"
  search: "",
  selectedId: null,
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
  b.title = "Lock & trace this item's full path in the graph";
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

// 2. Unified SVG Graph Viewer Instance
const COL_LABELS = ["AUTHOR", "REPOSITORIES", "PRs & ISSUES (HIGHLIGHTS)", "UPSTREAM REVIEWERS"];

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

function nodeBadge(n) {
  if (n.label === "Repo") {
    if (n.external) return "UPSTREAM OSS";
    if (n.tier === "published_package") return "VERIFIED PKG / MCP";
    return "PORTFOLIO PROJECT";
  }
  if (n.label === "PullRequest") return "PR · " + (n.state || "").toUpperCase();
  if (n.label === "Person" && n.governance_role) return "REVIEWER · " + n.governance_role.toUpperCase();
  return String(n.label || "").toUpperCase();
}

function nodeSubtitle(n) {
  if (n.label === "Repo") {
    return [
      n.latest_tag || n.language,
      n.merged_prs ? (n.merged_prs + " PRs") : (n.total_commits ? (n.total_commits + " commits") : ""),
      n.first_date ? ("since " + n.first_date) : "",
    ].filter(Boolean).join(" · ");
  }
  if (n.created_at) return n.created_at;
  if (n.prs_reviewed) return n.prs_reviewed + " PR(s) reviewed" + (n.approvals ? (" · " + n.approvals + " approved") : "");
  return "";
}

function showDrawer(n, pathNodes) {
  const el = document.getElementById("drawer");
  el.textContent = "";
  const kicker = document.createElement("div");
  kicker.className = "drawer-kicker";
  kicker.textContent = "Selected Node Inspector";
  el.appendChild(kicker);
  const topRow = document.createElement("div");
  topRow.style.display = "flex"; topRow.style.justifyContent = "space-between"; topRow.style.alignItems = "flex-start"; topRow.style.gap = "8px";
  const h = document.createElement("h4"); h.textContent = n.title; topRow.appendChild(h);
  const closeBtn = document.createElement("button");
  closeBtn.type = "button"; closeBtn.textContent = "×"; closeBtn.title = "Unlock selection (Esc)";
  closeBtn.style.padding = "1px 6px"; closeBtn.style.fontSize = "13px"; closeBtn.style.flexShrink = "0";
  closeBtn.addEventListener("click", () => viewer.unlock());
  topRow.appendChild(closeBtn);
  el.appendChild(topRow);

  if (pathNodes && pathNodes.length > 1) {
    const lp = document.createElement("div"); lp.className = "muted";
    lp.textContent = "Path: " + pathNodes.map((p) => p.focus ? ("@" + REPORT.login) : p.title.split(":")[0]).join(" → ");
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
  const sb = document.getElementById("sidebar");
  if (sb) sb.scrollTop = 0;
}
function hideDrawer() { document.getElementById("drawer").style.display = "none"; }

function highlightSelectedCard() {
  document.querySelectorAll("#sidebar .card[data-node-id]").forEach((c) => {
    c.classList.toggle("selected", c.dataset.nodeId === state.selectedId);
  });
}

const viewer = new ContriberossGraphViewer(document.getElementById("stage-wrap"), {
  cardW: 222,
  cardH: 58,
  maxRows: 12,
  colGapX: 118,
  padTop: 68,
  padBottom: 56,
  padX: 48,
  colHeadingFn: (col) => COL_LABELS[col] || "",
  onSelect: (node, info) => {
    state.selectedId = node.id;
    showDrawer(node, info.path);
    highlightSelectedCard();
  },
  onUnlock: () => {
    state.selectedId = null;
    hideDrawer();
    highlightSelectedCard();
  },
});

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

  const styledNodes = rawNodes.filter((n) => keepIds.has(n.id)).map((n) => Object.assign({}, n, {
    accent: nodeAccent(n),
    badge: nodeBadge(n),
    subtitle: nodeSubtitle(n),
    column: Number.isInteger(n.column) ? n.column : 1,
  }));
  const styledEdges = filteredEdges.filter((e) => keepIds.has(e.source) && keepIds.has(e.target));

  viewer.state.layout = state.layout;
  viewer.setData(styledNodes, styledEdges);
}

function focusNodeById(nid, fallbackId) {
  if (viewer.selectNode(nid, { fit: true })) return;
  const existsInAll = ((REPORT.subgraph && REPORT.subgraph.nodes) || []).some((n) => n.id === nid);
  if (existsInAll) {
    state.filter = "all";
    syncToolbarButtons();
    buildGraphFromState();
    renderSidebar();
    if (viewer.selectNode(nid, { fit: true })) return;
  }
  if (fallbackId) viewer.selectNode(fallbackId, { fit: true });
}

// 3. Synchronized Right Sidebar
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
    renderAll();
  });
});
document.querySelectorAll("#layout-group button").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.layout = btn.dataset.layout;
    syncToolbarButtons();
    viewer.setLayout(state.layout);
  });
});
document.getElementById("sidebar-filter").addEventListener("input", (ev) => {
  state.search = ev.target.value.trim().toLowerCase();
  renderSidebar();
});
document.getElementById("btn-zoom-in").addEventListener("click", () => viewer.zoomBy(1.22));
document.getElementById("btn-zoom-out").addEventListener("click", () => viewer.zoomBy(0.82));
document.getElementById("btn-fit").addEventListener("click", () => viewer.fitToView());
document.getElementById("btn-reset").addEventListener("click", () => {
  state.filter = "all";
  state.layout = "layered";
  state.search = "";
  state.selectedId = null;
  document.getElementById("sidebar-filter").value = "";
  hideDrawer();
  renderAll();
});

renderAll();
</script>
</body>
</html>
"""


def render_portfolio_html(report: PortfolioProfileReport) -> str:
    """Render a standalone zero-CDN interactive HTML Graph Portfolio for a contributor."""
    title = f"@{report.login} — Open-Source Contribution Graph (Relate by Neo4j)"
    safe_title = html.escape(title)
    safe_json = _safe_embed_json(report.model_dump())
    return (
        _PORTFOLIO_TEMPLATE.replace("__TITLE__", safe_title)
        .replace("__GRAPH_VIEWER_CSS__", GRAPH_VIEWER_CSS)
        .replace("__GRAPH_VIEWER_JS__", GRAPH_VIEWER_JS)
        .replace("__PAYLOAD_JSON__", safe_json)
    )


def write_portfolio_html(report: PortfolioProfileReport, out_path: str | Path) -> Path:
    """Write a standalone interactive Graph Portfolio HTML file."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_portfolio_html(report), encoding="utf-8")
    return target
