# contribeross

<!-- mcp-name: io.github.rctruta/contribeross -->

[![CI](https://github.com/rctruta/contribeross/actions/workflows/ci.yml/badge.svg)](https://github.com/rctruta/contribeross/actions/workflows/ci.yml)
[![MCP smoke](https://github.com/rctruta/contribeross/actions/workflows/published_mcp.yml/badge.svg)](https://github.com/rctruta/contribeross/actions/workflows/published_mcp.yml)
[![Security Posture](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/sec-posture.json&cacheSeconds=300)](https://github.com/rctruta/contribeross/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/pypi.json&cacheSeconds=300)](https://pypi.org/project/contribeross/)
[![GitHub Marketplace](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/marketplace.json&cacheSeconds=300)](https://github.com/marketplace/actions/contribeross)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-official-7c3aed)](https://registry.modelcontextprotocol.io/v0/servers/io.github.rctruta%2Fcontribeross/versions/latest)
[![Release](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/release.json&cacheSeconds=300)](https://github.com/rctruta/contribeross/releases)
[![Pinned SHA](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/sha.json&cacheSeconds=300)](https://github.com/rctruta/contribeross/releases)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-green.svg)](LICENSE)
[![Docs: CC BY 4.0](https://img.shields.io/badge/Docs-CC_BY_4.0-8b5cf6.svg)](https://creativecommons.org/licenses/by/4.0/)
[![Powered by Relate](https://img.shields.io/badge/Graph-Relate_by_Neo4j-018bff.svg)](https://github.com/relatedb/relate)

Embedded OSS conflict radar and contributor provenance graph powered by [Relate by Neo4j](https://github.com/relatedb/relate) — catch colliding open PRs, post-merge rebase impact, dead code, and hidden governance maintainers automatically in GitHub Actions, CLI, or MCP, or export a verifiable cross-repo contributor graph from a single portable `.rl` file.

---

## Quickstart — Two Core Jobs

**Prerequisites:** Python `>= 3.11` and [`uv`](https://docs.astral.sh/uv/) (optional: `gh auth login` or `GITHUB_TOKEN` for higher GitHub API rate limits). Or install once with `uv tool install contribeross`.

### 1. Check PR, Issue, or Branch Conflicts (No Clone or Fork Needed for GitHub URLs)

```bash
# Paste any GitHub PR or Issue URL (auto-detects PR conflict check vs. Issue preflight)
uvx contribeross check https://github.com/<owner>/<repo>/pull/<pr#>
uvx contribeross check https://github.com/<owner>/<repo>/issues/<issue#>

# Same universal check in shorthand (auto-detects PR vs. Issue; works offline with --db repo.rl)
uvx contribeross check <owner>/<repo>#<num>

# Inside your own git checkout: check local branch hunks against open PRs + recent merges on base
uvx contribeross check
uvx contribeross check --refresh --ui

# Offline local DAG audit: detect circular code imports, workflow call/job cycles, and branch-write races
uvx contribeross graph-audit .
```

### 2. Map Your OSS Contributions (Interactive Graph Portfolio)

Generate a zero-CDN, single-file interactive provenance graph linking merged upstream PRs, governance-verified reviewers, exact GitHub GraphQL totals, and shipped PyPI/npm/MCP packages:

```bash
uvx contribeross profile <github-handle> --out portfolio.rl --html portfolio-graph.html
```

---

## Automate It (Zero Manual Commands)

Most teams won't run manual checks before every review or push. Drop in either read-only, fork-safe reusable GitHub Actions workflow — results render straight into the **Actions Job Summary** (`$GITHUB_STEP_SUMMARY`) with cached incremental `.rl` refreshes and zero bot-comment spam:

```yaml
# .github/workflows/contribeross-morning-digest.yml
name: Morning OSS Digest (contribeross)
on:
  schedule:
    - cron: "0 7 * * 1-5"   # weekdays 07:00 UTC
  workflow_dispatch:
permissions:
  contents: read
  pull-requests: read
  issues: read
jobs:
  digest:
    uses: rctruta/contribeross/.github/workflows/reusable-morning-digest.yml@v0.3.6
```

- **Full automation guide (Morning Digest, automatic PR Conflict & Post-Merge Impact Check, and local `pre-push` git hook):** [`docs/GITHUB_ACTIONS.md`](docs/GITHUB_ACTIONS.md)

---

## Use case

Open-source contributors, maintainers, and AI coding agents routinely hit multi-hop blind spots that flat GitHub search and reactive merge-conflict badges miss:
- **Open-PR vs. open-PR collisions:** GitHub only flags merge conflicts *after* one PR merges. `contribeross` detects overlapping hunk line ranges across *currently open* PRs before review time is wasted.
- **Post-merge rebase impact:** When a PR merges, `contribeross` immediately flags which still-open PRs touched overlapping hunks and now need a rebase.
- **Code & workflow DAG cycles (`graph-audit`):** Runs iterative Tarjan SCC cycle detection over code imports (`REFERENCES`), workflow calls/triggers (`CALLS_WORKFLOW`), and job `needs:` graphs, flags unguarded workflow branch-write races, and groups coupled open PRs into conflict islands with merge ordering.
- **Dead-code & blast-radius traps:** Flags static-analysis findings in scripts referencing deleted CI workflows or zero inbound callers, and traces inbound Sphinx/CI workflows, AST imports, tests, and git co-change pairs.
- **Hidden governance authority:** Surfaces official Committers/PMC members parsed from `GOVERNANCE.md` even when GitHub's `authorAssociation` hides private org membership.
- **Verifiable contributor provenance:** Connects upstream merged PRs, reviewers, exact GraphQL totals, and canonical PyPI/npm/MCP artifacts in one auditable `.rl` graph.

---

## How it uses Relate

- **Mode:** `single file` (`.rl`)
- **Why this mode:**
  - **Zero-server portability & offline verification:** One `.rl` file ships in git (`examples/`), refreshes daily via GitHub Actions (`snapshots` branch), caches cleanly between CI runs (`--refresh`), and opens in milliseconds with zero Docker, zero running server, and zero API keys required for querying.
  - **Safe concurrent read-only access:** CLI commands, the loopback Web Explorer (`contribeross ui`), the 14-tool FastMCP server (`contribeross mcp`), and the official native `relate` binary all read the exact same `.rl` file concurrently (`read_only=True`).
  - **Full Relate v1.6.0 query surface in-process:** Uses persistent `FULLTEXT INDEX`, `VECTOR INDEX` (`WITH [state]`, `SEARCH ... SCORE AS` + Reciprocal Rank Fusion over deterministic 256-dim embeddings), and Cypher 25 `SHORTEST 1` quantified path patterns directly inside `relate-db`.
- **What the graph models:**
  - **Nodes:** `Person`, `Repo`, `PullRequest`, `Issue`, `File`, `Workflow`, `SecurityFinding`, `Artifact` (`pypi | npm | mcp | crate | site`).
  - **Relationships:** `AUTHORED`, `REVIEWED`, `GOVERNS`, `OWNS_PATH`, `TOUCHES` (with hunk line ranges & churn), `CLOSES`, `MENTIONS`, `MENTIONS_FILE`, `CALLS_FILE`, `CALLS_WORKFLOW`, `REFERENCES`, `TESTS`, `CO_CHANGED_WITH`, `FOUND_IN`, `CONTRIBUTED_TO`, `SHIPS`.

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
    Workflow -- "CALLS_WORKFLOW" --> Workflow
    SecurityFinding -- "FOUND_IN" --> File
    File -- "REFERENCES / TESTS / CO_CHANGED_WITH" --> File
```

---

## Agent Integration (Two MCP Surfaces Over the Same `.rl` File)

1. **Official MCP Registry Server (`io.github.rctruta/contribeross` · [`server.json`](server.json))** — listed on the [Official Model Context Protocol Registry](https://registry.modelcontextprotocol.io/v0/servers/io.github.rctruta%2Fcontribeross/versions/latest). Exposes 14 read-only tools backed in-process by `relate-db` (`preflight_work`, `collision_radar`, `reviewer_map`, `blast_radius`, `lineage_paths`, `triage_issues`, `get_contributor_profile`, `get_repo_hotspots`, `security_triage`, `audit_graph_health`, `generate_agent_brief`, `get_portfolio_profile`, `graph_stats`, `run_cypher`):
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
   relate query -d /path/to/repo.rl
   relate serve --database /path/to/repo.rl --mcp 7475 --bolt 7687
   ```

---

## More Workflows, Offline Snapshots & Cypher

Pre-built **frozen historical demo snapshots** (captured Dec 2026) are committed in [`examples/`](examples/) for offline exploration without network access or API keys. They are point-in-time demo fixtures independent of live GitHub state (the UI and CLI display each snapshot's capture watermark and flag frozen/stale snapshots). For live repository state, pass `<owner>/<repo>` directly or `--demo --refresh` (which downloads daily-refreshed snapshots from the `snapshots` branch).

<details>
<summary><strong>Explore interactive UI, Markdown reports, offline preflight, security triage, and raw Cypher commands</strong></summary>

```bash
# Interactive Web Explorer (demo snapshots or any GitHub repo — includes Export .md / .json in header)
uvx contribeross ui --demo --open
uvx contribeross ui <owner>/<repo> --open

# Export a shareable Markdown checklist or JSON report
uvx contribeross report <owner>/<repo> --out report.md

# Run offline against any local .rl snapshot (or the bundled files in examples/)
uvx contribeross ui examples/ --open
uvx contribeross preflight <repo.rl> --file <path/in/repo>
uvx contribeross security-triage <repo.rl>
uvx contribeross triage <repo.rl>
uvx contribeross hotspots <repo.rl>
uvx contribeross handoff <repo.rl> --contributor <github-handle>
uvx contribeross stats <repo.rl>
uvx contribeross query <repo.rl> \
  "MATCH (u:Person)-[g:GOVERNS]->(:Repo) RETURN u.login, g.role LIMIT 10"

# Full local-checkout ingest (adds Python AST, Rust mod, workflow CALLS_FILE, and git CO_CHANGED_WITH edges)
uvx contribeross ingest <owner>/<repo> \
  --local-repo /path/to/checkout \
  --focus .github/,docs/,src/ \
  --max-prs 40 --max-issues 40 \
  --out repo.rl
```

</details>

> **Full visual walkthrough & UI manual:** [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md)

---

## Development & Guardrails

- **Fresh clone? Activate hooks once:** `git config core.hooksPath .githooks`
- **Run tests & checks:** `uv sync && uv run pytest`
- **Security posture:** Commit-time SHA-pinned `ruff` (`E9/F/B/S`), `gitleaks`, and `ai-sec-gate`; PR CI enforces least-privilege permissions, CodeQL, Dependabot, and `ai-sec-gate --prove --with-deps-audit --min-level 4`.

## License

Code is licensed under the [Apache License 2.0](LICENSE). Documentation is licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

---

<sub>Workspace bootstrapped and hardened with <a href="https://github.com/rctruta/ai-agent-utils"><code>ai-agent-utils</code></a> (<a href="https://pypi.org/project/ai-agent-utils/">PyPI</a>).</sub>
