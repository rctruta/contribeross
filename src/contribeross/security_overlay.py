"""Overlay ai-sec-gate JSON or SARIF 2.1.0 security findings onto a Relate repository graph."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any

from pydantic import BaseModel, Field

from contribeross.graph import ContriberossGraph, normalize_repo_path
from contribeross.preflight import SubgraphPayload

_SEV_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}
_ALLOWED_SEVERITIES = frozenset(_SEV_RANK.keys())
_SARIF_LEVEL_MAP = {"error": "HIGH", "warning": "MEDIUM", "note": "LOW", "none": "INFO"}


def _safe_severity(raw: object) -> str:
    val = str(raw or "MEDIUM").strip().upper()
    return val if val in _ALLOWED_SEVERITIES else "MEDIUM"


def _safe_line(raw: object) -> int:
    try:
        n = int(raw)  # type: ignore[arg-type]
        return n if n >= 1 else 1
    except (TypeError, ValueError):
        return 1


class TriagedFinding(BaseModel):
    key: str
    rule_id: str
    severity: str
    tool: str
    path: str
    line: int
    message: str
    remediation: str = ""
    status: str  # "ACTIONABLE" | "LOW PRIORITY" | "SKIP — OPEN PR" | "LOW EXPOSURE — UNREFERENCED SCRIPT" | "SKIP — DEAD CODE"
    reachability: str = "REPO_FILE"  # "CI_WORKFLOW" | "CODE_REFERENCED" | "OPEN_PR_IN_FLIGHT" | "UNREFERENCED_SCRIPT" | "DELETED_WORKFLOW" | "REPO_FILE"
    reason: str
    open_prs: list[dict[str, Any]] = Field(default_factory=list)
    calling_workflows: list[str] = Field(default_factory=list)
    inbound_refs: list[str] = Field(default_factory=list)
    reviewers: list[str] = Field(default_factory=list)


class SecurityTriageReport(BaseModel):
    repo: str = ""
    elapsed_ms: float = 0.0
    filter_rule: str = ""
    filter_severity: str = ""
    total_findings: int = 0
    actionable_count: int = 0
    low_priority_count: int = 0
    skipped_open_pr_count: int = 0
    unreferenced_script_count: int = 0
    skipped_dead_code_count: int = 0
    rules: list[dict[str, Any]] = Field(default_factory=list)
    findings: list[TriagedFinding] = Field(default_factory=list)
    subgraph: SubgraphPayload = Field(default_factory=SubgraphPayload)


def parse_security_report(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse findings from either `ai-sec-gate --format json` or SARIF 2.1.0."""
    if not isinstance(payload, dict):
        return []
    out: list[dict[str, Any]] = []

    # Format 1: ai-sec-gate JSON (`adapters[].findings[]`)
    if isinstance(payload.get("adapters"), list):
        for adapter in payload["adapters"]:
            if not isinstance(adapter, dict):
                continue
            for item in adapter.get("findings") or []:
                if not isinstance(item, dict):
                    continue
                path = normalize_repo_path(str(item.get("path") or ""))
                if not path:
                    continue
                out.append(
                    {
                        "rule_id": str(item.get("rule_id") or "UNKNOWN")[:64],
                        "severity": _safe_severity(item.get("severity")),
                        "path": path,
                        "line": _safe_line(item.get("line")),
                        "message": str(item.get("message") or "")[:500],
                        "remediation": str(item.get("remediation") or "")[:500],
                        "tool": "ai-sec-gate",
                        "language": str(item.get("language") or adapter.get("language") or "")[:40],
                    }
                )
        return out

    # Format 2: SARIF 2.1.0 (`runs[].results[]`)
    if isinstance(payload.get("runs"), list):
        for run in payload["runs"]:
            if not isinstance(run, dict):
                continue
            tool_obj = run.get("tool")
            driver = tool_obj.get("driver") if isinstance(tool_obj, dict) else None
            tool_name = str(driver.get("name") or "sarif")[:64] if isinstance(driver, dict) else "sarif"
            results = run.get("results")
            if not isinstance(results, list):
                continue
            for res in results:
                if not isinstance(res, dict):
                    continue
                rule_id = str(res.get("ruleId") or "UNKNOWN")[:64]
                level = str(res.get("level") or "warning").lower()
                severity = _SARIF_LEVEL_MAP.get(level, "MEDIUM")
                msg_obj = res.get("message")
                msg = str(msg_obj.get("text") or "")[:500] if isinstance(msg_obj, dict) else ""
                locs = res.get("locations")
                if not isinstance(locs, list) or not locs or not isinstance(locs[0], dict):
                    continue
                phys = locs[0].get("physicalLocation")
                if not isinstance(phys, dict):
                    continue
                art = phys.get("artifactLocation")
                uri = str(art.get("uri") or "") if isinstance(art, dict) else ""
                reg = phys.get("region")
                line = _safe_line(reg.get("startLine") if isinstance(reg, dict) else 1)
                path = normalize_repo_path(uri)
                if not path:
                    continue
                out.append(
                    {
                        "rule_id": rule_id,
                        "severity": severity,
                        "path": path,
                        "line": line,
                        "message": msg,
                        "remediation": "",
                        "tool": tool_name,
                        "language": "",
                    }
                )
    return out


def overlay_security_report(
    graph: ContriberossGraph,
    report_path: str | Path,
    *,
    only_known_files: bool = False,
    exclude_rules: set[str] | None = None,
    max_findings: int = 250,
) -> dict[str, Any]:
    """Import ai-sec-gate JSON or SARIF findings into a Relate .rl graph."""
    graph.ensure_schema()
    raw = json.loads(Path(report_path).read_text(encoding="utf-8"))
    parsed = parse_security_report(raw)

    known_files: set[str] | None = None
    if only_known_files:
        known_files = {
            str(r["p"]) for r in graph.execute("MATCH (f:File) RETURN f.path AS p")
        }

    excluded = {r.upper() for r in (exclude_rules or set())}
    imported = 0
    skipped = 0
    for item in parsed:
        if imported >= max_findings:
            break
        if item["rule_id"].upper() in excluded:
            skipped += 1
            continue
        if known_files is not None and item["path"] not in known_files:
            skipped += 1
            continue
        graph.upsert_security_finding(
            rule_id=item["rule_id"],
            severity=item["severity"],
            file_path=item["path"],
            line=item["line"],
            message=item["message"],
            remediation=item["remediation"],
            tool=item["tool"],
            language=item["language"],
        )
        imported += 1

    return {
        "parsed": len(parsed),
        "imported": imported,
        "skipped": skipped,
        "graph_stats": graph.stats(),
    }


def triage_security_findings(
    graph: ContriberossGraph,
    *,
    rule_id: str = "",
    severity: str = "",
    limit: int = 40,
) -> SecurityTriageReport:
    """Graph-triage overlaid SecurityFindings against open PRs, dead code, workflows & reviewers."""
    t0 = time.perf_counter()
    repo_rows = graph.execute("MATCH (r:Repo) RETURN r.full_name AS name, coalesce(r.default_branch, 'main') AS def_branch LIMIT 1")
    repo = str(repo_rows[0]["name"]) if repo_rows else ""
    default_branch = str(repo_rows[0]["def_branch"]) if repo_rows else "main"

    rule_rows = graph.execute(
        """
        MATCH (sf:SecurityFinding)
        RETURN sf.rule_id AS rule_id, sf.severity AS severity, count(*) AS count
        ORDER BY count DESC, sf.rule_id ASC
        """
    )

    rows = graph.execute(
        """
        MATCH (sf:SecurityFinding)-[:FOUND_IN]->(f:File)
        WHERE ($rule = '' OR toUpper(sf.rule_id) = toUpper($rule))
          AND ($sev = '' OR toUpper(sf.severity) = toUpper($sev))
        OPTIONAL MATCH (op:PullRequest {state: 'open'})-[:TOUCHES]->(f)
        OPTIONAL MATCH (w:Workflow)-[:CALLS_FILE]->(f)
        OPTIONAL MATCH (caller:File)-[:REFERENCES]->(f)
        OPTIONAL MATCH (rev:Person)-[:REVIEWED]->(:PullRequest)-[:TOUCHES]->(f)
        RETURN sf.key AS key, sf.rule_id AS rule_id, sf.severity AS severity,
               coalesce(sf.tool, 'ai-sec-gate') AS tool,
               f.path AS path, sf.line AS line, sf.message AS message,
               coalesce(sf.remediation, '') AS remediation,
               coalesce(f.category, '') AS category,
               coalesce(f.missing_workflow_ref, '') AS missing_wf,
               collect(DISTINCT {number: op.number, title: op.title, draft: coalesce(op.draft, false), base_ref: coalesce(op.base_ref, ''), url: coalesce(op.url, '')}) AS open_prs,
               collect(DISTINCT w.name) AS workflows,
               collect(DISTINCT caller.path) AS callers,
               collect(DISTINCT rev.login) AS reviewers
        """,
        {"rule": rule_id.strip(), "sev": severity.strip()},
    )

    findings: list[TriagedFinding] = []
    actionable = 0
    low_priority = 0
    skipped_pr = 0
    unreferenced_scripts = 0
    skipped_dead = 0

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

    for row in rows:
        # Exclude release-branch backport PRs (base_ref != default_branch) from main-branch dedup
        open_prs = [
            p
            for p in (row["open_prs"] or [])
            if p.get("number") is not None
            and (not p.get("base_ref") or str(p["base_ref"]) == default_branch)
        ]
        workflows = sorted({str(w) for w in (row["workflows"] or []) if w})
        callers = sorted({str(c) for c in (row["callers"] or []) if c})
        reviewers = sorted({str(r) for r in (row["reviewers"] or []) if r})
        missing_wf = str(row["missing_wf"] or "")
        category = str(row["category"] or "")
        path = str(row["path"])
        sev = _safe_severity(row["severity"])

        if open_prs:
            status = "SKIP — OPEN PR"
            reachability = "OPEN_PR_IN_FLIGHT"
            pr_nums = ", ".join(f"#{p['number']}" for p in open_prs[:3])
            reason = f"Scanner severity: {sev}; file already touched by open PR(s): {pr_nums} — check overlap before duplicating work."
            skipped_pr += 1
        elif missing_wf:
            status = "SKIP — DEAD CODE"
            reachability = "DELETED_WORKFLOW"
            reason = f"Scanner severity: {sev}, but file references deleted workflow '{missing_wf}' (unreachable dead code)."
            skipped_dead += 1
        elif category == "script" and not workflows and not callers:
            status = "LOW EXPOSURE — UNREFERENCED SCRIPT"
            reachability = "UNREFERENCED_SCRIPT"
            reason = (
                f"Scanner severity: {sev}, but graph shows 0 CI workflows and 0 code callers "
                "(likely manual maintainer script — verify maintainer ROI before opening an upstream PR)."
            )
            unreferenced_scripts += 1
        elif sev in ("LOW", "INFO"):
            status = "LOW PRIORITY"
            reachability = "CI_WORKFLOW" if workflows else ("CODE_REFERENCED" if callers else "REPO_FILE")
            reason = f"{sev}-severity finding — verify high maintainer ROI before proposing an upstream PR."
            low_priority += 1
        else:
            status = "ACTIONABLE"
            reachability = "CI_WORKFLOW" if workflows else ("CODE_REFERENCED" if callers else "REPO_FILE")
            reach_parts: list[str] = []
            if workflows:
                reach_parts.append(f"called by {len(workflows)} workflow(s)")
            if callers:
                reach_parts.append(f"referenced by {', '.join(callers[:2])}")
            reach_txt = "; ".join(reach_parts) if reach_parts else "reachable repo file"
            reason = f"Scanner severity: {sev}; no open colliding PR ({reach_txt})."
            actionable += 1

        tf = TriagedFinding(
            key=str(row["key"]),
            rule_id=str(row["rule_id"]),
            severity=sev,
            tool=str(row["tool"]),
            path=path,
            line=int(row["line"]),
            message=str(row["message"]),
            remediation=str(row["remediation"]),
            status=status,
            reachability=reachability,
            reason=reason,
            open_prs=open_prs,
            calling_workflows=workflows,
            inbound_refs=callers,
            reviewers=reviewers,
        )
        findings.append(tf)

    status_rank = {
        "ACTIONABLE": 0,
        "LOW PRIORITY": 1,
        "SKIP — OPEN PR": 2,
        "LOW EXPOSURE — UNREFERENCED SCRIPT": 3,
        "SKIP — DEAD CODE": 4,
    }
    findings.sort(
        key=lambda f: (status_rank.get(f.status, 4), _SEV_RANK.get(f.severity, 9), f.path, f.line)
    )

    # Build crisp layered subgraph for the top triaged findings
    for tf in findings[:16]:
        sf_id = f"Finding:{tf.key}"
        add_node(
            sf_id,
            "SecurityFinding",
            f"{tf.rule_id} ({tf.severity}) L{tf.line}",
            state=tf.status,
            risk="HIGH" if tf.status == "ACTIONABLE" else "LOW",
            collision=tf.status == "SKIP — OPEN PR",
            column=0,
        )
        f_id = f"File:{tf.path}"
        add_node(f_id, "File", tf.path, column=1)
        add_edge(sf_id, f_id, "FOUND_IN")
        for pr in tf.open_prs[:2]:
            pid = f"PR:{pr['number']}"
            add_node(
                pid,
                "PullRequest",
                f"PR #{pr['number']}: {pr['title']}",
                state="open",
                url=pr.get("url", ""),
                collision=True,
                column=2,
            )
            add_edge(pid, f_id, "TOUCHES")
        for wf in tf.calling_workflows[:2]:
            wid = f"Workflow:{wf}"
            add_node(wid, "Workflow", wf, column=2)
            add_edge(wid, f_id, "CALLS_FILE")
        for caller in tf.inbound_refs[:2]:
            cid = f"File:{caller}"
            add_node(cid, "File", caller, column=2)
            add_edge(cid, f_id, "REFERENCES")

    return SecurityTriageReport(
        repo=repo,
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        filter_rule=rule_id,
        filter_severity=severity,
        total_findings=len(findings),
        actionable_count=actionable,
        low_priority_count=low_priority,
        skipped_open_pr_count=skipped_pr,
        unreferenced_script_count=unreferenced_scripts,
        skipped_dead_code_count=skipped_dead,
        rules=rule_rows,
        findings=findings[:limit],
        subgraph=SubgraphPayload(nodes=list(nodes_map.values()), edges=edges),
    )
