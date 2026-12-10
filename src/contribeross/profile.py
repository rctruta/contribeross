"""Cross-repo Contributor Graph Portfolio ingestor & Relate query engine.

Ingests a developer's verified public GitHub contributions across repositories
(upstream merged/open PRs, upstream issues, real code reviewers + governance roles,
and flagship own repositories with first-commit lineage) into a single portable
Relate `.rl` graph — ready for hiring managers, portfolio badges, or coding agents.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from pydantic import BaseModel, Field

from contribeross.github_ingest import GitHubClient, resolve_github_token
from contribeross.graph import ContriberossGraph, is_valid_repo_slug, sanitize_http_url
from contribeross.local_scanner import parse_governance_markdown
from contribeross.preflight import SubgraphPayload, _is_bot_login

_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_FROM_API_URL_RE = re.compile(r"/repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$")
_FLAGSHIP_TOPICS = frozenset({"portfolio", "mcp", "pypi", "npm", "relate", "neo4j", "ai-security", "crate", "cli"})
_PACKAGE_TOPICS = frozenset({"mcp", "pypi", "npm", "relate", "neo4j", "crate", "ai-security"})


class PortfolioRepoSummary(BaseModel):
    full_name: str
    url: str = ""
    description: str = ""
    language: str = ""
    stars: int = 0
    external: bool = False
    created_at: str = ""
    first_activity: str = ""
    last_activity: str = ""
    first_commit_at: str = ""
    commit_count: int = 0
    topics: list[str] = Field(default_factory=list)
    merged_prs: int = 0
    open_prs: int = 0
    closed_prs: int = 0
    issues_authored: int = 0
    prs: list[dict[str, Any]] = Field(default_factory=list)
    issues: list[dict[str, Any]] = Field(default_factory=list)


class PortfolioReviewer(BaseModel):
    login: str
    name: str = ""
    url: str = ""
    governance_role: str = ""
    github_association: str = ""
    hidden_governance_role: bool = False
    prs_reviewed: int = 0
    approvals: int = 0
    repos: list[str] = Field(default_factory=list)


class PortfolioProfileReport(BaseModel):
    login: str
    found: bool = True
    name: str = ""
    bio: str = ""
    url: str = ""
    generated_at: str = ""
    elapsed_ms: float = 0.0
    earliest_activity: str = ""
    latest_activity: str = ""
    totals: dict[str, int] = Field(default_factory=dict)
    languages: dict[str, int] = Field(default_factory=dict)
    external_repos: list[PortfolioRepoSummary] = Field(default_factory=list)
    own_repos: list[PortfolioRepoSummary] = Field(default_factory=list)
    reviewers: list[PortfolioReviewer] = Field(default_factory=list)
    subgraph: SubgraphPayload = Field(default_factory=SubgraphPayload)


def validate_github_login(login: str) -> str:
    """Normalize and validate a GitHub handle."""
    cleaned = login.strip().lstrip("@")
    if not _LOGIN_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid GitHub username: {login!r}")
    return cleaned


def _repo_from_item(item: dict[str, Any]) -> str:
    repo_url = str(item.get("repository_url") or "")
    m = _REPO_FROM_API_URL_RE.search(repo_url)
    if m and is_valid_repo_slug(m.group(1)):
        return m.group(1)
    return ""


def _local_git_lineage(repo_dir: Path) -> tuple[str, str, str, int]:
    """Return (repo_slug_hint, first_commit_iso, last_commit_iso, commit_count) for a local git repo."""
    if not (repo_dir / ".git").exists():
        return "", "", "", 0
    try:
        rem = subprocess.run(
            ["git", "-C", str(repo_dir), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        remote_url = rem.stdout.strip()
        slug = ""
        m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", remote_url)
        if m and is_valid_repo_slug(m.group(1)):
            slug = m.group(1)

        cnt = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-list", "--count", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        commit_count = int(cnt.stdout.strip()) if cnt.returncode == 0 and cnt.stdout.strip().isdigit() else 0

        first = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "--reverse", "--format=%aI", "-n", "1"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        first_iso = first.stdout.strip() if first.returncode == 0 else ""

        last = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "--format=%aI", "-n", "1"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        last_iso = last.stdout.strip() if last.returncode == 0 else ""
        return slug, first_iso, last_iso, commit_count
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return "", "", "", 0


def _ingest_governance_only(client: GitHubClient, repo: str, graph: ContriberossGraph) -> int:
    roles_added = 0
    for gov_path in (
        "GOVERNANCE.md",
        "docs/source/contributor-guide/governance.md",
        "MAINTAINERS.md",
        "docs/GOVERNANCE.md",
    ):
        text = client.get_text_file(repo, gov_path)
        if text:
            for login, role, display_name in parse_governance_markdown(text):
                graph.link_governs(login, repo, role, gov_path, display_name=display_name)
                roles_added += 1
            break
    return roles_added


def ingest_contributor_profile(
    login: str,
    graph: ContriberossGraph,
    *,
    max_prs: int = 60,
    max_issues: int = 30,
    include_own_repos: bool = True,
    max_own_repos: int = 24,
    local_dirs: list[str | Path] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Ingest a GitHub user's cross-repo contributions into a single Relate `.rl` graph."""
    clean_login = validate_github_login(login)
    graph.ensure_schema()
    ingested_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    summary: dict[str, Any] = {
        "login": clean_login,
        "external_repos": 0,
        "own_repos": 0,
        "prs": 0,
        "issues": 0,
        "reviews": 0,
        "governance_roles": 0,
    }

    local_lineage: dict[str, tuple[str, str, int]] = {}
    for raw_dir in local_dirs or []:
        slug, first_iso, last_iso, ccount = _local_git_lineage(Path(raw_dir).expanduser().resolve())
        if slug:
            local_lineage[slug.lower()] = (first_iso, last_iso, ccount)

    resolved_token = resolve_github_token(token)
    with GitHubClient(token=resolved_token) as client:
        # 1. Profile metadata
        user_meta = client.get_json(f"/users/{clean_login}")
        if isinstance(user_meta, dict) and user_meta.get("login"):
            exact_login = str(user_meta["login"])
            graph.upsert_person(
                exact_login,
                name=str(user_meta.get("name") or ""),
                bio=str(user_meta.get("bio") or ""),
                url=str(user_meta.get("html_url") or f"https://github.com/{exact_login}"),
            )
        else:
            exact_login = clean_login
            graph.upsert_person(exact_login)

        repo_meta_cache: dict[str, dict[str, Any]] = {}
        external_prs_for_reviews: list[tuple[str, int, str]] = []

        # 2. Public PRs authored across GitHub: query EXTERNAL upstream PRs first
        #    so prolific own-repo PR activity never crowds out upstream OSS contributions!
        pr_items_merged: list[dict[str, Any]] = []
        seen_pr_keys: set[str] = set()
        pr_queries = [
            (f"author:{exact_login} type:pr is:public -user:{exact_login}", max_prs),
            (f"author:{exact_login} type:pr is:public user:{exact_login}", min(25, max_prs)),
        ]
        for q_str, q_cap in pr_queries:
            pr_search = client.get_json(
                "/search/issues",
                params={
                    "q": q_str,
                    "sort": "updated",
                    "order": "desc",
                    "per_page": min(100, max(1, q_cap)),
                },
            )
            batch = pr_search.get("items") if isinstance(pr_search, dict) else []
            if isinstance(batch, list):
                for it in batch[:q_cap]:
                    if not isinstance(it, dict):
                        continue
                    r_slug = _repo_from_item(it)
                    p_num = int(it.get("number") or 0)
                    pk = f"{r_slug}#{p_num}"
                    if r_slug and p_num > 0 and pk not in seen_pr_keys:
                        seen_pr_keys.add(pk)
                        pr_items_merged.append(it)

        for item in pr_items_merged:
            repo = _repo_from_item(item)
            if not repo:
                continue
            num = int(item.get("number") or 0)
            if num <= 0:
                continue
            pr_obj = item.get("pull_request") if isinstance(item.get("pull_request"), dict) else {}
            merged_at = str(pr_obj.get("merged_at") or "")
            state = "merged" if merged_at else str(item.get("state") or "open").lower()
            owner = repo.split("/", 1)[0]
            is_ext = owner.lower() != exact_login.lower()
            labels = [
                str(lbl.get("name", ""))
                for lbl in (item.get("labels") or [])
                if isinstance(lbl, dict)
            ]
            created_at = str(item.get("created_at") or "")
            updated_at = str(item.get("updated_at") or "")
            graph.upsert_repo(repo, ingested_at=ingested_at)
            graph.upsert_pr(
                repo=repo,
                number=num,
                title=str(item.get("title") or ""),
                state=state,
                body=str(item.get("body") or ""),
                labels=labels,
                url=str(item.get("html_url") or ""),
                created_at=created_at,
                updated_at=updated_at,
                merged_at=merged_at,
                author=exact_login,
                author_association=str(item.get("author_association") or ""),
                draft=bool(item.get("draft", False)),
            )
            pr_key = f"{repo}#{num}"
            graph.link_pr_in_repo(pr_key, repo)
            f_commit, _, c_count = local_lineage.get(repo.lower(), ("", "", 0))
            graph.link_contributed_to(
                exact_login,
                repo,
                external=is_ext,
                first_activity=created_at,
                last_activity=updated_at or created_at,
                first_commit_at=f_commit,
                commit_count=c_count,
            )
            repo_meta_cache.setdefault(repo, {"external": is_ext})
            if is_ext and state in ("merged", "open"):
                external_prs_for_reviews.append((repo, num, pr_key))
            summary["prs"] += 1

        # 3. Public Issues authored across external upstream repos first
        issue_search = client.get_json(
            "/search/issues",
            params={
                "q": f"author:{exact_login} type:issue is:public -user:{exact_login}",
                "sort": "updated",
                "order": "desc",
                "per_page": min(100, max(1, max_issues)),
            },
        )
        issue_items = issue_search.get("items") if isinstance(issue_search, dict) else []
        if isinstance(issue_items, list):
            for item in issue_items[:max_issues]:
                if not isinstance(item, dict) or "pull_request" in item:
                    continue
                repo = _repo_from_item(item)
                if not repo:
                    continue
                num = int(item.get("number") or 0)
                if num <= 0:
                    continue
                owner = repo.split("/", 1)[0]
                is_ext = owner.lower() != exact_login.lower()
                labels = [
                    str(lbl.get("name", ""))
                    for lbl in (item.get("labels") or [])
                    if isinstance(lbl, dict)
                ]
                created_at = str(item.get("created_at") or "")
                updated_at = str(item.get("updated_at") or "")
                graph.upsert_repo(repo, ingested_at=ingested_at)
                graph.upsert_issue(
                    repo=repo,
                    number=num,
                    title=str(item.get("title") or ""),
                    state=str(item.get("state") or "open"),
                    body=str(item.get("body") or ""),
                    labels=labels,
                    url=str(item.get("html_url") or ""),
                    created_at=created_at,
                    updated_at=updated_at,
                    author=exact_login,
                    author_association=str(item.get("author_association") or ""),
                    comment_count=int(item.get("comments") or 0),
                )
                issue_key = f"{repo}#{num}"
                graph.link_issue_in_repo(issue_key, repo)
                f_commit, _, c_count = local_lineage.get(repo.lower(), ("", "", 0))
                graph.link_contributed_to(
                    exact_login,
                    repo,
                    external=is_ext,
                    first_activity=created_at,
                    last_activity=updated_at or created_at,
                    first_commit_at=f_commit,
                    commit_count=c_count,
                )
                repo_meta_cache.setdefault(repo, {"external": is_ext})
                summary["issues"] += 1

        # 4. Own flagship public repositories (non-fork, non-archived)
        if include_own_repos:
            own_list = client.get_json(
                f"/users/{exact_login}/repos",
                params={"type": "owner", "sort": "pushed", "direction": "desc", "per_page": 100},
            )
            if isinstance(own_list, list):
                profile_readme_slug = f"{exact_login.lower()}/{exact_login.lower()}"
                kept = [
                    r
                    for r in own_list
                    if isinstance(r, dict)
                    and not r.get("fork")
                    and not r.get("archived")
                    and not r.get("private")
                    and r.get("full_name")
                    and str(r["full_name"]).lower() != profile_readme_slug
                ]

                def _own_rank(r: dict[str, Any]) -> tuple[int, int, str, int]:
                    tset = {str(t).lower() for t in (r.get("topics") or []) if t}
                    is_flagship = 1 if (tset & _FLAGSHIP_TOPICS) else 0
                    is_pkg = 1 if (tset & _PACKAGE_TOPICS) else 0
                    pushed = str(r.get("pushed_at") or "")
                    stars = int(r.get("stargazers_count") or 0)
                    return (is_flagship, is_pkg, pushed, stars)

                kept.sort(key=_own_rank, reverse=True)
                chosen: list[dict[str, Any]] = []
                seen_own: set[str] = set()
                for r in kept:
                    fn = str(r["full_name"])
                    if fn in repo_meta_cache or len(chosen) < max_own_repos:
                        if fn not in seen_own:
                            seen_own.add(fn)
                            chosen.append(r)
                for r in chosen:
                    fn = str(r["full_name"])
                    created_at = str(r.get("created_at") or "")
                    pushed_at = str(r.get("pushed_at") or "")
                    graph.upsert_repo(
                        fn,
                        description=str(r.get("description") or ""),
                        default_branch=str(r.get("default_branch") or "main"),
                        url=str(r.get("html_url") or ""),
                        ingested_at=ingested_at,
                        language=str(r.get("language") or ""),
                        stars=int(r.get("stargazers_count") or 0),
                        created_at=created_at,
                        topics=[str(t) for t in (r.get("topics") or []) if t],
                    )
                    f_commit, l_commit, c_count = local_lineage.get(fn.lower(), ("", "", 0))
                    graph.link_contributed_to(
                        exact_login,
                        fn,
                        external=False,
                        first_activity=f_commit or created_at,
                        last_activity=l_commit or pushed_at or created_at,
                        first_commit_at=f_commit or created_at,
                        commit_count=c_count,
                    )
                    repo_meta_cache[fn] = {"external": False, "fetched": True}

        # 5. Enrich upstream external repos with metadata + GOVERNANCE.md
        ext_repos = sorted(r for r, info in repo_meta_cache.items() if info.get("external"))
        for repo in ext_repos[:15]:
            rm = client.get_json(f"/repos/{repo}")
            if isinstance(rm, dict) and rm.get("full_name"):
                graph.upsert_repo(
                    repo,
                    description=str(rm.get("description") or ""),
                    default_branch=str(rm.get("default_branch") or "main"),
                    url=str(rm.get("html_url") or ""),
                    ingested_at=ingested_at,
                    language=str(rm.get("language") or ""),
                    stars=int(rm.get("stargazers_count") or 0),
                    created_at=str(rm.get("created_at") or ""),
                    topics=[str(t) for t in (rm.get("topics") or []) if t],
                )
            summary["governance_roles"] += _ingest_governance_only(client, repo, graph)

        # 6. Fetch real upstream reviewers on merged/open external PRs (top 20)
        for repo, num, pr_key in external_prs_for_reviews[:20]:
            reviews = client.get_json(f"/repos/{repo}/pulls/{num}/reviews", params={"per_page": 50})
            if not isinstance(reviews, list):
                continue
            for rev in reviews:
                if not isinstance(rev, dict):
                    continue
                rev_user = rev.get("user") or {}
                r_login = str(rev_user.get("login") or "").strip()
                if not r_login or r_login.lower() == exact_login.lower() or _is_bot_login(r_login):
                    continue
                graph.link_reviewed(
                    login=r_login,
                    pr_key=pr_key,
                    state=str(rev.get("state") or "COMMENTED"),
                    github_association=str(rev.get("author_association") or ""),
                    submitted_at=str(rev.get("submitted_at") or ""),
                )
                summary["reviews"] += 1

        summary["external_repos"] = len(ext_repos)
        summary["own_repos"] = sum(1 for info in repo_meta_cache.values() if not info.get("external"))

    summary["graph_stats"] = graph.stats()
    return summary


def build_portfolio_report(graph: ContriberossGraph, login: str = "") -> PortfolioProfileReport:
    """Query a Relate `.rl` graph and build a cross-repo Contributor Graph Portfolio report."""
    t0 = time.perf_counter()
    norm_login = login.strip().lstrip("@")

    # Auto-detect primary contributor when login is omitted
    if not norm_login:
        top = graph.execute(
            """
            MATCH (u:Person)-[:CONTRIBUTED_TO]->(r:Repo)
            RETURN u.login AS login, count(DISTINCT r) AS cnt
            ORDER BY cnt DESC, u.login ASC
            LIMIT 1
            """
        )
        if not top:
            top = graph.execute(
                """
                MATCH (u:Person)-[:AUTHORED]->(p:PullRequest)
                RETURN u.login AS login, count(DISTINCT p) AS cnt
                ORDER BY cnt DESC, u.login ASC
                LIMIT 1
                """
            )
        if top:
            norm_login = str(top[0]["login"])

    if not norm_login:
        return PortfolioProfileReport(login="", found=False, elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2))

    prows = graph.execute(
        """
        MATCH (u:Person)
        WHERE toLower(u.login) = toLower($login)
        RETURN u.login AS login, coalesce(u.name, '') AS name,
               coalesce(u.bio, '') AS bio, coalesce(u.url, '') AS url
        LIMIT 1
        """,
        {"login": norm_login},
    )
    if not prows:
        return PortfolioProfileReport(
            login=norm_login, found=False, elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2)
        )

    prow = prows[0]
    exact_login = str(prow["login"])
    person_url = sanitize_http_url(str(prow["url"] or "")) or f"https://github.com/{exact_login}"

    # 1. Repos linked via CONTRIBUTED_TO (fallback to authored PRs/issues if older single-repo .rl)
    repo_rows = graph.execute(
        """
        MATCH (u:Person {login: $login})-[c:CONTRIBUTED_TO]->(r:Repo)
        RETURN r.full_name AS full_name,
               coalesce(r.url, '') AS url,
               coalesce(r.description, '') AS description,
               coalesce(r.language, '') AS language,
               coalesce(r.stars, 0) AS stars,
               coalesce(r.created_at, '') AS created_at,
               coalesce(r.topics, []) AS topics,
               coalesce(c.external, false) AS external,
               coalesce(c.first_activity, '') AS first_activity,
               coalesce(c.last_activity, '') AS last_activity,
               coalesce(c.first_commit_at, '') AS first_commit_at,
               coalesce(c.commit_count, 0) AS commit_count
        """,
        {"login": exact_login},
    )

    repos_by_name: dict[str, PortfolioRepoSummary] = {}
    for rr in repo_rows:
        fn = str(rr["full_name"])
        repos_by_name[fn] = PortfolioRepoSummary(
            full_name=fn,
            url=sanitize_http_url(str(rr["url"] or "")) or f"https://github.com/{fn}",
            description=str(rr["description"] or ""),
            language=str(rr["language"] or ""),
            stars=int(rr["stars"] or 0),
            external=bool(rr["external"]),
            created_at=str(rr["created_at"] or ""),
            first_activity=str(rr["first_activity"] or ""),
            last_activity=str(rr["last_activity"] or ""),
            first_commit_at=str(rr["first_commit_at"] or ""),
            commit_count=int(rr["commit_count"] or 0),
            topics=[str(t) for t in (rr["topics"] or []) if t],
        )

    # 2. Authored PRs across all repos
    pr_rows = graph.execute(
        """
        MATCH (u:Person {login: $login})-[:AUTHORED]->(p:PullRequest)
        RETURN p.key AS key, p.repo AS repo, p.number AS number, p.title AS title,
               p.state AS state, coalesce(p.draft, false) AS draft,
               coalesce(p.url, '') AS url, coalesce(p.created_at, '') AS created_at,
               coalesce(p.merged_at, '') AS merged_at
        ORDER BY CASE WHEN p.state = 'merged' THEN 0 WHEN p.state = 'open' THEN 1 ELSE 2 END,
                 p.created_at DESC, p.number DESC
        """,
        {"login": exact_login},
    )
    all_dates: list[str] = []
    for pr in pr_rows:
        repo = str(pr["repo"] or "")
        if not repo:
            continue
        if repo not in repos_by_name:
            is_ext = repo.split("/", 1)[0].lower() != exact_login.lower()
            repos_by_name[repo] = PortfolioRepoSummary(
                full_name=repo,
                url=f"https://github.com/{repo}",
                external=is_ext,
            )
        rs = repos_by_name[repo]
        st = str(pr["state"] or "open").lower()
        if st == "merged":
            rs.merged_prs += 1
        elif st == "open":
            rs.open_prs += 1
        else:
            rs.closed_prs += 1
        c_at = str(pr["created_at"] or "")
        if c_at:
            all_dates.append(c_at)
            if not rs.first_activity or c_at < rs.first_activity:
                rs.first_activity = c_at
            if c_at > rs.last_activity:
                rs.last_activity = c_at
        rs.prs.append(
            {
                "key": str(pr["key"]),
                "repo": repo,
                "number": int(pr["number"]),
                "title": str(pr["title"] or ""),
                "state": st,
                "draft": bool(pr["draft"]),
                "url": sanitize_http_url(str(pr["url"] or "")),
                "created_at": c_at,
                "merged_at": str(pr["merged_at"] or ""),
            }
        )

    # 3. Authored Issues across all repos
    issue_rows = graph.execute(
        """
        MATCH (u:Person {login: $login})-[:AUTHORED]->(i:Issue)
        RETURN i.key AS key, i.repo AS repo, i.number AS number, i.title AS title,
               i.state AS state, coalesce(i.url, '') AS url,
               coalesce(i.created_at, '') AS created_at, coalesce(i.labels, []) AS labels
        ORDER BY i.created_at DESC, i.number DESC
        """,
        {"login": exact_login},
    )
    for ir in issue_rows:
        repo = str(ir["repo"] or "")
        if not repo:
            continue
        if repo not in repos_by_name:
            is_ext = repo.split("/", 1)[0].lower() != exact_login.lower()
            repos_by_name[repo] = PortfolioRepoSummary(
                full_name=repo,
                url=f"https://github.com/{repo}",
                external=is_ext,
            )
        rs = repos_by_name[repo]
        rs.issues_authored += 1
        c_at = str(ir["created_at"] or "")
        if c_at:
            all_dates.append(c_at)
            if not rs.first_activity or c_at < rs.first_activity:
                rs.first_activity = c_at
            if c_at > rs.last_activity:
                rs.last_activity = c_at
        rs.issues.append(
            {
                "key": str(ir["key"]),
                "repo": repo,
                "number": int(ir["number"]),
                "title": str(ir["title"] or ""),
                "state": str(ir["state"] or "open").lower(),
                "url": sanitize_http_url(str(ir["url"] or "")),
                "created_at": c_at,
                "labels": [str(x) for x in (ir["labels"] or []) if x],
            }
        )

    # 4. Upstream reviewers who reviewed/approved this contributor's PRs
    rev_rows = graph.execute(
        """
        MATCH (rev:Person)-[r:REVIEWED]->(p:PullRequest)<-[:AUTHORED]-(u:Person {login: $login})
        WHERE toLower(rev.login) <> toLower($login)
        OPTIONAL MATCH (rev)-[g:GOVERNS]->(repo_node:Repo {full_name: p.repo})
        RETURN rev.login AS login,
               coalesce(rev.name, '') AS name,
               coalesce(rev.github_association, '') AS assoc,
               coalesce(g.role, '') AS gov_role,
               collect(DISTINCT p.repo) AS repos,
               collect(DISTINCT p.key) AS pr_keys,
               collect(DISTINCT {pr_key: p.key, state: r.state}) AS rev_events
        """,
        {"login": exact_login},
    )
    reviewers: list[PortfolioReviewer] = []
    reviewer_pr_edges: list[tuple[str, str, str]] = []
    for rr in rev_rows:
        r_login = str(rr["login"] or "")
        if not r_login or _is_bot_login(r_login):
            continue
        events = [e for e in (rr["rev_events"] or []) if isinstance(e, dict) and e.get("pr_key")]
        pr_keys = sorted({str(k) for k in (rr["pr_keys"] or []) if k})
        approvals = sum(1 for e in events if str(e.get("state") or "").upper() == "APPROVED")
        for e in events:
            reviewer_pr_edges.append((r_login, str(e["pr_key"]), str(e.get("state") or "REVIEWED").upper()))
        assoc = str(rr["assoc"] or "")
        gov_role = str(rr["gov_role"] or "")
        reviewers.append(
            PortfolioReviewer(
                login=r_login,
                name=str(rr["name"] or ""),
                url=f"https://github.com/{r_login}",
                governance_role=gov_role,
                github_association=assoc,
                hidden_governance_role=bool(gov_role and assoc.upper() in ("", "NONE", "CONTRIBUTOR")),
                prs_reviewed=len(pr_keys),
                approvals=approvals,
                repos=sorted({str(rp) for rp in (rr["repos"] or []) if rp}),
            )
        )
    reviewers.sort(
        key=lambda r: (
            0 if r.governance_role else 1,
            -r.approvals,
            -r.prs_reviewed,
            r.login.lower(),
        )
    )

    external_repos = sorted(
        [r for r in repos_by_name.values() if r.external],
        key=lambda r: (-r.merged_prs, -r.open_prs, -r.issues_authored, -r.stars, r.full_name.lower()),
    )

    def _own_summary_rank(r: PortfolioRepoSummary) -> tuple[int, int, str, int, int]:
        tset = {t.lower() for t in r.topics}
        is_flag = 1 if (tset & _FLAGSHIP_TOPICS) else 0
        is_pkg = 1 if (tset & _PACKAGE_TOPICS) else 0
        latest = r.last_activity or r.created_at or ""
        return (is_flag, is_pkg, latest, r.stars, r.merged_prs + r.open_prs + r.commit_count)

    own_repos = sorted(
        [r for r in repos_by_name.values() if not r.external],
        key=_own_summary_rank,
        reverse=True,
    )

    for rs in list(external_repos) + list(own_repos):
        for dt in (rs.first_commit_at, rs.first_activity, rs.created_at):
            if dt:
                all_dates.append(dt)

    lang_counts: Counter[str] = Counter()
    for rs in external_repos + own_repos:
        if rs.language:
            lang_counts[rs.language] += 1

    # 5. Build crisp 4-column layered subgraph for hiring managers
    nodes_map: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    edges_seen: set[tuple[str, str, str]] = set()

    def add_node(nid: str, label: str, title: str, **props: Any) -> None:
        if nid not in nodes_map:
            nodes_map[nid] = {"id": nid, "label": label, "title": title, **props}

    def add_edge(src: str, dst: str, rel: str) -> None:
        k = (src, dst, rel)
        if k not in edges_seen:
            edges_seen.add(k)
            edges.append({"source": src, "target": dst, "type": rel})

    me_id = f"Person:{exact_login}"
    add_node(
        me_id,
        "Person",
        f"@{exact_login}" + (f" ({prow['name']})" if prow["name"] else ""),
        focus=True,
        url=person_url,
        bio=str(prow["bio"] or ""),
        column=0,
        scope="root",
    )

    included_pr_keys: set[str] = set()
    # Include ALL ingested external and own repos so KPI count == sidebar count == graph count!
    shown_repos = external_repos + own_repos
    for rs in shown_repos:
        rid = f"Repo:{rs.full_name}"
        scope = "external" if rs.external else "own"
        tset = {t.lower() for t in rs.topics}
        is_pkg = bool(tset & _PACKAGE_TOPICS)
        add_node(
            rid,
            "Repo",
            rs.full_name,
            url=rs.url,
            external=rs.external,
            packaged=is_pkg,
            topics=rs.topics[:8],
            language=rs.language,
            stars=rs.stars,
            first_date=(rs.first_commit_at or rs.first_activity or rs.created_at)[:10],
            merged_prs=rs.merged_prs,
            open_prs=rs.open_prs,
            issues_authored=rs.issues_authored,
            description=rs.description[:140],
            column=1,
            scope=scope,
        )
        edge_lbl = (
            f"{rs.merged_prs} merged · {rs.open_prs} open"
            if (rs.merged_prs or rs.open_prs)
            else (f"{rs.issues_authored} issue(s)" if rs.issues_authored else "OWNER")
        )
        add_edge(me_id, rid, edge_lbl)

        # Show up to 5 PRs for upstream repos and top 2 highlight PRs for own repos
        pr_cap = 5 if rs.external else 2
        for pr in rs.prs[:pr_cap]:
            pid = f"PR:{pr['key']}"
            included_pr_keys.add(pr["key"])
            add_node(
                pid,
                "PullRequest",
                f"{rs.full_name.split('/', 1)[1]}#{pr['number']}: {pr['title']}",
                state=pr["state"],
                url=pr["url"],
                repo=rs.full_name,
                packaged=is_pkg,
                created_at=str(pr["created_at"])[:10],
                column=2,
                scope=scope,
            )
            add_edge(rid, pid, pr["state"].upper())

        # Show upstream issues (e.g. duckdb#30016!)
        if rs.external:
            for iss in rs.issues[:3]:
                iid = f"Issue:{iss['key']}"
                add_node(
                    iid,
                    "Issue",
                    f"{rs.full_name.split('/', 1)[1]}#{iss['number']}: {iss['title']}",
                    state=iss["state"],
                    url=iss["url"],
                    repo=rs.full_name,
                    created_at=str(iss["created_at"])[:10],
                    column=2,
                    scope=scope,
                )
                add_edge(rid, iid, "ISSUE")

    # Add upstream reviewers connected to shown PRs
    rev_by_login = {r.login: r for r in reviewers}
    for r_login, pr_key, r_state in reviewer_pr_edges:
        if pr_key not in included_pr_keys or r_login not in rev_by_login:
            continue
        rv = rev_by_login[r_login]
        rvid = f"Reviewer:{rv.login}"
        role_tag = f" [{rv.governance_role}]" if rv.governance_role else ""
        add_node(
            rvid,
            "Person",
            f"@{rv.login}{role_tag}",
            url=rv.url,
            governance_role=rv.governance_role,
            hidden_governance=rv.hidden_governance_role,
            approvals=rv.approvals,
            prs_reviewed=rv.prs_reviewed,
            column=3,
            scope="external",
        )
        add_edge(f"PR:{pr_key}", rvid, r_state)

    totals = {
        "external_repos": len(external_repos),
        "own_repos": len(own_repos),
        "upstream_merged_prs": sum(r.merged_prs for r in external_repos),
        "upstream_open_prs": sum(r.open_prs for r in external_repos),
        "upstream_issues": sum(r.issues_authored for r in external_repos),
        "own_merged_prs": sum(r.merged_prs for r in own_repos),
        "total_prs": sum(r.merged_prs + r.open_prs + r.closed_prs for r in external_repos + own_repos),
        "total_issues": sum(r.issues_authored for r in external_repos + own_repos),
        "upstream_reviewers": len(reviewers),
    }

    sorted_dates = sorted(d for d in all_dates if d)
    return PortfolioProfileReport(
        login=exact_login,
        found=True,
        name=str(prow["name"] or ""),
        bio=str(prow["bio"] or ""),
        url=person_url,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        earliest_activity=sorted_dates[0][:10] if sorted_dates else "",
        latest_activity=sorted_dates[-1][:10] if sorted_dates else "",
        totals=totals,
        languages=dict(lang_counts.most_common(10)),
        external_repos=external_repos,
        own_repos=own_repos,
        reviewers=reviewers,
        subgraph=SubgraphPayload(nodes=list(nodes_map.values()), edges=edges),
    )
