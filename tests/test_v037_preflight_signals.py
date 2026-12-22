"""Regression tests for v0.3.7 preflight fidelity fixes (#25031 and #28527 gaps)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any

from contribeross.claim_detector import (
    detect_claim_in_text,
    detect_deprecation_in_text,
    extract_claim_signals,
    extract_deprecation_signals,
)
from contribeross.cli import _render_preflight_markdown
from contribeross.github_ingest import extract_mentioned_dirs, ingest_repository
from contribeross.graph import ContriberossGraph
from contribeross.handoff import build_preflight_handoff
from contribeross.preflight import check_paths_at_head, run_preflight


def test_issue_body_claim_detection_and_unchecked_box_guard() -> None:
    """Issue body self-claims (#28527) trigger; unchecked template checkboxes do not."""
    df_issue_body = (
        "### Describe the bug\n"
        "Wrong result on empty batch.\n\n"
        "### Willingness to contribute\n"
        "Willingness to contribute: I plan to contribute a fix for this bug independently.\n"
    )
    sigs = extract_claim_signals([], issue_body=df_issue_body, issue_author="alice")
    assert len(sigs) == 1
    assert "@alice (issue body)" in sigs[0]

    assert detect_claim_in_text("I already have it working locally and will open a PR soon") is not None
    assert detect_claim_in_text("- [x] I plan to contribute a fix for this issue") is not None

    # Unchecked issue template checkboxes MUST NOT trigger false claims
    template_body = (
        "### Willingness to contribute\n"
        "- [ ] I plan to contribute a fix for this bug independently\n"
        "- [ ] I would like to work on a PR\n"
        "> I plan to contribute a fix\n"
    )
    assert extract_claim_signals([], issue_body=template_body, issue_author="bob") == []


def test_maintainer_deprecation_and_roadmap_detector_guards() -> None:
    """Authoritative maintainer deprecation/roadmap comments trigger; drive-by & negated ones do not."""
    assert detect_deprecation_in_text("We are deprecating this legacy module in favor of the new runner.") is not None
    assert detect_deprecation_in_text("Please hold off on changes; this is scheduled for removal next release.") is not None
    assert detect_deprecation_in_text("This module is not deprecated and still supported.") is None
    assert detect_deprecation_in_text("Is this feature deprecated?") is None

    comments = [
        {
            "user": {"login": "driveby"},
            "author_association": "NONE",
            "body": "I think this is deprecated and going to be removed.",
        },
        {
            "user": {"login": "omega359"},
            "author_association": "CONTRIBUTOR",
            "body": "Heads up: we plan to deprecate this crate in favor of the unified API.",
        },
        {
            "user": {"login": "alamb"},
            "author_association": "MEMBER",
            "body": "This is not deprecated; PRs welcome.",
        },
    ]
    # Without governance_logins, omega359 (CONTRIBUTOR) is not treated as maintainer
    assert extract_deprecation_signals(comments, governance_logins=set()) == []
    # With hidden governance role from GOVERNANCE.md, omega359 IS detected
    sigs = extract_deprecation_signals(comments, governance_logins={"omega359"})
    assert len(sigs) == 1
    assert "@omega359" in sigs[0]


def test_extract_mentioned_dirs_handles_globs_and_rejects_noise() -> None:
    text = (
        "Update queries under `benchmarks/queries/*.sql` and `datafusion/sqllogictest/test_files/` "
        "plus `datafusion/physical-expr/src/aggregate` (see https://github.com/apache/datafusion/pull/25773). "
        "Note read/write and true/false or yes/no are not directories, and `src/lib.rs` is a file."
    )
    dirs = extract_mentioned_dirs(text)
    assert "benchmarks/queries" in dirs
    assert "datafusion/sqllogictest/test_files" in dirs
    assert "datafusion/physical-expr/src/aggregate" in dirs
    assert "read/write" not in dirs
    assert "true/false" not in dirs
    assert "yes/no" not in dirs
    assert "src/lib.rs" not in dirs
    assert "apache/datafusion/pull" not in dirs
    assert not any(d.startswith("http") for d in dirs)


def test_same_repo_timeline_open_pr_and_merged_pr_ingestion(monkeypatch: Any) -> None:
    """Mocked ingest for #28527 (body self-claim + open timeline PR #28528) and #25031 (merged PR #25773)."""
    repo = "apache/datafusion"
    responses: dict[str, Any] = {
        f"/repos/{repo}": {
            "full_name": repo,
            "default_branch": "main",
            "stargazers_count": 1000,
            "open_issues_count": 50,
            "language": "Rust",
        },
        f"/repos/{repo}/issues": [],
        f"/repos/{repo}/issues/28527": {
            "number": 28527,
            "title": "Bug in filter pushdown",
            "state": "open",
            "body": "Willingness to contribute: I plan to contribute a fix for this bug independently.",
            "comments": 0,
            "labels": [],
            "assignees": [],
            "user": {"login": "alice"},
            "author_association": "CONTRIBUTOR",
            "html_url": f"https://github.com/{repo}/issues/28527",
            "created_at": "2026-12-20T10:00:00Z",
            "updated_at": "2026-12-20T10:00:00Z",
        },
        f"/repos/{repo}/issues/28527/timeline": [
            {
                "event": "cross-referenced",
                "created_at": "2026-12-20T11:00:00Z",
                "actor": {"login": "alice"},
                "source": {
                    "issue": {
                        "number": 28528,
                        "title": "fix: filter pushdown edge case",
                        "state": "open",
                        "draft": False,
                        "html_url": f"https://github.com/{repo}/pull/28528",
                        "repository_url": f"https://api.github.com/repos/{repo}",
                        "user": {"login": "alice"},
                        "pull_request": {"url": f"https://api.github.com/repos/{repo}/pulls/28528"},
                    }
                },
            }
        ],
        f"/repos/{repo}/issues/25031": {
            "number": 25031,
            "title": "Clean up legacy benchmarks/queries/*.sql",
            "state": "open",
            "body": "Files under `benchmarks/queries/*.sql` need cleanup.",
            "comments": 1,
            "labels": [],
            "assignees": [],
            "user": {"login": "bob"},
            "author_association": "CONTRIBUTOR",
            "html_url": f"https://github.com/{repo}/issues/25031",
            "created_at": "2026-01-10T00:00:00Z",
            "updated_at": "2026-12-01T00:00:00Z",
        },
        f"/repos/{repo}/issues/25031/comments": [
            {
                "user": {"login": "omega359"},
                "author_association": "MEMBER",
                "body": "Heads up: we plan to deprecate this legacy suite in favor of the new harness.",
            }
        ],
        f"/repos/{repo}/issues/25031/timeline": [
            {
                "event": "cross-referenced",
                "created_at": "2026-06-01T00:00:00Z",
                "actor": {"login": "carol"},
                "source": {
                    "issue": {
                        "number": 25773,
                        "title": "refactor: migrate half of legacy queries",
                        "state": "closed",
                        "draft": False,
                        "html_url": f"https://github.com/{repo}/pull/25773",
                        "repository_url": f"https://api.github.com/repos/{repo}",
                        "user": {"login": "carol"},
                        "pull_request": {
                            "url": f"https://api.github.com/repos/{repo}/pulls/25773",
                            "merged_at": "2026-06-02T00:00:00Z",
                        },
                    }
                },
            }
        ],
        f"/repos/{repo}/pulls": [],
        f"/repos/{repo}/pulls/28528": {
            "number": 28528,
            "title": "fix: filter pushdown edge case",
            "state": "open",
            "draft": False,
            "body": "Fixes #28527",
            "labels": [],
            "user": {"login": "alice"},
            "author_association": "CONTRIBUTOR",
            "html_url": f"https://github.com/{repo}/pull/28528",
            "created_at": "2026-12-20T11:00:00Z",
            "updated_at": "2026-12-20T11:00:00Z",
            "merged_at": None,
            "base": {"ref": "main"},
            "head": {"ref": "fix-28527"},
        },
        f"/repos/{repo}/pulls/28528/files": [
            {"filename": "datafusion/optimizer/src/push_down_filter.rs", "additions": 10, "deletions": 2, "status": "modified"}
        ],
        f"/repos/{repo}/pulls/28528/reviews": [],
    }

    class _FakeClient:
        def __init__(self, token: str = "") -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
            return responses.get(path)

        def graphql(self, query: str, variables: dict[str, Any] | None = None) -> None:
            return None

        def get_text_file(self, _repo: str, _fp: str) -> str:
            return ""

    monkeypatch.setattr("contribeross.github_ingest.GitHubClient", _FakeClient)

    with ContriberossGraph(":memory:") as g:
        g.ensure_schema()
        ingest_repository(
            repo,
            g,
            max_prs=0,
            max_issues=0,
            extra_issues=[28527, 25031],
        )

        # 1. #28527 MUST NOT return false CLEAR — open timeline PR #28528 triggers STOP + body claim noted
        rep_28527 = run_preflight(g, issue_number=28527)
        assert rep_28527.verdict == "STOP — ACTIVE COLLISION"
        assert any(c.number == 28528 for c in rep_28527.collisions)
        assert any("@alice (issue body)" in r for r in rep_28527.reasons)

        # 2. #25031 surfaces maintainer deprecation, merged PR #25773 (PARTIALLY_ADDRESSED_BY), and MENTIONS_DIR
        rep_25031 = run_preflight(g, issue_number=25031)
        assert rep_25031.verdict == "CAUTION — MAINTAINER DEPRECATION / ROADMAP HOLD"
        assert len(rep_25031.deprecation_signals) == 1
        assert any(p["number"] == 25773 for p in rep_25031.partially_addressed_by)
        assert "benchmarks/queries" in rep_25031.mentioned_dirs

        md = _render_preflight_markdown(rep_25031)
        assert "#25773" in md
        assert "Maintainer Deprecation / Roadmap Signals" in md

        brief = build_preflight_handoff(g, issue_number=25031)
        assert "#25773" in brief
        assert "Maintainer Deprecation / Roadmap Signals" in brief


def test_head_existence_and_post_issue_git_deletion_detection(tmp_path: Path) -> None:
    """Missing files/dirs at HEAD never default to reachable; post-issue git deletions trigger STOP."""
    repo_dir = tmp_path / "demo_repo"
    repo_dir.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def _git(*args: str, commit_date: str | None = None) -> None:
        run_env = dict(env)
        if commit_date:
            run_env["GIT_AUTHOR_DATE"] = commit_date
            run_env["GIT_COMMITTER_DATE"] = commit_date
        subprocess.run(["git", "-C", str(repo_dir), *args], check=True, capture_output=True, env=run_env)

    _git("init", "-b", "main")
    (repo_dir / "src").mkdir()
    (repo_dir / "src" / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (repo_dir / "benchmarks" / "legacy").mkdir(parents=True)
    (repo_dir / "benchmarks" / "legacy" / "old.sql").write_text("SELECT 1;\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-m", "initial commit", commit_date="2026-01-01T00:00:00Z")

    # Delete benchmarks/legacy/old.sql AFTER the issue was opened (like #28145)
    (repo_dir / "benchmarks" / "legacy" / "old.sql").unlink()
    (repo_dir / "benchmarks" / "legacy").rmdir()
    _git("add", "-A")
    _git("commit", "-m", "chore: remove legacy benchmarks (#28145)", commit_date="2026-06-15T00:00:00Z")

    exists_map, missing = check_paths_at_head(
        repo_dir,
        ["src/keep.py", "benchmarks/legacy/old.sql", "src/never_existed.py"],
        ["benchmarks/legacy"],
        issue_created_at="2026-02-01T00:00:00Z",
    )
    assert exists_map["src/keep.py"] is True
    assert exists_map["benchmarks/legacy/old.sql"] is False
    assert exists_map["src/never_existed.py"] is False
    by_path = {m["path"]: m for m in missing}
    assert by_path["benchmarks/legacy/old.sql"]["deleted_after_issue"] is True
    assert "#28145" in by_path["benchmarks/legacy/old.sql"]["deletion_subject"]
    assert by_path["benchmarks/legacy"]["deleted_after_issue"] is True
    assert by_path["src/never_existed.py"]["deleted_after_issue"] is False

    # End-to-end preflight verdict with repo_dir
    with ContriberossGraph(":memory:") as g:
        g.ensure_schema()
        g.upsert_repo("apache/datafusion")
        g.upsert_issue(
            repo="apache/datafusion",
            number=25031,
            title="Fix benchmarks/legacy/old.sql",
            state="open",
            created_at="2026-02-01T00:00:00Z",
            mentioned_dirs=["benchmarks/legacy"],
        )
        g.link_issue_mentions_file("apache/datafusion#25031", "benchmarks/legacy/old.sql")
        g.link_issue_mentions_dir("apache/datafusion#25031", "benchmarks/legacy")

        rep = run_preflight(g, issue_number=25031, repo_dir=repo_dir)
        assert rep.verdict == "STOP — STALE / DELETED AT HEAD"
        assert rep.blast_radius[0].exists_at_head is False
        assert any(m["deleted_after_issue"] for m in rep.missing_at_head)
