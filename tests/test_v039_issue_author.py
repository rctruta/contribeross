"""Unit tests for v0.3.9 issue-author ingestion, Cypher lookup, CLI table, and handoff brief."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

from contribeross import cli
from contribeross.graph import ContriberossGraph
from contribeross.handoff import build_contributor_handoff
from contribeross.preflight import contributor_profile


def _make_fuzzing_batch_db(db_path: Path) -> None:
    with ContriberossGraph(db_path) as g:
        g.ensure_schema()
        g.upsert_repo("apache/datafusion", description="Apache DataFusion")
        for idx, num in enumerate((28601, 28602, 28603, 28604), start=1):
            g.upsert_issue(
                repo="apache/datafusion",
                number=num,
                title=f"Fuzzer panic case {idx}",
                state="open" if idx <= 3 else "closed",
                labels=["bug", "fuzzer"],
                created_at=f"2026-12-2{idx}T10:00:00Z",
                author="@fuzzer-reporter",
            )
        # Re-upsert with empty author (stub refresh) must NOT erase i.author
        g.upsert_issue(
            repo="apache/datafusion",
            number=28601,
            title="Fuzzer panic case 1",
            state="open",
            labels=["bug", "fuzzer"],
            created_at="2026-12-21T10:00:00Z",
            author="",
        )
        # Also test PR author property symmetry
        g.upsert_pr(
            repo="apache/datafusion",
            number=28700,
            title="Fix parser overflow",
            state="open",
            author="pr-author",
            files=["datafusion/sql/src/parser.rs"],
        )


def test_issue_and_pr_author_property_and_stub_preservation(tmp_path: Path) -> None:
    db_path = tmp_path / "repo.rl"
    _make_fuzzing_batch_db(db_path)

    with ContriberossGraph(db_path, read_only=True) as g:
        rows = g.execute(
            "MATCH (i:Issue) WHERE i.author = $author RETURN i.number AS n, i.author AS a ORDER BY i.number ASC",
            {"author": "fuzzer-reporter"},
        )
        assert [r["n"] for r in rows] == [28601, 28602, 28603, 28604]
        assert all(r["a"] == "fuzzer-reporter" for r in rows)

        pr_rows = g.execute(
            "MATCH (p:PullRequest) WHERE p.author = $author RETURN p.number AS n",
            {"author": "pr-author"},
        )
        assert [r["n"] for r in pr_rows] == [28700]


def test_issue_only_contributor_profile_cli_and_handoff(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "repo.rl"
    _make_fuzzing_batch_db(db_path)

    with ContriberossGraph(db_path, read_only=True) as g:
        rep = contributor_profile(g, "@FUZZER-REPORTER")
        assert rep.found is True
        assert rep.login == "fuzzer-reporter"
        assert rep.authored_prs == []
        assert rep.authored_issues_total == 4
        assert [i["number"] for i in rep.authored_issues] == [28603, 28602, 28601, 28604]
        assert rep.authored_issues[0]["labels"] == ["bug", "fuzzer"]
        assert rep.authored_issues[0]["created_at"].startswith("2026-12-23")

        md = build_contributor_handoff(g, "fuzzer-reporter", open_only=True)
        assert "## Authored Issues (3)" in md
        assert "#28603" in md
        assert "#28604" not in md

    # CLI terminal table must display Authored issues count & issue rows
    rec_console = Console(record=True, width=120)
    with patch.object(cli, "console", rec_console):
        rc = cli._cmd_contributor(argparse.Namespace(db=str(db_path), login="fuzzer-reporter", json=False))
    assert rc == 0
    rendered = rec_console.export_text()
    assert "Authored issues: 4" in rendered
    assert "Authored Issues by @fuzzer-reporter" in rendered
    assert "#28601" in rendered
    assert "Fuzzer panic case 1" in rendered

    # CLI JSON mode must include authored_issues + authored_issues_total
    capsys.readouterr()  # flush terminal table output from previous call
    rc_json = cli._cmd_contributor(argparse.Namespace(db=str(db_path), login="fuzzer-reporter", json=True))
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["authored_issues_total"] == 4
    assert len(payload["authored_issues"]) == 4


def test_contributor_profile_backward_compat_without_issue_author_prop(tmp_path: Path) -> None:
    """Legacy .rl snapshots with only (:Person)-[:AUTHORED]->(:Issue) edges must still work."""
    db_path = tmp_path / "legacy.rl"
    with ContriberossGraph(db_path) as g:
        g.ensure_schema()
        g.upsert_repo("apache/datafusion")
        g.upsert_issue(
            repo="apache/datafusion",
            number=1001,
            title="Legacy edge-only issue",
            state="open",
            author="legacy-user",
        )
        # Simulate pre-v0.3.9 snapshot by blanking i.author while retaining (:Person)-[:AUTHORED]->(:Issue)
        g.execute("MATCH (i:Issue {number: 1001}) SET i.author = ''")

    with ContriberossGraph(db_path, read_only=True) as g:
        rep = contributor_profile(g, "legacy-user")
        assert rep.found is True
        assert rep.authored_issues_total == 1
        assert rep.authored_issues[0]["number"] == 1001


def test_contributor_profile_property_only_fallback(tmp_path: Path) -> None:
    """Snapshots where i.author exists even without a :Person node still resolve cleanly."""
    db_path = tmp_path / "prop_only.rl"
    with ContriberossGraph(db_path) as g:
        g.ensure_schema()
        g.upsert_repo("apache/datafusion")
        g.upsert_issue(
            repo="apache/datafusion",
            number=2002,
            title="Property-only author issue",
            state="open",
            author="",
        )
        g.execute("MATCH (i:Issue {number: 2002}) SET i.author = 'orphan-author'")

    with ContriberossGraph(db_path, read_only=True) as g:
        rep = contributor_profile(g, "ORPHAN-AUTHOR")
        assert rep.found is True
        assert rep.login == "orphan-author"
        assert rep.authored_issues_total == 1
        assert rep.authored_issues[0]["number"] == 2002
