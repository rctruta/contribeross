"""Local git-branch pre-submission check and unified PR conflict check engine.

Enables two zero-friction daily workflows over an embedded Relate `.rl` graph:
1. Contributor pre-PR check (`contribeross check`): parses local `git diff --unified=0`
   files and hunk line ranges against open upstream PRs BEFORE pushing.
2. Maintainer/reviewer PR check (`contribeross check <repo> <pr#>`): instant green pass
   when a PR has 0 open overlaps, or actionable hunk-proximity risk table + `--ui` focus.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from pydantic import BaseModel, Field
import yaml

from contribeross.graph import ContriberossGraph, is_valid_repo_slug, normalize_repo_path
from contribeross.graph_algos import detect_code_import_cycles
from contribeross.preflight import (
    PreflightReport,
    compare_hunk_ranges,
    normalize_iso_utc,
    run_preflight,
)

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_GH_HTTPS_RE = re.compile(r"^https?://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$")
_GH_SSH_RE = re.compile(r"^(?:ssh://)?git@github\.com[:/]([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/@~^-]{1,120}$")


class BranchConflictSummary(BaseModel):
    number: int
    title: str
    state: str = "open"
    draft: bool = False
    author: str = ""
    url: str = ""
    merged_at: str = ""
    risk: str = "MEDIUM"
    hunk_status: str = "unknown"
    recommendation: str = ""
    overlap_details: list[dict[str, Any]] = Field(default_factory=list)


class BranchCheckReport(BaseModel):
    repo: str = ""
    branch: str = ""
    base_ref: str = ""
    merge_base_date: str = ""
    elapsed_ms: float = 0.0
    changed_files: list[str] = Field(default_factory=list)
    verdict: str = "PASS — NO OPEN PR COLLISIONS"
    has_conflicts: bool = False
    has_merge_lag: bool = False
    conflicts: list[BranchConflictSummary] = Field(default_factory=list)
    recent_merged_conflicts: list[BranchConflictSummary] = Field(default_factory=list)
    dead_code_warnings: list[dict[str, str]] = Field(default_factory=list)
    import_cycle_warnings: list[dict[str, Any]] = Field(default_factory=list)
    reviewers: list[dict[str, Any]] = Field(default_factory=list)
    focus_file: str = ""


def parse_github_remote_slug(remote_url: str) -> str | None:
    """Extract a validated GitHub `owner/repo` slug from an HTTPS or SSH remote URL."""
    cleaned = str(remote_url or "").strip()
    if not cleaned:
        return None
    for pat in (_GH_HTTPS_RE, _GH_SSH_RE):
        m = pat.match(cleaned)
        if m:
            slug = m.group(1)
            if is_valid_repo_slug(slug):
                return slug
    return None


def parse_unified_diff_hunks(diff_text: str) -> dict[str, list[str]]:
    """Parse `git diff --unified=0` into `{normalized_path: ['start-end', ...]}` base ranges."""
    result: dict[str, list[str]] = {}
    current_path = ""
    for raw_line in diff_text.splitlines():
        line = raw_line.rstrip("\r")
        if line.startswith("diff --git "):
            m = _DIFF_HEADER_RE.match(line)
            if m:
                cand = normalize_repo_path(m.group(2))
                if not cand:
                    cand = normalize_repo_path(m.group(1))
                current_path = cand
                if current_path and current_path not in result:
                    result[current_path] = []
            else:
                current_path = ""
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target != "/dev/null":
                if target.startswith("b/"):
                    target = target[2:]
                cand = normalize_repo_path(target)
                if cand:
                    current_path = cand
                    result.setdefault(current_path, [])
            continue
        if line.startswith("@@ ") and current_path:
            hm = _HUNK_HEADER_RE.match(line)
            if hm:
                start = int(hm.group(1))
                count = int(hm.group(2)) if hm.group(2) is not None else 1
                if start <= 0:
                    start = int(hm.group(3))
                    count = int(hm.group(4)) if hm.group(4) is not None else 1
                end = start + max(count, 1) - 1
                rng = str(start) if end <= start else f"{start}-{end}"
                if rng not in result[current_path]:
                    result[current_path].append(rng)
    return result


def _run_git(repo_dir: Path, args: list[str], *, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _detect_base_ref(repo_dir: Path, requested: str = "") -> str:
    if requested.strip():
        ref = requested.strip()
        if not _SAFE_REF_RE.match(ref) or ref.startswith("-"):
            raise ValueError(f"Unsafe git base ref: {ref!r}")
        res = _run_git(repo_dir, ["rev-parse", "--verify", "--quiet", ref])
        if res.returncode != 0:
            raise ValueError(f"Git base ref not found: {ref}")
        return ref
    for cand in ("upstream/main", "origin/main", "upstream/master", "origin/master", "main", "master"):
        res = _run_git(repo_dir, ["rev-parse", "--verify", "--quiet", cand])
        if res.returncode == 0:
            return cand
    return "HEAD~1"


def detect_git_repo_slug(repo_dir: str | Path = ".") -> str | None:
    """Detect the GitHub `owner/repo` slug (`upstream` preferred over `origin`) for a local git directory."""
    root_probe = _run_git(Path(repo_dir), ["rev-parse", "--show-toplevel"])
    if root_probe.returncode != 0 or not root_probe.stdout.strip():
        return None
    root = Path(root_probe.stdout.strip())
    for remote in ("upstream", "origin"):
        r = _run_git(root, ["remote", "get-url", remote])
        if r.returncode == 0 and r.stdout.strip():
            slug = parse_github_remote_slug(r.stdout.strip())
            if slug:
                return slug
    return None


def detect_current_github_user(explicit_user: str = "", repo_dir: str | Path | None = None) -> str:
    """Best-effort local-only GitHub login detection (0 network calls).

    Order: explicit flag -> CONTRIBEROSS_USER / GITHUB_ACTOR env -> git config github.user
    -> personal fork `origin` owner (when distinct from `upstream`) -> gh CLI hosts.yml user.
    """
    cleaned = str(explicit_user or "").strip().lstrip("@")
    if cleaned:
        return cleaned

    for env_key in ("CONTRIBEROSS_USER", "GITHUB_ACTOR"):
        val = os.environ.get(env_key, "").strip().lstrip("@")
        if val:
            return val

    target_dir = Path(repo_dir) if repo_dir else Path(".")
    cfg = _run_git(target_dir, ["config", "--get", "github.user"])
    if cfg.returncode == 0 and cfg.stdout.strip():
        return cfg.stdout.strip().lstrip("@")

    # Fork heuristic: if origin and upstream exist with different owners, origin owner is the user.
    up_res = _run_git(target_dir, ["remote", "get-url", "upstream"])
    or_res = _run_git(target_dir, ["remote", "get-url", "origin"])
    if up_res.returncode == 0 and or_res.returncode == 0:
        up_slug = parse_github_remote_slug(up_res.stdout.strip())
        or_slug = parse_github_remote_slug(or_res.stdout.strip())
        if up_slug and or_slug:
            up_owner = up_slug.split("/", 1)[0]
            or_owner = or_slug.split("/", 1)[0]
            if or_owner and or_owner.lower() != up_owner.lower():
                return or_owner

    gh_cfg_root = Path(os.environ.get("GH_CONFIG_DIR") or (Path.home() / ".config" / "gh"))
    hosts_file = gh_cfg_root / "hosts.yml"
    try:
        raw_yaml = hosts_file.read_text(encoding="utf-8")
    except OSError:
        return ""
    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError:
        return ""
    if isinstance(parsed, dict):
        gh_entry = parsed.get("github.com")
        if isinstance(gh_entry, dict):
            user = str(gh_entry.get("user") or "").strip().lstrip("@")
            if user:
                return user
            users_map = gh_entry.get("users")
            if isinstance(users_map, dict) and len(users_map) == 1:
                only_user = str(next(iter(users_map.keys()))).strip().lstrip("@")
                if only_user:
                    return only_user
    return ""


def detect_local_git_context(
    repo_dir: str | Path = ".",
    *,
    base_ref: str = "",
) -> dict[str, Any]:
    """Inspect a local git checkout for its GitHub remote slug, branch, and changed file hunks."""
    root_probe = _run_git(Path(repo_dir), ["rev-parse", "--show-toplevel"])
    if root_probe.returncode != 0:
        raise ValueError(f"Not a git repository: {repo_dir}")
    root = Path(root_probe.stdout.strip())

    br_res = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = br_res.stdout.strip() if br_res.returncode == 0 else "HEAD"

    # Prefer `upstream` over `origin` so contributors on forks check against the upstream repo
    repo_slug = detect_git_repo_slug(root)

    resolved_base = _detect_base_ref(root, requested=base_ref)
    # Use merge-base so we capture both committed branch edits and uncommitted working-tree edits
    mb_res = _run_git(root, ["merge-base", resolved_base, "HEAD"])
    diff_anchor = mb_res.stdout.strip() if mb_res.returncode == 0 and mb_res.stdout.strip() else resolved_base
    mb_date_res = _run_git(root, ["show", "-s", "--format=%cI", diff_anchor])
    merge_base_date = normalize_iso_utc(mb_date_res.stdout) if mb_date_res.returncode == 0 else ""
    diff_res = _run_git(root, ["diff", "--unified=0", diff_anchor])
    if diff_res.returncode != 0:
        raise ValueError(f"git diff failed against {resolved_base}: {diff_res.stderr.strip()}")
    files_hunks = parse_unified_diff_hunks(diff_res.stdout)

    return {
        "root": str(root),
        "repo_slug": repo_slug or "",
        "branch": branch,
        "base_ref": resolved_base,
        "merge_base_date": merge_base_date,
        "files_hunks": files_hunks,
    }


def check_local_branch(
    graph: ContriberossGraph,
    files_hunks: dict[str, list[str]],
    *,
    branch: str = "",
    base_ref: str = "",
    merge_base_date: str = "",
    exclude_pr: int | None = None,
) -> BranchCheckReport:
    """Compare local branch changed files + hunk line ranges against open & recently-merged PRs."""
    t0 = time.perf_counter()
    cutoff_utc = normalize_iso_utc(merge_base_date)
    normalized_map: dict[str, list[str]] = {}
    for raw_p, hunks in files_hunks.items():
        np = normalize_repo_path(raw_p)
        if np:
            normalized_map[np] = [str(h) for h in hunks if h]
    changed_files = sorted(normalized_map.keys())
    if not changed_files:
        repo_rows = graph.execute("MATCH (r:Repo) RETURN r.full_name AS name LIMIT 1")
        repo_name = str(repo_rows[0]["name"]) if repo_rows else ""
        return BranchCheckReport(
            repo=repo_name,
            branch=branch,
            base_ref=base_ref,
            merge_base_date=cutoff_utc,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            changed_files=[],
            verdict="PASS — NO LOCAL CHANGES DETECTED",
            has_conflicts=False,
        )

    effective_exclude = exclude_pr
    if effective_exclude is None and branch and branch not in ("main", "master", "HEAD"):
        own_pr = graph.execute(
            "MATCH (p:PullRequest {state: 'open'}) WHERE coalesce(p.head_ref, '') = $br RETURN p.number AS n LIMIT 1",
            {"br": branch},
        )
        if own_pr and own_pr[0].get("n") is not None:
            effective_exclude = int(own_pr[0]["n"])

    rep: PreflightReport = run_preflight(graph, target_files=changed_files, exclude_pr=effective_exclude)
    conflicts: list[BranchConflictSummary] = []

    for hit in rep.collisions:
        if hit.kind != "open_pr_file_overlap":
            continue
        enriched_details: list[dict[str, Any]] = []
        statuses: list[str] = []
        for raw_d in hit.overlap_details:
            d = dict(raw_d)
            fp = str(d.get("path") or "")
            local_hunks = normalized_map.get(fp, [])
            other_hunks = [str(h) for h in (d.get("other_hunks") or []) if h]
            cmp_res = compare_hunk_ranges(local_hunks, other_hunks)
            d["your_hunks"] = local_hunks
            d["other_hunks"] = other_hunks
            d["hunk_status"] = cmp_res["status"]
            d["hunk_distance"] = cmp_res["min_distance"]
            d["hunk_summary"] = cmp_res["summary"]
            enriched_details.append(d)
            if cmp_res["status"] != "unknown":
                statuses.append(str(cmp_res["status"]))

        if "OVERLAPPING" in statuses:
            agg_hunk = "OVERLAPPING"
        elif "NEARBY" in statuses:
            agg_hunk = "NEARBY"
        elif "DISJOINT" in statuses:
            agg_hunk = "DISJOINT"
        else:
            agg_hunk = "unknown"

        risk = hit.risk
        if agg_hunk == "OVERLAPPING":
            risk = "HIGH"
        elif agg_hunk == "NEARBY":
            risk = "HIGH" if risk == "HIGH" else "MEDIUM"
        elif agg_hunk == "DISJOINT":
            risk = "LOW" if len(enriched_details) <= 1 else "MEDIUM"

        if risk == "HIGH":
            rec = f"STOP: PR #{hit.number} touches overlapping lines in the same file(s). Inspect diff or coordinate before pushing."
        elif risk == "MEDIUM":
            rec = f"CAUTION: PR #{hit.number} edits nearby lines or multiple shared files. Check merge order before opening your PR."
        else:
            rec = f"LOW RISK: PR #{hit.number} touches disjoint lines in shared file(s). Safe to proceed; watch merge order."

        conflicts.append(
            BranchConflictSummary(
                number=hit.number,
                title=hit.title,
                state=hit.state,
                draft=hit.draft,
                author=hit.author,
                url=hit.url,
                risk=risk,
                hunk_status=agg_hunk,
                recommendation=rec,
                overlap_details=enriched_details,
            )
        )

    risk_rank = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    conflicts.sort(key=lambda c: (risk_rank.get(c.risk, 3), -len(c.overlap_details), c.number))

    # Post-branch merge-lag check: PRs merged onto main AFTER this branch's merge-base date
    recent_merged_conflicts: list[BranchConflictSummary] = []
    if cutoff_utc:
        merged_rows = graph.execute(
            """
            MATCH (p:PullRequest {state: 'merged'})-[t:TOUCHES]->(f:File)
            WHERE f.path IN $fps
              AND coalesce(p.merged_at, '') <> ''
            OPTIONAL MATCH (u:Person)-[:AUTHORED]->(p)
            RETURN p.number AS number, p.title AS title,
                   coalesce(p.merged_at, '') AS merged_at,
                   coalesce(p.url, '') AS url,
                   coalesce(u.login, '') AS author,
                   collect(DISTINCT {
                       path: f.path,
                       other_adds: coalesce(t.additions, 0),
                       other_dels: coalesce(t.deletions, 0),
                       other_hunks: coalesce(t.hunks, [])
                   }) AS overlap_details
            ORDER BY merged_at DESC
            """,
            {"fps": changed_files},
        )
        for mr in merged_rows:
            mnum = int(mr["number"])
            if effective_exclude is not None and mnum == effective_exclude:
                continue
            merged_utc = normalize_iso_utc(str(mr.get("merged_at") or ""))
            if not merged_utc or merged_utc < cutoff_utc:
                continue
            enriched_m: list[dict[str, Any]] = []
            m_statuses: list[str] = []
            for raw_d in sorted(mr.get("overlap_details") or [], key=lambda x: str(x.get("path", ""))):
                d = dict(raw_d)
                fp = str(d.get("path") or "")
                local_hunks = normalized_map.get(fp, [])
                other_hunks = [str(h) for h in (d.get("other_hunks") or []) if h]
                cmp_res = compare_hunk_ranges(local_hunks, other_hunks)
                d["your_hunks"] = local_hunks
                d["other_hunks"] = other_hunks
                d["hunk_status"] = cmp_res["status"]
                d["hunk_distance"] = cmp_res["min_distance"]
                d["hunk_summary"] = cmp_res["summary"]
                enriched_m.append(d)
                if cmp_res["status"] != "unknown":
                    m_statuses.append(str(cmp_res["status"]))

            if "OVERLAPPING" in m_statuses:
                m_hunk, m_risk = "OVERLAPPING", "HIGH"
                m_rec = f"REBASE NEEDED: PR #{mnum} merged {merged_utc[:10]} on overlapping lines. Rebase onto {base_ref or 'main'} now."
            elif "NEARBY" in m_statuses:
                m_hunk, m_risk = "NEARBY", "MEDIUM"
                m_rec = f"REBASE CHECK: PR #{mnum} merged {merged_utc[:10]} on nearby lines. Fetch & rebase onto {base_ref or 'main'}."
            elif "DISJOINT" in m_statuses:
                m_hunk = "DISJOINT"
                m_risk = "LOW" if len(enriched_m) <= 1 else "MEDIUM"
                m_rec = f"REBASE CHECK: PR #{mnum} merged {merged_utc[:10]} on disjoint lines in shared file(s)."
            else:
                m_hunk = "unknown"
                m_risk = "MEDIUM" if len(enriched_m) >= 2 else "LOW"
                m_rec = f"REBASE CHECK: PR #{mnum} merged {merged_utc[:10]} touching shared file(s). Rebase onto {base_ref or 'main'}."

            recent_merged_conflicts.append(
                BranchConflictSummary(
                    number=mnum,
                    title=str(mr.get("title") or ""),
                    state="merged",
                    draft=False,
                    author=str(mr.get("author") or ""),
                    url=str(mr.get("url") or ""),
                    merged_at=merged_utc,
                    risk=m_risk,
                    hunk_status=m_hunk,
                    recommendation=m_rec,
                    overlap_details=enriched_m,
                )
            )
        recent_merged_conflicts.sort(key=lambda c: (risk_rank.get(c.risk, 3), -len(c.overlap_details), -c.number))

    dead_warnings = [
        {"path": b.path, "reason": b.dead_code_reason}
        for b in rep.blast_radius
        if b.probable_dead_code
    ]
    cycle_warnings = [
        c.model_dump() for c in detect_code_import_cycles(graph, filter_files=changed_files)
    ]
    reviewers = [
        {
            "login": r.login,
            "governance_role": r.governance_role,
            "is_codeowner": r.is_codeowner,
            "prs_reviewed": r.prs_reviewed,
        }
        for r in rep.reviewers[:5]
    ]

    focus_file = ""
    if conflicts and conflicts[0].overlap_details:
        focus_file = str(conflicts[0].overlap_details[0].get("path") or "")
    elif recent_merged_conflicts and recent_merged_conflicts[0].overlap_details:
        focus_file = str(recent_merged_conflicts[0].overlap_details[0].get("path") or "")
    elif changed_files:
        focus_file = changed_files[0]

    has_high = any(c.risk == "HIGH" for c in conflicts)
    has_high_merge = any(c.risk == "HIGH" for c in recent_merged_conflicts)
    if has_high:
        verdict = f"STOP — {len(conflicts)} COLLIDING OPEN PR(S) (HIGH HUNK RISK)"
    elif conflicts:
        verdict = f"CAUTION — {len(conflicts)} OVERLAPPING OPEN PR(S)"
    elif has_high_merge:
        verdict = f"CAUTION — REBASE NEEDED ({len(recent_merged_conflicts)} RECENT MERGE(S) ON BASE)"
    elif recent_merged_conflicts:
        verdict = f"CAUTION — {len(recent_merged_conflicts)} RECENT MERGE(S) SINCE BRANCH BASE"
    elif dead_warnings:
        verdict = f"CAUTION — {len(dead_warnings)} PROBABLE DEAD-CODE FILE(S)"
    elif cycle_warnings:
        verdict = f"CAUTION — {len(cycle_warnings)} CIRCULAR IMPORT CYCLE(S) TOUCHED"
    else:
        verdict = "PASS — 0 COLLIDING OPEN PRs"

    return BranchCheckReport(
        repo=rep.repo,
        branch=branch,
        base_ref=base_ref,
        merge_base_date=cutoff_utc,
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        changed_files=changed_files,
        verdict=verdict,
        has_conflicts=bool(conflicts),
        has_merge_lag=bool(recent_merged_conflicts),
        conflicts=conflicts,
        recent_merged_conflicts=recent_merged_conflicts,
        dead_code_warnings=dead_warnings,
        import_cycle_warnings=cycle_warnings,
        reviewers=reviewers,
        focus_file=focus_file,
    )
