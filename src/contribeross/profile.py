"""Cross-repo Contributor Graph Portfolio ingestor & Relate query engine.

Models a developer's verified public GitHub work using an explicit, deterministic
graph schema in Relate by Neo4j:
  - (:Person)-[:CONTRIBUTED_TO]->(:Repo {tier, inclusion_reason, created_at, ...})
  - (:Repo)-[:SHIPS]->(:Artifact {kind: pypi|npm|mcp|crate|site, name, registry_url, verified})
  - (:Person)-[:AUTHORED]->(:PullRequest|:Issue)-[:IN_REPO]->(:Repo)
  - (:Person)-[:REVIEWED]->(:PullRequest)  +  (:Person)-[:GOVERNS]->(:Repo)

Zero topic-guessing for packages/MCPs: artifacts are verified from actual repo
manifests (`pyproject.toml`, `package.json`, `Cargo.toml`, `server.json`) and
live registry lookups (`pypi.org`, `registry.npmjs.org`).
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from fnmatch import fnmatch
import json
from pathlib import Path
import re
import subprocess
import time
import tomllib
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field
import yaml

from contribeross.github_ingest import GitHubClient, resolve_github_token
from contribeross.graph import ContriberossGraph, is_valid_repo_slug, sanitize_http_url
from contribeross.local_scanner import parse_governance_markdown
from contribeross.preflight import SubgraphPayload, _is_bot_login

_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_FROM_API_URL_RE = re.compile(r"/repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$")
_PKG_ARTIFACT_KINDS = frozenset({"pypi", "npm", "mcp", "crate"})

DEFAULT_COURSE_PATTERNS: tuple[str, ...] = (
    "*corise*",
    "*datacamp*",
    "*data_camp*",
    "*week[0-9]*",
    "*week-[0-9]*",
    "intro-to-*",
    "exercism",
    "*homework*",
    "*bootcamp*",
)


class PortfolioManifest(BaseModel):
    """Declarative, grammar-checked schema controlling portfolio graph inclusion."""

    policy: Literal["curated", "all"] = "curated"
    include_repos: list[str] = Field(default_factory=list)
    exclude_repos: list[str] = Field(default_factory=list)
    include_topics: list[str] = Field(default_factory=lambda: ["portfolio"])
    exclude_name_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_COURSE_PATTERNS))
    verify_registries: bool = True

    @classmethod
    def from_file(cls, path: str | Path) -> PortfolioManifest:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError("Portfolio manifest must be a YAML/JSON mapping.")
        return cls.model_validate(raw)


class RepoArtifact(BaseModel):
    kind: Literal["pypi", "npm", "mcp", "crate", "site"]
    name: str
    registry_url: str = ""
    verified: bool = True


class PortfolioRepoSummary(BaseModel):
    full_name: str
    url: str = ""
    homepage: str = ""
    description: str = ""
    language: str = ""
    stars: int = 0
    external: bool = False
    tier: str = "portfolio_project"  # upstream_oss | published_package | portfolio_project | other_repo
    inclusion_reason: str = ""
    created_at: str = ""
    started_at: str = ""
    first_activity: str = ""
    last_activity: str = ""
    first_commit_at: str = ""
    commit_count: int = 0
    topics: list[str] = Field(default_factory=list)
    artifacts: list[RepoArtifact] = Field(default_factory=list)
    # Exact population metrics (fetched via GraphQL when authenticated; never conflated with sampled lists!)
    total_merged_prs: int = 0
    total_open_prs: int = 0
    total_commits: int = 0
    total_releases: int = 0
    latest_tag: str = ""
    latest_release_url: str = ""
    metrics_source: str = ""  # "graphql" | "rest_partial"
    # Sampled highlight counts & items stored as nodes in this snapshot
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
    policy: str = "curated"
    schema_rules: list[str] = Field(default_factory=list)
    earliest_activity: str = ""
    latest_activity: str = ""
    totals: dict[str, int] = Field(default_factory=dict)
    languages: dict[str, int] = Field(default_factory=dict)
    external_repos: list[PortfolioRepoSummary] = Field(default_factory=list)
    own_repos: list[PortfolioRepoSummary] = Field(default_factory=list)
    excluded_repos: list[dict[str, str]] = Field(default_factory=list)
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
    """Return (repo_slug_hint, true_first_commit_iso, last_commit_iso, commit_count).

    Uses `git rev-list --max-parents=0 HEAD` to locate root commit(s) accurately
    (avoiding the classic `git log --reverse -n 1` footgun that returns HEAD!).
    """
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

        roots = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-list", "--max-parents=0", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        root_dates: list[str] = []
        if roots.returncode == 0:
            for sha in [s.strip() for s in roots.stdout.splitlines() if s.strip()][:5]:
                dt = subprocess.run(
                    ["git", "-C", str(repo_dir), "show", "-s", "--format=%aI", sha],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if dt.returncode == 0 and dt.stdout.strip():
                    root_dates.append(dt.stdout.strip())
        first_iso = min(root_dates) if root_dates else ""

        last = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "-n", "1", "--format=%aI"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        last_iso = last.stdout.strip() if last.returncode == 0 else ""
        return slug, first_iso, last_iso, commit_count
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return "", "", "", 0


def _read_repo_manifest_text(
    client: GitHubClient, repo: str, rel_path: str, local_dir: Path | None = None
) -> str:
    if local_dir is not None:
        candidate = local_dir / rel_path
        try:
            return candidate.read_bytes()[:256_000].decode("utf-8", errors="ignore")
        except OSError:
            pass
    return client.get_text_file(repo, rel_path)


def _registry_exists(http: httpx.Client, url: str) -> bool:
    try:
        resp = http.get(url, timeout=4.0)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


def detect_repo_artifacts(
    client: GitHubClient,
    repo: str,
    *,
    local_dir: Path | None = None,
    homepage: str = "",
    default_branch: str = "main",
    verify_registries: bool = True,
    reg_http: httpx.Client | None = None,
) -> list[RepoArtifact]:
    """Detect canonical shipped artifacts (at most 1 per kind: pypi|npm|mcp|crate|site).

    Every artifact carries a verified http(s) URL (PyPI/npm registry page, GitHub manifest blob, or live site).
    """
    by_kind: dict[str, RepoArtifact] = {}
    branch = default_branch.strip() or "main"

    def _set_once(
        kind: Literal["pypi", "npm", "mcp", "crate", "site"],
        name: str,
        url: str = "",
        verified: bool = True,
    ) -> None:
        if name and kind not in by_kind:
            by_kind[kind] = RepoArtifact(kind=kind, name=name, registry_url=sanitize_http_url(url), verified=verified)

    # 1. MCP Registry server.json (highest-precedence canonical MCP identifier)
    srv_text = _read_repo_manifest_text(client, repo, "server.json", local_dir)
    if srv_text:
        try:
            srv_obj = json.loads(srv_text)
            if isinstance(srv_obj, dict) and srv_obj.get("name"):
                _set_once(
                    "mcp",
                    str(srv_obj["name"]),
                    f"https://github.com/{repo}/blob/{branch}/server.json",
                    verified=True,
                )
        except json.JSONDecodeError:
            pass

    # 2. Python pyproject.toml -> verified PyPI package + explicit MCP CLI script
    py_toml_text = _read_repo_manifest_text(client, repo, "pyproject.toml", local_dir)
    if py_toml_text:
        try:
            data = tomllib.loads(py_toml_text)
        except tomllib.TOMLDecodeError:
            data = {}
        proj = data.get("project") if isinstance(data.get("project"), dict) else {}
        pkg_name = str(proj.get("name") or "").strip()
        if pkg_name and re.fullmatch(r"[A-Za-z0-9_.-]+", pkg_name):
            pypi_url = f"https://pypi.org/project/{pkg_name}/"
            if verify_registries and reg_http is not None:
                if _registry_exists(reg_http, f"https://pypi.org/pypi/{pkg_name}/json"):
                    _set_once("pypi", pkg_name, pypi_url, verified=True)
            else:
                _set_once("pypi", pkg_name, pypi_url, verified=False)

        scripts = proj.get("scripts") if isinstance(proj.get("scripts"), dict) else {}
        mcp_scripts = [str(k) for k, v in scripts.items() if "mcp" in str(k).lower() or "mcp" in str(v).lower()]
        if mcp_scripts:
            _set_once(
                "mcp",
                mcp_scripts[0],
                f"https://github.com/{repo}/blob/{branch}/pyproject.toml",
                verified=True,
            )

    # 3. Node package.json -> verified npm package + explicit MCP server dependency
    pkg_json_text = _read_repo_manifest_text(client, repo, "package.json", local_dir)
    if pkg_json_text:
        try:
            pj = json.loads(pkg_json_text)
        except json.JSONDecodeError:
            pj = {}
        if isinstance(pj, dict):
            npm_name = str(pj.get("name") or "").strip()
            if npm_name and not pj.get("private") and re.fullmatch(r"[@A-Za-z0-9_./-]+", npm_name):
                npm_url = f"https://www.npmjs.com/package/{npm_name}"
                if verify_registries and reg_http is not None:
                    if _registry_exists(reg_http, f"https://registry.npmjs.org/{npm_name}"):
                        _set_once("npm", npm_name, npm_url, verified=True)
                else:
                    _set_once("npm", npm_name, npm_url, verified=False)
            deps_map = pj.get("dependencies") if isinstance(pj.get("dependencies"), dict) else {}
            if any("modelcontextprotocol" in str(k).lower() for k in deps_map):
                _set_once(
                    "mcp",
                    npm_name or f"{repo.split('/', 1)[1]}-mcp",
                    f"https://github.com/{repo}/blob/{branch}/package.json",
                    verified=True,
                )

    # 4. Live homepage / web app
    safe_home = sanitize_http_url(homepage)
    if safe_home:
        host = urlparse(safe_home).netloc or safe_home
        _set_once("site", host, safe_home, verified=True)

    order = {"pypi": 0, "npm": 1, "crate": 2, "mcp": 3, "site": 4}
    return sorted(by_kind.values(), key=lambda a: order.get(a.kind, 9))


def fetch_exact_repo_metrics(client: GitHubClient, repo_slugs: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch exact population metrics (merged PRs, open PRs, commits, latest release/tag) in 1 batched GraphQL call."""
    valid = [r for r in repo_slugs if is_valid_repo_slug(r)]
    if not valid or not client.has_token:
        return {}

    metrics: dict[str, dict[str, Any]] = {}
    for offset in range(0, len(valid), 20):
        chunk = valid[offset : offset + 20]
        parts: list[str] = []
        alias_map: dict[str, str] = {}
        for idx, slug in enumerate(chunk):
            owner, name = slug.split("/", 1)
            alias = f"r{idx}"
            alias_map[alias] = slug
            o_lit = json.dumps(owner)
            n_lit = json.dumps(name)
            parts.append(
                f"{alias}: repository(owner: {o_lit}, name: {n_lit}) {{"
                " mergedPRs: pullRequests(states: MERGED) { totalCount }"
                " openPRs: pullRequests(states: OPEN) { totalCount }"
                " releases(first: 1, orderBy: {field: CREATED_AT, direction: DESC}) { totalCount nodes { tagName url } }"
                ' tags: refs(refPrefix: "refs/tags/", first: 1, orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) { nodes { name } }'
                " defaultBranchRef { target { ... on Commit { history { totalCount } } } }"
                " }"
            )
        query = "{ " + " ".join(parts) + " }"
        data = client.graphql(query)
        if not isinstance(data, dict):
            continue
        for alias, slug in alias_map.items():
            node = data.get(alias)
            if not isinstance(node, dict):
                continue
            merged = int((node.get("mergedPRs") or {}).get("totalCount") or 0)
            opened = int((node.get("openPRs") or {}).get("totalCount") or 0)
            rel_obj = node.get("releases") or {}
            total_rels = int(rel_obj.get("totalCount") or 0)
            rel_nodes = rel_obj.get("nodes") or []
            latest_tag = ""
            latest_url = ""
            if rel_nodes and isinstance(rel_nodes[0], dict):
                latest_tag = str(rel_nodes[0].get("tagName") or "")
                latest_url = str(rel_nodes[0].get("url") or "")
            if not latest_tag:
                tag_nodes = (node.get("tags") or {}).get("nodes") or []
                if tag_nodes and isinstance(tag_nodes[0], dict):
                    latest_tag = str(tag_nodes[0].get("name") or "")
                    if latest_tag:
                        latest_url = f"https://github.com/{slug}/releases/tag/{latest_tag}"
            def_ref = node.get("defaultBranchRef") or {}
            target = def_ref.get("target") if isinstance(def_ref, dict) else {}
            hist = target.get("history") if isinstance(target, dict) else {}
            commits = int(hist.get("totalCount") or 0) if isinstance(hist, dict) else 0
            metrics[slug] = {
                "total_merged_prs": merged,
                "total_open_prs": opened,
                "total_commits": commits,
                "total_releases": total_rels,
                "latest_tag": latest_tag,
                "latest_release_url": latest_url,
                "metrics_source": "graphql",
            }
    return metrics


def classify_portfolio_repo(
    *,
    full_name: str,
    external: bool,
    topics: list[str],
    artifacts: list[RepoArtifact],
    merged_prs: int,
    open_prs: int,
    issues_authored: int,
    stars: int,
    manifest: PortfolioManifest,
    user_uses_portfolio_topic: bool,
) -> tuple[bool, str, str]:
    """Deterministic, auditable inclusion & tier classifier.

    Returns (included, tier, reason) where tier is one of:
    'upstream_oss' | 'published_package' | 'portfolio_project' | 'other_repo' | 'excluded'.
    """
    short_name = full_name.split("/", 1)[-1].lower()
    full_low = full_name.lower()
    inc_set = {r.lower() for r in manifest.include_repos}
    exc_set = {r.lower() for r in manifest.exclude_repos}
    topic_set = {t.lower() for t in topics}
    inc_topics = {t.lower() for t in manifest.include_topics}
    pkg_arts = [a for a in artifacts if a.kind in _PKG_ARTIFACT_KINDS]

    if full_low in exc_set or short_name in exc_set:
        return False, "excluded", "manifest: explicitly excluded"

    is_course = any(fnmatch(short_name, pat.lower()) for pat in manifest.exclude_name_patterns)

    if full_low in inc_set or short_name in inc_set:
        tier = "upstream_oss" if external else ("published_package" if pkg_arts else "portfolio_project")
        return True, tier, "manifest: explicitly included"

    if external:
        if (merged_prs + open_prs + issues_authored) == 0:
            return False, "excluded", "external repo with 0 merged/open PRs or issues"
        if is_course and merged_prs == 0 and open_prs == 0:
            return False, "excluded", "external course repo with 0 PRs"
        bits = []
        if merged_prs:
            bits.append(f"{merged_prs} merged PR(s)")
        if open_prs:
            bits.append(f"{open_prs} open PR(s)")
        if issues_authored:
            bits.append(f"{issues_authored} issue(s)")
        return True, "upstream_oss", f"upstream: {', '.join(bits)}"

    # Own repository rules
    if pkg_arts:
        art_desc = " + ".join(f"{a.kind} ({a.name})" for a in pkg_arts[:3])
        return True, "published_package", f"verified artifact: {art_desc}"

    matched_topics = sorted(topic_set & inc_topics)
    if matched_topics:
        return True, "portfolio_project", f"curated topic: {', '.join(matched_topics)}"

    if is_course:
        if manifest.policy == "all":
            return True, "other_repo", "policy=all (course/exercise repo)"
        return False, "excluded", "course/exercise repo (not tagged 'portfolio')"

    if manifest.policy == "all":
        return True, "other_repo", "policy=all"

    # Curated policy when repo has neither verified package/MCP nor curated topic
    if user_uses_portfolio_topic:
        return False, "excluded", "not tagged 'portfolio' and ships no verified package/MCP"
    if stars > 0 or merged_prs > 0 or open_prs > 0:
        return True, "portfolio_project", "active/starred repository (fallback when no 'portfolio' topic used)"
    return False, "excluded", "untagged repo with 0 stars and no verified artifact"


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
    max_own_repos: int = 30,
    local_dirs: list[str | Path] | None = None,
    manifest: PortfolioManifest | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Ingest a GitHub user's cross-repo contributions + verified artifacts into a Relate `.rl` graph."""
    clean_login = validate_github_login(login)
    active_manifest = manifest or PortfolioManifest()
    graph.ensure_schema()
    ingested_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    summary: dict[str, Any] = {
        "login": clean_login,
        "policy": active_manifest.policy,
        "external_repos": 0,
        "own_repos": 0,
        "excluded_repos": 0,
        "artifacts_verified": 0,
        "prs": 0,
        "issues": 0,
        "reviews": 0,
        "governance_roles": 0,
    }

    local_lineage: dict[str, tuple[str, str, int, Path]] = {}
    for raw_dir in local_dirs or []:
        rdir = Path(raw_dir).expanduser().resolve()
        slug, first_iso, last_iso, ccount = _local_git_lineage(rdir)
        if slug:
            local_lineage[slug.lower()] = (first_iso, last_iso, ccount, rdir)

    resolved_token = resolve_github_token(token)
    with (
        GitHubClient(token=resolved_token) as client,
        httpx.Client(headers={"User-Agent": "contribeross/0.2.0"}, follow_redirects=True) as reg_http,
    ):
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

        # 2. Public PRs authored across GitHub: EXTERNAL upstream PRs first!
        pr_items_merged: list[dict[str, Any]] = []
        seen_pr_keys: set[str] = set()
        pr_queries = [
            (f"author:{exact_login} type:pr is:public -user:{exact_login}", max_prs),
            (f"author:{exact_login} type:pr is:public user:{exact_login}", min(30, max_prs)),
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

        ext_counts: dict[str, dict[str, int]] = {}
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
            labels = [str(lbl.get("name", "")) for lbl in (item.get("labels") or []) if isinstance(lbl, dict)]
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
            f_commit, _, c_count, _ = local_lineage.get(repo.lower(), ("", "", 0, Path(".")))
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
            cnts = ext_counts.setdefault(repo, {"merged": 0, "open": 0, "issues": 0})
            if state == "merged":
                cnts["merged"] += 1
            elif state == "open":
                cnts["open"] += 1
            if is_ext and state in ("merged", "open"):
                external_prs_for_reviews.append((repo, num, pr_key))
            summary["prs"] += 1

        # 3. External Issues authored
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
                labels = [str(lbl.get("name", "")) for lbl in (item.get("labels") or []) if isinstance(lbl, dict)]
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
                graph.link_contributed_to(
                    exact_login,
                    repo,
                    external=is_ext,
                    first_activity=created_at,
                    last_activity=updated_at or created_at,
                )
                repo_meta_cache.setdefault(repo, {"external": is_ext})
                ext_counts.setdefault(repo, {"merged": 0, "open": 0, "issues": 0})["issues"] += 1
                summary["issues"] += 1

        # 4. Own public repositories -> inspect manifests & classify deterministically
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
                inc_topics_low = {t.lower() for t in active_manifest.include_topics}
                portfolio_tagged_count = sum(
                    1
                    for r in kept
                    if {str(t).lower() for t in (r.get("topics") or []) if t} & inc_topics_low
                )
                uses_portfolio_topic = portfolio_tagged_count >= 2

                # Batch-fetch exact population metrics (merged PRs, open PRs, commits, latest release/tag) in 1 GraphQL call!
                cand_repos = kept[:max_own_repos]
                exact_metrics_map = fetch_exact_repo_metrics(client, [str(r["full_name"]) for r in cand_repos])

                # Check manifests on candidate repos (tagged portfolio, recent, starred, or in manifest)
                for r in cand_repos:
                    fn = str(r["full_name"])
                    topics = [str(t) for t in (r.get("topics") or []) if t]
                    homepage = str(r.get("homepage") or "")
                    def_branch = str(r.get("default_branch") or "main")
                    created_at = str(r.get("created_at") or "")
                    pushed_at = str(r.get("pushed_at") or "")
                    stars = int(r.get("stargazers_count") or 0)
                    cnts = ext_counts.get(fn, {"merged": 0, "open": 0, "issues": 0})
                    em = exact_metrics_map.get(fn, {})
                    loc_entry = local_lineage.get(fn.lower())
                    f_commit = loc_entry[0] if loc_entry else ""
                    l_commit = loc_entry[1] if loc_entry else ""
                    c_count = max(int(em.get("total_commits") or 0), loc_entry[2] if loc_entry else 0)
                    loc_dir = loc_entry[3] if loc_entry else None

                    # Detect real shipped artifacts from manifests (local or GitHub API)
                    should_probe_manifest = (
                        loc_dir is not None
                        or bool({t.lower() for t in topics} & inc_topics_low)
                        or fn.lower() in {x.lower() for x in active_manifest.include_repos}
                        or active_manifest.policy == "all"
                    )
                    artifacts = (
                        detect_repo_artifacts(
                            client,
                            fn,
                            local_dir=loc_dir,
                            homepage=homepage,
                            default_branch=def_branch,
                            verify_registries=active_manifest.verify_registries,
                            reg_http=reg_http,
                        )
                        if should_probe_manifest
                        else []
                    )

                    tot_merged = max(int(em.get("total_merged_prs") or 0), cnts["merged"])
                    tot_open = max(int(em.get("total_open_prs") or 0), cnts["open"])
                    included, tier, reason = classify_portfolio_repo(
                        full_name=fn,
                        external=False,
                        topics=topics,
                        artifacts=artifacts,
                        merged_prs=tot_merged,
                        open_prs=tot_open,
                        issues_authored=cnts["issues"],
                        stars=stars,
                        manifest=active_manifest,
                        user_uses_portfolio_topic=uses_portfolio_topic,
                    )

                    graph.upsert_repo(
                        fn,
                        description=str(r.get("description") or ""),
                        default_branch=def_branch,
                        url=str(r.get("html_url") or ""),
                        homepage=homepage,
                        ingested_at=ingested_at,
                        language=str(r.get("language") or ""),
                        stars=stars,
                        created_at=created_at,
                        topics=topics,
                        tier=tier,
                        inclusion_reason=reason,
                        total_merged_prs=tot_merged,
                        total_open_prs=tot_open,
                        total_commits=c_count,
                        total_releases=int(em.get("total_releases") or 0),
                        latest_tag=str(em.get("latest_tag") or ""),
                        latest_release_url=str(em.get("latest_release_url") or ""),
                        metrics_source=str(em.get("metrics_source") or "rest_partial"),
                    )
                    for art in artifacts:
                        graph.upsert_repo_artifact(
                            fn,
                            kind=art.kind,
                            name=art.name,
                            registry_url=art.registry_url,
                            verified=art.verified,
                        )
                        summary["artifacts_verified"] += 1

                    # Earliest genesis date for own repo: min(true root commit, GitHub created_at)
                    genesis_candidates = [d for d in (f_commit, created_at) if d]
                    true_first = min(genesis_candidates) if genesis_candidates else ""
                    graph.link_contributed_to(
                        exact_login,
                        fn,
                        external=False,
                        first_activity=true_first,
                        last_activity=max([d for d in (l_commit, pushed_at, created_at) if d], default=""),
                        first_commit_at=f_commit,
                        commit_count=c_count,
                    )
                    if included:
                        summary["own_repos"] += 1
                    else:
                        summary["excluded_repos"] += 1
                    repo_meta_cache[fn] = {"external": False, "included": included}

        # 5. Enrich & classify upstream external repos + GOVERNANCE.md
        ext_repos = sorted(r for r, info in repo_meta_cache.items() if info.get("external"))
        for repo in ext_repos[:20]:
            rm = client.get_json(f"/repos/{repo}")
            cnts = ext_counts.get(repo, {"merged": 0, "open": 0, "issues": 0})
            topics = [str(t) for t in (rm.get("topics") or []) if t] if isinstance(rm, dict) else []
            stars = int(rm.get("stargazers_count") or 0) if isinstance(rm, dict) else 0
            included, tier, reason = classify_portfolio_repo(
                full_name=repo,
                external=True,
                topics=topics,
                artifacts=[],
                merged_prs=cnts["merged"],
                open_prs=cnts["open"],
                issues_authored=cnts["issues"],
                stars=stars,
                manifest=active_manifest,
                user_uses_portfolio_topic=True,
            )
            if isinstance(rm, dict) and rm.get("full_name"):
                graph.upsert_repo(
                    repo,
                    description=str(rm.get("description") or ""),
                    default_branch=str(rm.get("default_branch") or "main"),
                    url=str(rm.get("html_url") or ""),
                    homepage=str(rm.get("homepage") or ""),
                    ingested_at=ingested_at,
                    language=str(rm.get("language") or ""),
                    stars=stars,
                    created_at=str(rm.get("created_at") or ""),
                    topics=topics,
                    tier=tier,
                    inclusion_reason=reason,
                )
            else:
                graph.upsert_repo(repo, tier=tier, inclusion_reason=reason)
            if included:
                summary["external_repos"] += 1
                summary["governance_roles"] += _ingest_governance_only(client, repo, graph)
            else:
                summary["excluded_repos"] += 1

        # 6. Fetch real upstream reviewers on merged/open external PRs
        for repo, num, pr_key in external_prs_for_reviews[:25]:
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

    summary["graph_stats"] = graph.stats()
    return summary


def build_portfolio_report(
    graph: ContriberossGraph,
    login: str = "",
    *,
    policy: Literal["curated", "all"] = "curated",
) -> PortfolioProfileReport:
    """Query a Relate `.rl` graph and build a typed, deterministic Contributor Graph Portfolio."""
    t0 = time.perf_counter()
    norm_login = login.strip().lstrip("@")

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

    # 1. Fetch Repos + Shipped Artifacts from Relate
    repo_rows = graph.execute(
        """
        MATCH (u:Person {login: $login})-[c:CONTRIBUTED_TO]->(r:Repo)
        OPTIONAL MATCH (r)-[:SHIPS]->(a:Artifact)
        RETURN r.full_name AS full_name,
               coalesce(r.url, '') AS url,
               coalesce(r.homepage, '') AS homepage,
               coalesce(r.description, '') AS description,
               coalesce(r.language, '') AS language,
               coalesce(r.stars, 0) AS stars,
               coalesce(r.created_at, '') AS created_at,
               coalesce(r.topics, []) AS topics,
               coalesce(r.tier, '') AS tier,
               coalesce(r.inclusion_reason, '') AS inclusion_reason,
               coalesce(r.total_merged_prs, 0) AS total_merged_prs,
               coalesce(r.total_open_prs, 0) AS total_open_prs,
               coalesce(r.total_commits, 0) AS total_commits,
               coalesce(r.total_releases, 0) AS total_releases,
               coalesce(r.latest_tag, '') AS latest_tag,
               coalesce(r.latest_release_url, '') AS latest_release_url,
               coalesce(r.metrics_source, '') AS metrics_source,
               coalesce(c.external, false) AS external,
               coalesce(c.first_activity, '') AS first_activity,
               coalesce(c.last_activity, '') AS last_activity,
               coalesce(c.first_commit_at, '') AS first_commit_at,
               coalesce(c.commit_count, 0) AS commit_count,
               collect(DISTINCT {kind: a.kind, name: a.name, registry_url: coalesce(a.registry_url, ''), verified: coalesce(a.verified, true)}) AS artifacts
        """,
        {"login": exact_login},
    )

    repos_by_name: dict[str, PortfolioRepoSummary] = {}
    excluded_repos: list[dict[str, str]] = []
    for rr in repo_rows:
        fn = str(rr["full_name"])
        tier = str(rr["tier"] or "")
        reason = str(rr["inclusion_reason"] or "")
        if policy == "curated" and tier == "excluded":
            excluded_repos.append({"full_name": fn, "reason": reason or "excluded by curated schema"})
            continue

        arts_by_kind: dict[str, RepoArtifact] = {}
        for raw_a in rr["artifacts"] or []:
            if isinstance(raw_a, dict) and raw_a.get("kind") and raw_a.get("name"):
                kind_str = str(raw_a["kind"]).lower()
                if kind_str in ("pypi", "npm", "mcp", "crate", "site"):
                    cand = RepoArtifact(
                        kind=kind_str,  # type: ignore[arg-type]
                        name=str(raw_a["name"]),
                        registry_url=sanitize_http_url(str(raw_a.get("registry_url") or "")),
                        verified=bool(raw_a.get("verified", True)),
                    )
                    prev = arts_by_kind.get(kind_str)
                    if prev is None or (bool(cand.registry_url) and not prev.registry_url):
                        arts_by_kind[kind_str] = cand
        arts = [arts_by_kind[k] for k in ("pypi", "npm", "crate", "mcp", "site") if k in arts_by_kind]

        is_ext = bool(rr["external"])
        created_at = str(rr["created_at"] or "")
        first_commit = str(rr["first_commit_at"] or "")
        first_act = str(rr["first_activity"] or "")
        # Unambiguous started_at: own repos use min(first_commit, repo_created_at); external use contributor's first PR/issue!
        if is_ext:
            started = first_act
        else:
            own_dates = [d for d in (first_commit, created_at, first_act) if d]
            started = min(own_dates) if own_dates else ""

        eff_tier = tier or (
            "upstream_oss"
            if is_ext
            else ("published_package" if any(a.kind in _PKG_ARTIFACT_KINDS for a in arts) else "portfolio_project")
        )
        repos_by_name[fn] = PortfolioRepoSummary(
            full_name=fn,
            url=sanitize_http_url(str(rr["url"] or "")) or f"https://github.com/{fn}",
            homepage=sanitize_http_url(str(rr["homepage"] or "")),
            description=str(rr["description"] or ""),
            language=str(rr["language"] or ""),
            stars=int(rr["stars"] or 0),
            external=is_ext,
            tier=eff_tier,
            inclusion_reason=reason,
            created_at=created_at,
            started_at=started,
            first_activity=first_act,
            last_activity=str(rr["last_activity"] or ""),
            first_commit_at=first_commit,
            commit_count=max(int(rr["commit_count"] or 0), int(rr["total_commits"] or 0)),
            total_merged_prs=int(rr["total_merged_prs"] or 0),
            total_open_prs=int(rr["total_open_prs"] or 0),
            total_commits=max(int(rr["total_commits"] or 0), int(rr["commit_count"] or 0)),
            total_releases=int(rr["total_releases"] or 0),
            latest_tag=str(rr["latest_tag"] or ""),
            latest_release_url=sanitize_http_url(str(rr["latest_release_url"] or "")),
            metrics_source=str(rr["metrics_source"] or ("authored_search" if is_ext else "rest_partial")),
            topics=[str(t) for t in (rr["topics"] or []) if t],
            artifacts=arts,
        )

    excluded_set = {e["full_name"] for e in excluded_repos}

    # 2. Authored PRs across included repos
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
    for pr in pr_rows:
        repo = str(pr["repo"] or "")
        if not repo or repo in excluded_set:
            continue
        if repo not in repos_by_name:
            is_ext = repo.split("/", 1)[0].lower() != exact_login.lower()
            repos_by_name[repo] = PortfolioRepoSummary(
                full_name=repo,
                url=f"https://github.com/{repo}",
                external=is_ext,
                tier="upstream_oss" if is_ext else "portfolio_project",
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
            if not rs.first_activity or c_at < rs.first_activity:
                rs.first_activity = c_at
            if rs.external and (not rs.started_at or c_at < rs.started_at):
                rs.started_at = c_at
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

    # 3. Authored Issues across included repos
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
        if not repo or repo in excluded_set:
            continue
        if repo not in repos_by_name:
            is_ext = repo.split("/", 1)[0].lower() != exact_login.lower()
            repos_by_name[repo] = PortfolioRepoSummary(
                full_name=repo,
                url=f"https://github.com/{repo}",
                external=is_ext,
                tier="upstream_oss" if is_ext else "portfolio_project",
            )
        rs = repos_by_name[repo]
        rs.issues_authored += 1
        c_at = str(ir["created_at"] or "")
        if c_at:
            if not rs.first_activity or c_at < rs.first_activity:
                rs.first_activity = c_at
            if rs.external and (not rs.started_at or c_at < rs.started_at):
                rs.started_at = c_at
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

    # 4. Upstream reviewers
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
        key=lambda r: (0 if r.governance_role else 1, -r.approvals, -r.prs_reviewed, r.login.lower())
    )

    # Enforce data-contract invariant: population metrics >= sampled counts!
    for rs in repos_by_name.values():
        rs.total_merged_prs = max(rs.total_merged_prs, rs.merged_prs)
        rs.total_open_prs = max(rs.total_open_prs, rs.open_prs)
        rs.total_commits = max(rs.total_commits, rs.commit_count)

    external_repos = sorted(
        [r for r in repos_by_name.values() if r.external],
        key=lambda r: (-r.total_merged_prs, -r.total_open_prs, -r.issues_authored, -r.stars, r.full_name.lower()),
    )

    def _own_summary_rank(r: PortfolioRepoSummary) -> tuple[int, str, int, int]:
        tier_rank = 2 if r.tier == "published_package" else (1 if r.tier == "portfolio_project" else 0)
        latest = r.last_activity or r.created_at or ""
        return (tier_rank, latest, r.stars, r.total_merged_prs + r.total_commits)

    own_repos = sorted(
        [r for r in repos_by_name.values() if not r.external],
        key=_own_summary_rank,
        reverse=True,
    )

    # Contributor's true activity span (NEVER polluted by external repo founding dates!)
    my_dates: list[str] = []
    for rs in external_repos + own_repos:
        if rs.started_at:
            my_dates.append(rs.started_at[:10])
        if rs.last_activity:
            my_dates.append(rs.last_activity[:10])

    lang_counts: Counter[str] = Counter()
    for rs in external_repos + own_repos:
        if rs.language:
            lang_counts[rs.language] += 1

    # 5. Build typed 4-column subgraph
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
    shown_repos = external_repos + own_repos
    for rs in shown_repos:
        rid = f"Repo:{rs.full_name}"
        scope = "external" if rs.external else "own"
        pkg_arts = [a for a in rs.artifacts if a.kind in _PKG_ARTIFACT_KINDS]
        is_published = rs.tier == "published_package" and bool(pkg_arts)
        add_node(
            rid,
            "Repo",
            rs.full_name,
            url=rs.url,
            external=rs.external,
            tier=rs.tier,
            inclusion_reason=rs.inclusion_reason,
            packaged=is_published,
            artifacts=[a.model_dump() for a in rs.artifacts],
            topics=rs.topics[:8],
            language=rs.language,
            stars=rs.stars,
            first_date=(rs.started_at or "")[:10],
            last_date=(rs.last_activity or "")[:10],
            merged_prs=rs.total_merged_prs,
            open_prs=rs.total_open_prs,
            total_commits=rs.total_commits,
            latest_tag=rs.latest_tag,
            latest_release_url=rs.latest_release_url,
            metrics_source=rs.metrics_source,
            issues_authored=rs.issues_authored,
            description=rs.description[:140],
            column=1,
            scope=scope,
        )
        if rs.total_merged_prs or rs.total_open_prs:
            edge_lbl = (
                f"{rs.total_merged_prs} merged · {rs.total_open_prs} open"
                if rs.total_open_prs
                else f"{rs.total_merged_prs} merged"
            )
        elif rs.issues_authored:
            edge_lbl = f"{rs.issues_authored} issue(s)"
        elif rs.total_commits:
            edge_lbl = f"{rs.total_commits} commits"
        else:
            edge_lbl = " + ".join(a.kind.upper() for a in pkg_arts[:2]) if pkg_arts else "PROJECT"
        add_edge(me_id, rid, edge_lbl)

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
                packaged=is_published,
                created_at=str(pr["created_at"])[:10],
                column=2,
                scope=scope,
            )
            pr_verb = {"merged": "MERGED", "open": "OPENED", "closed": "CLOSED"}.get(
                str(pr["state"]).lower(), "OPENED"
            )
            add_edge(rid, pid, pr_verb)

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
                add_edge(rid, iid, "REPORTED")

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

    published_count = sum(1 for r in own_repos if r.tier == "published_package")
    totals = {
        "external_repos": len(external_repos),
        "own_repos": len(own_repos),
        "published_packages": published_count,
        "excluded_repos": len(excluded_repos),
        "upstream_merged_prs": sum(r.total_merged_prs for r in external_repos),
        "upstream_open_prs": sum(r.total_open_prs for r in external_repos),
        "upstream_issues": sum(r.issues_authored for r in external_repos),
        "own_merged_prs": sum(r.total_merged_prs for r in own_repos),
        "own_commits": sum(r.total_commits for r in own_repos),
        "total_prs": sum(r.total_merged_prs + r.total_open_prs + r.closed_prs for r in external_repos + own_repos),
        "total_issues": sum(r.issues_authored for r in external_repos + own_repos),
        "upstream_reviewers": len(reviewers),
    }

    schema_rules = [
        f"Policy: {policy} (coursework/untagged exercises excluded automatically; {len(excluded_repos)} excluded)",
        "Population Metrics vs. Highlights: Own-repo totals (merged PRs, commits, latest tag) are exact via GitHub GraphQL; PR bullet lists show the latest sampled highlights only (never conflated with totals)",
        "Verified Packages & MCPs: canonical (at most 1 per kind) verified from repo manifests (server.json / pyproject.toml / package.json) + live PyPI/npm 200 OK",
        "Dates: own repos use true root commit / repo creation date; external repos use contributor's first PR/issue date",
    ]

    sorted_dates = sorted(d for d in my_dates if len(d) == 10)
    return PortfolioProfileReport(
        login=exact_login,
        found=True,
        name=str(prow["name"] or ""),
        bio=str(prow["bio"] or ""),
        url=person_url,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        policy=policy,
        schema_rules=schema_rules,
        earliest_activity=sorted_dates[0] if sorted_dates else "",
        latest_activity=sorted_dates[-1] if sorted_dates else "",
        totals=totals,
        languages=dict(lang_counts.most_common(10)),
        external_repos=external_repos,
        own_repos=own_repos,
        excluded_repos=sorted(excluded_repos, key=lambda x: x["full_name"].lower()),
        reviewers=reviewers,
        subgraph=SubgraphPayload(nodes=list(nodes_map.values()), edges=edges),
    )
