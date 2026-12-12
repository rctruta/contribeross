#!/usr/bin/env python3
"""Cold-install smoke test for the PUBLISHED PyPI MCP server (`contribeross`).

Installs `contribeross` from PyPI via `uvx --no-cache contribeross mcp` and
verifies JSON-RPC 2.0 `initialize` + `tools/list` (13 read-only tools) over stdio.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time

MIN_EXPECTED_TOOLS = 13
DEADLINE_SECONDS = float(os.environ.get("SMOKE_DEADLINE", "180"))

REQUESTS = [
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "published-mcp-smoke", "version": "1.0.0"},
        },
    },
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
]


def _tail_stderr(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            return fh.read()[-2000:]
    except OSError:
        return ""


def main() -> int:
    uvx = shutil.which("uvx")
    if not uvx:
        print("FAIL: uvx is not on PATH.", file=sys.stderr)
        return 1

    with tempfile.NamedTemporaryFile(mode="w", prefix="contribeross_mcp_smoke_", suffix=".log", delete=False) as err:
        err_path = err.name
        proc = subprocess.Popen(
            [uvx, "--quiet", "--no-cache", "contribeross", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err,
            text=True,
        )

    if proc.stdin is None or proc.stdout is None:
        print("FAIL: failed to open stdio pipes.", file=sys.stderr)
        return 1
    try:
        for req in REQUESTS:
            proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()

        seen: dict[int, dict] = {}
        end = time.monotonic() + DEADLINE_SECONDS
        while time.monotonic() < end:
            ready, _, _ = select.select([proc.stdout], [], [], 1.0)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(msg.get("id"), int):
                seen[msg["id"]] = msg
            if 1 in seen and 2 in seen:
                tools = seen[2].get("result", {}).get("tools", [])
                if len(tools) < MIN_EXPECTED_TOOLS:
                    print(f"FAIL: expected >= {MIN_EXPECTED_TOOLS} tools, got {len(tools)}", file=sys.stderr)
                    return 1
                print(f"PASS: uvx contribeross mcp answered initialize + tools/list ({len(tools)} tools).")
                return 0

        print("FAIL: timed out or exited before tools/list response.", file=sys.stderr)
        tail = _tail_stderr(err_path)
        if tail:
            print(f"--- stderr ---\n{tail}", file=sys.stderr)
        return 1
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
