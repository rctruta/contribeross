# contribeross

<!-- mcp-name: io.github.rctruta/contribeross -->

[![CI](https://github.com/rctruta/contribeross/actions/workflows/ci.yml/badge.svg)](https://github.com/rctruta/contribeross/actions/workflows/ci.yml)
[![MCP smoke](https://github.com/rctruta/contribeross/actions/workflows/published_mcp.yml/badge.svg)](https://github.com/rctruta/contribeross/actions/workflows/published_mcp.yml)
[![Security Posture](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/sec-posture.json&cacheSeconds=300)](https://github.com/rctruta/contribeross/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/pypi.json&cacheSeconds=300)](https://pypi.org/project/contribeross/)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-official-7c3aed)](https://registry.modelcontextprotocol.io/v0/servers/io.github.rctruta%2Fcontribeross/versions/latest)
[![Release](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/release.json&cacheSeconds=300)](https://github.com/rctruta/contribeross/releases)
[![Pinned SHA](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/sha.json&cacheSeconds=300)](https://github.com/rctruta/contribeross/releases)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-green.svg)](LICENSE)
[![Docs: CC BY 4.0](https://img.shields.io/badge/Docs-CC_BY_4.0-8b5cf6.svg)](https://creativecommons.org/licenses/by/4.0/)
[![Powered by Relate](https://img.shields.io/badge/Graph-Relate_by_Neo4j-018bff.svg)](https://github.com/relatedb/relate)

Embedded OSS preflight and contributor provenance graph powered by [Relate by Neo4j](https://github.com/relatedb/relate) — catch colliding open PRs, dead code, hidden governance maintainers, and security scanner noise before writing code, or export verifiable cross-repo contributor portfolios from single portable `.rl` files.

---

## Use case

Open-source contributors and AI coding agents routinely waste maintainer review time when they inspect repositories with flat file search and disconnected GitHub API calls:
- **Duplicate PR collisions:** Starting work on a file or issue that an open PR is already modifying (or that someone already claimed in issue comments).
- **Dead-code traps:** Fixing static-analysis findings in scripts referencing deleted CI workflows or zero inbound callers.
- **Hidden governance authority:** Trusting GitHub's `authorAssociation: "CONTRIBUTOR"` when a reviewer's org membership is private, even though `GOVERNANCE.md` lists them as an official Committer or PMC member.
- **Unseen blast radius:** Modifying a small helper without tracing inbound Sphinx/CI workflows, AST imports, covering tests, or git co-change pairs.
- **Verifiable contributor provenance:** Connecting an engineer's upstream merged PRs, governance-verified reviewers, exact GitHub GraphQL metrics, and published PyPI/npm/MCP packages in one auditable graph rather than flat bullet lists.

The relationships that matter are multi-hop: `PullRequest -[:TOUCHES]-> File <-[:TOUCHES]- PullRequest`, `Person -[:GOVERNS]-> Repo`, `Workflow -[:CALLS_FILE]-> File <-[:FOUND_IN]- SecurityFinding`, `File -[:REFERENCES|TESTS|CO_CHANGED_WITH]-> File`, and `Person -[:CONTRIBUTED_TO]-> Repo -[:SHIPS]-> Artifact`.

---

## How it uses Relate

- **Mode:** `single file` (`.rl`)
- **Why this mode:**
  - **Zero-server portability & offline verification:** One `.rl` file ships in git (`examples/`), refreshes daily via GitHub Actions (`snapshots` branch), and opens in milliseconds with zero Docker, zero running server, and zero API keys required for querying.
  - **Safe concurrent read-only access:** CLI commands, the loopback Web Explorer (`contribeross ui`), the 13-tool FastMCP server (`contribeross mcp`), and the official native `relate` binary all read the exact same `.rl` file concurrently (`read_only=True`).
  - **Full Relate v1.6.0 query surface in-process:** Uses persistent `FULLTEXT INDEX`, `VECTOR INDEX` (`WITH [state]`, `SEARCH ... SCORE AS` + Reciprocal Rank Fusion over deterministic 256-dim embeddings), and Cypher 25 `SHORTEST 1` quantified path patterns directly inside `relate-db`.
- **What the graph models:**
  - **Nodes:** `Person`, `Repo`, `PullRequest`, `Issue`, `File`, `Workflow`, `SecurityFinding`, `Artifact` (`pypi | npm | mcp | crate | site`).
  - **Relationships:** `AUTHORED`, `REVIEWED`, `GOVERNS`, `OWNS_PATH`, `TOUCHES` (with hunk line ranges & churn), `CLOSES`, `MENTIONS`, `MENTIONS_FILE`, `CALLS_FILE`, `REFERENCES`, `TESTS`, `CO_CHANGED_WITH`, `FOUND_IN`, `CONTRIBUTED_TO`, `SHIPS`.

```mermaid
flowchart LR
    Person["Person\n(login, github_association)"]
    Repo["Repo\n(full_name, tier, exact GraphQL totals)"]
    Artifact["Artifact\n(pypi | npm | mcp | crate | site)"]
    Issue["Issue\n(number, state, fulltext + 256d vector)"]
    PR["PullRequest\n(number, state, fulltext + 256d vector)"]
    File["File\n(path, category, missing_workflow_ref)"]
    Workflow["Workflow\n(name, path, triggers)"]
    SecurityFinding["SecurityFinding\n(rule_id, severity, line)"]

    Person -- "GOVERNS (PMC / Committer)" --> Repo
    Person -- "CONTRIBUTED_TO" --> Repo
    Repo -- "SHIPS (canonical <=1/kind)" --> Artifact
    Person -- "OWNS_PATH (CODEOWNERS)" --> File
    Person -- "AUTHORED / REVIEWED" --> PR
    Person -- "AUTHORED" --> Issue
    PR -- "TOUCHES (hunks, +/-)" --> File
    PR -- "CLOSES / MENTIONS" --> Issue
    Issue -- "MENTIONS_FILE" --> File
    Workflow -- "CALLS_FILE" --> File
    SecurityFinding -- "FOUND_IN" --> File
    File -- "REFERENCES / TESTS / CO_CHANGED_WITH" --> File
```

---

## Setup and run

**Prerequisites:** Python `>= 3.11` and [`uv`](https://docs.astral.sh/uv/) (optional: `gh auth login` or `GITHUB_TOKEN` for higher GitHub API rate limits during live ingest).

### Option A — Zero-clone via `uvx` (PyPI)

```bash
# 1. Daily contributor pre-PR check (checks local git branch vs open PRs + post-branch merges on base)
uvx contribeross check                       # auto-detects upstream/origin repo + base branch
uvx contribeross check --refresh             # fast incremental delta refresh via (:Repo).ingested_at watermark
uvx contribeross check --ui                  # open the interactive graph focused on any conflict

# 2. Daily reviewer/maintainer PR check (green pass if 0 overlaps/merge-lag, or hunk risk table + --ui)
uvx contribeross check <owner>/<repo> <pr#>
uvx contribeross check <owner>/<repo> <pr#> --ui

# 3. Export a shareable Markdown checklist or JSON report (conflicts, dead code, security, triage)
uvx contribeross report <owner>/<repo> --out report.md

# 4. Launch the interactive OSS Preflight Explorer (includes Export .md / .json in header)
uvx contribeross ui --demo --open
uvx contribeross ui <owner>/<repo> --open

# 5. Generate a zero-CDN interactive Contributor Graph Portfolio for ANY GitHub handle
uvx contribeross profile <github-handle> --out portfolio.rl --html portfolio-graph.html
```

Or install persistently: `uv tool install contribeross`.

### Option B — Clone & Run Offline in 30 Seconds (Zero API Keys, Zero Network)

```bash
git clone https://github.com/rctruta/contribeross.git
cd contribeross
uv sync

# 1. Launch the live Web Explorer across all bundled .rl snapshots (Cmd/Ctrl+Click the printed URL, or pass --open)
uv run contribeross ui examples/ --open

# 2. Active Collision Radar -> catches real open PR #27560 touching .github/workflows/extended.yml
uv run contribeross preflight examples/apache-datafusion-demo.rl --file .github/workflows/extended.yml

# 3. Dead-Code Detector -> flags dev/release/download-python-wheels.py referencing deleted workflow "Python Release Build"
uv run contribeross preflight examples/apache-datafusion-demo.rl --file dev/release/download-python-wheels.py

# 4. Governance & Blast Radius -> surfaces Sphinx conf.py callers + hidden Committers from governance.md
uv run contribeross preflight examples/apache-datafusion-demo.rl --file docs/rustdoc_trim.py

# 5. Security Finding Graph Triage -> auto-eliminates 14/17 overlaid apache/datafusion findings in ~2 ms
uv run contribeross security-triage examples/apache-datafusion-demo.rl

# 6. Safe-to-Pick Open Issue Triage, Hotspots, Contributor Ego-Graph & Agent Context Briefs
uv run contribeross triage examples/apache-datafusion-demo.rl
uv run contribeross hotspots examples/apache-datafusion-demo.rl
uv run contribeross contributor examples/datafusion-variant.rl <github-handle>
uv run contribeross handoff examples/datafusion-variant.rl --contributor <github-handle>
```

---

## Where the data lives

Four real persistent single-file Relate `.rl` databases are committed directly in [`examples/`](examples/) so anyone can inspect and query them offline immediately:

| Persistent `.rl` Store | Contents |
| --- | --- |
| [`examples/apache-datafusion-demo.rl`](examples/apache-datafusion-demo.rl) | `apache/datafusion` open PR collisions (`#27560`), Apache `governance.md` Committers/PMC roles, Sphinx/workflow callers, dead-code flags, and 17 overlaid `ai-sec-gate` security findings |
| [`examples/datafusion-variant.rl`](examples/datafusion-variant.rl) | `datafusion-contrib/datafusion-variant` live PRs, hunk line-range overlaps, reviews, and issues |
| [`examples/contribeross-self.rl`](examples/contribeross-self.rl) | Self-ingested dogfood snapshot of `rctruta/contribeross` (Python AST, workflows, git co-change) |
| [`examples/rctruta-portfolio.rl`](examples/rctruta-portfolio.rl) | Cross-repo Contributor Graph Portfolio with batched GitHub GraphQL population metrics and canonical verified `(:Artifact)` packages ([live hosted HTML output](https://ramonactruta.com/graph/)) |

Additionally, [`.github/workflows/update-snapshots.yml`](.github/workflows/update-snapshots.yml) refreshes live snapshots daily at `06:00 UTC` onto the orphan `snapshots` branch so `uvx contribeross ui --demo` stays up to date without touching `main`.

> **Full visual walkthrough & UI manual:** [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md)

---

## Seven Relate Cypher Capabilities

| Capability | Relate Features Used | Real-World Failure Prevented |
| --- | --- | --- |
| **1. Collision & Actionable Conflict Playbook** | Direct `TOUCHES` (hunk ranges + adds/dels), 2-hop overlap, `FULLTEXT INDEX` + `VECTOR INDEX` (`SEARCH` + RRF) | Stops duplicate PRs (`apache/datafusion#27560`) and classifies overlaps (`HIGH`/`MEDIUM`/`LOW` risk, draft status, `OVERLAPPING`/`NEARBY`/`DISJOINT` hunks, copyable `gh pr diff` & PR comments). |
| **2. Governance-Aware Reviewer Map** | `OWNS_PATH` + `REVIEWED -> TOUCHES` joined with `GOVERNS` from `GOVERNANCE.md` | Surfaces true subsystem maintainers and flags `HIDDEN GOVERNANCE ROLE` when GitHub hides org membership (Committers & PMC members listed in `GOVERNANCE.md`). |
| **3. Blast Radius, Covering Tests & Dead Code** | Inbound `CALLS_FILE`, `REFERENCES` (Python AST / Sphinx / Rust `mod` & `use`), `TESTS`, `CO_CHANGED_WITH`, missing-workflow check | Flags unreachable dead scripts (`dev/release/download-python-wheels.py` → missing `"Python Release Build"`), warns on high-blast-radius hooks (`docs/rustdoc_trim.py` ← `docs/source/conf.py`), and lists covering tests to run. |
| **4. Cross-Issue Lineage & Web Explorer** | Cypher 25 `SHORTEST 1` + Layered-Card / Cooled-Force Web UI (`contribeross ui`) | Selection-locked full shortest-path highlighting (`selected \|\| hovered`), `Path:` drawer breadcrumb, right-panel `Lock Path in Graph`, multi-repo switcher, contributor ego-graph (`My PRs`), and live read-only Cypher console. |
| **5. Safe-to-Pick Open Issue Triage** | Multi-hop open-issue scoring (`triage`) across `CLOSES`/`MENTIONS`/`TOUCHES`/comment-claims/dead-code edges (`~2 ms`) | Ranks unclaimed, actionable open issues above claimed issues (including unlinked issue-comment claims) and umbrella epics. |
| **6. Security Finding Graph Overlay (`ai-sec-gate` / SARIF)** | `(:SecurityFinding)-[:FOUND_IN]->(:File)` joined with open PRs, dead-code flags & workflows (`~3 ms`) | Auto-eliminates **14 of 17** overlaid `apache/datafusion` findings (5 already fixed by open PR `#27560` + 9 in dead/orphan scripts), surfacing only reachable, unclaimed security fixes. |
| **7. Cross-Repo Contributor Graph Portfolio (`profile`)** | `(:Person)-[:CONTRIBUTED_TO]->(:Repo)-[:SHIPS]->(:Artifact)` + batched GitHub GraphQL exact totals + full DAG lineage highlighting | Replaces flat link lists with a 100% verifiable zero-CDN interactive graph tracing every upstream PR, governance-verified reviewer, and PyPI/npm/MCP package back to origin ([live example](https://ramonactruta.com/graph/)). |

---

## Ingest Any GitHub Repository

```bash
# Remote-only ingest (uses GITHUB_TOKEN or `gh auth token`, or unauthenticated public API)
uv run contribeross ingest owner/repo --out repo.rl

# Full ingest with local git checkout (adds Python AST, Rust mod, workflow CALLS_FILE, and git CO_CHANGED_WITH edges)
uv run contribeross ingest apache/datafusion \
  --local-repo /path/to/datafusion \
  --focus .github/,docs/,dev/,ci/ \
  --max-prs 30 --max-issues 30 \
  --out datafusion.rl
```

---

## Agent Integration (Two MCP Surfaces Over the Same `.rl` File)

Because `contribeross` persists a standard single-file **Relate `.rl` database**, AI coding agents (Claude Code, Cursor, Antigravity, etc.) can query it in two ways:

1. **Official MCP Registry Server (`io.github.rctruta/contribeross` · [`server.json`](server.json))** — listed on the [Official Model Context Protocol Registry](https://registry.modelcontextprotocol.io/v0/servers/io.github.rctruta%2Fcontribeross/versions/latest). Exposes 13 read-only tools backed in-process by `relate-db` (`preflight_work`, `collision_radar`, `reviewer_map`, `blast_radius`, `lineage_paths`, `triage_issues`, `get_contributor_profile`, `get_repo_hotspots`, `security_triage`, `generate_agent_brief`, `get_portfolio_profile`, `graph_stats`, `run_cypher`):
   ```bash
   # Zero-clone via PyPI / uvx
   uvx contribeross mcp --db /path/to/repo.rl
   ```
   MCP client configuration snippet (`claude_desktop_config.json`, `.cursor/mcp.json`, or Antigravity):
   ```json
   {
     "mcpServers": {
       "contribeross": {
         "command": "uvx",
         "args": ["contribeross", "mcp"],
         "env": {
           "CONTRIBEROSS_DB": "/path/to/repo.rl"
         }
       }
     }
   }
   ```
2. **Native Relate CLI / MCP / Bolt Server** — open the exact same `.rl` file directly with the official `relate` binary:
   ```bash
   relate query -d examples/apache-datafusion-demo.rl
   relate serve --database examples/apache-datafusion-demo.rl --mcp 7475 --bolt 7687
   ```

---

## Direct Read-Only Cypher & Stats

```bash
uv run contribeross stats examples/apache-datafusion-demo.rl

uv run contribeross query examples/apache-datafusion-demo.rl \
  "MATCH (u:Person)-[g:GOVERNS]->(:Repo) WHERE g.role = 'Committer' RETURN u.login, g.role LIMIT 10"
```

---

## Development & Guardrails

- **Fresh clone? Activate hooks once:**
  ```bash
  git config core.hooksPath .githooks
  ```
- **Run tests & checks:**
  ```bash
  uv sync && uv run pytest
  ```
- **Security posture:** Commit-time SHA-pinned `ruff` (`E9/F/B/S`), `gitleaks`, and `ai-sec-gate`; PR CI enforces least-privilege permissions, CodeQL, Dependabot, and `ai-sec-gate --prove --with-deps-audit --min-level 4`.

## License

Code is licensed under the [Apache License 2.0](LICENSE). Documentation is licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

---

<sub>Workspace bootstrapped and hardened with <a href="https://github.com/rctruta/ai-agent-utils"><code>ai-agent-utils</code></a> (<a href="https://pypi.org/project/ai-agent-utils/">PyPI</a>).</sub>
