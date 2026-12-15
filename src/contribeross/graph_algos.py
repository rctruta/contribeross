"""Graph algorithms for DAG validation, cycle detection, workflow contention, and PR conflict islands.

All algorithms run deterministically in O(V + E) time with zero external dependencies
and iterative traversal (immune to Python recursion limits on large repository graphs).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
import time
from typing import Any

from pydantic import BaseModel, Field

from contribeross.graph import ContriberossGraph


class CycleFinding(BaseModel):
    domain: str
    cycle_path: list[str] = Field(default_factory=list)
    members: list[str] = Field(default_factory=list)
    edge_kinds: list[str] = Field(default_factory=list)
    severity: str = "MEDIUM"
    detail: str = ""


class WorkflowContentionFinding(BaseModel):
    resource_kind: str
    resource: str
    workflows: list[str] = Field(default_factory=list)
    concurrency_groups: list[str] = Field(default_factory=list)
    severity: str = "HIGH"
    recommendation: str = ""


class ConflictIsland(BaseModel):
    island_id: int
    pr_numbers: list[int] = Field(default_factory=list)
    shared_files: list[str] = Field(default_factory=list)
    recommended_merge_order: list[dict[str, Any]] = Field(default_factory=list)


class GraphHealthReport(BaseModel):
    repo: str = ""
    is_code_dag: bool = True
    is_workflow_dag: bool = True
    code_import_cycles: list[CycleFinding] = Field(default_factory=list)
    workflow_cycles: list[CycleFinding] = Field(default_factory=list)
    workflow_job_cycles: list[CycleFinding] = Field(default_factory=list)
    workflow_contention: list[WorkflowContentionFinding] = Field(default_factory=list)
    pr_conflict_islands: list[ConflictIsland] = Field(default_factory=list)
    elapsed_ms: float = 0.0


def tarjan_scc(nodes: Iterable[str], adj: Mapping[str, Iterable[str]]) -> list[list[str]]:
    """Iterative Tarjan's Strongly Connected Components in O(V + E) time."""
    all_nodes: set[str] = set(nodes)
    norm_adj: dict[str, list[str]] = {}
    for u, nbrs in adj.items():
        all_nodes.add(u)
        cleaned = sorted(set(nbrs))
        norm_adj[u] = cleaned
        all_nodes.update(cleaned)

    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[list[str]] = []

    for root in sorted(all_nodes):
        if root in indices:
            continue
        call_stack: list[tuple[str, int]] = [(root, 0)]
        indices[root] = lowlink[root] = index_counter
        index_counter += 1
        tarjan_stack.append(root)
        on_stack.add(root)

        while call_stack:
            v, next_idx = call_stack[-1]
            nbrs = norm_adj.get(v, [])
            if next_idx < len(nbrs):
                call_stack[-1] = (v, next_idx + 1)
                w = nbrs[next_idx]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(sorted(comp))

    sccs.sort(key=lambda comp: (-len(comp), comp[0]))
    return sccs


def _shortest_cycle_in_scc(scc: list[str], adj: Mapping[str, set[str]]) -> list[str]:
    """Reconstruct a deterministic shortest cycle `[start, ..., start]` inside a cyclic SCC."""
    scc_set = set(scc)
    start = scc[0]
    if start in adj.get(start, set()):
        return [start, start]

    parent: dict[str, str] = {}
    queue: deque[str] = deque()
    for nbr in sorted(adj.get(start, set()) & scc_set):
        parent[nbr] = start
        queue.append(nbr)

    while queue:
        cur = queue.popleft()
        for nbr in sorted(adj.get(cur, set()) & scc_set):
            if nbr == start:
                path = [start]
                node = cur
                while node != start:
                    path.append(node)
                    node = parent[node]
                path.append(start)
                path.reverse()
                return path
            if nbr not in parent:
                parent[nbr] = cur
                queue.append(nbr)
    return [*scc, start]


def find_cycles(adj: Mapping[str, Iterable[str]]) -> list[tuple[list[str], list[str]]]:
    """Return list of `(representative_cycle_path, full_scc_members)` for all directed cycles."""
    adj_sets: dict[str, set[str]] = {u: set(nbrs) for u, nbrs in adj.items()}
    sccs = tarjan_scc(adj_sets.keys(), adj_sets)
    cycles: list[tuple[list[str], list[str]]] = []
    for scc in sccs:
        if len(scc) >= 2 or (len(scc) == 1 and scc[0] in adj_sets.get(scc[0], set())):
            rep = _shortest_cycle_in_scc(scc, adj_sets)
            cycles.append((rep, scc))
    return cycles


def detect_code_import_cycles(
    graph: ContriberossGraph,
    *,
    filter_files: Iterable[str] | None = None,
) -> list[CycleFinding]:
    """Detect circular code/module dependency cycles across `(:File)-[:REFERENCES]->(:File)`."""
    rows = graph.execute(
        """
        MATCH (a:File)-[r:REFERENCES]->(b:File)
        RETURN a.path AS src, b.path AS dst, coalesce(r.kind, 'import') AS kind
        """
    )
    adj: dict[str, set[str]] = {}
    edge_kinds: dict[tuple[str, str], set[str]] = {}
    for row in rows:
        src = str(row.get("src") or "").strip()
        dst = str(row.get("dst") or "").strip()
        kind = str(row.get("kind") or "import").strip()
        if not src or not dst:
            continue
        adj.setdefault(src, set()).add(dst)
        adj.setdefault(dst, set())
        edge_kinds.setdefault((src, dst), set()).add(kind)

    filter_set = {str(p).strip().lstrip("./") for p in (filter_files or []) if str(p).strip()}
    findings: list[CycleFinding] = []
    for cycle_path, members in find_cycles(adj):
        if filter_set and not (set(members) & filter_set):
            continue
        kinds: set[str] = set()
        for a, b in zip(cycle_path, cycle_path[1:], strict=False):
            kinds.update(edge_kinds.get((a, b), set()))
        chain = " -> ".join(cycle_path)
        findings.append(
            CycleFinding(
                domain="code_import",
                cycle_path=cycle_path,
                members=members,
                edge_kinds=sorted(kinds) or ["import"],
                severity="HIGH" if len(members) == 1 else "MEDIUM",
                detail=f"Circular code dependency ({len(members)} file(s)): {chain}",
            )
        )
    return findings


def detect_workflow_cycles_and_contention(
    graph: ContriberossGraph,
) -> tuple[list[CycleFinding], list[CycleFinding], list[WorkflowContentionFinding]]:
    """Detect workflow-to-workflow DAG cycles, intra-workflow job `needs:` cycles, and branch-write races."""
    wf_edge_rows = graph.execute(
        """
        MATCH (a:Workflow)-[r:CALLS_WORKFLOW]->(b:Workflow)
        RETURN a.path AS src, b.path AS dst, coalesce(r.kind, 'workflow_call') AS kind
        """
    )
    adj: dict[str, set[str]] = {}
    edge_kinds: dict[tuple[str, str], set[str]] = {}
    for row in wf_edge_rows:
        src = str(row.get("src") or "").strip()
        dst = str(row.get("dst") or "").strip()
        kind = str(row.get("kind") or "workflow_call").strip()
        if not src or not dst:
            continue
        adj.setdefault(src, set()).add(dst)
        adj.setdefault(dst, set())
        edge_kinds.setdefault((src, dst), set()).add(kind)

    wf_cycles: list[CycleFinding] = []
    for cycle_path, members in find_cycles(adj):
        kinds: set[str] = set()
        for a, b in zip(cycle_path, cycle_path[1:], strict=False):
            kinds.update(edge_kinds.get((a, b), set()))
        chain = " -> ".join(cycle_path)
        wf_cycles.append(
            CycleFinding(
                domain="workflow_call",
                cycle_path=cycle_path,
                members=members,
                edge_kinds=sorted(kinds) or ["workflow_call"],
                severity="HIGH",
                detail=f"Workflow trigger/call cycle ({len(members)} workflow(s)): {chain}",
            )
        )

    wf_rows = graph.execute(
        """
        MATCH (w:Workflow)
        RETURN w.path AS path,
               coalesce(w.name, '') AS name,
               coalesce(w.concurrency_group, '') AS concurrency_group,
               coalesce(w.writes_branches, []) AS writes_branches,
               coalesce(w.job_needs_cycles, []) AS job_needs_cycles
        """
    )
    job_cycles: list[CycleFinding] = []
    branch_writers: dict[str, list[tuple[str, str]]] = {}

    for row in wf_rows:
        wf_path = str(row.get("path") or "").strip()
        conc = str(row.get("concurrency_group") or "").strip()
        for cyc_str in row.get("job_needs_cycles") or []:
            text = str(cyc_str).strip()
            if not text:
                continue
            parts = [p.strip() for p in text.split("->") if p.strip()]
            job_cycles.append(
                CycleFinding(
                    domain="workflow_job_needs",
                    cycle_path=parts,
                    members=sorted(set(parts)),
                    edge_kinds=["job_needs"],
                    severity="HIGH",
                    detail=f"Job `needs:` cycle in {wf_path}: {text}",
                )
            )
        for br in row.get("writes_branches") or []:
            branch = str(br).strip()
            if branch:
                branch_writers.setdefault(branch, []).append((wf_path, conc))

    contention: list[WorkflowContentionFinding] = []
    for branch, writers in sorted(branch_writers.items()):
        uniq_wfs = sorted({w for w, _ in writers})
        if len(uniq_wfs) < 2:
            continue
        conc_groups = sorted({c for _, c in writers if c})
        has_unguarded = any(not c for _, c in writers)
        if has_unguarded or len(conc_groups) > 1:
            contention.append(
                WorkflowContentionFinding(
                    resource_kind="branch_write",
                    resource=branch,
                    workflows=uniq_wfs,
                    concurrency_groups=conc_groups,
                    severity="HIGH",
                    recommendation=(
                        f"Add a shared `concurrency.group` across {', '.join(uniq_wfs)} "
                        f"to prevent concurrent pushes/races on branch `{branch}`."
                    ),
                )
            )

    return wf_cycles, job_cycles, contention


def detect_pr_conflict_islands(graph: ContriberossGraph) -> list[ConflictIsland]:
    """Group mutually overlapping open PRs into connected components (Union-Find) with merge ordering."""
    rows = graph.execute(
        """
        MATCH (p:PullRequest {state: 'open'})-[:TOUCHES]->(f:File)
        OPTIONAL MATCH (:Person)-[rev:REVIEWED]->(p)
        RETURN p.number AS number,
               coalesce(p.title, '') AS title,
               coalesce(p.draft, false) AS draft,
               collect(DISTINCT f.path) AS files,
               collect(DISTINCT rev.state) AS rev_states
        """
    )
    pr_meta: dict[int, dict[str, Any]] = {}
    file_to_prs: dict[str, set[int]] = {}
    for row in rows:
        num = row.get("number")
        if num is None:
            continue
        pnum = int(num)
        files = sorted({str(f) for f in (row.get("files") or []) if str(f)})
        pr_meta[pnum] = {
            "number": pnum,
            "title": str(row.get("title") or ""),
            "draft": bool(row.get("draft", False)),
            "approved": "APPROVED" in (row.get("rev_states") or []),
            "files": set(files),
        }
        for fp in files:
            file_to_prs.setdefault(fp, set()).add(pnum)

    # Restrict to files touched by >= 2 open PRs (actual contention edges)
    hot_files = {fp: prs for fp, prs in file_to_prs.items() if len(prs) >= 2}
    if not hot_files:
        return []

    parent: dict[int, int] = {}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for prs in hot_files.values():
        ordered = sorted(prs)
        for p in ordered:
            parent.setdefault(p, p)
        first = ordered[0]
        for other in ordered[1:]:
            _union(first, other)

    comp_prs: dict[int, list[int]] = {}
    for p in sorted(parent):
        comp_prs.setdefault(_find(p), []).append(p)

    islands: list[ConflictIsland] = []
    sorted_comps = sorted(comp_prs.values(), key=lambda ps: (-len(ps), ps[0]))
    for idx, prs in enumerate(sorted_comps, start=1):
        pr_set = set(prs)
        shared = sorted(fp for fp, touched in hot_files.items() if touched & pr_set)
        shared_set = set(shared)

        order_items: list[dict[str, Any]] = []
        for pnum in prs:
            meta = pr_meta[pnum]
            overlap_cnt = len(meta["files"] & shared_set)
            order_items.append(
                {
                    "number": pnum,
                    "title": meta["title"],
                    "draft": meta["draft"],
                    "approved": meta["approved"],
                    "shared_file_count": overlap_cnt,
                }
            )
        # Merge non-draft & approved PRs with smallest shared-file blast radius first
        order_items.sort(
            key=lambda it: (
                1 if it["draft"] else 0,
                0 if it["approved"] else 1,
                int(it["shared_file_count"]),
                int(it["number"]),
            )
        )
        for rank, it in enumerate(order_items, start=1):
            tags: list[str] = []
            if it["approved"]:
                tags.append("approved")
            if it["draft"]:
                tags.append("draft")
            tags.append(f"{it['shared_file_count']} shared file(s)")
            it["reason"] = f"Step {rank}: " + ", ".join(tags)

        islands.append(
            ConflictIsland(
                island_id=idx,
                pr_numbers=prs,
                shared_files=shared,
                recommended_merge_order=order_items,
            )
        )
    return islands


def analyze_repo_graph_health(graph: ContriberossGraph) -> GraphHealthReport:
    """Run all DAG, cycle, workflow contention, and PR conflict-island graph algorithms."""
    t0 = time.perf_counter()
    repo_rows = graph.execute("MATCH (r:Repo) RETURN r.full_name AS name LIMIT 1")
    repo = str(repo_rows[0]["name"]) if repo_rows and repo_rows[0].get("name") else ""

    code_cycles = detect_code_import_cycles(graph)
    wf_cycles, wf_job_cycles, wf_contention = detect_workflow_cycles_and_contention(graph)
    pr_islands = detect_pr_conflict_islands(graph)

    return GraphHealthReport(
        repo=repo,
        is_code_dag=len(code_cycles) == 0,
        is_workflow_dag=(len(wf_cycles) == 0 and len(wf_job_cycles) == 0),
        code_import_cycles=code_cycles,
        workflow_cycles=wf_cycles,
        workflow_job_cycles=wf_job_cycles,
        workflow_contention=wf_contention,
        pr_conflict_islands=pr_islands,
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
    )
