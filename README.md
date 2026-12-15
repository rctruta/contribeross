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

Embedded OSS conflict radar and contributor provenance graph powered by [Relate by Neo4j](https://github.com/relatedb/relate) — catch colliding open PRs, post-merge rebase impact, dead code, and hidden governance maintainers automatically in GitHub Actions, CLI, or MCP, or export a verifiable cross-repo contributor graph from a single portable `.rl` file.

---

## Quickstart — Two Core Jobs

**Prerequisites:** Python `>= 3.11` and [`uv`](https://docs.astral.sh/uv/) (optional: `gh auth login` or `GITHUB_TOKEN` for higher GitHub API rate limits). Or install once with `uv tool install contribeross`.

### 1. Check PR & Branch Conflicts (No Clone or Fork Needed for PR URLs)

```bash
# Paste any GitHub PR URL (open PR -> overlapping open PRs + merge-lag; merged PR -> open PRs needing rebase)
uvx contribeross check https://github.com/apache/datafusion/pull/27842

# Same check in shorthand (also works offline with --db repo.rl, or add --ui to inspect visually)
uvx contribeross check apache/datafusion#27842

# Inside your own git checkout: check local branch hunks against open PRs + recent merges on base
uvx contribeross check
uvx contribeross check --refresh --ui
```

### 2. Map Your OSS Contributions (Interactive Graph Portfolio)

Generate a zero-CDN, single-file interactive provenance graph linking your merged upstream PRs, governance-verified reviewers, exact GitHub GraphQL metrics, and shipped PyPI/npm/MCP packages ([live example](https://ramonactruta.com/graph/)):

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
    uses: rctruta/contribeross/.github/workflows/reusable-morning-digest.yml@v0.3.2
```

- **Full automation guide (Morning Digest, automatic PR Conflict & Post-Merge Impact Check, and local `pre-push` git hook):** [`docs/GITHUB_ACTIONS.md`](docs/GITHUB_ACTIONS.md)

---

## Use case

Open-source contributors, maintainers, and AI coding agents routinely hit multi-hop blind spots that flat GitHub search and reactive merge-conflict badges miss:
- **Open-PR vs. open-PR collisions:** GitHub only flags merge conflicts *after* one PR merges. `contribeross` detects overlapping hunk line ranges across *currently open* PRs before review time is wasted.
- **Post-merge rebase impact:** When a PR merges, `contribeross` immediately flags which still-open PRs touched overlapping hunks and now need a rebase.
- **Dead-code & blast-radius traps:** Flags static-analysis findings in scripts referencing deleted CI workflows or zero inbound callers, and traces inbound Sphinx/CI workflows, AST imports, tests, and git co-change pairs.
- **Hidden governance authority:** Surfaces official Committers/PMC members parsed from `GOVERNANCE.md` even when GitHub's `authorAssociation` hides private org membership.
- **Verifiable contributor provenance:** Connects upstream merged PRs, reviewers, exact GraphQL totals, and canonical PyPI/npm/MCP artifacts in one auditable `.rl` graph.

---

## How it uses Relate

- **Mode:** `single file` (`.rl`)
- **Why this mode:**
  - **Zero-server portability & offline verification:** One `.rl` file ships in git (`examples/`), refreshes daily via GitHub Actions (`snapshots` branch), caches cleanly between CI runs (`--refresh`), and opens in milliseconds with zero Docker, zero running server, and zero API keys required for querying.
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

## Agent Integration (Two MCP Surfaces Over the Same `.rl` File)

1. **Official MCP Registry Server (`io.github.rctruta/contribeross` · [`server.json`](server.json))** — listed on the [Official Model Context Protocol Registry](https://registry.modelcontextprotocol.io/v0/servers/io.github.rctruta%2Fcontribeross/versions/latest). Exposes 13 read-only tools backed in-process by `relate-db` (`preflight_work`, `collision_radar`, `reviewer_map`, `blast_radius`, `lineage_paths`, `triage_issues`, `get_contributor_profile`, `get_repo_hotspots`, `security_triage`, `generate_agent_brief`, `get_portfolio_profile`, `graph_stats`, `run_cypher`):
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

## More Workflows, Bundled Offline Snapshots & Cypher

Four real persistent single-file Relate `.rl` databases are committed directly in [`examples/`](examples/) so judges and practitioners can inspect and query them offline immediately (`--demo` downloads refreshed daily snapshots from the `snapshots` branch):

| Persistent `.rl` Store | Contents |
| --- | --- |
| [`examples/apache-datafusion-demo.rl`](examples/apache-datafusion-demo.rl) | `apache/datafusion` open PR collisions (`#27560`), Apache `governance.md` Committers/PMC roles, Sphinx/workflow callers, dead-code flags, and 17 overlaid `ai-sec-gate` security findings |
| [`examples/datafusion-variant.rl`](examples/datafusion-variant.rl) | `datafusion-contrib/datafusion-variant` live PRs, hunk line-range overlaps, reviews, and issues |
| [`examples/contribeross-self.rl`](examples/contribeross-self.rl) | Self-ingested dogfood snapshot of `rctruta/contribeross` (Python AST, workflows, git co-change) |
| [`examples/rctruta-portfolio.rl`](examples/rctruta-portfolio.rl) | Cross-repo Contributor Graph Portfolio with batched GitHub GraphQL population metrics and canonical verified `(:Artifact)` packages ([live hosted HTML output](https://ramonactruta.com/graph/)) |

<details>
<summary><strong>Explore interactive UI, Markdown reports, offline preflight, security triage, and raw Cypher commands</strong></summary>

```bash
# Interactive Web Explorer (demo snapshots or any GitHub repo — includes Export .md / .json in header)
uvx contribeross ui --demo --open
uvx contribeross ui apache/datafusion --open

# Export a shareable Markdown checklist or JSON report
uvx contribeross report apache/datafusion --out report.md

# Clone & run offline against the bundled .rl snapshots in examples/ (zero network, zero API keys)
git clone https://github.com/rctruta/contribeross.git && cd contribeross && uv sync
uv run contribeross ui examples/ --open
uv run contribeross preflight examples/apache-datafusion-demo.rl --file .github/workflows/extended.yml
uv run contribeross security-triage examples/apache-datafusion-demo.rl
uv run contribeross triage examples/apache-datafusion-demo.rl
uv run contribeross hotspots examples/apache-datafusion-demo.rl
uv run contribeross handoff examples/datafusion-variant.rl --contributor <github-handle>
uv run contribeross stats examples/apache-datafusion-demo.rl
uv run contribeross query examples/apache-datafusion-demo.rl \
  "MATCH (u:Person)-[g:GOVERNS]->(:Repo) WHERE g.role = 'Committer' RETURN u.login, g.role LIMIT 10"

# Full local-checkout ingest (adds Python AST, Rust mod, workflow CALLS_FILE, and git CO_CHANGED_WITH edges)
uv run contribeross ingest apache/datafusion \
  --local-repo /path/to/datafusion \
  --focus .github/,docs/,dev/,ci/ \
  --max-prs 30 --max-issues 30 \
  --out datafusion.rl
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
