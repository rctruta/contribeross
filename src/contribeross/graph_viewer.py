"""Unified SOTA SVG Graph Viewer engine shared by both the Single-Repo Web UI and Portfolio HTML.

Design principles (top-down, zero hand-rolled canvas pixel hit-testing):
1. Declarative 4-layer SVG DOM (column headers -> edges -> cards -> edge labels on top)
   so dimmed nodes use native CSS `pointer-events: none` (physically impossible to hijack
   selection or leave grey pixel-buffer trails).
2. ONE universal end-to-end lineage algorithm (`computeFullPath`) across every node and
   every view: clicking any tile in any column traces all monotonic upstream paths back to
   origin (col 0) AND all monotonic downstream paths to terminal columns (cycle-safe).
3. Sugiyama barycenter crossing-minimization layout with generous corridors + deterministic
   cooled force layout option + 1-click Isolate Path mode that re-lays out only the locked
   subgraph cleanly centered in the viewport.
4. Zero hover-dimming / zero hover path-switching: hover highlights only the hovered card's
   border via native CSS `:hover`.
"""

from __future__ import annotations

GRAPH_VIEWER_CSS = """
  .gv-root {
    position: relative; width: 100%; height: 100%; overflow: hidden; user-select: none;
    background:
      radial-gradient(circle at 22% 22%, rgba(31,111,235,0.08), transparent 48%),
      radial-gradient(circle at 80% 78%, rgba(168,85,247,0.06), transparent 46%),
      #080d16;
  }
  .gv-svg {
    width: 100%; height: 100%; display: block; cursor: grab; touch-action: none;
  }
  .gv-svg.panning { cursor: grabbing; }
  .gv-col-header {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    font-size: 10.5px; font-weight: 700; letter-spacing: 0.06em;
    fill: rgba(148,163,184,0.85); text-anchor: middle; pointer-events: none;
  }
  .gv-edge {
    fill: none; stroke-linecap: round; transition: opacity 0.14s ease;
    pointer-events: none;
  }
  .gv-edge.dimmed { opacity: 0.07; }
  .gv-edge.lit { opacity: 0.94; }
  .gv-edge-label { pointer-events: none; transition: opacity 0.14s ease; }
  .gv-edge-label rect { fill: #0b111d; stroke-width: 1; rx: 4; ry: 4; }
  .gv-edge-label text {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    font-size: 9.5px; font-weight: 700; text-anchor: middle; dominant-baseline: central;
  }
  .gv-node { cursor: pointer; transition: opacity 0.14s ease; }
  .gv-node.dimmed { opacity: 0.16; cursor: pointer; }
  .gv-node.dimmed:hover { opacity: 0.62; }
  .gv-node .gv-card-bg {
    fill: #111a2b; stroke: #2a3b58; stroke-width: 1.25; rx: 8; ry: 8;
    transition: fill 0.12s ease, stroke 0.12s ease, stroke-width 0.12s ease;
  }
  .gv-node:hover .gv-card-bg { fill: #18253c; stroke: #60a5fa; stroke-width: 1.8; }
  .gv-node.focus-root .gv-card-bg { stroke-width: 1.9; }
  .gv-node.selected .gv-card-bg {
    fill: #1b2c48; stroke: #ffffff; stroke-width: 2.3;
    filter: drop-shadow(0 0 10px rgba(88,166,255,0.45));
  }
  .gv-node-badge {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    font-size: 9.5px; font-weight: 700; letter-spacing: 0.03em; pointer-events: none;
  }
  .gv-node-title {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    font-size: 11.5px; font-weight: 600; fill: #eef2f8; pointer-events: none;
  }
  .gv-node-sub {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    font-size: 10px; font-weight: 500; fill: #8b9bb4; pointer-events: none;
  }
  .gv-hud {
    position: absolute; top: 12px; left: 14px; z-index: 8;
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap; max-width: calc(100% - 250px);
    background: rgba(15,22,35,0.93); backdrop-filter: blur(8px);
    border: 1px solid #25334d; border-radius: 9px;
    padding: 7px 11px; font-size: 11.5px; color: #8b9bb4; pointer-events: auto;
  }
  .gv-hud.locked {
    background: rgba(16,30,56,0.97); border-color: #388bfd; color: #e6edf3;
    box-shadow: 0 8px 24px rgba(0,0,0,0.48);
  }
  .gv-hud-title { font-weight: 700; color: #e6edf3; font-size: 12px; }
  .gv-hud-sub { font-size: 11px; color: #94a3b8; }
  .gv-lock-badge {
    display: inline-flex; align-items: center; padding: 2px 7px; border-radius: 999px;
    font-size: 10px; font-weight: 800; letter-spacing: 0.05em;
    background: #1f6feb; color: #fff; flex-shrink: 0;
  }
  .gv-hud-btn {
    padding: 3px 9px; font-size: 11px; font-weight: 600; border-radius: 5px;
    background: #1b2840; border: 1px solid #364d73; color: #e6edf3; cursor: pointer;
  }
  .gv-hud-btn:hover { border-color: #58a6ff; background: #243757; color: #fff; }
  .gv-hud-btn.active { background: #1f6feb; border-color: #58a6ff; color: #fff; }
  .gv-hud-btn.unlock { border-color: rgba(239,68,68,0.55); color: #fca5a5; }
  .gv-hud-btn.unlock:hover { background: rgba(239,68,68,0.22); border-color: #ef4444; color: #fff; }
"""

GRAPH_VIEWER_JS = r"""
const SVG_NS = "http://www.w3.org/2000/svg";
function svgEl(tag, attrs) {
  const el = document.createElementNS(SVG_NS, tag);
  if (attrs) {
    Object.entries(attrs).forEach(([k, v]) => {
      if (v !== undefined && v !== null) el.setAttribute(k, String(v));
    });
  }
  return el;
}

/**
 * Universal End-to-End Path Traversal (shared by BOTH Single-Repo UI and Portfolio UI).
 * Clicking ANY node in ANY column illuminates ALL monotonic upstream paths back to col 0
 * AND ALL monotonic downstream paths to terminal columns — strictly cycle-safe.
 */
function computeFullPath(selectedId, nodeList, edgeList) {
  const litNodes = new Set();
  const litEdges = new Set();
  if (!selectedId) return { litNodes, litEdges };

  const byId = new Map();
  nodeList.forEach((n) => byId.set(n.id, n));
  const start = byId.get(selectedId);
  if (!start) return { litNodes, litEdges };

  litNodes.add(start.id);
  const colOf = (n) => (Number.isInteger(n.column) ? n.column : 0);

  // Build adjacency once
  const inc = new Map();
  nodeList.forEach((n) => inc.set(n.id, []));
  edgeList.forEach((e, idx) => {
    if (inc.has(e.source) && inc.has(e.target)) {
      inc.get(e.source).push({ edge: e, idx, otherId: e.target, dir: "out" });
      inc.get(e.target).push({ edge: e, idx, otherId: e.source, dir: "in" });
    }
  });

  // 1. Upstream walk: strictly to smaller column (or incoming edge within same column)
  const upSeen = new Set([start.id]);
  const upQ = [start];
  while (upQ.length) {
    const cur = upQ.shift();
    const cCol = colOf(cur);
    (inc.get(cur.id) || []).forEach((item) => {
      const nb = byId.get(item.otherId);
      if (!nb) return;
      const nCol = colOf(nb);
      const isUpstream = nCol < cCol || (nCol === cCol && item.dir === "in");
      if (isUpstream) {
        litEdges.add(item.idx);
        litNodes.add(nb.id);
        if (!upSeen.has(nb.id)) {
          upSeen.add(nb.id);
          upQ.push(nb);
        }
      }
    });
  }

  // 2. Downstream walk: strictly to larger column (or outgoing edge within same column)
  const dnSeen = new Set([start.id]);
  const dnQ = [start];
  while (dnQ.length) {
    const cur = dnQ.shift();
    const cCol = colOf(cur);
    (inc.get(cur.id) || []).forEach((item) => {
      const nb = byId.get(item.otherId);
      if (!nb) return;
      const nCol = colOf(nb);
      const isDownstream = nCol > cCol || (nCol === cCol && item.dir === "out");
      if (isDownstream) {
        litEdges.add(item.idx);
        litNodes.add(nb.id);
        if (!dnSeen.has(nb.id)) {
          dnSeen.add(nb.id);
          dnQ.push(nb);
        }
      }
    });
  }

  return { litNodes, litEdges };
}

/**
 * Compute one clean breadcrumb chain from col-0 origin to target for drawer display.
 */
function computeOriginBreadcrumb(targetId, nodeList, edgeList) {
  const byId = new Map();
  nodeList.forEach((n) => byId.set(n.id, n));
  const start = byId.get(targetId);
  if (!start) return [];
  const colOf = (n) => (Number.isInteger(n.column) ? n.column : 0);
  const chain = [start];
  const seen = new Set([start.id]);
  let cur = start;
  for (let step = 0; step < 10; step++) {
    if (cur.focus || colOf(cur) === 0) break;
    let best = null;
    for (const e of edgeList) {
      let cand = null;
      if (e.target === cur.id) cand = byId.get(e.source);
      else if (e.source === cur.id) cand = byId.get(e.target);
      if (!cand || seen.has(cand.id)) continue;
      if (colOf(cand) < colOf(cur) || (colOf(cand) === colOf(cur) && e.target === cur.id)) {
        if (!best || colOf(cand) < colOf(best)) best = cand;
      }
    }
    if (!best) break;
    seen.add(best.id);
    chain.push(best);
    cur = best;
  }
  return chain.reverse();
}

/**
 * Sugiyama-style barycenter layered layout (minimizes edge crossings cleanly).
 */
function computeSugiyamaLayout(nodeList, edgeList, opts) {
  const o = opts || {};
  const cardW = o.cardW || 216;
  const cardH = o.cardH || 58;
  const maxRows = o.maxRows || 8;
  const subGapX = cardW + 34;
  const colGapX = o.colGapX || 136;
  const rowGapY = cardH + 22;

  const cols = new Map();
  nodeList.forEach((n) => {
    const c = Number.isInteger(n.column) ? n.column : 0;
    if (!cols.has(c)) cols.set(c, []);
    cols.get(c).push(n);
  });
  const colKeys = Array.from(cols.keys()).sort((a, b) => a - b);

  // Precompute neighbor links for barycenter ordering
  const neighbors = new Map();
  nodeList.forEach((n) => neighbors.set(n.id, []));
  edgeList.forEach((e) => {
    if (neighbors.has(e.source) && neighbors.has(e.target)) {
      neighbors.get(e.source).push(e.target);
      neighbors.get(e.target).push(e.source);
    }
  });

  const placedY = new Map();
  const colMeta = [];
  let cursorX = 0;

  colKeys.forEach((ck, colIdx) => {
    const list = cols.get(ck);
    if (colIdx === 0) {
      list.sort((a, b) => (b.focus ? 1 : 0) - (a.focus ? 1 : 0) || String(a.title || "").localeCompare(String(b.title || "")));
    } else {
      // Sort by average Y of already-placed upstream neighbors (barycenter heuristic)
      const bary = new Map();
      list.forEach((n) => {
        const ys = (neighbors.get(n.id) || []).filter((id) => placedY.has(id)).map((id) => placedY.get(id));
        bary.set(n.id, ys.length ? ys.reduce((a, b) => a + b, 0) / ys.length : 1e9);
      });
      list.sort((a, b) => {
        const da = bary.get(a.id), db = bary.get(b.id);
        if (Math.abs(da - db) > 1) return da - db;
        return (b.focus ? 1 : 0) - (a.focus ? 1 : 0) || String(a.title || "").localeCompare(String(b.title || ""));
      });
    }

    const subCols = Math.max(1, Math.ceil(list.length / maxRows));
    const perSub = Math.ceil(list.length / subCols);
    const groupW = (subCols - 1) * subGapX + cardW;
    const groupStartX = cursorX + cardW / 2;
    const heading = o.colHeadingFn ? o.colHeadingFn(ck, list) : "";
    colMeta.push({ col: ck, cx: cursorX + groupW / 2, label: heading });

    list.forEach((n, idx) => {
      const sc = Math.floor(idx / perSub);
      const row = idx % perSub;
      const rowsInSub = Math.min(perSub, list.length - sc * perSub);
      const totalH = (rowsInSub - 1) * rowGapY;
      n.x = groupStartX + sc * subGapX;
      n.y = row * rowGapY - totalH / 2;
      placedY.set(n.id, n.y);
    });
    cursorX += groupW + colGapX;
  });

  if (nodeList.length) {
    let minX = Infinity, maxX = -Infinity;
    nodeList.forEach((n) => { minX = Math.min(minX, n.x); maxX = Math.max(maxX, n.x); });
    const mid = (minX + maxX) / 2;
    nodeList.forEach((n) => { n.x -= mid; });
    colMeta.forEach((m) => { m.cx -= mid; });
  }
  return colMeta;
}

/**
 * Deterministic cooled Force layout (converges cleanly with zero overlap jitters).
 */
function computeForceLayout(nodeList, edgeList, opts) {
  const o = opts || {};
  const cardW = o.cardW || 216;
  const cardH = o.cardH || 58;
  // Seed from Sugiyama positions so force layout starts untangled!
  computeSugiyamaLayout(nodeList, edgeList, o);
  const byId = new Map();
  nodeList.forEach((n) => { byId.set(n.id, n); n.vx = 0; n.vy = 0; });
  const pairs = edgeList.map((e) => [byId.get(e.source), byId.get(e.target)]).filter(([a, b]) => a && b);

  let alpha = 1.0;
  for (let iter = 0; iter < 160; iter++) {
    for (let i = 0; i < nodeList.length; i++) {
      for (let j = i + 1; j < nodeList.length; j++) {
        const a = nodeList[i], b = nodeList[j];
        const dx = b.x - a.x, dy = b.y - a.y;
        const dist = Math.hypot(dx, dy) || 1;
        const minW = cardW + 32, minH = cardH + 26;
        if (Math.abs(dx) < minW && Math.abs(dy) < minH) {
          const push = 16 * alpha;
          const nx = dx / dist, ny = dy / dist;
          a.vx -= nx * push; a.vy -= ny * push;
          b.vx += nx * push; b.vy += ny * push;
        }
        const rep = 22000 / (dist * dist) * alpha;
        const fx = (dx / dist) * rep, fy = (dy / dist) * rep;
        a.vx -= fx; a.vy -= fy; b.vx += fx; b.vy += fy;
      }
    }
    pairs.forEach(([a, b]) => {
      const dx = b.x - a.x, dy = b.y - a.y;
      const dist = Math.hypot(dx, dy) || 1;
      const f = (dist - 290) * 0.03 * alpha;
      const fx = (dx / dist) * f, fy = (dy / dist) * f;
      a.vx += fx; a.vy += fy; b.vx -= fx; b.vy -= fy;
    });
    nodeList.forEach((n) => {
      n.vx = (n.vx - n.x * 0.004 * alpha) * 0.72;
      n.vy = (n.vy - n.y * 0.004 * alpha) * 0.72;
      n.x += n.vx; n.y += n.vy;
    });
    alpha *= 0.975;
  }
  return [];
}

class ContriberossGraphViewer {
  constructor(stageEl, options) {
    this.stageEl = stageEl;
    this.opts = Object.assign({
      cardW: 216,
      cardH: 58,
      colGapX: 136,
      maxRows: 8,
      padTop: 88,
      padBottom: 60,
      padX: 60,
      colHeadingFn: null,
      onSelect: null,
      onUnlock: null,
    }, options || {});

    this.state = {
      layout: "layered", // "layered" | "force"
      selectedId: null,
      isolated: false,
      bannerTitle: "",
      bannerSub: "",
      tx: 0,
      ty: 0,
      scale: 1,
    };

    this.nodes = [];
    this.edges = [];
    this.visNodes = [];
    this.nodeById = new Map();
    this.colMeta = [];
    this.domColHeaders = new Map();
    this.domNodes = new Map();
    this.domEdges = [];
    this.domLabels = [];
    this._drag = null;
    this._pan = null;
    this._dimClick = null;

    this._initDom();
    this._bindEvents();
  }

  _initDom() {
    this.stageEl.classList.add("gv-root");
    this.svg = svgEl("svg", { class: "gv-svg", role: "img", "aria-label": "Interactive Relate Graph" });

    const defs = svgEl("defs");
    const mkArrow = (id, color) => {
      const m = svgEl("marker", {
        id, viewBox: "0 0 10 10", refX: "9", refY: "5",
        markerWidth: "6", markerHeight: "6", orient: "auto-start-reverse",
      });
      m.appendChild(svgEl("path", { d: "M 0 1 L 10 5 L 0 9 z", fill: color }));
      return m;
    };
    defs.appendChild(mkArrow("gv-arr-default", "#5b77a3"));
    defs.appendChild(mkArrow("gv-arr-purple", "#a855f7"));
    defs.appendChild(mkArrow("gv-arr-green", "#10b981"));
    defs.appendChild(mkArrow("gv-arr-red", "#ef4444"));
    this.svg.appendChild(defs);

    this.viewport = svgEl("g", { class: "gv-viewport" });
    this.layerHeaders = svgEl("g", { class: "gv-layer-headers" });
    this.layerEdges = svgEl("g", { class: "gv-layer-edges" });
    this.layerNodes = svgEl("g", { class: "gv-layer-nodes" });
    this.layerLabels = svgEl("g", { class: "gv-layer-edge-labels" });
    this.viewport.appendChild(this.layerHeaders);
    this.viewport.appendChild(this.layerEdges);
    this.viewport.appendChild(this.layerNodes);
    this.viewport.appendChild(this.layerLabels);
    this.svg.appendChild(this.viewport);

    this.stageEl.insertBefore(this.svg, this.stageEl.firstChild);

    this.hud = document.createElement("div");
    this.hud.className = "gv-hud";
    this.stageEl.appendChild(this.hud);
  }

  _bindEvents() {
    this.svg.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0) return;
      const nodeG = ev.target.closest ? ev.target.closest(".gv-node") : null;
      if (nodeG && !nodeG.classList.contains("dimmed")) {
        const nid = nodeG.dataset.id;
        const n = this.nodeById.get(nid);
        if (!n) return;
        const pt = this._clientToWorld(ev.clientX, ev.clientY);
        this._drag = {
          node: n,
          startX: ev.clientX,
          startY: ev.clientY,
          offX: n.x - pt.x,
          offY: n.y - pt.y,
          moved: false,
        };
        try { this.svg.setPointerCapture(ev.pointerId); } catch (_) {}
      } else {
        // Clicking a dimmed node switches the lock directly without requiring Unlock first;
        // dragging starting on a dimmed node pans the whole graph cleanly instead of moving dimmed cards.
        this._dimClick = (nodeG && nodeG.classList.contains("dimmed"))
          ? { id: nodeG.dataset.id, startX: ev.clientX, startY: ev.clientY }
          : null;
        this._pan = { startX: ev.clientX, startY: ev.clientY, origTx: this.state.tx, origTy: this.state.ty, moved: false };
        this.svg.classList.add("panning");
        try { this.svg.setPointerCapture(ev.pointerId); } catch (_) {}
      }
    });

    this.svg.addEventListener("pointermove", (ev) => {
      if (this._drag) {
        const dist = Math.hypot(ev.clientX - this._drag.startX, ev.clientY - this._drag.startY);
        if (!this._drag.moved && dist > 5) this._drag.moved = true;
        if (this._drag.moved) {
          const pt = this._clientToWorld(ev.clientX, ev.clientY);
          this._drag.node.x = pt.x + this._drag.offX;
          this._drag.node.y = pt.y + this._drag.offY;
          this._updateNodePosition(this._drag.node);
          this._updateAllEdgeGeometries();
          this._updateColumnHeaders();
        }
      } else if (this._pan) {
        const dx = ev.clientX - this._pan.startX;
        const dy = ev.clientY - this._pan.startY;
        if (Math.hypot(dx, dy) > 5) {
          this._pan.moved = true;
          this._dimClick = null;
        }
        this.state.tx = this._pan.origTx + dx;
        this.state.ty = this._pan.origTy + dy;
        this._applyTransform();
      }
    });

    const endPointer = () => {
      if (this._drag) {
        const d = this._drag;
        this._drag = null;
        if (!d.moved) {
          this.selectNode(d.node.id, { fit: false });
        }
      }
      if (this._pan) {
        const dc = this._dimClick;
        this._dimClick = null;
        this._pan = null;
        this.svg.classList.remove("panning");
        if (dc && dc.id) {
          this.selectNode(dc.id, { fit: false });
        }
      }
    };
    this.svg.addEventListener("pointerup", endPointer);
    this.svg.addEventListener("pointercancel", endPointer);

    this.svg.addEventListener("dblclick", (ev) => {
      const nodeG = ev.target.closest ? ev.target.closest(".gv-node") : null;
      if (!nodeG && this.state.selectedId) {
        this.unlock();
      }
    });

    this.svg.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      const rect = this.svg.getBoundingClientRect();
      const mx = ev.clientX - rect.left;
      const my = ev.clientY - rect.top;
      const factor = ev.deltaY < 0 ? 1.12 : 0.89;
      const ns = Math.max(0.22, Math.min(2.6, this.state.scale * factor));
      this.state.tx = mx - (mx - this.state.tx) * (ns / this.state.scale);
      this.state.ty = my - (my - this.state.ty) * (ns / this.state.scale);
      this.state.scale = ns;
      this._applyTransform();
    }, { passive: false });

    window.addEventListener("keydown", (ev) => {
      if (document.activeElement && (document.activeElement.tagName === "INPUT" || document.activeElement.tagName === "TEXTAREA")) return;
      if (ev.key === "+" || ev.key === "=") this.zoomBy(1.2);
      else if (ev.key === "-") this.zoomBy(0.83);
      else if (ev.key === "0") this.fitToView();
      else if (ev.key === "Escape" && this.state.selectedId) this.unlock();
    });

    window.addEventListener("resize", () => this.fitToView());
  }

  _clientToWorld(cx, cy) {
    const rect = this.svg.getBoundingClientRect();
    return {
      x: (cx - rect.left - this.state.tx) / this.state.scale,
      y: (cy - rect.top - this.state.ty) / this.state.scale,
    };
  }

  _applyTransform() {
    this.viewport.setAttribute("transform", "translate(" + this.state.tx.toFixed(1) + "," + this.state.ty.toFixed(1) + ") scale(" + this.state.scale.toFixed(4) + ")");
  }

  setBanner(title, sub) {
    if (title !== undefined) this.state.bannerTitle = title;
    if (sub !== undefined) this.state.bannerSub = sub;
    this._renderHud();
  }

  setData(rawNodes, rawEdges, opts) {
    const o = opts || {};
    this.state.selectedId = null;
    this.state.isolated = false;
    if (o.bannerTitle !== undefined) this.state.bannerTitle = o.bannerTitle;
    if (o.bannerSub !== undefined) this.state.bannerSub = o.bannerSub;

    this.nodes = (rawNodes || []).map((n) => Object.assign({}, n, { x: 0, y: 0 }));
    this.nodeById = new Map(this.nodes.map((n) => [n.id, n]));
    this.edges = (rawEdges || []).filter((e) => this.nodeById.has(e.source) && this.nodeById.has(e.target)).map((e) => Object.assign({}, e));

    this._layoutAndRender();
    this.fitToView();
    if (this.opts.onUnlock) this.opts.onUnlock();
  }

  setLayout(mode) {
    if (this.state.layout === mode && !this.state.isolated) return;
    this.state.layout = mode;
    this.state.isolated = false;
    this._layoutAndRender();
    this.fitToView();
  }

  selectNode(nodeId, opts) {
    const o = opts || {};
    const target = this.nodeById.get(nodeId);
    if (!target) return false;
    this.state.selectedId = target.id;
    if (this.state.isolated) {
      this._layoutAndRender();
      this.fitLockedPath();
    } else {
      this._applySelectionStyles();
      if (o.fit) this.fitLockedPath();
    }
    this._renderHud();
    if (this.opts.onSelect) {
      const path = computeOriginBreadcrumb(target.id, this.nodes, this.edges);
      const { litNodes, litEdges } = computeFullPath(target.id, this.nodes, this.edges);
      this.opts.onSelect(target, { path, litNodes, litEdges });
    }
    return true;
  }

  toggleIsolate() {
    if (!this.state.selectedId) return;
    this.state.isolated = !this.state.isolated;
    this._layoutAndRender();
    if (this.state.isolated) this.fitLockedPath();
    else this.fitToView();
  }

  unlock() {
    const wasIso = this.state.isolated;
    this.state.selectedId = null;
    this.state.isolated = false;
    if (wasIso) {
      this._layoutAndRender();
      this.fitToView();
    } else {
      this._applySelectionStyles();
      this._renderHud();
    }
    if (this.opts.onUnlock) this.opts.onUnlock();
  }

  zoomBy(factor) {
    const rect = this.svg.getBoundingClientRect();
    const cx = rect.width / 2, cy = rect.height / 2;
    const ns = Math.max(0.22, Math.min(2.6, this.state.scale * factor));
    this.state.tx = cx - (cx - this.state.tx) * (ns / this.state.scale);
    this.state.ty = cy - (cy - this.state.ty) * (ns / this.state.scale);
    this.state.scale = ns;
    this._applyTransform();
  }

  fitNodes(subset, opts) {
    const o = opts || {};
    const list = (subset && subset.length) ? subset : this.nodes;
    const rect = this.svg.getBoundingClientRect();
    const w = rect.width || 900, h = rect.height || 600;
    if (!list.length) {
      this.state.scale = 1; this.state.tx = w / 2; this.state.ty = h / 2;
      this._applyTransform();
      return;
    }
    const cw = this.opts.cardW, ch = this.opts.cardH;
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    list.forEach((n) => {
      minX = Math.min(minX, n.x - cw / 2);
      maxX = Math.max(maxX, n.x + cw / 2);
      minY = Math.min(minY, n.y - ch / 2 - 28);
      maxY = Math.max(maxY, n.y + ch / 2);
    });
    const availW = Math.max(220, w - this.opts.padX * 2);
    const availH = Math.max(180, h - this.opts.padTop - this.opts.padBottom);
    const bw = Math.max(240, maxX - minX);
    const bh = Math.max(150, maxY - minY);
    this.state.scale = Math.max(0.26, Math.min(1.12, Math.min(availW / bw, availH / bh)));
    this.state.tx = w / 2 - ((minX + maxX) / 2) * this.state.scale;
    if (o.alignTop) {
      // Frame isolated paths cleanly right beneath the top LOCKED HUD bar
      this.state.ty = this.opts.padTop + 14 - minY * this.state.scale;
    } else {
      this.state.ty = this.opts.padTop + availH / 2 - ((minY + maxY) / 2) * this.state.scale;
    }
    this._applyTransform();
  }

  fitToView() {
    if (this.state.isolated && this.state.selectedId) {
      this.fitLockedPath();
    } else {
      this.fitNodes(this.nodes);
    }
  }

  fitLockedPath() {
    if (!this.state.selectedId) { this.fitNodes(this.nodes); return; }
    const { litNodes } = computeFullPath(this.state.selectedId, this.nodes, this.edges);
    const sub = this.nodes.filter((n) => litNodes.has(n.id));
    this.fitNodes(sub.length ? sub : this.nodes, { alignTop: !!this.state.isolated });
  }

  _activeSubset() {
    if (this.state.isolated && this.state.selectedId) {
      const { litNodes, litEdges } = computeFullPath(this.state.selectedId, this.nodes, this.edges);
      return {
        nodes: this.nodes.filter((n) => litNodes.has(n.id)),
        edges: this.edges.filter((_, idx) => litEdges.has(idx)),
      };
    }
    return { nodes: this.nodes, edges: this.edges };
  }

  _layoutAndRender() {
    const active = this._activeSubset();
    if (this.state.isolated || this.state.layout === "layered") {
      this.colMeta = computeSugiyamaLayout(active.nodes, active.edges, this.opts);
    } else {
      this.colMeta = computeForceLayout(active.nodes, active.edges, this.opts);
    }
    this._renderSvg(active.nodes, active.edges);
    this._applySelectionStyles();
    this._renderHud();
  }

  _edgeStroke(e) {
    if (e.accent) return e.accent;
    if (e.type === "APPROVED" || e.type === "TESTS") return "#10b981";
    if (e.type === "MERGED") return "#a855f7";
    if (e.type === "REPORTED" || String(e.type || "").startsWith("+")) return "#ef4444";
    return "#5b77a3";
  }

  _edgeMarker(color) {
    if (color === "#10b981") return "url(#gv-arr-green)";
    if (color === "#a855f7") return "url(#gv-arr-purple)";
    if (color === "#ef4444") return "url(#gv-arr-red)";
    return "url(#gv-arr-default)";
  }

  _renderSvg(visNodes, visEdges) {
    this.layerHeaders.textContent = "";
    this.layerEdges.textContent = "";
    this.layerNodes.textContent = "";
    this.layerLabels.textContent = "";
    this.visNodes = visNodes;
    this.domColHeaders.clear();
    this.domNodes.clear();
    this.domEdges = [];
    this.domLabels = [];

    const cw = this.opts.cardW, ch = this.opts.cardH;

    // 1. Column headings (bound to live column card geometry so they move together on drag)
    if (this.colMeta.length && visNodes.length) {
      let topY = Infinity;
      visNodes.forEach((n) => { topY = Math.min(topY, n.y - ch / 2); });
      const headerY = topY - 18;
      this.colMeta.forEach((m) => {
        if (!m.label) return;
        const colNodes = visNodes.filter((n) => (Number.isInteger(n.column) ? n.column : 0) === m.col);
        let colMinY = topY;
        if (colNodes.length) {
          colMinY = Math.min(...colNodes.map((n) => n.y - ch / 2));
        }
        const t = svgEl("text", { class: "gv-col-header", x: m.cx, y: headerY });
        t.textContent = m.label;
        this.layerHeaders.appendChild(t);
        this.domColHeaders.set(m.col, { el: t, offsetY: headerY - colMinY });
      });
    }

    // 2. Edges & Edge Labels
    const visEdgeMap = new Map();
    this.edges.forEach((e, idx) => visEdgeMap.set(e, idx));

    visEdges.forEach((e) => {
      const origIdx = visEdgeMap.get(e);
      const color = this._edgeStroke(e);
      const path = svgEl("path", {
        class: "gv-edge",
        stroke: color,
        "stroke-width": "1.6",
        "marker-end": this._edgeMarker(color),
      });
      this.layerEdges.appendChild(path);

      const lblG = svgEl("g", { class: "gv-edge-label" });
      const lblTxt = String(e.type || "");
      const tw = Math.max(36, lblTxt.length * 6.2 + 12);
      const rect = svgEl("rect", { x: -tw / 2, y: -9, width: tw, height: 18, stroke: color });
      const text = svgEl("text", { fill: color === "#5b77a3" ? "#dce6f5" : color });
      text.textContent = lblTxt;
      lblG.appendChild(rect);
      lblG.appendChild(text);
      this.layerLabels.appendChild(lblG);

      this.domEdges.push({ edge: e, origIdx, el: path });
      this.domLabels.push({ edge: e, origIdx, el: lblG });
    });

    // 3. Nodes
    visNodes.forEach((n) => {
      const g = svgEl("g", { class: "gv-node" + (n.focus ? " focus-root" : "") });
      g.dataset.id = n.id;

      const bg = svgEl("rect", { class: "gv-card-bg", x: -cw / 2, y: -ch / 2, width: cw, height: ch });
      if (n.focus && n.accent) bg.setAttribute("stroke", n.accent);
      g.appendChild(bg);

      const stripe = svgEl("rect", {
        x: -cw / 2, y: -ch / 2, width: 5, height: ch, rx: 3, ry: 3,
        fill: n.accent || "#58a6ff",
      });
      g.appendChild(stripe);

      const badge = svgEl("text", {
        class: "gv-node-badge", x: -cw / 2 + 13, y: -ch / 2 + 16,
        fill: n.accent || "#58a6ff",
      });
      badge.textContent = String(n.badge || n.label || "").slice(0, 28);
      g.appendChild(badge);

      const title = svgEl("text", { class: "gv-node-title", x: -cw / 2 + 13, y: -ch / 2 + 34 });
      const rawT = String(n.title || "");
      title.textContent = rawT.length > 26 ? rawT.slice(0, 24) + "…" : rawT;
      g.appendChild(title);

      if (n.subtitle) {
        const sub = svgEl("text", { class: "gv-node-sub", x: -cw / 2 + 13, y: -ch / 2 + 49 });
        const rawS = String(n.subtitle);
        sub.textContent = rawS.length > 32 ? rawS.slice(0, 30) + "…" : rawS;
        g.appendChild(sub);
      }

      const tip = svgEl("title");
      tip.textContent = (n.badge ? n.badge + " — " : "") + (n.title || "") + (n.subtitle ? " (" + n.subtitle + ")" : "");
      g.appendChild(tip);

      this.layerNodes.appendChild(g);
      this.domNodes.set(n.id, g);
      this._updateNodePosition(n);
    });

    this._updateAllEdgeGeometries();
  }

  _updateNodePosition(n) {
    const g = this.domNodes.get(n.id);
    if (g) g.setAttribute("transform", "translate(" + n.x.toFixed(1) + "," + n.y.toFixed(1) + ")");
  }

  _updateColumnHeaders() {
    if (!this.domColHeaders.size || !this.visNodes.length) return;
    const ch = this.opts.cardH;
    const byCol = new Map();
    this.visNodes.forEach((n) => {
      const c = Number.isInteger(n.column) ? n.column : 0;
      if (!byCol.has(c)) byCol.set(c, []);
      byCol.get(c).push(n);
    });
    this.domColHeaders.forEach((entry, col) => {
      const list = byCol.get(col);
      if (!list || !list.length) return;
      let minX = Infinity, maxX = -Infinity, minY = Infinity;
      list.forEach((n) => {
        minX = Math.min(minX, n.x);
        maxX = Math.max(maxX, n.x);
        minY = Math.min(minY, n.y - ch / 2);
      });
      entry.el.setAttribute("x", ((minX + maxX) / 2).toFixed(1));
      entry.el.setAttribute("y", (minY + entry.offsetY).toFixed(1));
    });
  }

  _updateAllEdgeGeometries() {
    const cw = this.opts.cardW;
    const midCounts = new Map();
    this.domEdges.forEach((item, i) => {
      const a = this.nodeById.get(item.edge.source);
      const b = this.nodeById.get(item.edge.target);
      if (!a || !b) return;
      const sx = a.x + (b.x >= a.x ? cw / 2 : -cw / 2);
      const sy = a.y;
      const tx = b.x + (b.x >= a.x ? -cw / 2 : cw / 2);
      const ty = b.y;
      const midX = (sx + tx) / 2;
      const d = "M " + sx.toFixed(1) + " " + sy.toFixed(1) +
        " C " + midX.toFixed(1) + " " + sy.toFixed(1) + ", " +
        midX.toFixed(1) + " " + ty.toFixed(1) + ", " +
        tx.toFixed(1) + " " + ty.toFixed(1);
      item.el.setAttribute("d", d);

      // Stagger edge label pills cleanly if multiple edges share the same midpoint
      const key = Math.round(midX / 24) + ":" + Math.round(((sy + ty) / 2) / 18);
      const slot = midCounts.get(key) || 0;
      midCounts.set(key, slot + 1);
      const offsetY = slot === 0 ? 0 : (slot % 2 === 1 ? -18 * Math.ceil(slot / 2) : 18 * Math.ceil(slot / 2));
      const lbl = this.domLabels[i];
      if (lbl) {
        lbl.el.setAttribute("transform", "translate(" + midX.toFixed(1) + "," + (((sy + ty) / 2) + offsetY).toFixed(1) + ")");
      }
    });
  }

  _applySelectionStyles() {
    const selId = this.state.selectedId;
    const { litNodes, litEdges } = computeFullPath(selId, this.nodes, this.edges);
    const hasSel = !!selId;

    this.domNodes.forEach((g, id) => {
      const isLit = !hasSel || litNodes.has(id);
      g.classList.toggle("dimmed", hasSel && !isLit);
      g.classList.toggle("selected", id === selId);
    });

    const showAllLabels = !hasSel && this.domEdges.length <= 20;
    this.domEdges.forEach((item, i) => {
      const isLit = !hasSel || litEdges.has(item.origIdx);
      item.el.classList.toggle("dimmed", hasSel && !isLit);
      item.el.classList.toggle("lit", hasSel && isLit);
      item.el.setAttribute("stroke-width", (hasSel && isLit) ? "2.4" : "1.4");
      const lbl = this.domLabels[i];
      if (lbl) {
        lbl.el.style.display = (hasSel ? isLit : showAllLabels) ? "" : "none";
      }
    });
  }

  _renderHud() {
    const hud = this.hud;
    hud.textContent = "";
    const selNode = this.state.selectedId ? this.nodeById.get(this.state.selectedId) : null;

    if (selNode) {
      hud.classList.add("locked");
      const badge = document.createElement("span");
      badge.className = "gv-lock-badge";
      badge.textContent = "LOCKED";
      hud.appendChild(badge);

      const ttl = document.createElement("span");
      ttl.className = "gv-hud-title";
      ttl.textContent = String(selNode.title || "").slice(0, 34);
      hud.appendChild(ttl);

      const isoBtn = document.createElement("button");
      isoBtn.type = "button";
      isoBtn.className = "gv-hud-btn" + (this.state.isolated ? " active" : "");
      isoBtn.textContent = this.state.isolated ? "Isolated ✓" : "Isolate Path";
      isoBtn.title = "Hide unrelated cards and center only this path";
      isoBtn.addEventListener("click", (ev) => { ev.stopPropagation(); this.toggleIsolate(); });
      hud.appendChild(isoBtn);

      const fitBtn = document.createElement("button");
      fitBtn.type = "button";
      fitBtn.className = "gv-hud-btn";
      fitBtn.textContent = "Fit Path";
      fitBtn.title = "Zoom to frame the full highlighted path";
      fitBtn.addEventListener("click", (ev) => { ev.stopPropagation(); this.fitLockedPath(); });
      hud.appendChild(fitBtn);

      const unBtn = document.createElement("button");
      unBtn.type = "button";
      unBtn.className = "gv-hud-btn unlock";
      unBtn.textContent = "Unlock ×";
      unBtn.title = "Unlock path (Esc)";
      unBtn.addEventListener("click", (ev) => { ev.stopPropagation(); this.unlock(); });
      hud.appendChild(unBtn);
    } else {
      hud.classList.remove("locked");
      if (this.state.bannerTitle) {
        const t = document.createElement("span");
        t.className = "gv-hud-title";
        t.textContent = this.state.bannerTitle;
        hud.appendChild(t);
      }
      const s = document.createElement("span");
      s.className = "gv-hud-sub";
      s.textContent = this.state.bannerSub || (this.nodes.length + " nodes · " + this.edges.length + " edges · Click any card to lock or switch directly · Drag background to pan");
      hud.appendChild(s);
    }
  }
}
"""
