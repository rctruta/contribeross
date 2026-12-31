"""Embedded Relate by Neo4j graph store for contribeross."""

from __future__ import annotations

from itertools import islice
from pathlib import Path
import re
from typing import Any

import relate

from contribeross.embeddings import EMBEDDING_DIM, embed_text

_FORBIDDEN_CYPHER_RE = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|ALTER|FOREACH|LOAD|COPY|INSERT|CALL|USE|CHECKPOINT|GRANT|REVOKE|DENY|INSTALL|ATTACH)\b",
    re.IGNORECASE,
)
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_CTRL_WS_RE = re.compile(r"[\x00-\x1f\x7f\s]+")


def is_valid_repo_slug(repo: str) -> bool:
    """Return True if repo matches GitHub owner/name format with no traversal segments."""
    cleaned = repo.strip()
    if not _REPO_SLUG_RE.fullmatch(cleaned):
        return False
    owner, name = cleaned.split("/", 1)
    return owner not in (".", "..") and name not in (".", "..")


def sanitize_http_url(url: str) -> str:
    """Allow only http(s) URLs and neutralize Markdown/link breakout characters."""
    cleaned = _CTRL_WS_RE.sub("", str(url or ""))
    if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
        return ""
    return (
        cleaned.replace("(", "%28")
        .replace(")", "%29")
        .replace("|", "%7C")
        .replace("`", "%60")
        .replace("<", "%3C")
        .replace(">", "%3E")
    )


def normalize_repo_path(path: str) -> str:
    """Normalize a repository-relative path without stripping leading dotfiles like `.github/`.

    Rejects URI schemes, NUL bytes, and parent-directory (`..`) traversal segments.
    """
    cleaned = str(path or "").strip()
    if not cleaned or "\x00" in cleaned or "://" in cleaned:
        return ""
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    parts = [seg for seg in cleaned.split("/") if seg and seg != "."]
    if not parts or any(seg == ".." for seg in parts):
        return ""
    return "/".join(parts)


def is_read_only_cypher(query: str) -> bool:
    """Single-pass Cypher lexer verifying a query has no comments/quotes desync, writes, DDL, CALL, or `;`."""
    if not query or not query.strip():
        return False
    out: list[str] = []
    n = len(query)
    i = 0
    while i < n:
        ch = query[i]
        nxt = query[i + 1] if i + 1 < n else ""
        # Line comment // ...
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and query[i] != "\n":
                i += 1
            out.append(" ")
            continue
        # Block comment /* ... */ (fail closed if unclosed)
        if ch == "/" and nxt == "*":
            end = query.find("*/", i + 2)
            if end == -1:
                return False
            i = end + 2
            out.append(" ")
            continue
        # Single- or double-quoted string literal (respecting backslash escapes)
        if ch in ("'", '"'):
            quote = ch
            i += 1
            closed = False
            while i < n:
                c = query[i]
                if c == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c == quote:
                    if i + 1 < n and query[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                return False
            out.append(" '' ")
            continue
        # Backticked identifier `...`
        if ch == "`":
            i += 1
            closed = False
            while i < n:
                if query[i] == "`":
                    if i + 1 < n and query[i + 1] == "`":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                return False
            out.append(" ident ")
            continue
        # Reject stacked statements
        if ch == ";":
            return False
        out.append(ch)
        i += 1

    lexed = "".join(out).strip()
    if not lexed:
        return False
    return _FORBIDDEN_CYPHER_RE.search(lexed) is None


class ContriberossGraph:
    """Thin, typed wrapper over an embedded Relate `.rl` (or `:memory:`) graph."""

    def __init__(self, path: str | Path = ":memory:", *, read_only: bool = False) -> None:
        self.path = str(path)
        self.read_only = read_only
        self._db = relate.connect(self.path, read_only=read_only)

    def __enter__(self) -> ContriberossGraph:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    def execute(
        self,
        cypher: str,
        params: dict[str, Any] | None = None,
        *,
        max_rows: int | None = None,
    ) -> list[dict[str, Any]]:
        """Execute parameterized Cypher and return rows as plain dicts."""
        cursor = self._db.execute(cypher, params or {})
        if max_rows is not None and max_rows > 0:
            return [dict(row) for row in islice(cursor, max_rows)]
        return [dict(row) for row in cursor]

    def execute_read_only(
        self,
        cypher: str,
        params: dict[str, Any] | None = None,
        *,
        max_rows: int = 200,
    ) -> list[dict[str, Any]]:
        """Execute a verified read-only Cypher query with a streaming row cap."""
        if not is_read_only_cypher(cypher):
            raise ValueError("Only read-only Cypher queries are permitted on this endpoint.")
        return self.execute(cypher, params, max_rows=max_rows)

    def ensure_schema(self) -> None:
        """Create lookup, full-text, and vector indexes idempotently."""
        ddl_statements = [
            "CREATE INDEX repo_name IF NOT EXISTS FOR (r:Repo) ON (r.full_name)",
            "CREATE INDEX person_login IF NOT EXISTS FOR (p:Person) ON (p.login)",
            "CREATE INDEX issue_key IF NOT EXISTS FOR (i:Issue) ON (i.key)",
            "CREATE INDEX issue_author IF NOT EXISTS FOR (i:Issue) ON (i.author)",
            "CREATE INDEX pr_key IF NOT EXISTS FOR (p:PullRequest) ON (p.key)",
            "CREATE INDEX pr_author IF NOT EXISTS FOR (p:PullRequest) ON (p.author)",
            "CREATE INDEX file_path IF NOT EXISTS FOR (f:File) ON (f.path)",
            "CREATE INDEX workflow_name IF NOT EXISTS FOR (w:Workflow) ON (w.name)",
            "CREATE INDEX finding_key IF NOT EXISTS FOR (sf:SecurityFinding) ON (sf.key)",
            "CREATE INDEX finding_rule IF NOT EXISTS FOR (sf:SecurityFinding) ON (sf.rule_id)",
            "CREATE INDEX artifact_key IF NOT EXISTS FOR (a:Artifact) ON (a.key)",
            "CREATE INDEX external_ref_key IF NOT EXISTS FOR (e:ExternalRef) ON (e.key)",
            "CREATE FULLTEXT INDEX issue_ft IF NOT EXISTS FOR (i:Issue) ON EACH [i.search_text]",
            "CREATE FULLTEXT INDEX pr_ft IF NOT EXISTS FOR (p:PullRequest) ON EACH [p.search_text]",
            "CREATE FULLTEXT INDEX file_ft IF NOT EXISTS FOR (f:File) ON EACH [f.search_text]",
            "CREATE VECTOR INDEX issue_vec IF NOT EXISTS FOR (i:Issue) ON i.embedding WITH [i.state]",
            "CREATE VECTOR INDEX pr_vec IF NOT EXISTS FOR (p:PullRequest) ON p.embedding WITH [p.state]",
        ]
        for stmt in ddl_statements:
            self._db.execute(stmt)

    # --- Node upserts ---

    def upsert_repo(
        self,
        full_name: str,
        description: str = "",
        default_branch: str = "main",
        url: str = "",
        ingested_at: str = "",
        open_prs_truncated: bool = False,
        language: str = "",
        stars: int = 0,
        created_at: str = "",
        topics: list[str] | None = None,
        homepage: str = "",
        tier: str = "",
        inclusion_reason: str = "",
        total_merged_prs: int = 0,
        total_open_prs: int = 0,
        total_commits: int = 0,
        total_releases: int = 0,
        latest_tag: str = "",
        latest_release_url: str = "",
        metrics_source: str = "",
    ) -> None:
        safe_url = sanitize_http_url(url) or (f"https://github.com/{full_name}" if is_valid_repo_slug(full_name) else "")
        safe_home = sanitize_http_url(homepage) if homepage else ""
        safe_rel_url = sanitize_http_url(latest_release_url) if latest_release_url else ""
        topic_list = [str(t).strip() for t in (topics or []) if str(t).strip()][:16]
        self._db.execute(
            """
            MERGE (r:Repo {full_name: $full_name})
            SET r.description = CASE WHEN $description <> '' THEN $description ELSE coalesce(r.description, '') END,
                r.default_branch = CASE WHEN $default_branch <> '' THEN $default_branch ELSE coalesce(r.default_branch, 'main') END,
                r.url = CASE WHEN $url <> '' THEN $url ELSE coalesce(r.url, '') END,
                r.homepage = CASE WHEN $homepage <> '' THEN $homepage ELSE coalesce(r.homepage, '') END,
                r.ingested_at = CASE WHEN $ingested_at <> '' THEN $ingested_at ELSE coalesce(r.ingested_at, '') END,
                r.open_prs_truncated = CASE WHEN $open_prs_truncated THEN true ELSE coalesce(r.open_prs_truncated, false) END,
                r.language = CASE WHEN $language <> '' THEN $language ELSE coalesce(r.language, '') END,
                r.stars = CASE WHEN $stars > 0 THEN $stars ELSE coalesce(r.stars, 0) END,
                r.created_at = CASE WHEN $created_at <> '' THEN $created_at ELSE coalesce(r.created_at, '') END,
                r.topics = CASE WHEN size($topics) > 0 THEN $topics ELSE coalesce(r.topics, []) END,
                r.tier = CASE WHEN $tier <> '' THEN $tier ELSE coalesce(r.tier, '') END,
                r.inclusion_reason = CASE WHEN $inclusion_reason <> '' THEN $inclusion_reason ELSE coalesce(r.inclusion_reason, '') END,
                r.total_merged_prs = CASE WHEN $total_merged_prs > 0 THEN $total_merged_prs ELSE coalesce(r.total_merged_prs, 0) END,
                r.total_open_prs = CASE WHEN $total_open_prs > 0 THEN $total_open_prs ELSE coalesce(r.total_open_prs, 0) END,
                r.total_commits = CASE WHEN $total_commits > 0 THEN $total_commits ELSE coalesce(r.total_commits, 0) END,
                r.total_releases = CASE WHEN $total_releases > 0 THEN $total_releases ELSE coalesce(r.total_releases, 0) END,
                r.latest_tag = CASE WHEN $latest_tag <> '' THEN $latest_tag ELSE coalesce(r.latest_tag, '') END,
                r.latest_release_url = CASE WHEN $latest_release_url <> '' THEN $latest_release_url ELSE coalesce(r.latest_release_url, '') END,
                r.metrics_source = CASE WHEN $metrics_source <> '' THEN $metrics_source ELSE coalesce(r.metrics_source, '') END
            """,
            {
                "full_name": full_name,
                "description": description,
                "default_branch": default_branch,
                "url": safe_url,
                "homepage": safe_home,
                "ingested_at": ingested_at,
                "open_prs_truncated": bool(open_prs_truncated),
                "language": language.strip(),
                "stars": int(stars),
                "created_at": created_at.strip(),
                "topics": topic_list,
                "tier": tier.strip(),
                "inclusion_reason": inclusion_reason.strip(),
                "total_merged_prs": int(total_merged_prs),
                "total_open_prs": int(total_open_prs),
                "total_commits": int(total_commits),
                "total_releases": int(total_releases),
                "latest_tag": latest_tag.strip(),
                "latest_release_url": safe_rel_url,
                "metrics_source": metrics_source.strip(),
            },
        )

    def upsert_person(
        self,
        login: str,
        name: str = "",
        github_association: str = "",
        bio: str = "",
        url: str = "",
    ) -> None:
        norm_login = login.strip().lstrip("@")
        if not norm_login:
            return
        safe_url = sanitize_http_url(url) or f"https://github.com/{norm_login}"
        self._db.execute(
            """
            MERGE (p:Person {login: $login})
            SET p.name = CASE WHEN $name <> '' THEN $name ELSE coalesce(p.name, '') END,
                p.github_association = CASE
                    WHEN $assoc <> '' THEN $assoc
                    ELSE coalesce(p.github_association, '')
                END,
                p.bio = CASE WHEN $bio <> '' THEN $bio ELSE coalesce(p.bio, '') END,
                p.url = CASE WHEN $url <> '' THEN $url ELSE coalesce(p.url, '') END
            """,
            {
                "login": norm_login,
                "name": name.strip(),
                "assoc": github_association.strip(),
                "bio": bio.strip()[:300],
                "url": safe_url,
            },
        )

    def upsert_file(
        self,
        path: str,
        language: str = "",
        category: str = "",
        exists_in_head: bool = True,
    ) -> None:
        clean_path = normalize_repo_path(path)
        if not clean_path:
            return
        search_text = clean_path.replace("/", " ").replace("_", " ").replace("-", " ")
        self._db.execute(
            """
            MERGE (f:File {path: $path})
            SET f.language = CASE WHEN $lang <> '' THEN $lang ELSE coalesce(f.language, '') END,
                f.category = CASE WHEN $cat <> '' THEN $cat ELSE coalesce(f.category, '') END,
                f.exists_in_head = $exists_in_head,
                f.search_text = $search_text
            """,
            {
                "path": clean_path,
                "lang": language,
                "cat": category,
                "exists_in_head": exists_in_head,
                "search_text": search_text,
            },
        )

    def upsert_workflow(
        self,
        name: str,
        path: str,
        triggers: list[str] | None = None,
        *,
        concurrency_group: str = "",
        writes_branches: list[str] | None = None,
        job_needs_cycles: list[str] | None = None,
    ) -> None:
        clean_path = normalize_repo_path(path)
        self._db.execute(
            """
            MERGE (w:Workflow {path: $path})
            SET w.name = $name,
                w.triggers = $triggers,
                w.concurrency_group = $concurrency_group,
                w.writes_branches = $writes_branches,
                w.job_needs_cycles = $job_needs_cycles
            """,
            {
                "path": clean_path,
                "name": name.strip() or clean_path,
                "triggers": triggers or [],
                "concurrency_group": concurrency_group.strip(),
                "writes_branches": sorted({b.strip() for b in (writes_branches or []) if b.strip()}),
                "job_needs_cycles": [c.strip() for c in (job_needs_cycles or []) if c.strip()],
            },
        )

    def upsert_issue(
        self,
        repo: str,
        number: int,
        title: str,
        state: str,
        body: str = "",
        labels: list[str] | None = None,
        url: str = "",
        created_at: str = "",
        updated_at: str = "",
        author: str = "",
        author_association: str = "",
        assignees: list[str] | None = None,
        comment_count: int = 0,
        claim_signals: list[str] | None = None,
        deprecation_signals: list[str] | None = None,
        epic_health_signals: list[str] | None = None,
        mentioned_dirs: list[str] | None = None,
    ) -> None:
        key = f"{repo}#{number}"
        author_clean = author.strip().lstrip("@")
        label_list = labels or []
        assignee_list = [str(a).strip().lstrip("@") for a in (assignees or []) if str(a).strip()]
        claim_list = [str(c).strip() for c in (claim_signals or []) if str(c).strip()][:5]
        dep_list = [str(d).strip() for d in (deprecation_signals or []) if str(d).strip()][:5]
        epic_health_list = [str(e).strip() for e in (epic_health_signals or []) if str(e).strip()][:5]
        dir_list = sorted({normalize_repo_path(d).rstrip("/") for d in (mentioned_dirs or []) if normalize_repo_path(d).rstrip("/")})[:25]
        safe_url = sanitize_http_url(url) or (
            f"https://github.com/{repo}/issues/{number}" if is_valid_repo_slug(repo) else ""
        )
        snippet = body[:1500]
        search_text = f"{title} {' '.join(label_list)} {snippet}".strip()
        emb = embed_text(search_text, EMBEDDING_DIM)
        self._db.execute(
            """
            MERGE (i:Issue {key: $key})
            SET i.repo = $repo,
                i.number = $number,
                i.title = $title,
                i.state = $state,
                i.author = CASE WHEN $author <> '' THEN $author ELSE coalesce(i.author, '') END,
                i.labels = $labels,
                i.url = $url,
                i.created_at = $created_at,
                i.updated_at = $updated_at,
                i.assignees = $assignees,
                i.comment_count = $comment_count,
                i.claim_signals = $claim_signals,
                i.deprecation_signals = $deprecation_signals,
                i.epic_health_signals = $epic_health_signals,
                i.mentioned_dirs = $mentioned_dirs,
                i.search_text = $search_text,
                i.embedding = vector($emb, $dim, FLOAT32)
            """,
            {
                "key": key,
                "repo": repo,
                "number": int(number),
                "title": title,
                "state": state.lower(),
                "author": author_clean,
                "labels": label_list,
                "url": safe_url,
                "created_at": created_at,
                "updated_at": updated_at,
                "assignees": assignee_list,
                "comment_count": int(comment_count),
                "claim_signals": claim_list,
                "deprecation_signals": dep_list,
                "epic_health_signals": epic_health_list,
                "mentioned_dirs": dir_list,
                "search_text": search_text,
                "emb": emb,
                "dim": EMBEDDING_DIM,
            },
        )
        if author_clean:
            self.upsert_person(author_clean, github_association=author_association)
            self._db.execute(
                """
                MATCH (p:Person {login: $login}), (i:Issue {key: $key})
                MERGE (p)-[:AUTHORED]->(i)
                """,
                {"login": author_clean, "key": key},
            )

    def upsert_pr(
        self,
        repo: str,
        number: int,
        title: str,
        state: str,
        body: str = "",
        labels: list[str] | None = None,
        url: str = "",
        created_at: str = "",
        updated_at: str = "",
        merged_at: str = "",
        author: str = "",
        author_association: str = "",
        draft: bool = False,
        base_ref: str = "",
        head_ref: str = "",
        files: list[str] | None = None,
    ) -> None:
        key = f"{repo}#{number}"
        author_clean = author.strip().lstrip("@")
        label_list = labels or []
        file_list = [normalize_repo_path(f) for f in (files or []) if normalize_repo_path(f)]
        norm_state = "merged" if merged_at else state.lower()
        safe_url = sanitize_http_url(url) or (
            f"https://github.com/{repo}/pull/{number}" if is_valid_repo_slug(repo) else ""
        )
        snippet = body[:1500]
        file_tokens = " ".join(file_list[:40])
        search_text = f"{title} {' '.join(label_list)} {file_tokens} {snippet}".strip()
        emb = embed_text(search_text, EMBEDDING_DIM)
        self._db.execute(
            """
            MERGE (p:PullRequest {key: $key})
            SET p.repo = $repo,
                p.number = $number,
                p.title = $title,
                p.state = $state,
                p.author = CASE WHEN $author <> '' THEN $author ELSE coalesce(p.author, '') END,
                p.draft = $draft,
                p.base_ref = $base_ref,
                p.head_ref = $head_ref,
                p.labels = $labels,
                p.url = $url,
                p.created_at = $created_at,
                p.updated_at = $updated_at,
                p.merged_at = $merged_at,
                p.search_text = $search_text,
                p.embedding = vector($emb, $dim, FLOAT32)
            """,
            {
                "key": key,
                "repo": repo,
                "number": int(number),
                "title": title,
                "state": norm_state,
                "author": author_clean,
                "draft": bool(draft),
                "base_ref": base_ref.strip(),
                "head_ref": head_ref.strip(),
                "labels": label_list,
                "url": safe_url,
                "created_at": created_at,
                "updated_at": updated_at,
                "merged_at": merged_at,
                "search_text": search_text,
                "emb": emb,
                "dim": EMBEDDING_DIM,
            },
        )
        if author_clean:
            self.upsert_person(author_clean, github_association=author_association)
            self._db.execute(
                """
                MATCH (u:Person {login: $login}), (p:PullRequest {key: $key})
                MERGE (u)-[:AUTHORED]->(p)
                """,
                {"login": author_clean, "key": key},
            )
        for path in file_list:
            self.link_pr_touches(key, path)

    # --- Relationship helpers ---

    def link_pr_touches(
        self,
        pr_key: str,
        file_path: str,
        additions: int = 0,
        deletions: int = 0,
        status: str = "modified",
        hunks: list[str] | None = None,
    ) -> None:
        clean_path = normalize_repo_path(file_path)
        if not clean_path:
            return
        self.upsert_file(clean_path)
        hunk_list = [str(h).strip() for h in (hunks or []) if str(h).strip()][:24]
        self._db.execute(
            """
            MATCH (p:PullRequest {key: $pr_key}), (f:File {path: $path})
            MERGE (p)-[r:TOUCHES]->(f)
            SET r.additions = $additions,
                r.deletions = $deletions,
                r.status = $status,
                r.hunks = $hunks
            """,
            {
                "pr_key": pr_key,
                "path": clean_path,
                "additions": int(additions),
                "deletions": int(deletions),
                "status": status,
                "hunks": hunk_list,
            },
        )

    def link_reviewed(
        self,
        login: str,
        pr_key: str,
        state: str = "COMMENTED",
        github_association: str = "",
        submitted_at: str = "",
    ) -> None:
        norm_login = login.strip().lstrip("@")
        if not norm_login:
            return
        self.upsert_person(norm_login, github_association=github_association)
        self._db.execute(
            """
            MATCH (u:Person {login: $login}), (p:PullRequest {key: $pr_key})
            MERGE (u)-[r:REVIEWED]->(p)
            SET r.state = $state,
                r.submitted_at = $submitted_at,
                r.count = coalesce(r.count, 0) + 1
            """,
            {
                "login": norm_login,
                "pr_key": pr_key,
                "state": state.upper(),
                "submitted_at": submitted_at,
            },
        )

    def link_pr_issue(self, pr_key: str, issue_key: str, rel_type: str = "MENTIONS") -> None:
        if rel_type not in ("MENTIONS", "CLOSES"):
            raise ValueError(f"Unsupported PR->Issue relationship: {rel_type}")
        query = (
            f"MATCH (p:PullRequest {{key: $pr_key}}), (i:Issue {{key: $issue_key}}) "
            f"MERGE (p)-[:{rel_type}]->(i)"
        )
        self._db.execute(query, {"pr_key": pr_key, "issue_key": issue_key})

    def link_issue_partially_addressed_by(
        self,
        issue_key: str,
        pr_key: str,
        *,
        actor: str = "",
        referenced_at: str = "",
    ) -> None:
        self._db.execute(
            """
            MATCH (i:Issue {key: $issue_key}), (p:PullRequest {key: $pr_key})
            MERGE (i)-[r:PARTIALLY_ADDRESSED_BY]->(p)
            SET r.actor = $actor, r.referenced_at = $ref_at
            """,
            {
                "issue_key": issue_key,
                "pr_key": pr_key,
                "actor": actor.strip().lstrip("@"),
                "ref_at": referenced_at.strip(),
            },
        )

    def link_issue_mentions_issue(self, src_key: str, dst_key: str) -> None:
        if src_key == dst_key:
            return
        self._db.execute(
            """
            MATCH (a:Issue {key: $src}), (b:Issue {key: $dst})
            MERGE (a)-[:MENTIONS]->(b)
            """,
            {"src": src_key, "dst": dst_key},
        )

    def link_issue_mentions_pr(self, issue_key: str, pr_key: str) -> None:
        self._db.execute(
            """
            MATCH (i:Issue {key: $issue_key}), (p:PullRequest {key: $pr_key})
            MERGE (i)-[:MENTIONS]->(p)
            """,
            {"issue_key": issue_key, "pr_key": pr_key},
        )

    def link_issue_part_of(self, child_key: str, parent_key: str) -> None:
        if child_key == parent_key:
            return
        self._db.execute(
            """
            MATCH (c:Issue {key: $child}), (p:Issue {key: $parent})
            MERGE (c)-[:PART_OF]->(p)
            """,
            {"child": child_key, "parent": parent_key},
        )

    def link_pr_mentions_pr(self, src_key: str, dst_key: str) -> None:
        if src_key == dst_key:
            return
        self._db.execute(
            """
            MATCH (a:PullRequest {key: $src}), (b:PullRequest {key: $dst})
            MERGE (a)-[:MENTIONS]->(b)
            """,
            {"src": src_key, "dst": dst_key},
        )

    def link_pr_in_repo(self, pr_key: str, repo: str) -> None:
        self.upsert_repo(repo)
        self._db.execute(
            """
            MATCH (p:PullRequest {key: $pr_key}), (r:Repo {full_name: $repo})
            MERGE (p)-[:IN_REPO]->(r)
            """,
            {"pr_key": pr_key, "repo": repo},
        )

    def link_issue_in_repo(self, issue_key: str, repo: str) -> None:
        self.upsert_repo(repo)
        self._db.execute(
            """
            MATCH (i:Issue {key: $issue_key}), (r:Repo {full_name: $repo})
            MERGE (i)-[:IN_REPO]->(r)
            """,
            {"issue_key": issue_key, "repo": repo},
        )

    def upsert_external_ref(
        self,
        *,
        repo: str,
        number: int,
        kind: str = "issue",
        title: str = "",
        state: str = "open",
        draft: bool = False,
        author: str = "",
        url: str = "",
        referenced_at: str = "",
    ) -> str:
        """Upsert a canonical external-repo Issue/PR reference without colliding with local Issue/PR numbers."""
        clean_repo = repo.strip()
        if not is_valid_repo_slug(clean_repo) or int(number) <= 0:
            return ""
        clean_kind = "pr" if str(kind).strip().lower() == "pr" else "issue"
        key = f"{clean_repo}#{int(number)}"
        default_url = (
            f"https://github.com/{clean_repo}/pull/{int(number)}"
            if clean_kind == "pr"
            else f"https://github.com/{clean_repo}/issues/{int(number)}"
        )
        safe_url = sanitize_http_url(url) or default_url
        self._db.execute(
            """
            MERGE (e:ExternalRef {key: $key})
            SET e.repo = $repo,
                e.number = $number,
                e.kind = $kind,
                e.title = CASE WHEN $title <> '' THEN $title ELSE coalesce(e.title, '') END,
                e.state = CASE WHEN $state <> '' THEN $state ELSE coalesce(e.state, 'open') END,
                e.draft = $draft,
                e.author = CASE WHEN $author <> '' THEN $author ELSE coalesce(e.author, '') END,
                e.url = CASE WHEN $url <> '' THEN $url ELSE coalesce(e.url, '') END,
                e.referenced_at = CASE WHEN $referenced_at <> '' THEN $referenced_at ELSE coalesce(e.referenced_at, '') END
            """,
            {
                "key": key,
                "repo": clean_repo,
                "number": int(number),
                "kind": clean_kind,
                "title": title.strip()[:300],
                "state": str(state or "open").strip().lower(),
                "draft": bool(draft),
                "author": author.strip().lstrip("@"),
                "url": safe_url,
                "referenced_at": referenced_at.strip(),
            },
        )
        return key

    def link_external_cross_ref(
        self,
        ext_key: str,
        target_key: str,
        *,
        target_label: str = "Issue",
        actor: str = "",
        created_at: str = "",
    ) -> None:
        """Link (:ExternalRef)-[:CROSS_REFERENCES]->(:Issue|:PullRequest)."""
        if target_label not in ("Issue", "PullRequest"):
            raise ValueError(f"Unsupported cross-reference target label: {target_label}")
        if not ext_key or not target_key:
            return
        self._db.execute(
            f"""
            MATCH (e:ExternalRef {{key: $ext_key}}), (t:{target_label} {{key: $target_key}})
            MERGE (e)-[r:CROSS_REFERENCES]->(t)
            SET r.actor = CASE WHEN $actor <> '' THEN $actor ELSE coalesce(r.actor, '') END,
                r.created_at = CASE WHEN $created_at <> '' THEN $created_at ELSE coalesce(r.created_at, '') END
            """,
            {
                "ext_key": ext_key,
                "target_key": target_key,
                "actor": actor.strip().lstrip("@"),
                "created_at": created_at.strip(),
            },
        )

    def upsert_repo_artifact(
        self,
        repo: str,
        *,
        kind: str,
        name: str,
        registry_url: str = "",
        verified: bool = True,
    ) -> None:
        """Create ONE canonical (:Artifact) per (repo, kind) and link (:Repo)-[:SHIPS]->(:Artifact)."""
        clean_kind = kind.strip().lower()
        clean_name = name.strip()
        if not repo or not clean_kind or not clean_name:
            return
        self.upsert_repo(repo)
        # Canonical key enforces uniqueness per (repo, kind) — never duplicate MCP/PyPI pills!
        key = f"{repo}:{clean_kind}"
        safe_url = sanitize_http_url(registry_url)
        self._db.execute(
            """
            MERGE (a:Artifact {key: $key})
            SET a.kind = $kind,
                a.name = $name,
                a.registry_url = $url,
                a.verified = $verified
            WITH a
            MATCH (r:Repo {full_name: $repo})
            MERGE (r)-[:SHIPS]->(a)
            """,
            {
                "key": key,
                "kind": clean_kind,
                "name": clean_name,
                "url": safe_url,
                "verified": bool(verified),
                "repo": repo,
            },
        )

    def link_contributed_to(
        self,
        login: str,
        repo: str,
        *,
        external: bool = False,
        first_activity: str = "",
        last_activity: str = "",
        first_commit_at: str = "",
        commit_count: int = 0,
    ) -> None:
        norm_login = login.strip().lstrip("@")
        if not norm_login or not repo:
            return
        self.upsert_person(norm_login)
        self.upsert_repo(repo)
        self._db.execute(
            """
            MATCH (u:Person {login: $login}), (r:Repo {full_name: $repo})
            MERGE (u)-[c:CONTRIBUTED_TO]->(r)
            SET c.external = $external,
                c.first_activity = CASE
                    WHEN $first_act <> '' AND (coalesce(c.first_activity, '') = '' OR $first_act < c.first_activity)
                    THEN $first_act ELSE coalesce(c.first_activity, '')
                END,
                c.last_activity = CASE
                    WHEN $last_act <> '' AND $last_act > coalesce(c.last_activity, '')
                    THEN $last_act ELSE coalesce(c.last_activity, '')
                END,
                c.first_commit_at = CASE
                    WHEN $first_commit <> '' THEN $first_commit ELSE coalesce(c.first_commit_at, '')
                END,
                c.commit_count = CASE
                    WHEN $commit_count > 0 THEN $commit_count ELSE coalesce(c.commit_count, 0)
                END
            """,
            {
                "login": norm_login,
                "repo": repo,
                "external": bool(external),
                "first_act": first_activity.strip(),
                "last_act": last_activity.strip(),
                "first_commit": first_commit_at.strip(),
                "commit_count": int(commit_count),
            },
        )

    def link_issue_mentions_file(self, issue_key: str, file_path: str) -> None:
        clean_path = normalize_repo_path(file_path)
        if not clean_path:
            return
        self.upsert_file(clean_path)
        self._db.execute(
            """
            MATCH (i:Issue {key: $issue_key}), (f:File {path: $path})
            MERGE (i)-[:MENTIONS_FILE]->(f)
            """,
            {"issue_key": issue_key, "path": clean_path},
        )

    def link_issue_mentions_dir(self, issue_key: str, dir_prefix: str) -> None:
        clean_dir = normalize_repo_path(dir_prefix).rstrip("/")
        if not clean_dir:
            return
        self._db.execute(
            """
            MERGE (d:Directory {path: $path})
            WITH d
            MATCH (i:Issue {key: $issue_key})
            MERGE (i)-[:MENTIONS_DIR]->(d)
            """,
            {"issue_key": issue_key, "path": clean_dir},
        )

    def link_governs(
        self,
        login: str,
        repo: str,
        role: str,
        source_file: str,
        display_name: str = "",
    ) -> None:
        norm_login = login.strip().lstrip("@")
        if not norm_login:
            return
        self.upsert_person(norm_login, name=display_name)
        self.upsert_repo(repo)
        self._db.execute(
            """
            MATCH (u:Person {login: $login}), (r:Repo {full_name: $repo})
            MERGE (u)-[g:GOVERNS]->(r)
            SET g.role = $role,
                g.source_file = $source_file
            """,
            {
                "login": norm_login,
                "repo": repo,
                "role": role,
                "source_file": source_file,
            },
        )

    def link_owns_path(self, login: str, file_path: str, pattern: str) -> None:
        norm_login = login.strip().lstrip("@")
        clean_path = normalize_repo_path(file_path)
        if not norm_login or not clean_path:
            return
        self.upsert_person(norm_login)
        self.upsert_file(clean_path)
        self._db.execute(
            """
            MATCH (u:Person {login: $login}), (f:File {path: $path})
            MERGE (u)-[o:OWNS_PATH]->(f)
            SET o.pattern = $pattern
            """,
            {"login": norm_login, "path": clean_path, "pattern": pattern},
        )

    def link_file_reference(self, src_path: str, dst_path: str, kind: str = "import") -> None:
        src = normalize_repo_path(src_path)
        dst = normalize_repo_path(dst_path)
        if not src or not dst or src == dst:
            return
        self.upsert_file(src)
        self.upsert_file(dst)
        self._db.execute(
            """
            MATCH (a:File {path: $src}), (b:File {path: $dst})
            MERGE (a)-[r:REFERENCES]->(b)
            SET r.kind = $kind
            """,
            {"src": src, "dst": dst, "kind": kind},
        )

    def link_file_tests(self, test_path: str, target_path: str) -> None:
        src = normalize_repo_path(test_path)
        dst = normalize_repo_path(target_path)
        if not src or not dst or src == dst:
            return
        self.upsert_file(src)
        self.upsert_file(dst)
        self._db.execute(
            """
            MATCH (t:File {path: $src}), (f:File {path: $dst})
            MERGE (t)-[:TESTS]->(f)
            """,
            {"src": src, "dst": dst},
        )

    def link_workflow_calls_file(self, workflow_path: str, file_path: str) -> None:
        wf = normalize_repo_path(workflow_path)
        fp = normalize_repo_path(file_path)
        if not wf or not fp:
            return
        self.upsert_file(fp)
        self._db.execute(
            """
            MATCH (w:Workflow {path: $wf}), (f:File {path: $fp})
            MERGE (w)-[:CALLS_FILE]->(f)
            """,
            {"wf": wf, "fp": fp},
        )

    def link_workflow_calls_workflow(
        self,
        caller_path: str,
        callee_path: str,
        kind: str = "workflow_call",
    ) -> None:
        caller = normalize_repo_path(caller_path)
        callee = normalize_repo_path(callee_path)
        if not caller or not callee:
            return
        self._db.execute(
            """
            MERGE (a:Workflow {path: $caller})
            MERGE (b:Workflow {path: $callee})
            MERGE (a)-[r:CALLS_WORKFLOW]->(b)
            SET r.kind = $kind
            """,
            {"caller": caller, "callee": callee, "kind": kind},
        )

    def link_co_changed(self, path_a: str, path_b: str, count: int) -> None:
        a = normalize_repo_path(path_a)
        b = normalize_repo_path(path_b)
        if not a or not b or a == b:
            return
        first, second = sorted((a, b))
        self.upsert_file(first)
        self.upsert_file(second)
        self._db.execute(
            """
            MATCH (x:File {path: $a}), (y:File {path: $b})
            MERGE (x)-[r:CO_CHANGED_WITH]->(y)
            SET r.count = $count
            """,
            {"a": first, "b": second, "count": int(count)},
        )

    def mark_missing_workflow_ref(self, file_path: str, missing_workflow_name: str) -> None:
        clean_path = normalize_repo_path(file_path)
        if not clean_path or not missing_workflow_name:
            return
        self.upsert_file(clean_path)
        self._db.execute(
            """
            MATCH (f:File {path: $path})
            SET f.missing_workflow_ref = $wf_name
            """,
            {"path": clean_path, "wf_name": missing_workflow_name},
        )

    def upsert_security_finding(
        self,
        *,
        rule_id: str,
        severity: str,
        file_path: str,
        line: int,
        message: str,
        remediation: str = "",
        tool: str = "ai-sec-gate",
        language: str = "",
    ) -> None:
        clean_path = normalize_repo_path(file_path)
        if not clean_path or not rule_id:
            return
        self.upsert_file(clean_path)
        key = f"{tool}:{rule_id}:{clean_path}:{int(line)}"
        self._db.execute(
            """
            MERGE (sf:SecurityFinding {key: $key})
            SET sf.rule_id = $rule_id,
                sf.severity = $severity,
                sf.path = $path,
                sf.line = $line,
                sf.message = $message,
                sf.remediation = $remediation,
                sf.tool = $tool,
                sf.language = $language
            """,
            {
                "key": key,
                "rule_id": rule_id.strip(),
                "severity": severity.strip().upper(),
                "path": clean_path,
                "line": int(line),
                "message": message.strip(),
                "remediation": remediation.strip(),
                "tool": tool.strip(),
                "language": language.strip(),
            },
        )
        self._db.execute(
            """
            MATCH (sf:SecurityFinding {key: $key}), (f:File {path: $path})
            MERGE (sf)-[:FOUND_IN]->(f)
            """,
            {"key": key, "path": clean_path},
        )

    def stats(self) -> dict[str, Any]:
        """Return node and relationship counts grouped by label/type."""
        node_rows = self.execute(
            "MATCH (n) UNWIND labels(n) AS label RETURN label, count(*) AS count ORDER BY count DESC"
        )
        edge_rows = self.execute(
            "MATCH ()-[r]->() RETURN type(r) AS rel_type, count(*) AS count ORDER BY count DESC"
        )
        return {
            "nodes": {row["label"]: row["count"] for row in node_rows},
            "edges": {row["rel_type"]: row["count"] for row in edge_rows},
            "total_nodes": sum(row["count"] for row in node_rows),
            "total_edges": sum(row["count"] for row in edge_rows),
        }
