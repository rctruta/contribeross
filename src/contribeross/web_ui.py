"""Loopback-only, zero-CDN SOTA interactive Web UI over embedded Relate by Neo4j."""

from __future__ import annotations

import errno
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from contribeross.graph import ContriberossGraph
from contribeross.handoff import (
    build_contributor_handoff,
    build_pr_handoff,
    build_preflight_handoff,
    build_security_handoff,
)
from contribeross.preflight import (
    conflict_focus,
    contributor_profile,
    list_catalog,
    repo_hotspots,
    run_preflight,
    triage_open_issues,
)
from contribeross.security_overlay import triage_security_findings
from contribeross.viz import build_repo_overview_subgraph

_ITEM_NUM_RE = re.compile(r"(?:#|issues/|pull/|^\s*)(\d+)\b")


def parse_item_number(raw: str) -> int | None:
    """Parse an Issue or PR number from '175', '#175', '#28008 — ...', or a GitHub URL."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        return int(cleaned)
    m = _ITEM_NUM_RE.search(cleaned)
    return int(m.group(1)) if m else None


_WEB_UI_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>contribeross — Relate Graph Preflight Explorer</title>
<style>
  :root {
    --bg: #090d14;
    --surface: #0f1521;
    --card: #141c2b;
    --card-hover: #1a2438;
    --border: #243047;
    --border-bright: #374a6d;
    --text: #eef2f8;
    --muted: #8b9cb6;
    --accent: #58a6ff;
    --danger: #f85149;
    --warn: #e3a835;
    --ok: #3fb950;
    --purple: #a371f7;
    --orange: #f0883e;
    --teal: #2dd4bf;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    height: 100vh;
    overflow: hidden;
    display: grid;
    grid-template-rows: auto auto 1fr;
    grid-template-columns: 1fr 495px;
  }
  header {
    grid-column: 1 / -1;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 10px 18px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .logo {
    width: 24px; height: 24px; border-radius: 6px;
    background: linear-gradient(135deg, #1f6feb, #a371f7);
    display: flex; align-items: center; justify-content: center;
    font-weight: 800; font-size: 13px; color: #fff;
  }
  .brand h1 { margin: 0; font-size: 15px; font-weight: 700; letter-spacing: -0.01em; }
  .pill {
    padding: 3px 10px; border-radius: 999px; font-size: 11px; font-weight: 700;
    border: 1px solid var(--border); background: var(--card); color: var(--muted);
    white-space: nowrap;
  }
  .pill.relate { color: #6cb6ff; border-color: rgba(88,166,255,0.4); background: rgba(88,166,255,0.09); }
  .pill.stop { color: var(--danger); border-color: rgba(248,81,73,0.65); background: rgba(248,81,73,0.14); }
  .pill.caution { color: var(--warn); border-color: rgba(227,168,53,0.65); background: rgba(227,168,53,0.14); }
  .pill.clear { color: var(--ok); border-color: rgba(63,185,80,0.65); background: rgba(63,185,80,0.14); }

  .toolbar {
    grid-column: 1 / -1;
    background: var(--bg);
    border-bottom: 1px solid var(--border);
    padding: 8px 18px;
    display: flex;
    flex-direction: column;
    gap: 7px;
  }
  .toolbar-row {
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  }
  input, select, button, textarea {
    font-family: inherit; font-size: 12.5px; color: var(--text);
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 7px; padding: 6px 10px;
  }
  input:focus, select:focus, textarea:focus {
    outline: none; border-color: var(--accent);
    box-shadow: 0 0 0 2px rgba(88,166,255,0.16);
  }
  button {
    cursor: pointer; font-weight: 600; background: var(--card);
    transition: background 0.12s, border-color 0.12s;
  }
  button:hover { background: var(--card-hover); border-color: var(--border-bright); }
  button.primary { background: #1f6feb; border-color: #388bfd; color: #fff; }
  button.primary:hover { background: #388bfd; }
  button.sm { font-size: 11.5px; padding: 4px 8px; border-radius: 6px; }
  button.active-mode { background: rgba(88,166,255,0.16); border-color: var(--accent); color: #9ecbff; }
  .preset-btn {
    font-size: 11.5px; padding: 3px 9px; border-radius: 999px;
    background: var(--surface); border-color: var(--border); color: #c7d4e8;
  }
  .preset-btn:hover { border-color: var(--accent); color: #fff; }
  .chip-btn {
    display: inline-block; font-size: 11px; padding: 2px 8px; margin: 2px 4px 2px 0;
    border-radius: 999px; border: 1px solid var(--border); background: var(--surface);
    color: var(--accent); cursor: pointer;
  }
  .chip-btn:hover { border-color: var(--accent); background: rgba(88,166,255,0.14); }

  #stage {
    position: relative; width: 100%; height: 100%; overflow: hidden;
    background:
      radial-gradient(circle at 20% 20%, rgba(31,111,235,0.06), transparent 45%),
      radial-gradient(circle at 80% 80%, rgba(163,113,247,0.05), transparent 45%),
      var(--bg);
  }
  canvas { width: 100%; height: 100%; display: block; cursor: grab; }
  canvas:active { cursor: grabbing; }

  #stage-header {
    position: absolute; left: 16px; top: 14px; max-width: calc(100% - 260px); z-index: 6;
    background: rgba(15,21,33,0.94); backdrop-filter: blur(8px);
    border: 1px solid var(--border); border-radius: 10px;
    padding: 9px 14px; pointer-events: auto;
  }
  #stage-header.locked {
    background: rgba(16,30,56,0.96); border-color: #388bfd;
    box-shadow: 0 8px 24px rgba(0,0,0,0.48);
  }
  #stage-title { font-size: 13px; font-weight: 700; color: var(--text); }
  #stage-sub { font-size: 11.5px; color: var(--muted); margin-top: 2px; }
  #lock-bar {
    display: none; align-items: center; gap: 7px; flex-wrap: wrap; margin-top: 7px;
  }
  #lock-bar.active { display: flex; }
  .lock-badge {
    display: inline-flex; align-items: center;
    padding: 2px 7px; border-radius: 999px; font-size: 10px; font-weight: 800; letter-spacing: 0.04em;
    background: #1f6feb; color: #fff; flex-shrink: 0;
  }
  .hud-btn {
    padding: 3px 8px; font-size: 11px; border-radius: 5px;
    background: #1b2840; border: 1px solid #364d73; color: #e6edf3; cursor: pointer;
  }
  .hud-btn:hover { border-color: var(--accent); background: #243757; }
  .hud-btn.active { background: #1f6feb; border-color: #58a6ff; color: #fff; }
  .hud-btn.unlock { border-color: rgba(239,68,68,0.55); color: #fca5a5; }
  .hud-btn.unlock:hover { background: rgba(239,68,68,0.2); border-color: #ef4444; color: #fff; }

  #canvas-controls {
    position: absolute; right: 16px; top: 14px;
    background: rgba(15,21,33,0.92); backdrop-filter: blur(8px);
    border: 1px solid var(--border); border-radius: 9px;
    padding: 5px; display: flex; align-items: center; gap: 4px;
  }
  #hud {
    position: absolute; left: 16px; bottom: 14px;
    background: rgba(15,21,33,0.9); backdrop-filter: blur(8px);
    border: 1px solid var(--border); border-radius: 9px;
    padding: 6px 12px; font-size: 11px; color: var(--muted);
    display: flex; gap: 11px; flex-wrap: wrap; pointer-events: none;
  }
  .dot { display: inline-block; width: 8px; height: 8px; border-radius: 2px; margin-right: 4px; vertical-align: middle; }

  aside {
    background: var(--surface); border-left: 1px solid var(--border);
    display: flex; flex-direction: column; overflow: hidden;
  }
  .tabs {
    display: flex; border-bottom: 1px solid var(--border); background: var(--bg);
    padding: 0 6px; gap: 2px;
  }
  .tab {
    flex: 1; text-align: center; padding: 10px 4px; font-size: 12px; font-weight: 600;
    color: var(--muted); cursor: pointer; border-bottom: 2px solid transparent;
    transition: color 0.12s;
  }
  .tab:hover { color: var(--text); }
  .tab.active { color: var(--text); border-bottom-color: var(--accent); }

  #node-drawer {
    display: none; background: #141e30; border-bottom: 1px solid var(--border-bright);
    padding: 11px 14px; max-height: 245px; overflow-y: auto;
  }
  #node-drawer.open { display: block; }
  .drawer-head {
    display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px;
  }

  .pane { flex: 1; overflow-y: auto; padding: 14px; display: none; flex-direction: column; gap: 12px; }
  .pane.active { display: flex; }

  .card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 10px; padding: 12px 13px;
  }
  .card h3 {
    margin: 0 0 8px 0; font-size: 11px; text-transform: uppercase;
    letter-spacing: 0.06em; color: var(--muted); font-weight: 700;
  }
  .item {
    padding: 9px 6px; border-top: 1px solid rgba(36,48,71,0.75);
    font-size: 12.5px; line-height: 1.48;
  }
  .item:first-of-type { border-top: none; padding-top: 0; }
  .clickable { cursor: pointer; border-radius: 6px; }
  .clickable:hover { background: rgba(88,166,255,0.08); }

  .conflict-box {
    margin-top: 8px; padding: 9px 10px; border-radius: 8px;
    background: rgba(9,13,20,0.75); border: 1px solid var(--border);
    border-left-width: 3px;
  }
  .conflict-box.HIGH { border-left-color: var(--danger); background: rgba(248,81,73,0.06); }
  .conflict-box.MEDIUM { border-left-color: var(--warn); background: rgba(227,168,53,0.06); }
  .conflict-box.LOW { border-left-color: var(--ok); background: rgba(63,185,80,0.05); }

  .rec-text {
    margin-top: 5px; font-size: 12px; color: #dbe6f5; line-height: 1.45;
  }
  .churn-table {
    margin-top: 6px; width: 100%; border-collapse: collapse; font-size: 11.5px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .churn-table td { padding: 3px 4px; border-top: 1px solid rgba(36,48,71,0.5); }
  .churn-add { color: #3fb950; }
  .churn-del { color: #f85149; }
  .action-row {
    margin-top: 8px; display: flex; flex-wrap: wrap; gap: 6px; align-items: center;
  }

  .tag {
    display: inline-block; font-size: 10.5px; font-weight: 700; padding: 2px 6px;
    border-radius: 4px; margin-right: 5px; background: #1e293b; color: #9ecbff;
    vertical-align: middle; cursor: default;
  }
  .tag.danger { background: rgba(248,81,73,0.18); color: #ff7b72; }
  .tag.warn { background: rgba(227,168,53,0.18); color: #f0be4f; }
  .tag.ok { background: rgba(63,185,80,0.18); color: #56d364; }
  .tag.purple { background: rgba(163,113,247,0.18); color: #d2a8ff; }
  .tag.muted { background: rgba(139,156,182,0.15); color: var(--muted); }

  .muted { color: var(--muted); font-size: 12px; }
  .sublist { margin: 5px 0 0 0; padding-left: 16px; font-size: 11.5px; color: var(--muted); }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }
  pre {
    margin: 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
    white-space: pre-wrap; word-break: break-word; background: var(--bg);
    border: 1px solid var(--border); border-radius: 7px; padding: 9px; max-height: 310px; overflow: auto;
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="logo">C</div>
    <h1>contribeross</h1>
    <select id="repo-select" title="Switch loaded Relate .rl snapshot"></select>
    <span class="pill" id="stats-pill">loading...</span>
  </div>
  <div style="display:flex;align-items:center;gap:8px;">
    <span class="pill relate" id="latency-pill">0 ms</span>
    <span class="pill" id="verdict-pill">OVERVIEW</span>
  </div>
</header>

<div class="toolbar">
  <div class="toolbar-row">
    <input id="issue-input" list="dl-items" type="text" placeholder="Issue or PR # (e.g. #227, #28008)" style="width:195px">
    <datalist id="dl-items"></datalist>
    <input id="file-input" list="dl-files" type="text" placeholder="File path (e.g. extended.yml)" style="width:240px">
    <datalist id="dl-files"></datalist>
    <input id="query-input" type="text" placeholder="Topic search (Relate fulltext + vector)" style="flex:1;min-width:170px">
    <button class="primary" id="run-btn">Run Preflight</button>
    <button id="clear-btn">Reset</button>
  </div>
  <div class="toolbar-row">
    <span class="muted" style="font-size:11.5px;font-weight:600;">Quick views:</span>
    <div id="presets" style="display:flex;gap:6px;flex-wrap:wrap;"></div>
  </div>
</div>

<div id="stage">
  <canvas id="graph-canvas"></canvas>
  <div id="stage-header">
    <div id="stage-title">Repository Overview</div>
    <div id="stage-sub">Click any card to lock &amp; trace its path. Drag canvas to pan.</div>
    <div id="lock-bar"></div>
  </div>
  <div id="canvas-controls">
    <button class="sm active-mode" id="mode-layered" title="Clean left-to-right layered cards (zero overlap)">Layered</button>
    <button class="sm" id="mode-force" title="Cooled force-directed graph">Force</button>
    <button class="sm" id="btn-fit" title="Fit entire graph to view">Fit</button>
    <button class="sm" id="btn-zoom-in" title="Zoom in">+</button>
    <button class="sm" id="btn-zoom-out" title="Zoom out">&minus;</button>
  </div>
  <div id="hud">
    <span><span class="dot" style="background:#e2e8f0"></span>Person</span>
    <span><span class="dot" style="background:#a855f7"></span>PullRequest</span>
    <span><span class="dot" style="background:#ef4444"></span>Conflict / Finding</span>
    <span><span class="dot" style="background:#84cc16"></span>Issue</span>
    <span><span class="dot" style="background:#38bdf8"></span>File</span>
    <span><span class="dot" style="background:#f59e0b"></span>Workflow</span>
    <span><span class="dot" style="background:#10b981"></span>Test</span>
  </div>
</div>

<aside>
  <div class="tabs">
    <div class="tab active" data-tab="preflight">Preflight</div>
    <div class="tab" data-tab="people">Contributors</div>
    <div class="tab" data-tab="hotspots">Hotspots</div>
    <div class="tab" data-tab="security">Security</div>
    <div class="tab" data-tab="triage">Triage</div>
    <div class="tab" data-tab="cypher">Cypher</div>
  </div>

  <div id="context-bar" style="padding:7px 14px;background:#0c121e;border-bottom:1px solid var(--border);font-size:11px;color:var(--muted);display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
    <span id="ctx-repo">Repo: loading...</span>
    <span id="ctx-view" style="color:#9ecbff;font-weight:600;">Overview</span>
  </div>

  <div id="node-drawer">
    <div class="drawer-head">
      <strong id="drawer-title" style="font-size:12.5px;">Selected Node</strong>
      <button class="sm" id="drawer-close">&times;</button>
    </div>
    <div id="drawer-body"></div>
  </div>

  <div class="pane active" id="pane-preflight">
    <div class="card" id="guide-card">
      <h3>How to Explore This Graph</h3>
      <div class="muted" style="line-height:1.5;">
        <div><strong>Left → Right Flow:</strong> Repository → Contributors → PRs &amp; Issues → Touched Files → Workflows / Reviewers.</div>
        <div style="margin-top:4px;"><strong>Click to Lock (No Hover Flicker):</strong> Moving your mouse never changes the graph. <strong>Click any card</strong> to lock its full path (then use <em>Isolate Path</em>, <em>Fit Path</em>, or <em>Unlock &times;</em> / <code>Esc</code>).</div>
        <div style="margin-top:4px;"><strong>Navigation:</strong> Pick a <em>Quick View</em> above, enter an Issue/PR # or File path, or switch tabs — <strong>Contributors</strong>, <strong>Hotspots</strong>, <strong>Security</strong>, <strong>Triage</strong>, or <strong>Cypher</strong>.</div>
      </div>
    </div>
    <div class="card">
      <h3>Verdict &amp; Action Summary</h3>
      <div id="verdict-reasons" class="muted">Pick a Quick View above, or enter an Issue/PR # or File path and click Run Preflight.</div>
    </div>
    <div class="card">
      <h3>1. Conflict &amp; Duplicate Playbook</h3>
      <div id="collisions-box" class="muted">Run a preflight above to check overlapping open PRs &amp; hunk ranges.</div>
    </div>
    <div class="card">
      <h3>2. Governance-Aware Reviewers</h3>
      <div id="reviewers-box" class="muted">Run a preflight above to see CODEOWNERS &amp; GOVERNANCE.md reviewers.</div>
    </div>
    <div class="card">
      <h3>3. Blast Radius, Callers, Tests &amp; Dead Code</h3>
      <div id="blast-box" class="muted">Run a preflight above to trace inbound workflows, callers &amp; tests.</div>
    </div>
    <div class="card">
      <h3>4. Relate SHORTEST 1 Lineage</h3>
      <div id="lineage-box" class="muted">Run a preflight above to inspect multi-hop Cypher shortest paths.</div>
    </div>
  </div>

  <div class="pane" id="pane-people">
    <div class="card">
      <h3>Contributors in This Repository</h3>
      <div style="display:flex;gap:6px;margin-bottom:8px;">
        <input id="author-input" list="dl-authors" type="text" placeholder="GitHub handle (<github-handle>)" style="flex:1">
        <datalist id="dl-authors"></datalist>
        <button class="primary" id="author-btn">Inspect</button>
      </div>
      <div id="author-chips" style="margin-bottom:6px;"></div>
      <div id="author-header" class="muted">Click any contributor above to load their PRs, conflict playbooks &amp; ego-graph.</div>
    </div>
    <div class="card">
      <h3>Authored PRs &amp; Actionable Conflict Playbooks</h3>
      <div id="author-prs" class="muted">Select a contributor above to see their PRs and live overlaps.</div>
    </div>
    <div class="card">
      <h3>Adjacent Open Issues (Files They Already Know)</h3>
      <div id="author-adj" class="muted">Select a contributor above to see unclaimed open issues on touched files.</div>
    </div>
    <div class="card">
      <h3>PRs Reviewed &amp; Authored Issues</h3>
      <div id="author-other" class="muted">Select a contributor above to see review &amp; issue history.</div>
    </div>
  </div>

  <div class="pane" id="pane-hotspots">
    <div class="card">
      <h3>Merge-Conflict Magnets (&ge; 2 Open PRs)</h3>
      <div id="hs-conflicts" class="muted">Loading...</div>
    </div>
    <div class="card">
      <h3>Dead-Code &amp; Orphan Scripts</h3>
      <div id="hs-dead" class="muted">Loading...</div>
    </div>
    <div class="card">
      <h3>Hidden Governance Maintainers</h3>
      <div id="hs-hidden" class="muted">Loading...</div>
    </div>
    <div class="card">
      <h3>Tightly Coupled Files (Git Co-Change Pairs)</h3>
      <div id="hs-coupled" class="muted">Loading...</div>
    </div>
  </div>

  <div class="pane" id="pane-security">
    <div class="card">
      <h3>Security Finding Graph Overlay (ai-sec-gate / SARIF)</h3>
      <div class="muted" style="margin-bottom:8px;">Filter by rule ID to see which scanner findings are actionable vs. already fixed by an open PR or dead code.</div>
      <div id="sec-summary" class="muted" style="margin-bottom:8px;">Loading security overlay...</div>
      <div id="sec-rules" style="margin-bottom:6px;"></div>
      <div class="action-row" style="margin-top:4px;">
        <button class="sm primary" id="sec-graph-btn">Show Security Overlay on Graph</button>
        <button class="sm" id="sec-clear-rule">All Rules</button>
        <button class="sm" id="sec-handoff-btn">Copy Agent Brief</button>
      </div>
    </div>
    <div class="card">
      <h3>Graph-Triaged Findings</h3>
      <div id="sec-findings" class="muted">-</div>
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
      <h3>Live Read-Only Relate Cypher</h3>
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
</aside>

<script>
const COLORS = {
  File: "#38bdf8",
  PullRequest: "#a855f7",
  Issue: "#84cc16",
  Person: "#e2e8f0",
  Workflow: "#f59e0b",
  SecurityFinding: "#ef4444",
  Repo: "#94a3b8",
};

const CARD_W = 196, CARD_H = 48;
let activeDb = "";
let activeRepoLabel = "";
let catalogContributors = [];
let lastInspectedAuthor = "";
let layoutMode = "layered"; // "layered" | "force"
let isolateMode = false;
let forceAlpha = 0;
let defaultStageSub = "Click any card to lock & trace its full path. Drag canvas to pan.";

const canvas = document.getElementById("graph-canvas");
const ctx = canvas.getContext("2d");
let width = 800, height = 600, dpr = window.devicePixelRatio || 1;
let scale = 1, panX = 0, panY = 0;
let nodes = [], edges = [], colMeta = [];
let dragCandidate = null, dragging = null, dragMoved = false, dragStartX = 0, dragStartY = 0, dragOffX = 0, dragOffY = 0;
let selected = null, hovered = null, panning = false, panMoved = false, lastX = 0, lastY = 0;
let needsRedraw = true;

function updateStageSub() {
  const hdr = document.getElementById("stage-header");
  const el = document.getElementById("stage-sub");
  const bar = document.getElementById("lock-bar");
  if (!el || !bar || !hdr) return;
  bar.textContent = "";
  if (selected) {
    hdr.classList.add("locked");
    bar.classList.add("active");
    el.textContent = "Dimmed cards are frozen so you can pan freely · Drag any lit card to adjust";

    const badge = document.createElement("span");
    badge.className = "lock-badge";
    badge.textContent = "LOCKED";
    bar.appendChild(badge);

    const ttl = document.createElement("span");
    ttl.style.fontWeight = "600";
    ttl.style.fontSize = "11.5px";
    ttl.style.color = "#eef2f8";
    ttl.textContent = String(selected.title || "").slice(0, 34);
    bar.appendChild(ttl);

    const isoBtn = document.createElement("button");
    isoBtn.type = "button";
    isoBtn.className = "hud-btn" + (isolateMode ? " active" : "");
    isoBtn.textContent = isolateMode ? "Isolated ✓" : "Isolate Path";
    isoBtn.title = "Hide unrelated cards and center only this path";
    isoBtn.addEventListener("click", (ev) => { ev.stopPropagation(); toggleIsolate(); });
    bar.appendChild(isoBtn);

    const fitBtn = document.createElement("button");
    fitBtn.type = "button";
    fitBtn.className = "hud-btn";
    fitBtn.textContent = "Fit Path";
    fitBtn.title = "Zoom to frame the entire highlighted path";
    fitBtn.addEventListener("click", (ev) => { ev.stopPropagation(); fitLockedPath(); });
    bar.appendChild(fitBtn);

    const unBtn = document.createElement("button");
    unBtn.type = "button";
    unBtn.className = "hud-btn unlock";
    unBtn.textContent = "Unlock ×";
    unBtn.title = "Unlock path (Esc)";
    unBtn.addEventListener("click", (ev) => { ev.stopPropagation(); unlockSelection(); });
    bar.appendChild(unBtn);
  } else {
    hdr.classList.remove("locked");
    bar.classList.remove("active");
    el.textContent = defaultStageSub;
  }
}

function lockNode(target, opts) {
  if (!target) return;
  const o = opts || {};
  selected = target;
  hovered = null;
  showDrawer(target);
  if (isolateMode) {
    applyLayeredLayout();
  } else if (o.fit) {
    fitLockedPath();
  }
  updateStageSub();
  needsRedraw = true;
}

function unlockSelection() {
  const wasIso = isolateMode;
  selected = null;
  hovered = null;
  isolateMode = false;
  closeDrawer();
  if (wasIso) {
    if (layoutMode === "layered") applyLayeredLayout();
    else startForceLayout();
  }
  updateStageSub();
  needsRedraw = true;
}

function toggleIsolate() {
  if (!selected) return;
  isolateMode = !isolateMode;
  if (isolateMode || layoutMode === "layered") applyLayeredLayout();
  else startForceLayout();
  updateStageSub();
  needsRedraw = true;
}

function focusCanvasNode(matchFn) {
  const target = nodes.find(matchFn);
  if (!target) return false;
  lockNode(target, { fit: true });
  return true;
}

function resize() {
  const rect = canvas.parentElement.getBoundingClientRect();
  width = rect.width; height = rect.height;
  canvas.width = width * dpr; canvas.height = height * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  needsRedraw = true;
}
resize();
window.addEventListener("resize", resize);

function apiUrl(path, paramsObj) {
  const params = new URLSearchParams();
  if (activeDb) params.set("db", activeDb);
  if (paramsObj) {
    Object.entries(paramsObj).forEach(([k, v]) => {
      if (v !== undefined && v !== null && String(v).trim() !== "") params.set(k, String(v).trim());
    });
  }
  const qs = params.toString();
  return qs ? path + "?" + qs : path;
}

function defaultColumnFor(n) {
  if (typeof n.column === "number") return n.column;
  if (n.label === "Repo") return 0;
  if (n.label === "Person") return 1;
  if (n.label === "Issue") return 2;
  if (n.label === "PullRequest" && !n.collision) return 2;
  if (n.label === "File" && n.category !== "test") return 3;
  if (n.label === "PullRequest" && n.collision) return 4;
  if (n.label === "Workflow" || n.category === "test") return 4;
  return 4;
}

function inferColumnHeading(list) {
  const labels = new Set(list.map((n) => n.label));
  if (labels.has("Repo")) return "REPOSITORY";
  if (list.some((n) => n.collision)) return "CONFLICTING PRs";
  if (labels.has("PullRequest") && labels.has("Issue")) return "PRs & ISSUES";
  if (labels.has("PullRequest")) return "PULL REQUESTS";
  if (labels.has("Issue")) return "ISSUES";
  if (labels.has("File") && list.every((n) => n.category === "test")) return "TESTS";
  if (labels.has("File")) return "FILES";
  if (labels.has("Workflow") && labels.has("Person")) return "WORKFLOWS & REVIEWERS";
  if (labels.has("Workflow")) return "WORKFLOWS";
  if (labels.has("SecurityFinding")) return "SECURITY FINDINGS";
  if (labels.has("Person")) return list.some((n) => (n.column || 0) >= 3) ? "REVIEWERS / AUTHORS" : "CONTRIBUTORS";
  return "";
}

function layoutNodeList(listToPlace) {
  const cols = new Map();
  listToPlace.forEach((n) => {
    const c = defaultColumnFor(n);
    if (!cols.has(c)) cols.set(c, []);
    cols.get(c).push(n);
  });
  const colKeys = Array.from(cols.keys()).sort((a, b) => a - b);
  const MAX_ROWS = 7;
  const subGapX = CARD_W + 30;
  const colGapX = 112;
  const rowGapY = CARD_H + 22;
  colMeta = [];
  let cursorX = 0;

  colKeys.forEach((ck) => {
    const list = cols.get(ck);
    list.sort((a, b) => (b.focus ? 1 : 0) - (a.focus ? 1 : 0) || String(a.title).localeCompare(String(b.title)));
    const subCols = Math.max(1, Math.ceil(list.length / MAX_ROWS));
    const perSub = Math.ceil(list.length / subCols);
    const groupW = (subCols - 1) * subGapX + CARD_W;
    const groupStartX = cursorX + CARD_W / 2;
    colMeta.push({ cx: cursorX + groupW / 2, label: inferColumnHeading(list) });

    list.forEach((n, idx) => {
      const sc = Math.floor(idx / perSub);
      const ri = idx % perSub;
      const rowsInSub = Math.min(perSub, list.length - sc * perSub);
      const totalH = (rowsInSub - 1) * rowGapY;
      n.x = groupStartX + sc * subGapX;
      n.y = ri * rowGapY - totalH / 2;
      n.vx = 0; n.vy = 0;
    });
    cursorX += groupW + colGapX;
  });
}

function applyLayeredLayout() {
  if (isolateMode && selected) {
    const { litIds } = computeFocusLineage(selected, nodes, edges);
    const subset = nodes.filter((n) => litIds.has(n.id));
    layoutNodeList(subset);
    forceAlpha = 0;
    fitNodesToView(subset);
    return;
  }
  layoutNodeList(nodes);
  forceAlpha = 0;
  fitNodesToView(nodes);
}

function startForceLayout() {
  isolateMode = false;
  const r = Math.max(180, nodes.length * 14);
  nodes.forEach((n, i) => {
    const angle = (i / Math.max(1, nodes.length)) * Math.PI * 2;
    n.x = Math.cos(angle) * r;
    n.y = Math.sin(angle) * r;
    n.vx = 0; n.vy = 0;
  });
  forceAlpha = 1.0;
  updateStageSub();
  needsRedraw = true;
}

function fitNodesToView(targetNodes) {
  const list = (targetNodes && targetNodes.length) ? targetNodes : nodes;
  if (!list.length) { scale = 1; panX = width / 2; panY = height / 2; needsRedraw = true; return; }
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  list.forEach((n) => {
    minX = Math.min(minX, n.x - CARD_W / 2);
    maxX = Math.max(maxX, n.x + CARD_W / 2);
    minY = Math.min(minY, n.y - CARD_H / 2 - 28);
    maxY = Math.max(maxY, n.y + CARD_H / 2);
  });
  const padX = 76, padTop = 112, padBottom = 68;
  const boxW = Math.max(200, maxX - minX);
  const boxH = Math.max(120, maxY - minY);
  const sx = Math.max(180, width - padX * 2) / boxW;
  const sy = Math.max(160, height - padTop - padBottom) / boxH;
  scale = Math.max(0.32, Math.min(1.12, Math.min(sx, sy)));
  const cx = (minX + maxX) / 2;
  const cy = (minY + maxY) / 2;
  panX = width / 2 - cx * scale;
  panY = (padTop + (height - padTop - padBottom) / 2) - cy * scale;
  needsRedraw = true;
}

function fitToView() {
  if (isolateMode && selected) fitLockedPath();
  else fitNodesToView(nodes);
}

function fitLockedPath() {
  if (!selected) { fitNodesToView(nodes); return; }
  const { litIds } = computeFocusLineage(selected, nodes, edges);
  const subset = nodes.filter((n) => litIds.has(n.id));
  fitNodesToView(subset.length ? subset : [selected]);
}

function loadSubgraph(sub, bannerTitle, bannerSub) {
  selected = null; hovered = null; isolateMode = false;
  closeDrawer();
  if (bannerTitle) {
    document.getElementById("stage-title").textContent = bannerTitle;
    const cv = document.getElementById("ctx-view");
    if (cv) cv.textContent = bannerTitle.length > 38 ? bannerTitle.slice(0, 36) + "…" : bannerTitle;
  }
  if (bannerSub) defaultStageSub = bannerSub;
  updateStageSub();
  const rawNodes = (sub && sub.nodes) || [];
  const rawEdges = (sub && sub.edges) || [];
  nodes = rawNodes.map((n) => ({ ...n, x: 0, y: 0, vx: 0, vy: 0 }));
  const byId = new Map(nodes.map((n) => [n.id, n]));
  edges = rawEdges.map((e) => ({ ...e, src: byId.get(e.source), dst: byId.get(e.target) })).filter((e) => e.src && e.dst);
  if (layoutMode === "layered") applyLayeredLayout();
  else startForceLayout();
}

function setVerdict(verdict, elapsedMs) {
  const pill = document.getElementById("verdict-pill");
  pill.textContent = verdict || "OVERVIEW";
  pill.className = "pill";
  if (verdict && (verdict.startsWith("STOP") || verdict.startsWith("NOT FOUND"))) pill.classList.add("stop");
  else if (verdict && (verdict.startsWith("CAUTION") || verdict.startsWith("CONFLICT"))) pill.classList.add("caution");
  else if (verdict && verdict.startsWith("CLEAR")) pill.classList.add("clear");
  if (elapsedMs !== undefined) {
    document.getElementById("latency-pill").textContent = elapsedMs + " ms (Relate)";
  }
}

function switchTab(name, fromUserClick) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("active", p.id === "pane-" + name));
  if (fromUserClick) {
    if (name === "people" && !lastInspectedAuthor && catalogContributors.length) {
      inspectContributor(catalogContributors[0].login);
    } else if (name === "security" && lastSecurityData && lastSecurityData.total_findings) {
      loadSecurity("", true);
    }
  }
}
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => switchTab(t.dataset.tab, true)));

function makeTag(text, cls) {
  const s = document.createElement("span");
  s.className = "tag" + (cls ? " " + cls : "");
  s.textContent = text;
  return s;
}

function makeLink(label, url) {
  if (url && (url.startsWith("https://") || url.startsWith("http://"))) {
    const a = document.createElement("a");
    a.href = url; a.target = "_blank"; a.rel = "noopener"; a.textContent = label;
    a.addEventListener("click", (ev) => ev.stopPropagation());
    return a;
  }
  const sp = document.createElement("span");
  sp.textContent = label;
  return sp;
}

function makeCopyButton(label, textToCopy) {
  const btn = document.createElement("button");
  btn.className = "sm";
  btn.textContent = label;
  btn.addEventListener("click", async (ev) => {
    ev.stopPropagation();
    try {
      await navigator.clipboard.writeText(textToCopy);
      const prev = btn.textContent;
      btn.textContent = "Copied!";
      setTimeout(() => { btn.textContent = prev; }, 1400);
    } catch (_) {
      window.prompt("Copy command/text:", textToCopy);
    }
  });
  return btn;
}

function makeAgentBriefButton(label, paramsObj) {
  const btn = document.createElement("button");
  btn.className = "sm";
  btn.textContent = label;
  btn.title = "Copy compact Markdown context brief ready to paste into any coding agent";
  btn.addEventListener("click", async (ev) => {
    ev.stopPropagation();
    const prev = btn.textContent;
    btn.textContent = "Building…";
    try {
      const resp = await fetch(apiUrl("/api/handoff", paramsObj));
      const data = await resp.json();
      const md = data.markdown || "";
      try {
        await navigator.clipboard.writeText(md);
        btn.textContent = "Copied Brief!";
      } catch (_) {
        window.prompt("Copy Agent Brief (Cmd+C):", md);
        btn.textContent = prev;
      }
      setTimeout(() => { btn.textContent = prev; }, 1600);
    } catch (_) {
      btn.textContent = "Error";
      setTimeout(() => { btn.textContent = prev; }, 1400);
    }
  });
  return btn;
}

function makeFileChip(fp) {
  const btn = document.createElement("span");
  btn.className = "chip-btn";
  btn.textContent = fp;
  btn.title = "Run preflight on " + fp;
  btn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    document.getElementById("issue-input").value = "";
    document.getElementById("file-input").value = fp;
    document.getElementById("query-input").value = "";
    runPreflightUI({ file: fp });
  });
  return btn;
}

function riskTagClass(risk) {
  if (risk === "HIGH") return "danger";
  if (risk === "MEDIUM") return "warn";
  return "ok";
}

function renderActionableConflictCard(c, myPrNum) {
  const box = document.createElement("div");
  const risk = c.risk || "MEDIUM";
  box.className = "conflict-box " + risk;

  const top = document.createElement("div");
  top.appendChild(makeTag(risk + " RISK", riskTagClass(risk)));
  if (c.draft) top.appendChild(makeTag("DRAFT", "muted"));
  top.appendChild(makeLink("PR #" + c.number + " — " + c.title, c.url));
  box.appendChild(top);

  const meta = document.createElement("div");
  meta.className = "muted";
  const upd = c.updated_at ? " · updated " + c.updated_at.slice(0, 10) : "";
  meta.textContent = (c.author ? "by @" + c.author : "") + upd;
  box.appendChild(meta);

  if (c.recommendation) {
    const rec = document.createElement("div");
    rec.className = "rec-text";
    rec.textContent = c.recommendation;
    box.appendChild(rec);
  }

  if (c.overlap_details && c.overlap_details.length) {
    const tbl = document.createElement("table");
    tbl.className = "churn-table";
    c.overlap_details.forEach((d) => {
      const tr = document.createElement("tr");
      const tdPath = document.createElement("td");
      tdPath.appendChild(makeFileChip(d.path));
      if (d.hunk_summary) {
        const hCls = d.hunk_status === "OVERLAPPING" ? "danger" : (d.hunk_status === "NEARBY" ? "warn" : "ok");
        const hWrap = document.createElement("div");
        hWrap.style.marginTop = "3px";
        hWrap.appendChild(makeTag(d.hunk_summary, hCls));
        tdPath.appendChild(hWrap);
      }
      tr.appendChild(tdPath);

      const tdCh = document.createElement("td");
      tdCh.style.textAlign = "right";
      if (d.your_adds !== undefined) {
        const y = document.createElement("span");
        y.className = "muted";
        y.textContent = "yours +" + d.your_adds + "/-" + d.your_dels + "  vs  ";
        tdCh.appendChild(y);
        const oa = document.createElement("span"); oa.className = "churn-add"; oa.textContent = "+" + d.other_adds;
        const od = document.createElement("span"); od.className = "churn-del"; od.textContent = " / -" + d.other_dels;
        tdCh.appendChild(oa); tdCh.appendChild(od);
      } else {
        const oa = document.createElement("span"); oa.className = "churn-add"; oa.textContent = "+" + (d.additions || 0);
        const od = document.createElement("span"); od.className = "churn-del"; od.textContent = " / -" + (d.deletions || 0);
        tdCh.appendChild(oa); tdCh.appendChild(od);
      }
      tr.appendChild(tdCh);
      tbl.appendChild(tr);
    });
    box.appendChild(tbl);
  }

  const actions = document.createElement("div");
  actions.className = "action-row";
  const locBtn = document.createElement("button");
  locBtn.className = "sm";
  locBtn.textContent = "Lock Path in Graph";
  locBtn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    const ok = focusCanvasNode((n) => n.label === "PullRequest" && String(n.title).includes("#" + c.number));
    if (!ok && myPrNum) openConflictFocus(myPrNum);
  });
  actions.appendChild(locBtn);
  if (myPrNum) {
    const fBtn = document.createElement("button");
    fBtn.className = "sm primary";
    fBtn.textContent = "Focus Conflict Graph";
    fBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openConflictFocus(myPrNum);
    });
    actions.appendChild(fBtn);
  }
  if (c.files_url) {
    const a = makeLink("View Diff on GitHub ↗", c.files_url);
    if (a.tagName === "A") {
      a.style.fontSize = "11.5px";
      a.style.fontWeight = "600";
      a.addEventListener("click", (ev) => ev.stopPropagation());
      actions.appendChild(a);
    }
  }
  if (c.diff_command) {
    actions.appendChild(makeCopyButton("Copy gh pr diff", c.diff_command));
  }
  if (c.pr_comment_template) {
    actions.appendChild(makeCopyButton("Copy PR Comment", c.pr_comment_template));
  }
  box.appendChild(actions);
  return box;
}

async function openConflictFocus(prNumber) {
  try {
    const resp = await fetch(apiUrl("/api/conflict-focus", { pr: prNumber }));
    const data = await resp.json();
    if (!data.found) return;
    setVerdict("CONFLICT FOCUS: PR #" + prNumber, data.elapsed_ms);
    loadSubgraph(
      data.subgraph,
      "Conflict Map for PR #" + prNumber + " (" + data.conflicts.length + " open overlap(s))",
      "Left-to-right: Author → Your PR → Shared Files (+adds/-dels) → Overlapping Open PRs → Authors"
    );
    switchTab("preflight");
    const rBox = document.getElementById("verdict-reasons");
    rBox.textContent = "";
    const head = document.createElement("div");
    head.className = "item";
    head.appendChild(makeTag("YOUR PR", "purple"));
    head.appendChild(makeLink("PR #" + data.pr.number + " — " + data.pr.title, data.pr.url));
    if (data.pr.files_url) {
      const sp = document.createElement("div");
      sp.className = "action-row";
      const lnk = makeLink("Open Your PR Diff on GitHub ↗", data.pr.files_url);
      lnk.style.fontSize = "12px";
      sp.appendChild(lnk);
      sp.appendChild(makeCopyButton("Copy Rebase Command", "git fetch upstream && git rebase upstream/main"));
      sp.appendChild(makeAgentBriefButton("Copy Agent Brief", { mode: "pr", pr: data.pr.number }));
      head.appendChild(sp);
    }
    rBox.appendChild(head);

    const cBox = document.getElementById("collisions-box");
    cBox.textContent = "";
    if (!data.conflicts.length) {
      cBox.textContent = "No open PRs currently overlap with PR #" + prNumber + ".";
    } else {
      data.conflicts.forEach((c) => cBox.appendChild(renderActionableConflictCard(c, null)));
    }
  } catch (err) {
    document.getElementById("verdict-reasons").textContent = "Conflict focus failed: " + err;
  }
}

function renderPreflightReport(rep) {
  setVerdict(rep.verdict, rep.elapsed_ms);
  let title = "Preflight Graph";
  if (rep.target_issue) {
    const k = rep.target_issue.kind === "pr" ? "PR" : "Issue";
    title = k + " #" + rep.target_issue.number + " (" + rep.target_issue.state + ")";
  } else if (rep.target_files && rep.target_files.length) {
    title = rep.target_files[0];
  } else if (rep.query_text) {
    title = 'Search: "' + rep.query_text + '"';
  }
  loadSubgraph(
    rep.subgraph,
    title,
    (rep.subgraph.nodes || []).length + " nodes · " + (rep.subgraph.edges || []).length + " edges · " + rep.elapsed_ms + " ms"
  );
  switchTab("preflight");

  const rBox = document.getElementById("verdict-reasons");
  rBox.textContent = "";
  if (rep.target_issue) {
    const head = document.createElement("div");
    head.className = "item";
    const kindTag = rep.target_issue.kind === "pr" ? "PR" : "ISSUE";
    head.appendChild(makeTag(kindTag, "purple"));
    head.appendChild(makeTag(rep.target_issue.state.toUpperCase(), rep.target_issue.state === "open" ? "ok" : ""));
    head.appendChild(makeLink("#" + rep.target_issue.number + " — " + rep.target_issue.title, rep.target_issue.url));
    if (rep.target_issue.kind === "pr") {
      const act = document.createElement("div");
      act.className = "action-row";
      const btn = document.createElement("button");
      btn.className = "sm primary";
      btn.textContent = "Focus Conflict Graph for PR #" + rep.target_issue.number;
      btn.addEventListener("click", () => openConflictFocus(rep.target_issue.number));
      act.appendChild(btn);
      if (rep.target_issue.author) {
        const aBtn = document.createElement("button");
        aBtn.className = "sm";
        aBtn.textContent = "View @" + rep.target_issue.author + "'s PRs";
        aBtn.addEventListener("click", () => inspectContributor(rep.target_issue.author));
        act.appendChild(aBtn);
      }
      head.appendChild(act);
    }
    rBox.appendChild(head);
  }
  (rep.reasons || []).forEach((r) => {
    const d = document.createElement("div");
    d.className = "item";
    d.textContent = r;
    rBox.appendChild(d);
  });
  const briefRow = document.createElement("div");
  briefRow.className = "action-row";
  briefRow.appendChild(makeAgentBriefButton("Copy Agent Brief for This Preflight", {
    mode: "preflight",
    issue: rep.target_issue ? rep.target_issue.number : "",
    file: (rep.target_files && rep.target_files.length) ? rep.target_files[0] : "",
    query: rep.query_text || "",
  }));
  rBox.appendChild(briefRow);

  const cBox = document.getElementById("collisions-box");
  cBox.textContent = "";
  if (!rep.collisions || rep.collisions.length === 0) {
    cBox.textContent = "No overlapping PRs or issues detected.";
  } else {
    const myPr = (rep.target_issue && rep.target_issue.kind === "pr") ? rep.target_issue.number : null;
    rep.collisions.slice(0, 8).forEach((c) => {
      if (c.kind === "open_pr_file_overlap" || c.kind === "recent_pr_file_overlap") {
        cBox.appendChild(renderActionableConflictCard(c, myPr));
      } else {
        const d = document.createElement("div");
        d.className = "item clickable";
        d.appendChild(makeTag(c.state.toUpperCase(), "muted"));
        d.appendChild(makeLink("#" + c.number + " " + c.title, c.url));
        const ev = document.createElement("div");
        ev.className = "muted";
        ev.textContent = (c.evidence || []).join(" · ");
        d.appendChild(ev);
        d.addEventListener("click", () => runPreflightUI({ issue: c.number }));
        cBox.appendChild(d);
      }
    });
  }

  const revBox = document.getElementById("reviewers-box");
  revBox.textContent = "";
  if (!rep.reviewers || rep.reviewers.length === 0) {
    revBox.textContent = "No direct reviewers recorded.";
  } else {
    rep.reviewers.slice(0, 10).forEach((r) => {
      const d = document.createElement("div");
      d.className = "item clickable";
      const strong = document.createElement("strong");
      strong.textContent = "@" + r.login + " ";
      d.appendChild(strong);
      if (r.governance_role) d.appendChild(makeTag(r.governance_role, "ok"));
      if (r.hidden_governance_role) d.appendChild(makeTag("HIDDEN GOVERNANCE ROLE", "warn"));
      if (r.is_codeowner) d.appendChild(makeTag("CODEOWNER"));
      const sub = document.createElement("div");
      sub.className = "muted";
      const states = (r.review_states || []).length ? " [" + r.review_states.join(", ") + "]" : "";
      sub.textContent = "PRs reviewed: " + r.prs_reviewed + states + " · GitHub assoc: " + (r.github_association || "none");
      d.appendChild(sub);
      const act = document.createElement("div");
      act.className = "action-row";
      const lockBtn = document.createElement("button");
      lockBtn.className = "sm";
      lockBtn.textContent = "Lock Path in Graph";
      lockBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (!focusCanvasNode((n) => n.label === "Person" && String(n.title).toLowerCase().includes(String(r.login).toLowerCase()))) {
          inspectContributor(r.login);
        }
      });
      act.appendChild(lockBtn);
      d.appendChild(act);
      d.addEventListener("click", () => {
        if (!focusCanvasNode((n) => n.label === "Person" && String(n.title).toLowerCase().includes(String(r.login).toLowerCase()))) {
          inspectContributor(r.login);
        }
      });
      revBox.appendChild(d);
    });
  }

  const bBox = document.getElementById("blast-box");
  bBox.textContent = "";
  if (!rep.blast_radius || rep.blast_radius.length === 0) {
    bBox.textContent = "No target files resolved for this query.";
  } else {
    rep.blast_radius.slice(0, 10).forEach((b) => {
      const d = document.createElement("div");
      d.className = "item";
      d.appendChild(makeTag(b.probable_dead_code ? "DEAD CODE" : "REACHABLE", b.probable_dead_code ? "danger" : "ok"));
      d.appendChild(makeFileChip(b.path));
      if (b.dead_code_reason) {
        const warn = document.createElement("div");
        warn.style.color = "#ff7b72"; warn.style.fontSize = "12px"; warn.style.marginTop = "4px";
        warn.textContent = b.dead_code_reason;
        d.appendChild(warn);
      }
      const ul = document.createElement("ul");
      ul.className = "sublist";
      if ((b.workflows_calling || []).length) {
        const li = document.createElement("li");
        li.textContent = "Workflows: " + b.workflows_calling.map((w) => w.name).join(", ");
        ul.appendChild(li);
      }
      if ((b.inbound_references || []).length) {
        const li = document.createElement("li");
        li.textContent = "Called/imported by: " + b.inbound_references.slice(0, 5).map((x) => x.path + " [" + x.kind + "]").join(", ");
        ul.appendChild(li);
      }
      if ((b.tests_covering || []).length) {
        const li = document.createElement("li");
        li.textContent = "Covering tests: " + b.tests_covering.join(", ");
        ul.appendChild(li);
      }
      if ((b.co_changed_files || []).length) {
        const li = document.createElement("li");
        li.textContent = "Co-changed in git: " + b.co_changed_files.slice(0, 5).map((x) => x.path + " (" + x.count + "x)").join(", ");
        ul.appendChild(li);
      }
      if (ul.childNodes.length) d.appendChild(ul);
      bBox.appendChild(d);
    });
  }

  const lBox = document.getElementById("lineage-box");
  lBox.textContent = "";
  if (!rep.lineage_paths || rep.lineage_paths.length === 0) {
    lBox.textContent = "No multi-hop shortest paths found for current query.";
  } else {
    rep.lineage_paths.slice(0, 10).forEach((lp) => {
      const d = document.createElement("div");
      d.className = "item";
      d.appendChild(makeTag(lp.hops + " hop(s)"));
      d.appendChild(document.createTextNode(lp.source + " → " + lp.target));
      lBox.appendChild(d);
    });
  }
}

async function runPreflightUI(opts) {
  try {
    const resp = await fetch(apiUrl("/api/preflight", {
      file: opts.file || "",
      issue: opts.issue !== undefined ? String(opts.issue) : "",
      query: opts.query || "",
    }));
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    renderPreflightReport(await resp.json());
  } catch (err) {
    setVerdict("ERROR", 0);
    document.getElementById("verdict-reasons").textContent = "Preflight request failed: " + err;
  }
}

async function inspectContributor(login) {
  const clean = (login || "").trim().replace(/^@/, "");
  if (!clean) return;
  document.getElementById("author-input").value = clean;
  switchTab("people");
  try {
    const resp = await fetch(apiUrl("/api/contributor", { login: clean }));
    const data = await resp.json();
    const hdr = document.getElementById("author-header");
    hdr.textContent = "";
    if (!data.found) {
      hdr.textContent = "Contributor @" + clean + " was not found in this .rl snapshot.";
      document.getElementById("author-prs").textContent = "-";
      document.getElementById("author-adj").textContent = "-";
      document.getElementById("author-other").textContent = "-";
      return;
    }
    const nameStr = data.name ? " (" + data.name + ")" : "";
    hdr.appendChild(makeLink("@" + data.login + nameStr, "https://github.com/" + data.login));
    hdr.appendChild(document.createTextNode(" "));
    if (data.governance_role) hdr.appendChild(makeTag(data.governance_role, "ok"));
    if (data.hidden_governance_role) hdr.appendChild(makeTag("HIDDEN GOVERNANCE ROLE", "warn"));
    const meta = document.createElement("div");
    meta.className = "muted";
    meta.textContent = data.authored_prs.length + " PR(s) authored · " + data.reviewed_prs.length + " reviewed · " + data.elapsed_ms + " ms";
    hdr.appendChild(meta);
    const hdrAct = document.createElement("div");
    hdrAct.className = "action-row";
    hdrAct.appendChild(makeAgentBriefButton("Copy Agent Brief (All Open PRs)", { mode: "contributor", login: data.login }));
    hdr.appendChild(hdrAct);

    lastInspectedAuthor = data.login;
    setVerdict("@" + data.login.toUpperCase(), data.elapsed_ms);
    loadSubgraph(
      data.subgraph,
      "Contributor Graph: @" + data.login,
      "Click 'Focus Conflict Graph' on any colliding PR for a clean diff & rebase playbook"
    );

    const prBox = document.getElementById("author-prs");
    prBox.textContent = "";
    if (!data.authored_prs.length) {
      prBox.textContent = "No authored PRs in this snapshot.";
    } else {
      data.authored_prs.forEach((p) => {
        const d = document.createElement("div");
        d.className = "item";
        const stCls = p.state === "open" ? "ok" : (p.state === "merged" ? "purple" : "muted");
        d.appendChild(makeTag(p.state.toUpperCase(), stCls));
        if (p.conflicting_open_prs && p.conflicting_open_prs.length) {
          d.appendChild(makeTag(p.conflicting_open_prs.length + " OVERLAP(S)", "warn"));
        } else if (p.state === "open") {
          d.appendChild(makeTag("CLEAN — 0 CONFLICTS", "ok"));
        }
        d.appendChild(makeLink("PR #" + p.number + " — " + p.title, p.url));

        if (p.reviewers && p.reviewers.length) {
          const rv = document.createElement("div");
          rv.className = "muted"; rv.style.marginTop = "3px";
          rv.textContent = "Reviewed by: " + p.reviewers.map((r) => "@" + r.login + (r.governance_role ? " [" + r.governance_role + "]" : "") + " (" + r.state + ")").join(", ");
          d.appendChild(rv);
        }

        const prAct = document.createElement("div");
        prAct.className = "action-row";
        const preBtn = document.createElement("button");
        preBtn.className = "sm";
        preBtn.textContent = "Full Preflight";
        preBtn.addEventListener("click", () => {
          document.getElementById("issue-input").value = "#" + p.number;
          document.getElementById("file-input").value = "";
          runPreflightUI({ issue: p.number });
        });
        prAct.appendChild(preBtn);
        if (p.conflicting_open_prs && p.conflicting_open_prs.length) {
          const cfBtn = document.createElement("button");
          cfBtn.className = "sm primary";
          cfBtn.textContent = "Focus Conflict Graph";
          cfBtn.addEventListener("click", () => openConflictFocus(p.number));
          prAct.appendChild(cfBtn);
        }
        prAct.appendChild(makeAgentBriefButton("Copy Agent Brief", { mode: "pr", pr: p.number }));
        d.appendChild(prAct);

        if (p.conflicting_open_prs && p.conflicting_open_prs.length) {
          p.conflicting_open_prs.forEach((c) => d.appendChild(renderActionableConflictCard(c, p.number)));
        }
        prBox.appendChild(d);
      });
    }

    const adjBox = document.getElementById("author-adj");
    adjBox.textContent = "";
    if (!data.adjacent_open_issues.length) {
      adjBox.textContent = "No open issues currently reference files adjacent to @" + data.login + "'s PRs.";
    } else {
      data.adjacent_open_issues.forEach((ai) => {
        const d = document.createElement("div");
        d.className = "item clickable";
        d.appendChild(makeTag("#" + ai.number, "ok"));
        d.appendChild(makeLink(ai.title, ai.url));
        const via = document.createElement("div");
        via.className = "muted";
        if (ai.match_type === "1-hop" && ai.source_files && ai.source_files.length) {
          via.textContent = "1-hop via: " + (ai.via_files || []).slice(0, 3).join(", ") + " (coupled with " + ai.source_files.slice(0, 2).join(", ") + ")";
        } else {
          via.textContent = "Direct file match: " + (ai.via_files || []).slice(0, 3).join(", ");
        }
        d.appendChild(via);
        d.addEventListener("click", () => runPreflightUI({ issue: ai.number }));
        adjBox.appendChild(d);
      });
    }

    const othBox = document.getElementById("author-other");
    othBox.textContent = "";
    if (!data.reviewed_prs.length && !data.authored_issues.length) {
      othBox.textContent = "None in this snapshot.";
    } else {
      data.reviewed_prs.slice(0, 8).forEach((rp) => {
        const d = document.createElement("div");
        d.className = "item clickable";
        d.appendChild(makeTag("REVIEWED " + rp.review_state));
        d.appendChild(makeLink("PR #" + rp.number + " — " + rp.title, rp.url));
        d.addEventListener("click", () => runPreflightUI({ issue: rp.number }));
        othBox.appendChild(d);
      });
      data.authored_issues.slice(0, 6).forEach((ai) => {
        const d = document.createElement("div");
        d.className = "item clickable";
        d.appendChild(makeTag("ISSUE " + ai.state.toUpperCase(), "ok"));
        d.appendChild(makeLink("#" + ai.number + " — " + ai.title, ai.url));
        d.addEventListener("click", () => runPreflightUI({ issue: ai.number }));
        othBox.appendChild(d);
      });
    }
  } catch (err) {
    document.getElementById("author-header").textContent = "Contributor lookup failed: " + err;
  }
}

async function loadHotspots() {
  try {
    const resp = await fetch(apiUrl("/api/hotspots"));
    const data = await resp.json();

    const hc = document.getElementById("hs-conflicts");
    hc.textContent = "";
    if (!data.conflict_files.length) hc.textContent = "No multi-PR file collisions currently open.";
    else data.conflict_files.forEach((f) => {
      const d = document.createElement("div");
      d.className = "item clickable";
      d.appendChild(makeTag(f.open_pr_count + " OPEN PRs", "danger"));
      const st = document.createElement("strong"); st.textContent = f.path;
      d.appendChild(st);
      const sub = document.createElement("div"); sub.className = "muted";
      sub.textContent = f.prs.map((p) => "#" + p.number + " " + p.title.slice(0, 32)).join(" · ");
      d.appendChild(sub);
      d.addEventListener("click", () => { document.getElementById("file-input").value = f.path; runPreflightUI({ file: f.path }); });
      hc.appendChild(d);
    });

    const hd = document.getElementById("hs-dead");
    hd.textContent = "";
    if (!data.dead_code_files.length) hd.textContent = "No dead-code script candidates flagged.";
    else data.dead_code_files.forEach((f) => {
      const d = document.createElement("div");
      d.className = "item clickable";
      d.appendChild(makeTag(f.missing_workflow_ref ? "MISSING WORKFLOW" : "0 REFS", "warn"));
      const st = document.createElement("strong"); st.textContent = f.path;
      d.appendChild(st);
      if (f.missing_workflow_ref) {
        const sub = document.createElement("div"); sub.className = "muted";
        sub.textContent = 'Looks up deleted workflow "' + f.missing_workflow_ref + '"';
        d.appendChild(sub);
      }
      d.addEventListener("click", () => { document.getElementById("file-input").value = f.path; runPreflightUI({ file: f.path }); });
      hd.appendChild(d);
    });

    const hh = document.getElementById("hs-hidden");
    hh.textContent = "";
    if (!data.hidden_maintainers.length) hh.textContent = "No hidden governance roles in this snapshot.";
    else data.hidden_maintainers.forEach((m) => {
      const d = document.createElement("div");
      d.className = "item clickable";
      const st = document.createElement("strong"); st.textContent = "@" + m.login + " ";
      d.appendChild(st);
      d.appendChild(makeTag(m.role, "ok"));
      d.appendChild(makeTag("GH: " + (m.github_association || "hidden"), "warn"));
      const sub = document.createElement("div"); sub.className = "muted";
      sub.textContent = (m.name ? m.name + " · " : "") + m.prs_reviewed + " PR(s) reviewed";
      d.appendChild(sub);
      d.addEventListener("click", () => inspectContributor(m.login));
      hh.appendChild(d);
    });

    const hp = document.getElementById("hs-coupled");
    hp.textContent = "";
    if (!data.coupled_pairs.length) hp.textContent = "No git co-change pairs ingested.";
    else data.coupled_pairs.forEach((cp) => {
      const d = document.createElement("div");
      d.className = "item clickable";
      d.appendChild(makeTag(cp.count + "x"));
      d.appendChild(document.createTextNode(cp.file_a + "  ↔  " + cp.file_b));
      d.addEventListener("click", () => { document.getElementById("file-input").value = cp.file_a; runPreflightUI({ file: cp.file_a }); });
      hp.appendChild(d);
    });
  } catch (err) {
    document.getElementById("hs-conflicts").textContent = "Hotspots failed: " + err;
  }
}

async function loadCatalog() {
  try {
    const resp = await fetch(apiUrl("/api/catalog"));
    const cat = await resp.json();

    const dlItems = document.getElementById("dl-items");
    dlItems.textContent = "";
    (cat.prs || []).forEach((p) => {
      const opt = document.createElement("option");
      opt.value = "#" + p.number;
      opt.label = "[PR " + p.state + "] " + (p.author ? "@" + p.author + ": " : "") + p.title.slice(0, 60);
      dlItems.appendChild(opt);
    });
    (cat.issues || []).forEach((i) => {
      const opt = document.createElement("option");
      opt.value = "#" + i.number;
      opt.label = "[Issue " + i.state + "] " + i.title.slice(0, 60);
      dlItems.appendChild(opt);
    });

    const dlFiles = document.getElementById("dl-files");
    dlFiles.textContent = "";
    (cat.files || []).forEach((f) => {
      const opt = document.createElement("option");
      opt.value = f;
      dlFiles.appendChild(opt);
    });

    const dlAuthors = document.getElementById("dl-authors");
    const chips = document.getElementById("author-chips");
    dlAuthors.textContent = "";
    chips.textContent = "";
    catalogContributors = cat.contributors || [];
    catalogContributors.forEach((c, idx) => {
      const opt = document.createElement("option");
      opt.value = c.login;
      opt.label = c.authored_prs + " PRs, " + c.reviewed_prs + " reviews" + (c.role ? " [" + c.role + "]" : "");
      dlAuthors.appendChild(opt);
      if (idx < 10) {
        const ch = document.createElement("span");
        ch.className = "chip-btn";
        ch.textContent = "@" + c.login + " (" + c.authored_prs + ")";
        ch.addEventListener("click", () => inspectContributor(c.login));
        chips.appendChild(ch);
      }
    });
  } catch (_) {}
}

async function loadOverview() {
  try {
    const resp = await fetch(apiUrl("/api/overview"));
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();

    const sel = document.getElementById("repo-select");
    if (sel.options.length === 0 && data.available_dbs && data.available_dbs.length) {
      data.available_dbs.forEach((dbInfo) => {
        const opt = document.createElement("option");
        opt.value = dbInfo.id;
        opt.textContent = dbInfo.label;
        if (dbInfo.id === data.db_id) opt.selected = true;
        sel.appendChild(opt);
      });
      activeDb = data.db_id;
    }

    activeRepoLabel = data.repo || "Repository";
    const cr = document.getElementById("ctx-repo");
    if (cr) cr.textContent = "Repo: " + activeRepoLabel;
    document.getElementById("stats-pill").textContent =
      data.stats.total_nodes + " nodes · " + data.stats.total_edges + " edges";
    setVerdict("OVERVIEW", data.elapsed_ms);
    loadSubgraph(
      data.subgraph,
      activeRepoLabel + " — Overview",
      "Click any card to lock & trace its full path. Drag canvas to pan."
    );

    const presetsEl = document.getElementById("presets");
    presetsEl.textContent = "";
    (data.presets || []).forEach((p) => {
      const btn = document.createElement("button");
      btn.className = "preset-btn";
      btn.textContent = p.label;
      btn.addEventListener("click", () => {
        if (p.author) inspectContributor(p.author);
        else if (p.conflict_pr) openConflictFocus(p.conflict_pr);
        else {
          document.getElementById("file-input").value = p.file || "";
          document.getElementById("issue-input").value = p.issue ? "#" + p.issue : "";
          document.getElementById("query-input").value = p.query || "";
          runPreflightUI(p);
        }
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
    const resp = await fetch(apiUrl("/api/triage"));
    const data = await resp.json();
    const box = document.getElementById("triage-box");
    box.textContent = "";
    if (!data.candidates || !data.candidates.length) {
      box.textContent = "No open issues in this .rl snapshot.";
      return;
    }
    data.candidates.forEach((c) => {
      const d = document.createElement("div");
      d.className = "item clickable";
      const cls = (c.status.startsWith("SAFE") || c.status.startsWith("CANDIDATE")) ? "ok" : (c.status.startsWith("AVOID") ? "danger" : "warn");
      d.appendChild(makeTag(c.score + "/100", cls));
      d.appendChild(makeLink("#" + c.number + " " + c.title, c.url));
      const meta = document.createElement("div");
      meta.className = "muted";
      meta.textContent = c.status + " · " + (c.reasons || []).join(" ");
      d.appendChild(meta);
      d.addEventListener("click", () => {
        document.getElementById("file-input").value = "";
        document.getElementById("issue-input").value = "#" + c.number;
        runPreflightUI({ issue: c.number });
      });
      box.appendChild(d);
    });
  } catch (err) {
    document.getElementById("triage-box").textContent = "Triage failed: " + err;
  }
}

function closeDrawer() {
  document.getElementById("node-drawer").classList.remove("open");
}
document.getElementById("drawer-close").addEventListener("click", unlockSelection);

function shortestPathToFocus(target, nodeList, edgeList) {
  if (!target || target.focus) return [];
  const anchors = new Set(nodeList.filter((n) => n.focus).map((n) => n.id));
  if (!anchors.size) return [];
  const parent = new Map([[target.id, null]]);
  const q = [target];
  let hit = null;
  while (q.length) {
    const cur = q.shift();
    if (anchors.has(cur.id)) { hit = cur; break; }
    for (const e of edgeList) {
      const nxt = e.src === cur ? e.dst : (e.dst === cur ? e.src : null);
      if (nxt && !parent.has(nxt.id)) {
        parent.set(nxt.id, cur);
        q.push(nxt);
      }
    }
  }
  if (!hit) return [];
  const chain = [];
  let cur = hit;
  while (cur) { chain.push(cur); cur = parent.get(cur.id); }
  return chain;
}

function showDrawer(n) {
  const drawer = document.getElementById("node-drawer");
  document.getElementById("drawer-title").textContent = n.label + " — " + n.title;
  const body = document.getElementById("drawer-body");
  body.textContent = "";

  const pathNodes = shortestPathToFocus(n, nodes, edges);
  if (pathNodes.length > 1) {
    const lp = document.createElement("div");
    lp.className = "muted";
    lp.style.marginBottom = "6px";
    lp.textContent = "Path: " + pathNodes.map((p) => String(p.title).split(":")[0]).join(" → ");
    body.appendChild(lp);
  }

  const actions = document.createElement("div");
  actions.className = "action-row";
  actions.style.marginTop = "0";
  actions.style.marginBottom = "8px";
  if (n.label === "File") {
    const b = document.createElement("button");
    b.className = "sm primary"; b.textContent = "Run Preflight on File";
    b.addEventListener("click", () => { document.getElementById("file-input").value = n.title; runPreflightUI({ file: n.title }); });
    actions.appendChild(b);
  } else if (n.label === "Person") {
    const login = n.title.replace(/^@/, "");
    const b = document.createElement("button");
    b.className = "sm primary"; b.textContent = "Open @" + login + "'s PRs";
    b.addEventListener("click", () => inspectContributor(login));
    actions.appendChild(b);
  } else if (n.label === "PullRequest" || n.label === "Issue") {
    const m = n.title.match(/#(\d+)/);
    if (m) {
      const b = document.createElement("button");
      b.className = "sm primary"; b.textContent = "Preflight #" + m[1];
      b.addEventListener("click", () => runPreflightUI({ issue: m[1] }));
      actions.appendChild(b);
      if (n.label === "PullRequest") {
        const cf = document.createElement("button");
        cf.className = "sm"; cf.textContent = "Focus Conflicts";
        cf.addEventListener("click", () => openConflictFocus(Number(m[1])));
        actions.appendChild(cf);
      }
    }
  }
  if (n.url) {
    const a = makeLink("Open on GitHub ↗", n.url);
    a.style.fontSize = "11.5px";
    actions.appendChild(a);
  }
  body.appendChild(actions);

  const rels = edges.filter((e) => e.src === n || e.dst === n);
  const meta = document.createElement("div");
  meta.className = "muted";
  const extras = [];
  if (n.state) extras.push("state: " + n.state);
  if (n.risk) extras.push("risk: " + n.risk);
  if (n.governance_role) extras.push("role: " + n.governance_role);
  extras.push(rels.length + " connected edge(s)");
  meta.textContent = extras.join(" · ");
  body.appendChild(meta);

  rels.slice(0, 10).forEach((e) => {
    const other = e.src === n ? e.dst : e.src;
    const arrow = e.src === n ? " —[" + e.type + "]→ " : " ←[" + e.type + "]— ";
    const row = document.createElement("div");
    row.className = "item clickable";
    row.style.padding = "4px 4px";
    row.appendChild(makeTag(other.label, "muted"));
    row.appendChild(document.createTextNode(arrow + other.title));
    row.addEventListener("click", () => lockNode(other, { fit: false }));
    body.appendChild(row);
  });

  drawer.classList.add("open");
}

function triggerPreflightFromInputs() {
  runPreflightUI({
    file: document.getElementById("file-input").value.trim(),
    issue: document.getElementById("issue-input").value.trim(),
    query: document.getElementById("query-input").value.trim(),
  });
}

document.getElementById("run-btn").addEventListener("click", triggerPreflightFromInputs);
["file-input", "issue-input", "query-input"].forEach((id) => {
  document.getElementById(id).addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); triggerPreflightFromInputs(); }
  });
});
let lastSecurityData = null;

async function loadSecurity(ruleId, showOnGraph) {
  try {
    const resp = await fetch(apiUrl("/api/security", { rule: ruleId || "" }));
    const data = await resp.json();
    lastSecurityData = data;

    const sum = document.getElementById("sec-summary");
    sum.textContent = "";
    if (!data.total_findings) {
      sum.textContent = "No security findings overlaid in this .rl yet. Run `contribeross overlay-asg <db.rl> <report.json>` to import ai-sec-gate or SARIF findings.";
      document.getElementById("sec-rules").textContent = "";
      document.getElementById("sec-findings").textContent = "-";
      return;
    }
    sum.appendChild(makeTag(data.actionable_count + " ACTIONABLE", "ok"));
    sum.appendChild(makeTag(data.skipped_open_pr_count + " SKIP: OPEN PR", "danger"));
    sum.appendChild(makeTag(data.skipped_dead_code_count + " SKIP: DEAD CODE", "warn"));
    const ms = document.createElement("span");
    ms.className = "muted";
    ms.textContent = " (" + data.elapsed_ms + " ms)";
    sum.appendChild(ms);

    const rBox = document.getElementById("sec-rules");
    rBox.textContent = "";
    (data.rules || []).forEach((r) => {
      const ch = document.createElement("span");
      ch.className = "chip-btn";
      ch.textContent = r.rule_id + " (" + r.count + ")";
      ch.addEventListener("click", () => loadSecurity(r.rule_id, true));
      rBox.appendChild(ch);
    });

    const fBox = document.getElementById("sec-findings");
    fBox.textContent = "";
    (data.findings || []).forEach((f) => {
      const d = document.createElement("div");
      d.className = "item clickable";
      const stCls = f.status === "ACTIONABLE" ? "ok" : (f.status.includes("OPEN PR") ? "danger" : "warn");
      d.appendChild(makeTag(f.status, stCls));
      d.appendChild(makeTag(f.severity, f.severity === "CRITICAL" || f.severity === "HIGH" ? "danger" : "muted"));
      const title = document.createElement("strong");
      title.textContent = f.rule_id + " — " + f.path + ":" + f.line;
      d.appendChild(title);
      const why = document.createElement("div");
      why.className = "rec-text";
      why.textContent = f.reason;
      d.appendChild(why);
      const msg = document.createElement("div");
      msg.className = "muted";
      msg.textContent = f.message;
      d.appendChild(msg);
      d.addEventListener("click", () => {
        document.getElementById("file-input").value = f.path;
        document.getElementById("issue-input").value = "";
        runPreflightUI({ file: f.path });
      });
      fBox.appendChild(d);
    });

    if (showOnGraph && data.subgraph && data.subgraph.nodes.length) {
      setVerdict("SECURITY OVERLAY" + (ruleId ? ": " + ruleId : ""), data.elapsed_ms);
      loadSubgraph(
        data.subgraph,
        "Security Overlay" + (ruleId ? " — Rule " + ruleId : ""),
        data.actionable_count + " actionable · " + data.skipped_open_pr_count + " already in open PR · " + data.skipped_dead_code_count + " dead code"
      );
    }
  } catch (err) {
    document.getElementById("sec-summary").textContent = "Security overlay error: " + err;
  }
}

document.getElementById("sec-graph-btn").addEventListener("click", () => {
  if (lastSecurityData && lastSecurityData.subgraph && lastSecurityData.subgraph.nodes.length) {
    setVerdict("SECURITY OVERLAY", lastSecurityData.elapsed_ms);
    loadSubgraph(lastSecurityData.subgraph, "Security Findings Overlaid on Repo Graph", "Left: ai-sec-gate finding → Middle: File → Right: Open PR / Calling Workflow / Importer");
  }
});
document.getElementById("sec-clear-rule").addEventListener("click", () => loadSecurity("", true));
document.getElementById("sec-handoff-btn").addEventListener("click", async () => {
  const btn = document.getElementById("sec-handoff-btn");
  const rule = (lastSecurityData && lastSecurityData.filter_rule) || "";
  const resp = await fetch(apiUrl("/api/handoff", { mode: "security", rule }));
  const data = await resp.json();
  try {
    await navigator.clipboard.writeText(data.markdown || "");
    btn.textContent = "Copied Brief!";
    setTimeout(() => { btn.textContent = "Copy Agent Brief"; }, 1500);
  } catch (_) {
    window.prompt("Copy Agent Brief:", data.markdown || "");
  }
});

function resetPanelsToCleanState() {
  closeDrawer();
  document.getElementById("file-input").value = "";
  document.getElementById("issue-input").value = "";
  document.getElementById("query-input").value = "";
  document.getElementById("author-input").value = "";
  document.getElementById("verdict-reasons").textContent = "Enter an Issue/PR # or File above (press Enter), or pick a Quick View.";
  document.getElementById("collisions-box").textContent = "-";
  document.getElementById("reviewers-box").textContent = "-";
  document.getElementById("blast-box").textContent = "-";
  document.getElementById("lineage-box").textContent = "-";
  document.getElementById("author-header").textContent = "Pick a handle to see authored PRs, actionable conflict playbooks, reviewers & adjacent open issues.";
  document.getElementById("author-prs").textContent = "-";
  document.getElementById("author-adj").textContent = "-";
  document.getElementById("author-other").textContent = "-";
  switchTab("preflight");
}

document.getElementById("clear-btn").addEventListener("click", () => {
  resetPanelsToCleanState();
  loadOverview();
});
document.getElementById("author-btn").addEventListener("click", () => inspectContributor(document.getElementById("author-input").value));
document.getElementById("author-input").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") { ev.preventDefault(); inspectContributor(ev.target.value); }
});
document.getElementById("repo-select").addEventListener("change", (ev) => {
  activeDb = ev.target.value;
  resetPanelsToCleanState();
  loadAllForActiveDb();
});

document.getElementById("mode-layered").addEventListener("click", () => {
  layoutMode = "layered";
  document.getElementById("mode-layered").classList.add("active-mode");
  document.getElementById("mode-force").classList.remove("active-mode");
  applyLayeredLayout();
});
document.getElementById("mode-force").addEventListener("click", () => {
  layoutMode = "force";
  document.getElementById("mode-force").classList.add("active-mode");
  document.getElementById("mode-layered").classList.remove("active-mode");
  startForceLayout();
});
document.getElementById("btn-fit").addEventListener("click", fitToView);
document.getElementById("btn-zoom-in").addEventListener("click", () => { scale = Math.min(2.5, scale * 1.18); needsRedraw = true; });
document.getElementById("btn-zoom-out").addEventListener("click", () => { scale = Math.max(0.25, scale / 1.18); needsRedraw = true; });

document.getElementById("cypher-btn").addEventListener("click", async () => {
  const cypher = document.getElementById("cypher-input").value;
  const resp = await fetch(apiUrl("/api/cypher"), {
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

function toWorld(cx, cy) { return { x: (cx - panX) / scale, y: (cy - panY) / scale }; }
function pickNode(wx, wy) {
  const lockedLit = selected ? computeFocusLineage(selected, nodes, edges).litIds : null;
  for (let i = nodes.length - 1; i >= 0; i--) {
    const n = nodes[i];
    if (lockedLit && !lockedLit.has(n.id)) continue;
    if (wx >= n.x - CARD_W / 2 && wx <= n.x + CARD_W / 2 && wy >= n.y - CARD_H / 2 && wy <= n.y + CARD_H / 2) {
      return n;
    }
  }
  return null;
}

canvas.addEventListener("mousedown", (ev) => {
  const rect = canvas.getBoundingClientRect();
  const w = toWorld(ev.clientX - rect.left, ev.clientY - rect.top);
  const hit = pickNode(w.x, w.y);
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
canvas.addEventListener("mousemove", (ev) => {
  if (dragCandidate || dragging || panning) return;
  const rect = canvas.getBoundingClientRect();
  const w = toWorld(ev.clientX - rect.left, ev.clientY - rect.top);
  const hit = pickNode(w.x, w.y);
  canvas.style.cursor = hit ? "pointer" : "grab";
  if (!selected && hit !== hovered) {
    hovered = hit;
    needsRedraw = true;
  }
});
window.addEventListener("mousemove", (ev) => {
  if (dragCandidate) {
    if (!dragMoved && Math.hypot(ev.clientX - dragStartX, ev.clientY - dragStartY) > 5) {
      dragMoved = true;
      dragging = dragCandidate;
    }
    if (dragging) {
      const rect = canvas.getBoundingClientRect();
      const w = toWorld(ev.clientX - rect.left, ev.clientY - rect.top);
      dragging.x = w.x + dragOffX; dragging.y = w.y + dragOffY;
      dragging.vx = 0; dragging.vy = 0;
      needsRedraw = true;
    }
  } else if (panning) {
    const dx = ev.clientX - lastX, dy = ev.clientY - lastY;
    if (Math.hypot(dx, dy) > 2) panMoved = true;
    panX += dx; panY += dy;
    lastX = ev.clientX; lastY = ev.clientY;
    needsRedraw = true;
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
  const rect = canvas.getBoundingClientRect();
  const w = toWorld(ev.clientX - rect.left, ev.clientY - rect.top);
  if (!pickNode(w.x, w.y) && selected) {
    unlockSelection();
  }
});
window.addEventListener("keydown", (ev) => {
  if (document.activeElement && (document.activeElement.tagName === "INPUT" || document.activeElement.tagName === "TEXTAREA")) return;
  if (ev.key === "+" || ev.key === "=") { scale = Math.min(2.5, scale * 1.18); needsRedraw = true; }
  else if (ev.key === "-") { scale = Math.max(0.25, scale * 0.85); needsRedraw = true; }
  else if (ev.key === "0") { fitToView(); }
  else if (ev.key === "Escape" && selected) { unlockSelection(); }
});
canvas.addEventListener("wheel", (ev) => {
  ev.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
  const factor = ev.deltaY < 0 ? 1.1 : 0.9;
  const nextScale = Math.max(0.25, Math.min(2.5, scale * factor));
  panX = mx - (mx - panX) * (nextScale / scale);
  panY = my - (my - panY) * (nextScale / scale);
  scale = nextScale;
  needsRedraw = true;
}, { passive: false });

function roundRectPath(x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + w - r, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r);
  ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

function stepForce() {
  if (layoutMode !== "force" || isolateMode || forceAlpha < 0.015) return;
  for (let i = 0; i < nodes.length; i++) {
    for (let j = i + 1; j < nodes.length; j++) {
      const a = nodes[i], b = nodes[j];
      const dx = b.x - a.x, dy = b.y - a.y;
      const dist = Math.hypot(dx, dy) || 1;
      const minD = 220;
      const rep = (dist < minD ? 36000 : 12000) / (dist * dist);
      const fx = (dx / dist) * rep * forceAlpha, fy = (dy / dist) * rep * forceAlpha;
      a.vx -= fx; a.vy -= fy; b.vx += fx; b.vy += fy;
    }
  }
  for (const e of edges) {
    const dx = e.dst.x - e.src.x, dy = e.dst.y - e.src.y;
    const dist = Math.hypot(dx, dy) || 1;
    const force = (dist - 240) * 0.025 * forceAlpha;
    const fx = (dx / dist) * force, fy = (dy / dist) * force;
    e.src.vx += fx; e.src.vy += fy; e.dst.vx -= fx; e.dst.vy -= fy;
  }
  for (const n of nodes) {
    if (n === dragging) continue;
    n.vx += (0 - n.x) * 0.006 * forceAlpha;
    n.vy += (0 - n.y) * 0.006 * forceAlpha;
    n.vx *= 0.78; n.vy *= 0.78;
    n.x += n.vx; n.y += n.vy;
  }
  forceAlpha *= 0.965;
  needsRedraw = true;
  if (forceAlpha < 0.015) fitToView();
}

function computeFocusLineage(spotlight, nodeList, edgeList) {
  const litIds = new Set();
  const litEdges = new Set();
  if (!spotlight) return { litIds, litEdges };
  litIds.add(spotlight.id);

  // Always include immediate 1-hop neighbors
  edgeList.forEach((e) => {
    if (e.src === spotlight) { litIds.add(e.dst.id); litEdges.add(e); }
    else if (e.dst === spotlight) { litIds.add(e.src.id); litEdges.add(e); }
  });

  // Also trace ALL shortest paths back to every focus anchor node (zero cycle explosion)
  const anchors = nodeList.filter((n) => n.focus && n.id !== spotlight.id);
  if (!anchors.length) return { litIds, litEdges };

  const dist = new Map([[spotlight.id, 0]]);
  const queue = [spotlight];
  while (queue.length) {
    const cur = queue.shift();
    const d = dist.get(cur.id);
    edgeList.forEach((e) => {
      const nxt = e.src === cur ? e.dst : (e.dst === cur ? e.src : null);
      if (nxt && !dist.has(nxt.id)) {
        dist.set(nxt.id, d + 1);
        queue.push(nxt);
      }
    });
  }

  const backVisited = new Set();
  const backQueue = [];
  anchors.forEach((a) => {
    if (dist.has(a.id)) {
      litIds.add(a.id);
      backVisited.add(a.id);
      backQueue.push(a);
    }
  });
  while (backQueue.length) {
    const cur = backQueue.shift();
    const d = dist.get(cur.id);
    if (!d) continue;
    edgeList.forEach((e) => {
      const prev = e.src === cur ? e.dst : (e.dst === cur ? e.src : null);
      if (prev && dist.get(prev.id) === d - 1) {
        litEdges.add(e);
        litIds.add(prev.id);
        if (!backVisited.has(prev.id)) {
          backVisited.add(prev.id);
          backQueue.push(prev);
        }
      }
    });
  }

  return { litIds, litEdges };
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
  const isConflictEdge = e.src.collision || e.dst.collision || e.type.startsWith("+");
  ctx.strokeStyle = isConflictEdge ? "#ef4444" : (e.type === "TESTS" ? "#10b981" : "#4b6187");
  ctx.lineWidth = (isLit && hasSpot) ? 2.2 : 1.35;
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
  const accent = n.collision ? "#ef4444" : (n.category === "test" ? "#10b981" : (COLORS[n.label] || "#38bdf8"));

  roundRectPath(x, y, CARD_W, CARD_H, 8);
  ctx.fillStyle = (n === selected || (!selected && n === hovered)) ? "#1b263b" : "#131b2a";
  ctx.fill();
  ctx.lineWidth = (n.focus || n === selected || (!selected && n === hovered)) ? 2.1 : 1.0;
  ctx.strokeStyle = (n === selected || (!selected && n === hovered)) ? "#ffffff" : (n.focus ? accent : "#2a3954");
  ctx.stroke();

  roundRectPath(x, y, 5, CARD_H, 3);
  ctx.fillStyle = accent;
  ctx.fill();

  ctx.font = "700 9.5px -apple-system, sans-serif";
  ctx.fillStyle = accent;
  const badgeParts = [n.label.toUpperCase()];
  if (n.state) badgeParts.push(String(n.state).toUpperCase());
  if (n.risk) badgeParts.push(n.risk + " RISK");
  if (n.governance_role) badgeParts.push(String(n.governance_role).toUpperCase());
  ctx.fillText(badgeParts.join(" · ").slice(0, 28), x + 13, y + 16);

  ctx.font = "600 11.5px -apple-system, sans-serif";
  ctx.fillStyle = "#eef2f8";
  const cleanTitle = String(n.title || "");
  const shown = cleanTitle.length > 26 ? cleanTitle.slice(0, 24) + "…" : cleanTitle;
  ctx.fillText(shown, x + 13, y + 34);
}

function draw() {
  if (layoutMode === "force" && !isolateMode && forceAlpha >= 0.015) stepForce();
  if (!needsRedraw) { requestAnimationFrame(draw); return; }
  needsRedraw = false;

  // Hovering NEVER dims the graph or switches paths — only explicit click/selection locks a path!
  const spotlight = selected;
  const { litIds, litEdges } = computeFocusLineage(spotlight, nodes, edges);
  const isolated = !!(isolateMode && selected);

  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.save();
  ctx.translate(panX, panY);
  ctx.scale(scale, scale);

  const visibleNodes = isolated ? nodes.filter((n) => litIds.has(n.id)) : nodes;
  if ((layoutMode === "layered" || isolated) && visibleNodes.length && colMeta.length) {
    let topY = Infinity;
    visibleNodes.forEach((n) => { topY = Math.min(topY, n.y - CARD_H / 2); });
    ctx.globalAlpha = 1.0;
    ctx.font = "700 10.5px -apple-system, sans-serif";
    ctx.fillStyle = "rgba(139,156,182,0.85)";
    ctx.textAlign = "center";
    colMeta.forEach((m) => {
      if (m.label) ctx.fillText(m.label, m.cx, topY - 16);
    });
    ctx.textAlign = "left";
  }

  // Pass 1: Dimmed background edges & nodes (hidden when isolated!)
  if (spotlight && !isolated) {
    ctx.globalAlpha = 0.07;
    for (const e of edges) { if (!litEdges.has(e)) drawEdgeCurve(e, false, true); }
    ctx.globalAlpha = 0.09;
    for (const n of nodes) { if (!litIds.has(n.id)) drawNodeCard(n); }
  }

  // Pass 2: Lit edges
  ctx.globalAlpha = 0.94;
  for (const e of edges) {
    const isLit = !spotlight || litEdges.has(e);
    if (isLit) drawEdgeCurve(e, true, !!spotlight);
  }

  // Pass 3: Lit cards
  ctx.globalAlpha = 1.0;
  for (const n of nodes) {
    const isLit = !spotlight || litIds.has(n.id);
    if (isLit) drawNodeCard(n);
  }

  // Pass 4: Edge label pills rendered ON TOP of everything
  ctx.globalAlpha = 1.0;
  for (const e of edges) {
    const isLit = !spotlight || litEdges.has(e);
    if (!isLit) continue;
    if (!spotlight && edges.length > 22) continue;
    const sx = e.src.x + (e.dst.x >= e.src.x ? CARD_W / 2 : -CARD_W / 2);
    const sy = e.src.y;
    const tx = e.dst.x + (e.dst.x >= e.src.x ? -CARD_W / 2 : CARD_W / 2);
    const ty = e.dst.y;
    const lx = (sx + tx) / 2, ly = (sy + ty) / 2;
    const isConflictEdge = e.src.collision || e.dst.collision || e.type.startsWith("+");
    ctx.font = "700 9.5px -apple-system, sans-serif";
    const tw = ctx.measureText(e.type).width + 10;
    roundRectPath(lx - tw / 2, ly - 8.5, tw, 17, 4);
    ctx.fillStyle = "#0f1521";
    ctx.fill();
    ctx.strokeStyle = isConflictEdge ? "#ef4444" : "rgba(88,166,255,0.55)";
    ctx.lineWidth = 1.0;
    ctx.stroke();
    ctx.fillStyle = isConflictEdge ? "#ff9b95" : "#dce6f5";
    ctx.textAlign = "center";
    ctx.fillText(e.type, lx, ly + 3.2);
    ctx.textAlign = "left";
  }

  ctx.globalAlpha = 1.0;
  ctx.restore();
  requestAnimationFrame(draw);
}

function loadAllForActiveDb() {
  lastInspectedAuthor = "";
  catalogContributors = [];
  loadOverview();
  loadCatalog();
  loadHotspots();
  loadSecurity("", false);
  loadTriage();
}

draw();
loadAllForActiveDb();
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
        presets.append({"label": f"Blast + Gov: {Path(blast[0]['fp']).name}", "file": blast[0]["fp"]})

    # 4. Highlight an open PR that has live file conflicts (1-click Conflict Focus!)
    conf_pr = graph.execute(
        """
        MATCH (p:PullRequest {state: 'open'})-[:TOUCHES]->(f:File)<-[:TOUCHES]-(other:PullRequest {state: 'open'})
        WHERE p.key <> other.key AND NOT coalesce(p.draft, false)
        RETURN p.number AS num LIMIT 1
        """
    )
    if conf_pr:
        presets.append({"label": f"Conflicts on PR #{conf_pr[0]['num']}", "conflict_pr": int(conf_pr[0]["num"])})

    # 5. Top PR author (prefer contributor with open PRs)
    top_author = graph.execute(
        """
        MATCH (u:Person)-[:AUTHORED]->(p:PullRequest)
        WITH u.login AS login,
             sum(CASE WHEN p.state = 'open' AND NOT coalesce(p.draft, false) THEN 1 ELSE 0 END) AS ready_open,
             count(DISTINCT p) AS total
        ORDER BY ready_open DESC, total DESC, login ASC
        RETURN login LIMIT 1
        """
    )
    if top_author:
        presets.append({"label": f"PRs by @{top_author[0]['login']}", "author": str(top_author[0]["login"])})

    return presets


def _json_resp(payload: Any, status: int = HTTPStatus.OK) -> tuple[int, str, bytes]:
    return int(status), "application/json; charset=utf-8", json.dumps(payload, default=str).encode("utf-8")


def dispatch_ui_request(
    graph: ContriberossGraph,
    method: str,
    raw_path: str,
    body: bytes = b"",
    *,
    fallback_repo: str = "",
    db_id: str = "",
    available_dbs: list[dict[str, str]] | None = None,
) -> tuple[int, str, bytes]:
    """Pure request router for the live Relate Web UI (testable in-process without sockets)."""
    parsed = urlparse(raw_path)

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
                    "db_id": db_id or fallback_repo,
                    "available_dbs": available_dbs or [{"id": db_id or fallback_repo, "label": repo or fallback_repo}],
                    "stats": stats,
                    "subgraph": sub.model_dump(),
                    "presets": presets,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            )

        if parsed.path == "/api/catalog":
            return _json_resp(list_catalog(graph))

        if parsed.path == "/api/preflight":
            qs = parse_qs(parsed.query)
            raw_files = [f.strip() for f in qs.get("file", []) if f.strip()][:25]
            raw_issue = qs.get("issue", [""])[0].strip()
            issue_num = parse_item_number(raw_issue)
            if raw_issue and issue_num is None:
                return _json_resp(
                    {"error": f"Invalid issue/PR number: {raw_issue!r}"},
                    status=HTTPStatus.BAD_REQUEST,
                )
            query_text = qs.get("query", [""])[0].strip()[:500]
            report = run_preflight(
                graph,
                issue_number=issue_num,
                target_files=raw_files,
                query_text=query_text,
            )
            return _json_resp(report.model_dump())

        if parsed.path == "/api/conflict-focus":
            qs = parse_qs(parsed.query)
            pr_num = parse_item_number(qs.get("pr", [""])[0])
            if pr_num is None:
                return _json_resp({"error": "Missing or invalid PR number"}, status=HTTPStatus.BAD_REQUEST)
            return _json_resp(conflict_focus(graph, pr_num))

        if parsed.path == "/api/contributor":
            qs = parse_qs(parsed.query)
            login = qs.get("login", [""])[0].strip()[:100]
            report = contributor_profile(graph, login)
            return _json_resp(report.model_dump())

        if parsed.path == "/api/hotspots":
            report = repo_hotspots(graph)
            return _json_resp(report.model_dump())

        if parsed.path == "/api/security":
            qs = parse_qs(parsed.query)
            rule = qs.get("rule", [""])[0].strip()[:64]
            sev = qs.get("severity", [""])[0].strip()[:24]
            report = triage_security_findings(graph, rule_id=rule, severity=sev)
            return _json_resp(report.model_dump())

        if parsed.path == "/api/handoff":
            qs = parse_qs(parsed.query)
            mode = qs.get("mode", ["preflight"])[0].strip().lower()
            if mode == "pr":
                pr_num = parse_item_number(qs.get("pr", [""])[0])
                if pr_num is None:
                    return _json_resp({"error": "Missing or invalid PR number"}, status=HTTPStatus.BAD_REQUEST)
                md = build_pr_handoff(graph, pr_num)
            elif mode == "contributor":
                login = qs.get("login", [""])[0].strip()[:100]
                md = build_contributor_handoff(graph, login, open_only=True)
            elif mode == "security":
                rule = qs.get("rule", [""])[0].strip()[:64]
                sev = qs.get("severity", [""])[0].strip()[:24]
                md = build_security_handoff(graph, rule_id=rule, severity=sev)
            else:
                raw_files = [f.strip() for f in qs.get("file", []) if f.strip()][:25]
                raw_issue = qs.get("issue", [""])[0].strip()
                issue_num = parse_item_number(raw_issue)
                if raw_issue and issue_num is None:
                    return _json_resp(
                        {"error": f"Invalid issue/PR number: {raw_issue!r}"},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                query_text = qs.get("query", [""])[0].strip()[:500]
                md = build_preflight_handoff(
                    graph, issue_number=issue_num, target_files=raw_files, query_text=query_text
                )
            return _json_resp({"mode": mode, "markdown": md})

        if parsed.path == "/api/triage":
            report = triage_open_issues(graph)
            return _json_resp(report.model_dump())

        return _json_resp({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    if method == "POST" and parsed.path == "/api/cypher":
        raw_text = body[:16_384].decode("utf-8", errors="ignore")
        try:
            data = json.loads(raw_text)
            if not isinstance(data, dict):
                raise ValueError("Request body must be a JSON object.")
            cypher = str(data.get("cypher") or "").strip()
            if not cypher:
                raise ValueError("Empty Cypher query.")
            t0 = time.perf_counter()
            rows = graph.execute_read_only(cypher, max_rows=200)
            return _json_resp(
                {
                    "rows": rows,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            )
        except Exception as exc:
            return _json_resp({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    return _json_resp({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)


def _expand_db_paths(db_paths: str | Path | list[str | Path]) -> list[Path]:
    raw_list = [db_paths] if isinstance(db_paths, (str, Path)) else list(db_paths)
    resolved: list[Path] = []
    for item in raw_list:
        p = Path(item).expanduser().resolve()
        if p.is_dir() and p.suffix.lower() != ".rl":
            resolved.extend(sorted(p.glob("*.rl")))
        elif p.exists():
            resolved.append(p)
        else:
            raise FileNotFoundError(f"Relate database not found: {p}")
    if not resolved:
        raise FileNotFoundError("No Relate .rl database files found.")
    return resolved


class RelateUIHTTPServer(HTTPServer):
    """Single-threaded HTTPServer that opens Relate lazily on the serving thread."""

    def __init__(
        self,
        server_address: tuple[str, int],
        db_paths: list[Path],
        handler_cls: type[BaseHTTPRequestHandler],
    ) -> None:
        self.db_map: dict[str, Path] = {}
        self._available_meta: list[dict[str, str]] = []
        for p in db_paths:
            key = p.stem
            if key in self.db_map:
                idx = 2
                while f"{key}-{idx}" in self.db_map:
                    idx += 1
                key = f"{key}-{idx}"
            self.db_map[key] = p
            self._available_meta.append({"id": key, "label": key})
        self.default_db_id: str = next(iter(self.db_map.keys()))
        self._graphs: dict[str, ContriberossGraph] = {}
        super().__init__(server_address, handler_cls)

    def get_graph(self, db_id: str | None = None) -> tuple[str, ContriberossGraph]:
        if db_id:
            if db_id not in self.db_map:
                raise KeyError(f"Unknown database id: {db_id!r}")
            chosen = db_id
        else:
            chosen = self.default_db_id
        if chosen not in self._graphs:
            g = ContriberossGraph(self.db_map[chosen], read_only=True)
            self._graphs[chosen] = g
            rows = g.execute("MATCH (r:Repo) RETURN r.full_name AS name LIMIT 1")
            if rows:
                for entry in self._available_meta:
                    if entry["id"] == chosen:
                        entry["label"] = str(rows[0]["name"])
        return chosen, self._graphs[chosen]

    def close_graph(self) -> None:
        for g in self._graphs.values():
            g.close()
        self._graphs.clear()

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            self.close_graph()


def create_ui_server(
    db_path: str | Path | list[str | Path],
    port: int = 8765,
    *,
    auto_port: bool = True,
) -> RelateUIHTTPServer:
    """Create a loopback-only single-threaded HTTP server backed by read-only Relate .rl graph(s)."""
    paths = _expand_db_paths(db_path)

    class Handler(BaseHTTPRequestHandler):
        server: RelateUIHTTPServer  # type: ignore[assignment]

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _allowed_hosts(self) -> set[str]:
            p = self.server.server_port
            return {f"127.0.0.1:{p}", f"localhost:{p}", f"[::1]:{p}", "127.0.0.1", "localhost", "[::1]"}

        def _check_origin_and_host(self, *, require_json: bool = False) -> tuple[int, str, bytes] | None:
            host = (self.headers.get("Host") or "").strip().lower()
            if host and host not in self._allowed_hosts():
                return _json_resp({"error": "Forbidden Host header."}, status=HTTPStatus.FORBIDDEN)
            sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch == "cross-site":
                return _json_resp({"error": "Cross-site requests are blocked."}, status=HTTPStatus.FORBIDDEN)
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin:
                p = self.server.server_port
                allowed_origins = {f"http://127.0.0.1:{p}", f"http://localhost:{p}", f"http://[::1]:{p}"}
                if origin not in allowed_origins:
                    return _json_resp({"error": "Forbidden Origin header."}, status=HTTPStatus.FORBIDDEN)
            if require_json:
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    return _json_resp(
                        {"error": "Content-Type must be application/json."},
                        status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    )
            return None

        def _write(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(payload)

        def _active_graph(self) -> tuple[str, ContriberossGraph]:
            qs = parse_qs(urlparse(self.path).query)
            req_db = qs.get("db", [""])[0].strip()
            return self.server.get_graph(req_db)

        def do_GET(self) -> None:
            blocked = self._check_origin_and_host()
            if blocked is not None:
                self._write(*blocked)
                return
            try:
                db_id, graph = self._active_graph()
            except KeyError as exc:
                self._write(*_json_resp({"error": str(exc)}, status=HTTPStatus.NOT_FOUND))
                return
            status, ctype, payload = dispatch_ui_request(
                graph,
                "GET",
                self.path,
                fallback_repo=db_id,
                db_id=db_id,
                available_dbs=self.server._available_meta,
            )
            self._write(status, ctype, payload)

        def do_POST(self) -> None:
            blocked = self._check_origin_and_host(require_json=True)
            if blocked is not None:
                self._write(*blocked)
                return
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            try:
                length = int(raw_len)
            except ValueError:
                self._write(*_json_resp({"error": "Invalid Content-Length."}, status=HTTPStatus.BAD_REQUEST))
                return
            if length < 0:
                self._write(*_json_resp({"error": "Negative Content-Length."}, status=HTTPStatus.BAD_REQUEST))
                return
            if length > 16_384:
                self._write(
                    *_json_resp({"error": "Request body too large (max 16 KiB)."}, status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                )
                return
            raw_body = self.rfile.read(length)
            try:
                db_id, graph = self._active_graph()
            except KeyError as exc:
                self._write(*_json_resp({"error": str(exc)}, status=HTTPStatus.NOT_FOUND))
                return
            status, ctype, payload = dispatch_ui_request(
                graph,
                "POST",
                self.path,
                raw_body,
                fallback_repo=db_id,
                db_id=db_id,
                available_dbs=self.server._available_meta,
            )
            self._write(status, ctype, payload)

    if port == 0 or not auto_port:
        try:
            return RelateUIHTTPServer(("127.0.0.1", port), paths, Handler)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise OSError(
                    f"Port {port} is already in use on 127.0.0.1. Stop the existing server or pass --port {port + 1}."
                ) from exc
            raise

    last_err: OSError | None = None
    for candidate in range(port, port + 20):
        try:
            return RelateUIHTTPServer(("127.0.0.1", candidate), paths, Handler)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                last_err = exc
                continue
            raise
    raise OSError(
        f"Ports {port}–{port + 19} are all in use on 127.0.0.1. Pass --port <free-port>."
    ) from last_err
