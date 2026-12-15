"""Local repository graph scanner: governance, CODEOWNERS, workflows, AST/code refs, git co-change."""

from __future__ import annotations

import ast
from collections import Counter
from fnmatch import fnmatch
from itertools import combinations
from pathlib import Path
import re
import subprocess
from typing import Any

import yaml

from contribeross.graph import ContriberossGraph, normalize_repo_path
from contribeross.graph_algos import find_cycles

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

_EXT_LANG = {
    ".py": "python",
    ".rs": "rust",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".md": "markdown",
    ".rst": "rst",
    ".sh": "shell",
    ".toml": "toml",
    ".js": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".sql": "sql",
}

_GITHUB_URL_LOGIN_RE = re.compile(r"https?://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})\b")
_AT_LOGIN_RE = re.compile(r"(?:^|[\s(|\[,])@([A-Za-z0-9][A-Za-z0-9-]{0,38})\b")
_RUST_MOD_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;")
_RUST_USE_CRATE_RE = re.compile(r"^\s*use\s+crate::([A-Za-z_][A-Za-z0-9_]*)")
_WORKFLOW_REF_RE = re.compile(
    r"""\b(?:workflow[_ ]?name|WORKFLOW[_ ]?NAME|workflow)\s{0,4}(?:==|!=|=|:)\s{0,4}["']([^"'\n]{3,80})["']"""
)
_WORKFLOW_RUN_NAME_RE = re.compile(
    r"""\[\s{0,2}["']name["']\s{0,2}\]\s{0,4}(?:==|!=)\s{0,4}["']([^"'\n]{3,80})["']"""
)
_QUOTED_PATH_RE = re.compile(r"""["']([A-Za-z0-9_./-]+\.(?:py|sh|rs|yml|yaml|toml))["']""")
_LOCAL_USES_RE = re.compile(r"^\./(.+)$")


_SCRIPT_EXTS = frozenset({".py", ".sh", ".bash", ".zsh", ".rb", ".js", ".cjs", ".mjs", ".ps1", ".pl"})


def classify_file(rel_path: str) -> tuple[str, str]:
    """Return (language, category) for a repository-relative path."""
    p = Path(rel_path)
    ext = p.suffix.lower()
    lang = _EXT_LANG.get(ext, "")
    parts = p.parts
    lower = rel_path.lower()

    if lower.startswith(".github/workflows/"):
        return lang or "yaml", "workflow"
    if lower.startswith(".github/actions/"):
        return lang or "yaml", "action"
    if p.name in ("CODEOWNERS", "GOVERNANCE.md", "MAINTAINERS.md", "MAINTAINERS") or lower.endswith(
        "governance.md"
    ):
        return lang or "markdown", "governance"
    if parts and parts[0] in ("tests", "test") or "test_" in p.name or p.name.endswith("_test.rs"):
        return lang, "test"
    if parts and parts[0] in ("dev", "scripts", "tools", "ci") and ext in _SCRIPT_EXTS:
        return lang, "script"
    if parts and parts[0] in ("docs", "doc"):
        return lang, "docs"
    if p.name in ("Cargo.toml", "pyproject.toml", "package.json", "Makefile", "justfile"):
        return lang, "manifest"
    if lang in ("python", "rust", "javascript", "typescript", "sql") or ext in (".cpp", ".hpp", ".cc", ".c", ".h", ".go"):
        return lang or ext.lstrip("."), "source"
    return lang, "other"


def _read_text_safe(path: Path, max_bytes: int = 512_000) -> str:
    try:
        raw = path.read_bytes()[:max_bytes]
    except (FileNotFoundError, OSError):
        return ""
    return raw.decode("utf-8", errors="ignore")


def parse_governance_markdown(text: str, default_role: str = "Maintainer") -> list[tuple[str, str, str]]:
    """Extract (login, role, display_name) tuples from GOVERNANCE.md / MAINTAINERS.md.

    Handles both Apache-style tables (`| Name | [@handle](https://github.com/handle) | ... |`)
    and bullet lists (`- @handle` or `- Name (@handle)`).
    """
    results: dict[str, tuple[str, str]] = {}
    current_role = default_role

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            heading = line.lstrip("#").strip().lower()
            if "pmc" in heading:
                current_role = "PMC"
            elif "committer" in heading:
                current_role = "Committer"
            elif "maintainer" in heading:
                current_role = "Maintainer"
            elif "reviewer" in heading or "triage" in heading:
                current_role = "Reviewer"
            continue

        # Table row parsing (e.g., Apache DataFusion governance.md)
        if line.startswith("|") and line.endswith("|") and "---" not in line:
            cells = [c.strip() for c in line.strip("|").split("|")]
            if not cells or cells[0].lower() in ("name", "github", "handle", "apache id", "member"):
                continue
            display_name = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cells[0]).strip()
            row_role = current_role
            joined_lower = " ".join(cells).lower()
            if "pmc chair" in joined_lower:
                row_role = "PMC Chair"
            elif "pmc" in joined_lower:
                row_role = "PMC"
            elif "committer" in joined_lower:
                row_role = "Committer"
            elif "maintainer" in joined_lower:
                row_role = "Maintainer"

            logins: list[str] = []
            for cell in cells:
                logins.extend(_GITHUB_URL_LOGIN_RE.findall(cell))
                logins.extend(_AT_LOGIN_RE.findall(cell))
            for login in logins:
                if login.lower() not in ("apache", "github", "issues", "pulls"):
                    results[login] = (row_role, display_name)
            continue

        # Bullet list parsing
        if line.startswith(("-", "*")):
            logins = _GITHUB_URL_LOGIN_RE.findall(line) + _AT_LOGIN_RE.findall(line)
            for login in logins:
                if login.lower() not in ("apache", "github", "issues", "pulls"):
                    results.setdefault(login, (current_role, ""))

    return [(login, role, name) for login, (role, name) in sorted(results.items())]


def parse_codeowners(text: str) -> list[tuple[str, list[str]]]:
    """Parse CODEOWNERS into list of (pattern, [owner_logins])."""
    entries: list[tuple[str, list[str]]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        pattern = parts[0]
        owners = [p.lstrip("@") for p in parts[1:] if p.startswith("@") and "/" not in p]
        if owners:
            entries.append((pattern, owners))
    return entries


def _codeowners_match(pattern: str, rel_path: str) -> bool:
    clean_pat = pattern.lstrip("/")
    if clean_pat.endswith("/"):
        return rel_path.startswith(clean_pat) or f"/{clean_pat}" in f"/{rel_path}"
    if "/" not in clean_pat:
        return fnmatch(Path(rel_path).name, clean_pat) or fnmatch(rel_path, clean_pat)
    return fnmatch(rel_path, clean_pat) or rel_path.startswith(clean_pat.rstrip("*"))


def _list_repo_files(repo_root: Path, max_files: int = 12_000) -> list[str]:
    """List repository-relative paths, preferring `git ls-files` when available."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            files = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
            return files[:max_files]
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        pass

    found: list[str] = []
    for path in repo_root.rglob("*"):
        if len(found) >= max_files:
            break
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        if path.is_file():
            found.append(path.relative_to(repo_root).as_posix())
    return sorted(found)


def _extract_workflow_branches(text: str, doc: Any) -> list[str]:
    """Extract target git branch names pushed by a workflow (without polynomial regexes)."""
    branches: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if "git push" in line:
            tokens = line.split()
            for idx, tok in enumerate(tokens):
                if tok == "push":
                    tail = [t.strip("'\"") for t in tokens[idx + 1 :] if not t.startswith("-")]
                    for arg in tail:
                        if ":" in arg:
                            dst = arg.rsplit(":", 1)[1].strip()
                            if dst and dst not in ("HEAD",):
                                branches.add(dst.removeprefix("refs/heads/"))
                    if len(tail) >= 2 and ":" not in tail[1]:
                        dst = tail[1].removeprefix("refs/heads/")
                        if dst and dst not in ("HEAD", "--tags"):
                            branches.add(dst)
                    break
        if "reusable-publish-badge.yml" in line:
            branches.add("badges")
    if isinstance(doc, dict):
        jobs = doc.get("jobs")
        if isinstance(jobs, dict):
            for job_cfg in jobs.values():
                if not isinstance(job_cfg, dict):
                    continue
                with_cfg = job_cfg.get("with")
                if isinstance(with_cfg, dict):
                    b_val = with_cfg.get("publish_branch") or with_cfg.get("branch")
                    if isinstance(b_val, str) and b_val.strip() and "${{" not in b_val:
                        branches.add(b_val.strip())
    return sorted(branches)


def _extract_job_needs_cycles(doc: Any) -> list[str]:
    """Detect intra-workflow job `needs:` cycles via Tarjan SCC."""
    if not isinstance(doc, dict):
        return []
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return []
    adj: dict[str, set[str]] = {}
    for job_id, cfg in jobs.items():
        jid = str(job_id).strip()
        if not jid:
            continue
        adj.setdefault(jid, set())
        if not isinstance(cfg, dict):
            continue
        needs = cfg.get("needs")
        if isinstance(needs, str) and needs.strip():
            adj[jid].add(needs.strip())
        elif isinstance(needs, list):
            for dep in needs:
                if isinstance(dep, str) and dep.strip():
                    adj[jid].add(dep.strip())
    return [" -> ".join(cycle_path) for cycle_path, _members in find_cycles(adj)]


def _scan_workflows(
    repo_root: Path,
    rel_files: list[str],
    file_set: set[str],
    graph: ContriberossGraph,
) -> tuple[set[str], int]:
    """Ingest GitHub Actions workflows, CALLS_FILE, CALLS_WORKFLOW, job cycles, and branch-write targets."""
    workflow_names: set[str] = set()
    name_to_path: dict[str, str] = {}
    pending_wf_runs: list[tuple[str, str]] = []
    pending_wf_calls: list[tuple[str, str]] = []
    edge_count = 0
    script_candidates = [
        f
        for f in rel_files
        if f.endswith((".py", ".sh", ".rs", ".js", ".ts"))
        and not f.startswith(".github/")
    ]

    wf_files = [
        f
        for f in rel_files
        if f.startswith(".github/workflows/") and f.endswith((".yml", ".yaml"))
    ]
    for wf_rel in wf_files:
        text = _read_text_safe(repo_root / wf_rel)
        if not text:
            continue
        wf_name = Path(wf_rel).stem
        triggers: list[str] = []
        conc_group = ""
        doc: Any = None
        try:
            doc = yaml.safe_load(text)
            if isinstance(doc, dict):
                if isinstance(doc.get("name"), str) and doc["name"].strip():
                    wf_name = doc["name"].strip()
                on_field = doc.get("on") if "on" in doc else doc.get(True)
                if isinstance(on_field, dict):
                    triggers = [str(k) for k in on_field]
                    wf_run = on_field.get("workflow_run")
                    if isinstance(wf_run, dict):
                        upstreams = wf_run.get("workflows")
                        if isinstance(upstreams, list):
                            for up_name in upstreams:
                                if isinstance(up_name, str) and up_name.strip():
                                    pending_wf_runs.append((up_name.strip(), wf_rel))
                elif isinstance(on_field, list):
                    triggers = [str(x) for x in on_field]
                elif isinstance(on_field, str):
                    triggers = [on_field]
                conc = doc.get("concurrency")
                if isinstance(conc, str):
                    conc_group = conc.strip()
                elif isinstance(conc, dict) and isinstance(conc.get("group"), str):
                    conc_group = conc["group"].strip()
                jobs = doc.get("jobs")
                if isinstance(jobs, dict):
                    for job_cfg in jobs.values():
                        if not isinstance(job_cfg, dict):
                            continue
                        uses_val = job_cfg.get("uses")
                        if isinstance(uses_val, str):
                            clean_uses = uses_val.strip().strip("'\"")
                            m_loc = _LOCAL_USES_RE.match(clean_uses)
                            if m_loc:
                                target_wf = normalize_repo_path(m_loc.group(1))
                                if target_wf.startswith(".github/workflows/") and target_wf.endswith((".yml", ".yaml")):
                                    pending_wf_calls.append((wf_rel, target_wf))
        except yaml.YAMLError:
            pass

        workflow_names.add(wf_name)
        name_to_path[wf_name] = wf_rel
        writes_branches = _extract_workflow_branches(text, doc)
        job_cycles = _extract_job_needs_cycles(doc)
        graph.upsert_workflow(
            wf_name,
            wf_rel,
            triggers=triggers,
            concurrency_group=conc_group,
            writes_branches=writes_branches,
            job_needs_cycles=job_cycles,
        )

        # Link workflow -> local composite actions (uses: ./.github/actions/...)
        for line in text.splitlines():
            stripped = line.strip()
            if "uses:" in stripped:
                _, _, rhs = stripped.partition("uses:")
                target = rhs.strip().strip("'\"")
                m = _LOCAL_USES_RE.match(target)
                if m:
                    action_dir = m.group(1).rstrip("/")
                    if action_dir.startswith(".github/workflows/") and action_dir.endswith((".yml", ".yaml")):
                        pending_wf_calls.append((wf_rel, normalize_repo_path(action_dir)))
                        continue
                    for cand in (f"{action_dir}/action.yml", f"{action_dir}/action.yaml", action_dir):
                        if cand in file_set:
                            graph.link_workflow_calls_file(wf_rel, cand)
                            edge_count += 1
                            break

        # Link workflow -> repo scripts mentioned directly in workflow YAML
        for cand in script_candidates:
            if cand in text:
                graph.link_workflow_calls_file(wf_rel, cand)
                edge_count += 1

    for caller_wf, callee_wf in sorted(set(pending_wf_calls)):
        if callee_wf in file_set:
            graph.link_workflow_calls_workflow(caller_wf, callee_wf, kind="workflow_call")
            edge_count += 1

    for up_name, downstream_wf in pending_wf_runs:
        up_path = name_to_path.get(up_name)
        if up_path:
            graph.link_workflow_calls_workflow(up_path, downstream_wf, kind="workflow_run")
            edge_count += 1

    return workflow_names, edge_count


def _resolve_python_module_targets(
    parts: list[str],
    *,
    rel: str,
    rel_dir: Path,
    in_python_pkg: bool,
    file_set: set[str],
    base_dir: Path | None = None,
) -> list[str]:
    if not parts:
        return []
    rel_mod = Path(*parts)
    roots: list[Path] = []
    if base_dir is not None:
        roots.append(base_dir)
    else:
        roots.extend([Path("."), Path("src")])
        if not in_python_pkg:
            roots.append(rel_dir)
    hits: list[str] = []
    for root_prefix in roots:
        for cand in (
            (root_prefix / rel_mod).with_suffix(".py").as_posix(),
            (root_prefix / rel_mod / "__init__.py").as_posix(),
        ):
            norm = normalize_repo_path(cand)
            if norm in file_set and norm != rel:
                hits.append(norm)
    return hits


def _scan_python_imports(
    repo_root: Path,
    py_files: list[str],
    file_set: set[str],
    graph: ContriberossGraph,
) -> int:
    """Parse Python ASTs and connect local imports & Sphinx extensions via REFERENCES edges."""
    stem_to_paths: dict[str, list[str]] = {}
    for rel in py_files:
        stem = Path(rel).stem
        if stem != "__init__":
            stem_to_paths.setdefault(stem, []).append(rel)

    edges = 0
    for rel in py_files:
        text = _read_text_safe(repo_root / rel)
        if not text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue

        rel_dir = Path(rel).parent
        in_python_pkg = normalize_repo_path((rel_dir / "__init__.py").as_posix()) in file_set
        imported_stems: set[str] = set()
        resolved_targets: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = [p for p in alias.name.split(".") if p]
                    if parts:
                        resolved_targets.update(
                            _resolve_python_module_targets(
                                parts,
                                rel=rel,
                                rel_dir=rel_dir,
                                in_python_pkg=in_python_pkg,
                                file_set=file_set,
                            )
                        )
                        if not in_python_pkg:
                            imported_stems.add(parts[0])
                            imported_stems.add(parts[-1])
            elif isinstance(node, ast.ImportFrom):
                base_dir: Path | None = None
                if getattr(node, "level", 0) > 0:
                    cur = rel_dir
                    for _ in range(int(node.level) - 1):
                        cur = cur.parent
                    base_dir = cur
                mod_parts = [p for p in (node.module or "").split(".") if p]
                if mod_parts:
                    resolved_targets.update(
                        _resolve_python_module_targets(
                            mod_parts,
                            rel=rel,
                            rel_dir=rel_dir,
                            in_python_pkg=in_python_pkg,
                            file_set=file_set,
                            base_dir=base_dir,
                        )
                    )
                    if not in_python_pkg:
                        imported_stems.add(mod_parts[-1])
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    resolved_targets.update(
                        _resolve_python_module_targets(
                            [*mod_parts, alias.name],
                            rel=rel,
                            rel_dir=rel_dir,
                            in_python_pkg=in_python_pkg,
                            file_set=file_set,
                            base_dir=base_dir,
                        )
                    )

        for target in sorted(resolved_targets):
            graph.link_file_reference(rel, target, kind="python_import")
            if classify_file(rel)[1] == "test" and classify_file(target)[1] != "test":
                graph.link_file_tests(rel, target)
            edges += 1

        # Sphinx conf.py `extensions = [...]` or sibling module strings
        if Path(rel).name == "conf.py":
            for stem, targets in stem_to_paths.items():
                if f'"{stem}"' in text or f"'{stem}'" in text:
                    for target in targets:
                        if target != rel:
                            graph.link_file_reference(rel, target, kind="sphinx_extension")
                            edges += 1

        for stem in imported_stems:
            for target in stem_to_paths.get(stem, []):
                if target != rel and target not in resolved_targets and (
                    Path(target).parent == rel_dir
                    or target.startswith(f"src/{stem}")
                    or target.startswith(f"{stem}/")
                ):
                    graph.link_file_reference(rel, target, kind="python_import")
                    if classify_file(rel)[1] == "test" and classify_file(target)[1] != "test":
                        graph.link_file_tests(rel, target)
                    edges += 1

    return edges


def _scan_rust_and_script_refs(
    repo_root: Path,
    rel_files: list[str],
    file_set: set[str],
    workflow_names: set[str],
    graph: ContriberossGraph,
) -> tuple[int, int]:
    """Connect Rust mod/use declarations, test-to-source TESTS edges, script refs, and dangling workflow refs."""
    edges = 0
    test_edges = 0
    script_files = [
        f for f in rel_files if f.startswith(("dev/", "scripts/", "tools/", "ci/", "docs/"))
    ]

    # Index non-test stems so `test_<stem>.py` / `<stem>_test.rs` link via TESTS edges
    source_by_stem: dict[str, list[str]] = {}
    for rel in rel_files:
        _, cat = classify_file(rel)
        if cat != "test" and Path(rel).suffix in (".py", ".rs"):
            stem = Path(rel).stem
            if stem not in ("__init__", "mod", "lib", "main"):
                source_by_stem.setdefault(stem, []).append(rel)

    for rel in rel_files:
        p = Path(rel)
        # Name-based test -> source matching (e.g. docs/test_rustdoc_trim.py -> docs/rustdoc_trim.py)
        if classify_file(rel)[1] == "test" and p.suffix in (".py", ".rs"):
            stem = p.stem
            base_stem = ""
            if stem.startswith("test_"):
                base_stem = stem[5:]
            elif stem.endswith("_test"):
                base_stem = stem[:-5]
            if base_stem:
                for target in source_by_stem.get(base_stem, []):
                    if Path(target).suffix == p.suffix:
                        graph.link_file_tests(rel, target)
                        test_edges += 1

        if p.suffix == ".rs":
            text = _read_text_safe(repo_root / rel, max_bytes=128_000)
            for line in text.splitlines():
                m = _RUST_MOD_RE.match(line)
                if m:
                    mod_name = m.group(1)
                    for cand in (
                        (p.parent / f"{mod_name}.rs").as_posix(),
                        (p.parent / mod_name / "mod.rs").as_posix(),
                    ):
                        if cand in file_set:
                            graph.link_file_reference(rel, cand, kind="rust_mod")
                            edges += 1
                            break
                u = _RUST_USE_CRATE_RE.match(line)
                if u:
                    mod_name = u.group(1)
                    for target in source_by_stem.get(mod_name, []):
                        if target != rel and target.endswith(".rs") and Path(target).parent == p.parent:
                            graph.link_file_reference(rel, target, kind="rust_use")
                            edges += 1
        elif rel in script_files or p.name in ("Makefile", "justfile", "pyproject.toml"):
            text = _read_text_safe(repo_root / rel, max_bytes=128_000)
            if not text:
                continue
            # Check quoted path references to sibling scripts/files
            for match in _QUOTED_PATH_RE.findall(text):
                clean = normalize_repo_path(match)
                if clean in file_set and clean != rel:
                    graph.link_file_reference(rel, clean, kind="script_ref")
                    edges += 1
            # Detect scripts looking up a GitHub Actions workflow name that no longer exists
            if workflow_names and p.suffix in (".py", ".sh"):
                candidates = list(_WORKFLOW_REF_RE.findall(text))
                if "workflow_runs" in text or "actions/runs" in text:
                    candidates.extend(_WORKFLOW_RUN_NAME_RE.findall(text))
                for wf_ref in candidates:
                    if wf_ref not in workflow_names and not wf_ref.endswith((".yml", ".yaml")):
                        graph.mark_missing_workflow_ref(rel, wf_ref)
                        break

    return edges, test_edges


def _scan_git_co_changes(
    repo_root: Path,
    file_set: set[str],
    graph: ContriberossGraph,
    max_commits: int = 200,
    min_co_changes: int = 2,
) -> int:
    """Mine recent git history for CO_CHANGED_WITH edges between files."""
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "log",
                f"-n{max_commits}",
                "--name-only",
                "--pretty=format:---COMMIT---",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return 0
    if proc.returncode != 0:
        return 0

    pair_counts: Counter[tuple[str, str]] = Counter()
    current: list[str] = []
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if line == "---COMMIT---":
            if 2 <= len(current) <= 20:
                for a, b in combinations(sorted(set(current)), 2):
                    pair_counts[(a, b)] += 1
            current = []
        elif line and line in file_set:
            current.append(line)
    if 2 <= len(current) <= 20:
        for a, b in combinations(sorted(set(current)), 2):
            pair_counts[(a, b)] += 1

    edges = 0
    for (a, b), count in pair_counts.items():
        if count >= min_co_changes:
            graph.link_co_changed(a, b, count)
            edges += 1
    return edges


def scan_local_repo(
    repo_root: str | Path,
    repo_full_name: str,
    graph: ContriberossGraph,
    focus_prefixes: tuple[str, ...] | None = None,
    max_commits: int = 200,
) -> dict[str, Any]:
    """Scan a local git checkout and populate governance, workflow, code-ref, and co-change edges."""
    root = Path(repo_root).resolve()
    all_files = _list_repo_files(root)
    if focus_prefixes:
        rel_files = [
            f
            for f in all_files
            if f.startswith(focus_prefixes)
            or f.startswith((".github/", "docs/"))
            or Path(f).name in ("CODEOWNERS", "GOVERNANCE.md", "MAINTAINERS.md", "Cargo.toml", "pyproject.toml")
        ]
    else:
        rel_files = all_files

    file_set = set(rel_files)
    graph.upsert_repo(repo_full_name)

    for rel in rel_files:
        lang, cat = classify_file(rel)
        graph.upsert_file(rel, language=lang, category=cat, exists_in_head=True)

    # 1. Governance files
    gov_count = 0
    gov_candidates = [
        f
        for f in rel_files
        if Path(f).name.lower() in ("governance.md", "maintainers.md", "maintainers")
    ]
    for gov_rel in gov_candidates:
        text = _read_text_safe(root / gov_rel)
        for login, role, display_name in parse_governance_markdown(text):
            graph.link_governs(login, repo_full_name, role, gov_rel, display_name=display_name)
            gov_count += 1

    # 2. CODEOWNERS
    owner_edges = 0
    for co_rel in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
        if co_rel in file_set:
            entries = parse_codeowners(_read_text_safe(root / co_rel))
            for pattern, owners in entries:
                matched = [f for f in rel_files if _codeowners_match(pattern, f)][:200]
                for target in matched:
                    for login in owners:
                        graph.link_owns_path(login, target, pattern)
                        owner_edges += 1

    # 3. Workflows + composite actions
    workflow_names, wf_edges = _scan_workflows(root, rel_files, file_set, graph)

    # 4. Python imports & Sphinx extensions
    py_files = [f for f in rel_files if f.endswith(".py")]
    py_edges = _scan_python_imports(root, py_files, file_set, graph)

    # 5. Rust mods + test edges + script refs + dangling workflow refs
    other_edges, test_edges = _scan_rust_and_script_refs(root, rel_files, file_set, workflow_names, graph)

    # 5b. Markdown runbooks (README.md, docs/**/*.md, dev/**/README.md) referencing scripts
    md_edges = 0
    script_files = [f for f in rel_files if Path(f).suffix.lower() in _SCRIPT_EXTS and f.startswith(("dev/", "scripts/", "tools/", "ci/"))]
    script_by_name: dict[str, list[str]] = {}
    for sf in script_files:
        script_by_name.setdefault(Path(sf).name, []).append(sf)
    if script_by_name:
        for md in rel_files:
            if not md.lower().endswith(".md"):
                continue
            md_text = _read_text_safe(root / md, max_bytes=128_000)
            if not md_text:
                continue
            md_dir = str(Path(md).parent)
            for sname, candidates in script_by_name.items():
                if sname not in md_text:
                    continue
                for cand in candidates:
                    if cand in md_text or (md_dir != "." and cand.startswith(f"{md_dir}/")):
                        graph.link_file_reference(md, cand, kind="docs_runbook")
                        md_edges += 1

    # 6. Git co-change history
    co_change_edges = _scan_git_co_changes(root, file_set, graph, max_commits=max_commits)

    return {
        "files_indexed": len(rel_files),
        "governance_roles": gov_count,
        "codeowner_edges": owner_edges,
        "workflows": len(workflow_names),
        "workflow_edges": wf_edges,
        "code_ref_edges": py_edges + other_edges + md_edges,
        "test_edges": test_edges,
        "co_change_edges": co_change_edges,
    }
