"""Regression tests for v0.3.8 Parent-Epic Health Check (#28516 -> #28542 pattern)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from contribeross.claim_detector import (
    detect_epic_health_warning,
    extract_epic_health_signals,
    extract_parent_epic_refs,
)
from contribeross.cli import _render_preflight_markdown
from contribeross.github_ingest import ingest_repository
from contribeross.graph import ContriberossGraph
from contribeross.handoff import build_preflight_handoff
from contribeross.preflight import run_preflight


def test_extract_parent_epic_refs_all_syntaxes_and_guards() -> None:
    body = (
        "- Part of https://github.com/apache/datafusion/issues/28542\n"
        "Tracking issue: #1234\n"
        "Parent: [#999](https://github.com/apache/datafusion/issues/999)\n"
        "Sub-issue of #777\n"
        "Part of https://github.com/other-org/other-repo/issues/555\n"
        "Part of https://evil.example/github.com/apache/datafusion/issues/666\n"
        "Part of http://github.com/apache/datafusion/issues/444\n"
        "```markdown\n"
        "Part of #8888\n"
        "```\n"
    )
    refs = extract_parent_epic_refs(
        body,
        "apache/datafusion",
        parent_issue_url="https://api.github.com/repos/apache/datafusion/issues/28542",
        self_number=777,
    )
    assert refs == [28542, 1234, 999]


def test_detect_epic_health_warning_staffing_investment_and_guards() -> None:
    body_hit = detect_epic_health_warning(
        "We have quite a few issues filed for the unparser.\n\n"
        "Looking for a reviewer / maintainer who is  willing to help review / maintain this code"
    )
    assert body_hit is not None
    assert body_hit.kind == "unmaintained_staffing"

    comment_hit = detect_epic_health_warning(
        "I don't think we should invest a lot of time in this code unless we have a maintiner willing to help them along"
    )
    assert comment_hit is not None
    assert comment_hit.kind == "low_priority_hold"

    # Healthy / guarded / question phrasing must NOT false-trigger
    assert detect_epic_health_warning("This subsystem is actively maintained and high priority.") is None
    assert detect_epic_health_warning("We have a maintainer assigned for this crate.") is None
    assert detect_epic_health_warning("Is anyone looking for a reviewer on this PR?") is None


def test_extract_epic_health_signals_authoritative_vs_driveby() -> None:
    comments = [
        {
            "user": {"login": "driveby-user"},
            "author_association": "CONTRIBUTOR",
            "body": "This seems low priority and unmaintained.",
        },
        {
            "user": {"login": "alamb"},
            "author_association": "CONTRIBUTOR",
            "body": "I don't think we should invest a lot of time in this code unless we have a maintiner willing to help them along",
        },
    ]
    # Without governance_logins, CONTRIBUTOR comments are ignored
    assert extract_epic_health_signals(comments, governance_logins=set()) == []

    # With governance_logins + EPIC body, both epic body and hidden Apache maintainer comment surface
    sigs = extract_epic_health_signals(
        comments,
        issue_body="Looking for a reviewer / maintainer who is willing to help maintain this code\n- [ ] #28516",
        issue_title="[EPIC] SQL Unparser Bugs and Improvements.",
        issue_labels=["unparser", "EPIC"],
        issue_author="alamb",
        issue_author_association="CONTRIBUTOR",
        governance_logins={"alamb"},
    )
    assert len(sigs) == 2
    assert any("epic body" in s and "Looking for a reviewer" in s for s in sigs)
    assert any("@alamb (maintainer)" in s and "invest a lot of time" in s for s in sigs)


def test_ingest_and_preflight_parent_epic_health_28516_pattern(tmp_path: Path, monkeypatch: Any) -> None:
    """Ingesting child issue #28516 auto-fetches parent epic #28542 and surfaces staffing/investment warnings."""

    class _FakeClient:
        has_token = False

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get_text_file(self, repo: str, path: str) -> str:
            if path == "docs/source/contributor-guide/governance.md":
                return "## PMC\n| Andrew Lamb | [@alamb](https://github.com/alamb) | PMC Chair |\n"
            return ""

        def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
            if path == "/repos/apache/datafusion":
                return {"default_branch": "main", "description": "DataFusion", "html_url": "https://github.com/apache/datafusion"}
            if path == "/repos/apache/datafusion/issues/28516":
                return {
                    "number": 28516,
                    "title": "SQL unparser emits out-of-scope aliases for correlated EXISTS",
                    "state": "open",
                    "body": "- Part of https://github.com/apache/datafusion/issues/28542\n\nBug in `datafusion/sql/src/unparser/plan.rs`.",
                    "html_url": "https://github.com/apache/datafusion/issues/28516",
                    "created_at": "2026-12-20T10:00:00Z",
                    "updated_at": "2026-12-20T10:00:00Z",
                    "user": {"login": "reporter1"},
                    "author_association": "NONE",
                    "assignees": [],
                    "labels": [{"name": "bug"}],
                    "comments": 0,
                    "parent_issue_url": None,
                }
            if path == "/repos/apache/datafusion/issues/28542":
                return {
                    "number": 28542,
                    "title": "[EPIC] SQL Unparser Bugs and Improvements.",
                    "state": "open",
                    "body": "Looking for a reviewer / maintainer who is  willing to help review / maintain this code\n\n- [ ] #28516",
                    "html_url": "https://github.com/apache/datafusion/issues/28542",
                    "created_at": "2026-12-18T10:00:00Z",
                    "updated_at": "2026-12-20T12:00:00Z",
                    "user": {"login": "alamb"},
                    "author_association": "CONTRIBUTOR",
                    "assignees": [],
                    "labels": [{"name": "unparser"}, {"name": "EPIC"}],
                    "comments": 1,
                }
            if path == "/repos/apache/datafusion/issues/28542/comments":
                return [
                    {
                        "user": {"login": "alamb"},
                        "author_association": "CONTRIBUTOR",
                        "body": "I don't think we should invest a lot of time in this code unless we have a maintiner willing to help them along",
                    }
                ]
            if path.endswith("/timeline") or path.endswith("/comments") or path.endswith("/workflows"):
                return []
            return []

    monkeypatch.setattr("contribeross.github_ingest.GitHubClient", _FakeClient)

    db_path = tmp_path / "df.rl"
    with ContriberossGraph(db_path) as g:
        ingest_repository(
            "apache/datafusion",
            g,
            max_prs=0,
            max_issues=0,
            extra_issues=[28516],
        )
        rep = run_preflight(g, issue_number=28516)
        assert rep.verdict == "CAUTION — PARENT EPIC HEALTH WARNING"
        assert len(rep.parent_epics) == 1
        epic = rep.parent_epics[0]
        assert epic.number == 28542
        assert len(epic.warnings) == 2
        assert any("Looking for a reviewer" in w for w in epic.warnings)
        assert any("@alamb" in w and "invest a lot of time" in w for w in epic.warnings)
        assert any(e.get("type") == "PART_OF" for e in rep.subgraph.edges)

        md = _render_preflight_markdown(rep)
        assert "#### Parent Epic Health" in md
        assert "#28542" in md

        handoff = build_preflight_handoff(g, issue_number=28516)
        assert "## Parent Epic Health" in handoff
        assert "#28542" in handoff


def test_healthy_vs_closed_parent_epic_verdicts(tmp_path: Path) -> None:
    db_path = tmp_path / "epics.rl"
    with ContriberossGraph(db_path) as g:
        g.ensure_schema()
        g.upsert_repo("org/demo")
        g.upsert_issue("org/demo", 10, "[EPIC] Healthy roadmap", "open", labels=["EPIC"], epic_health_signals=[])
        g.upsert_issue("org/demo", 11, "Sub-task under healthy epic", "open")
        g.link_issue_part_of("org/demo#11", "org/demo#10")

        g.upsert_issue("org/demo", 20, "[EPIC] Old finished epic", "closed", labels=["EPIC"], epic_health_signals=[])
        g.upsert_issue("org/demo", 21, "Lingering sub-task under closed epic", "open")
        g.link_issue_part_of("org/demo#21", "org/demo#20")

        rep_healthy = run_preflight(g, issue_number=11)
        assert rep_healthy.verdict == "CLEAR — READY TO BRANCH"
        assert len(rep_healthy.parent_epics) == 1
        assert rep_healthy.parent_epics[0].warnings == []

        rep_closed = run_preflight(g, issue_number=21)
        assert rep_closed.verdict == "CAUTION — PARENT EPIC HEALTH WARNING"
        assert len(rep_closed.parent_epics) == 1
        assert any("closed" in w.lower() for w in rep_closed.parent_epics[0].warnings)
