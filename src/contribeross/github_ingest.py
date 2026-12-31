"""GitHub REST API ingestor for contribeross."""

from __future__ import annotations

import base64
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from contribeross.claim_detector import (
    detect_claim_in_text,
    detect_deprecation_in_text,
    extract_claim_signals,
    extract_deprecation_signals,
    extract_epic_health_signals,
    extract_parent_epic_refs,
)
from contribeross.graph import ContriberossGraph, is_valid_repo_slug, normalize_repo_path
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
    r"""(?:^|[\s`(\["'])(\.?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:py|rs|yml|yaml|toml|md|sh|js|ts|sql|slt))\b"""
)
_URL_STRIP_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_GLOB_OR_DIR_RE = re.compile(
    r"""(?:^|[\s`(\["'])(\.?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.*-]+)+/?)(?=[\s`),"'\]]|$)"""
)
_KNOWN_ROOT_DIRS = frozenset(
    {
        "src",
        "tests",
        "test",
        "benchmarks",
        "datafusion",
        "datafusion-cli",
        "datafusion-examples",
        "docs",
        "doc",
        "dev",
        "scripts",
        "tools",
        "ci",
        "crates",
        "packages",
        "pkg",
        "cmd",
        "internal",
        "lib",
        ".github",
    }
)
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d{1,7})(?:,(\d{1,7}))? \+\d{1,7}(?:,\d{1,7})? @@")

# Re-exported for callers/tests importing claim/deprecation detection from github_ingest
__all_claim_exports = (
    detect_claim_in_text,
    detect_deprecation_in_text,
    extract_claim_signals,
    extract_deprecation_signals,
)


def _extract_repo_slug_from_source_issue(src_issue: dict[str, Any]) -> str:
    """Resolve `owner/repo` from a GitHub timeline `source.issue` payload using strict URL host parsing."""
    repo_obj = src_issue.get("repository")
    if isinstance(repo_obj, dict):
        full_name = str(repo_obj.get("full_name") or "").strip()
        if is_valid_repo_slug(full_name):
            return full_name
    repo_url = str(src_issue.get("repository_url") or "").strip()
    if repo_url:
        parsed_api = urlparse(repo_url)
        if parsed_api.scheme in ("https", "http") and parsed_api.hostname == "api.github.com":
            parts = [p for p in parsed_api.path.split("/") if p]
            if len(parts) >= 3 and parts[0] == "repos":
                cand = f"{parts[1]}/{parts[2]}"
                if is_valid_repo_slug(cand):
                    return cand
    html_url = str(src_issue.get("html_url") or "").strip()
    if html_url:
        parsed_web = urlparse(html_url)
        if parsed_web.scheme in ("https", "http") and parsed_web.hostname in ("github.com", "www.github.com"):
            parts = [p for p in parsed_web.path.split("/") if p]
            if len(parts) >= 2:
                cand = f"{parts[0]}/{parts[1]}"
                if is_valid_repo_slug(cand):
                    return cand
    return ""


def extract_timeline_cross_refs(events: Any, current_repo: str) -> list[dict[str, Any]]:
    """Extract deduplicated `cross-referenced` items from a GitHub `/issues/{n}/timeline` payload."""
    if not isinstance(events, list):
        return []
    cur_low = current_repo.strip().lower()
    seen: dict[tuple[str, int], dict[str, Any]] = {}
    for ev in events:
        if not isinstance(ev, dict) or ev.get("event") != "cross-referenced":
            continue
        source = ev.get("source")
        if not isinstance(source, dict):
            continue
        src_issue = source.get("issue")
        if not isinstance(src_issue, dict):
            continue
        src_num = src_issue.get("number")
        if not isinstance(src_num, int) or src_num <= 0:
            continue
        src_repo = _extract_repo_slug_from_source_issue(src_issue)
        if not src_repo:
            continue
        dedup_key = (src_repo.lower(), src_num)
        if dedup_key in seen:
            continue
        pr_obj = src_issue.get("pull_request")
        is_pr = isinstance(pr_obj, dict)
        merged_at = str(pr_obj.get("merged_at") or "") if is_pr else ""
        raw_state = str(src_issue.get("state") or "open").strip().lower()
        norm_state = "merged" if (is_pr and merged_at) else raw_state
        user_obj = src_issue.get("user") if isinstance(src_issue.get("user"), dict) else {}
        actor_obj = ev.get("actor") if isinstance(ev.get("actor"), dict) else {}
        seen[dedup_key] = {
            "repo": src_repo,
            "number": src_num,
            "kind": "pr" if is_pr else "issue",
            "title": str(src_issue.get("title") or "").strip(),
            "state": norm_state,
            "draft": bool(src_issue.get("draft", False)),
            "author": str(user_obj.get("login") or "").strip(),
            "url": str(src_issue.get("html_url") or "").strip(),
            "actor": str(actor_obj.get("login") or "").strip(),
            "created_at": str(ev.get("created_at") or "").strip(),
            "merged_at": merged_at,
            "is_external": src_repo.lower() != cur_low,
        }
    return list(seen.values())


def _batch_reconcile_open_prs_graphql(
    client: GitHubClient,
    repo: str,
    pr_numbers: list[int],
) -> dict[int, dict[str, Any]] | None:
    """Batch-check state/mergedAt/updatedAt of up to 50 PRs in a single GitHub GraphQL call."""
    if not getattr(client, "has_token", False) or not hasattr(client, "graphql") or not pr_numbers or not is_valid_repo_slug(repo):
        return None
    owner, name = repo.split("/", 1)
    safe_nums = [int(n) for n in pr_numbers[:50] if int(n) > 0]
    if not safe_nums:
        return {}
    aliases = "\n".join(
        f"  p{idx}: pullRequest(number: {num}) {{ number state mergedAt updatedAt isDraft }}"
        for idx, num in enumerate(safe_nums)
    )
    query = (
        "query($owner: String!, $name: String!) {\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"{aliases}\n"
        "  }\n"
        "}"
    )
    data = client.graphql(query, {"owner": owner, "name": name})
    if not isinstance(data, dict):
        return None
    repo_data = data.get("repository")
    if not isinstance(repo_data, dict):
        return None
    out: dict[int, dict[str, Any]] = {}
    for idx, num in enumerate(safe_nums):
        node = repo_data.get(f"p{idx}")
        if not isinstance(node, dict):
            continue
        raw_state = str(node.get("state") or "").strip().lower()
        merged_at = str(node.get("mergedAt") or "").strip()
        norm_state = "merged" if (merged_at or raw_state == "merged") else raw_state
        out[num] = {
            "state": norm_state or "open",
            "merged_at": merged_at,
            "updated_at": str(node.get("updatedAt") or "").strip(),
            "draft": bool(node.get("isDraft", False)),
        }
    return out


def extract_patch_hunks(patch: str, max_hunks: int = 24) -> list[str]:
    """Extract base-file edited line ranges (e.g. ['35', '371-385']) from a unified diff patch."""
    if not patch:
        return []
    ranges: list[tuple[int, int]] = []
    cur_old_line: int | None = None
    cur_header_range: tuple[int, int] | None = None
    cur_changed: list[int] = []

    def _flush() -> None:
        if cur_changed:
            ranges.append((min(cur_changed), max(cur_changed)))
        elif cur_header_range is not None:
            ranges.append(cur_header_range)

    for line in patch.splitlines():
        m = _HUNK_HEADER_RE.match(line)
        if m:
            _flush()
            if len(ranges) >= max_hunks:
                break
            old_start = int(m.group(1))
            old_count = int(m.group(2)) if m.group(2) is not None else 1
            cur_old_line = old_start
            cur_header_range = (old_start, old_start + max(old_count - 1, 0))
            cur_changed = []
            continue
        if cur_old_line is None or not line:
            continue
        prefix = line[0]
        if prefix == " ":
            cur_old_line += 1
        elif prefix == "-":
            cur_changed.append(cur_old_line)
            cur_old_line += 1
        elif prefix == "+":
            cur_changed.append(cur_old_line)
        elif prefix == "\\":
            continue

    if len(ranges) < max_hunks:
        _flush()

    out: list[str] = []
    for lo, hi in ranges[:max_hunks]:
        out.append(str(lo) if lo == hi else f"{lo}-{hi}")
    return out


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


_URL_TOKEN_RE = re.compile(r"""https?://[^\s<>"'`\)\]]+""", re.IGNORECASE)


def extract_issue_refs(text: str, *, repo: str | None = None) -> tuple[set[int], set[int]]:
    """Return (closed_issue_numbers, mentioned_numbers) from PR/issue body or comment text.

    When ``repo`` (``owner/repo``) is provided, also extracts same-repo GitHub issue/PR URLs
    using strict ``urllib.parse.urlparse`` host validation.
    """
    if not text:
        return set(), set()
    closed = {int(m) for m in _CLOSES_RE.findall(text)}
    mentioned = {int(m) for m in _MENTION_NUM_RE.findall(text)}
    if repo and is_valid_repo_slug(repo):
        target_owner, target_name = repo.lower().split("/", 1)
        for raw_url in _URL_TOKEN_RE.findall(text):
            cleaned_url = raw_url.rstrip(".,;:!?")
            parsed = urlparse(cleaned_url)
            if parsed.scheme not in ("https", "http") or (parsed.hostname or "").lower() != "github.com":
                continue
            parts = [p for p in parsed.path.split("/") if p]
            if (
                len(parts) >= 4
                and parts[0].lower() == target_owner
                and parts[1].lower() == target_name
                and parts[2].lower() in ("issues", "pull")
                and parts[3].isdigit()
            ):
                mentioned.add(int(parts[3]))
    mentioned -= closed
    return closed, mentioned


def extract_mentioned_files(text: str) -> set[str]:
    """Return repository-like file paths referenced in issue/PR markdown text."""
    if not text:
        return set()
    cleaned = _URL_STRIP_RE.sub(" ", text)
    return {normalize_repo_path(m) for m in _FILE_MENTION_RE.findall(cleaned)}


def extract_mentioned_dirs(text: str) -> set[str]:
    """Return repository-like directory prefixes extracted from globs or directory paths."""
    if not text:
        return set()
    cleaned = _URL_STRIP_RE.sub(" ", text)
    mentioned_files = extract_mentioned_files(text)
    dirs: set[str] = set()
    for raw in _GLOB_OR_DIR_RE.findall(cleaned):
        has_trailing_slash = raw.endswith("/")
        has_glob = "*" in raw
        trimmed = raw.rstrip("/")
        if has_glob:
            # Strip glob segment(s) from the first segment containing '*'
            parts = [p for p in trimmed.split("/") if p]
            prefix_parts: list[str] = []
            for seg in parts:
                if "*" in seg:
                    break
                prefix_parts.append(seg)
            if not prefix_parts:
                continue
            cand = normalize_repo_path("/".join(prefix_parts)).rstrip("/")
        else:
            cand = normalize_repo_path(trimmed).rstrip("/")
            if not cand or cand in mentioned_files:
                continue
            # Skip single-file mentions with extensions unless explicitly written with a trailing slash
            last_seg = cand.rsplit("/", 1)[-1]
            if "." in last_seg and not has_trailing_slash and not last_seg.startswith("."):
                continue
            parts = cand.split("/")
            # Require either explicit trailing slash, >=3 path segments, or a known repo root directory
            if not has_trailing_slash and len(parts) < 3 and parts[0].lower() not in _KNOWN_ROOT_DIRS:
                continue
        if cand and not cand.startswith(".."):
            dirs.add(cand)
    return dirs


_TRANSIENT_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_DELAY_SECONDS = 30.0


def _retry_delay_seconds(
    attempt: int, base_delay: float, retry_after: str | None = None
) -> float:
    if retry_after:
        try:
            parsed = float(retry_after.strip())
            if parsed >= 0:
                return min(parsed, _MAX_RETRY_DELAY_SECONDS)
        except ValueError:
            pass
    return min(float(base_delay) * (2**attempt), _MAX_RETRY_DELAY_SECONDS)


class GitHubClient:
    """Minimal, timeout-bounded GitHub REST v3 client with transient 5xx retry backoff."""

    def __init__(
        self,
        token: str = "",
        timeout: float = 20.0,
        *,
        max_retries: int = 3,
        backoff_seconds: float = 1.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.has_token = bool(token)
        self._max_retries = max(0, int(max_retries))
        self._backoff_seconds = max(0.0, float(backoff_seconds))
        self._sleep_fn = sleep_fn
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "contribeross/0.2.0",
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
        self.close()

    def close(self) -> None:
        self._client.close()

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        attempts = self._max_retries + 1
        for attempt in range(attempts):
            try:
                resp = self._client.get(path, params=params)
            except httpx.TransportError:
                if attempt < attempts - 1:
                    self._sleep_fn(_retry_delay_seconds(attempt, self._backoff_seconds))
                    continue
                raise
            if resp.status_code == 404:
                return None
            if resp.status_code in _TRANSIENT_HTTP_STATUS and attempt < attempts - 1:
                self._sleep_fn(
                    _retry_delay_seconds(
                        attempt, self._backoff_seconds, resp.headers.get("Retry-After")
                    )
                )
                continue
            resp.raise_for_status()
            return resp.json()
        return None

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Execute a GitHub GraphQL v4 query (requires auth token; returns None if unavailable)."""
        if not self.has_token:
            return None
        attempts = self._max_retries + 1
        for attempt in range(attempts):
            try:
                resp = self._client.post(
                    "/graphql", json={"query": query, "variables": variables or {}}
                )
                if resp.status_code in _TRANSIENT_HTTP_STATUS and attempt < attempts - 1:
                    self._sleep_fn(
                        _retry_delay_seconds(
                            attempt, self._backoff_seconds, resp.headers.get("Retry-After")
                        )
                    )
                    continue
                if resp.status_code != 200:
                    return None
                payload = resp.json()
                if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                    return payload["data"]
                return None
            except httpx.TransportError:
                if attempt < attempts - 1:
                    self._sleep_fn(_retry_delay_seconds(attempt, self._backoff_seconds))
                    continue
                return None
            except (httpx.HTTPError, ValueError):
                return None
        return None

    def get_text_file(self, repo: str, file_path: str) -> str:
        data = self.get_json(f"/repos/{repo}/contents/{file_path}")
        if not isinstance(data, dict) or "content" not in data:
            return ""
        try:
            raw = base64.b64decode(data["content"])
        except (ValueError, TypeError):
            return ""
        return raw.decode("utf-8", errors="ignore")


def _ingest_remote_governance_roles(client: GitHubClient, repo: str, graph: ContriberossGraph) -> int:
    """Fetch remote governance docs (`GOVERNANCE.md`, `MAINTAINERS.md`, etc.) into `GOVERNS` edges."""
    if not hasattr(client, "get_text_file"):
        return 0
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
    return roles_added


def _ingest_remote_governance(client: GitHubClient, repo: str, graph: ContriberossGraph) -> int:
    """Fallback governance & CODEOWNERS fetch over GitHub API when no local repo is provided."""
    roles_added = _ingest_remote_governance_roles(client, repo, graph)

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
    incremental: bool = False,
) -> dict[str, Any]:
    """Ingest a GitHub repository (plus optional local checkout) into a Relate `.rl` graph.

    When `incremental=True` and the graph already has an `ingested_at` watermark for `repo`,
    only issues/PRs updated since that watermark (plus previously-open PRs that may have merged
    or closed) are re-fetched, skipping `/files` and `/reviews` calls for unchanged PRs.
    """
    if not is_valid_repo_slug(repo):
        raise ValueError(f"Invalid GitHub repository slug {repo!r}; expected 'owner/repo'.")
    graph.ensure_schema()
    prev_ingested_at = ""
    existing_prs: dict[int, dict[str, str]] = {}
    existing_issue_nums: set[int] = set()
    if incremental:
        ts_rows = graph.execute(
            "MATCH (r:Repo {full_name: $repo}) RETURN coalesce(r.ingested_at, '') AS ts LIMIT 1",
            {"repo": repo},
        )
        if ts_rows:
            prev_ingested_at = str(ts_rows[0].get("ts") or "")
        for row in graph.execute(
            "MATCH (p:PullRequest {repo: $repo}) RETURN p.number AS n, coalesce(p.state, '') AS s, "
            "coalesce(p.updated_at, '') AS u, coalesce(p.head_ref, '') AS h",
            {"repo": repo},
        ):
            if row.get("n") is not None:
                existing_prs[int(row["n"])] = {
                    "state": str(row.get("s") or ""),
                    "updated_at": str(row.get("u") or ""),
                    "head_ref": str(row.get("h") or ""),
                }
        for row in graph.execute(
            "MATCH (i:Issue {repo: $repo}) RETURN i.number AS n",
            {"repo": repo},
        ):
            if row.get("n") is not None:
                existing_issue_nums.add(int(row["n"]))

    is_delta = bool(incremental and prev_ingested_at)
    summary: dict[str, Any] = {
        "repo": repo,
        "prs": 0,
        "issues": 0,
        "reviews": 0,
        "external_refs": 0,
        "reconciled_prs": 0,
        "incremental": is_delta,
        "skipped_unchanged_prs": 0,
    }
    ingested_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if local_repo is not None:
        summary["local"] = scan_local_repo(
            local_repo,
            repo,
            graph,
            focus_prefixes=focus_prefixes,
        )

    resolved_token = resolve_github_token(token)
    backfill_only = bool(is_delta and max_prs == 0 and max_issues == 0 and (extra_prs or extra_issues))
    effective_ingested_at = prev_ingested_at if backfill_only else ingested_at
    with GitHubClient(token=resolved_token) as client:
        if backfill_only:
            default_branch = "main"
            repo_desc = ""
            repo_url = f"https://github.com/{repo}"
        else:
            meta = client.get_json(f"/repos/{repo}")
            default_branch = str(meta.get("default_branch") or "main") if isinstance(meta, dict) else "main"
            repo_desc = str(meta.get("description") or "") if isinstance(meta, dict) else ""
            repo_url = str(meta.get("html_url") or f"https://github.com/{repo}") if isinstance(meta, dict) else ""
            graph.upsert_repo(
                repo,
                description=repo_desc,
                default_branch=default_branch,
                url=repo_url,
                ingested_at=effective_ingested_at,
            )

        # 1. Fetch Issues (excluding PRs)
        issues_by_num: dict[int, dict[str, Any]] = {}
        if max_issues > 0:
            issue_params: dict[str, Any] = {
                "state": "all",
                "sort": "updated",
                "direction": "desc",
                "per_page": min(100, max_issues * 2),
            }
            if is_delta and existing_issue_nums:
                issue_params["since"] = prev_ingested_at
            raw_issues = client.get_json(
                f"/repos/{repo}/issues",
                params=issue_params,
            )
            if isinstance(raw_issues, list):
                for item in raw_issues:
                    if "pull_request" in item:
                        continue
                    issues_by_num[int(item["number"])] = item
                    if len(issues_by_num) >= max_issues:
                        break

        extra_issue_set = {int(n) for n in (extra_issues or [])}
        for num in extra_issue_set:
            if num not in issues_by_num:
                item = client.get_json(f"/repos/{repo}/issues/{num}")
                if isinstance(item, dict) and "pull_request" not in item:
                    issues_by_num[num] = item

        # Discover same-repo parent/epic issues referenced via `Part of #N` or GitHub Sub-Issues API
        # and fetch missing parent epics so their staffing/priority/deprecation health is visible in preflight.
        parent_epic_links: list[tuple[str, list[int]]] = []
        ordered_parent_candidates: list[int] = []
        seen_parent_candidates: set[int] = set()
        # Prioritize explicitly requested target issues (`extra_issue_set`) before bulk-fetched issues
        ordered_issue_nums = [n for n in issues_by_num if n in extra_issue_set] + [
            n for n in issues_by_num if n not in extra_issue_set
        ]
        for num in ordered_issue_nums:
            item = issues_by_num[num]
            p_refs = extract_parent_epic_refs(
                str(item.get("body") or ""),
                repo,
                parent_issue_url=str(item.get("parent_issue_url") or ""),
                self_number=num,
            )
            if p_refs:
                parent_epic_links.append((f"{repo}#{num}", p_refs))
                for pnum in p_refs:
                    if pnum not in seen_parent_candidates:
                        seen_parent_candidates.add(pnum)
                        ordered_parent_candidates.append(pnum)

        parent_epic_set: set[int] = set(ordered_parent_candidates)
        parent_fetches = 0
        for pnum in ordered_parent_candidates:
            if pnum in issues_by_num:
                continue
            if parent_fetches >= 10:
                break
            p_item = client.get_json(f"/repos/{repo}/issues/{pnum}")
            parent_fetches += 1
            if isinstance(p_item, dict) and "pull_request" not in p_item:
                issues_by_num[pnum] = p_item

        issue_refs_pending: list[tuple[str, set[int]]] = []
        same_repo_timeline_refs: list[tuple[str, dict[str, Any]]] = []
        gov_rows = graph.execute(
            "MATCH (p:Person)-[:GOVERNS]->(:Repo {full_name: $repo}) RETURN p.login AS login",
            {"repo": repo},
        )
        if not gov_rows and not is_delta and local_repo is None and not backfill_only and hasattr(client, "get_text_file"):
            summary["remote_governance_roles"] = _ingest_remote_governance_roles(client, repo, graph)
            gov_rows = graph.execute(
                "MATCH (p:Person)-[:GOVERNS]->(:Repo {full_name: $repo}) RETURN p.login AS login",
                {"repo": repo},
            )
        gov_logins = {str(r["login"]).strip().lower() for r in gov_rows if r.get("login")}
        comment_fetches = 0
        timeline_fetches = 0
        for num, item in issues_by_num.items():
            body = str(item.get("body") or "")
            title = str(item.get("title") or "")
            user = item.get("user") or {}
            author_login = str(user.get("login") or "")
            author_assoc = str(item.get("author_association") or "")
            comment_count = int(item.get("comments") or 0)
            comment_texts: list[str] = []
            comments_list: list[dict[str, Any]] = []
            is_open_issue = str(item.get("state") or "").lower() == "open"
            should_fetch_comments = comment_count > 0 and (
                num in extra_issue_set
                or num in parent_epic_set
                or (is_open_issue and comment_fetches < 15)
            )
            if should_fetch_comments:
                comments = client.get_json(f"/repos/{repo}/issues/{num}/comments", params={"per_page": 15})
                comment_fetches += 1
                if isinstance(comments, list):
                    comments_list = [cm for cm in comments if isinstance(cm, dict)]
                    for cm in comments_list:
                        if cm.get("body"):
                            comment_texts.append(str(cm["body"]))
            labels = [str(lbl.get("name", "")) for lbl in (item.get("labels") or []) if isinstance(lbl, dict)]
            claim_signals = extract_claim_signals(
                comments_list,
                issue_body=body,
                issue_author=author_login,
            )
            deprecation_signals = extract_deprecation_signals(
                comments_list,
                governance_logins=gov_logins,
            )
            epic_health_signals = extract_epic_health_signals(
                comments_list,
                issue_body=body,
                issue_title=title,
                issue_labels=labels,
                issue_author=author_login,
                issue_author_association=author_assoc,
                governance_logins=gov_logins,
            )
            combined_text = "\n\n".join([body, *comment_texts]) if comment_texts else body
            mentioned_dirs = sorted(extract_mentioned_dirs(combined_text))
            assignees = [
                str(a.get("login") or "")
                for a in (item.get("assignees") or [])
                if isinstance(a, dict) and a.get("login")
            ]
            graph.upsert_issue(
                repo=repo,
                number=num,
                title=title,
                state=str(item.get("state") or "open"),
                body=combined_text,
                labels=labels,
                url=str(item.get("html_url") or ""),
                created_at=str(item.get("created_at") or ""),
                updated_at=str(item.get("updated_at") or ""),
                author=author_login,
                author_association=author_assoc,
                assignees=assignees,
                comment_count=comment_count,
                claim_signals=claim_signals,
                deprecation_signals=deprecation_signals,
                epic_health_signals=epic_health_signals,
                mentioned_dirs=mentioned_dirs,
            )
            issue_key = f"{repo}#{num}"
            closed_refs, mention_refs = extract_issue_refs(combined_text, repo=repo)
            issue_refs_pending.append((issue_key, (closed_refs | mention_refs) - {num}))
            for fp in extract_mentioned_files(combined_text):
                lang, cat = classify_file(fp)
                graph.upsert_file(fp, language=lang, category=cat)
                graph.link_issue_mentions_file(issue_key, fp)
            for dp in mentioned_dirs:
                graph.link_issue_mentions_dir(issue_key, dp)

            should_fetch_timeline = num in extra_issue_set or (is_open_issue and timeline_fetches < 15)
            if should_fetch_timeline:
                timeline_events = client.get_json(f"/repos/{repo}/issues/{num}/timeline", params={"per_page": 50})
                timeline_fetches += 1
                for xref in extract_timeline_cross_refs(timeline_events, repo):
                    if xref["is_external"]:
                        ext_key = graph.upsert_external_ref(
                            repo=xref["repo"],
                            number=xref["number"],
                            kind=xref["kind"],
                            title=xref["title"],
                            state=xref["state"],
                            draft=xref["draft"],
                            author=xref["author"],
                            url=xref["url"],
                            referenced_at=xref["created_at"],
                        )
                        if ext_key:
                            graph.link_external_cross_ref(
                                ext_key,
                                issue_key,
                                target_label="Issue",
                                actor=xref["actor"],
                                created_at=xref["created_at"],
                            )
                            summary["external_refs"] += 1
                    else:
                        same_repo_timeline_refs.append((issue_key, xref))
            summary["issues"] += 1

        # 2. Fetch Pull Requests (open prioritized with multi-page pagination, then recent merged/closed)
        prs_by_num: dict[int, dict[str, Any]] = {}
        open_prs_truncated = False
        live_open_nums: set[int] = set()
        if max_prs > 0:
            page = 1
            while len(prs_by_num) < max_prs:
                remaining = max_prs - len(prs_by_num)
                page_size = min(100, remaining)
                req_params: dict[str, Any] = {
                    "state": "open",
                    "sort": "updated",
                    "direction": "desc",
                    "per_page": page_size,
                }
                if page > 1:
                    req_params["page"] = page
                open_prs = client.get_json(f"/repos/{repo}/pulls", params=req_params)
                if not isinstance(open_prs, list) or not open_prs:
                    break
                for pr in open_prs:
                    pnum = int(pr["number"])
                    live_open_nums.add(pnum)
                    prs_by_num[pnum] = pr
                    if len(prs_by_num) >= max_prs:
                        break
                if len(open_prs) < page_size:
                    break
                if len(prs_by_num) >= max_prs:
                    open_prs_truncated = True
                    break
                page += 1

        if not backfill_only and max_prs > 0:
            graph.execute(
                "MATCH (r:Repo {full_name: $repo}) SET r.open_prs_truncated = $trunc",
                {"repo": repo, "trunc": bool(open_prs_truncated)},
            )

        # Fetch recently closed/merged PRs:
        # - On cold/untruncated runs: fills remaining budget up to max_prs.
        # - On delta runs even when open_prs_truncated=True: checks recently updated closed/merged PRs
        #   since prev_ingested_at (1 REST call) so fresh merges update cached open PRs & feed merge-lag radar.
        if max_prs > 0 and (len(prs_by_num) < max_prs or is_delta):
            closed_budget = (max_prs - len(prs_by_num)) if len(prs_by_num) < max_prs else min(30, max_prs)
            closed_prs = client.get_json(
                f"/repos/{repo}/pulls",
                params={
                    "state": "closed",
                    "sort": "updated",
                    "direction": "desc",
                    "per_page": min(100, closed_budget),
                },
            )
            if isinstance(closed_prs, list):
                added_closed = 0
                for pr in closed_prs:
                    pr_upd = str(pr.get("updated_at") or "")
                    if is_delta and pr_upd and pr_upd < prev_ingested_at:
                        break
                    pnum = int(pr["number"])
                    if pnum not in prs_by_num:
                        prs_by_num[pnum] = pr
                        added_closed += 1
                    if added_closed >= closed_budget:
                        break

        # Reconcile previously-open PRs that disappeared from live_open_nums (merged or closed since last ingest).
        # Runs EVEN when open_prs_truncated=True so merged PRs never stay zombie 'open' on high-velocity repos.
        reconcile_nums: list[int] = []
        if is_delta and not backfill_only:
            stale_candidates = [
                (prev_meta.get("updated_at", ""), prev_num)
                for prev_num, prev_meta in existing_prs.items()
                if prev_meta["state"] == "open" and prev_num not in live_open_nums and prev_num not in prs_by_num
            ]
            # Check oldest-updated cached open PRs first (most likely to have merged/closed)
            stale_candidates.sort(key=lambda pair: (pair[0], pair[1]))
            reconcile_nums = [num for _upd, num in stale_candidates]

        rest_reconcile_nums: list[int] = []
        if reconcile_nums:
            gql_states = _batch_reconcile_open_prs_graphql(client, repo, reconcile_nums)
            if gql_states is not None:
                for num, info in gql_states.items():
                    if info["state"] != "open":
                        graph.execute(
                            """
                            MATCH (p:PullRequest {key: $key})
                            SET p.state = $state,
                                p.merged_at = CASE WHEN $merged_at <> '' THEN $merged_at ELSE coalesce(p.merged_at, '') END,
                                p.updated_at = CASE WHEN $updated_at <> '' THEN $updated_at ELSE coalesce(p.updated_at, '') END,
                                p.draft = $draft
                            """,
                            {
                                "key": f"{repo}#{num}",
                                "state": info["state"],
                                "merged_at": info["merged_at"],
                                "updated_at": info["updated_at"],
                                "draft": bool(info["draft"]),
                            },
                        )
                        summary["reconciled_prs"] += 1
            else:
                rest_reconcile_nums = reconcile_nums[:25]

        extra_pr_set = {int(n) for n in (extra_prs or [])}
        # Always pull open same-repo PRs cross-referenced in an issue's timeline (e.g. #28528 on #28527)
        # even during targeted issue backfill or when open-PR pagination is truncated.
        timeline_open_pr_nums = [
            int(xref["number"])
            for _ikey, xref in same_repo_timeline_refs
            if xref.get("kind") == "pr" and str(xref.get("state") or "").lower() == "open"
        ][:15]
        extra_pr_set.update(timeline_open_pr_nums)
        for num in [*extra_pr_set, *rest_reconcile_nums]:
            if num not in prs_by_num:
                pr = client.get_json(f"/repos/{repo}/pulls/{num}")
                if isinstance(pr, dict) and "number" in pr:
                    prs_by_num[num] = pr
                    if num in rest_reconcile_nums:
                        pr_state = "merged" if pr.get("merged_at") else str(pr.get("state") or "open").lower()
                        if pr_state != "open":
                            summary["reconciled_prs"] += 1

        pr_refs_pending: list[tuple[str, set[int], set[int]]] = []
        prs_to_fetch: list[tuple[int, dict[str, Any], dict[str, str] | None]] = []
        for num, pr in prs_by_num.items():
            cur_upd = str(pr.get("updated_at") or "")
            cur_state = "merged" if pr.get("merged_at") else str(pr.get("state") or "open").lower()
            head_obj_peek = pr.get("head")
            cur_head_ref = str(head_obj_peek.get("ref") or "") if isinstance(head_obj_peek, dict) else ""
            prev_meta = existing_prs.get(num)
            if (
                is_delta
                and prev_meta is not None
                and num not in extra_pr_set
                and prev_meta["updated_at"] == cur_upd
                and prev_meta["state"] == cur_state
                and (prev_meta["head_ref"] != "" or not cur_head_ref)
            ):
                summary["skipped_unchanged_prs"] += 1
                continue
            prs_to_fetch.append((num, pr, prev_meta))

        def _fetch_pr_details(pr_num: int) -> tuple[Any, Any]:
            files_data = client.get_json(f"/repos/{repo}/pulls/{pr_num}/files", params={"per_page": 100})
            reviews_data = client.get_json(f"/repos/{repo}/pulls/{pr_num}/reviews", params={"per_page": 100})
            return files_data, reviews_data

        fetched_details: dict[int, tuple[Any, Any]] = {}
        if len(prs_to_fetch) > 1:
            with ThreadPoolExecutor(max_workers=min(6, len(prs_to_fetch))) as pool:
                futs = [(num, pool.submit(_fetch_pr_details, num)) for num, _pr, _pm in prs_to_fetch]
                for num, fut in futs:
                    fetched_details[num] = fut.result()
        elif len(prs_to_fetch) == 1:
            only_num = prs_to_fetch[0][0]
            fetched_details[only_num] = _fetch_pr_details(only_num)

        for num, pr, prev_meta in prs_to_fetch:
            body = str(pr.get("body") or "")
            user = pr.get("user") or {}
            labels = [str(lbl.get("name", "")) for lbl in (pr.get("labels") or []) if isinstance(lbl, dict)]
            pr_files, reviews = fetched_details.get(num, (None, None))
            file_paths: list[str] = []
            file_entries: list[dict[str, Any]] = []
            if isinstance(pr_files, list):
                for f_item in pr_files:
                    if isinstance(f_item, dict) and f_item.get("filename"):
                        file_paths.append(str(f_item["filename"]))
                        file_entries.append(f_item)

            base_obj = pr.get("base")
            base_ref = str(base_obj.get("ref") or "") if isinstance(base_obj, dict) else ""
            head_obj = pr.get("head")
            head_ref = str(head_obj.get("ref") or "") if isinstance(head_obj, dict) else ""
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
                base_ref=base_ref,
                head_ref=head_ref,
                files=file_paths,
            )
            pr_key = f"{repo}#{num}"
            if prev_meta is not None:
                graph.execute(
                    "MATCH (p:PullRequest {key: $pk})-[r:TOUCHES]->() DELETE r",
                    {"pk": pr_key},
                )
            for f_item in file_entries:
                fp = str(f_item["filename"])
                lang, cat = classify_file(fp)
                graph.upsert_file(fp, language=lang, category=cat)
                hunks = extract_patch_hunks(str(f_item.get("patch") or ""))
                graph.link_pr_touches(
                    pr_key,
                    fp,
                    additions=int(f_item.get("additions") or 0),
                    deletions=int(f_item.get("deletions") or 0),
                    status=str(f_item.get("status") or "modified"),
                    hunks=hunks,
                )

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

            closed_refs, mention_refs = extract_issue_refs(body, repo=repo)
            pr_refs_pending.append((pr_key, closed_refs, mention_refs))
            summary["prs"] += 1

        # 3. Link cross-references after all Issues & PRs exist (including previously ingested nodes)
        all_issue_nums = existing_issue_nums | set(issues_by_num.keys())
        all_pr_nums = set(existing_prs.keys()) | set(prs_by_num.keys())
        for issue_key, refs in issue_refs_pending:
            for ref_num in refs:
                target_key = f"{repo}#{ref_num}"
                if ref_num in all_issue_nums:
                    graph.link_issue_mentions_issue(issue_key, target_key)
                elif ref_num in all_pr_nums:
                    graph.link_issue_mentions_pr(issue_key, target_key)

        for child_key, parent_nums in parent_epic_links:
            for pnum in parent_nums:
                if pnum in all_issue_nums:
                    graph.link_issue_part_of(child_key, f"{repo}#{pnum}")

        for issue_key, xref in same_repo_timeline_refs:
            src_kind = str(xref.get("kind") or "")
            src_num = int(xref["number"])
            src_key = f"{repo}#{src_num}"
            if src_kind == "pr":
                src_state = str(xref.get("state") or "open").lower()
                if src_num not in all_pr_nums:
                    graph.upsert_pr(
                        repo=repo,
                        number=src_num,
                        title=str(xref.get("title") or ""),
                        state=src_state,
                        url=str(xref.get("url") or ""),
                        created_at=str(xref.get("created_at") or ""),
                        updated_at=str(xref.get("created_at") or ""),
                        merged_at=str(xref.get("merged_at") or "") or (str(xref.get("created_at") or "") if src_state == "merged" else ""),
                        author=str(xref.get("author") or ""),
                        draft=bool(xref.get("draft", False)),
                    )
                    all_pr_nums.add(src_num)
                graph.link_pr_issue(src_key, issue_key, rel_type="MENTIONS")
                if src_state == "merged":
                    graph.link_issue_partially_addressed_by(
                        issue_key,
                        src_key,
                        actor=str(xref.get("actor") or ""),
                        referenced_at=str(xref.get("created_at") or ""),
                    )
            elif src_kind == "issue" and src_num in all_issue_nums:
                graph.link_issue_mentions_issue(src_key, issue_key)

        for pr_key, closed_refs, mention_refs in pr_refs_pending:
            for ref_num in closed_refs:
                target_key = f"{repo}#{ref_num}"
                if ref_num in all_issue_nums:
                    graph.link_pr_issue(pr_key, target_key, rel_type="CLOSES")
            for ref_num in mention_refs:
                target_key = f"{repo}#{ref_num}"
                if ref_num in all_issue_nums:
                    graph.link_pr_issue(pr_key, target_key, rel_type="MENTIONS")
                elif ref_num in all_pr_nums:
                    graph.link_pr_mentions_pr(pr_key, target_key)

        # 4. If no local checkout was given, pull governance/CODEOWNERS/workflows remotely (skip on delta if already populated)
        if local_repo is None and not backfill_only:
            has_remote_gov = False
            if is_delta:
                wf_rows = graph.execute("MATCH (w:Workflow) RETURN count(w) AS c")
                gov_rows = graph.execute(
                    "MATCH (:Person)-[r:GOVERNS]->(:Repo {full_name: $repo}) RETURN count(r) AS c",
                    {"repo": repo},
                )
                has_remote_gov = bool(
                    (wf_rows and int(wf_rows[0].get("c") or 0) > 0)
                    or (gov_rows and int(gov_rows[0].get("c") or 0) > 0)
                )
            if not has_remote_gov:
                summary["remote_governance_roles"] = _ingest_remote_governance(client, repo, graph)

    summary["graph_stats"] = graph.stats()
    return summary
