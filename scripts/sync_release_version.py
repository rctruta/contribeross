#!/usr/bin/env python3
"""Synchronize release version across pyproject.toml and src/contribeross/__init__.py.

Stdlib-only so it runs cleanly in release.yml before dependencies are installed.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?)$")


def parse_version(raw: str) -> str:
    cleaned = raw.strip()
    match = VERSION_RE.fullmatch(cleaned)
    if not match:
        raise ValueError(f"Invalid release version/tag {raw!r} (expected X.Y.Z or vX.Y.Z).")
    return match.group(1)


def _rewrite_quoted_assignment(text: str, key_name: str, ver: str) -> tuple[str, str | None]:
    lines = text.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        if line.startswith(key_name) and "=" in line:
            lhs, rhs = line.split("=", 1)
            if lhs.strip() != key_name:
                continue
            stripped = rhs.strip()
            if len(stripped) >= 2 and stripped[0] == '"' and '"' in stripped[1:]:
                end_quote = stripped.index('"', 1)
                old_ver = stripped[1:end_quote]
                if old_ver == ver:
                    return text, None
                newline = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                suffix = stripped[end_quote + 1 :]
                lines[idx] = f'{key_name} = "{ver}"{suffix}{newline}'
                return "".join(lines), old_ver
    raise ValueError(f"Could not find top-level {key_name} assignment.")


def sync_versions(version: str, root: Path = ROOT) -> list[str]:
    ver = parse_version(version)
    changes: list[str] = []

    pyproject = root / "pyproject.toml"
    new_py, old_py = _rewrite_quoted_assignment(pyproject.read_text(encoding="utf-8"), "version", ver)
    if old_py is not None:
        pyproject.write_text(new_py, encoding="utf-8")
        changes.append(f"pyproject.toml: {old_py} -> {ver}")

    init_py = root / "src" / "contribeross" / "__init__.py"
    new_init, old_init = _rewrite_quoted_assignment(init_py.read_text(encoding="utf-8"), "__version__", ver)
    if old_init is not None:
        init_py.write_text(new_init, encoding="utf-8")
        changes.append(f"src/contribeross/__init__.py: {old_init} -> {ver}")

    server_json = root / "server.json"
    try:
        raw_srv = server_json.read_text(encoding="utf-8")
    except FileNotFoundError:
        raw_srv = None
    if raw_srv is not None:
        payload = json.loads(raw_srv)
        old_srv = payload.get("version")
        updated = False
        if old_srv != ver:
            payload["version"] = ver
            updated = True
        for pkg in payload.get("packages", []):
            if pkg.get("version") != ver:
                pkg["version"] = ver
                updated = True
        if updated:
            server_json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            changes.append(f"server.json: {old_srv} -> {ver}")

        mcp_name = payload.get("name", "")
        if mcp_name:
            try:
                readme_txt = (root / "README.md").read_text(encoding="utf-8")
            except FileNotFoundError:
                readme_txt = ""
            token = f"mcp-name: {mcp_name}"
            if readme_txt and token not in readme_txt:
                raise ValueError(f"README.md is missing required MCP ownership token {token!r}.")

    # Sync default contribeross-version pins in reusable GitHub Actions workflows
    wf_dir = root / ".github" / "workflows"
    if wf_dir.is_dir():
        for wf_path in sorted(wf_dir.glob("reusable-*.yml")):
            raw_wf = wf_path.read_text(encoding="utf-8")
            lines = raw_wf.splitlines(keepends=True)
            in_ver_input = False
            wf_changed = False
            old_wf_ver = ""
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if stripped == "contribeross-version:":
                    in_ver_input = True
                    continue
                if in_ver_input:
                    if stripped.startswith("default:"):
                        indent = line[: len(line) - len(line.lstrip())]
                        newline = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                        old_wf_ver = stripped.split(":", 1)[1].strip().strip('"\'')
                        if old_wf_ver != ver:
                            lines[idx] = f'{indent}default: "{ver}"{newline}'
                            wf_changed = True
                        break
                    if stripped and not line.startswith("        "):
                        in_ver_input = False
            if wf_changed:
                wf_path.write_text("".join(lines), encoding="utf-8")
                changes.append(f".github/workflows/{wf_path.name}: {old_wf_ver} -> {ver}")

    return changes


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sync contribeross version from tag or CLI arg.")
    ap.add_argument("version", nargs="?", help="Version or git tag (e.g. 0.1.0 or v0.1.0)")
    ap.add_argument("--from-env", dest="env_var", help="Environment variable holding tag/version")
    args = ap.parse_args(argv)
    raw = os.getenv(args.env_var, "") if args.env_var else (args.version or "")
    if not raw:
        ap.error("Provide a version argument or --from-env VAR.")
    try:
        ver = parse_version(raw)
        changes = sync_versions(ver)
    except ValueError as exc:
        print(f"sync_release_version: {exc}", file=sys.stderr)
        return 1
    for ch in changes:
        print(f"  {ch}")
    print(f"sync_release_version: synced to {ver}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
