# Contributing to `contribeross`

Thank you for your interest in contributing to `contribeross`.

## Local Setup

Prerequisites: Python `>= 3.11` and [`uv`](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/rctruta/contribeross.git
cd contribeross
uv sync
git config core.hooksPath .githooks
```

## Before Opening a Pull Request

1. **Check for overlapping open PRs or recent base merges:**
   ```bash
   uv run contribeross check --refresh
   ```
2. **Run the test suite:**
   ```bash
   uv run pytest
   ```
3. **Keep commits clean and verifiable:**
   - Pre-commit hooks run `ruff`, `gitleaks`, and `ai-sec-gate` automatically when `.githooks` is enabled.
   - Add targeted regression tests under `tests/` for any bug fix or CLI/graph behavior change.
   - Do not commit secrets, API tokens, or local absolute paths.

## Reporting Bugs or Suggesting Features

Open a GitHub issue with the exact command you ran, expected vs. actual output, and `contribeross --version`.
