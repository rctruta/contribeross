"""Tests for cross-repository GitHub timeline `cross-referenced` ingestion and preflight surfacing."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from typing import Any

import pytest

from contribeross import cli, github_ingest
from contribeross.graph import ContriberossGraph
from contribeross.handoff import build_preflight_handoff
from contribeross.preflight import run_preflight, triage_open_issues


def test_extract_timeline_cross_refs_parses_external_merged_pr_and_same_repo() -> None:
    events = [
        {"event": "labeled", "label": {"name": "enhancement"}},
        "not-a-dict",
        {"event": "cross-referenced", "source": {}},
        {
            "event": "cross-referenced",
            "created_at": "2026-11-28T15:16:04Z",
            "actor": {"login": "alamb"},
            "source": {
                "type": "issue",
                "issue": {
                    "number": 19,
                    "title": "Add variant recipe and variant-cli prompt on DataFusion 56",
                    "state": "closed",
                    "draft": False,
                    "html_url": "https://github.com/datafusion-contrib/datafusion-cookbook/pull/19",
                    "repository": {"full_name": "datafusion-contrib/datafusion-cookbook"},
                    "user": {"login": "alamb"},
                    "pull_request": {"merged_at": "2026-11-30T22:16:19Z"},
                },
            },
        },
        # Duplicate timeline entry for same external PR must deduplicate
        {
            "event": "cross-referenced",
            "created_at": "2026-11-29T00:00:00Z",
            "actor": {"login": "alamb"},
            "source": {
                "type": "issue",
                "issue": {
                    "number": 19,
                    "title": "Duplicate",
                    "state": "closed",
                    "html_url": "https://github.com/datafusion-contrib/datafusion-cookbook/pull/19",
                    "repository_url": "https://api.github.com/repos/datafusion-contrib/datafusion-cookbook",
                    "pull_request": {"merged_at": "2026-11-30T22:16:19Z"},
                },
            },
        },
        # Fallback via repository_url only (external open issue)
        {
            "event": "cross-referenced",
            "created_at": "2026-12-01T10:00:00Z",
            "actor": {"login": "reviewer"},
            "source": {
                "type": "issue",
                "issue": {
                    "number": 26517,
                    "title": "Tracking issue for Parquet Variant",
                    "state": "open",
                    "html_url": "https://github.com/apache/datafusion/issues/26517",
                    "repository_url": "https://api.github.com/repos/apache/datafusion",
                    "user": {"login": "reviewer"},
                },
            },
        },
        # Spoofed host containing github.com/ in path must be rejected (CodeQL URL sanitization guard)
        {
            "event": "cross-referenced",
            "created_at": "2026-12-03T10:00:00Z",
            "actor": {"login": "attacker"},
            "source": {
                "type": "issue",
                "issue": {
                    "number": 99,
                    "title": "Spoofed URL",
                    "state": "open",
                    "html_url": "https://evil.example/github.com/org/fake/pull/99",
                    "repository_url": "https://evil.example/repos/org/fake",
                },
            },
        },
        # Same-repo PR cross-ref
        {
            "event": "cross-referenced",
            "created_at": "2026-12-02T10:00:00Z",
            "actor": {"login": "dev"},
            "source": {
                "type": "issue",
                "issue": {
                    "number": 226,
                    "title": "Local PR referencing issue",
                    "state": "open",
                    "html_url": "https://github.com/datafusion-contrib/datafusion-variant/pull/226",
                    "pull_request": {},
                },
            },
        },
    ]

    refs = github_ingest.extract_timeline_cross_refs(events, "datafusion-contrib/datafusion-variant")
    assert len(refs) == 3

    cookbook = refs[0]
    assert cookbook["repo"] == "datafusion-contrib/datafusion-cookbook"
    assert cookbook["number"] == 19
    assert cookbook["kind"] == "pr"
    assert cookbook["state"] == "merged"
    assert cookbook["is_external"] is True
    assert cookbook["author"] == "alamb"

    df_iss = refs[1]
    assert df_iss["repo"] == "apache/datafusion"
    assert df_iss["number"] == 26517
    assert df_iss["kind"] == "issue"
    assert df_iss["state"] == "open"
    assert df_iss["is_external"] is True

    local_pr = refs[2]
    assert local_pr["repo"] == "datafusion-contrib/datafusion-variant"
    assert local_pr["number"] == 226
    assert local_pr["is_external"] is False


def test_ingest_timeline_persists_external_refs_without_number_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeClient:
        def __init__(self, token: str = "", timeout: float = 20.0) -> None:
            self.has_token = False

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
            if path == "/repos/org/variant":
                return {"default_branch": "main", "description": "Variant", "html_url": "https://github.com/org/variant"}
            if path == "/repos/org/variant/issues":
                return [
                    {
                        "number": 202,
                        "title": "Add cookbook example",
                        "state": "open",
                        "body": "Add end-to-end variant example.",
                        "html_url": "https://github.com/org/variant/issues/202",
                        "user": {"login": "maintainer"},
                        "comments": 0,
                        "labels": [],
                        "assignees": [],
                    },
                    # Local issue #19 shares the SAME number as external cookbook#19!
                    {
                        "number": 19,
                        "title": "Unrelated local issue #19",
                        "state": "open",
                        "body": "Local issue body.",
                        "html_url": "https://github.com/org/variant/issues/19",
                        "user": {"login": "local_dev"},
                        "comments": 0,
                        "labels": [],
                        "assignees": [],
                    },
                ]
            if path == "/repos/org/variant/issues/202/timeline":
                return [
                    {
                        "event": "cross-referenced",
                        "created_at": "2026-11-28T15:16:04Z",
                        "actor": {"login": "alamb"},
                        "source": {
                            "type": "issue",
                            "issue": {
                                "number": 19,
                                "title": "Add variant recipe <script>evil</script>",
                                "state": "closed",
                                "draft": False,
                                "html_url": "https://github.com/org/cookbook/pull/19",
                                "repository": {"full_name": "org/cookbook"},
                                "user": {"login": "alamb"},
                                "pull_request": {"merged_at": "2026-11-30T22:16:19Z"},
                            },
                        },
                    }
                ]
            if path in ("/repos/org/variant/issues/19/timeline", "/repos/org/variant/pulls"):
                return []
            return None

        def get_text_file(self, repo: str, file_path: str) -> str:
            return ""

    monkeypatch.setattr(github_ingest, "GitHubClient", _FakeClient)
    monkeypatch.setattr(github_ingest, "resolve_github_token", lambda explicit=None: "")

    db_path = tmp_path / "variant.rl"
    with ContriberossGraph(db_path) as g:
        summary = github_ingest.ingest_repository("org/variant", g, max_prs=5, max_issues=5)
        assert summary["external_refs"] == 1

    with ContriberossGraph(db_path, read_only=True) as g:
        # 1. ExternalRef must NOT pollute Issue/PR triage counts or collide with local #19
        triage = triage_open_issues(g)
        assert triage.total_open_issues == 2
        assert {c.number for c in triage.candidates} == {19, 202}

        # 2. Local issue #19 resolves cleanly to local issue #19 (zero collision with org/cookbook#19)
        rep19 = run_preflight(g, issue_number=19)
        assert rep19.target_issue is not None
        assert rep19.target_issue["title"] == "Unrelated local issue #19"
        assert rep19.external_references == []

        # 3. Issue #202 surfaces org/cookbook#19 in report, reasons, subgraph (zero orphans), and sanitized handoff
        rep202 = run_preflight(g, issue_number=202)
        assert len(rep202.external_references) == 1
        xref = rep202.external_references[0]
        assert xref.key == "org/cookbook#19"
        assert xref.kind == "pr"
        assert xref.state == "merged"
        assert any("org/cookbook#19" in r for r in rep202.reasons)

        node_ids = {n["id"] for n in rep202.subgraph.nodes}
        assert "ExternalRef:org/cookbook#19" in node_ids
        assert any(
            e["source"] == "ExternalRef:org/cookbook#19"
            and e["target"] == "Issue:org/variant#202"
            and e["type"] == "CROSS_REFERENCES"
            for e in rep202.subgraph.edges
        )

        brief = build_preflight_handoff(g, issue_number=202)
        assert "Cross-Repo References (GitHub Timeline, 1)" in brief
        assert "org/cookbook#19" in brief
        assert "<script>" not in brief  # untrusted title sanitized

    # 4. CLI `check` surfaces external_references in --json and --markdown
    parser = cli.build_parser()
    args_j = parser.parse_args(["check", str(db_path), "202", "--json"])
    buf_j = io.StringIO()
    with redirect_stdout(buf_j):
        assert args_j.func(args_j) == 0
    payload = json.loads(buf_j.getvalue())
    assert payload["external_references"][0]["key"] == "org/cookbook#19"

    args_m = parser.parse_args(["check", str(db_path), "202", "--markdown"])
    buf_m = io.StringIO()
    with redirect_stdout(buf_m):
        assert args_m.func(args_m) == 0
    md = buf_m.getvalue()
    assert "Cross-Repo References (GitHub Timeline)" in md
    assert "[`org/cookbook#19`](https://github.com/org/cookbook/pull/19)" in md


def test_cross_repo_terminal_table_preserves_title_at_80_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """At 80 columns, long repo/ref strings must fold instead of squeezing Title to 0 width."""
    from rich.console import Console

    from contribeross.preflight import ExternalCrossRef, PreflightReport

    rec_console = Console(width=80, record=True, force_terminal=False)
    monkeypatch.setattr(cli, "console", rec_console)
    rep = PreflightReport(
        repo="datafusion-contrib/datafusion-variant",
        verdict="CLEAR — READY TO BRANCH",
        elapsed_ms=10.0,
        external_references=[
            ExternalCrossRef(
                key="datafusion-contrib/datafusion-cookbook#19",
                repo="datafusion-contrib/datafusion-cookbook",
                number=19,
                kind="pr",
                title="Add variant recipe and variant-cli prompt on DataFusion 56",
                state="merged",
                author="alamb",
                url="https://github.com/datafusion-contrib/datafusion-cookbook/pull/19",
            )
        ],
    )
    cli._render_report_terminal(rep)
    rendered = rec_console.export_text()
    assert "Title" in rendered
    assert "Add variant" in rendered
    assert "DataFusion 56" in rendered
    assert "@alamb" in rendered
