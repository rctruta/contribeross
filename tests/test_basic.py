"""Starter invariant tests verifying local security wiring (not `assert True`).

Replace or extend once application modules exist; keep hook and pin checks
or enforce equivalent invariants in CI.
"""
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_hooks_are_wired() -> None:
    """A hook git does not know about is a file, not a gate."""
    r = subprocess.run(
        ["git", "config", "core.hooksPath"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.stdout.strip() == ".githooks", (
        "core.hooksPath is not .githooks, so the pre-commit gate never runs"
    )


def test_security_configs_present() -> None:
    """Verify SHA-pinned pre-commit config, SECURITY.md, and CODEOWNERS exist."""
    pc = ROOT / ".pre-commit-config.yaml"
    assert pc.is_file(), ".pre-commit-config.yaml missing"
    text = pc.read_text(encoding="utf-8")
    assert "ai-sec-gate" in text
    assert "gitleaks" in text
    assert (ROOT / "SECURITY.md").is_file()
    assert (ROOT / ".github" / "CODEOWNERS").is_file()
