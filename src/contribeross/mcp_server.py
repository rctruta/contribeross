"""Read-only FastMCP server backed in-process by Relate by Neo4j (.rl)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from contribeross.graph import ContriberossGraph
from contribeross.handoff import (
    build_contributor_handoff,
    build_pr_handoff,
    build_preflight_handoff,
    build_security_handoff,
)
from contribeross.preflight import (
    check_blast_radius,
    check_collisions,
    contributor_profile,
    find_reviewers,
    repo_hotspots,
    run_preflight,
    trace_lineage,
    triage_open_issues,
)
from contribeross.security_overlay import triage_security_findings


def _resolve_db_path(db_path: str | None) -> Path:
    candidate = db_path or os.environ.get("CONTRIBEROSS_DB", "")
    if not candidate:
        raise ValueError("No Relate .rl database path provided (pass db_path or set CONTRIBEROSS_DB).")
    resolved = Path(candidate).expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Relate database not found: {resolved}")
    return resolved


def create_mcp_server(default_db: str | None = None) -> FastMCP:
    """Construct the read-only contribeross FastMCP server."""
    mcp = FastMCP("contribeross")

    @mcp.tool()
    def graph_stats(db_path: str | None = None) -> dict[str, Any]:
        """Return node and edge counts stored in a Relate (.rl) repository graph."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            return {"db": str(path), **g.stats()}

    @mcp.tool()
    def preflight_work(
        db_path: str | None = None,
        issue_number: int | None = None,
        files: list[str] | None = None,
        query: str = "",
        exclude_pr: int | None = None,
    ) -> dict[str, Any]:
        """Run full 4-engine OSS contribution preflight (collisions, reviewers, blast radius, lineage)."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            report = run_preflight(
                g,
                issue_number=issue_number,
                target_files=files or [],
                query_text=query,
                exclude_pr=exclude_pr,
            )
            return report.model_dump(exclude={"subgraph"})

    @mcp.tool()
    def collision_radar(
        db_path: str | None = None,
        files: list[str] | None = None,
        query: str = "",
        exclude_pr: int | None = None,
    ) -> list[dict[str, Any]]:
        """Find open/recent colliding PRs and hybrid fulltext+vector overlapping issues/PRs."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            hits = check_collisions(
                g, target_files=files or [], query_text=query, exclude_pr=exclude_pr
            )
            return [h.model_dump() for h in hits]

    @mcp.tool()
    def reviewer_map(
        db_path: str | None = None,
        files: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Find real subsystem reviewers & owners, cross-checked against GOVERNANCE.md & CODEOWNERS."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            revs = find_reviewers(g, target_files=files or [])
            return [r.model_dump() for r in revs]

    @mcp.tool()
    def blast_radius(
        db_path: str | None = None,
        files: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Inspect workflow callers, code references, git co-changes, and dead-code signals for files."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            items = check_blast_radius(g, target_files=files or [])
            return [item.model_dump() for item in items]

    @mcp.tool()
    def lineage_paths(
        db_path: str | None = None,
        issue_number: int | None = None,
        files: list[str] | None = None,
    ) -> dict[str, Any]:
        """Trace Relate SHORTEST 1 paths and 2-hop context connecting an issue/files to PRs and reviewers."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            collisions = check_collisions(g, target_files=files or [])
            reviewers = find_reviewers(g, target_files=files or [])
            paths, subgraph = trace_lineage(
                g,
                issue_number=issue_number,
                target_files=files or [],
                collisions=collisions,
                reviewers=reviewers,
            )
            return {
                "paths": [p.model_dump() for p in paths],
                "node_count": len(subgraph.nodes),
                "edge_count": len(subgraph.edges),
            }

    @mcp.tool()
    def triage_issues(
        db_path: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        """Rank open issues by Safe-to-Pick score using multi-hop Relate Cypher collision & dead-code checks."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            return triage_open_issues(g, limit=limit).model_dump()

    @mcp.tool()
    def get_contributor_profile(
        login: str,
        db_path: str | None = None,
    ) -> dict[str, Any]:
        """Inspect a contributor's PRs, live conflict radar on open PRs, reviewers, and adjacent open issues."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            return contributor_profile(g, login).model_dump(exclude={"subgraph"})

    @mcp.tool()
    def get_repo_hotspots(
        db_path: str | None = None,
    ) -> dict[str, Any]:
        """Surface repo-wide merge-conflict files, dead code, hidden governance maintainers, and co-changed pairs."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            return repo_hotspots(g).model_dump()

    @mcp.tool()
    def security_triage(
        rule_id: str = "",
        severity: str = "",
        db_path: str | None = None,
    ) -> dict[str, Any]:
        """Graph-triage overlaid ai-sec-gate/SARIF findings against open PRs, dead code & workflows."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            return triage_security_findings(g, rule_id=rule_id, severity=severity).model_dump(
                exclude={"subgraph"}
            )

    @mcp.tool()
    def generate_agent_brief(
        mode: str = "preflight",
        pr_number: int | None = None,
        contributor: str = "",
        issue_number: int | None = None,
        files: list[str] | None = None,
        query: str = "",
        rule_id: str = "",
        db_path: str | None = None,
    ) -> str:
        """Generate a compact Markdown Agent Context Brief (mode: pr | contributor | preflight | security)."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            m = mode.strip().lower()
            if m == "pr" and pr_number is not None:
                return build_pr_handoff(g, pr_number)
            if m == "contributor" and contributor:
                return build_contributor_handoff(g, contributor, open_only=True)
            if m == "security":
                return build_security_handoff(g, rule_id=rule_id)
            return build_preflight_handoff(
                g, issue_number=issue_number, target_files=files or [], query_text=query
            )

    @mcp.tool()
    def run_cypher(
        cypher: str,
        params: dict[str, Any] | None = None,
        db_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Execute a verified read-only Cypher query directly against the embedded Relate (.rl) graph."""
        path = _resolve_db_path(db_path or default_db)
        with ContriberossGraph(path, read_only=True) as g:
            return g.execute_read_only(cypher, params or {})

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the contribeross FastMCP server over Relate (.rl).")
    parser.add_argument("--db", default=None, help="Default path to a Relate .rl graph file.")
    args = parser.parse_args(argv)
    server = create_mcp_server(default_db=args.db)
    server.run()


if __name__ == "__main__":
    main()
