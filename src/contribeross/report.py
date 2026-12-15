"""Deterministic shareable Markdown & JSON report projections from a Relate .rl graph.

The portable `.rl` database is the single source of truth; this module projects
actionable checklists (merge-conflict magnets, dead-code candidates, graph-triaged
security findings, safe-to-pick issues, and hidden governance maintainers) into
reproducible `report.md` and `report.json` outputs for CLI (`contribeross report`)
and Web UI export (`/api/report`).
"""

from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any

from contribeross.graph import ContriberossGraph
from contribeross.graph_algos import analyze_repo_graph_health
from contribeross.handoff import _UNTRUSTED_DATA_NOTICE, _safe_md_link, sanitize_untrusted_md
from contribeross.preflight import repo_hotspots, triage_open_issues
from contribeross.security_overlay import triage_security_findings


def build_repo_report_data(graph: ContriberossGraph, *, triage_limit: int = 25) -> dict[str, Any]:
    """Project all repo-wide health, hotspot, security, and triage signals from a `.rl` graph."""
    t0 = time.perf_counter()
    repo_rows = graph.execute(
        "MATCH (r:Repo) RETURN r.full_name AS name, coalesce(r.ingested_at, '') AS ingested_at LIMIT 1"
    )
    repo_name = str(repo_rows[0]["name"]) if repo_rows and repo_rows[0].get("name") else ""
    ingested_at = str(repo_rows[0]["ingested_at"]) if repo_rows else ""

    pr_counts = graph.execute(
        """
        MATCH (p:PullRequest)
        RETURN sum(CASE WHEN p.state = 'open' THEN 1 ELSE 0 END) AS open_prs,
               sum(CASE WHEN p.state = 'merged' THEN 1 ELSE 0 END) AS merged_prs
        """
    )
    open_prs = int(pr_counts[0]["open_prs"] or 0) if pr_counts else 0
    merged_prs = int(pr_counts[0]["merged_prs"] or 0) if pr_counts else 0

    stats = graph.stats()
    hotspots = repo_hotspots(graph)
    security = triage_security_findings(graph)
    triage = triage_open_issues(graph, limit=max(1, min(int(triage_limit), 100)))
    graph_health = analyze_repo_graph_health(graph)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "repo": repo_name or hotspots.repo or triage.repo,
        "ingested_at": ingested_at,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_ms": elapsed_ms,
        "summary": {
            "total_nodes": int(stats.get("total_nodes", 0)),
            "total_edges": int(stats.get("total_edges", 0)),
            "open_prs": open_prs,
            "merged_prs": merged_prs,
            "total_open_issues": int(triage.total_open_issues),
            "conflict_files": len(hotspots.conflict_files),
            "dead_code_files": len(hotspots.dead_code_files),
            "hidden_maintainers": len(hotspots.hidden_maintainers),
            "coupled_pairs": len(hotspots.coupled_pairs),
            "code_import_cycles": len(graph_health.code_import_cycles),
            "workflow_cycles": len(graph_health.workflow_cycles) + len(graph_health.workflow_job_cycles),
            "workflow_contention": len(graph_health.workflow_contention),
            "pr_conflict_islands": len(graph_health.pr_conflict_islands),
            "security_total": int(security.total_findings),
            "security_actionable": int(security.actionable_count),
            "security_unreferenced": int(security.unreferenced_script_count),
            "security_dead_code": int(security.skipped_dead_code_count),
            "security_open_pr": int(security.skipped_open_pr_count),
        },
        "conflict_files": hotspots.conflict_files,
        "dead_code_files": hotspots.dead_code_files,
        "hidden_maintainers": hotspots.hidden_maintainers,
        "coupled_pairs": hotspots.coupled_pairs,
        "graph_health": graph_health.model_dump(),
        "security": {
            "total_findings": security.total_findings,
            "actionable_count": security.actionable_count,
            "low_priority_count": security.low_priority_count,
            "skipped_open_pr_count": security.skipped_open_pr_count,
            "unreferenced_script_count": security.unreferenced_script_count,
            "skipped_dead_code_count": security.skipped_dead_code_count,
            "findings": [f.model_dump() for f in security.findings],
        },
        "triage": {
            "total_open_issues": triage.total_open_issues,
            "candidates": [c.model_dump() for c in triage.candidates],
        },
    }


def render_repo_report_markdown(data: dict[str, Any]) -> str:
    """Render a repo report dict into a shareable GitHub-flavored Markdown checklist."""
    repo = sanitize_untrusted_md(data.get("repo") or "(unknown repo)", max_len=120)
    ingested_at = sanitize_untrusted_md(data.get("ingested_at") or "unknown", max_len=40)
    generated_at = sanitize_untrusted_md(data.get("generated_at") or "", max_len=40)
    s = data.get("summary") or {}

    lines: list[str] = [
        f"# Repository Preflight Report: `{repo}`",
        "",
        _UNTRUSTED_DATA_NOTICE,
        "",
        f"- **Snapshot watermark (`ingested_at`):** `{ingested_at}`",
        f"- **Report projected at:** `{generated_at}` ({data.get('elapsed_ms', 0)} ms from Relate `.rl`)",
        f"- **Graph scale:** {int(s.get('total_nodes', 0))} nodes · {int(s.get('total_edges', 0))} edges "
        f"({int(s.get('open_prs', 0))} open PRs · {int(s.get('merged_prs', 0))} merged PRs · "
        f"{int(s.get('total_open_issues', 0))} open issues)",
        "",
        "| Metric | Count |",
        "| --- | ---: |",
        f"| Merge-conflict magnets (>=2 open PRs) | {int(s.get('conflict_files', 0))} |",
        f"| Dead-code / orphan script candidates | {int(s.get('dead_code_files', 0))} |",
        f"| Overlaid security findings (actionable / total) | {int(s.get('security_actionable', 0))} / {int(s.get('security_total', 0))} |",
        f"| Hidden governance maintainers | {int(s.get('hidden_maintainers', 0))} |",
        f"| Tightly coupled file pairs | {int(s.get('coupled_pairs', 0))} |",
        f"| Circular code import cycles | {int(s.get('code_import_cycles', 0))} |",
        f"| Workflow DAG cycles / branch contention | {int(s.get('workflow_cycles', 0))} / {int(s.get('workflow_contention', 0))} |",
        f"| PR conflict islands | {int(s.get('pr_conflict_islands', 0))} |",
        "",
    ]

    # 1. Merge-conflict magnets
    conflict_files = list(data.get("conflict_files") or [])
    lines.append(f"## 1. Merge-Conflict Magnets ({len(conflict_files)} file(s))")
    lines.append("")
    if conflict_files:
        for item in conflict_files[:25]:
            fp = sanitize_untrusted_md(item.get("path", ""), max_len=140)
            cnt = int(item.get("open_pr_count", 0))
            prs_list = list(item.get("prs") or [])
            pr_refs = ", ".join(
                f"#{int(p['number'])}" + (" (draft)" if p.get("draft") else "")
                for p in prs_list[:8]
                if p.get("number") is not None
            )
            lines.append(f"- [ ] `{fp}` — **{cnt} open PRs**: {pr_refs}")
    else:
        lines.append("_No files currently touched by 2 or more open PRs._")
    lines.append("")

    # 2. Dead-code / orphan scripts
    dead_files = list(data.get("dead_code_files") or [])
    lines.append(f"## 2. Dead-Code & Orphan Script Candidates ({len(dead_files)} file(s))")
    lines.append("")
    if dead_files:
        for item in dead_files[:40]:
            fp = sanitize_untrusted_md(item.get("path", ""), max_len=140)
            mwf = sanitize_untrusted_md(item.get("missing_workflow_ref") or "", max_len=90)
            if mwf:
                detail = f"MISSING WORKFLOW: references deleted workflow `{mwf}`"
            else:
                cat = sanitize_untrusted_md(item.get("category") or "script", max_len=40)
                detail = f"0 inbound code/workflow references (category: `{cat}`)"
            lines.append(f"- [ ] `{fp}` — {detail}")
        if len(dead_files) > 40:
            lines.append(f"- _Showing 40 of {len(dead_files)} candidates (use `--json` for full list)._")
    else:
        lines.append("_No dead-code or orphan script candidates detected in this snapshot._")
    lines.append("")

    # 3. Graph-triaged security findings
    sec = data.get("security") or {}
    sec_findings = list(sec.get("findings") or [])
    lines.append(f"## 3. Graph-Triaged Security Findings ({int(sec.get('total_findings', 0))} total)")
    lines.append("")
    if sec_findings:
        lines.append(
            f"- **Actionable:** {int(sec.get('actionable_count', 0))} · "
            f"**Low Exposure (Unreferenced Script):** {int(sec.get('unreferenced_script_count', 0))} · "
            f"**Skip (Open PR In Flight):** {int(sec.get('skipped_open_pr_count', 0))} · "
            f"**Skip (Dead Code):** {int(sec.get('skipped_dead_code_count', 0))}"
        )
        lines.append("")
        shown_sec = [
            f
            for f in sec_findings
            if str(f.get("status", "")) in ("ACTIONABLE", "LOW EXPOSURE — UNREFERENCED SCRIPT", "LOW PRIORITY")
        ][:30]
        if shown_sec:
            for f in shown_sec:
                rule_id = sanitize_untrusted_md(f.get("rule_id", ""), max_len=48)
                sev = sanitize_untrusted_md(f.get("severity", ""), max_len=16)
                status = sanitize_untrusted_md(f.get("status", ""), max_len=48)
                fp = sanitize_untrusted_md(f.get("path", ""), max_len=120)
                line_no = int(f.get("line", 1) or 1)
                msg = sanitize_untrusted_md(f.get("message", ""), max_len=140)
                lines.append(f"- [ ] **[{sev} · {status}]** `{rule_id}` at `{fp}:{line_no}` — {msg}")
        else:
            lines.append("_All overlaid findings are already covered by an open PR or confirmed dead code._")
    else:
        lines.append("_No security findings overlaid in this `.rl` snapshot. Overlay via `contribeross overlay-asg <db.rl> <report.json>`._")
    lines.append("")

    # 4. Safe-to-pick open issues
    tr = data.get("triage") or {}
    total_open_issues = int(tr.get("total_open_issues", 0))
    candidates = list(tr.get("candidates") or [])
    safe_cands = [c for c in candidates if not str(c.get("status", "")).startswith("AVOID")][:15]
    lines.append(
        f"## 4. Open Issue Triage (showing {len(safe_cands)} actionable of {total_open_issues} open issue(s))"
    )
    lines.append("")
    if safe_cands:
        for cand in safe_cands:
            num = int(cand.get("number", 0))
            score = int(cand.get("score", 0))
            status = sanitize_untrusted_md(cand.get("status", ""), max_len=36)
            label = f"#{num} — {cand.get('title', '')}"
            link = _safe_md_link(label, cand.get("url", ""), max_len=130)
            reasons = "; ".join(sanitize_untrusted_md(r, max_len=100) for r in (cand.get("reasons") or [])[:2])
            lines.append(f"- [ ] **[{score}/100 · {status}]** {link}" + (f" — {reasons}" if reasons else ""))
    else:
        lines.append("_No unclaimed safe-to-pick open issues in this snapshot._")
    lines.append("")

    # 5. Hidden governance maintainers
    hidden = list(data.get("hidden_maintainers") or [])
    if hidden:
        lines.append(f"## 5. Hidden Governance Maintainers ({len(hidden)} person(s))")
        lines.append("")
        lines.append("| Maintainer | Governance Role | GitHub Assoc | PRs Reviewed |")
        lines.append("| --- | --- | --- | ---: |")
        for hm in hidden[:15]:
            login = sanitize_untrusted_md(hm.get("login", ""), max_len=60, table_cell=True)
            role = sanitize_untrusted_md(hm.get("role", ""), max_len=60, table_cell=True)
            assoc = sanitize_untrusted_md(hm.get("github_association") or "hidden", max_len=32, table_cell=True)
            revs = int(hm.get("prs_reviewed", 0) or 0)
            lines.append(f"| `@{login}` | {role} | {assoc} | {revs} |")
        lines.append("")

    # 6. Graph Health: Import Cycles, Workflow DAG & PR Conflict Islands
    gh = data.get("graph_health") or {}
    code_cycs = list(gh.get("code_import_cycles") or [])
    wf_cycs = list(gh.get("workflow_cycles") or []) + list(gh.get("workflow_job_cycles") or [])
    wf_cont = list(gh.get("workflow_contention") or [])
    islands = list(gh.get("pr_conflict_islands") or [])
    lines.append("## 6. Graph Health (DAG Validation, Cycles & PR Conflict Islands)")
    lines.append("")
    if not code_cycs and not wf_cycs and not wf_cont and not islands:
        lines.append("_All inspected code imports and workflow definitions form clean DAGs with 0 PR conflict islands._")
        lines.append("")
    else:
        for c in code_cycs[:15]:
            lines.append(f"- [ ] **[CODE IMPORT CYCLE · {sanitize_untrusted_md(c.get('severity', 'MEDIUM'), max_len=16)}]** {sanitize_untrusted_md(c.get('detail', ''), max_len=200)}")
        for c in wf_cycs[:15]:
            lines.append(f"- [ ] **[WORKFLOW CYCLE · HIGH]** {sanitize_untrusted_md(c.get('detail', ''), max_len=200)}")
        for w in wf_cont[:15]:
            lines.append(
                f"- [ ] **[WORKFLOW CONTENTION · {sanitize_untrusted_md(w.get('severity', 'HIGH'), max_len=16)}]** "
                f"{sanitize_untrusted_md(w.get('recommendation', ''), max_len=220)}"
            )
        for isl in islands[:10]:
            order_str = " → ".join(
                f"#{int(step['number'])}" + (" (draft)" if step.get("draft") else "")
                for step in (isl.get("recommended_merge_order") or [])[:8]
            )
            lines.append(
                f"- [ ] **[PR CONFLICT ISLAND #{int(isl.get('island_id', 1))}]** "
                f"{len(isl.get('pr_numbers') or [])} coupled open PR(s) across {len(isl.get('shared_files') or [])} shared file(s) — "
                f"suggested merge order: {order_str}"
            )
        lines.append("")

    lines.append("---")
    lines.append("_Generated deterministically from a portable Relate `.rl` graph by `contribeross`._")
    lines.append("")
    return "\n".join(lines)
