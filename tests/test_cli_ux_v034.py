"""Regression tests for v0.3.4 CLI front-door UX improvements."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess

import pytest

from contribeross import cli
from contribeross.branch_check import detect_current_github_user
from contribeross.graph import ContriberossGraph
from contribeross.preflight import run_preflight


def _seed_issue_and_draft_pr_graph(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with ContriberossGraph(db_path) as g:
        g.ensure_schema()
        g.upsert_repo("org/demo", default_branch="main", ingested_at="2026-12-16T12:00:00Z")
        g.upsert_file("docs/contributing.md", language="markdown", category="docs")
        g.upsert_file("src/core.rs", language="rust", category="source")
        g.upsert_issue(
            repo="org/demo",
            number=201,
            title="Improve contributing guide benchmarks section",
            state="open",
            body="Please update `docs/contributing.md` with clear benchmark instructions.",
            url="https://github.com/org/demo/issues/201",
            author="maintainer",
        )
        g.link_issue_mentions_file("org/demo#201", "docs/contributing.md")
        g.upsert_issue(
            repo="org/demo",
            number=200,
            title="Closed duplicate contributing guide benchmarks doc",
            state="closed",
            body="Duplicate issue for docs/contributing.md benchmark docs.",
            url="https://github.com/org/demo/issues/200",
            author="someone",
        )
        g.upsert_pr(
            repo="org/demo",
            number=227,
            title="Draft: small tweak to contributing guide",
            state="open",
            author="alice",
            draft=True,
            url="https://github.com/org/demo/pull/227",
            files=["docs/contributing.md"],
        )
        g.link_pr_touches("org/demo#227", "docs/contributing.md", additions=1, deletions=0, hunks=["5"])


def test_parse_check_target_issue_pr_shorthand_and_bare() -> None:
    assert cli._parse_check_target("https://github.com/org/demo/pull/226", None) == ("org/demo", 226, "pr")
    assert cli._parse_check_target("https://github.com/org/demo/issues/201", None) == ("org/demo", 201, "issue")
    assert cli._parse_check_target("https://github.com/org/demo/issues/201#issuecomment-99", None) == (
        "org/demo",
        201,
        "issue",
    )
    assert cli._parse_check_target("org/demo#201", None) == ("org/demo", 201, "")
    assert cli._parse_check_target("org/demo", "#201") == ("org/demo", 201, "")
    assert cli._parse_check_target("201", None) == ("", 201, "")


def test_universal_check_auto_detects_cached_issue_with_zero_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_base = tmp_path / "cache"
    cached_rl = cache_base / "repos" / "org__demo.rl"
    _seed_issue_and_draft_pr_graph(cached_rl)

    def _boom(**kwargs):
        raise AssertionError(f"Should not call ingest_repository on cached issue hit: {kwargs}")

    monkeypatch.setattr(cli, "ingest_repository", _boom)

    parser = cli.build_parser()
    args = parser.parse_args(["check", "org/demo#201", "--dir", str(cache_base), "--actor", "alice", "--json", "--strict"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = args.func(args)
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["target_issue"]["number"] == 201
    assert payload["verdict"] == "CAUTION — YOUR OWN DRAFT PR"
    assert any(c["number"] == 227 and c["is_own_draft"] is True for c in payload["collisions"])


def test_universal_check_issue_url_and_cold_shorthand_auto_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, object]] = []

    def _fake_ingest(repo: str, graph: ContriberossGraph, **kwargs):
        calls.append({"repo": repo, **kwargs})
        graph.ensure_schema()
        graph.upsert_repo(repo, default_branch="main", ingested_at="2026-12-16T12:00:00Z")
        graph.upsert_file("docs/contributing.md", language="markdown", category="docs")
        if kwargs.get("max_prs", 0) > 0:
            graph.upsert_pr(
                repo,
                227,
                "Draft docs update",
                "open",
                author="alice",
                draft=True,
                url=f"https://github.com/{repo}/pull/227",
                files=["docs/contributing.md"],
            )
            graph.link_pr_touches(f"{repo}#227", "docs/contributing.md", additions=1, deletions=0, hunks=["5"])
        if kwargs.get("max_issues", 0) > 0 or 201 in (kwargs.get("extra_issues") or []):
            graph.upsert_issue(
                repo,
                201,
                "Contributing guide improvements",
                "open",
                body="Update docs/contributing.md",
                url=f"https://github.com/{repo}/issues/201",
                author="bob",
            )
            graph.link_issue_mentions_file(f"{repo}#201", "docs/contributing.md")
        return {"prs": 1 if kwargs.get("max_prs", 0) > 0 else 0, "issues": 1 if kwargs.get("max_issues", 0) > 0 else 0, "incremental": bool(kwargs.get("incremental"))}

    monkeypatch.setattr(cli, "ingest_repository", _fake_ingest)
    parser = cli.build_parser()

    # 1. Explicit Issue URL goes straight to Issue ingest in ONE call
    cache_url = tmp_path / "cache_url"
    args_url = parser.parse_args(
        ["check", "https://github.com/org/one/issues/201", "--dir", str(cache_url), "--actor", "alice", "--markdown"]
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert args_url.func(args_url) == 0
    assert len(calls) == 1
    assert calls[0]["max_issues"] == 40
    assert calls[0]["extra_issues"] == [201]
    assert "CAUTION — YOUR OWN DRAFT PR" in buf.getvalue()
    assert "your draft" in buf.getvalue()

    # 2. Cold ambiguous `owner/repo#201` falls back cleanly to Issue upgrade without re-fetching PRs
    calls.clear()
    cache_cold = tmp_path / "cache_cold"
    args_cold = parser.parse_args(["check", "org/two#201", "--dir", str(cache_cold), "--actor", "bob", "--json", "--strict"])
    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        rc = args_cold.func(args_cold)
    # For actor=bob, alice's draft PR #227 IS an external collision -> STOP + strict exit 1
    assert rc == 1
    assert len(calls) == 2
    assert calls[1]["max_prs"] == 0
    assert calls[1]["max_issues"] == 40
    assert calls[1]["extra_issues"] == [201]
    parsed = json.loads(buf2.getvalue())
    assert parsed["verdict"] == "STOP — ACTIVE COLLISION"


def test_preflight_auto_ingests_owner_repo_and_shorthand(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_base = tmp_path / "cache"
    cached_rl = cache_base / "repos" / "org__demo.rl"
    _seed_issue_and_draft_pr_graph(cached_rl)

    parser = cli.build_parser()
    # Shorthand owner/repo#201 without needing --issue
    args1 = parser.parse_args(["preflight", "org/demo#201", "--dir", str(cache_base), "--actor", "alice", "--json"])
    buf1 = io.StringIO()
    with redirect_stdout(buf1):
        assert args1.func(args1) == 0
    d1 = json.loads(buf1.getvalue())
    assert d1["target_issue"]["number"] == 201
    assert d1["verdict"] == "CAUTION — YOUR OWN DRAFT PR"

    # Explicit owner/repo + --issue 201 + --markdown --out
    out_md = tmp_path / "preflight.md"
    args2 = parser.parse_args(
        ["preflight", "org/demo", "--issue", "201", "--dir", str(cache_base), "--actor", "alice", "--markdown", "--out", str(out_md)]
    )
    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        assert args2.func(args2) == 0
    assert buf2.getvalue() == ""
    assert "CAUTION — YOUR OWN DRAFT PR" in out_md.read_text(encoding="utf-8")


def test_uniform_flags_repo_dir_dir_refresh_across_core_and_plumbing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parser = cli.build_parser()

    # ingest accepts --repo-dir, --dir, --refresh and optional --out
    a_ing = parser.parse_args(["ingest", "org/demo", "--repo-dir", str(tmp_path), "--dir", str(tmp_path / "c"), "--refresh"])
    assert a_ing.local_repo == str(tmp_path)
    assert a_ing.dir == str(tmp_path / "c")
    assert a_ing.incremental is True
    assert a_ing.out is None

    # Verify _cmd_ingest defaults --out into <dir>/repos/org__demo.rl
    captured: dict[str, object] = {}

    def _fake_ingest(repo, graph, **kwargs):
        captured["repo"] = repo
        captured["local_repo"] = kwargs.get("local_repo")
        captured["incremental"] = kwargs.get("incremental")
        graph.ensure_schema()
        return {"repo": repo, "prs": 0, "issues": 0, "reviews": 0, "incremental": True, "graph_stats": graph.stats()}

    monkeypatch.setattr(cli, "ingest_repository", _fake_ingest)
    a_ing_json = parser.parse_args(
        ["ingest", "org/demo", "--repo-dir", str(tmp_path), "--dir", str(tmp_path / "c"), "--refresh", "--json"]
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert a_ing_json.func(a_ing_json) == 0
    assert captured["local_repo"] == str(tmp_path)
    assert captured["incremental"] is True
    assert (tmp_path / "c" / "repos" / "org__demo.rl").exists()

    # check, preflight, triage all accept --repo-dir, --dir, --refresh uniformly
    a_chk = parser.parse_args(["check", "--repo-dir", str(tmp_path), "--dir", str(tmp_path / "c"), "--refresh"])
    assert a_chk.repo_dir == str(tmp_path) and a_chk.dir == str(tmp_path / "c") and a_chk.refresh is True

    a_pre = parser.parse_args(
        ["preflight", "org/demo#201", "--repo-dir", str(tmp_path), "--dir", str(tmp_path / "c"), "--refresh"]
    )
    assert a_pre.repo_dir == str(tmp_path) and a_pre.dir == str(tmp_path / "c") and a_pre.refresh is True

    a_tri = parser.parse_args(["triage", "--repo-dir", str(tmp_path), "--dir", str(tmp_path / "c"), "--refresh"])
    assert a_tri.repo_dir == str(tmp_path) and a_tri.dir == str(tmp_path / "c") and a_tri.refresh is True


def test_preflight_own_draft_vs_own_ready_vs_other_pr_matrix(tmp_path: Path) -> None:
    db_path = tmp_path / "matrix.rl"
    _seed_issue_and_draft_pr_graph(db_path)

    with ContriberossGraph(db_path, read_only=True) as g:
        # 1. Own draft PR (case-insensitive with leading @) -> soft warning CAUTION
        rep_own_draft = run_preflight(g, issue_number=201, current_user="@ALICE")
        assert rep_own_draft.verdict == "CAUTION — YOUR OWN DRAFT PR"
        own_hits = [c for c in rep_own_draft.collisions if c.number == 227]
        assert len(own_hits) == 1 and own_hits[0].is_own_draft is True and own_hits[0].risk == "LOW"

        # 2. Different actor -> still STOP
        rep_other_actor = run_preflight(g, issue_number=201, current_user="bob")
        assert rep_other_actor.verdict == "STOP — ACTIVE COLLISION"
        assert all(not c.is_own_draft for c in rep_other_actor.collisions)

        # 3. Unknown actor -> backward-compatible STOP
        rep_anon = run_preflight(g, issue_number=201, current_user="")
        assert rep_anon.verdict == "STOP — ACTIVE COLLISION"

    # 4. Add alice's OWN non-draft PR on another file + another contributor's open PR on docs/contributing.md
    with ContriberossGraph(db_path, read_only=False) as g:
        g.upsert_pr(
            "org/demo",
            228,
            "Ready PR by alice",
            "open",
            author="alice",
            draft=False,
            files=["src/core.rs"],
        )
        g.link_pr_touches("org/demo#228", "src/core.rs", additions=10, deletions=2, hunks=["1-10"])
        g.upsert_pr(
            "org/demo",
            229,
            "External PR touching contributing",
            "open",
            author="charlie",
            draft=False,
            files=["docs/contributing.md"],
        )
        g.link_pr_touches("org/demo#229", "docs/contributing.md", additions=5, deletions=1, hunks=["1-5"])

    with ContriberossGraph(db_path, read_only=True) as g:
        # Own non-draft PR stays STOP
        rep_own_ready = run_preflight(g, target_files=["src/core.rs"], current_user="alice")
        assert rep_own_ready.verdict == "STOP — ACTIVE COLLISION"

        # Own draft PR + external open PR -> STOP for #229, plus soft note for #227
        rep_mixed = run_preflight(g, issue_number=201, current_user="alice")
        assert rep_mixed.verdict == "STOP — ACTIVE COLLISION"
        assert any("#229" in r and "#227" not in r for r in rep_mixed.reasons)
        assert any("#227" in r and "soft warning" in r for r in rep_mixed.reasons)


def test_detect_current_github_user_local_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CONTRIBEROSS_USER", raising=False)
    monkeypatch.delenv("GITHUB_ACTOR", raising=False)
    gh_dir = tmp_path / "gh_cfg"
    gh_dir.mkdir()
    monkeypatch.setenv("GH_CONFIG_DIR", str(gh_dir))

    # 1. Explicit override wins
    assert detect_current_github_user("@explicit_dev", repo_dir=tmp_path) == "explicit_dev"

    # 2. Env var wins over gh config
    monkeypatch.setenv("CONTRIBEROSS_USER", "env_dev")
    assert detect_current_github_user("", repo_dir=tmp_path) == "env_dev"
    monkeypatch.delenv("CONTRIBEROSS_USER", raising=False)

    # 3. Fork origin vs upstream owner heuristic
    repo = tmp_path / "forked_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "upstream", "https://github.com/apache/datafusion.git"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/fork_dev/datafusion.git"], cwd=repo, check=True)
    assert detect_current_github_user("", repo_dir=repo) == "fork_dev"

    # 4. Fallback to gh hosts.yml when not a fork
    (gh_dir / "hosts.yml").write_text("github.com:\n    user: gh_cli_dev\n    git_protocol: https\n", encoding="utf-8")
    assert detect_current_github_user("", repo_dir=tmp_path) == "gh_cli_dev"


def test_grouped_help_separates_core_and_advanced_commands() -> None:
    help_text = cli.build_parser().format_help()
    assert "Core commands:" in help_text
    assert "Advanced / plumbing commands:" in help_text
    core_idx = help_text.index("Core commands:")
    adv_idx = help_text.index("Advanced / plumbing commands:")
    assert core_idx < adv_idx
    core_section = help_text[core_idx:adv_idx]
    adv_section = help_text[adv_idx:]
    for cmd in ("check", "triage", "profile", "ui"):
        assert f"  {cmd}" in core_section
    for cmd in ("preflight", "ingest", "report", "graph-audit", "query", "stats", "overlay-asg", "mcp"):
        assert f"  {cmd}" in adv_section
