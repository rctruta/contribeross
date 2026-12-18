"""Regression tests for compositional claim-intent detection and truncated delta-refresh freshness."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from contribeross import github_ingest
from contribeross.claim_detector import detect_claim_in_text, extract_claim_signals
from contribeross.graph import ContriberossGraph
from contribeross.preflight import run_preflight


@pytest.mark.parametrize(
    "comment",
    [
        "take",
        "/take",
        "/assign",
        "dibs",
        "Please assign this to me",
        "@rustbot claim",
        "I plan to contribute a fix independently.",
        "I'd like to do that as a follow-up.",
        "Mind if I pick this up?",
        "Happy to tackle this one!",
        "I have a local patch ready, opening a PR shortly.",
        "Started drafting an implementation for this issue.",
        "Working on fixing this bug now.",
        "Let me grab this issue.",
        "I'll take this.",
    ],
)
def test_claim_detector_captures_natural_claim_intent(comment: str) -> None:
    match = detect_claim_in_text(comment)
    assert match is not None, f"Expected claim intent match for: {comment!r}"
    assert match.excerpt


@pytest.mark.parametrize(
    "comment",
    [
        "Feel free to take this if anyone wants it!",
        "Is anyone working on this?",
        "I'm no longer working on this, freeing this up.",
        "I haven't started working on this yet.",
        "I'll take a look at this later.",
        "Happy to review if someone opens a PR.",
        "> I'll take this\nJust wanted to ask about the schema.",
        "```python\n# I'll take this\n```\nUnrelated benchmark output.",
        "This fix breaks test_foo on main.",
        "Anyone can pick this up, it's a good first issue.",
    ],
)
def test_claim_detector_rejects_negations_invitations_quotes_and_noise(comment: str) -> None:
    match = detect_claim_in_text(comment)
    assert match is None, f"False-positive claim match {match!r} for: {comment!r}"


def test_extract_claim_signals_ignores_bots_and_deduplicates_authors() -> None:
    comments = [
        {"user": {"login": "github-actions[bot]"}, "body": "take"},
        {"user": {"login": "alice"}, "body": "take"},
        {"user": {"login": "Alice"}, "body": "I plan to contribute a fix independently"},
        {"user": {"login": "bob"}, "body": "I'd like to do that as a follow-up"},
    ]
    sigs = extract_claim_signals(comments)
    assert len(sigs) == 2
    assert sigs[0].startswith("@alice commented:")
    assert sigs[1].startswith("@bob commented:")


def test_truncated_delta_refresh_reconciles_merged_pr_via_graphql_and_ingests_new_open_prs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """High-velocity repos (open_prs_truncated=True) must still transition merged PRs and ingest new open PRs."""
    db_path = tmp_path / "df.rl"
    with ContriberossGraph(db_path) as g:
        g.ensure_schema()
        g.upsert_repo("apache/datafusion", default_branch="main", ingested_at="2026-12-17T00:00:00Z")
        g.upsert_file("benchmarks/bench.sh", language="shell", category="script")
        g.upsert_pr(
            "apache/datafusion",
            28260,
            "Fix bench.sh flag",
            "open",
            author="old_dev",
            updated_at="2026-12-16T10:00:00Z",
            files=["benchmarks/bench.sh"],
        )
        g.link_pr_touches("apache/datafusion#28260", "benchmarks/bench.sh", additions=5, deletions=2, hunks=["10-15"])

    gql_calls: list[dict[str, Any]] = []
    rest_pr_detail_calls: list[int] = []

    class _FakeClient:
        def __init__(self, token: str = "", timeout: float = 20.0) -> None:
            self.has_token = True

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any] | None:
            gql_calls.append({"query": query, "variables": variables})
            return {
                "repository": {
                    "p0": {
                        "number": 28260,
                        "state": "MERGED",
                        "mergedAt": "2026-12-17T12:00:00Z",
                        "updatedAt": "2026-12-17T12:00:00Z",
                        "isDraft": False,
                    }
                }
            }

        def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
            if path == "/repos/apache/datafusion":
                return {"default_branch": "main", "description": "DF", "html_url": "https://github.com/apache/datafusion"}
            if path == "/repos/apache/datafusion/pulls":
                state = (params or {}).get("state")
                if state == "open":
                    # Returns max_prs=2 -> triggers open_prs_truncated=True!
                    return [
                        {
                            "number": 28350,
                            "title": "Fix instrumented.rs",
                            "state": "open",
                            "updated_at": "2026-12-18T01:00:00Z",
                            "html_url": "https://github.com/apache/datafusion/pull/28350",
                            "user": {"login": "dev1"},
                            "labels": [],
                        },
                        {
                            "number": 28425,
                            "title": "Follow-up on instrumented.rs",
                            "state": "open",
                            "updated_at": "2026-12-18T02:00:00Z",
                            "html_url": "https://github.com/apache/datafusion/pull/28425",
                            "user": {"login": "dev2"},
                            "labels": [],
                        },
                    ]
                # Closed list returns older than prev_ingested_at -> forces reconciliation path for #28260
                return []
            if path == "/repos/apache/datafusion/pulls/28260":
                rest_pr_detail_calls.append(28260)
                return None
            if path.endswith("/files"):
                return [{"filename": "datafusion/instrumented.rs", "additions": 3, "deletions": 1, "status": "modified", "patch": "@@ -10,1 +10,3 @@\n+x"}]
            if path.endswith("/reviews"):
                return []
            return []

        def get_text_file(self, repo: str, file_path: str) -> str:
            return ""

    monkeypatch.setattr(github_ingest, "GitHubClient", _FakeClient)
    monkeypatch.setattr(github_ingest, "resolve_github_token", lambda explicit=None: "tok")

    with ContriberossGraph(db_path) as g:
        summary = github_ingest.ingest_repository(
            "apache/datafusion", g, max_prs=2, max_issues=0, incremental=True
        )
        assert summary["reconciled_prs"] == 1
        assert len(gql_calls) == 1
        assert rest_pr_detail_calls == []

    with ContriberossGraph(db_path, read_only=True) as g:
        # 1. #28260 is now merged -> NO false STOP — ACTIVE COLLISION on bench.sh!
        rep_bench = run_preflight(g, target_files=["benchmarks/bench.sh"])
        assert rep_bench.verdict != "STOP — ACTIVE COLLISION"
        assert all(c.kind != "open_pr_file_overlap" for c in rep_bench.collisions)
        row_28260 = g.execute("MATCH (p:PullRequest {number: 28260}) RETURN p.state AS s, p.merged_at AS m")[0]
        assert row_28260["s"] == "merged"
        assert row_28260["m"] == "2026-12-17T12:00:00Z"

        # 2. #28350 and #28425 are present as open -> catches collision on instrumented.rs!
        rep_inst = run_preflight(g, target_files=["datafusion/instrumented.rs"])
        assert rep_inst.verdict == "STOP — ACTIVE COLLISION"
        hit_nums = {c.number for c in rep_inst.collisions}
        assert {28350, 28425}.issubset(hit_nums)


def test_truncated_delta_refresh_rest_fallback_and_pagination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without GraphQL token, truncated delta refresh still reconciles via closed/REST and paginates >100 open PRs."""
    db_path = tmp_path / "df_rest.rl"
    with ContriberossGraph(db_path) as g:
        g.ensure_schema()
        g.upsert_repo("org/big", default_branch="main", ingested_at="2026-12-17T00:00:00Z")
        g.upsert_pr("org/big", 50, "Merged PR", "open", author="a", updated_at="2026-12-16T00:00:00Z")

    pages_seen: list[int] = []

    class _NoTokenClient:
        def __init__(self, token: str = "", timeout: float = 20.0) -> None:
            self.has_token = False

        def __enter__(self) -> _NoTokenClient:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
            if path == "/repos/org/big":
                return {"default_branch": "main", "description": "Big", "html_url": "https://github.com/org/big"}
            if path == "/repos/org/big/pulls":
                state = (params or {}).get("state")
                if state == "open":
                    pg = int((params or {}).get("page", 1))
                    pages_seen.append(pg)
                    if pg == 1:
                        return [
                            {"number": 1000 + i, "title": f"PR {i}", "state": "open", "updated_at": "2026-12-18T00:00:00Z", "user": {"login": "u"}, "labels": []}
                            for i in range(100)
                        ]
                    return [
                        {"number": 2000 + i, "title": f"PR2 {i}", "state": "open", "updated_at": "2026-12-18T00:00:00Z", "user": {"login": "u"}, "labels": []}
                        for i in range(5)
                    ]
                return []
            if path == "/repos/org/big/pulls/50":
                return {
                    "number": 50,
                    "title": "Merged PR",
                    "state": "closed",
                    "merged_at": "2026-12-17T05:00:00Z",
                    "updated_at": "2026-12-17T05:00:00Z",
                    "user": {"login": "a"},
                    "labels": [],
                }
            return []

        def get_text_file(self, repo: str, file_path: str) -> str:
            return ""

    monkeypatch.setattr(github_ingest, "GitHubClient", _NoTokenClient)
    monkeypatch.setattr(github_ingest, "resolve_github_token", lambda explicit=None: "")

    with ContriberossGraph(db_path) as g:
        summary = github_ingest.ingest_repository("org/big", g, max_prs=105, max_issues=0, incremental=True)
        assert pages_seen == [1, 2]
        assert summary["reconciled_prs"] == 1
        st_50 = g.execute("MATCH (p:PullRequest {number: 50}) RETURN p.state AS s")[0]["s"]
        assert st_50 == "merged"
