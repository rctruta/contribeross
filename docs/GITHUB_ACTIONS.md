# Automating `contribeross` in GitHub Actions & Git Hooks

Nobody wants to remember manual CLI checks before every push or review. `contribeross` ships two read-only, fork-safe reusable GitHub Actions workflows that write directly to GitHub's built-in **Job Summary** (`$GITHUB_STEP_SUMMARY`) — zero bot-comment spam, zero extra secrets (uses the built-in `GITHUB_TOKEN`), and incremental `.rl` caching across runs.

---

## 1. Weekday Morning Maintainer Digest (`schedule` cron)

Runs before the workday starts (`07:00 UTC` Mon–Fri), incrementally refreshes the repo's Relate `.rl` graph, and renders a Markdown `- [ ]` checklist of colliding open PRs, hotspots, dead code, hidden maintainers, and safe-to-pick issues directly into the Actions Job Summary.

Create `.github/workflows/contribeross-morning-digest.yml`:

```yaml
name: Morning OSS Digest (contribeross)

on:
  schedule:
    - cron: "0 7 * * 1-5"
  workflow_dispatch:

permissions:
  contents: read
  pull-requests: read
  issues: read

jobs:
  digest:
    uses: rctruta/contribeross/.github/workflows/reusable-morning-digest.yml@v0.3.2
    # All inputs are optional; defaults are max-prs: 40, max-issues: 40, limit: 25.
    # For high-traffic repos, raise max-prs (e.g. 100):
    # with:
    #   max-prs: 100
    #   max-issues: 60
    #   limit: 25
```

---

## 2. Automatic PR Conflict & Post-Merge Impact Check (`pull_request`)

Runs automatically on every PR update **and** on merge:
- **Open PR (`opened` / `synchronize`):** Flags overlapping open PRs (with hunk line proximity) and PRs merged onto base since this PR opened.
- **Merged PR (`closed` with `merged == true`):** Emits a **`MERGED IMPACT`** table listing which still-open PRs touched the same files/hunks and now need a rebase.

Create `.github/workflows/contribeross-pr-check.yml`:

```yaml
name: PR Conflict Radar (contribeross)

on:
  pull_request:
    types: [opened, synchronize, reopened, closed]

permissions:
  contents: read
  pull-requests: read

jobs:
  check:
    if: github.event.action != 'closed' || github.event.pull_request.merged == true
    uses: rctruta/contribeross/.github/workflows/reusable-pr-check.yml@v0.3.2
    with:
      pr-number: ${{ github.event.pull_request.number }}
      strict: false   # set true to fail CI on overlapping open PRs
```

> **Fork safety, caching & reproducibility:**
> - Both workflows use `contents: read` + `pull-requests: read` only, never check out untrusted PR code, bound runtime with `timeout-minutes: 10`, cancel superseded runs via `concurrency`, and pass all values via `env:` variables.
> - Both workflows share the same `contribeross-rl-<owner>/<repo>-` cache prefix: enabling the Morning Digest warms `main`'s `.rl` cache every weekday so external fork PR checks inherit the warm cache automatically.
> - Each tagged reusable workflow pins `contribeross-version` to its matching PyPI release for reproducibility (pass `contribeross-version: "latest"` to opt into floating releases).

---

## 3. Composite GitHub Action (Drop Into Any Existing Job / GitHub Marketplace)

If you prefer adding `contribeross` as a step inside an existing workflow job (supporting `pr-check`, `morning-digest`, or offline `graph-audit`):

```yaml
      - uses: rctruta/contribeross@v0.3.3   # pin to a 40-char commit SHA in production
        with:
          mode: graph-audit                  # pr-check | morning-digest | graph-audit
          strict: "true"
```

---

## 4. Automatic Local Pre-Push Check (Solo Contributors)

If you contribute to upstream repos that haven't enabled the GitHub Action yet, wire `contribeross check` into `.git/hooks/pre-push` so every `git push` checks your local branch hunks automatically:

```bash
#!/usr/bin/env bash
set -euo pipefail
uvx contribeross check --refresh --strict
```

Make it executable (`chmod +x .git/hooks/pre-push`) and you will never push a colliding PR by accident again.
