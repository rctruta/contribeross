"""Characterization & AST-readiness tests for disjoint-hunk semantic conflicts.

Documents the boundary between textual hunk proximity (`compare_hunk_ranges`) and
behavioral/semantic coupling across disjoint hunks in the same file:

1. Callee/caller contract drift (>40 lines apart): `git merge` exits 0, both PRs
   pass independently, line-hunk proximity reports `DISJOINT`, yet merged execution
   raises `TypeError`. Mapping hunks to enclosing AST symbols + `CALLS` edges
   detects the 1-hop semantic coupling (`compute_retry_window -> parse_timeout`).
2. Same long function (>20 lines apart): line-hunk proximity reports `DISJOINT`,
   while AST symbol-scope mapping detects that both hunks mutate the same function.
3. Truly independent disjoint hunks (control case): neither line-hunk proximity
   nor AST symbol/call analysis flags a conflict, preserving CI noise reduction.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
import subprocess
import textwrap

import pytest

from contribeross.branch_check import check_local_branch, parse_unified_diff_hunks
from contribeross.graph import ContriberossGraph
from contribeross.preflight import compare_hunk_ranges

BASE_PIPELINE_PY = textwrap.dedent(
    '''\
    """Sample pipeline module with distant callee and caller regions."""

    from __future__ import annotations


    def parse_timeout(raw: str) -> int:
        """Parse a timeout string into positive seconds (default 30)."""
        cleaned = raw.strip().lower()
        if cleaned in ("", "none"):
            return 30
        return max(1, int(cleaned))


    def format_label(name: str) -> str:
        """Normalize a display label."""
        return name.strip().lower().replace(" ", "-")


    def normalize_tag(tag: str) -> str:
        """Strip whitespace and leading hash characters."""
        return tag.strip().lstrip("#").lower()


    def clamp_retries(retries: int, *, low: int = 0, high: int = 5) -> int:
        """Clamp retry count to safe bounds."""
        return max(low, min(high, retries))


    def sanitize_slug(slug: str) -> str:
        """Keep lowercase ASCII letters, digits, and hyphens."""
        return "".join(ch for ch in slug.lower() if ch.isalnum() or ch == "-")


    def chunk_items(items: list[str], size: int = 10) -> list[list[str]]:
        """Partition items into fixed-size chunks."""
        step = max(1, size)
        return [items[i : i + step] for i in range(0, len(items), step)]


    def merge_headers(base: dict[str, str], extra: dict[str, str]) -> dict[str, str]:
        """Merge two header dictionaries without mutating inputs."""
        merged = dict(base)
        merged.update(extra)
        return merged


    def build_backoff_schedule(attempts: int, base_sec: int = 2) -> list[int]:
        """Compute exponential backoff delays in seconds."""
        return [base_sec * (2**i) for i in range(max(0, attempts))]


    def build_request_budget(raw_timeout: str) -> int:
        """Compute total request budget in seconds."""
        timeout = parse_timeout(raw_timeout)
        return timeout * 2
    '''
)

LONG_FUNCTION_PY = textwrap.dedent(
    '''\
    """Module with a single long function (>30 lines) to test intra-symbol disjoint hunks."""

    from __future__ import annotations


    def reconcile_rows(raw_rows: list[str | None]) -> list[str]:
        """Filter, normalize, and format input rows."""
        # Top section: invariant establishes non-None strings.
        cleaned: list[str] = []
        for item in raw_rows:
            if item is None:
                continue
            cleaned.append(item.strip())

        # Middle padding: unrelated deterministic bookkeeping (>15 lines).
        audit_count = len(cleaned)
        empty_count = sum(1 for row in cleaned if not row)
        has_header = bool(cleaned and cleaned[0].startswith("#"))
        marker = "header" if has_header else "plain"
        summary_len = audit_count - empty_count
        tags = [marker, str(summary_len)]
        _ = ":".join(tags)
        dedup_seen: set[str] = set()
        ordered: list[str] = []
        for row in cleaned:
            if row not in dedup_seen:
                dedup_seen.add(row)
                ordered.append(row)

        # Bottom section: relies on top-section non-None invariant.
        result: list[str] = []
        for row in ordered:
            result.append(row.upper())
        return result
    '''
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _init_git_repo(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    assert _git(repo, "init", "-b", "main").returncode == 0
    assert _git(repo, "config", "user.name", "Test Engineer").returncode == 0
    assert _git(repo, "config", "user.email", "test@example.com").returncode == 0
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    assert _git(repo, "add", ".").returncode == 0
    assert _git(repo, "commit", "-m", "chore: initial base").returncode == 0


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_hunk_intervals(hunks: list[str]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for raw in hunks:
        if "-" in raw:
            lo, hi = raw.split("-", 1)
            out.append((int(lo), int(hi)))
        else:
            val = int(raw)
            out.append((val, val))
    return out


def _map_hunks_to_ast_symbols(source: str, hunks: list[str]) -> set[str]:
    """Reference AST prototype: map hunk line intervals to enclosing Python function symbols."""
    tree = ast.parse(source)
    intervals = _parse_hunk_intervals(hunks)
    touched: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = node.lineno
            end = node.end_lineno or start
            for lo, hi in intervals:
                if lo <= end and start <= hi:
                    touched.add(node.name)
    return touched


def _extract_internal_call_edges(source: str) -> set[tuple[str, str]]:
    """Reference AST prototype: extract `(caller, callee)` edges within a Python module."""
    tree = ast.parse(source)
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    edges: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                    if child.func.id in defined and child.func.id != node.name:
                        edges.add((node.name, child.func.id))
    return edges


def _detect_ast_semantic_coupling(
    source_a: str,
    hunks_a: list[str],
    source_b: str,
    hunks_b: list[str],
    merged_source: str,
) -> dict[str, set]:
    """Check whether two disjoint hunks share an AST symbol or a 1-hop call edge."""
    syms_a = _map_hunks_to_ast_symbols(source_a, hunks_a)
    syms_b = _map_hunks_to_ast_symbols(source_b, hunks_b)
    call_edges = _extract_internal_call_edges(merged_source)

    shared_symbols = syms_a & syms_b
    coupled_calls = {
        (caller, callee)
        for caller, callee in call_edges
        if (caller in syms_a and callee in syms_b) or (caller in syms_b and callee in syms_a)
    }
    return {
        "symbols_a": syms_a,
        "symbols_b": syms_b,
        "shared_symbols": shared_symbols,
        "coupled_calls": coupled_calls,
    }


def _new_hunk_ranges_from_diff(diff_text: str) -> dict[str, list[str]]:
    """Extract post-image (`+start,count`) hunk ranges for mapping edits against branch source."""
    out: dict[str, list[str]] = {}
    current = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:].strip()
            out.setdefault(current, [])
        elif line.startswith("@@ ") and current:
            parts = line.split(" ")
            plus_part = parts[2].lstrip("+")
            if "," in plus_part:
                start_s, count_s = plus_part.split(",", 1)
                start, count = int(start_s), int(count_s)
            else:
                start, count = int(plus_part), 1
            end = start + max(count, 1) - 1
            out[current].append(str(start) if end <= start else f"{start}-{end}")
    return out


def test_disjoint_hunks_callee_caller_semantic_conflict(tmp_path: Path) -> None:
    """Two PRs >40 lines apart merge cleanly (exit 0) and report DISJOINT, yet crash at runtime."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"pipeline.py": BASE_PIPELINE_PY})

    # Branch A: changes `parse_timeout` contract near top of file (`"none"` -> `None`).
    assert _git(repo, "checkout", "-b", "pr-a-nullable-timeout").returncode == 0
    src_a = BASE_PIPELINE_PY.replace(
        "def parse_timeout(raw: str) -> int:\n"
        '    """Parse a timeout string into positive seconds (default 30)."""\n'
        "    cleaned = raw.strip().lower()\n"
        '    if cleaned in ("", "none"):\n'
        "        return 30",
        "def parse_timeout(raw: str) -> int | None:\n"
        '    """Parse a timeout string into positive seconds, or None for unbounded."""\n'
        "    cleaned = raw.strip().lower()\n"
        '    if cleaned in ("", "none"):\n'
        "        return None",
    )
    (repo / "pipeline.py").write_text(src_a, encoding="utf-8")
    assert _git(repo, "commit", "-am", "feat: return None for unbounded timeout").returncode == 0

    # Branch A passes its own behavioral expectation independently.
    mod_a = _load_module(repo / "pipeline.py", "pipeline_a")
    assert mod_a.parse_timeout("none") is None
    assert mod_a.parse_timeout("15") == 15

    diff_a = _git(repo, "diff", "--unified=0", "main", "pr-a-nullable-timeout").stdout
    base_hunks_a = parse_unified_diff_hunks(diff_a)["pipeline.py"]
    post_hunks_a = _new_hunk_ranges_from_diff(diff_a)["pipeline.py"]

    # Branch B: adds a new caller at the bottom of the file assuming `parse_timeout` returns `int`.
    assert _git(repo, "checkout", "main").returncode == 0
    assert _git(repo, "checkout", "-b", "pr-b-retry-window").returncode == 0
    src_b = (
        BASE_PIPELINE_PY
        + "\n\ndef compute_retry_window(raw_timeout: str) -> int:\n"
        '    """Reserve 5s buffer on top of parsed timeout."""\n'
        "    return parse_timeout(raw_timeout) + 5\n"
    )
    (repo / "pipeline.py").write_text(src_b, encoding="utf-8")
    assert _git(repo, "commit", "-am", "feat: add compute_retry_window helper").returncode == 0

    # Branch B passes its own behavioral expectation independently.
    mod_b = _load_module(repo / "pipeline.py", "pipeline_b")
    assert mod_b.compute_retry_window("none") == 35
    assert mod_b.compute_retry_window("10") == 15

    diff_b = _git(repo, "diff", "--unified=0", "main", "pr-b-retry-window").stdout
    base_hunks_b = parse_unified_diff_hunks(diff_b)["pipeline.py"]
    post_hunks_b = _new_hunk_ranges_from_diff(diff_b)["pipeline.py"]

    # 1. Textual hunk proximity (v0.3.3): unambiguously DISJOINT (>40 lines apart).
    cmp_res = compare_hunk_ranges(base_hunks_a, base_hunks_b)
    assert cmp_res["status"] == "DISJOINT"
    assert cmp_res["min_distance"] >= 40

    # Verify check_local_branch() classifies this as LOW textual risk (not HIGH).
    db_path = tmp_path / "semantic.rl"
    with ContriberossGraph(db_path) as g:
        g.ensure_schema()
        g.upsert_repo("demo/repo", default_branch="main")
        g.upsert_file("pipeline.py", category="source")
        g.upsert_pr(
            repo="demo/repo",
            number=101,
            title="feat: return None for unbounded timeout",
            state="open",
            author="alice",
            head_ref="pr-a-nullable-timeout",
            base_ref="main",
            url="https://github.com/demo/repo/pull/101",
        )
        g.link_pr_touches("demo/repo#101", "pipeline.py", additions=2, deletions=2, hunks=base_hunks_a)

        report = check_local_branch(g, {"pipeline.py": base_hunks_b}, branch="pr-b-retry-window")
        assert len(report.conflicts) == 1
        assert report.conflicts[0].risk == "LOW"
        assert report.conflicts[0].hunk_status == "DISJOINT"

    # 2. Real git merge succeeds cleanly with exit code 0 (zero textual merge conflict).
    merge_res = _git(repo, "merge", "--no-edit", "pr-a-nullable-timeout")
    assert merge_res.returncode == 0, merge_res.stderr

    # 3. Yet executing the merged module crashes because disjoint hunks broke the same assumption.
    merged_src = (repo / "pipeline.py").read_text(encoding="utf-8")
    mod_merged = _load_module(repo / "pipeline.py", "pipeline_merged")
    with pytest.raises(TypeError):
        mod_merged.compute_retry_window("none")

    # 4. AST symbol + call-edge proof: immediately catches 1-hop semantic coupling across 40+ lines.
    coupling = _detect_ast_semantic_coupling(src_a, post_hunks_a, src_b, post_hunks_b, merged_src)
    assert coupling["symbols_a"] == {"parse_timeout"}
    assert coupling["symbols_b"] == {"compute_retry_window"}
    assert coupling["shared_symbols"] == set()
    assert coupling["coupled_calls"] == {("compute_retry_window", "parse_timeout")}


def test_disjoint_hunks_same_long_function_scope(tmp_path: Path) -> None:
    """Two edits >15 lines apart inside one long function report DISJOINT yet share AST scope."""
    repo = tmp_path / "repo_long"
    _init_git_repo(repo, {"reconcile.py": LONG_FUNCTION_PY})

    # Branch A: removes `if item is None: continue` near top of `reconcile_rows`.
    assert _git(repo, "checkout", "-b", "pr-a-preserve-none").returncode == 0
    src_a = LONG_FUNCTION_PY.replace(
        "        if item is None:\n"
        "            continue\n"
        "        cleaned.append(item.strip())",
        "        cleaned.append(item.strip() if item is not None else None)",  # type: ignore[arg-type]
    )
    (repo / "reconcile.py").write_text(src_a, encoding="utf-8")
    assert _git(repo, "commit", "-am", "feat: preserve None placeholders").returncode == 0
    diff_a = _git(repo, "diff", "--unified=0", "main", "pr-a-preserve-none").stdout
    base_hunks_a = parse_unified_diff_hunks(diff_a)["reconcile.py"]
    post_hunks_a = _new_hunk_ranges_from_diff(diff_a)["reconcile.py"]

    # Branch B: changes bottom formatting inside the same function (>15 lines below).
    assert _git(repo, "checkout", "main").returncode == 0
    assert _git(repo, "checkout", "-b", "pr-b-prefix-rows").returncode == 0
    src_b = LONG_FUNCTION_PY.replace(
        "        result.append(row.upper())",
        '        result.append(f"ROW:{row.upper()}")',
    )
    (repo / "reconcile.py").write_text(src_b, encoding="utf-8")
    assert _git(repo, "commit", "-am", "feat: prefix formatted rows").returncode == 0
    diff_b = _git(repo, "diff", "--unified=0", "main", "pr-b-prefix-rows").stdout
    base_hunks_b = parse_unified_diff_hunks(diff_b)["reconcile.py"]
    post_hunks_b = _new_hunk_ranges_from_diff(diff_b)["reconcile.py"]

    # Line proximity sees DISJOINT (>15 lines apart), git merge succeeds, merged runtime crashes.
    cmp_res = compare_hunk_ranges(base_hunks_a, base_hunks_b)
    assert cmp_res["status"] == "DISJOINT"
    assert cmp_res["min_distance"] >= 15

    assert _git(repo, "merge", "--no-edit", "pr-a-preserve-none").returncode == 0
    merged_src = (repo / "reconcile.py").read_text(encoding="utf-8")
    mod_merged = _load_module(repo / "reconcile.py", "reconcile_merged")
    with pytest.raises(AttributeError):
        mod_merged.reconcile_rows(["alpha", None])

    # AST symbol-scope mapping catches that both PRs mutated the same enclosing function.
    coupling = _detect_ast_semantic_coupling(src_a, post_hunks_a, src_b, post_hunks_b, merged_src)
    assert coupling["shared_symbols"] == {"reconcile_rows"}


def test_disjoint_hunks_truly_independent_stays_clean(tmp_path: Path) -> None:
    """Control case: independent helpers stay DISJOINT with zero AST symbol or call coupling."""
    repo = tmp_path / "repo_ctrl"
    _init_git_repo(repo, {"pipeline.py": BASE_PIPELINE_PY})

    assert _git(repo, "checkout", "-b", "pr-a-label").returncode == 0
    src_a = BASE_PIPELINE_PY.replace(
        'return name.strip().lower().replace(" ", "-")',
        'return name.strip().lower().replace(" ", "_")',
    )
    (repo / "pipeline.py").write_text(src_a, encoding="utf-8")
    assert _git(repo, "commit", "-am", "feat: underscore labels").returncode == 0
    diff_a = _git(repo, "diff", "--unified=0", "main", "pr-a-label").stdout
    base_hunks_a = parse_unified_diff_hunks(diff_a)["pipeline.py"]
    post_hunks_a = _new_hunk_ranges_from_diff(diff_a)["pipeline.py"]

    assert _git(repo, "checkout", "main").returncode == 0
    assert _git(repo, "checkout", "-b", "pr-b-backoff").returncode == 0
    src_b = BASE_PIPELINE_PY.replace(
        "def build_backoff_schedule(attempts: int, base_sec: int = 2) -> list[int]:",
        "def build_backoff_schedule(attempts: int, base_sec: int = 3) -> list[int]:",
    )
    (repo / "pipeline.py").write_text(src_b, encoding="utf-8")
    assert _git(repo, "commit", "-am", "feat: tune default backoff base").returncode == 0
    diff_b = _git(repo, "diff", "--unified=0", "main", "pr-b-backoff").stdout
    base_hunks_b = parse_unified_diff_hunks(diff_b)["pipeline.py"]
    post_hunks_b = _new_hunk_ranges_from_diff(diff_b)["pipeline.py"]

    cmp_res = compare_hunk_ranges(base_hunks_a, base_hunks_b)
    assert cmp_res["status"] == "DISJOINT"
    assert cmp_res["min_distance"] >= 20

    assert _git(repo, "merge", "--no-edit", "pr-a-label").returncode == 0
    merged_src = (repo / "pipeline.py").read_text(encoding="utf-8")
    coupling = _detect_ast_semantic_coupling(src_a, post_hunks_a, src_b, post_hunks_b, merged_src)
    assert coupling["shared_symbols"] == set()
    assert coupling["coupled_calls"] == set()
