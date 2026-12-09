# contribeross

[![CI](https://github.com/rctruta/contribeross/actions/workflows/ci.yml/badge.svg)](https://github.com/rctruta/contribeross/actions/workflows/ci.yml)
[![Security Posture](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/sec-posture.json&cacheSeconds=300)](https://github.com/rctruta/contribeross/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-green.svg)](LICENSE)
[![Docs: CC BY 4.0](https://img.shields.io/badge/Docs-CC_BY_4.0-8b5cf6.svg)](https://creativecommons.org/licenses/by/4.0/)

Embedded graph preflight for open-source contributors, powered by Relate by Neo4j

An agent-safe workspace: humans and AI coding agents share this repository under guardrails enforced by git hooks, SHA-pinned pre-commit tools, and least-privilege CI (`AGENTS.md`).

<!-- Evergreen dynamic release badges — uncomment once releases are published (no hardcoded versions):
[![Release](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/release.json&cacheSeconds=300)](https://github.com/rctruta/contribeross/releases/latest)
[![Pinned SHA](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/sha.json&cacheSeconds=300)](https://raw.githubusercontent.com/rctruta/contribeross/badges/latest.json)
[![PyPI](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/rctruta/contribeross/badges/pypi.json&cacheSeconds=300)](https://pypi.org/project/contribeross/)
-->

## Guardrails
- **Commit time:** `.githooks/pre-commit` runs SHA-pinned `ruff` (`E9/F/B/S`), `gitleaks`, and `ai-sec-gate`.
- **Push time:** `.githooks/pre-push` refuses dirty working trees (including untracked files) and red test suites.
- **CI & evolution:** PR jobs run with `contents: read` and `persist-credentials: false`; weekly CI, CodeQL, and Dependabot checks catch CVE and action-pin drift; `.github/CODEOWNERS` guards security/CI surfaces.

## Getting Started
- **Fresh clone? Hooks do NOT clone.** Activate them once per clone:
  ```bash
  git config core.hooksPath .githooks
  ```
- Python: `uv sync && uv run pytest`
- Copy `.env.example` to `.env` for local secrets (never commit `.env`).

## License
Add a `LICENSE` file (Apache License 2.0 is the default for code; written documentation may be dual-licensed under CC BY 4.0).
