"""Four Relate Cypher preflight engines for OSS contribution analysis."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shlex
import subprocess
import time
from typing import Any

from pydantic import BaseModel, Field

from contribeross.embeddings import EMBEDDING_DIM, embed_text
from contribeross.graph import ContriberossGraph, is_valid_repo_slug, normalize_repo_path

_FT_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_EPIC_RE = re.compile(r"\bepic\b", re.IGNORECASE)
_HOLD_LABELS = frozenset(
    {"needs-triage", "needs triage", "blocked", "wontfix", "design", "rfc", "question", "discussion", "stale"}
)
_BOT_LOGINS = frozenset(
    {
        "copilot-pull-request-reviewer",
        "dependabot",
        "github-actions",
        "codecov",
        "coderabbitai",
        "mergify",
    }
)


def _is_bot_login(login: str) -> bool:
    low = login.lower()
    return low.endswith("[bot]") or low.endswith("-bot") or low in _BOT_LOGINS


def normalize_iso_utc(raw: str) -> str:
    """Normalize any ISO-8601 timestamp (including offset forms) to UTC `YYYY-MM-DDTHH:MM:SSZ`."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return ""
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot_freshness(
    ingested_at: str,
    *,
    stale_days: int = 7,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Classify a snapshot's capture watermark as fresh, stale, or unwatermarked."""
    norm = normalize_iso_utc(ingested_at)
    if not norm:
        return {
            "ingested_at": "",
            "age_days": None,
            "status": "unwatermarked",
            "label": "Frozen snapshot (no capture timestamp)",
        }
    dt = datetime.fromisoformat(norm.replace("Z", "+00:00"))
    if now is None:
        ref_now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        ref_now = now.replace(tzinfo=timezone.utc)
    else:
        ref_now = now.astimezone(timezone.utc)
    age_days = max(0, int((ref_now - dt).total_seconds() // 86400))
    date_part = norm[:10]
    if age_days > stale_days:
        return {
            "ingested_at": norm,
            "age_days": age_days,
            "status": "stale",
            "label": f"Snapshot: {date_part} UTC ({age_days}d old — stale)",
        }
    return {
        "ingested_at": norm,
        "age_days": age_days,
        "status": "fresh",
        "label": f"Snapshot: {date_part} UTC",
    }


def graph_snapshot_freshness(
    graph: ContriberossGraph,
    *,
    stale_days: int = 7,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read the newest Repo.ingested_at watermark from a Relate graph and classify its freshness."""
    rows = graph.execute(
        "MATCH (r:Repo) RETURN coalesce(r.ingested_at, '') AS ingested_at ORDER BY ingested_at DESC LIMIT 1"
    )
    raw_ts = str(rows[0]["ingested_at"]) if rows else ""
    return snapshot_freshness(raw_ts, stale_days=stale_days, now=now)


def _sanitize_fulltext_query(text: str, max_terms: int = 12) -> str:
    """Convert free text or file paths into safe alphanumeric full-text terms."""
    seen: list[str] = []
    for tok in _FT_TOKEN_RE.findall(text):
        low = tok.lower()
        if len(low) >= 2 and low not in seen:
            seen.append(low)
        if len(seen) >= max_terms:
            break
    return " ".join(seen)


class CollisionHit(BaseModel):
    kind: str  # "open_pr_file_overlap" | "recent_pr_file_overlap" | "neighbor_pr_overlap" | "hybrid_pr" | "hybrid_issue"
    key: str
    number: int
    title: str
    state: str
    draft: bool = False
    is_own_draft: bool = False
    updated_at: str = ""
    url: str = ""
    files_url: str = ""
    author: str = ""
    risk: str = "MEDIUM"  # "HIGH" | "MEDIUM" | "LOW"
    recommendation: str = ""
    diff_command: str = ""
    pr_comment_template: str = ""
    overlap_details: list[dict[str, Any]] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    score: float = 0.0


class ReviewerCandidate(BaseModel):
    login: str
    name: str = ""
    github_association: str = ""
    governance_role: str = ""
    governance_source: str = ""
    hidden_governance_role: bool = False
    is_codeowner: bool = False
    codeowner_patterns: list[str] = Field(default_factory=list)
    prs_reviewed: int = 0
    review_states: list[str] = Field(default_factory=list)
    reviewed_files: list[str] = Field(default_factory=list)
    score: float = 0.0


class FileBlastRadius(BaseModel):
    path: str
    category: str = ""
    workflows_calling: list[dict[str, Any]] = Field(default_factory=list)
    inbound_references: list[dict[str, Any]] = Field(default_factory=list)
    outbound_references: list[dict[str, Any]] = Field(default_factory=list)
    tests_covering: list[str] = Field(default_factory=list)
    co_changed_files: list[dict[str, Any]] = Field(default_factory=list)
    missing_workflow_ref: str = ""
    probable_dead_code: bool = False
    dead_code_reason: str = ""
    exists_at_head: bool | None = None


class LineagePath(BaseModel):
    source: str
    target: str
    hops: int
    summary: str


class ExternalCrossRef(BaseModel):
    key: str
    repo: str
    number: int
    kind: str = "issue"  # "pr" | "issue"
    title: str = ""
    state: str = "open"
    draft: bool = False
    author: str = ""
    url: str = ""
    actor: str = ""
    referenced_at: str = ""


class ParentEpicHealth(BaseModel):
    key: str
    number: int
    title: str = ""
    state: str = "open"
    url: str = ""
    labels: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    deprecation_signals: list[str] = Field(default_factory=list)


class SubgraphPayload(BaseModel):
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)


class PreflightReport(BaseModel):
    repo: str = ""
    verdict: str  # "STOP — ACTIVE COLLISION" | "STOP — PROBABLE DEAD CODE" | "CAUTION — HIGH BLAST RADIUS" | "CAUTION — YOUR OWN DRAFT PR" | "CLEAR — READY TO BRANCH"
    elapsed_ms: float = 0.0
    snapshot_ingested_at: str = ""
    snapshot_status: str = "unwatermarked"  # "fresh" | "stale" | "unwatermarked"
    reasons: list[str] = Field(default_factory=list)
    target_issue: dict[str, Any] | None = None
    target_files: list[str] = Field(default_factory=list)
    query_text: str = ""
    collisions: list[CollisionHit] = Field(default_factory=list)
    reviewers: list[ReviewerCandidate] = Field(default_factory=list)
    blast_radius: list[FileBlastRadius] = Field(default_factory=list)
    lineage_paths: list[LineagePath] = Field(default_factory=list)
    external_references: list[ExternalCrossRef] = Field(default_factory=list)
    partially_addressed_by: list[dict[str, Any]] = Field(default_factory=list)
    deprecation_signals: list[str] = Field(default_factory=list)
    parent_epics: list[ParentEpicHealth] = Field(default_factory=list)
    mentioned_dirs: list[str] = Field(default_factory=list)
    missing_at_head: list[dict[str, Any]] = Field(default_factory=list)
    subgraph: SubgraphPayload = Field(default_factory=SubgraphPayload)


class TriageCandidate(BaseModel):
    number: int
    key: str
    title: str
    url: str = ""
    labels: list[str] = Field(default_factory=list)
    status: str  # "SAFE TO PICK" | "NEEDS CHECK" | "AVOID — CLAIMED"
    score: int
    open_prs_blocking: list[int] = Field(default_factory=list)
    mentioned_files: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class TriageReport(BaseModel):
    repo: str = ""
    elapsed_ms: float = 0.0
    total_open_issues: int = 0
    candidates: list[TriageCandidate] = Field(default_factory=list)


class ContributorPR(BaseModel):
    number: int
    key: str
    title: str
    state: str
    url: str = ""
    files: list[str] = Field(default_factory=list)
    reviewers: list[dict[str, Any]] = Field(default_factory=list)
    conflicting_open_prs: list[dict[str, Any]] = Field(default_factory=list)


class ContributorReport(BaseModel):
    repo: str = ""
    login: str
    found: bool = True
    name: str = ""
    github_association: str = ""
    governance_role: str = ""
    hidden_governance_role: bool = False
    elapsed_ms: float = 0.0
    authored_prs: list[ContributorPR] = Field(default_factory=list)
    authored_issues: list[dict[str, Any]] = Field(default_factory=list)
    authored_issues_total: int = 0
    reviewed_prs: list[dict[str, Any]] = Field(default_factory=list)
    adjacent_open_issues: list[dict[str, Any]] = Field(default_factory=list)
    subgraph: SubgraphPayload = Field(default_factory=SubgraphPayload)


class RepoHotspotsReport(BaseModel):
    repo: str = ""
    elapsed_ms: float = 0.0
    conflict_files: list[dict[str, Any]] = Field(default_factory=list)
    dead_code_files: list[dict[str, Any]] = Field(default_factory=list)
    hidden_maintainers: list[dict[str, Any]] = Field(default_factory=list)
    coupled_pairs: list[dict[str, Any]] = Field(default_factory=list)


def _resolve_repo_name(graph: ContriberossGraph) -> str:
    rows = graph.execute("MATCH (r:Repo) RETURN r.full_name AS name LIMIT 1")
    return str(rows[0]["name"]) if rows else ""


def _resolve_issue_context(
    graph: ContriberossGraph, issue_number: int
) -> tuple[dict[str, Any] | None, list[str], str, int | None]:
    """Resolve an Issue OR PullRequest number into (meta, files, title, auto_exclude_pr)."""
    rows = graph.execute(
        """
        MATCH (i:Issue {number: $num})
        OPTIONAL MATCH (i)-[:MENTIONS_FILE]->(f:File)
        OPTIONAL MATCH (i)-[:MENTIONS_DIR]->(d:Directory)
        OPTIONAL MATCH (p:PullRequest)-[:CLOSES|MENTIONS]->(i)
        OPTIONAL MATCH (p)-[:TOUCHES]->(pf:File)
        RETURN i.key AS key, i.repo AS repo, i.number AS number, i.title AS title,
               i.state AS state, i.url AS url, i.labels AS labels,
               coalesce(i.created_at, '') AS created_at,
               coalesce(i.assignees, []) AS assignees,
               coalesce(i.comment_count, 0) AS comment_count,
               coalesce(i.claim_signals, []) AS claim_signals,
               coalesce(i.deprecation_signals, []) AS deprecation_signals,
               coalesce(i.mentioned_dirs, []) AS prop_dirs,
               collect(DISTINCT d.path) AS edge_dirs,
               collect(DISTINCT f.path) AS mentioned_files,
               collect(DISTINCT pf.path) AS linked_pr_files
        LIMIT 1
        """,
        {"num": int(issue_number)},
    )
    if rows:
        row = rows[0]
        files = sorted({p for p in (row["mentioned_files"] + row["linked_pr_files"]) if p})
        dirs = sorted(
            {
                normalize_repo_path(str(d)).rstrip("/")
                for d in list(row.get("prop_dirs") or []) + list(row.get("edge_dirs") or [])
                if d and normalize_repo_path(str(d)).rstrip("/")
            }
        )
        issue_meta = {
            "kind": "issue",
            "key": row["key"],
            "repo": row["repo"],
            "number": row["number"],
            "title": row["title"],
            "state": row["state"],
            "url": row["url"],
            "created_at": str(row.get("created_at") or ""),
            "labels": row["labels"] or [],
            "assignees": [str(a) for a in (row["assignees"] or []) if a],
            "comment_count": int(row["comment_count"] or 0),
            "claim_signals": [str(c) for c in (row["claim_signals"] or []) if c],
            "deprecation_signals": [str(c) for c in (row.get("deprecation_signals") or []) if c],
            "mentioned_dirs": dirs,
        }
        return issue_meta, files, str(row["title"] or ""), None

    # Fallback: user entered a Pull Request number (e.g. #28008 or #226)
    pr_rows = graph.execute(
        """
        MATCH (p:PullRequest {number: $num})
        OPTIONAL MATCH (u:Person)-[:AUTHORED]->(p)
        OPTIONAL MATCH (p)-[:TOUCHES]->(f:File)
        RETURN p.key AS key, p.repo AS repo, p.number AS number, p.title AS title,
               p.state AS state, p.url AS url, p.labels AS labels,
               coalesce(u.login, '') AS author,
               collect(DISTINCT f.path) AS touched_files
        LIMIT 1
        """,
        {"num": int(issue_number)},
    )
    if pr_rows:
        row = pr_rows[0]
        files = sorted({p for p in (row["touched_files"] or []) if p})
        pr_meta = {
            "kind": "pr",
            "key": row["key"],
            "repo": row["repo"],
            "number": row["number"],
            "title": row["title"],
            "state": row["state"],
            "url": row["url"],
            "author": row["author"],
            "labels": row["labels"] or [],
        }
        return pr_meta, files, str(row["title"] or ""), int(issue_number)

    return None, [], "", None


def _parse_hunk_tuple(raw: str) -> tuple[int, int] | None:
    parts = str(raw).strip().split("-", 1)
    try:
        lo = int(parts[0])
        hi = int(parts[1]) if len(parts) == 2 else lo
    except ValueError:
        return None
    return (min(lo, hi), max(lo, hi))


def compare_hunk_ranges(
    hunks_a: list[str] | None,
    hunks_b: list[str] | None,
    *,
    proximity_lines: int = 10,
) -> dict[str, Any]:
    """Compare two lists of base-file hunk ranges (e.g. ['35'] vs ['53']).

    Returns {status: 'OVERLAPPING'|'NEARBY'|'DISJOINT'|'unknown', min_distance, summary}.
    """
    parsed_a = [t for h in (hunks_a or []) if (t := _parse_hunk_tuple(h)) is not None]
    parsed_b = [t for h in (hunks_b or []) if (t := _parse_hunk_tuple(h)) is not None]
    if not parsed_a or not parsed_b:
        return {"status": "unknown", "min_distance": None, "summary": ""}

    best_dist: int | None = None
    best_pair: tuple[tuple[int, int], tuple[int, int]] | None = None
    for a_lo, a_hi in parsed_a:
        for b_lo, b_hi in parsed_b:
            if a_lo <= b_hi and b_lo <= a_hi:
                dist = 0
            elif a_hi < b_lo:
                dist = b_lo - a_hi
            else:
                dist = a_lo - b_hi
            if best_dist is None or dist < best_dist:
                best_dist = dist
                best_pair = ((a_lo, a_hi), (b_lo, b_hi))

    if best_dist is None or best_pair is None:
        return {"status": "unknown", "min_distance": None, "summary": ""}
    (a_lo, a_hi), (b_lo, b_hi) = best_pair
    a_lbl = f"L{a_lo}" if a_lo == a_hi else f"L{a_lo}-{a_hi}"
    b_lbl = f"L{b_lo}" if b_lo == b_hi else f"L{b_lo}-{b_hi}"

    if best_dist == 0:
        return {
            "status": "OVERLAPPING",
            "min_distance": 0,
            "summary": f"HUNK OVERLAP ({a_lbl} ↔ {b_lbl})",
        }
    if best_dist <= proximity_lines:
        return {
            "status": "NEARBY",
            "min_distance": best_dist,
            "summary": f"NEARBY ({best_dist} lines apart: {a_lbl} vs {b_lbl})",
        }
    return {
        "status": "DISJOINT",
        "min_distance": best_dist,
        "summary": f"DISJOINT ({best_dist} lines apart: {a_lbl} vs {b_lbl})",
    }


def _enrich_overlap_hunks(details: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Attach hunk proximity metadata to each overlap detail and return aggregate hunk status."""
    enriched: list[dict[str, Any]] = []
    statuses: list[str] = []
    for raw in details:
        item = dict(raw)
        y_hunks = [str(h) for h in (item.get("your_hunks") or []) if h]
        o_hunks = [str(h) for h in (item.get("other_hunks") or []) if h]
        cmp_res = compare_hunk_ranges(y_hunks, o_hunks)
        item["your_hunks"] = y_hunks
        item["other_hunks"] = o_hunks
        item["hunk_status"] = cmp_res["status"]
        item["hunk_distance"] = cmp_res["min_distance"]
        item["hunk_summary"] = cmp_res["summary"]
        enriched.append(item)
        if cmp_res["status"] != "unknown":
            statuses.append(cmp_res["status"])

    if "OVERLAPPING" in statuses:
        return enriched, "OVERLAPPING"
    if "NEARBY" in statuses:
        return enriched, "NEARBY"
    if statuses and all(s == "DISJOINT" for s in statuses):
        return enriched, "DISJOINT"
    return enriched, "unknown"


def _classify_conflict_action(
    *,
    repo: str,
    other_num: int,
    other_title: str,
    other_state: str,
    other_draft: bool,
    other_author: str,
    overlap_files: list[str],
    other_churn: int,
    has_approval: bool = False,
    my_pr_num: int | None = None,
    hunk_status: str = "unknown",
) -> tuple[str, str, str, str]:
    """Return (risk, recommendation, diff_command, pr_comment_template) for a PR conflict."""
    low_title = other_title.lower()
    is_dnm = "do not merge" in low_title or "[wip]" in low_title or low_title.startswith("wip")
    is_proto = "prototype" in low_title or "experiment" in low_title
    file_preview = ", ".join(f"`{f}`" for f in overlap_files[:3])
    repo_flag = f" --repo {shlex.quote(repo)}" if (repo and is_valid_repo_slug(repo)) else ""
    diff_cmd = f"gh pr diff {int(other_num)}{repo_flag}"
    hunk_note = ""
    if hunk_status == "OVERLAPPING":
        hunk_note = " Exact line hunks OVERLAP — expect a direct merge conflict."
    elif hunk_status == "NEARBY":
        hunk_note = " Edited lines are adjacent (within 10 lines) — check context/semantic interaction."
    elif hunk_status == "DISJOINT":
        hunk_note = " Edited line hunks are DISJOINT (far apart on same base; verify if PR bases diverged)."

    if other_state.lower() != "open":
        risk = "LOW"
        rec = (
            f"PR #{other_num} is already {other_state}. Rebase onto latest main before branching "
            f"so you build cleanly on top of its changes to {file_preview}."
        )
        comment = ""
        return risk, rec, diff_cmd, comment

    if is_dnm:
        risk = "LOW"
        rec = (
            f"Safe to proceed — PR #{other_num} (@{other_author or 'author'}) is explicitly marked "
            f"DO NOT MERGE / WIP (draft={other_draft}).{hunk_note} No coordination needed."
        )
        comment = ""
    elif other_draft:
        if hunk_status in ("OVERLAPPING", "NEARBY") or other_churn >= 25 or len(overlap_files) >= 2:
            risk = "MEDIUM"
            rec = (
                f"Draft PR #{other_num} by @{other_author or 'author'} modifies {other_churn} lines across "
                f"{file_preview}.{hunk_note} Safe to keep progressing while it's a draft, but watch merge order "
                "and plan to rebase if it lands first."
            )
        else:
            risk = "LOW"
            rec = (
                f"Low-risk draft{' prototype' if is_proto else ''} PR #{other_num} (@{other_author or 'author'}) "
                f"with tiny overlap ({other_churn} lines on {file_preview}).{hunk_note} Safe to proceed; rebase trivially if needed."
            )
        ref_mine = f"PR #{my_pr_num}" if my_pr_num else "this branch"
        comment = (
            f"Heads up for reviewers: {ref_mine} also touches {file_preview} alongside draft PR #{other_num}. "
            f"Happy to rebase once #{other_num} is ready/merged (or vice versa)."
        )
    else:
        risk = "HIGH"
        appr_note = " and already has an APPROVED review" if has_approval else ""
        rec = (
            f"Active ready-for-review PR #{other_num} by @{other_author or 'author'} touches {file_preview} "
            f"({other_churn} lines{appr_note}).{hunk_note} Inspect its diff first — avoid duplicating work or coordinate merge order."
        )
        ref_mine = f"PR #{my_pr_num}" if my_pr_num else "a follow-up PR"
        comment = (
            f"Hi @{other_author or 'there'} — noticed #{other_num} already touches {file_preview}. "
            f"I'm working on {ref_mine}; would you prefer I wait for #{other_num} to land and rebase, or coordinate changes?"
        )

    return risk, rec, diff_cmd, comment


def check_collisions(
    graph: ContriberossGraph,
    target_files: list[str] | None = None,
    query_text: str = "",
    exclude_pr: int | None = None,
    exclude_issue: int | None = None,
    issue_number: int | None = None,
) -> list[CollisionHit]:
    """Detect colliding PRs (direct/2-hop file overlap + direct issue links) and hybrid matches."""
    files = [normalize_repo_path(f) for f in (target_files or []) if f.strip()]
    repo = _resolve_repo_name(graph)
    hits: list[CollisionHit] = []
    seen_pr_keys: set[str] = set()

    # 1. Direct file overlap via TOUCHES edges (with draft, churn, updated_at & review status)
    if files:
        rows = graph.execute(
            """
            MATCH (p:PullRequest)-[t:TOUCHES]->(f:File)
            WHERE f.path IN $files
            OPTIONAL MATCH (u:Person)-[:AUTHORED]->(p)
            OPTIONAL MATCH (:Person)-[rev:REVIEWED]->(p)
            RETURN p.key AS key, p.number AS number, p.title AS title, p.state AS state,
                   coalesce(p.draft, false) AS draft,
                   coalesce(p.updated_at, '') AS updated_at,
                   coalesce(p.url, '') AS url, coalesce(u.login, '') AS author,
                   collect(DISTINCT rev.state) AS rev_states,
                   collect(DISTINCT {path: f.path, additions: coalesce(t.additions, 0), deletions: coalesce(t.deletions, 0), other_hunks: coalesce(t.hunks, [])}) AS overlap_details
            ORDER BY CASE WHEN p.state = 'open' THEN 0 ELSE 1 END, p.number DESC
            LIMIT 20
            """,
            {"files": files},
        )
        for row in rows:
            if exclude_pr is not None and int(row["number"]) == exclude_pr:
                continue
            key = str(row["key"])
            if key in seen_pr_keys:
                continue
            seen_pr_keys.add(key)
            is_open = str(row["state"]).lower() == "open"
            is_draft = bool(row["draft"])
            details = sorted(row["overlap_details"] or [], key=lambda d: str(d.get("path", "")))
            overlap_paths = [str(d["path"]) for d in details]
            other_churn = sum(int(d.get("additions", 0)) + int(d.get("deletions", 0)) for d in details)
            has_approval = "APPROVED" in (row["rev_states"] or [])
            risk, rec, diff_cmd, comment = _classify_conflict_action(
                repo=repo,
                other_num=int(row["number"]),
                other_title=str(row["title"]),
                other_state=str(row["state"]),
                other_draft=is_draft,
                other_author=str(row["author"] or ""),
                overlap_files=overlap_paths,
                other_churn=other_churn,
                has_approval=has_approval,
                my_pr_num=exclude_pr,
            )
            pr_url = str(row["url"] or "")
            hits.append(
                CollisionHit(
                    kind="open_pr_file_overlap" if is_open else "recent_pr_file_overlap",
                    key=key,
                    number=int(row["number"]),
                    title=str(row["title"]),
                    state=str(row["state"]),
                    draft=is_draft,
                    updated_at=str(row["updated_at"] or ""),
                    url=pr_url,
                    files_url=f"{pr_url}/files" if pr_url else "",
                    author=str(row["author"] or ""),
                    risk=risk,
                    recommendation=rec,
                    diff_command=diff_cmd,
                    pr_comment_template=comment,
                    overlap_details=details,
                    evidence=[
                        f"Directly touches {', '.join(overlap_paths)} "
                        f"({'draft, ' if is_draft else ''}{other_churn} lines changed)"
                    ],
                    score=1.0 if (is_open and not is_draft) else (0.85 if is_open else 0.65),
                )
            )

        # 2. 2-hop neighborhood overlap: open PR touches a referenced or co-changed file
        nb_rows = graph.execute(
            """
            MATCH (f:File)-[:REFERENCES|CO_CHANGED_WITH]-(nb:File)<-[:TOUCHES]-(p:PullRequest)
            WHERE f.path IN $files AND NOT nb.path IN $files AND p.state = 'open'
            OPTIONAL MATCH (u:Person)-[:AUTHORED]->(p)
            RETURN p.key AS key, p.number AS number, p.title AS title, p.state AS state,
                   p.url AS url, coalesce(u.login, '') AS author,
                   collect(DISTINCT nb.path) AS nb_files,
                   collect(DISTINCT f.path) AS via_files
            LIMIT 15
            """,
            {"files": files},
        )
        for row in nb_rows:
            if exclude_pr is not None and int(row["number"]) == exclude_pr:
                continue
            key = str(row["key"])
            if key in seen_pr_keys:
                continue
            seen_pr_keys.add(key)
            hits.append(
                CollisionHit(
                    kind="neighbor_pr_overlap",
                    key=key,
                    number=int(row["number"]),
                    title=str(row["title"]),
                    state=str(row["state"]),
                    url=str(row["url"] or ""),
                    author=str(row["author"] or ""),
                    evidence=[
                        f"Touches coupled neighbor file(s) {', '.join(sorted(row['nb_files'])[:3])} "
                        f"linked to {', '.join(sorted(row['via_files'])[:2])}"
                    ],
                    score=0.8,
                )
            )

    # 2b. Open same-repo PRs directly linked to the target issue via CLOSES / MENTIONS (incl. timeline cross-refs)
    if issue_number is not None:
        linked_rows = graph.execute(
            """
            MATCH (p:PullRequest)-[r:CLOSES|MENTIONS]->(i:Issue {number: $inum})
            WHERE p.state = 'open'
            OPTIONAL MATCH (u:Person)-[:AUTHORED]->(p)
            OPTIONAL MATCH (:Person)-[rev:REVIEWED]->(p)
            OPTIONAL MATCH (p)-[t:TOUCHES]->(f:File)
            RETURN p.key AS key, p.number AS number, p.title AS title, p.state AS state,
                   coalesce(p.draft, false) AS draft,
                   coalesce(p.updated_at, '') AS updated_at,
                   coalesce(p.url, '') AS url, coalesce(u.login, '') AS author,
                   collect(DISTINCT type(r)) AS rel_types,
                   collect(DISTINCT rev.state) AS rev_states,
                   collect(DISTINCT {path: f.path, additions: coalesce(t.additions, 0), deletions: coalesce(t.deletions, 0), other_hunks: coalesce(t.hunks, [])}) AS overlap_details
            ORDER BY p.number DESC
            LIMIT 15
            """,
            {"inum": int(issue_number)},
        )
        comment_linked_rows = graph.execute(
            """
            MATCH (i:Issue {number: $inum})-[r:MENTIONS]->(p:PullRequest)
            WHERE p.state = 'open'
            OPTIONAL MATCH (u:Person)-[:AUTHORED]->(p)
            OPTIONAL MATCH (:Person)-[rev:REVIEWED]->(p)
            OPTIONAL MATCH (p)-[t:TOUCHES]->(f:File)
            RETURN p.key AS key, p.number AS number, p.title AS title, p.state AS state,
                   coalesce(p.draft, false) AS draft,
                   coalesce(p.updated_at, '') AS updated_at,
                   coalesce(p.url, '') AS url, coalesce(u.login, '') AS author,
                   collect(DISTINCT type(r)) AS rel_types,
                   collect(DISTINCT rev.state) AS rev_states,
                   collect(DISTINCT {path: f.path, additions: coalesce(t.additions, 0), deletions: coalesce(t.deletions, 0), other_hunks: coalesce(t.hunks, [])}) AS overlap_details
            ORDER BY p.number DESC
            LIMIT 15
            """,
            {"inum": int(issue_number)},
        )
        for row, direction in [
            *((r, "pr_to_issue") for r in linked_rows),
            *((r, "issue_to_pr") for r in comment_linked_rows),
        ]:
            pr_num = int(row["number"])
            if exclude_pr is not None and pr_num == exclude_pr:
                continue
            key = str(row["key"])
            if key in seen_pr_keys:
                continue
            seen_pr_keys.add(key)
            is_draft = bool(row["draft"])
            details = [d for d in (row["overlap_details"] or []) if isinstance(d, dict) and d.get("path")]
            overlap_paths = [str(d["path"]) for d in details]
            other_churn = sum(int(d.get("additions", 0)) + int(d.get("deletions", 0)) for d in details)
            has_approval = "APPROVED" in (row["rev_states"] or [])
            risk, rec, diff_cmd, comment = _classify_conflict_action(
                repo=repo,
                other_num=pr_num,
                other_title=str(row["title"]),
                other_state="open",
                other_draft=is_draft,
                other_author=str(row["author"] or ""),
                overlap_files=overlap_paths or [f"#{issue_number}"],
                other_churn=other_churn,
                has_approval=has_approval,
                my_pr_num=exclude_pr,
            )
            pr_url = str(row["url"] or "")
            rel_lbl = "/".join(sorted({str(rt) for rt in (row["rel_types"] or []) if rt})) or "MENTIONS"
            ev_msg = (
                f"Open PR #{pr_num} directly references #{issue_number} ({rel_lbl})"
                if direction == "pr_to_issue"
                else f"Issue #{issue_number} body/comments directly reference open PR #{pr_num} ({rel_lbl})"
            )
            hits.append(
                CollisionHit(
                    kind="open_pr_issue_link",
                    key=key,
                    number=pr_num,
                    title=str(row["title"]),
                    state="open",
                    draft=is_draft,
                    updated_at=str(row["updated_at"] or ""),
                    url=pr_url,
                    files_url=f"{pr_url}/files" if pr_url else "",
                    author=str(row["author"] or ""),
                    risk=risk,
                    recommendation=rec,
                    diff_command=diff_cmd,
                    pr_comment_template=comment,
                    overlap_details=details,
                    evidence=[ev_msg],
                    score=1.0 if not is_draft else 0.9,
                )
            )

    # 3. Hybrid Relate FULLTEXT + VECTOR index search with Reciprocal Rank Fusion (RRF)
    combined_query = " ".join([query_text, *files]).strip()
    ft_terms = _sanitize_fulltext_query(combined_query)
    if ft_terms:
        q_vec = embed_text(combined_query, EMBEDDING_DIM)
        _append_hybrid_hits(
            graph=graph,
            label="PullRequest",
            ft_index="pr_ft",
            vec_index="pr_vec",
            ft_terms=ft_terms,
            q_vec=q_vec,
            seen_keys=seen_pr_keys,
            exclude_num=exclude_pr,
            hit_kind="hybrid_pr",
            out_hits=hits,
        )
        _append_hybrid_hits(
            graph=graph,
            label="Issue",
            ft_index="issue_ft",
            vec_index="issue_vec",
            ft_terms=ft_terms,
            q_vec=q_vec,
            seen_keys=set(),
            exclude_num=exclude_issue,
            hit_kind="hybrid_issue",
            out_hits=hits,
        )

    hits.sort(key=lambda h: (0 if h.kind == "open_pr_file_overlap" else 1, -h.score, -h.number))
    return hits


def _append_hybrid_hits(
    *,
    graph: ContriberossGraph,
    label: str,
    ft_index: str,
    vec_index: str,
    ft_terms: str,
    q_vec: list[float],
    seen_keys: set[str],
    exclude_num: int | None,
    hit_kind: str,
    out_hits: list[CollisionHit],
) -> None:
    ft_rows = graph.execute(
        f"""
        MATCH (n:{label})
        SEARCH n IN (FULLTEXT INDEX {ft_index} FOR $q LIMIT 10)
        SCORE AS ft_score
        OPTIONAL MATCH (u:Person)-[:AUTHORED]->(n)
        RETURN n.key AS key, n.number AS number, n.title AS title, n.state AS state,
               n.url AS url, coalesce(u.login, '') AS author, ft_score
        """,
        {"q": ft_terms},
    )
    vec_rows = graph.execute(
        f"""
        MATCH (n:{label})
        SEARCH n IN (VECTOR INDEX {vec_index} FOR vector($v, $dim, FLOAT32) LIMIT 10)
        SCORE AS vec_score
        OPTIONAL MATCH (u:Person)-[:AUTHORED]->(n)
        RETURN n.key AS key, n.number AS number, n.title AS title, n.state AS state,
               n.url AS url, coalesce(u.login, '') AS author, vec_score
        """,
        {"v": q_vec, "dim": EMBEDDING_DIM},
    )

    by_key: dict[str, dict[str, Any]] = {}
    rrf: defaultdict[str, float] = defaultdict(float)
    sources: defaultdict[str, list[str]] = defaultdict(list)

    for rank, row in enumerate(ft_rows, start=1):
        ft_score = float(row["ft_score"])
        if ft_score < 0.75:
            continue
        key = str(row["key"])
        by_key[key] = row
        rrf[key] += 1.0 / (60.0 + rank)
        sources[key].append(f"fulltext={ft_score:.2f}")

    # Relate normalizes vector cosine similarity to (1 + cos) / 2 in [0.0, 1.0] (0.50 = orthogonal).
    for rank, row in enumerate(vec_rows, start=1):
        sim = float(row["vec_score"])
        if sim < 0.62:
            continue
        key = str(row["key"])
        if key not in by_key and sim < 0.68:
            continue
        by_key.setdefault(key, row)
        rrf[key] += 1.0 / (60.0 + rank)
        sources[key].append(f"vector_sim={sim:.2f}")

    ranked = sorted(rrf.items(), key=lambda kv: kv[1], reverse=True)[:3]
    for key, rrf_score in ranked:
        if key in seen_keys:
            continue
        row = by_key[key]
        if exclude_num is not None and int(row["number"]) == exclude_num:
            continue
        mode = "hybrid (fulltext + vector)" if len(sources[key]) == 2 else sources[key][0].split("=")[0]
        out_hits.append(
            CollisionHit(
                kind=hit_kind,
                key=key,
                number=int(row["number"]),
                title=str(row["title"]),
                state=str(row["state"]),
                url=str(row["url"] or ""),
                author=str(row["author"] or ""),
                evidence=[f"Matched via Relate {mode}: {', '.join(sources[key])}"],
                score=round(min(0.65, rrf_score * 20.0), 3),
            )
        )


def find_reviewers(
    graph: ContriberossGraph,
    target_files: list[str] | None = None,
) -> list[ReviewerCandidate]:
    """Identify true subsystem reviewers by combining CODEOWNERS, PR review history, and GOVERNANCE.md."""
    files = [normalize_repo_path(f) for f in (target_files or []) if f.strip()]
    candidates: dict[str, ReviewerCandidate] = {}

    if files:
        # 1. Explicit CODEOWNERS edges
        owner_rows = graph.execute(
            """
            MATCH (u:Person)-[o:OWNS_PATH]->(f:File)
            WHERE f.path IN $files
            OPTIONAL MATCH (u)-[g:GOVERNS]->(:Repo)
            RETURN u.login AS login, coalesce(u.name, '') AS name,
                   coalesce(u.github_association, '') AS assoc,
                   coalesce(g.role, '') AS gov_role,
                   coalesce(g.source_file, '') AS gov_src,
                   collect(DISTINCT o.pattern) AS patterns
            """,
            {"files": files},
        )
        for row in owner_rows:
            login = str(row["login"])
            gov_role = str(row["gov_role"] or "")
            assoc = str(row["assoc"] or "")
            candidates[login] = ReviewerCandidate(
                login=login,
                name=str(row["name"] or ""),
                github_association=assoc,
                governance_role=gov_role,
                governance_source=str(row["gov_src"] or ""),
                hidden_governance_role=bool(gov_role and assoc.upper() in ("", "NONE", "CONTRIBUTOR")),
                is_codeowner=True,
                codeowner_patterns=sorted(row["patterns"] or []),
                score=5.0 + (2.0 if gov_role else 0.0),
            )

        # 2. Direct PR reviewers on target files (and 1-hop neighbors)
        rev_rows = graph.execute(
            """
            MATCH (u:Person)-[r:REVIEWED]->(p:PullRequest)-[:TOUCHES]->(f:File)
            WHERE f.path IN $files
            OPTIONAL MATCH (u)-[g:GOVERNS]->(:Repo)
            RETURN u.login AS login, coalesce(u.name, '') AS name,
                   coalesce(u.github_association, '') AS assoc,
                   coalesce(g.role, '') AS gov_role,
                   coalesce(g.source_file, '') AS gov_src,
                   count(DISTINCT p) AS prs_reviewed,
                   collect(DISTINCT r.state) AS states,
                   collect(DISTINCT f.path) AS rev_files
            ORDER BY prs_reviewed DESC
            LIMIT 15
            """,
            {"files": files},
        )
        for row in rev_rows:
            login = str(row["login"])
            if _is_bot_login(login):
                continue
            gov_role = str(row["gov_role"] or "")
            assoc = str(row["assoc"] or "")
            prs_rev = int(row["prs_reviewed"])
            states = sorted(s for s in (row["states"] or []) if s)
            rev_files = sorted(f for f in (row["rev_files"] or []) if f)
            approval_bonus = 2.0 if "APPROVED" in states else 0.0
            gov_bonus = 3.0 if gov_role else 0.0
            pts = prs_rev * 2.0 + approval_bonus + gov_bonus

            existing = candidates.get(login)
            if existing:
                existing.prs_reviewed = prs_rev
                existing.review_states = states
                existing.reviewed_files = rev_files
                existing.score += pts
            else:
                candidates[login] = ReviewerCandidate(
                    login=login,
                    name=str(row["name"] or ""),
                    github_association=assoc,
                    governance_role=gov_role,
                    governance_source=str(row["gov_src"] or ""),
                    hidden_governance_role=bool(gov_role and assoc.upper() in ("", "NONE", "CONTRIBUTOR")),
                    prs_reviewed=prs_rev,
                    review_states=states,
                    reviewed_files=rev_files,
                    score=pts,
                )

    # 3. Fallback: repo-wide active reviewers with governance authority when file history is sparse
    if not candidates:
        fallback_rows = graph.execute(
            """
            MATCH (u:Person)-[r:REVIEWED]->(p:PullRequest)
            OPTIONAL MATCH (u)-[g:GOVERNS]->(:Repo)
            RETURN u.login AS login, coalesce(u.name, '') AS name,
                   coalesce(u.github_association, '') AS assoc,
                   coalesce(g.role, '') AS gov_role,
                   coalesce(g.source_file, '') AS gov_src,
                   count(DISTINCT p) AS prs_reviewed,
                   collect(DISTINCT r.state) AS states
            ORDER BY prs_reviewed DESC
            LIMIT 8
            """
        )
        for row in fallback_rows:
            login = str(row["login"])
            if _is_bot_login(login):
                continue
            gov_role = str(row["gov_role"] or "")
            assoc = str(row["assoc"] or "")
            prs_rev = int(row["prs_reviewed"])
            candidates[login] = ReviewerCandidate(
                login=login,
                name=str(row["name"] or ""),
                github_association=assoc,
                governance_role=gov_role,
                governance_source=str(row["gov_src"] or ""),
                hidden_governance_role=bool(gov_role and assoc.upper() in ("", "NONE", "CONTRIBUTOR")),
                prs_reviewed=prs_rev,
                review_states=sorted(s for s in (row["states"] or []) if s),
                score=prs_rev * 1.5 + (3.0 if gov_role else 0.0),
            )

    return sorted(candidates.values(), key=lambda c: (-c.score, c.login))[:10]


def check_blast_radius(
    graph: ContriberossGraph,
    target_files: list[str] | None = None,
) -> list[FileBlastRadius]:
    """Compute inbound workflows, code references, git co-changes, and dead-code signals."""
    files = [normalize_repo_path(f) for f in (target_files or []) if f.strip()]
    results: list[FileBlastRadius] = []

    for path in files:
        meta_rows = graph.execute(
            """
            MATCH (f:File {path: $path})
            RETURN coalesce(f.category, '') AS category,
                   coalesce(f.missing_workflow_ref, '') AS missing_wf
            LIMIT 1
            """,
            {"path": path},
        )
        category = str(meta_rows[0]["category"]) if meta_rows else ""
        missing_wf = str(meta_rows[0]["missing_wf"]) if meta_rows else ""

        wf_rows = graph.execute(
            """
            MATCH (w:Workflow)-[:CALLS_FILE]->(f:File {path: $path})
            RETURN w.name AS name, w.path AS path, coalesce(w.triggers, []) AS triggers
            """,
            {"path": path},
        )
        in_rows = graph.execute(
            """
            MATCH (caller:File)-[r:REFERENCES]->(f:File {path: $path})
            RETURN caller.path AS path, coalesce(caller.category, '') AS category,
                   coalesce(r.kind, 'reference') AS kind
            LIMIT 25
            """,
            {"path": path},
        )
        out_rows = graph.execute(
            """
            MATCH (f:File {path: $path})-[r:REFERENCES]->(dep:File)
            RETURN dep.path AS path, coalesce(dep.category, '') AS category,
                   coalesce(r.kind, 'reference') AS kind
            LIMIT 25
            """,
            {"path": path},
        )
        test_rows = graph.execute(
            """
            MATCH (t:File)-[:TESTS]->(f:File {path: $path})
            RETURN t.path AS path
            ORDER BY t.path
            LIMIT 15
            """,
            {"path": path},
        )
        co_rows = graph.execute(
            """
            MATCH (f:File {path: $path})-[c:CO_CHANGED_WITH]-(sib:File)
            RETURN sib.path AS path, c.count AS count
            ORDER BY c.count DESC
            LIMIT 10
            """,
            {"path": path},
        )

        probable_dead = False
        dead_reason = ""
        if missing_wf:
            probable_dead = True
            dead_reason = (
                f"References GitHub Actions workflow '{missing_wf}', which does not exist in "
                ".github/workflows/."
            )
        elif (
            category == "script"
            and not wf_rows
            and not in_rows
            and meta_rows
        ):
            probable_dead = True
            dead_reason = (
                "Script under dev/scripts/tools/ci has 0 inbound workflow callers and 0 code/manifest references."
            )

        results.append(
            FileBlastRadius(
                path=path,
                category=category,
                workflows_calling=wf_rows,
                inbound_references=in_rows,
                outbound_references=out_rows,
                tests_covering=[str(r["path"]) for r in test_rows],
                co_changed_files=co_rows,
                missing_workflow_ref=missing_wf,
                probable_dead_code=probable_dead,
                dead_code_reason=dead_reason,
            )
        )
    return results


def trace_lineage(
    graph: ContriberossGraph,
    issue_number: int | None = None,
    target_files: list[str] | None = None,
    collisions: list[CollisionHit] | None = None,
    reviewers: list[ReviewerCandidate] | None = None,
) -> tuple[list[LineagePath], SubgraphPayload]:
    """Trace Relate SHORTEST 1 paths and build a visualization-ready neighborhood subgraph."""
    files = [normalize_repo_path(f) for f in (target_files or []) if f.strip()]
    paths: list[LineagePath] = []
    nodes_map: dict[str, dict[str, Any]] = {}
    edges_seen: set[tuple[str, str, str]] = set()
    edges: list[dict[str, Any]] = []

    def add_node(node_id: str, label: str, title: str, **props: Any) -> None:
        if node_id not in nodes_map:
            nodes_map[node_id] = {"id": node_id, "label": label, "title": title, **props}

    def add_edge(src: str, dst: str, rel: str, **props: Any) -> None:
        key = (src, dst, rel)
        if key not in edges_seen:
            edges_seen.add(key)
            edges.append({"source": src, "target": dst, "type": rel, **props})

    focus_id: str | None = None

    # 1. Shortest-path lineage from target issue/PR to touched files / colliding PRs / reviewers
    if issue_number is not None:
        issue_rows = graph.execute(
            "MATCH (i:Issue {number: $n}) RETURN i.key AS key, i.title AS title, i.state AS state, i.url AS url LIMIT 1",
            {"n": int(issue_number)},
        )
        if issue_rows:
            i_row = issue_rows[0]
            i_id = f"Issue:{i_row['key']}"
            focus_id = i_id
            add_node(
                i_id,
                "Issue",
                f"#{issue_number}: {i_row['title']}",
                state=i_row["state"],
                url=i_row["url"],
                focus=True,
            )
            for hit in (collisions or [])[:5]:
                if hit.kind in ("open_pr_file_overlap", "recent_pr_file_overlap", "neighbor_pr_overlap", "hybrid_pr"):
                    sp = graph.execute(
                        """
                        MATCH p = SHORTEST 1 (:Issue {number: $inum})-[]-{1,4}(:PullRequest {key: $pkey})
                        RETURN length(p) AS hops
                        """,
                        {"inum": int(issue_number), "pkey": hit.key},
                    )
                    if sp:
                        hops = int(sp[0]["hops"])
                        paths.append(
                            LineagePath(
                                source=f"Issue #{issue_number}",
                                target=f"PR #{hit.number} ({hit.state})",
                                hops=hops,
                                summary=f"Connected in {hops} graph hop(s) via shared files/references.",
                            )
                        )
        else:
            pr_rows = graph.execute(
                "MATCH (p:PullRequest {number: $n}) RETURN p.key AS key, p.title AS title, p.state AS state, p.url AS url LIMIT 1",
                {"n": int(issue_number)},
            )
            if pr_rows:
                p_row = pr_rows[0]
                p_id = f"PR:{p_row['key']}"
                focus_id = p_id
                add_node(
                    p_id,
                    "PullRequest",
                    f"PR #{issue_number}: {p_row['title']}",
                    state=p_row["state"],
                    url=p_row["url"],
                    focus=True,
                )

    # 2. Shortest-path lineage between target files and governance committers / workflows
    for fp in files[:5]:
        f_id = f"File:{fp}"
        if focus_id is None:
            focus_id = f_id
        add_node(f_id, "File", fp, focus=True)
        if focus_id and focus_id != f_id:
            if focus_id.startswith("PR:"):
                add_edge(focus_id, f_id, "TOUCHES")
            elif focus_id.startswith("Issue:"):
                add_edge(focus_id, f_id, "MENTIONS_FILE")
        # Workflows calling this file
        for wf in graph.execute(
            "MATCH (w:Workflow)-[:CALLS_FILE]->(f:File {path: $p}) RETURN w.name AS name, w.path AS path",
            {"p": fp},
        ):
            w_id = f"Workflow:{wf['path']}"
            add_node(w_id, "Workflow", str(wf["name"]), path=wf["path"])
            add_edge(w_id, f_id, "CALLS_FILE")
        # Inbound & outbound file references
        for ref in graph.execute(
            "MATCH (a:File)-[r:REFERENCES]->(f:File {path: $p}) RETURN a.path AS path, r.kind AS kind LIMIT 12",
            {"p": fp},
        ):
            r_id = f"File:{ref['path']}"
            add_node(r_id, "File", str(ref["path"]))
            add_edge(r_id, f_id, "REFERENCES", kind=ref["kind"])
        for dep in graph.execute(
            "MATCH (f:File {path: $p})-[r:REFERENCES]->(b:File) RETURN b.path AS path, r.kind AS kind LIMIT 12",
            {"p": fp},
        ):
            d_id = f"File:{dep['path']}"
            add_node(d_id, "File", str(dep["path"]))
            add_edge(f_id, d_id, "REFERENCES", kind=dep["kind"])
        for tst in graph.execute(
            "MATCH (t:File)-[:TESTS]->(f:File {path: $p}) RETURN t.path AS path LIMIT 8",
            {"p": fp},
        ):
            t_id = f"File:{tst['path']}"
            add_node(t_id, "File", str(tst["path"]), category="test")
            add_edge(t_id, f_id, "TESTS")
        for co in graph.execute(
            "MATCH (f:File {path: $p})-[c:CO_CHANGED_WITH]-(b:File) RETURN b.path AS path, c.count AS count ORDER BY c.count DESC LIMIT 6",
            {"p": fp},
        ):
            c_id = f"File:{co['path']}"
            add_node(c_id, "File", str(co["path"]))
            add_edge(f_id, c_id, "CO_CHANGED_WITH", count=co["count"])

        # Shortest path from file to top reviewer
        for rev in (reviewers or [])[:3]:
            sp = graph.execute(
                """
                MATCH p = SHORTEST 1 (:Person {login: $login})-[]-{1,4}(:File {path: $fp})
                RETURN length(p) AS hops
                """,
                {"login": rev.login, "fp": fp},
            )
            if sp:
                hops = int(sp[0]["hops"])
                role_tag = f" [{rev.governance_role}]" if rev.governance_role else ""
                paths.append(
                    LineagePath(
                        source=f"@{rev.login}{role_tag}",
                        target=fp,
                        hops=hops,
                        summary=f"Shortest ownership/review path is {hops} hop(s).",
                    )
                )

    # 3. Add colliding PRs & Issues into the subgraph (guaranteeing visible edges to target files/focus)
    target_file_set = set(files[:5])
    for hit in (collisions or [])[:12]:
        hit_paths = [
            str(d["path"])
            for d in (hit.overlap_details or [])
            if isinstance(d, dict) and d.get("path")
        ]
        if hit.kind.endswith("issue"):
            n_id = f"Issue:{hit.key}"
            add_node(n_id, "Issue", f"#{hit.number}: {hit.title}", state=hit.state, url=hit.url)
            linked = False
            for fp in hit_paths:
                if fp in target_file_set or f"File:{fp}" in nodes_map:
                    add_node(f"File:{fp}", "File", fp)
                    add_edge(n_id, f"File:{fp}", "MENTIONS_FILE")
                    linked = True
            if not linked and target_file_set:
                for row in graph.execute(
                    "MATCH (i:Issue {key: $k})-[:MENTIONS_FILE]->(f:File) WHERE f.path IN $fps RETURN f.path AS path",
                    {"k": hit.key, "fps": list(target_file_set)},
                ):
                    add_node(f"File:{row['path']}", "File", str(row["path"]))
                    add_edge(n_id, f"File:{row['path']}", "MENTIONS_FILE")
                    linked = True
            if not linked and focus_id and focus_id != n_id:
                add_edge(n_id, focus_id, "SIMILAR_TO")
        else:
            n_id = f"PR:{hit.key}"
            add_node(
                n_id,
                "PullRequest",
                f"PR #{hit.number}: {hit.title}",
                state=hit.state,
                url=hit.url,
                collision=hit.kind == "open_pr_file_overlap",
            )
            linked = False
            for fp in hit_paths:
                add_node(f"File:{fp}", "File", fp)
                add_edge(n_id, f"File:{fp}", "TOUCHES")
                linked = True
            # Query specifically against target files (never arbitrary LIMIT 10 that drops collision edges)
            if target_file_set:
                for row in graph.execute(
                    "MATCH (p:PullRequest {key: $k})-[:TOUCHES]->(f:File) WHERE f.path IN $fps RETURN f.path AS path",
                    {"k": hit.key, "fps": list(target_file_set)},
                ):
                    add_node(f"File:{row['path']}", "File", str(row["path"]))
                    add_edge(n_id, f"File:{row['path']}", "TOUCHES")
                    linked = True
            for row in graph.execute(
                "MATCH (p:PullRequest {key: $k})-[r:CLOSES|MENTIONS]->(i:Issue) RETURN i.key AS ik, i.number AS n, i.title AS t, type(r) AS rt",
                {"k": hit.key},
            ):
                i_id = f"Issue:{row['ik']}"
                add_node(i_id, "Issue", f"#{row['n']}: {row['t']}")
                add_edge(n_id, i_id, str(row["rt"]))
                linked = True
            for row in graph.execute(
                "MATCH (i:Issue)-[r:MENTIONS]->(p:PullRequest {key: $k}) RETURN i.key AS ik, i.number AS n, i.title AS t, type(r) AS rt",
                {"k": hit.key},
            ):
                i_id = f"Issue:{row['ik']}"
                add_node(i_id, "Issue", f"#{row['n']}: {row['t']}")
                add_edge(i_id, n_id, str(row["rt"]))
                linked = True
            if not linked and focus_id and focus_id != n_id:
                add_edge(n_id, focus_id, "SIMILAR_TO")

    # 4. Add top reviewers & governance edges connected cleanly to the main graph
    repo_name = _resolve_repo_name(graph)
    has_gov_reviewer = any(bool(rev.governance_role) for rev in (reviewers or [])[:8])
    repo_id = f"Repo:{repo_name}" if (repo_name and has_gov_reviewer) else None
    if repo_id:
        add_node(repo_id, "Repo", repo_name)
        if focus_id and focus_id != repo_id:
            add_edge(repo_id, focus_id, "CONTAINS")
    for rev in (reviewers or [])[:8]:
        u_id = f"Person:{rev.login}"
        rev_edges: list[tuple[str, str, str, dict[str, Any]]] = []
        if rev.governance_role and repo_id:
            rev_edges.append((u_id, repo_id, "GOVERNS", {"role": rev.governance_role}))
        for fp in rev.reviewed_files:
            if f"File:{fp}" in nodes_map:
                rev_edges.append((u_id, f"File:{fp}", "REVIEWED_AREA", {}))
        if rev.is_codeowner:
            for fp in files:
                if f"File:{fp}" in nodes_map:
                    rev_edges.append((u_id, f"File:{fp}", "OWNS_PATH", {}))
        if not rev_edges and focus_id and focus_id != u_id:
            rev_edges.append((u_id, focus_id, "REVIEWED_AREA", {}))
        if rev_edges:
            add_node(
                u_id,
                "Person",
                f"@{rev.login}",
                governance_role=rev.governance_role,
                github_association=rev.github_association,
                hidden_governance=rev.hidden_governance_role,
            )
            for src, dst, rel, props in rev_edges:
                add_edge(src, dst, rel, **props)

    # 5. Final universal invariant: zero disconnected orphan nodes in multi-node subgraphs
    if len(nodes_map) > 1 and focus_id and focus_id in nodes_map:
        connected_ids = {e["source"] for e in edges} | {e["target"] for e in edges}
        for nid in list(nodes_map.keys()):
            if nid not in connected_ids and nid != focus_id:
                add_edge(nid, focus_id, "RELATED_TO")

    return paths, SubgraphPayload(nodes=list(nodes_map.values()), edges=edges)


def find_external_cross_refs(
    graph: ContriberossGraph,
    issue_number: int | None = None,
    *,
    target_label: str = "Issue",
) -> list[ExternalCrossRef]:
    """Return cross-repository GitHub timeline references linked to a local Issue or PullRequest."""
    if issue_number is None or target_label not in ("Issue", "PullRequest"):
        return []
    rows = graph.execute(
        f"""
        MATCH (e:ExternalRef)-[r:CROSS_REFERENCES]->(t:{target_label} {{number: $num}})
        RETURN e.key AS key, e.repo AS repo, e.number AS number,
               coalesce(e.kind, 'issue') AS kind, coalesce(e.title, '') AS title,
               coalesce(e.state, 'open') AS state, coalesce(e.draft, false) AS draft,
               coalesce(e.author, '') AS author, coalesce(e.url, '') AS url,
               coalesce(r.actor, '') AS actor,
               coalesce(r.created_at, coalesce(e.referenced_at, '')) AS referenced_at
        ORDER BY e.repo ASC, e.number DESC
        LIMIT 25
        """,
        {"num": int(issue_number)},
    )
    return [
        ExternalCrossRef(
            key=str(row["key"]),
            repo=str(row["repo"]),
            number=int(row["number"]),
            kind=str(row["kind"] or "issue"),
            title=str(row["title"] or ""),
            state=str(row["state"] or "open"),
            draft=bool(row["draft"]),
            author=str(row["author"] or ""),
            url=str(row["url"] or ""),
            actor=str(row["actor"] or ""),
            referenced_at=str(row["referenced_at"] or ""),
        )
        for row in rows
    ]


def find_partially_addressed_by(
    graph: ContriberossGraph,
    issue_number: int | None = None,
) -> list[dict[str, Any]]:
    """Return merged same-repo PRs linked to an open issue via PARTIALLY_ADDRESSED_BY or timeline MENTIONS."""
    if issue_number is None:
        return []
    rows = graph.execute(
        """
        MATCH (i:Issue {number: $num})
        OPTIONAL MATCH (i)-[pa:PARTIALLY_ADDRESSED_BY]->(p1:PullRequest)
        WITH i, collect(DISTINCT {
            key: p1.key, number: p1.number, title: coalesce(p1.title, ''),
            state: coalesce(p1.state, 'merged'), url: coalesce(p1.url, ''),
            merged_at: coalesce(p1.merged_at, ''), actor: coalesce(pa.actor, '')
        }) AS explicit_prs
        OPTIONAL MATCH (p2:PullRequest {state: 'merged'})-[:CLOSES|MENTIONS]->(i)
        WITH i, explicit_prs, collect(DISTINCT {
            key: p2.key, number: p2.number, title: coalesce(p2.title, ''),
            state: 'merged', url: coalesce(p2.url, ''),
            merged_at: coalesce(p2.merged_at, ''), actor: ''
        }) AS linked_prs
        OPTIONAL MATCH (i)-[:MENTIONS]->(p3:PullRequest {state: 'merged'})
        WITH explicit_prs, linked_prs, collect(DISTINCT {
            key: p3.key, number: p3.number, title: coalesce(p3.title, ''),
            state: 'merged', url: coalesce(p3.url, ''),
            merged_at: coalesce(p3.merged_at, ''), actor: ''
        }) AS comment_prs
        RETURN explicit_prs, linked_prs, comment_prs
        LIMIT 1
        """,
        {"num": int(issue_number)},
    )
    if not rows:
        return []
    seen: dict[int, dict[str, Any]] = {}
    for bucket in (
        rows[0].get("explicit_prs") or [],
        rows[0].get("linked_prs") or [],
        rows[0].get("comment_prs") or [],
    ):
        for entry in bucket:
            if not isinstance(entry, dict) or entry.get("number") is None:
                continue
            pnum = int(entry["number"])
            if pnum not in seen:
                seen[pnum] = {
                    "key": str(entry.get("key") or ""),
                    "number": pnum,
                    "title": str(entry.get("title") or ""),
                    "state": str(entry.get("state") or "merged"),
                    "url": str(entry.get("url") or ""),
                    "merged_at": str(entry.get("merged_at") or ""),
                    "actor": str(entry.get("actor") or ""),
                }
    return sorted(seen.values(), key=lambda item: item["number"], reverse=True)


def find_parent_epic_health(
    graph: ContriberossGraph,
    issue_number: int | None = None,
) -> list[ParentEpicHealth]:
    """Traverse `(child:Issue)-[:PART_OF]->(parent:Issue)` to surface epic staffing/priority warnings."""
    if issue_number is None:
        return []
    rows = graph.execute(
        """
        MATCH (c:Issue {number: $num})-[:PART_OF]->(p:Issue)
        RETURN p.key AS key,
               p.number AS number,
               coalesce(p.title, '') AS title,
               coalesce(p.state, 'open') AS state,
               coalesce(p.url, '') AS url,
               coalesce(p.labels, []) AS labels,
               coalesce(p.epic_health_signals, []) AS epic_health_signals,
               coalesce(p.deprecation_signals, []) AS deprecation_signals
        ORDER BY p.number DESC
        """,
        {"num": int(issue_number)},
    )
    epics: list[ParentEpicHealth] = []
    seen: set[int] = set()
    for row in rows:
        if row.get("number") is None:
            continue
        pnum = int(row["number"])
        if pnum in seen:
            continue
        seen.add(pnum)
        warnings = [str(w) for w in (row.get("epic_health_signals") or []) if w]
        dep_sigs = [str(d) for d in (row.get("deprecation_signals") or []) if d]
        state = str(row.get("state") or "open").lower()
        if state == "closed" and not any("parent epic is closed" in w.lower() for w in warnings):
            warnings.append("Parent epic is already closed — verify whether remaining sub-issues are still wanted.")
        epics.append(
            ParentEpicHealth(
                key=str(row.get("key") or ""),
                number=pnum,
                title=str(row.get("title") or ""),
                state=state,
                url=str(row.get("url") or ""),
                labels=[str(lb) for lb in (row.get("labels") or []) if lb],
                warnings=warnings,
                deprecation_signals=dep_sigs,
            )
        )
    return epics


def _detect_local_origin_slug(repo_root: str) -> str:
    """Return `owner/repo` for `origin` remote if configured on `repo_root`, else empty string."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo_root, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    raw = (proc.stdout or "").strip()
    if not raw:
        return ""
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", raw, re.IGNORECASE)
    return m.group(1) if m else ""


def _list_head_paths(repo_root: str) -> tuple[set[str], set[str]] | None:
    """Return (tracked_files, tracked_dirs) at git HEAD via `git ls-tree`, or None on failure."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo_root, "ls-tree", "-r", "--name-only", "-z", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    head_files: set[str] = set()
    head_dirs: set[str] = set()
    for raw_entry in (proc.stdout or "").split("\0"):
        entry = normalize_repo_path(raw_entry).rstrip("/")
        if not entry:
            continue
        head_files.add(entry)
        parts = entry.split("/")
        for i in range(1, len(parts)):
            head_dirs.add("/".join(parts[:i]))
    return head_files, head_dirs


def check_paths_at_head(
    repo_dir: str | Path | None,
    target_files: list[str],
    mentioned_dirs: list[str] | None = None,
    *,
    issue_created_at: str = "",
    expected_repo: str = "",
) -> tuple[dict[str, bool], list[dict[str, Any]]]:
    """Verify whether referenced files and directories exist at git HEAD in a local checkout.

    Uses `git ls-tree -r --name-only -z HEAD` (no direct filesystem access with untrusted paths)
    and skips verification when `repo_dir`'s git `origin` remote points to a different repository
    than `expected_repo`.
    """
    if not repo_dir:
        return {}, []
    root = Path(repo_dir).resolve()
    if not root.is_dir() or not (root / ".git").exists():
        return {}, []
    root_real = os.path.realpath(str(root))
    if expected_repo:
        origin_slug = _detect_local_origin_slug(root_real)
        if origin_slug and origin_slug.lower() != expected_repo.strip().lower():
            return {}, []
    head_index = _list_head_paths(root_real)
    if head_index is None:
        return {}, []
    head_files, head_dirs = head_index
    issue_ts = normalize_iso_utc(issue_created_at)

    existence_map: dict[str, bool] = {}
    missing_entries: list[dict[str, Any]] = []
    seen_missing: set[str] = set()

    def _inspect_one(raw_path: str, kind: str) -> None:
        rel = normalize_repo_path(raw_path).rstrip("/")
        if not rel or rel.startswith(("..", "/")) or "/../" in f"/{rel}/":
            return
        exists = (rel in head_files) if kind == "file" else (rel in head_dirs)
        if kind == "file":
            existence_map[rel] = exists
        if exists or rel in seen_missing:
            return
        seen_missing.add(rel)

        deletion_commit = ""
        deletion_date = ""
        deletion_subject = ""
        deleted_after_issue = False
        try:
            proc = subprocess.run(
                [
                    "git",
                    "-C",
                    root_real,
                    "log",
                    "-n",
                    "1",
                    "--diff-filter=D",
                    "--format=%H%x1f%cI%x1f%s",
                    "--",
                    rel,
                ],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            line = (proc.stdout or "").strip().splitlines()[0] if (proc.stdout or "").strip() else ""
            if line and "\x1f" in line:
                parts = line.split("\x1f", 2)
                deletion_commit = parts[0][:12]
                deletion_date = normalize_iso_utc(parts[1]) if len(parts) > 1 else ""
                deletion_subject = parts[2].strip() if len(parts) > 2 else ""
                if issue_ts and deletion_date and deletion_date >= issue_ts:
                    deleted_after_issue = True
        except (OSError, subprocess.SubprocessError):
            pass

        missing_entries.append(
            {
                "path": rel,
                "kind": kind,
                "exists_at_head": False,
                "deleted_after_issue": deleted_after_issue,
                "deletion_commit": deletion_commit,
                "deletion_date": deletion_date,
                "deletion_subject": deletion_subject,
            }
        )

    for fp in target_files[:30]:
        _inspect_one(fp, "file")
    for dp in (mentioned_dirs or [])[:20]:
        _inspect_one(dp, "dir")

    return existence_map, missing_entries


def run_preflight(
    graph: ContriberossGraph,
    *,
    issue_number: int | None = None,
    target_files: list[str] | None = None,
    query_text: str = "",
    exclude_pr: int | None = None,
    current_user: str = "",
    repo_dir: str | Path | None = None,
) -> PreflightReport:
    """Execute all 4 Relate preflight engines and synthesize a clear GO/STOP verdict."""
    t0 = time.perf_counter()
    repo = _resolve_repo_name(graph)
    files = [normalize_repo_path(f) for f in (target_files or []) if f.strip()]
    effective_query = query_text.strip()
    issue_meta: dict[str, Any] | None = None

    effective_exclude_pr = exclude_pr
    not_found_msg = ""

    if issue_number is not None:
        issue_meta, issue_files, issue_title, auto_exclude = _resolve_issue_context(graph, issue_number)
        if issue_meta is None:
            not_found_msg = (
                f"Issue or PR #{issue_number} is not in this .rl snapshot. "
                "Pick an ingested Issue/PR from the dropdown or re-ingest with `--prs` / `--issues`."
            )
        else:
            if effective_exclude_pr is None and auto_exclude is not None:
                effective_exclude_pr = auto_exclude
            for fp in issue_files:
                if fp not in files:
                    files.append(fp)
            if not effective_query and issue_title:
                effective_query = issue_title

    if not_found_msg and not files and not effective_query:
        fresh = graph_snapshot_freshness(graph)
        return PreflightReport(
            repo=repo,
            verdict="NOT FOUND IN SNAPSHOT",
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            snapshot_ingested_at=str(fresh["ingested_at"]),
            snapshot_status=str(fresh["status"]),
            reasons=[not_found_msg],
        )

    collisions = check_collisions(
        graph,
        target_files=files,
        query_text=effective_query,
        exclude_pr=effective_exclude_pr,
        exclude_issue=issue_number if (issue_meta and issue_meta.get("kind") == "issue") else None,
        issue_number=issue_number if (issue_meta and issue_meta.get("kind") == "issue") else None,
    )
    reviewers = find_reviewers(graph, target_files=files)
    blast = check_blast_radius(graph, target_files=files)
    target_label = "PullRequest" if (issue_meta and issue_meta.get("kind") == "pr") else "Issue"
    external_refs = find_external_cross_refs(graph, issue_number=issue_number, target_label=target_label)
    partially_addressed = (
        find_partially_addressed_by(graph, issue_number=issue_number)
        if (issue_meta and issue_meta.get("kind") == "issue")
        else []
    )
    parent_epics = (
        find_parent_epic_health(graph, issue_number=issue_number)
        if (issue_meta and issue_meta.get("kind") == "issue")
        else []
    )
    mentioned_dirs = list(issue_meta.get("mentioned_dirs") or []) if issue_meta else []
    issue_created_at = str(issue_meta.get("created_at") or "") if issue_meta else ""
    head_exists_map, missing_at_head = check_paths_at_head(
        repo_dir,
        files,
        mentioned_dirs,
        issue_created_at=issue_created_at,
        expected_repo=repo,
    )
    for b in blast:
        if b.path in head_exists_map:
            b.exists_at_head = head_exists_map[b.path]
    lineage_paths, subgraph = trace_lineage(
        graph,
        issue_number=issue_number if (issue_meta and issue_meta.get("kind") == "issue") else None,
        target_files=files,
        collisions=collisions,
        reviewers=reviewers,
    )
    if issue_meta and issue_meta.get("kind") == "pr":
        pr_node_id = f"PR:{issue_meta['key']}"
        if not any(n["id"] == pr_node_id for n in subgraph.nodes):
            subgraph.nodes.insert(
                0,
                {
                    "id": pr_node_id,
                    "label": "PullRequest",
                    "title": f"PR #{issue_meta['number']}: {issue_meta['title']}",
                    "state": issue_meta["state"],
                    "url": issue_meta["url"],
                    "author": issue_meta.get("author", ""),
                    "focus": True,
                },
            )
            for fp in files[:10]:
                fid = f"File:{fp}"
                if any(n["id"] == fid for n in subgraph.nodes):
                    subgraph.edges.append({"source": pr_node_id, "target": fid, "type": "TOUCHES"})

    if external_refs and issue_meta:
        focus_node_id = (
            f"PR:{issue_meta['key']}" if issue_meta.get("kind") == "pr" else f"Issue:{issue_meta['key']}"
        )
        existing_node_ids = {n["id"] for n in subgraph.nodes}
        for xref in external_refs[:10]:
            ext_id = f"ExternalRef:{xref.key}"
            if ext_id not in existing_node_ids:
                subgraph.nodes.append(
                    {
                        "id": ext_id,
                        "label": "ExternalRef",
                        "title": f"{xref.key}: {xref.title}" if xref.title else xref.key,
                        "state": xref.state,
                        "kind": xref.kind,
                        "repo": xref.repo,
                        "url": xref.url,
                    }
                )
                existing_node_ids.add(ext_id)
            if focus_node_id in existing_node_ids:
                subgraph.edges.append(
                    {
                        "source": ext_id,
                        "target": focus_node_id,
                        "type": "CROSS_REFERENCES",
                        "actor": xref.actor,
                    }
                )

    if parent_epics and issue_meta and issue_meta.get("kind") == "issue":
        focus_node_id = f"Issue:{issue_meta['key']}"
        existing_node_ids = {n["id"] for n in subgraph.nodes}
        for pe in parent_epics[:5]:
            pe_node_id = f"Issue:{pe.key}"
            if pe_node_id not in existing_node_ids:
                subgraph.nodes.append(
                    {
                        "id": pe_node_id,
                        "label": "Issue",
                        "title": f"Epic #{pe.number}: {pe.title}",
                        "state": pe.state,
                        "url": pe.url,
                    }
                )
                existing_node_ids.add(pe_node_id)
            if focus_node_id in existing_node_ids:
                subgraph.edges.append(
                    {
                        "source": focus_node_id,
                        "target": pe_node_id,
                        "type": "PART_OF",
                    }
                )

    reasons: list[str] = []
    actor = str(current_user or "").strip().lstrip("@").lower()
    open_direct = [c for c in collisions if c.kind in ("open_pr_file_overlap", "open_pr_issue_link")]
    own_draft_direct: list[CollisionHit] = []
    blocking_direct: list[CollisionHit] = []
    for hit in open_direct:
        if actor and hit.draft and hit.author.strip().lower() == actor:
            hit.is_own_draft = True
            hit.risk = "LOW"
            overlap_paths = [
                str(d.get("path", "")) for d in (hit.overlap_details or []) if isinstance(d, dict) and d.get("path")
            ]
            file_preview = ", ".join(f"`{p}`" for p in overlap_paths[:3]) or "target file(s)"
            hit.recommendation = (
                f"Your own draft PR #{hit.number} touches {file_preview} — soft warning only "
                "(not an external contributor collision). Coordinate or stack with your own branch as needed."
            )
            if not any("your own draft PR" in ev for ev in hit.evidence):
                hit.evidence.append("your own draft PR")
            own_draft_direct.append(hit)
        else:
            blocking_direct.append(hit)

    dead_files = [b for b in blast if b.probable_dead_code]
    high_blast = [
        b
        for b in blast
        if len(b.workflows_calling) > 0 or len(b.inbound_references) >= 2 or len(b.co_changed_files) >= 3
    ]
    issue_assignees = list(issue_meta.get("assignees") or []) if issue_meta else []
    issue_claims = list(issue_meta.get("claim_signals") or []) if issue_meta else []
    issue_deprecations = list(issue_meta.get("deprecation_signals") or []) if issue_meta else []
    flagged_parent_epics = [
        pe for pe in parent_epics if pe.warnings or pe.deprecation_signals or pe.state == "closed"
    ]
    post_issue_deletions = [m for m in missing_at_head if m.get("deleted_after_issue")]

    if blocking_direct:
        verdict = "STOP — ACTIVE COLLISION"
        pr_nums = ", ".join(f"#{c.number}" for c in blocking_direct[:3])
        reasons.append(f"Open PR(s) already reference or touch target area: {pr_nums}.")
    elif post_issue_deletions:
        verdict = "STOP — STALE / DELETED AT HEAD"
        for md in post_issue_deletions[:3]:
            commit_note = f" (deleted in {md['deletion_commit']}: {md['deletion_subject']})" if md.get("deletion_commit") else ""
            reasons.append(f"Referenced {md['kind']} `{md['path']}` was deleted at HEAD after this issue opened{commit_note}.")
    elif dead_files:
        verdict = "STOP — PROBABLE DEAD CODE"
        for df in dead_files:
            reasons.append(f"{df.path}: {df.dead_code_reason}")
    elif issue_deprecations:
        verdict = "CAUTION — MAINTAINER DEPRECATION / ROADMAP HOLD"
        reasons.append(f"Maintainer deprecation/roadmap signal: {'; '.join(issue_deprecations[:2])}.")
    elif flagged_parent_epics:
        verdict = "CAUTION — PARENT EPIC HEALTH WARNING"
        for pe in flagged_parent_epics[:2]:
            pe_msgs = pe.warnings or pe.deprecation_signals or [f"parent epic state is '{pe.state}'"]
            reasons.append(f"Parent epic #{pe.number} ({pe.title[:60]}): {'; '.join(pe_msgs[:2])}.")
    elif issue_assignees or issue_claims:
        verdict = "CAUTION — ACTIVE CLAIM / DISCUSSION"
        if issue_assignees:
            reasons.append(f"Issue is already assigned to: {', '.join(f'@{a}' for a in issue_assignees[:3])}.")
        if issue_claims:
            reasons.append(f"Active contributor claim: {'; '.join(issue_claims[:2])}.")
    elif partially_addressed:
        verdict = "CAUTION — PARTIALLY ADDRESSED / CHECK SCOPE"
        pr_preview = ", ".join(f"#{p['number']} ({p['title'][:48]})" for p in partially_addressed[:3])
        reasons.append(f"Merged same-repo PR(s) already reference this issue: {pr_preview}.")
    elif missing_at_head:
        verdict = "CAUTION — MISSING AT HEAD"
        for md in missing_at_head[:3]:
            commit_note = f" (last deleted in {md['deletion_commit']})" if md.get("deletion_commit") else ""
            reasons.append(f"Referenced {md['kind']} `{md['path']}` does not exist at HEAD{commit_note}.")
    elif high_blast:
        verdict = "CAUTION — HIGH BLAST RADIUS"
        for hb in high_blast:
            reasons.append(
                f"{hb.path} is called by {len(hb.workflows_calling)} workflow(s), "
                f"{len(hb.inbound_references)} file(s), and co-changes with {len(hb.co_changed_files)} sibling(s)."
            )
    elif own_draft_direct:
        verdict = "CAUTION — YOUR OWN DRAFT PR"
        pr_nums = ", ".join(f"#{c.number}" for c in own_draft_direct[:3])
        reasons.append(
            f"Your own draft PR(s) touch target file(s): {pr_nums} (soft warning — no other contributor collision)."
        )
    else:
        verdict = "CLEAR — READY TO BRANCH"
        reasons.append("No open colliding PRs or dead-code traps found on target files.")

    # Always append secondary risk signals so nothing is hidden beneath a higher-precedence verdict
    if issue_deprecations and verdict != "CAUTION — MAINTAINER DEPRECATION / ROADMAP HOLD":
        reasons.append(f"Maintainer deprecation/roadmap signal: {'; '.join(issue_deprecations[:2])}.")
    if flagged_parent_epics and verdict != "CAUTION — PARENT EPIC HEALTH WARNING":
        for pe in flagged_parent_epics[:2]:
            pe_msgs = pe.warnings or pe.deprecation_signals or [f"state={pe.state}"]
            reasons.append(f"Parent epic #{pe.number} warning: {'; '.join(pe_msgs[:2])}.")
    if issue_claims and verdict != "CAUTION — ACTIVE CLAIM / DISCUSSION":
        reasons.append(f"Active contributor claim: {'; '.join(issue_claims[:2])}.")
    if partially_addressed and verdict != "CAUTION — PARTIALLY ADDRESSED / CHECK SCOPE":
        pr_preview = ", ".join(f"#{p['number']}" for p in partially_addressed[:3])
        reasons.append(f"Partially addressed by merged PR(s): {pr_preview} — verify remaining scope.")
    if missing_at_head and verdict not in ("STOP — STALE / DELETED AT HEAD", "CAUTION — MISSING AT HEAD"):
        paths_preview = ", ".join(f"`{m['path']}`" for m in missing_at_head[:3])
        reasons.append(f"Referenced path(s) missing at HEAD: {paths_preview}.")

    if own_draft_direct and verdict != "CAUTION — YOUR OWN DRAFT PR":
        pr_nums = ", ".join(f"#{c.number}" for c in own_draft_direct[:3])
        reasons.append(f"Note: your own draft PR(s) also touch target file(s): {pr_nums} (soft warning).")

    repo_meta = graph.execute(
        "MATCH (r:Repo) RETURN coalesce(r.ingested_at, '') AS ingested_at, coalesce(r.open_prs_truncated, false) AS trunc ORDER BY ingested_at DESC LIMIT 1"
    )
    fresh = snapshot_freshness(str(repo_meta[0].get("ingested_at") or "") if repo_meta else "")
    if repo_meta and repo_meta[0].get("trunc"):
        reasons.append(
            "Snapshot caveat: open-PR ingestion hit its page cap; verify live open PRs on GitHub before branching."
        )

    hidden_gov = [r for r in reviewers if r.hidden_governance_role]
    if hidden_gov:
        names = ", ".join(f"@{r.login} ({r.governance_role})" for r in hidden_gov[:3])
        reasons.append(
            f"Governance alert: {names} hold repo authority in governance docs even though GitHub association is '{hidden_gov[0].github_association or 'hidden'}'."
        )

    if external_refs:
        preview = ", ".join(
            f"{x.key} ({x.state} {'PR' if x.kind == 'pr' else 'issue'})"
            for x in external_refs[:3]
        )
        extra = f" (+{len(external_refs) - 3} more)" if len(external_refs) > 3 else ""
        reasons.append(f"Cross-repo context: {len(external_refs)} external timeline reference(s) — {preview}{extra}.")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return PreflightReport(
        repo=repo,
        verdict=verdict,
        elapsed_ms=elapsed_ms,
        snapshot_ingested_at=str(fresh["ingested_at"]),
        snapshot_status=str(fresh["status"]),
        reasons=reasons,
        target_issue=issue_meta,
        target_files=files,
        query_text=effective_query,
        collisions=collisions,
        reviewers=reviewers,
        blast_radius=blast,
        lineage_paths=lineage_paths,
        external_references=external_refs,
        partially_addressed_by=partially_addressed,
        deprecation_signals=issue_deprecations,
        parent_epics=parent_epics,
        mentioned_dirs=mentioned_dirs,
        missing_at_head=missing_at_head,
        subgraph=subgraph,
    )


def triage_open_issues(graph: ContriberossGraph, limit: int = 15) -> TriageReport:
    """Rank open issues by graph readiness score using multi-hop Relate Cypher signals."""
    t0 = time.perf_counter()
    repo = _resolve_repo_name(graph)

    rows = graph.execute(
        """
        MATCH (i:Issue {state: 'open'})
        OPTIONAL MATCH (op:PullRequest {state: 'open'})-[:CLOSES|MENTIONS]->(i)
        OPTIONAL MATCH (i)-[:MENTIONS]->(op2:PullRequest {state: 'open'})
        OPTIONAL MATCH (i)-[:MENTIONS_FILE]->(mf:File)
        OPTIONAL MATCH (fp:PullRequest {state: 'open'})-[:TOUCHES]->(mf)
        OPTIONAL MATCH (mp:PullRequest {state: 'merged'})-[:CLOSES|MENTIONS]->(i)
        OPTIONAL MATCH (i)-[:MENTIONS]->(mp2:PullRequest {state: 'merged'})
        RETURN i.number AS number,
               i.key AS key,
               i.title AS title,
               coalesce(i.url, '') AS url,
               coalesce(i.labels, []) AS labels,
               coalesce(i.assignees, []) AS assignees,
               coalesce(i.claim_signals, []) AS claim_signals,
               collect(DISTINCT op.number) AS direct_open_prs,
               collect(DISTINCT op2.number) AS comment_open_prs,
               collect(DISTINCT fp.number) AS file_open_prs,
               collect(DISTINCT mp.number) AS merged_prs,
               collect(DISTINCT mp2.number) AS comment_merged_prs,
               collect(DISTINCT mf.path) AS mentioned_files,
               collect(DISTINCT mf.missing_workflow_ref) AS dead_refs
        ORDER BY i.number DESC
        """
    )

    candidates: list[TriageCandidate] = []
    for row in rows:
        num = int(row["number"])
        title = str(row["title"] or "")
        labels = [str(lbl) for lbl in (row["labels"] or []) if lbl]
        lower_labels = {lbl.lower() for lbl in labels}
        assignees = [str(a) for a in (row["assignees"] or []) if a]
        claim_signals = [str(c) for c in (row["claim_signals"] or []) if c]
        direct_open = sorted(
            {
                int(n)
                for n in list(row["direct_open_prs"] or []) + list(row.get("comment_open_prs") or [])
                if n is not None
            }
        )
        file_open = sorted({int(n) for n in (row["file_open_prs"] or []) if n is not None})
        blocking = sorted(set(direct_open) | set(file_open))
        merged = sorted(
            {
                int(n)
                for n in list(row["merged_prs"] or []) + list(row.get("comment_merged_prs") or [])
                if n is not None
            }
        )
        mentioned_files = sorted({str(p) for p in (row["mentioned_files"] or []) if p})
        dead_refs = [str(d) for d in (row["dead_refs"] or []) if d]

        score = 70
        reasons: list[str] = []

        if direct_open:
            score -= 60
            reasons.append(f"Open PR(s) already linked: {', '.join(f'#{n}' for n in direct_open[:3])}")
        elif file_open:
            score -= 45
            reasons.append(f"Open PR(s) touching mentioned file(s): {', '.join(f'#{n}' for n in file_open[:3])}")
        else:
            score += 15
            reasons.append("No open PRs currently linked or colliding on mentioned files.")

        if assignees:
            score -= 55
            reasons.append(f"Already assigned to: {', '.join(f'@{a}' for a in assignees[:3])}")

        if claim_signals:
            score -= 45
            reasons.append(f"Active contributor claim in comments: {claim_signals[0]}")

        if dead_refs:
            score -= 50
            reasons.append(f"Mentions file with missing workflow ref: {dead_refs[0]}")

        hold_hits = sorted(lower_labels & _HOLD_LABELS)
        if hold_hits:
            score -= 20
            reasons.append(f"Hold/triage label present ({', '.join(hold_hits[:2])}) — verify maintainer alignment first.")

        if "good first issue" in lower_labels or "documentation" in lower_labels:
            score += 12
            reasons.append("Scoped label (good first issue / documentation).")
        elif "bug" in lower_labels:
            score += 8
            reasons.append("Actionable bug label.")

        if "epic" in lower_labels or _EPIC_RE.search(title) or "release" in title.lower():
            score -= 20
            reasons.append("Broad umbrella/epic or release tracker (not a single PR).")

        if mentioned_files:
            score += 5
            reasons.append(f"Explicit file target(s): {', '.join(mentioned_files[:3])}")

        if merged:
            score += 5
            reasons.append(f"Prior merged context PR(s): {', '.join(f'#{n}' for n in merged[:2])}")

        clamped = max(0, min(100, score))
        if blocking or dead_refs:
            status = "AVOID — CLAIMED"
        elif assignees:
            status = "AVOID — ASSIGNED"
        elif claim_signals:
            status = "AVOID — CLAIMED IN COMMENTS"
        elif clamped >= 75:
            status = "CANDIDATE — VERIFY LIVE"
        else:
            status = "NEEDS CHECK"

        candidates.append(
            TriageCandidate(
                number=num,
                key=str(row["key"]),
                title=title,
                url=str(row["url"] or ""),
                labels=labels,
                status=status,
                score=clamped,
                open_prs_blocking=blocking,
                mentioned_files=mentioned_files,
                reasons=reasons,
            )
        )

    candidates.sort(key=lambda c: (-c.score, len(c.open_prs_blocking), -c.number))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return TriageReport(
        repo=repo,
        elapsed_ms=elapsed_ms,
        total_open_issues=len(rows),
        candidates=candidates[:limit],
    )


def contributor_profile(graph: ContriberossGraph, login: str) -> ContributorReport:
    """Build a contributor ego-graph: authored PRs, live conflict radar, reviewers, & adjacent issues."""
    t0 = time.perf_counter()
    repo = _resolve_repo_name(graph)
    norm_login = login.strip().lstrip("@")
    if not norm_login:
        return ContributorReport(repo=repo, login="", found=False, elapsed_ms=0.0)

    person_rows = graph.execute(
        """
        MATCH (u:Person)
        WHERE toLower(u.login) = toLower($login)
        OPTIONAL MATCH (u)-[g:GOVERNS]->(:Repo)
        RETURN u.login AS login, coalesce(u.name, '') AS name,
               coalesce(u.github_association, '') AS assoc,
               coalesce(g.role, '') AS gov_role
        LIMIT 1
        """,
        {"login": norm_login},
    )
    if not person_rows:
        fallback_issue_authors = graph.execute(
            """
            MATCH (i:Issue)
            WHERE toLower(coalesce(i.author, '')) = toLower($login)
            RETURN i.author AS login
            LIMIT 1
            """,
            {"login": norm_login},
        )
        if not fallback_issue_authors:
            return ContributorReport(
                repo=repo,
                login=norm_login,
                found=False,
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        prow = {"login": str(fallback_issue_authors[0]["login"]), "name": "", "assoc": "", "gov_role": ""}
    else:
        prow = person_rows[0]
    exact_login = str(prow["login"])
    gov_role = str(prow["gov_role"] or "")
    assoc = str(prow["assoc"] or "")

    pr_rows = graph.execute(
        """
        MATCH (u:Person {login: $login})-[:AUTHORED]->(p:PullRequest)
        OPTIONAL MATCH (p)-[:TOUCHES]->(f:File)
        RETURN p.number AS number, p.key AS key, p.title AS title, p.state AS state,
               coalesce(p.url, '') AS url, collect(DISTINCT f.path) AS files
        ORDER BY CASE WHEN p.state = 'open' THEN 0 WHEN p.state = 'merged' THEN 1 ELSE 2 END, p.number DESC
        """,
        {"login": exact_login},
    )

    nodes_map: dict[str, dict[str, Any]] = {}
    edges_seen: set[tuple[str, str, str]] = set()
    edges: list[dict[str, Any]] = []

    def add_node(nid: str, label: str, title: str, **props: Any) -> None:
        if nid not in nodes_map:
            nodes_map[nid] = {"id": nid, "label": label, "title": title, **props}

    def add_edge(src: str, dst: str, rel: str) -> None:
        key = (src, dst, rel)
        if key not in edges_seen:
            edges_seen.add(key)
            edges.append({"source": src, "target": dst, "type": rel})

    me_id = f"Person:{exact_login}"
    add_node(
        me_id,
        "Person",
        f"@{exact_login}",
        focus=True,
        governance_role=gov_role,
        github_association=assoc,
        url=f"https://github.com/{exact_login}",
    )
    if repo and gov_role:
        add_node(f"Repo:{repo}", "Repo", repo)
        add_edge(me_id, f"Repo:{repo}", "GOVERNS")

    authored_prs: list[ContributorPR] = []
    for row in pr_rows:
        pr_key = str(row["key"])
        pr_num = int(row["number"])
        pr_state = str(row["state"])
        pr_files = sorted({str(fp) for fp in (row["files"] or []) if fp})

        rev_rows = graph.execute(
            """
            MATCH (r_u:Person)-[r:REVIEWED]->(p:PullRequest {key: $pk})
            OPTIONAL MATCH (r_u)-[g:GOVERNS]->(:Repo)
            RETURN r_u.login AS login, r.state AS state,
                   coalesce(r_u.github_association, '') AS assoc,
                   coalesce(g.role, '') AS gov_role
            """,
            {"pk": pr_key},
        )
        reviewers_list = [
            {
                "login": str(rr["login"]),
                "state": str(rr["state"]),
                "governance_role": str(rr["gov_role"] or ""),
                "hidden_governance_role": bool(
                    rr["gov_role"] and str(rr["assoc"] or "").upper() in ("", "NONE", "CONTRIBUTOR")
                ),
            }
            for rr in rev_rows
            if not _is_bot_login(str(rr["login"]))
        ]

        # Live conflict radar: OTHER open PRs touching the same files as this PR (with full actionable playbook)
        conf_rows = graph.execute(
            """
            MATCH (p:PullRequest {key: $pk})-[my_t:TOUCHES]->(f:File)<-[oth_t:TOUCHES]-(other:PullRequest {state: 'open'})
            WHERE other.key <> $pk
            OPTIONAL MATCH (oth_u:Person)-[:AUTHORED]->(other)
            OPTIONAL MATCH (:Person)-[rev:REVIEWED]->(other)
            RETURN other.number AS number, other.key AS key, other.title AS title,
                   coalesce(other.draft, false) AS draft,
                   coalesce(other.updated_at, '') AS updated_at,
                   coalesce(other.url, '') AS url,
                   coalesce(oth_u.login, '') AS author,
                   collect(DISTINCT rev.state) AS rev_states,
                   collect(DISTINCT {
                       path: f.path,
                       your_adds: coalesce(my_t.additions, 0),
                       your_dels: coalesce(my_t.deletions, 0),
                       other_adds: coalesce(oth_t.additions, 0),
                       other_dels: coalesce(oth_t.deletions, 0),
                       your_hunks: coalesce(my_t.hunks, []),
                       other_hunks: coalesce(oth_t.hunks, [])
                   }) AS overlap_details
            ORDER BY other.number DESC
            LIMIT 8
            """,
            {"pk": pr_key},
        )
        conflicts: list[dict[str, Any]] = []
        for cr in conf_rows:
            raw_details = sorted(cr["overlap_details"] or [], key=lambda d: str(d.get("path", "")))
            details, hunk_status = _enrich_overlap_hunks(raw_details)
            overlap_paths = [str(d["path"]) for d in details]
            other_churn = sum(int(d.get("other_adds", 0)) + int(d.get("other_dels", 0)) for d in details)
            has_approval = "APPROVED" in (cr["rev_states"] or [])
            risk, rec, diff_cmd, comment = _classify_conflict_action(
                repo=repo,
                other_num=int(cr["number"]),
                other_title=str(cr["title"]),
                other_state="open",
                other_draft=bool(cr["draft"]),
                other_author=str(cr["author"] or ""),
                overlap_files=overlap_paths,
                other_churn=other_churn,
                has_approval=has_approval,
                my_pr_num=pr_num,
                hunk_status=hunk_status,
            )
            oth_url = str(cr["url"] or "")
            conflicts.append(
                {
                    "number": int(cr["number"]),
                    "key": str(cr["key"]),
                    "title": str(cr["title"]),
                    "draft": bool(cr["draft"]),
                    "updated_at": str(cr["updated_at"] or ""),
                    "author": str(cr["author"] or ""),
                    "url": oth_url,
                    "files_url": f"{oth_url}/files" if oth_url else "",
                    "overlap": overlap_paths,
                    "overlap_details": details,
                    "hunk_status": hunk_status,
                    "risk": risk,
                    "recommendation": rec,
                    "diff_command": diff_cmd,
                    "rebase_command": "git fetch upstream && git rebase upstream/main",
                    "pr_comment_template": comment,
                }
            )

        authored_prs.append(
            ContributorPR(
                number=pr_num,
                key=pr_key,
                title=str(row["title"]),
                state=pr_state,
                url=str(row["url"]),
                files=pr_files,
                reviewers=reviewers_list,
                conflicting_open_prs=conflicts,
            )
        )

        # Populate ego-subgraph
        pid = f"PR:{pr_key}"
        add_node(
            pid,
            "PullRequest",
            f"PR #{pr_num}: {row['title']}",
            state=pr_state,
            url=row["url"],
            collision=bool(conflicts and pr_state == "open"),
        )
        add_edge(me_id, pid, "AUTHORED")
        for fp in pr_files[:6]:
            fid = f"File:{fp}"
            add_node(fid, "File", fp)
            add_edge(pid, fid, "TOUCHES")
        for rev in reviewers_list[:5]:
            rid = f"Person:{rev['login']}"
            add_node(
                rid,
                "Person",
                f"@{rev['login']}",
                governance_role=rev["governance_role"],
                hidden_governance=rev["hidden_governance_role"],
                url=f"https://github.com/{rev['login']}",
            )
            add_edge(rid, pid, "REVIEWED")
        for conf in conflicts[:4]:
            cid = f"PR:{conf['key']}"
            add_node(
                cid,
                "PullRequest",
                f"PR #{conf['number']}: {conf['title']}",
                state="open",
                url=conf["url"],
                collision=True,
            )
            for fp in conf["overlap"][:3]:
                fid = f"File:{fp}"
                add_node(fid, "File", fp)
                add_edge(cid, fid, "TOUCHES")

    edge_issue_rows = graph.execute(
        """
        MATCH (u:Person {login: $login})-[:AUTHORED]->(i:Issue)
        RETURN i.number AS number, i.key AS key, i.title AS title, i.state AS state,
               coalesce(i.url, '') AS url, coalesce(i.labels, []) AS labels,
               coalesce(i.created_at, '') AS created_at
        ORDER BY CASE WHEN i.state = 'open' THEN 0 ELSE 1 END, i.number DESC
        """,
        {"login": exact_login},
    )
    prop_issue_rows = graph.execute(
        """
        MATCH (i:Issue)
        WHERE toLower(coalesce(i.author, '')) = toLower($login)
        RETURN i.number AS number, i.key AS key, i.title AS title, i.state AS state,
               coalesce(i.url, '') AS url, coalesce(i.labels, []) AS labels,
               coalesce(i.created_at, '') AS created_at
        ORDER BY CASE WHEN i.state = 'open' THEN 0 ELSE 1 END, i.number DESC
        """,
        {"login": exact_login},
    )
    merged_issues_by_num: dict[int, dict[str, Any]] = {}
    for ir in (*edge_issue_rows, *prop_issue_rows):
        inum = int(ir["number"])
        if inum not in merged_issues_by_num:
            merged_issues_by_num[inum] = {
                "number": inum,
                "key": str(ir["key"]),
                "title": str(ir["title"]),
                "state": str(ir["state"]),
                "url": str(ir["url"] or ""),
                "labels": [str(lbl) for lbl in (ir.get("labels") or []) if lbl],
                "created_at": str(ir.get("created_at") or ""),
            }
    all_issue_rows = sorted(
        merged_issues_by_num.values(),
        key=lambda r: (0 if r["state"] == "open" else 1, -int(r["number"])),
    )
    authored_issues_total = len(all_issue_rows)
    issue_rows = all_issue_rows[:50]
    for ir in issue_rows[:15]:
        iid = f"Issue:{ir['key']}"
        add_node(iid, "Issue", f"#{ir['number']}: {ir['title']}", state=ir["state"], url=ir["url"])
        add_edge(me_id, iid, "AUTHORED")

    reviewed_rows = graph.execute(
        """
        MATCH (u:Person {login: $login})-[r:REVIEWED]->(p:PullRequest)
        RETURN p.number AS number, p.title AS title, p.state AS state,
               coalesce(p.url, '') AS url, r.state AS review_state
        ORDER BY p.number DESC
        LIMIT 15
        """,
        {"login": exact_login},
    )

    # Adjacent UNCLAIMED open issues:
    # 1) Exclude any open issue already claimed by an open PR via `CLOSES`.
    # 2) Separate direct file matches from high-signal 1-hop neighbors (REFERENCES or CO_CHANGED_WITH >= 2)
    #    and record source_files + from_prs so attribution is 100% transparent.
    direct_adj = graph.execute(
        """
        MATCH (u:Person {login: $login})-[:AUTHORED]->(p:PullRequest)-[:TOUCHES]->(f:File)<-[:MENTIONS_FILE]-(i:Issue {state: 'open'})
        WHERE NOT (:PullRequest {state: 'open'})-[:CLOSES]->(i)
        RETURN DISTINCT i.number AS number, i.title AS title, coalesce(i.url, '') AS url,
               collect(DISTINCT f.path) AS via_files,
               collect(DISTINCT p.number) AS from_prs
        ORDER BY i.number DESC
        LIMIT 8
        """,
        {"login": exact_login},
    )
    hop_adj = graph.execute(
        """
        MATCH (u:Person {login: $login})-[:AUTHORED]->(p:PullRequest)-[:TOUCHES]->(f:File)-[rel:REFERENCES|CO_CHANGED_WITH]-(nb:File)<-[:MENTIONS_FILE]-(i:Issue {state: 'open'})
        WHERE nb.path <> f.path
          AND NOT (:PullRequest {state: 'open'})-[:CLOSES]->(i)
          AND (type(rel) = 'REFERENCES' OR coalesce(rel.count, 0) >= 2)
        RETURN DISTINCT i.number AS number, i.title AS title, coalesce(i.url, '') AS url,
               collect(DISTINCT nb.path) AS via_files,
               collect(DISTINCT f.path) AS source_files,
               collect(DISTINCT p.number) AS from_prs
        ORDER BY i.number DESC
        LIMIT 8
        """,
        {"login": exact_login},
    )
    adj_rows: list[dict[str, Any]] = []
    seen_adj: set[int] = set()
    for r in direct_adj:
        inum = int(r["number"])
        seen_adj.add(inum)
        adj_rows.append(
            {
                "number": inum,
                "title": str(r["title"]),
                "url": str(r["url"] or ""),
                "match_type": "direct",
                "via_files": sorted({str(p) for p in (r["via_files"] or []) if p}),
                "source_files": sorted({str(p) for p in (r["via_files"] or []) if p}),
                "from_prs": sorted({int(n) for n in (r["from_prs"] or []) if n is not None}),
            }
        )
    for r in hop_adj:
        inum = int(r["number"])
        if inum in seen_adj:
            continue
        seen_adj.add(inum)
        adj_rows.append(
            {
                "number": inum,
                "title": str(r["title"]),
                "url": str(r["url"] or ""),
                "match_type": "1-hop",
                "via_files": sorted({str(p) for p in (r["via_files"] or []) if p}),
                "source_files": sorted({str(p) for p in (r["source_files"] or []) if p}),
                "from_prs": sorted({int(n) for n in (r["from_prs"] or []) if n is not None}),
            }
        )
    adj_rows = adj_rows[:8]

    return ContributorReport(
        repo=repo,
        login=exact_login,
        found=True,
        name=str(prow["name"] or ""),
        github_association=assoc,
        governance_role=gov_role,
        hidden_governance_role=bool(gov_role and assoc.upper() in ("", "NONE", "CONTRIBUTOR")),
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        authored_prs=authored_prs,
        authored_issues=issue_rows,
        authored_issues_total=authored_issues_total,
        reviewed_prs=reviewed_rows,
        adjacent_open_issues=adj_rows,
        subgraph=SubgraphPayload(nodes=list(nodes_map.values()), edges=edges),
    )


def repo_hotspots(graph: ContriberossGraph) -> RepoHotspotsReport:
    """Surface graph-only repo-wide hotspots GitHub search cannot compute."""
    t0 = time.perf_counter()
    repo = _resolve_repo_name(graph)

    conflict_files = graph.execute(
        """
        MATCH (p:PullRequest {state: 'open'})-[:TOUCHES]->(f:File)
        WITH f.path AS path, collect(DISTINCT {number: p.number, title: p.title, url: coalesce(p.url, '')}) AS prs
        WHERE size(prs) >= 2
        RETURN path, size(prs) AS open_pr_count, prs
        ORDER BY open_pr_count DESC, path ASC
        LIMIT 12
        """
    )

    dead_code_files = graph.execute(
        """
        MATCH (f:File)
        WHERE (f.missing_workflow_ref IS NOT NULL AND f.missing_workflow_ref <> '')
           OR (f.category = 'script' AND NOT (:Workflow)-[:CALLS_FILE]->(f) AND NOT (:File)-[:REFERENCES]->(f))
        RETURN f.path AS path,
               coalesce(f.missing_workflow_ref, '') AS missing_workflow_ref,
               coalesce(f.category, '') AS category
        ORDER BY CASE WHEN f.missing_workflow_ref IS NOT NULL AND f.missing_workflow_ref <> '' THEN 0 ELSE 1 END, f.path
        LIMIT 15
        """
    )

    hidden_maintainers = graph.execute(
        """
        MATCH (u:Person)-[g:GOVERNS]->(:Repo)
        WHERE coalesce(u.github_association, '') IN ['', 'NONE', 'CONTRIBUTOR']
        OPTIONAL MATCH (u)-[:REVIEWED]->(p:PullRequest)
        RETURN u.login AS login, coalesce(u.name, '') AS name,
               g.role AS role, coalesce(u.github_association, '') AS github_association,
               count(DISTINCT p) AS prs_reviewed
        ORDER BY prs_reviewed DESC, u.login ASC
        LIMIT 15
        """
    )

    coupled_pairs = graph.execute(
        """
        MATCH (a:File)-[c:CO_CHANGED_WITH]->(b:File)
        RETURN a.path AS file_a, b.path AS file_b, c.count AS count
        ORDER BY c.count DESC, a.path ASC
        LIMIT 12
        """
    )

    return RepoHotspotsReport(
        repo=repo,
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        conflict_files=conflict_files,
        dead_code_files=dead_code_files,
        hidden_maintainers=hidden_maintainers,
        coupled_pairs=coupled_pairs,
    )


def list_catalog(graph: ContriberossGraph) -> dict[str, Any]:
    """Return lightweight autocomplete catalog of ingested PRs, issues, contributors, and files."""
    prs = graph.execute(
        """
        MATCH (p:PullRequest)
        OPTIONAL MATCH (u:Person)-[:AUTHORED]->(p)
        RETURN p.number AS number, p.state AS state, p.title AS title, coalesce(u.login, '') AS author
        ORDER BY CASE WHEN p.state = 'open' THEN 0 ELSE 1 END, p.number DESC
        LIMIT 100
        """
    )
    issues = graph.execute(
        """
        MATCH (i:Issue)
        RETURN i.number AS number, i.state AS state, i.title AS title
        ORDER BY CASE WHEN i.state = 'open' THEN 0 ELSE 1 END, i.number DESC
        LIMIT 100
        """
    )
    contributors = graph.execute(
        """
        MATCH (u:Person)
        OPTIONAL MATCH (u)-[:AUTHORED]->(p:PullRequest)
        OPTIONAL MATCH (u)-[:REVIEWED]->(rp:PullRequest)
        OPTIONAL MATCH (u)-[g:GOVERNS]->(:Repo)
        WITH u, count(DISTINCT p) AS authored_prs, count(DISTINCT rp) AS reviewed_prs, coalesce(g.role, '') AS role
        WHERE authored_prs > 0 OR reviewed_prs > 0
        RETURN u.login AS login, authored_prs, reviewed_prs, role
        ORDER BY authored_prs DESC, reviewed_prs DESC, u.login ASC
        LIMIT 60
        """
    )
    contributors = [c for c in contributors if not _is_bot_login(str(c["login"]))]
    files = [
        str(r["path"])
        for r in graph.execute(
            """
            MATCH (f:File)
            OPTIONAL MATCH (p:PullRequest)-[:TOUCHES]->(f)
            WITH f.path AS path, count(DISTINCT p) AS touches
            ORDER BY touches DESC, path ASC
            RETURN path LIMIT 250
            """
        )
    ]
    return {
        "prs": prs,
        "issues": issues,
        "contributors": contributors,
        "files": files,
    }


def conflict_focus(graph: ContriberossGraph, pr_number: int) -> dict[str, Any]:
    """Return a clean, zero-noise conflict subgraph and actionable playbook for one PR."""
    t0 = time.perf_counter()
    repo = _resolve_repo_name(graph)
    rows = graph.execute(
        """
        MATCH (p:PullRequest {number: $num})
        OPTIONAL MATCH (u:Person)-[:AUTHORED]->(p)
        RETURN p.key AS key, p.number AS number, p.title AS title, p.state AS state,
               coalesce(p.draft, false) AS draft, coalesce(p.url, '') AS url,
               coalesce(p.created_at, '') AS created_at,
               coalesce(p.merged_at, '') AS merged_at,
               coalesce(u.login, '') AS author
        LIMIT 1
        """,
        {"num": int(pr_number)},
    )
    if not rows:
        return {
            "found": False,
            "repo": repo,
            "pr": None,
            "pr_lifecycle": "missing",
            "conflicts": [],
            "recent_merges": [],
            "subgraph": {"nodes": [], "edges": []},
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    pr = rows[0]
    pr_key = str(pr["key"])
    pr_url = str(pr["url"] or "")
    author = str(pr["author"] or "")
    pr_state_norm = str(pr.get("state") or "open").lower()
    pr_merged_utc = normalize_iso_utc(str(pr.get("merged_at") or ""))
    if pr_state_norm == "merged" or pr_merged_utc:
        pr_lifecycle = "merged"
    elif pr_state_norm == "closed":
        pr_lifecycle = "closed"
    else:
        pr_lifecycle = "open"

    conf_rows = (
        []
        if pr_lifecycle == "closed"
        else graph.execute(
            """
            MATCH (p:PullRequest {key: $pk})-[my_t:TOUCHES]->(f:File)<-[oth_t:TOUCHES]-(other:PullRequest {state: 'open'})
            WHERE other.key <> $pk
            OPTIONAL MATCH (oth_u:Person)-[:AUTHORED]->(other)
            OPTIONAL MATCH (:Person)-[rev:REVIEWED]->(other)
            RETURN other.number AS number, other.key AS key, other.title AS title,
                   coalesce(other.draft, false) AS draft,
                   coalesce(other.updated_at, '') AS updated_at,
                   coalesce(other.url, '') AS url,
                   coalesce(oth_u.login, '') AS author,
                   collect(DISTINCT rev.state) AS rev_states,
                   collect(DISTINCT {
                       path: f.path,
                       your_adds: coalesce(my_t.additions, 0),
                       your_dels: coalesce(my_t.deletions, 0),
                       other_adds: coalesce(oth_t.additions, 0),
                       other_dels: coalesce(oth_t.deletions, 0),
                       your_hunks: coalesce(my_t.hunks, []),
                       other_hunks: coalesce(oth_t.hunks, [])
                   }) AS overlap_details
            ORDER BY CASE WHEN coalesce(other.draft, false) THEN 1 ELSE 0 END, other.number DESC
            """,
            {"pk": pr_key},
        )
    )

    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []

    my_id = f"PR:{pr_key}"
    nodes[my_id] = {
        "id": my_id,
        "label": "PullRequest",
        "title": f"PR #{pr['number']}: {pr['title']}",
        "state": pr["state"],
        "author": author,
        "url": pr_url,
        "files_url": f"{pr_url}/files" if pr_url else "",
        "focus": True,
        "column": 1,
    }
    if author:
        me_id = f"Person:{author}"
        nodes[me_id] = {
            "id": me_id,
            "label": "Person",
            "title": f"@{author}",
            "url": f"https://github.com/{author}",
            "column": 0,
        }
        edges.append({"source": me_id, "target": my_id, "type": "AUTHORED"})

    conflicts: list[dict[str, Any]] = []
    for cr in conf_rows:
        raw_details = sorted(cr["overlap_details"] or [], key=lambda d: str(d.get("path", "")))
        details, hunk_status = _enrich_overlap_hunks(raw_details)
        overlap_paths = [str(d["path"]) for d in details]
        other_churn = sum(int(d.get("other_adds", 0)) + int(d.get("other_dels", 0)) for d in details)
        has_approval = "APPROVED" in (cr["rev_states"] or [])
        risk, rec, diff_cmd, comment = _classify_conflict_action(
            repo=repo,
            other_num=int(cr["number"]),
            other_title=str(cr["title"]),
            other_state="open",
            other_draft=bool(cr["draft"]),
            other_author=str(cr["author"] or ""),
            overlap_files=overlap_paths,
            other_churn=other_churn,
            has_approval=has_approval,
            my_pr_num=int(pr["number"]),
            hunk_status=hunk_status,
        )
        if pr_lifecycle == "merged":
            other_ref = f"#{int(cr['number'])}"
            other_at = f" (@{cr['author']})" if cr.get("author") else ""
            if hunk_status == "OVERLAPPING":
                rec = (
                    f"REBASE NEEDED: Open PR {other_ref}{other_at} edits overlapping lines already merged "
                    f"in #{int(pr['number'])}. Rebase {other_ref} onto main."
                )
            elif hunk_status == "NEARBY" or len(overlap_paths) >= 2:
                rec = (
                    f"REBASE CHECK: Open PR {other_ref}{other_at} touches nearby/shared files merged "
                    f"in #{int(pr['number'])}."
                )
            else:
                rec = (
                    f"LOW IMPACT: Open PR {other_ref}{other_at} touches disjoint lines in file(s) merged "
                    f"in #{int(pr['number'])}."
                )
        oth_url = str(cr["url"] or "")
        oth_id = f"PR:{cr['key']}"
        nodes[oth_id] = {
            "id": oth_id,
            "label": "PullRequest",
            "title": f"PR #{cr['number']}: {cr['title']}",
            "state": "draft" if cr["draft"] else "open",
            "draft": bool(cr["draft"]),
            "risk": risk,
            "author": str(cr["author"] or ""),
            "url": oth_url,
            "files_url": f"{oth_url}/files" if oth_url else "",
            "collision": True,
            "column": 3,
        }
        for d in details:
            fp = str(d["path"])
            fid = f"File:{fp}"
            if fid not in nodes:
                nodes[fid] = {
                    "id": fid,
                    "label": "File",
                    "title": fp,
                    "column": 2,
                }
                edges.append(
                    {
                        "source": my_id,
                        "target": fid,
                        "type": f"+{d['your_adds']}/-{d['your_dels']}",
                    }
                )
            edges.append(
                {
                    "source": oth_id,
                    "target": fid,
                    "type": f"+{d['other_adds']}/-{d['other_dels']}",
                }
            )
        if cr["author"]:
            au_id = f"Person:{cr['author']}"
            if au_id not in nodes:
                nodes[au_id] = {
                    "id": au_id,
                    "label": "Person",
                    "title": f"@{cr['author']}",
                    "url": f"https://github.com/{cr['author']}",
                    "column": 4,
                }
            edges.append({"source": au_id, "target": oth_id, "type": "AUTHORED"})

        conflicts.append(
            {
                "number": int(cr["number"]),
                "key": str(cr["key"]),
                "title": str(cr["title"]),
                "draft": bool(cr["draft"]),
                "updated_at": str(cr["updated_at"] or ""),
                "author": str(cr["author"] or ""),
                "url": oth_url,
                "files_url": f"{oth_url}/files" if oth_url else "",
                "overlap": overlap_paths,
                "overlap_details": details,
                "hunk_status": hunk_status,
                "risk": risk,
                "recommendation": rec,
                "diff_command": diff_cmd,
                "rebase_command": "git fetch upstream && git rebase upstream/main",
                "pr_comment_template": comment,
            }
        )

    # Post-open merge-lag check: PRs merged onto main AFTER this open PR was created touching same files
    recent_merges: list[dict[str, Any]] = []
    pr_created_utc = normalize_iso_utc(str(pr.get("created_at") or ""))
    if str(pr.get("state") or "").lower() == "open" and pr_created_utc:
        merged_rows = graph.execute(
            """
            MATCH (p:PullRequest {key: $pk})-[my_t:TOUCHES]->(f:File)<-[oth_t:TOUCHES]-(other:PullRequest {state: 'merged'})
            WHERE other.key <> $pk AND coalesce(other.merged_at, '') <> ''
            OPTIONAL MATCH (oth_u:Person)-[:AUTHORED]->(other)
            RETURN other.number AS number, other.key AS key, other.title AS title,
                   coalesce(other.merged_at, '') AS merged_at,
                   coalesce(other.url, '') AS url,
                   coalesce(oth_u.login, '') AS author,
                   collect(DISTINCT {
                       path: f.path,
                       your_adds: coalesce(my_t.additions, 0),
                       your_dels: coalesce(my_t.deletions, 0),
                       other_adds: coalesce(oth_t.additions, 0),
                       other_dels: coalesce(oth_t.deletions, 0),
                       your_hunks: coalesce(my_t.hunks, []),
                       other_hunks: coalesce(oth_t.hunks, [])
                   }) AS overlap_details
            ORDER BY merged_at DESC
            """,
            {"pk": pr_key},
        )
        for mr in merged_rows:
            merged_utc = normalize_iso_utc(str(mr.get("merged_at") or ""))
            if not merged_utc or merged_utc < pr_created_utc:
                continue
            raw_md = sorted(mr["overlap_details"] or [], key=lambda d: str(d.get("path", "")))
            md_details, m_hunk = _enrich_overlap_hunks(raw_md)
            if m_hunk == "OVERLAPPING":
                m_risk = "HIGH"
                m_rec = f"REBASE NEEDED: PR #{int(mr['number'])} merged {merged_utc[:10]} on overlapping lines."
            elif m_hunk == "NEARBY" or len(md_details) >= 2:
                m_risk = "MEDIUM"
                m_rec = f"REBASE CHECK: PR #{int(mr['number'])} merged {merged_utc[:10]} on nearby/shared files."
            else:
                m_risk = "LOW"
                m_rec = f"REBASE CHECK: PR #{int(mr['number'])} merged {merged_utc[:10]} on disjoint lines."
            recent_merges.append(
                {
                    "number": int(mr["number"]),
                    "key": str(mr["key"]),
                    "title": str(mr["title"]),
                    "merged_at": merged_utc,
                    "author": str(mr["author"] or ""),
                    "url": str(mr["url"] or ""),
                    "overlap": [str(d["path"]) for d in md_details],
                    "overlap_details": md_details,
                    "hunk_status": m_hunk,
                    "risk": m_risk,
                    "recommendation": m_rec,
                }
            )

    return {
        "found": True,
        "repo": repo,
        "pr_lifecycle": pr_lifecycle,
        "pr": {
            "number": int(pr["number"]),
            "title": str(pr["title"]),
            "state": pr_lifecycle,
            "draft": bool(pr["draft"]),
            "created_at": pr_created_utc,
            "merged_at": pr_merged_utc,
            "author": author,
            "url": pr_url,
            "files_url": f"{pr_url}/files" if pr_url else "",
        },
        "conflicts": conflicts,
        "recent_merges": recent_merges,
        "subgraph": {"nodes": list(nodes.values()), "edges": edges},
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
