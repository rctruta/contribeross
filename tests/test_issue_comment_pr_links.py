"""Tests for comment-level and body-level (:Issue)-[:MENTIONS]->(:PullRequest) edges."""

from __future__ import annotations

from pathlib import Path

from contribeross.github_ingest import extract_issue_refs
from contribeross.graph import ContriberossGraph
from contribeross.preflight import (
    find_partially_addressed_by,
    run_preflight,
    triage_open_issues,
)


def test_extract_issue_refs_parses_hash_and_same_repo_urls_only() -> None:
    text = (
        "Related to #28898 and https://github.com/apache/datafusion/pull/28954, "
        "see also https://github.com/apache/datafusion/issues/5492. "
        "Ignore cross-repo https://github.com/other/repo/pull/999 "
        "and spoofed https://github.com.evil.example/apache/datafusion/pull/777."
    )
    closed, mentioned = extract_issue_refs(text, repo="apache/datafusion")
    assert closed == set()
    assert mentioned == {28898, 28954, 5492}


def test_issue_mentions_pr_surfaces_open_pr_collision_subgraph_and_triage(tmp_path: Path) -> None:
    db_path = tmp_path / "issue_pr_mentions.rl"
    repo = "apache/datafusion"
    with ContriberossGraph(db_path) as g:
        g.ensure_schema()
        g.upsert_repo(repo)
        g.upsert_file("datafusion/sql/src/cte.rs", language="rust", category="source")
        g.upsert_file("datafusion/optimizer/src/plan.rs", language="rust", category="source")

        g.upsert_issue(
            repo=repo,
            number=28936,
            title="Materialized CTE scalar subquery panic",
            state="open",
            body="Reproducer in datafusion/sql/src/cte.rs.\n\nComment: see #28898 for related fix.",
            url="https://github.com/apache/datafusion/issues/28936",
        )
        g.link_issue_mentions_file(f"{repo}#28936", "datafusion/sql/src/cte.rs")

        # Open PR #28898 touches a DIFFERENT file (plan.rs) and never mentions #28936 in its own body!
        g.upsert_pr(
            repo=repo,
            number=28898,
            title="fix: handle free variables in non-LATERAL joins",
            state="open",
            url="https://github.com/apache/datafusion/pull/28898",
            author="alamb",
        )
        g.link_pr_touches(f"{repo}#28898", "datafusion/optimizer/src/plan.rs", additions=42, deletions=5)
        g.link_issue_mentions_pr(f"{repo}#28936", f"{repo}#28898")

        # Merged PR #28523 also mentioned in an issue comment
        g.upsert_pr(
            repo=repo,
            number=28523,
            title="feat: initial CTE materialization",
            state="merged",
            url="https://github.com/apache/datafusion/pull/28523",
            merged_at="2026-12-10T00:00:00Z",
            author="jayzhan211",
        )
        g.link_issue_mentions_pr(f"{repo}#28936", f"{repo}#28523")

        # 1. Preflight surfaces open PR #28898 at 1 hop with directional evidence
        report = run_preflight(g, issue_number=28936)
        direct_hits = [h for h in report.collisions if h.kind == "open_pr_issue_link" and h.number == 28898]
        assert len(direct_hits) == 1
        assert "body/comments directly reference open PR #28898" in direct_hits[0].evidence[0]

        # 2. Subgraph includes the (:Issue)-[:MENTIONS]->(:PullRequest) edge (zero orphans)
        edges = report.subgraph.edges or []
        assert any(
            e.get("source") == f"Issue:{repo}#28936"
            and e.get("target") == f"PR:{repo}#28898"
            and e.get("type") == "MENTIONS"
            for e in edges
        )

        # 3. Partially-addressed detector surfaces merged PR #28523 mentioned in comments
        partial = find_partially_addressed_by(g, issue_number=28936)
        assert [p["number"] for p in partial] == [28523]

        # 4. Triage marks #28936 as having blocking open PR #28898 and merged PR #28523
        triage = triage_open_issues(g, limit=10)
        cand = next(c for c in triage.candidates if c.number == 28936)
        assert 28898 in cand.open_prs_blocking
        assert any("#28523" in r for r in cand.reasons)
