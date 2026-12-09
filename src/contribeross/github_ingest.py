"""GitHub REST API ingestor for contribeross."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import subprocess
from typing import Any

import httpx

from contribeross.graph import ContriberossGraph, normalize_repo_path
from contribeross.local_scanner import (
    classify_file,
    parse_codeowners,
    parse_governance_markdown,
    scan_local_repo,
)

_CLOSES_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b",
    re.IGNORECASE,
)
_MENTION_NUM_RE = re.compile(r"(?<![A-Za-z0-9/])#(\d+)\b")
_FILE_MENTION_RE = re.compile(
    r"""(?:^|[\s`(\["'])(\.?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:py|rs|yml|yaml|toml|md|sh|js|ts|sql))\b"""
)


def resolve_github_token(explicit_token: str | None = None) -> str:
    """Resolve GitHub token from explicit arg, GITHUB_TOKEN env, or `gh auth token`."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    env_tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        pass
    return ""


def extract_issue_refs(text: str) -> tuple[set[int], set[int]]:
    """Return (closed_issue_numbers, mentioned_numbers) from PR/issue body text."""
    if not text:
        return set(), set()
    closed = {int(m) for m in _CLOSES_RE.findall(text)}
    mentioned = {int(m) for m in _MENTION_NUM_RE.findall(text)} - closed
    return closed, mentioned


def extract_mentioned_files(text: str) -> set[str]:
    """Return repository-like file paths referenced in issue/PR markdown text."""
    if not text:
        return set()
    return {normalize_repo_path(m) for m in _FILE_MENTION_RE.findall(text)}


class GitHubClient:
    """Minimal, timeout-bounded GitHub REST v3 client."""

    def __init__(self, token: str = "", timeout: float = 20.0) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "contribeross/0.1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(
            base_url="https://api.github.com",
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
        )

    def __enter__(self) -> GitHubClient:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._client.close()

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._client.get(path, params=params)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def get_text_file(self, repo: str, file_path: str) -> str:
        data = self.get_json(f"/repos/{repo}/contents/{file_path}")
        if not isinstance(data, dict) or "content" not in data:
            return ""
        try:
            raw = base64.b64decode(data["content"])
        except (ValueError, TypeError):
            return ""
        return raw.decode("utf-8", errors="ignore")


def _ingest_remote_governance(client: GitHubClient, repo: str, graph: ContriberossGraph) -> int:
    """Fallback governance & CODEOWNERS fetch over GitHub API when no local repo is provided."""
    roles_added = 0
    for gov_path in (
        "GOVERNANCE.md",
        "MAINTAINERS.md",
        "docs/source/contributor-guide/governance.md",
        "docs/governance.md",
    ):
        text = client.get_text_file(repo, gov_path)
        if text:
            for login, role, display_name in parse_governance_markdown(text):
                graph.link_governs(login, repo, role, gov_path, display_name=display_name)
                roles_added += 1

    # Fetch CODEOWNERS if present and link against already-known File nodes
    for co_path in (".github/CODEOWNERS", "CODEOWNERS"):
        text = client.get_text_file(repo, co_path)
        if text:
            known_files = [row["p"] for row in graph.execute("MATCH (f:File) RETURN f.path AS p")]
            for pattern, owners in parse_codeowners(text):
                for fp in known_files:
                    clean_pat = pattern.lstrip("/")
                    if fp.startswith(clean_pat.rstrip("*")) or Path(fp).name == clean_pat:
                        for login in owners:
                            graph.link_owns_path(login, fp, pattern)
            break

    # Fetch remote workflows list so workflow nodes exist even without local clone
    wf_listing = client.get_json(f"/repos/{repo}/contents/.github/workflows")
    if isinstance(wf_listing, list):
        for item in wf_listing[:30]:
            if isinstance(item, dict) and str(item.get("name", "")).endswith((".yml", ".yaml")):
                wf_path = str(item["path"])
                text = client.get_text_file(repo, wf_path)
                wf_name = Path(wf_path).stem
                for line in text.splitlines():
                    if line.startswith("name:"):
                        wf_name = line.split(":", 1)[1].strip().strip("'\"")
                        break
                graph.upsert_workflow(wf_name, wf_path)
                known_files = [row["p"] for row in graph.execute("MATCH (f:File) RETURN f.path AS p")]
                for fp in known_files:
                    if not fp.startswith(".github/") and fp in text:
                        graph.link_workflow_calls_file(wf_path, fp)

    return roles_added


def ingest_repository(
    repo: str,
    graph: ContriberossGraph,
    *,
    local_repo: str | Path | None = None,
    max_prs: int = 40,
    max_issues: int = 40,
    extra_prs: list[int] | None = None,
    extra_issues: list[int] | None = None,
    focus_prefixes: tuple[str, ...] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Ingest a GitHub repository (plus optional local checkout) into a Relate `.rl` graph."""
    graph.ensure_schema()
    summary: dict[str, Any] = {"repo": repo, "prs": 0, "issues": 0, "reviews": 0}

    if local_repo is not None:
        summary["local"] = scan_local_repo(
            local_repo,
            repo,
            graph,
            focus_prefixes=focus_prefixes,
        )

    resolved_token = resolve_github_token(token)
    with GitHubClient(token=resolved_token) as client:
        meta = client.get_json(f"/repos/{repo}")
        if isinstance(meta, dict):
            graph.upsert_repo(
                repo,
                description=str(meta.get("description") or ""),
                default_branch=str(meta.get("default_branch") or "main"),
                url=str(meta.get("html_url") or f"https://github.com/{repo}"),
            )
        else:
            graph.upsert_repo(repo)

        # 1. Fetch Issues (excluding PRs)
        issues_by_num: dict[int, dict[str, Any]] = {}
        if max_issues > 0:
            raw_issues = client.get_json(
                f"/repos/{repo}/issues",
                params={
                    "state": "all",
                    "sort": "updated",
                    "direction": "desc",
                    "per_page": min(100, max_issues * 2),
                },
            )
            if isinstance(raw_issues, list):
                for item in raw_issues:
                    if "pull_request" in item:
                        continue
                    issues_by_num[int(item["number"])] = item
                    if len(issues_by_num) >= max_issues:
                        break

        for num in extra_issues or []:
            if num not in issues_by_num:
                item = client.get_json(f"/repos/{repo}/issues/{num}")
                if isinstance(item, dict) and "pull_request" not in item:
                    issues_by_num[num] = item

        issue_refs_pending: list[tuple[str, set[int]]] = []
        for num, item in issues_by_num.items():
            body = str(item.get("body") or "")
            user = item.get("user") or {}
            labels = [str(lbl.get("name", "")) for lbl in (item.get("labels") or []) if isinstance(lbl, dict)]
            graph.upsert_issue(
                repo=repo,
                number=num,
                title=str(item.get("title") or ""),
                state=str(item.get("state") or "open"),
                body=body,
                labels=labels,
                url=str(item.get("html_url") or ""),
                created_at=str(item.get("created_at") or ""),
                updated_at=str(item.get("updated_at") or ""),
                author=str(user.get("login") or ""),
                author_association=str(item.get("author_association") or ""),
            )
            issue_key = f"{repo}#{num}"
            closed_refs, mention_refs = extract_issue_refs(body)
            issue_refs_pending.append((issue_key, closed_refs | mention_refs))
            for fp in extract_mentioned_files(body):
                lang, cat = classify_file(fp)
                graph.upsert_file(fp, language=lang, category=cat)
                graph.link_issue_mentions_file(issue_key, fp)
            summary["issues"] += 1

        # 2. Fetch Pull Requests (open prioritized, then recent merged/closed)
        prs_by_num: dict[int, dict[str, Any]] = {}
        if max_prs > 0:
            open_prs = client.get_json(
                f"/repos/{repo}/pulls",
                params={"state": "open", "sort": "updated", "direction": "desc", "per_page": min(100, max_prs)},
            )
            if isinstance(open_prs, list):
                for pr in open_prs:
                    prs_by_num[int(pr["number"])] = pr
                    if len(prs_by_num) >= max_prs:
                        break
            if len(prs_by_num) < max_prs:
                closed_prs = client.get_json(
                    f"/repos/{repo}/pulls",
                    params={
                        "state": "closed",
                        "sort": "updated",
                        "direction": "desc",
                        "per_page": min(100, max_prs - len(prs_by_num)),
                    },
                )
                if isinstance(closed_prs, list):
                    for pr in closed_prs:
                        prs_by_num.setdefault(int(pr["number"]), pr)
                        if len(prs_by_num) >= max_prs:
                            break

        for num in extra_prs or []:
            if num not in prs_by_num:
                pr = client.get_json(f"/repos/{repo}/pulls/{num}")
                if isinstance(pr, dict) and "number" in pr:
                    prs_by_num[num] = pr

        pr_refs_pending: list[tuple[str, set[int], set[int]]] = []
        for num, pr in prs_by_num.items():
            body = str(pr.get("body") or "")
            user = pr.get("user") or {}
            labels = [str(lbl.get("name", "")) for lbl in (pr.get("labels") or []) if isinstance(lbl, dict)]
            pr_files = client.get_json(f"/repos/{repo}/pulls/{num}/files", params={"per_page": 100})
            file_paths: list[str] = []
            file_entries: list[dict[str, Any]] = []
            if isinstance(pr_files, list):
                for f_item in pr_files:
                    if isinstance(f_item, dict) and f_item.get("filename"):
                        file_paths.append(str(f_item["filename"]))
                        file_entries.append(f_item)

            graph.upsert_pr(
                repo=repo,
                number=num,
                title=str(pr.get("title") or ""),
                state=str(pr.get("state") or "open"),
                body=body,
                labels=labels,
                url=str(pr.get("html_url") or ""),
                created_at=str(pr.get("created_at") or ""),
                updated_at=str(pr.get("updated_at") or ""),
                merged_at=str(pr.get("merged_at") or ""),
                author=str(user.get("login") or ""),
                author_association=str(pr.get("author_association") or ""),
                draft=bool(pr.get("draft", False)),
                files=file_paths,
            )
            pr_key = f"{repo}#{num}"
            for f_item in file_entries:
                fp = str(f_item["filename"])
                lang, cat = classify_file(fp)
                graph.upsert_file(fp, language=lang, category=cat)
                graph.link_pr_touches(
                    pr_key,
                    fp,
                    additions=int(f_item.get("additions") or 0),
                    deletions=int(f_item.get("deletions") or 0),
                    status=str(f_item.get("status") or "modified"),
                )

            reviews = client.get_json(f"/repos/{repo}/pulls/{num}/reviews", params={"per_page": 100})
            if isinstance(reviews, list):
                for rev in reviews:
                    rev_user = rev.get("user") or {}
                    login = str(rev_user.get("login") or "")
                    if login and login != str(user.get("login") or ""):
                        graph.link_reviewed(
                            login=login,
                            pr_key=pr_key,
                            state=str(rev.get("state") or "COMMENTED"),
                            github_association=str(rev.get("author_association") or ""),
                            submitted_at=str(rev.get("submitted_at") or ""),
                        )
                        summary["reviews"] += 1

            closed_refs, mention_refs = extract_issue_refs(body)
            pr_refs_pending.append((pr_key, closed_refs, mention_refs))
            summary["prs"] += 1

        # 3. Link cross-references after all Issues & PRs exist
        for issue_key, refs in issue_refs_pending:
            for ref_num in refs:
                target_key = f"{repo}#{ref_num}"
                if ref_num in issues_by_num:
                    graph.link_issue_mentions_issue(issue_key, target_key)

        for pr_key, closed_refs, mention_refs in pr_refs_pending:
            for ref_num in closed_refs:
                target_key = f"{repo}#{ref_num}"
                if ref_num in issues_by_num:
                    graph.link_pr_issue(pr_key, target_key, rel_type="CLOSES")
            for ref_num in mention_refs:
                target_key = f"{repo}#{ref_num}"
                if ref_num in issues_by_num:
                    graph.link_pr_issue(pr_key, target_key, rel_type="MENTIONS")
                elif ref_num in prs_by_num:
                    graph.link_pr_mentions_pr(pr_key, target_key)

        # 4. If no local checkout was given, pull governance/CODEOWNERS/workflows remotely
        if local_repo is None:
            summary["remote_governance_roles"] = _ingest_remote_governance(client, repo, graph)

    summary["graph_stats"] = graph.stats()
    return summary
