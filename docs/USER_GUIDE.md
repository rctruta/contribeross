# `contribeross` User Guide

A 5-minute manual for exploring any open-source repository's connected graph with **Relate by Neo4j** — before you branch, before you review, and before you triage security scanner findings.

---

## 1. Launch the Explorer (30 Seconds)

Point `contribeross ui` at any `.rl` file — or an entire folder of `.rl` snapshots:

```bash
uv run contribeross ui examples/
```

Open **`http://127.0.0.1:8765`** in your browser. Use the **top-left dropdown** to switch between the bundled **frozen historical demo snapshots** (captured Dec 2026 for offline exploration — the header snapshot pill explicitly flags them as point-in-time snapshots, independent of live GitHub state; pass `contribeross ui <owner>/<repo>` for live repositories):
- **`apache/datafusion`** — Historical demo snapshot showing PR collisions (`#27560`), Apache `governance.md` Committers/PMC members, dead-code scripts, and overlaid **`ai-sec-gate` security findings**.
- **`datafusion-contrib/datafusion-variant`** — Historical demo snapshot showing PR conflict playbooks (`#226`, `#227` against draft PRs `#211`, `#225`, `#194`).
- **`rctruta/contribeross`** — Self-ingested historical snapshot of this repository.

---

## 2. How the Screen Is Organized

```
┌─────────────────────────────────────────────────────────────────────────┐
│  Header: [Repo Switcher]  [Nodes · Edges]          [Relate ms] [Verdict]│
├─────────────────────────────────────────────────────────────────────────┤
│  Search Bar: [Issue or PR #] [File path] [Topic search] [Run] [Reset]   │
│  Quick Views: 1-click presets discovered dynamically from the .rl graph │
├──────────────────────────────────────────────┬──────────────────────────┤
│                                              │  Tabs:                   │
│         Interactive Relate Graph             │  Preflight | My PRs |    │
│   • Layered (default, zero overlap)          │  Hotspots | Security |   │
│   • Force (settled physics) · Fit · + / -    │  Triage | Cypher         │
│   • Hover any card to spotlight neighbors    │                          │
│   • Click any card -> inline Node Drawer     │  Actionable details &    │
│                                              │  1-click copy buttons    │
└──────────────────────────────────────────────┴──────────────────────────┘
```

### Canvas Tips
- **Layered mode (default):** Organizes nodes left-to-right into semantic columns (`Person → Issue / Your PR → Files → Conflicting PRs / Workflows / Tests → Authors`) so labels never overlap and nothing wobbles.
- **Force mode:** Click **`Force`** (top-right of canvas) for an organic layout that smoothly cools to rest; click **`Fit`** to re-center at any time.
- **Full-Path Hover Spotlight:** Move your mouse over (or click) any card to highlight its direct neighbors **plus every shortest path connecting it back to the focused target node** (e.g., all parallel shared files between a conflicting PR and your PR, or the full chain from a hidden Committer back to the target file).
- **Click any card:** Opens the inline **Node Drawer** at the top of the right panel with clickable neighbor links and a 1-click **`Run Preflight`** / **`Focus Conflicts`** / **`Open on GitHub ↗`** button.

---

## 3. The Six Right-Panel Tabs (What Each Question Answers)

### 1. `Preflight` — *"Is it safe to edit this Issue, PR, or File?"*
Type an Issue/PR number (`#28008`, `175`, or a GitHub URL), a File path (`.github/workflows/extended.yml`), or a topic query in the top bar and press **Enter**.
- **Verdict banner:** `STOP — ACTIVE COLLISION`, `STOP — PROBABLE DEAD CODE`, `CAUTION — HIGH BLAST RADIUS`, or `CLEAR — READY TO BRANCH`.
- **1. Conflict & Duplicate Playbook:** Classifies overlapping PRs as `HIGH` / `MEDIUM` / `LOW` risk using Relate `draft`, review status, and exact `+adds/-dels` churn, with plain-English recommendations, **`Focus Conflict Graph`**, **`View Diff on GitHub ↗`**, **`Copy gh pr diff`**, and **`Copy PR Comment`**.
- **2. Governance-Aware Reviewers:** Joins `CODEOWNERS` + PR review history with `GOVERNANCE.md`, flagging **`HIDDEN GOVERNANCE ROLE`** whenever GitHub reports `CONTRIBUTOR` for an official Committer/PMC member.
- **3. Blast Radius, Callers, Tests & Dead Code:** Shows calling GitHub Actions workflows, inbound imports/Sphinx extensions, covering test files (`TESTS`), git co-changed siblings, and missing-workflow dead-code alerts.
- **4. Relate `SHORTEST 1` Lineage:** Exact hop counts connecting issues, PRs, files, and committers.

### 2. `My PRs` — *"Where are my PRs, and is anyone colliding with them?"*
Click a contributor chip or type any GitHub handle (`<github-handle>`) and press **Enter**:
- Lists all authored `OPEN` / `MERGED` PRs with live **`CLEAN — 0 CONFLICTS`** or **`N OVERLAP(S)`** badges.
- Click **`Focus Conflict Graph`** on any colliding PR to switch the canvas to a crisp 4-column conflict map (`Author → Your PR → Shared Files (+adds/-dels) → Conflicting PRs → Authors`).
- Lists **Adjacent Open Issues** mentioning files coupled to files you already touched.

### 3. `Hotspots` — *"Where are the repo-wide traps GitHub search hides?"*
One-click repo-wide Cypher sweep across four graph signals:
- **Merge-Conflict Magnets:** Files touched by `>= 2` open PRs simultaneously.
- **Dead-Code & Orphan Scripts:** Scripts referencing deleted workflows or with `0` inbound callers.
- **Hidden Governance Maintainers:** Official Committers/PMC members whose GitHub org membership is private.
- **Tightly Coupled Files:** Top git `CO_CHANGED_WITH` pairs.

### 4. `Security` — *"Which `ai-sec-gate` / SARIF findings are real vs. noise?"*
When you overlay scanner findings (`contribeross overlay-asg`), this tab joins every `(:SecurityFinding)-[:FOUND_IN]->(:File)` against open PRs, dead-code flags, and workflow reachability:
- **`ACTIONABLE` (green):** Reachable file with zero open colliding PRs.
- **`SKIP — OPEN PR` (red):** Already being fixed by an open PR (e.g. `CI-PERM-001` / `CI-INJECT-001` already covered by `apache/datafusion#27560`).
- **`SKIP — DEAD CODE` (amber):** Unreachable script or references a deleted workflow (e.g. `PY-ARCHIVE-001` on `download-python-wheels.py`).
- Click any **rule chip** (e.g. `CI-INJECT-001`, `PY-ARCHIVE-001`) to filter and plot that rule directly on the graph.

### 5. `Triage` — *"Which open issue is safest to pick right now?"*
Ranks all open issues `0–100` in ~2 ms, penalizing issues that already have open PRs, umbrella epics, or dead-code file targets. Click any row to run its live preflight.

### 6. `Cypher` — *"Let me query Relate directly."*
Execute any read-only Cypher 25 query directly against the embedded `.rl` database (mutations are blocked by `is_read_only_cypher`).

---

## 4. Ingesting Any GitHub Repository

```bash
# Remote-only (zero git clone needed; uses GITHUB_TOKEN or `gh auth token` if available)
uv run contribeross ingest duckdb/duckdb --max-prs 40 --max-issues 40 --out duckdb.rl

# Full code + workflow + AST + git co-change depth (recommended when you have a local clone)
uv run contribeross ingest apache/datafusion \
  --local-repo /path/to/datafusion \
  --focus .github/,docs/,dev/,ci/ \
  --max-prs 25 --max-issues 25 \
  --out datafusion.rl

# Overlay ai-sec-gate JSON or SARIF 2.1.0 findings onto the exact same .rl graph
ai-sec-gate check /path/to/datafusion --format json > /tmp/asg.json
uv run contribeross overlay-asg datafusion.rl /tmp/asg.json --only-known-files --exclude-rules RS-UNSAFE-001

# Launch the explorer on all your .rl files at once
uv run contribeross ui datafusion.rl duckdb.rl
```

---

## 5. Cross-Repo Contributor Graph Portfolio (`contribeross profile`)

Build a zero-CDN, shareable interactive HTML graph portfolio for any GitHub handle backed by a single Relate `.rl` database:

```bash
uvx contribeross profile <github-handle> --out portfolio.rl --html portfolio-graph.html
```

- All queries and searches run 100% locally inside the captured `.rl` property graph (zero live GitHub calls after ingest).
- Filter buttons (`All`, `Upstream OSS`, `Merged PRs + Reviewers`, `Own Projects`, `Packages & MCPs`) and search update both the graph canvas and right-hand narrative panel in lockstep.
- Clicking or hovering any Reviewer, Issue, or PR highlights **every parallel lineage path back to origin (`@author`)** plus its downstream branch.

---

## 6. Connecting AI Coding Agents (MCP)

`contribeross` exposes **13 read-only MCP tools** over embedded `relate-db`, and the exact same `.rl` file also works natively with Relate's own CLI & MCP server:

```bash
# Option A: contribeross domain MCP server (13 tools incl. preflight_work, security_triage, get_contributor_profile, get_portfolio_profile)
uv run contribeross mcp --db examples/apache-datafusion-demo.rl

# Option B: official Relate CLI / Bolt / MCP server on the exact same .rl file
relate query -d examples/apache-datafusion-demo.rl
relate serve --database examples/apache-datafusion-demo.rl --mcp 7475 --bolt 7687
```
```
