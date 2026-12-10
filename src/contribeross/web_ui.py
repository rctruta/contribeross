"""Loopback-only, zero-CDN live interactive Web UI over embedded Relate by Neo4j."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from contribeross.graph import ContriberossGraph
from contribeross.preflight import run_preflight, triage_open_issues
from contribeross.viz import build_repo_overview_subgraph

_WEB_UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>contribeross — Live Relate Preflight Explorer</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #121826;
    --card: #0e1420;
    --border: #263248;
    --text: #e6edf3;
    --muted: #8b9bb4;
    --accent: #58a6ff;
    --danger: #f85149;
    --warn: #d29922;
    --ok: #3fb950;
    --purple: #a371f7;
    --orange: #f0883e;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); height: 100vh; overflow: hidden;
    display: grid; grid-template-rows: auto auto 1fr; grid-template-columns: 1fr 410px;
  }
  header {
    grid-column: 1 / -1; background: var(--panel); border-bottom: 1px solid var(--border);
    padding: 10px 18px; display: flex; align-items: center; justify-content: space-between; gap: 14px;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand h1 { margin: 0; font-size: 16px; font-weight: 700; letter-spacing: -0.01em; }
  .pill {
    padding: 3px 10px; border-radius: 999px; font-size: 11px; font-weight: 700;
    border: 1px solid var(--border); background: var(--card); color: var(--muted);
  }
  .pill.relate { color: #58a6ff; border-color: rgba(88,166,255,0.45); background: rgba(88,166,255,0.1); }
  .pill.stop { color: var(--danger); border-color: var(--danger); background: rgba(248,81,73,0.14); }
  .pill.caution { color: var(--warn); border-color: var(--warn); background: rgba(210,153,34,0.14); }
  .pill.clear { color: var(--ok); border-color: var(--ok); background: rgba(63,185,80,0.14); }
  .toolbar {
    grid-column: 1 / -1; background: var(--card); border-bottom: 1px solid var(--border);
    padding: 9px 18px; display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
  }
  input, button, textarea {
    font-family: inherit; font-size: 13px; color: var(--text); background: var(--bg);
    border: 1px solid var(--border); border-radius: 6px; padding: 6px 10px;
  }
  input:focus, textarea:focus { outline: none; border-color: var(--accent); }
  button { cursor: pointer; font-weight: 600; background: #1d293f; }
  button:hover { background: #263654; border-color: var(--accent); }
  button.primary { background: #1f6feb; border-color: #388bfd; color: #fff; }
  button.primary:hover { background: #388bfd; }
  .preset-btn { font-size: 12px; padding: 4px 9px; background: var(--panel); }
  #stage { position: relative; width: 100%; height: 100%; overflow: hidden; }
  canvas { width: 100%; height: 100%; display: block; cursor: grab; }
  canvas:active { cursor: grabbing; }
  #hud {
    position: absolute; left: 14px; bottom: 14px; background: rgba(18,24,38,0.88);
    border: 1px solid var(--border); border-radius: 8px; padding: 8px 12px;
    font-size: 12px; display: flex; gap: 12px; flex-wrap: wrap; pointer-events: none;
  }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 4px; }
  aside {
    background: var(--panel); border-left: 1px solid var(--border);
    display: flex; flex-direction: column; overflow: hidden;
  }
  .tabs { display: flex; border-bottom: 1px solid var(--border); background: var(--card); }
  .tab {
    flex: 1; text-align: center; padding: 9px 6px; font-size: 12px; font-weight: 600;
    color: var(--muted); cursor: pointer; border-bottom: 2px solid transparent;
  }
  .tab.active { color: var(--text); border-bottom-color: var(--accent); background: var(--panel); }
  .pane { flex: 1; overflow-y: auto; padding: 14px; display: none; flex-direction: column; gap: 12px; }
  .pane.active { display: flex; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 11px; }
  .card h3 { margin: 0 0 7px 0; font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }
  .item { padding: 7px 0; border-top: 1px solid rgba(38,50,72,0.7); font-size: 12.5px; line-height: 1.45; }
  .item:first-of-type { border-top: none; padding-top: 0; }
  .tag {
    display: inline-block; font-size: 10.5px; font-weight: 700; padding: 1px 6px;
    border-radius: 4px; margin-right: 5px; background: #1e293b; color: var(--accent);
  }
  .tag.danger { background: rgba(248,81,73,0.18); color: var(--danger); }
  .tag.warn { background: rgba(210,153,34,0.18); color: var(--warn); }
  .tag.ok { background: rgba(63,185,80,0.18); color: var(--ok); }
  .muted { color: var(--muted); font-size: 12px; }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }
  .clickable { cursor: pointer; }
  .clickable:hover { background: rgba(88,166,255,0.08); border-radius: 5px; }
  pre {
    margin: 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
    white-space: pre-wrap; word-break: break-word; background: var(--bg);
    border: 1px solid var(--border); border-radius: 6px; padding: 8px; max-height: 300px; overflow: auto;
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>contribeross</h1>
    <span class="pill relate" id="repo-pill">Relate Embedded Graph</span>
    <span class="pill" id="stats-pill">loading...</span>
  </div>
  <div style="display:flex;align-items:center;gap:8px;">
    <span class="pill" id="latency-pill">0 ms</span>
    <span class="pill" id="verdict-pill">OVERVIEW</span>
  </div>
</header>

<div class="toolbar">
  <input id="file-input" type="text" placeholder="File path (e.g. .github/workflows/extended.yml)" style="width:270px">
  <input id="issue-input" type="text" placeholder="Issue #" style="width:82px">
  <input id="query-input" type="text" placeholder="Free-text topic query (fulltext + vector)" style="width:230px">
  <button class="primary" id="run-btn">Run Preflight</button>
  <button id="overview-btn">Overview</button>
  <span class="muted" style="margin-left:6px;">Presets:</span>
  <div id="presets" style="display:flex;gap:6px;flex-wrap:wrap;"></div>
</div>

<div id="stage">
  <canvas id="graph-canvas"></canvas>
  <div id="hud">
    <span><span class="dot" style="background:#58a6ff"></span>File</span>
    <span><span class="dot" style="background:#f85149"></span>Colliding PR</span>
    <span><span class="dot" style="background:#a371f7"></span>PullRequest</span>
    <span><span class="dot" style="background:#3fb950"></span>Issue</span>
    <span><span class="dot" style="background:#f0883e"></span>Person</span>
    <span><span class="dot" style="background:#d29922"></span>Workflow</span>
    <span><span class="dot" style="background:#2dd4bf"></span>Test</span>
  </div>
</div>

<aside>
  <div class="tabs">
    <div class="tab active" data-tab="preflight">Preflight</div>
    <div class="tab" data-tab="triage">Issue Triage</div>
    <div class="tab" data-tab="cypher">Live Cypher</div>
    <div class="tab" data-tab="inspector">Node</div>
  </div>

  <div class="pane active" id="pane-preflight">
    <div class="card">
      <h3>Verdict &amp; Signals</h3>
      <div id="verdict-reasons" class="muted">Select a preset or run a preflight query above.</div>
    </div>
    <div class="card">
      <h3>1. Collision &amp; Duplicate Radar</h3>
      <div id="collisions-box" class="muted">-</div>
    </div>
    <div class="card">
      <h3>2. Governance-Aware Reviewers</h3>
      <div id="reviewers-box" class="muted">-</div>
    </div>
    <div class="card">
      <h3>3. Blast Radius, Tests &amp; Dead Code</h3>
      <div id="blast-box" class="muted">-</div>
    </div>
    <div class="card">
      <h3>4. Relate SHORTEST 1 Lineage</h3>
      <div id="lineage-box" class="muted">-</div>
    </div>
  </div>

  <div class="pane" id="pane-triage">
    <div class="card">
      <h3>Safe-to-Pick Open Issues</h3>
      <div class="muted" style="margin-bottom:8px;">Click any issue to run live 4-engine preflight.</div>
      <div id="triage-box" class="muted">Loading triage...</div>
    </div>
  </div>

  <div class="pane" id="pane-cypher">
    <div class="card">
      <h3>Read-Only Relate Cypher</h3>
      <textarea id="cypher-input" rows="4" style="width:100%;">MATCH (u:Person)-[g:GOVERNS]->(r:Repo) RETURN u.login AS login, g.role AS role, u.github_association AS gh_assoc LIMIT 15</textarea>
      <div style="margin-top:8px;display:flex;justify-content:space-between;align-items:center;">
        <button class="primary" id="cypher-btn">Execute Cypher</button>
        <span class="muted" id="cypher-meta"></span>
      </div>
    </div>
    <div class="card">
      <h3>Result Rows</h3>
      <pre id="cypher-out">[]</pre>
    </div>
  </div>

  <div class="pane" id="pane-inspector">
    <div class="card">
      <h3>Selected Graph Node</h3>
      <div id="inspector-box" class="muted">Click any node in the graph to inspect properties and connected edges.</div>
    </div>
  </div>
</aside>

<script>
const COLORS = {
  File: "#58a6ff",
  PullRequest: "#a371f7",
  Issue: "#3fb950",
  Person: "#f0883e",
  Workflow: "#d29922",
  Repo: "#8b949e",
};

const canvas = document.getElementById("graph-canvas");
const ctx = canvas.getContext("2d");
let width = 800, height = 600, dpr = window.devicePixelRatio || 1;
let scale = 1, panX = 0, panY = 0;
let nodes = [], edges = [], dragging = null, selected = null, panning = false, lastX = 0, lastY = 0;

function resize() {
  const rect = canvas.parentElement.getBoundingClientRect();
  width = rect.width; height = rect.height;
  canvas.width = width * dpr; canvas.height = height * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}
resize();
window.addEventListener("resize", resize);

function loadSubgraph(sub) {
  scale = 1; panX = 0; panY = 0; selected = null;
  const rawNodes = (sub && sub.nodes) || [];
  const rawEdges = (sub && sub.edges) || [];
  nodes = rawNodes.map((n, i) => {
    const angle = (i / Math.max(1, rawNodes.length)) * Math.PI * 2;
    const radius = Math.min(width, height) * 0.28;
    return {
      ...n,
      x: width / 2 + Math.cos(angle) * radius,
      y: height / 2 + Math.sin(angle) * radius,
      vx: 0, vy: 0,
      r: n.focus ? 15 : (n.collision ? 14 : 10.5),
    };
  });
  const byId = new Map(nodes.map((n) => [n.id, n]));
  edges = rawEdges.map((e) => ({ ...e, src: byId.get(e.source), dst: byId.get(e.target) })).filter((e) => e.src && e.dst);
}

function setVerdict(verdict, elapsedMs) {
  const pill = document.getElementById("verdict-pill");
  pill.textContent = verdict || "OVERVIEW";
  pill.className = "pill";
  if (verdict && verdict.startsWith("STOP")) pill.classList.add("stop");
  else if (verdict && verdict.startsWith("CAUTION")) pill.classList.add("caution");
  else if (verdict && verdict.startsWith("CLEAR")) pill.classList.add("clear");
  if (elapsedMs !== undefined) {
    document.getElementById("latency-pill").textContent = elapsedMs + " ms (Relate)";
  }
}

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("active", p.id === "pane-" + name));
}
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => switchTab(t.dataset.tab)));

function makeTag(text, cls) {
  const s = document.createElement("span");
  s.className = "tag" + (cls ? " " + cls : "");
  s.textContent = text;
  return s;
}

function renderPreflightReport(rep) {
  setVerdict(rep.verdict, rep.elapsed_ms);
  loadSubgraph(rep.subgraph);
  switchTab("preflight");

  const rBox = document.getElementById("verdict-reasons");
  rBox.textContent = "";
  (rep.reasons || []).forEach((r) => {
    const d = document.createElement("div");
    d.className = "item";
    d.textContent = r;
    rBox.appendChild(d);
  });

  const cBox = document.getElementById("collisions-box");
  cBox.textContent = "";
  if (!rep.collisions || rep.collisions.length === 0) {
    cBox.textContent = "No overlapping PRs or issues detected.";
  } else {
    rep.collisions.slice(0, 8).forEach((c) => {
      const d = document.createElement("div");
      d.className = "item";
      d.appendChild(makeTag(c.state.toUpperCase(), c.kind === "open_pr_file_overlap" ? "danger" : ""));
      d.appendChild(makeTag("#" + c.number));
      const title = document.createElement("span");
      title.textContent = c.title;
      d.appendChild(title);
      const ev = document.createElement("div");
      ev.className = "muted";
      ev.textContent = (c.evidence || []).join(" · ");
      d.appendChild(ev);
      cBox.appendChild(d);
    });
  }

  const revBox = document.getElementById("reviewers-box");
  revBox.textContent = "";
  if (!rep.reviewers || rep.reviewers.length === 0) {
    revBox.textContent = "No direct reviewers recorded.";
  } else {
    rep.reviewers.slice(0, 8).forEach((r) => {
      const d = document.createElement("div");
      d.className = "item";
      const strong = document.createElement("strong");
      strong.textContent = "@" + r.login + " ";
      d.appendChild(strong);
      if (r.governance_role) d.appendChild(makeTag(r.governance_role, "ok"));
      if (r.hidden_governance_role) d.appendChild(makeTag("HIDDEN GOVERNANCE ROLE", "warn"));
      if (r.is_codeowner) d.appendChild(makeTag("CODEOWNER"));
      const sub = document.createElement("div");
      sub.className = "muted";
      sub.textContent = "PRs reviewed: " + r.prs_reviewed + " · GitHub assoc: " + (r.github_association || "none");
      d.appendChild(sub);
      revBox.appendChild(d);
    });
  }

  const bBox = document.getElementById("blast-box");
  bBox.textContent = "";
  if (!rep.blast_radius || rep.blast_radius.length === 0) {
    bBox.textContent = "No target files specified.";
  } else {
    rep.blast_radius.slice(0, 8).forEach((b) => {
      const d = document.createElement("div");
      d.className = "item";
      d.appendChild(makeTag(b.probable_dead_code ? "DEAD CODE" : "REACHABLE", b.probable_dead_code ? "danger" : "ok"));
      const name = document.createElement("strong");
      name.textContent = b.path;
      d.appendChild(name);
      const meta = document.createElement("div");
      meta.className = "muted";
      const parts = [
        "Workflows: " + (b.workflows_calling || []).length,
        "Inbound refs: " + (b.inbound_references || []).length,
        "Co-changed: " + (b.co_changed_files || []).length,
      ];
      if (b.tests_covering && b.tests_covering.length) parts.push("Tests: " + b.tests_covering.join(", "));
      if (b.dead_code_reason) parts.push(b.dead_code_reason);
      meta.textContent = parts.join(" · ");
      d.appendChild(meta);
      bBox.appendChild(d);
    });
  }

  const lBox = document.getElementById("lineage-box");
  lBox.textContent = "";
  if (!rep.lineage_paths || rep.lineage_paths.length === 0) {
    lBox.textContent = "No multi-hop shortest paths found for current query.";
  } else {
    rep.lineage_paths.slice(0, 8).forEach((lp) => {
      const d = document.createElement("div");
      d.className = "item";
      d.appendChild(makeTag(lp.hops + " hop(s)"));
      const txt = document.createElement("span");
      txt.textContent = lp.source + " -> " + lp.target;
      d.appendChild(txt);
      lBox.appendChild(d);
    });
  }
}

async function runPreflightUI(opts) {
  const params = new URLSearchParams();
  if (opts.file) params.set("file", opts.file);
  if (opts.issue) params.set("issue", String(opts.issue));
  if (opts.query) params.set("query", opts.query);
  try {
    const resp = await fetch("/api/preflight?" + params.toString());
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    renderPreflightReport(data);
  } catch (err) {
    setVerdict("ERROR", 0);
    document.getElementById("verdict-reasons").textContent = "Preflight request failed: " + err;
  }
}

async function loadOverview() {
  try {
    const resp = await fetch("/api/overview");
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    document.getElementById("repo-pill").textContent = data.repo || "Relate Embedded Graph";
    document.getElementById("stats-pill").textContent =
      data.stats.total_nodes + " nodes · " + data.stats.total_edges + " edges";
    setVerdict("OVERVIEW", data.elapsed_ms);
    loadSubgraph(data.subgraph);

    const presetsEl = document.getElementById("presets");
    presetsEl.textContent = "";
    (data.presets || []).forEach((p) => {
      const btn = document.createElement("button");
      btn.className = "preset-btn";
      btn.textContent = p.label;
      btn.addEventListener("click", () => {
        document.getElementById("file-input").value = p.file || "";
        document.getElementById("issue-input").value = p.issue ? String(p.issue) : "";
        document.getElementById("query-input").value = p.query || "";
        runPreflightUI(p);
      });
      presetsEl.appendChild(btn);
    });
  } catch (err) {
    document.getElementById("stats-pill").textContent = "error loading graph";
    document.getElementById("verdict-reasons").textContent = "Overview failed: " + err;
  }
}

async function loadTriage() {
  try {
    const resp = await fetch("/api/triage");
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    const box = document.getElementById("triage-box");
    box.textContent = "";
    if (!data.candidates || data.candidates.length === 0) {
      box.textContent = "No open issues in this .rl snapshot.";
      return;
    }
    data.candidates.forEach((c) => {
      const d = document.createElement("div");
      d.className = "item clickable";
      const cls = c.status.startsWith("SAFE") ? "ok" : (c.status.startsWith("AVOID") ? "danger" : "warn");
      d.appendChild(makeTag(c.score + "/100", cls));
      d.appendChild(makeTag("#" + c.number));
      const title = document.createElement("span");
      title.textContent = c.title;
      d.appendChild(title);
      const meta = document.createElement("div");
      meta.className = "muted";
      meta.textContent = c.status + " · " + (c.reasons || []).join(" ");
      d.appendChild(meta);
      d.addEventListener("click", () => {
        document.getElementById("file-input").value = "";
        document.getElementById("issue-input").value = String(c.number);
        document.getElementById("query-input").value = "";
        runPreflightUI({ issue: c.number });
      });
      box.appendChild(d);
    });
  } catch (err) {
    document.getElementById("triage-box").textContent = "Triage failed: " + err;
  }
}

document.getElementById("run-btn").addEventListener("click", () => {
  runPreflightUI({
    file: document.getElementById("file-input").value.trim(),
    issue: document.getElementById("issue-input").value.trim(),
    query: document.getElementById("query-input").value.trim(),
  });
});
document.getElementById("overview-btn").addEventListener("click", loadOverview);

document.getElementById("cypher-btn").addEventListener("click", async () => {
  const cypher = document.getElementById("cypher-input").value;
  const resp = await fetch("/api/cypher", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ cypher }),
  });
  const data = await resp.json();
  if (data.error) {
    document.getElementById("cypher-meta").textContent = "Error";
    document.getElementById("cypher-out").textContent = data.error;
  } else {
    document.getElementById("cypher-meta").textContent = data.rows.length + " row(s) in " + data.elapsed_ms + " ms";
    document.getElementById("cypher-out").textContent = JSON.stringify(data.rows, null, 2);
  }
});

function showInspector(n) {
  switchTab("inspector");
  const el = document.getElementById("inspector-box");
  el.textContent = "";
  const addRow = (k, v, isLink) => {
    const p = document.createElement("div");
    p.className = "item";
    const strong = document.createElement("strong");
    strong.textContent = k + ": ";
    p.appendChild(strong);
    if (isLink && typeof v === "string" && (v.startsWith("https://") || v.startsWith("http://"))) {
      const a = document.createElement("a");
      a.href = v; a.target = "_blank"; a.rel = "noopener"; a.textContent = v;
      p.appendChild(a);
    } else {
      p.appendChild(document.createTextNode(String(v)));
    }
    el.appendChild(p);
  };
  addRow("Label", n.label);
  addRow("Title", n.title);
  Object.entries(n).forEach(([k, v]) => {
    if (["id", "label", "title", "x", "y", "vx", "vy", "r"].includes(k)) return;
    if (v !== "" && v !== false && v !== null && v !== undefined) addRow(k, v, k === "url");
  });
  addRow("Connected edges", edges.filter((e) => e.src === n || e.dst === n).length);
}

function toWorld(cx, cy) { return { x: (cx - panX) / scale, y: (cy - panY) / scale }; }
function pickNode(wx, wy) {
  for (let i = nodes.length - 1; i >= 0; i--) {
    const n = nodes[i], dx = wx - n.x, dy = wy - n.y;
    if (dx * dx + dy * dy <= (n.r + 5) * (n.r + 5)) return n;
  }
  return null;
}

canvas.addEventListener("mousedown", (ev) => {
  const rect = canvas.getBoundingClientRect();
  const w = toWorld(ev.clientX - rect.left, ev.clientY - rect.top);
  const hit = pickNode(w.x, w.y);
  lastX = ev.clientX; lastY = ev.clientY;
  if (hit) { dragging = hit; selected = hit; showInspector(hit); }
  else { panning = true; }
});
window.addEventListener("mousemove", (ev) => {
  if (dragging) {
    const rect = canvas.getBoundingClientRect();
    const w = toWorld(ev.clientX - rect.left, ev.clientY - rect.top);
    dragging.x = w.x; dragging.y = w.y; dragging.vx = 0; dragging.vy = 0;
  } else if (panning) {
    panX += ev.clientX - lastX; panY += ev.clientY - lastY;
    lastX = ev.clientX; lastY = ev.clientY;
  }
});
window.addEventListener("mouseup", () => { dragging = null; panning = false; });
canvas.addEventListener("wheel", (ev) => {
  ev.preventDefault();
  scale = Math.max(0.3, Math.min(3.5, scale * (ev.deltaY < 0 ? 1.1 : 0.9)));
}, { passive: false });

function tick() {
  for (let i = 0; i < nodes.length; i++) {
    for (let j = i + 1; j < nodes.length; j++) {
      const a = nodes[i], b = nodes[j];
      const dx = b.x - a.x, dy = b.y - a.y, dist = Math.hypot(dx, dy) || 1;
      const rep = 4200 / (dist * dist);
      const fx = (dx / dist) * rep, fy = (dy / dist) * rep;
      a.vx -= fx; a.vy -= fy; b.vx += fx; b.vy += fy;
    }
  }
  for (const e of edges) {
    const dx = e.dst.x - e.src.x, dy = e.dst.y - e.src.y, dist = Math.hypot(dx, dy) || 1;
    const force = (dist - 125) * 0.02;
    const fx = (dx / dist) * force, fy = (dy / dist) * force;
    e.src.vx += fx; e.src.vy += fy; e.dst.vx -= fx; e.dst.vy -= fy;
  }
  for (const n of nodes) {
    if (n === dragging) continue;
    n.vx += (width / 2 - n.x) * 0.004; n.vy += (height / 2 - n.y) * 0.004;
    n.vx *= 0.85; n.vy *= 0.85; n.x += n.vx; n.y += n.vy;
  }
  ctx.clearRect(0, 0, width, height);
  ctx.save(); ctx.translate(panX, panY); ctx.scale(scale, scale);
  ctx.font = "10px -apple-system, sans-serif";
  for (const e of edges) {
    ctx.beginPath(); ctx.moveTo(e.src.x, e.src.y); ctx.lineTo(e.dst.x, e.dst.y);
    ctx.strokeStyle = e.type === "TOUCHES" ? "rgba(248,81,73,0.55)" : (e.type === "TESTS" ? "rgba(45,212,191,0.55)" : "rgba(139,148,158,0.38)");
    ctx.lineWidth = e.type === "TOUCHES" ? 1.8 : 1.1; ctx.stroke();
    ctx.fillStyle = "rgba(139,148,158,0.78)";
    ctx.fillText(e.type, (e.src.x + e.dst.x) / 2 + 3, (e.src.y + e.dst.y) / 2 - 3);
  }
  for (const n of nodes) {
    ctx.beginPath(); ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
    const fill = n.collision ? "#f85149" : (n.category === "test" ? "#2dd4bf" : (COLORS[n.label] || "#58a6ff"));
    ctx.fillStyle = fill; ctx.fill();
    if (n.focus || n === selected) { ctx.lineWidth = 2.4; ctx.strokeStyle = "#fff"; ctx.stroke(); }
    ctx.fillStyle = "#e6edf3"; ctx.font = "11px -apple-system, sans-serif";
    const label = n.title.length > 34 ? n.title.slice(0, 31) + "..." : n.title;
    ctx.fillText(label, n.x + n.r + 5, n.y + 4);
  }
  ctx.restore();
  requestAnimationFrame(tick);
}
tick();
loadOverview();
loadTriage();
</script>
</body>
</html>
"""


def _detect_presets(graph: ContriberossGraph) -> list[dict[str, Any]]:
    """Auto-discover interesting 1-click demo presets from the loaded Relate .rl graph."""
    presets: list[dict[str, Any]] = []

    # 1. File with an open colliding PR (prefer workflows/code over lockfiles/changelogs)
    coll = graph.execute(
        """
        MATCH (p:PullRequest {state: 'open'})-[:TOUCHES]->(f:File)
        WHERE NOT f.path ENDS WITH 'Cargo.lock'
          AND NOT f.path ENDS WITH 'uv.lock'
          AND NOT f.path ENDS WITH 'index.md'
          AND NOT f.path ENDS WITH 'CHANGELOG.md'
        WITH f.path AS fp,
             CASE WHEN f.path STARTS WITH '.github/workflows/' THEN 0 ELSE 1 END AS prio,
             count(DISTINCT p) AS c
        ORDER BY prio ASC, c DESC, fp ASC
        RETURN fp LIMIT 1
        """
    )
    if coll:
        presets.append({"label": f"Collision: {Path(coll[0]['fp']).name}", "file": coll[0]["fp"]})

    # 2. Dead-code file with missing workflow reference
    dead = graph.execute(
        "MATCH (f:File) WHERE f.missing_workflow_ref IS NOT NULL AND f.missing_workflow_ref <> '' RETURN f.path AS fp LIMIT 1"
    )
    if dead:
        presets.append({"label": f"Dead Code: {Path(dead[0]['fp']).name}", "file": dead[0]["fp"]})

    # 3. File with inbound code references & reviewer history
    blast = graph.execute(
        """
        MATCH (:File)-[:REFERENCES]->(f:File)<-[:TOUCHES]-(:PullRequest)<-[:REVIEWED]-(:Person)
        RETURN f.path AS fp LIMIT 1
        """
    )
    if blast:
        presets.append({"label": f"Blast + Governance: {Path(blast[0]['fp']).name}", "file": blast[0]["fp"]})

    # 4. Open issue with linked PRs
    iss = graph.execute(
        """
        MATCH (:PullRequest)-[:CLOSES|MENTIONS]->(i:Issue {state: 'open'})
        RETURN i.number AS num LIMIT 1
        """
    )
    if iss:
        presets.append({"label": f"Issue #{iss[0]['num']} Lineage", "issue": int(iss[0]["num"])})

    return presets


def dispatch_ui_request(
    graph: ContriberossGraph,
    method: str,
    raw_path: str,
    body: bytes = b"",
    *,
    fallback_repo: str = "",
) -> tuple[int, str, bytes]:
    """Pure request router for the live Relate Web UI (testable in-process without sockets)."""
    parsed = urlparse(raw_path)

    def _json_resp(payload: Any, status: int = HTTPStatus.OK) -> tuple[int, str, bytes]:
        return int(status), "application/json; charset=utf-8", json.dumps(payload, default=str).encode("utf-8")

    if method == "GET":
        if parsed.path == "/":
            return int(HTTPStatus.OK), "text/html; charset=utf-8", _WEB_UI_HTML.encode("utf-8")

        if parsed.path == "/api/overview":
            t0 = time.perf_counter()
            stats = graph.stats()
            repo_rows = graph.execute("MATCH (r:Repo) RETURN r.full_name AS name LIMIT 1")
            repo = str(repo_rows[0]["name"]) if repo_rows else fallback_repo
            sub = build_repo_overview_subgraph(graph)
            presets = _detect_presets(graph)
            return _json_resp(
                {
                    "repo": repo,
                    "stats": stats,
                    "subgraph": sub.model_dump(),
                    "presets": presets,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            )

        if parsed.path == "/api/preflight":
            qs = parse_qs(parsed.query)
            raw_files = [f.strip() for f in qs.get("file", []) if f.strip()]
            raw_issue = qs.get("issue", [""])[0].strip()
            issue_num = int(raw_issue) if raw_issue.isdigit() else None
            query_text = qs.get("query", [""])[0].strip()
            report = run_preflight(
                graph,
                issue_number=issue_num,
                target_files=raw_files,
                query_text=query_text,
            )
            return _json_resp(report.model_dump())

        if parsed.path == "/api/triage":
            report = triage_open_issues(graph)
            return _json_resp(report.model_dump())

        return _json_resp({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    if method == "POST" and parsed.path == "/api/cypher":
        raw_text = body[:16_384].decode("utf-8", errors="ignore")
        try:
            data = json.loads(raw_text)
            cypher = str(data.get("cypher") or "").strip()
            if not cypher:
                raise ValueError("Empty Cypher query.")
            t0 = time.perf_counter()
            rows = graph.execute_read_only(cypher)
            return _json_resp(
                {
                    "rows": rows[:200],
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            )
        except Exception as exc:
            return _json_resp({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    return _json_resp({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)


class RelateUIHTTPServer(HTTPServer):
    """Single-threaded HTTPServer that opens Relate lazily on the serving thread.

    Relate connections are thread-affine (DB-API threadsafety = 1), so creating and
    using the read-only connection on the exact single thread that executes
    `serve_forever()` prevents cross-thread OperationalError/ProgrammingError
    crashes while keeping concurrent CLI/MCP readers unlocked via `read_only=True`.
    """

    def __init__(self, server_address: tuple[str, int], db_path: Path, handler_cls: type[BaseHTTPRequestHandler]) -> None:
        self.db_path = db_path
        self._graph: ContriberossGraph | None = None
        super().__init__(server_address, handler_cls)

    def get_graph(self) -> ContriberossGraph:
        if self._graph is None:
            self._graph = ContriberossGraph(self.db_path, read_only=True)
        return self._graph

    def close_graph(self) -> None:
        if self._graph is not None:
            self._graph.close()
            self._graph = None

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            self.close_graph()


def create_ui_server(db_path: str | Path, port: int = 8765) -> RelateUIHTTPServer:
    """Create a loopback-only single-threaded HTTP server backed by a read-only Relate .rl graph."""
    resolved = Path(db_path).expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Relate database not found: {resolved}")

    class Handler(BaseHTTPRequestHandler):
        server: RelateUIHTTPServer  # type: ignore[assignment]

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep terminal output quiet

        def _write(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            graph = self.server.get_graph()
            status, ctype, payload = dispatch_ui_request(
                graph, "GET", self.path, fallback_repo=resolved.stem
            )
            self._write(status, ctype, payload)

        def do_POST(self) -> None:
            length = min(int(self.headers.get("Content-Length", "0") or "0"), 16_384)
            raw_body = self.rfile.read(length)
            graph = self.server.get_graph()
            status, ctype, payload = dispatch_ui_request(
                graph, "POST", self.path, raw_body, fallback_repo=resolved.stem
            )
            self._write(status, ctype, payload)

    return RelateUIHTTPServer(("127.0.0.1", port), resolved, Handler)
