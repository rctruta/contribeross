"""Loopback-only, zero-CDN live interactive Web UI over embedded Relate by Neo4j."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from contribeross.graph import ContriberossGraph
from contribeross.preflight import (
    contributor_profile,
    list_catalog,
    repo_hotspots,
    run_preflight,
    triage_open_issues,
)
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
    --teal: #2dd4bf;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); height: 100vh; overflow: hidden;
    display: grid; grid-template-rows: auto auto 1fr; grid-template-columns: 1fr 460px;
  }
  header {
    grid-column: 1 / -1; background: var(--panel); border-bottom: 1px solid var(--border);
    padding: 9px 16px; display: flex; align-items: center; justify-content: space-between; gap: 12px;
  }
  .brand { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; }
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
    padding: 8px 16px; display: flex; flex-wrap: wrap; align-items: center; gap: 7px;
  }
  input, select, button, textarea {
    font-family: inherit; font-size: 12.5px; color: var(--text); background: var(--bg);
    border: 1px solid var(--border); border-radius: 6px; padding: 6px 9px;
  }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--accent); }
  button { cursor: pointer; font-weight: 600; background: #1d293f; }
  button:hover { background: #263654; border-color: var(--accent); }
  button.primary { background: #1f6feb; border-color: #388bfd; color: #fff; }
  button.primary:hover { background: #388bfd; }
  .preset-btn { font-size: 11.5px; padding: 4px 8px; background: var(--panel); }
  .chip-btn {
    display: inline-block; font-size: 11px; padding: 2px 7px; margin: 2px 4px 2px 0;
    border-radius: 999px; border: 1px solid var(--border); background: var(--bg);
    color: var(--accent); cursor: pointer;
  }
  .chip-btn:hover { border-color: var(--accent); background: rgba(88,166,255,0.12); }
  #stage { position: relative; width: 100%; height: 100%; overflow: hidden; }
  canvas { width: 100%; height: 100%; display: block; cursor: grab; }
  canvas:active { cursor: grabbing; }
  #stage-banner {
    position: absolute; left: 14px; top: 12px; max-width: 560px;
    background: rgba(18,24,38,0.9); border: 1px solid var(--border); border-radius: 8px;
    padding: 8px 12px; font-size: 12px; color: var(--muted); pointer-events: none;
  }
  #stage-banner strong { color: var(--text); }
  #hud {
    position: absolute; left: 14px; bottom: 12px; background: rgba(18,24,38,0.9);
    border: 1px solid var(--border); border-radius: 8px; padding: 7px 12px;
    font-size: 11.5px; display: flex; gap: 11px; flex-wrap: wrap; pointer-events: none;
  }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 4px; }
  aside {
    background: var(--panel); border-left: 1px solid var(--border);
    display: flex; flex-direction: column; overflow: hidden;
  }
  .tabs { display: flex; border-bottom: 1px solid var(--border); background: var(--card); }
  .tab {
    flex: 1; text-align: center; padding: 9px 4px; font-size: 11.5px; font-weight: 600;
    color: var(--muted); cursor: pointer; border-bottom: 2px solid transparent; white-space: nowrap;
  }
  .tab.active { color: var(--text); border-bottom-color: var(--accent); background: var(--panel); }
  .pane { flex: 1; overflow-y: auto; padding: 13px; display: none; flex-direction: column; gap: 11px; }
  .pane.active { display: flex; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 11px; }
  .card h3 { margin: 0 0 7px 0; font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }
  .item { padding: 7px 4px; border-top: 1px solid rgba(38,50,72,0.7); font-size: 12.5px; line-height: 1.45; }
  .item:first-of-type { border-top: none; padding-top: 0; }
  .tag {
    display: inline-block; font-size: 10.5px; font-weight: 700; padding: 1px 6px;
    border-radius: 4px; margin-right: 5px; background: #1e293b; color: var(--accent);
  }
  .tag.danger { background: rgba(248,81,73,0.18); color: var(--danger); }
  .tag.warn { background: rgba(210,153,34,0.18); color: var(--warn); }
  .tag.ok { background: rgba(63,185,80,0.18); color: var(--ok); }
  .tag.purple { background: rgba(163,113,247,0.18); color: var(--purple); }
  .muted { color: var(--muted); font-size: 12px; }
  .sublist { margin: 4px 0 0 0; padding-left: 14px; font-size: 11.5px; color: var(--muted); }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }
  .clickable { cursor: pointer; border-radius: 5px; }
  .clickable:hover { background: rgba(88,166,255,0.09); }
  pre {
    margin: 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
    white-space: pre-wrap; word-break: break-word; background: var(--bg);
    border: 1px solid var(--border); border-radius: 6px; padding: 8px; max-height: 320px; overflow: auto;
  }
</style>
</head>
<body>
<header>
  <div class="brand">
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
  <input id="issue-input" list="dl-items" type="text" placeholder="Issue or PR # (e.g. #28008, 175)" style="width:190px">
  <datalist id="dl-items"></datalist>

  <input id="file-input" list="dl-files" type="text" placeholder="File path (e.g. extended.yml)" style="width:230px">
  <datalist id="dl-files"></datalist>

  <input id="query-input" type="text" placeholder="Topic search (fulltext + vector)" style="width:195px">
  <button class="primary" id="run-btn">Run Preflight</button>
  <button id="clear-btn" title="Reset inputs & show overview">Reset</button>

  <span class="muted" style="margin-left:4px;">Try:</span>
  <div id="presets" style="display:flex;gap:5px;flex-wrap:wrap;"></div>
</div>

<div id="stage">
  <canvas id="graph-canvas"></canvas>
  <div id="stage-banner">
    <strong id="stage-title">Repository Overview</strong> —
    <span id="stage-sub">Pick an Issue/PR #, a File, a Contributor ("My PRs"), or a Hotspot to traverse Relate's graph. Click any node to inspect.</span>
  </div>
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
    <div class="tab" data-tab="people">My PRs / People</div>
    <div class="tab" data-tab="hotspots">Hotspots</div>
    <div class="tab" data-tab="triage">Triage</div>
    <div class="tab" data-tab="cypher">Cypher</div>
    <div class="tab" data-tab="inspector">Node</div>
  </div>

  <div class="pane active" id="pane-preflight">
    <div class="card">
      <h3>Verdict &amp; Why</h3>
      <div id="verdict-reasons" class="muted">Enter an Issue/PR # or File above (press Enter) — or pick a Preset / Hotspot / Contributor.</div>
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
      <h3>3. Blast Radius, Callers, Tests &amp; Dead Code</h3>
      <div id="blast-box" class="muted">-</div>
    </div>
    <div class="card">
      <h3>4. Relate SHORTEST 1 Lineage</h3>
      <div id="lineage-box" class="muted">-</div>
    </div>
  </div>

  <div class="pane" id="pane-people">
    <div class="card">
      <h3>Find Contributor / My PRs</h3>
      <div style="display:flex;gap:6px;margin-bottom:8px;">
        <input id="author-input" list="dl-authors" type="text" placeholder="GitHub handle (e.g. rctruta)" style="flex:1">
        <datalist id="dl-authors"></datalist>
        <button class="primary" id="author-btn">Inspect</button>
      </div>
      <div id="author-chips" style="margin-bottom:4px;"></div>
      <div id="author-header" class="muted">Pick a handle above to view their PRs, live conflict radar on open PRs, reviewers, and adjacent issues.</div>
    </div>
    <div class="card">
      <h3>Authored PRs &amp; Live Conflict Radar</h3>
      <div id="author-prs" class="muted">-</div>
    </div>
    <div class="card">
      <h3>Next Adjacent Open Issues (In Your Touched Areas)</h3>
      <div id="author-adj" class="muted">-</div>
    </div>
    <div class="card">
      <h3>PRs Reviewed &amp; Authored Issues</h3>
      <div id="author-other" class="muted">-</div>
    </div>
  </div>

  <div class="pane" id="pane-hotspots">
    <div class="card">
      <h3>Merge-Conflict Hotspots (&ge; 2 Open PRs Touching Same File)</h3>
      <div id="hs-conflicts" class="muted">Loading...</div>
    </div>
    <div class="card">
      <h3>Dead-Code &amp; Orphan Script Candidates</h3>
      <div id="hs-dead" class="muted">Loading...</div>
    </div>
    <div class="card">
      <h3>Hidden Governance Maintainers (GitHub Says CONTRIBUTOR)</h3>
      <div id="hs-hidden" class="muted">Loading...</div>
    </div>
    <div class="card">
      <h3>Tightly Coupled Files (Git Co-Change Pairs)</h3>
      <div id="hs-coupled" class="muted">Loading...</div>
    </div>
  </div>

  <div class="pane" id="pane-triage">
    <div class="card">
      <h3>Safe-to-Pick Open Issues</h3>
      <div class="muted" style="margin-bottom:8px;">Ranked by Relate graph signals (penalizes claimed PRs, epics &amp; dead code). Click any issue to run preflight.</div>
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

  <div class="pane" id="pane-inspector">
    <div class="card">
      <h3>Selected Graph Node</h3>
      <div id="inspector-box" class="muted">Click any node in the graph canvas to inspect its properties, clickable edges, and run preflight directly on it.</div>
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

let activeDb = "";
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

function loadSubgraph(sub, bannerTitle, bannerSub) {
  scale = 1; panX = 0; panY = 0; selected = null;
  if (bannerTitle) document.getElementById("stage-title").textContent = bannerTitle;
  if (bannerSub) document.getElementById("stage-sub").textContent = bannerSub;
  const rawNodes = (sub && sub.nodes) || [];
  const rawEdges = (sub && sub.edges) || [];
  nodes = rawNodes.map((n, i) => {
    const angle = (i / Math.max(1, rawNodes.length)) * Math.PI * 2;
    const radius = Math.min(width, height) * 0.27;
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
  if (verdict && (verdict.startsWith("STOP") || verdict.startsWith("NOT FOUND"))) pill.classList.add("stop");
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

function makeLink(label, url) {
  if (url && (url.startsWith("https://") || url.startsWith("http://"))) {
    const a = document.createElement("a");
    a.href = url; a.target = "_blank"; a.rel = "noopener"; a.textContent = label;
    return a;
  }
  const sp = document.createElement("span");
  sp.textContent = label;
  return sp;
}

function makeFileChip(fp) {
  const btn = document.createElement("span");
  btn.className = "chip-btn";
  btn.textContent = fp;
  btn.title = "Click to run preflight on " + fp;
  btn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    document.getElementById("issue-input").value = "";
    document.getElementById("file-input").value = fp;
    document.getElementById("query-input").value = "";
    runPreflightUI({ file: fp });
  });
  return btn;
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
    (rep.subgraph.nodes || []).length + " connected nodes · " + (rep.subgraph.edges || []).length + " edges in " + rep.elapsed_ms + " ms"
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
    if (rep.target_issue.author) {
      const by = document.createElement("div");
      by.className = "muted";
      by.textContent = "Author: @" + rep.target_issue.author + " (click to open contributor view)";
      by.style.cursor = "pointer";
      by.addEventListener("click", () => inspectContributor(rep.target_issue.author));
      head.appendChild(by);
    }
    rBox.appendChild(head);
  }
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
    rep.collisions.slice(0, 10).forEach((c) => {
      const d = document.createElement("div");
      d.className = "item clickable";
      d.appendChild(makeTag(c.state.toUpperCase(), c.kind === "open_pr_file_overlap" ? "danger" : ""));
      d.appendChild(makeLink("#" + c.number + " " + c.title, c.url));
      const ev = document.createElement("div");
      ev.className = "muted";
      ev.textContent = (c.author ? "@" + c.author + " · " : "") + (c.evidence || []).join(" · ");
      d.appendChild(ev);
      d.addEventListener("click", () => {
        document.getElementById("issue-input").value = "#" + c.number;
        document.getElementById("file-input").value = "";
        runPreflightUI({ issue: c.number });
      });
      cBox.appendChild(d);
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
      if (r.governance_source) {
        const src = document.createElement("div");
        src.className = "muted";
        src.textContent = "Source: " + r.governance_source;
        d.appendChild(src);
      }
      d.addEventListener("click", () => inspectContributor(r.login));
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
        warn.style.color = "#f85149"; warn.style.fontSize = "12px";
        warn.textContent = b.dead_code_reason;
        d.appendChild(warn);
      }
      const ul = document.createElement("ul");
      ul.className = "sublist";
      if ((b.workflows_calling || []).length) {
        const li = document.createElement("li");
        li.textContent = "Workflows: " + b.workflows_calling.map((w) => w.name + (w.triggers && w.triggers.length ? " (" + w.triggers.join(",") + ")" : "")).join(", ");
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
      const txt = document.createElement("span");
      txt.textContent = lp.source + " -> " + lp.target;
      d.appendChild(txt);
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
    const data = await resp.json();
    renderPreflightReport(data);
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
      hdr.textContent = "Contributor @" + clean + " was not found in this .rl snapshot. Pick a handle from the chips above.";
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

    setVerdict("@" + data.login.toUpperCase(), data.elapsed_ms);
    loadSubgraph(
      data.subgraph,
      "Contributor Graph: @" + data.login,
      data.authored_prs.length + " authored PR(s) · click any PR or file to drill down"
    );

    const prBox = document.getElementById("author-prs");
    prBox.textContent = "";
    if (!data.authored_prs.length) {
      prBox.textContent = "No authored PRs in this snapshot.";
    } else {
      data.authored_prs.forEach((p) => {
        const d = document.createElement("div");
        d.className = "item clickable";
        const stCls = p.state === "open" ? "ok" : (p.state === "merged" ? "purple" : "");
        d.appendChild(makeTag(p.state.toUpperCase(), stCls));
        if (p.conflicting_open_prs && p.conflicting_open_prs.length) {
          d.appendChild(makeTag(p.conflicting_open_prs.length + " CONFLICT(S)", "danger"));
        }
        d.appendChild(makeLink("PR #" + p.number + " — " + p.title, p.url));

        if (p.conflicting_open_prs && p.conflicting_open_prs.length) {
          p.conflicting_open_prs.forEach((c) => {
            const warn = document.createElement("div");
            warn.style.color = "#f85149"; warn.style.fontSize = "11.5px";
            warn.textContent = "⚠ Collides with open PR #" + c.number + " on " + c.overlap.slice(0, 3).join(", ");
            d.appendChild(warn);
          });
        }
        if (p.reviewers && p.reviewers.length) {
          const rv = document.createElement("div");
          rv.className = "muted";
          rv.textContent = "Reviewed by: " + p.reviewers.map((r) => "@" + r.login + (r.governance_role ? " [" + r.governance_role + "]" : "") + " (" + r.state + ")").join(", ");
          d.appendChild(rv);
        }
        if (p.files && p.files.length) {
          const fwrap = document.createElement("div");
          fwrap.style.marginTop = "4px";
          p.files.slice(0, 5).forEach((fp) => fwrap.appendChild(makeFileChip(fp)));
          if (p.files.length > 5) {
            const more = document.createElement("span");
            more.className = "muted"; more.textContent = "+" + (p.files.length - 5) + " more";
            fwrap.appendChild(more);
          }
          d.appendChild(fwrap);
        }
        d.addEventListener("click", () => {
          document.getElementById("issue-input").value = "#" + p.number;
          document.getElementById("file-input").value = "";
          runPreflightUI({ issue: p.number });
        });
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
        via.textContent = "Adjacent via: " + (ai.via_files || []).slice(0, 3).join(", ");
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
    if (!data.conflict_files.length) {
      hc.textContent = "No multi-PR file collisions currently open.";
    } else {
      data.conflict_files.forEach((f) => {
        const d = document.createElement("div");
        d.className = "item clickable";
        d.appendChild(makeTag(f.open_pr_count + " OPEN PRs", "danger"));
        const st = document.createElement("strong"); st.textContent = f.path;
        d.appendChild(st);
        const sub = document.createElement("div"); sub.className = "muted";
        sub.textContent = f.prs.map((p) => "#" + p.number + " " + p.title.slice(0, 32)).join(" · ");
        d.appendChild(sub);
        d.addEventListener("click", () => {
          document.getElementById("file-input").value = f.path;
          document.getElementById("issue-input").value = "";
          runPreflightUI({ file: f.path });
        });
        hc.appendChild(d);
      });
    }

    const hd = document.getElementById("hs-dead");
    hd.textContent = "";
    if (!data.dead_code_files.length) {
      hd.textContent = "No dead-code script candidates flagged.";
    } else {
      data.dead_code_files.forEach((f) => {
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
        d.addEventListener("click", () => {
          document.getElementById("file-input").value = f.path;
          document.getElementById("issue-input").value = "";
          runPreflightUI({ file: f.path });
        });
        hd.appendChild(d);
      });
    }

    const hh = document.getElementById("hs-hidden");
    hh.textContent = "";
    if (!data.hidden_maintainers.length) {
      hh.textContent = "No hidden governance roles in this snapshot.";
    } else {
      data.hidden_maintainers.forEach((m) => {
        const d = document.createElement("div");
        d.className = "item clickable";
        const st = document.createElement("strong"); st.textContent = "@" + m.login + " ";
        d.appendChild(st);
        d.appendChild(makeTag(m.role, "ok"));
        d.appendChild(makeTag("GH: " + (m.github_association || "hidden"), "warn"));
        const sub = document.createElement("div"); sub.className = "muted";
        sub.textContent = (m.name ? m.name + " · " : "") + m.prs_reviewed + " PR(s) reviewed in snapshot";
        d.appendChild(sub);
        d.addEventListener("click", () => inspectContributor(m.login));
        hh.appendChild(d);
      });
    }

    const hp = document.getElementById("hs-coupled");
    hp.textContent = "";
    if (!data.coupled_pairs.length) {
      hp.textContent = "No git co-change pairs ingested.";
    } else {
      data.coupled_pairs.forEach((cp) => {
        const d = document.createElement("div");
        d.className = "item clickable";
        d.appendChild(makeTag(cp.count + "x co-changed"));
        const sp = document.createElement("span");
        sp.textContent = cp.file_a + "  ↔  " + cp.file_b;
        d.appendChild(sp);
        d.addEventListener("click", () => {
          document.getElementById("file-input").value = cp.file_a;
          runPreflightUI({ file: cp.file_a });
        });
        hp.appendChild(d);
      });
    }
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
    (cat.contributors || []).forEach((c, idx) => {
      const opt = document.createElement("option");
      opt.value = c.login;
      opt.label = c.authored_prs + " PRs authored, " + c.reviewed_prs + " reviewed" + (c.role ? " [" + c.role + "]" : "");
      dlAuthors.appendChild(opt);
      if (idx < 12) {
        const ch = document.createElement("span");
        ch.className = "chip-btn";
        ch.textContent = "@" + c.login + " (" + c.authored_prs + " PRs)";
        ch.addEventListener("click", () => inspectContributor(c.login));
        chips.appendChild(ch);
      }
    });
  } catch (err) {
    // non-fatal
  }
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

    document.getElementById("stats-pill").textContent =
      data.stats.total_nodes + " nodes · " + data.stats.total_edges + " edges";
    setVerdict("OVERVIEW", data.elapsed_ms);
    loadSubgraph(
      data.subgraph,
      (data.repo || "Repository") + " — Overview",
      "Use Issue/PR #, File, My PRs, or Hotspots to explore connected Relate context"
    );

    const presetsEl = document.getElementById("presets");
    presetsEl.textContent = "";
    (data.presets || []).forEach((p) => {
      const btn = document.createElement("button");
      btn.className = "preset-btn";
      btn.textContent = p.label;
      btn.addEventListener("click", () => {
        if (p.author) {
          inspectContributor(p.author);
        } else {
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
      d.appendChild(makeLink("#" + c.number + " " + c.title, c.url));
      const meta = document.createElement("div");
      meta.className = "muted";
      meta.textContent = c.status + " · " + (c.reasons || []).join(" ");
      d.appendChild(meta);
      d.addEventListener("click", () => {
        document.getElementById("file-input").value = "";
        document.getElementById("issue-input").value = "#" + c.number;
        document.getElementById("query-input").value = "";
        runPreflightUI({ issue: c.number });
      });
      box.appendChild(d);
    });
  } catch (err) {
    document.getElementById("triage-box").textContent = "Triage failed: " + err;
  }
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

document.getElementById("clear-btn").addEventListener("click", () => {
  document.getElementById("file-input").value = "";
  document.getElementById("issue-input").value = "";
  document.getElementById("query-input").value = "";
  loadOverview();
});

document.getElementById("author-btn").addEventListener("click", () => {
  inspectContributor(document.getElementById("author-input").value);
});
document.getElementById("author-input").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") { ev.preventDefault(); inspectContributor(ev.target.value); }
});

document.getElementById("repo-select").addEventListener("change", (ev) => {
  activeDb = ev.target.value;
  document.getElementById("file-input").value = "";
  document.getElementById("issue-input").value = "";
  document.getElementById("query-input").value = "";
  loadAllForActiveDb();
});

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

function showInspector(n) {
  switchTab("inspector");
  const el = document.getElementById("inspector-box");
  el.textContent = "";

  const btnBar = document.createElement("div");
  btnBar.style.marginBottom = "8px";
  if (n.label === "File") {
    const b = document.createElement("button");
    b.className = "primary"; b.textContent = "Run Preflight on This File";
    b.addEventListener("click", () => {
      document.getElementById("file-input").value = n.title;
      document.getElementById("issue-input").value = "";
      runPreflightUI({ file: n.title });
    });
    btnBar.appendChild(b);
  } else if (n.label === "Person") {
    const login = n.title.replace(/^@/, "");
    const b = document.createElement("button");
    b.className = "primary"; b.textContent = "Open Contributor Graph (@" + login + ")";
    b.addEventListener("click", () => inspectContributor(login));
    btnBar.appendChild(b);
  } else if (n.label === "PullRequest" || n.label === "Issue") {
    const m = n.title.match(/#(\d+)/);
    if (m) {
      const b = document.createElement("button");
      b.className = "primary"; b.textContent = "Run Preflight on #" + m[1];
      b.addEventListener("click", () => {
        document.getElementById("issue-input").value = "#" + m[1];
        document.getElementById("file-input").value = "";
        runPreflightUI({ issue: m[1] });
      });
      btnBar.appendChild(b);
    }
  }
  if (btnBar.childNodes.length) el.appendChild(btnBar);

  const addRow = (k, v, isLink) => {
    const p = document.createElement("div");
    p.className = "item";
    const strong = document.createElement("strong");
    strong.textContent = k + ": ";
    p.appendChild(strong);
    p.appendChild(isLink ? makeLink(String(v), String(v)) : document.createTextNode(String(v)));
    el.appendChild(p);
  };
  addRow("Label", n.label);
  addRow("Title", n.title);
  Object.entries(n).forEach(([k, v]) => {
    if (["id", "label", "title", "x", "y", "vx", "vy", "r"].includes(k)) return;
    if (v !== "" && v !== false && v !== null && v !== undefined) addRow(k, v, k === "url");
  });

  const rels = edges.filter((e) => e.src === n || e.dst === n);
  const relHdr = document.createElement("div");
  relHdr.className = "item";
  const st = document.createElement("strong");
  st.textContent = "Connected Neighbors (" + rels.length + "):";
  relHdr.appendChild(st);
  el.appendChild(relHdr);

  rels.slice(0, 20).forEach((e) => {
    const other = e.src === n ? e.dst : e.src;
    const dir = e.src === n ? " --[" + e.type + "]--> " : " <--[" + e.type + "]-- ";
    const row = document.createElement("div");
    row.className = "item clickable";
    row.appendChild(makeTag(other.label));
    row.appendChild(document.createTextNode(dir + other.title));
    row.addEventListener("click", () => { selected = other; showInspector(other); });
    el.appendChild(row);
  });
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

function loadAllForActiveDb() {
  loadOverview();
  loadCatalog();
  loadHotspots();
  loadTriage();
}

tick();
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

    # 4. Top PR author in this snapshot (1-click "My PRs / Contributor" preset)
    top_author = graph.execute(
        """
        MATCH (u:Person)-[:AUTHORED]->(p:PullRequest)
        WITH u.login AS login, count(DISTINCT p) AS c
        ORDER BY c DESC, login ASC
        RETURN login LIMIT 1
        """
    )
    if top_author:
        presets.append({"label": f"PRs by @{top_author[0]['login']}", "author": str(top_author[0]["login"])})

    return presets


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
            raw_files = [f.strip() for f in qs.get("file", []) if f.strip()]
            raw_issue = qs.get("issue", [""])[0]
            issue_num = parse_item_number(raw_issue)
            query_text = qs.get("query", [""])[0].strip()
            report = run_preflight(
                graph,
                issue_number=issue_num,
                target_files=raw_files,
                query_text=query_text,
            )
            return _json_resp(report.model_dump())

        if parsed.path == "/api/contributor":
            qs = parse_qs(parsed.query)
            login = qs.get("login", [""])[0].strip()
            report = contributor_profile(graph, login)
            return _json_resp(report.model_dump())

        if parsed.path == "/api/hotspots":
            report = repo_hotspots(graph)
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


def _expand_db_paths(db_paths: str | Path | list[str | Path]) -> list[Path]:
    raw_list = [db_paths] if isinstance(db_paths, (str, Path)) else list(db_paths)
    resolved: list[Path] = []
    for item in raw_list:
        p = Path(item).expanduser().resolve()
        if p.is_dir():
            resolved.extend(sorted(p.glob("*.rl")))
        elif p.exists():
            resolved.append(p)
        else:
            raise FileNotFoundError(f"Relate database not found: {p}")
    if not resolved:
        raise FileNotFoundError("No Relate .rl database files found.")
    return resolved


class RelateUIHTTPServer(HTTPServer):
    """Single-threaded HTTPServer that opens Relate lazily on the serving thread.

    Supports one or multiple `.rl` databases with a live top-bar repo switcher while
    honoring Relate's thread-affinity invariant (`threadsafety = 1`) and `read_only=True`.
    """

    def __init__(
        self,
        server_address: tuple[str, int],
        db_paths: list[Path],
        handler_cls: type[BaseHTTPRequestHandler],
    ) -> None:
        self.db_map: dict[str, Path] = {p.stem: p for p in db_paths}
        self.default_db_id: str = db_paths[0].stem
        self._graphs: dict[str, ContriberossGraph] = {}
        self._available_meta: list[dict[str, str]] = [
            {"id": p.stem, "label": p.stem} for p in db_paths
        ]
        super().__init__(server_address, handler_cls)

    def get_graph(self, db_id: str | None = None) -> tuple[str, ContriberossGraph]:
        chosen = db_id if (db_id and db_id in self.db_map) else self.default_db_id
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
) -> RelateUIHTTPServer:
    """Create a loopback-only single-threaded HTTP server backed by read-only Relate .rl graph(s)."""
    paths = _expand_db_paths(db_path)

    class Handler(BaseHTTPRequestHandler):
        server: RelateUIHTTPServer  # type: ignore[assignment]

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _write(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _active_graph(self) -> tuple[str, ContriberossGraph]:
            qs = parse_qs(urlparse(self.path).query)
            req_db = qs.get("db", [""])[0].strip()
            return self.server.get_graph(req_db)

        def do_GET(self) -> None:
            db_id, graph = self._active_graph()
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
            length = min(int(self.headers.get("Content-Length", "0") or "0"), 16_384)
            raw_body = self.rfile.read(length)
            db_id, graph = self._active_graph()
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

    return RelateUIHTTPServer(("127.0.0.1", port), paths, Handler)
