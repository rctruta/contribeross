"""Self-contained, zero-CDN interactive HTML graph visualizer for contribeross."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from contribeross.graph import ContriberossGraph
from contribeross.preflight import PreflightReport, SubgraphPayload


def build_repo_overview_subgraph(
    graph: ContriberossGraph, max_prs: int = 25, max_files: int = 35
) -> SubgraphPayload:
    """Build a compact overview subgraph of open/recent PRs, touched files, workflows, and committers."""
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str]] = set()

    def add_node(nid: str, label: str, title: str, **props: Any) -> None:
        if nid not in nodes:
            nodes[nid] = {"id": nid, "label": label, "title": title, **props}

    def add_edge(src: str, dst: str, rel: str) -> None:
        k = (src, dst, rel)
        if k not in seen_edges:
            seen_edges.add(k)
            edges.append({"source": src, "target": dst, "type": rel})

    pr_rows = graph.execute(
        """
        MATCH (p:PullRequest)-[:TOUCHES]->(f:File)
        RETURN p.key AS pk, p.number AS num, p.title AS title, p.state AS state, p.url AS url,
               collect(DISTINCT f.path) AS files
        ORDER BY CASE WHEN p.state = 'open' THEN 0 ELSE 1 END, p.number DESC
        LIMIT $lim
        """,
        {"lim": max_prs},
    )
    file_count = 0
    for row in pr_rows:
        pid = f"PR:{row['pk']}"
        add_node(pid, "PullRequest", f"PR #{row['num']}: {row['title']}", state=row["state"], url=row["url"])
        for fp in (row["files"] or [])[:5]:
            if file_count >= max_files and f"File:{fp}" not in nodes:
                continue
            fid = f"File:{fp}"
            if fid not in nodes:
                file_count += 1
            add_node(fid, "File", str(fp))
            add_edge(pid, fid, "TOUCHES")

    wf_rows = graph.execute(
        "MATCH (w:Workflow)-[:CALLS_FILE]->(f:File) RETURN w.name AS wn, w.path AS wp, f.path AS fp LIMIT 30"
    )
    for row in wf_rows:
        wid = f"Workflow:{row['wp']}"
        fid = f"File:{row['fp']}"
        add_node(wid, "Workflow", str(row["wn"]), path=row["wp"])
        add_node(fid, "File", str(row["fp"]))
        add_edge(wid, fid, "CALLS_FILE")

    rev_rows = graph.execute(
        """
        MATCH (u:Person)-[:REVIEWED]->(p:PullRequest)
        OPTIONAL MATCH (u)-[g:GOVERNS]->(:Repo)
        RETURN u.login AS login, coalesce(g.role, '') AS role, p.key AS pk
        LIMIT 40
        """
    )
    for row in rev_rows:
        pid = f"PR:{row['pk']}"
        if pid in nodes:
            uid = f"Person:{row['login']}"
            add_node(uid, "Person", f"@{row['login']}", governance_role=row["role"])
            add_edge(uid, pid, "REVIEWED")

    return SubgraphPayload(nodes=list(nodes.values()), edges=edges)


def render_subgraph_html(
    subgraph: SubgraphPayload,
    *,
    title: str = "contribeross — Relate Graph View",
    verdict: str = "",
    reasons: list[str] | None = None,
) -> str:
    """Render a standalone, zero-CDN interactive force-directed HTML graph."""
    payload = {
        "nodes": subgraph.nodes,
        "edges": subgraph.edges,
        "verdict": verdict,
        "reasons": reasons or [],
    }
    safe_json = (
        json.dumps(payload, ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    safe_title = html.escape(title)
    safe_verdict = html.escape(verdict)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title}</title>
<style>
  :root {{
    --bg: #0d1117;
    --panel: #161b22;
    --border: #30363d;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #58a6ff;
    --danger: #f85149;
    --warn: #d29922;
    --ok: #3fb950;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); display: grid;
    grid-template-columns: 1fr 340px; grid-template-rows: auto 1fr; height: 100vh; overflow: hidden;
  }}
  header {{
    grid-column: 1 / -1; padding: 12px 18px; background: var(--panel);
    border-bottom: 1px solid var(--border); display: flex; align-items: center; justify-content: space-between; gap: 16px;
  }}
  header h1 {{ margin: 0; font-size: 16px; font-weight: 600; }}
  .badge {{
    padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; letter-spacing: 0.02em;
    background: #21262d; border: 1px solid var(--border);
  }}
  .badge.stop {{ background: rgba(248, 81, 73, 0.16); color: var(--danger); border-color: var(--danger); }}
  .badge.caution {{ background: rgba(210, 153, 34, 0.16); color: var(--warn); border-color: var(--warn); }}
  .badge.clear {{ background: rgba(63, 185, 80, 0.16); color: var(--ok); border-color: var(--ok); }}
  #stage {{ position: relative; width: 100%; height: 100%; overflow: hidden; }}
  canvas {{ width: 100%; height: 100%; display: block; cursor: grab; }}
  canvas:active {{ cursor: grabbing; }}
  aside {{
    background: var(--panel); border-left: 1px solid var(--border); padding: 16px;
    overflow-y: auto; display: flex; flex-direction: column; gap: 14px;
  }}
  .card {{
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 12px;
  }}
  .card h2 {{ margin: 0 0 8px 0; font-size: 13px; text-transform: uppercase; color: var(--muted); letter-spacing: 0.04em; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 8px; font-size: 12px; }}
  .dot {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 5px; vertical-align: middle; }}
  .kv {{ font-size: 13px; line-height: 1.5; word-break: break-word; }}
  .kv strong {{ color: var(--muted); font-weight: 600; }}
  a {{ color: var(--accent); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  ul {{ margin: 4px 0 0 18px; padding: 0; font-size: 13px; line-height: 1.45; }}
  .hint {{ font-size: 12px; color: var(--muted); }}
</style>
</head>
<body>
<header>
  <h1>{safe_title}</h1>
  <div id="verdict-pill" class="badge">{safe_verdict or "Relate Embedded Graph"}</div>
</header>
<div id="stage"><canvas id="graph-canvas"></canvas></div>
<aside>
  <div class="card">
    <h2>Legend</h2>
    <div class="legend">
      <span><span class="dot" style="background:#58a6ff"></span>File</span>
      <span><span class="dot" style="background:#f85149"></span>Colliding PR</span>
      <span><span class="dot" style="background:#a371f7"></span>PullRequest</span>
      <span><span class="dot" style="background:#3fb950"></span>Issue</span>
      <span><span class="dot" style="background:#f0883e"></span>Person</span>
      <span><span class="dot" style="background:#d29922"></span>Workflow</span>
      <span><span class="dot" style="background:#8b949e"></span>Repo</span>
    </div>
  </div>
  <div class="card" id="reasons-card">
    <h2>Preflight Findings</h2>
    <ul id="reasons-list"></ul>
  </div>
  <div class="card">
    <h2>Selected Node</h2>
    <div id="inspector" class="kv"><span class="hint">Click any node to inspect properties and edges. Drag nodes to rearrange. Scroll to zoom.</span></div>
  </div>
</aside>
<script>
const DATA = {safe_json};
const COLORS = {{
  File: "#58a6ff",
  PullRequest: "#a371f7",
  Issue: "#3fb950",
  Person: "#f0883e",
  Workflow: "#d29922",
  Repo: "#8b949e",
}};

const pill = document.getElementById("verdict-pill");
if (DATA.verdict.startsWith("STOP")) pill.classList.add("stop");
else if (DATA.verdict.startsWith("CAUTION")) pill.classList.add("caution");
else if (DATA.verdict.startsWith("CLEAR")) pill.classList.add("clear");

const reasonsList = document.getElementById("reasons-list");
if (DATA.reasons.length === 0) {{
  const li = document.createElement("li");
  li.textContent = DATA.nodes.length + " nodes, " + DATA.edges.length + " edges loaded from Relate (.rl).";
  reasonsList.appendChild(li);
}} else {{
  DATA.reasons.forEach((r) => {{
    const li = document.createElement("li");
    li.textContent = r;
    reasonsList.appendChild(li);
  }});
}}

const canvas = document.getElementById("graph-canvas");
const ctx = canvas.getContext("2d");
let width = 800, height = 600, dpr = window.devicePixelRatio || 1;
let scale = 1, panX = 0, panY = 0;

function resize() {{
  const rect = canvas.parentElement.getBoundingClientRect();
  width = rect.width; height = rect.height;
  canvas.width = width * dpr; canvas.height = height * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}}
resize();
window.addEventListener("resize", resize);

const nodes = DATA.nodes.map((n, i) => {{
  const angle = (i / Math.max(1, DATA.nodes.length)) * Math.PI * 2;
  const radius = Math.min(width, height) * 0.28;
  return {{
    ...n,
    x: width / 2 + Math.cos(angle) * radius,
    y: height / 2 + Math.sin(angle) * radius,
    vx: 0, vy: 0,
    r: n.focus ? 15 : (n.collision ? 14 : 11),
  }};
}});
const nodeById = new Map(nodes.map((n) => [n.id, n]));
const edges = DATA.edges
  .map((e) => ({{ ...e, src: nodeById.get(e.source), dst: nodeById.get(e.target) }}))
  .filter((e) => e.src && e.dst);

let dragging = null, selected = null, panning = false, lastX = 0, lastY = 0;

function toWorld(cx, cy) {{
  return {{ x: (cx - panX) / scale, y: (cy - panY) / scale }};
}}

function pickNode(wx, wy) {{
  for (let i = nodes.length - 1; i >= 0; i--) {{
    const n = nodes[i];
    const dx = wx - n.x, dy = wy - n.y;
    if (dx * dx + dy * dy <= (n.r + 5) * (n.r + 5)) return n;
  }}
  return null;
}}

function showInspector(n) {{
  const el = document.getElementById("inspector");
  el.textContent = "";
  const addRow = (k, v, isLink) => {{
    const p = document.createElement("div");
    const strong = document.createElement("strong");
    strong.textContent = k + ": ";
    p.appendChild(strong);
    if (isLink && typeof v === "string" && (v.startsWith("https://") || v.startsWith("http://"))) {{
      const a = document.createElement("a");
      a.href = v; a.target = "_blank"; a.rel = "noopener"; a.textContent = v;
      p.appendChild(a);
    }} else {{
      p.appendChild(document.createTextNode(String(v)));
    }}
    el.appendChild(p);
  }};
  addRow("Label", n.label);
  addRow("Title", n.title);
  Object.entries(n).forEach(([k, v]) => {{
    if (["id", "label", "title", "x", "y", "vx", "vy", "r"].includes(k)) return;
    if (v !== "" && v !== false && v !== null && v !== undefined) {{
      addRow(k, v, k === "url");
    }}
  }});
  const rels = edges.filter((e) => e.src === n || e.dst === n);
  addRow("Connected edges", rels.length);
}}

canvas.addEventListener("mousedown", (ev) => {{
  const rect = canvas.getBoundingClientRect();
  const w = toWorld(ev.clientX - rect.left, ev.clientY - rect.top);
  const hit = pickNode(w.x, w.y);
  lastX = ev.clientX; lastY = ev.clientY;
  if (hit) {{
    dragging = hit; selected = hit; showInspector(hit);
  }} else {{
    panning = true;
  }}
}});

window.addEventListener("mousemove", (ev) => {{
  if (dragging) {{
    const rect = canvas.getBoundingClientRect();
    const w = toWorld(ev.clientX - rect.left, ev.clientY - rect.top);
    dragging.x = w.x; dragging.y = w.y; dragging.vx = 0; dragging.vy = 0;
  }} else if (panning) {{
    panX += ev.clientX - lastX; panY += ev.clientY - lastY;
    lastX = ev.clientX; lastY = ev.clientY;
  }}
}});

window.addEventListener("mouseup", () => {{ dragging = null; panning = false; }});
canvas.addEventListener("wheel", (ev) => {{
  ev.preventDefault();
  const factor = ev.deltaY < 0 ? 1.1 : 0.9;
  scale = Math.max(0.3, Math.min(3.5, scale * factor));
}}, {{ passive: false }});

function tick() {{
  // Repulsion
  for (let i = 0; i < nodes.length; i++) {{
    for (let j = i + 1; j < nodes.length; j++) {{
      const a = nodes[i], b = nodes[j];
      let dx = b.x - a.x, dy = b.y - a.y;
      let dist = Math.hypot(dx, dy) || 1;
      const rep = 4200 / (dist * dist);
      const fx = (dx / dist) * rep, fy = (dy / dist) * rep;
      a.vx -= fx; a.vy -= fy; b.vx += fx; b.vy += fy;
    }}
  }}
  // Springs
  for (const e of edges) {{
    const dx = e.dst.x - e.src.x, dy = e.dst.y - e.src.y;
    const dist = Math.hypot(dx, dy) || 1;
    const force = (dist - 120) * 0.02;
    const fx = (dx / dist) * force, fy = (dy / dist) * force;
    e.src.vx += fx; e.src.vy += fy; e.dst.vx -= fx; e.dst.vy -= fy;
  }}
  // Gravity + damping
  for (const n of nodes) {{
    if (n === dragging) continue;
    n.vx += (width / 2 - n.x) * 0.004;
    n.vy += (height / 2 - n.y) * 0.004;
    n.vx *= 0.85; n.vy *= 0.85;
    n.x += n.vx; n.y += n.vy;
  }}

  ctx.clearRect(0, 0, width, height);
  ctx.save();
  ctx.translate(panX, panY);
  ctx.scale(scale, scale);

  // Edges
  ctx.font = "10px -apple-system, sans-serif";
  for (const e of edges) {{
    ctx.beginPath();
    ctx.moveTo(e.src.x, e.src.y);
    ctx.lineTo(e.dst.x, e.dst.y);
    ctx.strokeStyle = e.type === "TOUCHES" ? "rgba(248, 81, 73, 0.55)" : "rgba(139, 148, 158, 0.4)";
    ctx.lineWidth = e.type === "TOUCHES" ? 1.8 : 1.1;
    ctx.stroke();
    const mx = (e.src.x + e.dst.x) / 2, my = (e.src.y + e.dst.y) / 2;
    ctx.fillStyle = "rgba(139, 148, 158, 0.8)";
    ctx.fillText(e.type, mx + 3, my - 3);
  }}

  // Nodes
  for (const n of nodes) {{
    ctx.beginPath();
    ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
    ctx.fillStyle = n.collision ? "#f85149" : (COLORS[n.label] || "#58a6ff");
    ctx.fill();
    if (n.focus || n === selected) {{
      ctx.lineWidth = 2.5;
      ctx.strokeStyle = "#ffffff";
      ctx.stroke();
    }}
    ctx.fillStyle = "#e6edf3";
    ctx.font = "11px -apple-system, sans-serif";
    const shortTitle = n.title.length > 34 ? n.title.slice(0, 31) + "..." : n.title;
    ctx.fillText(shortTitle, n.x + n.r + 5, n.y + 4);
  }}
  ctx.restore();
  requestAnimationFrame(tick);
}}
tick();
</script>
</body>
</html>
"""


def write_preflight_html(report: PreflightReport, out_path: str | Path) -> Path:
    """Write an interactive HTML graph file for a PreflightReport."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    title = f"contribeross — {report.repo or 'Preflight Graph'}"
    html_text = render_subgraph_html(
        report.subgraph,
        title=title,
        verdict=report.verdict,
        reasons=report.reasons,
    )
    target.write_text(html_text, encoding="utf-8")
    return target
