"""Command-line interface for contribeross."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
from typing import Any
from urllib.parse import urlencode
import webbrowser

import httpx
import relate
from rich.console import Console
from rich.markup import escape as escape_markup
from rich.panel import Panel
from rich.table import Table

from contribeross import __version__
from contribeross.branch_check import (
    check_local_branch,
    detect_current_github_user,
    detect_git_repo_slug,
    detect_local_git_context,
)
from contribeross.github_ingest import ingest_repository
from contribeross.graph import ContriberossGraph, is_valid_repo_slug
from contribeross.graph_algos import GraphHealthReport, analyze_repo_graph_health
from contribeross.local_scanner import scan_local_repo
from contribeross.handoff import (
    build_contributor_handoff,
    build_pr_handoff,
    build_preflight_handoff,
    build_security_handoff,
)
from contribeross.mcp_server import create_mcp_server
from contribeross.portfolio_html import write_portfolio_html
from contribeross.preflight import (
    PreflightReport,
    conflict_focus,
    contributor_profile,
    repo_hotspots,
    run_preflight,
    snapshot_freshness,
    triage_open_issues,
)
from contribeross.profile import PortfolioManifest, build_portfolio_report, ingest_contributor_profile
from contribeross.report import build_repo_report_data, render_repo_report_markdown
from contribeross.security_overlay import overlay_security_report, triage_security_findings
from contribeross.viz import build_repo_overview_subgraph, render_subgraph_html, write_preflight_html
from contribeross.web_ui import create_ui_server

console = Console()
err_console = Console(stderr=True)


def _parse_int_csv(raw: str | None) -> list[int]:
    if not raw:
        return []
    out: list[int] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned:
            out.append(int(cleaned))
    return out


def _render_report_terminal(report: PreflightReport) -> None:
    style = "green"
    if report.verdict.startswith("STOP"):
        style = "bold red"
    elif report.verdict.startswith("CAUTION"):
        style = "bold yellow"

    header_lines = [
        f"[bold]Repository:[/bold] {report.repo or '(unknown)'}   [dim](Relate query: {report.elapsed_ms} ms)[/dim]"
    ]
    if report.snapshot_ingested_at:
        fresh = snapshot_freshness(report.snapshot_ingested_at)
        if fresh["status"] == "stale":
            header_lines.append(
                f"[bold yellow]Snapshot:[/bold yellow] [yellow]{escape_markup(str(fresh['label']))} — pass --refresh for live GitHub state[/yellow]"
            )
        else:
            header_lines.append(f"[bold]Snapshot:[/bold] [dim]{escape_markup(str(fresh['label']))}[/dim]")
    elif report.repo:
        header_lines.append(
            "[bold yellow]Snapshot:[/bold yellow] [yellow]Frozen/unwatermarked snapshot — pass --refresh or owner/repo for live GitHub state[/yellow]"
        )
    if report.target_issue:
        header_lines.append(
            f"[bold]Issue:[/bold] #{report.target_issue['number']} ({escape_markup(str(report.target_issue['state']))}) — {escape_markup(str(report.target_issue['title']))}"
        )
    if report.target_files:
        shown = ", ".join(escape_markup(f) for f in report.target_files[:8])
        extra = f" (+{len(report.target_files) - 8} more)" if len(report.target_files) > 8 else ""
        header_lines.append(f"[bold]Target files:[/bold] {shown}{extra}")
    if report.query_text:
        header_lines.append(f"[bold]Query:[/bold] {escape_markup(report.query_text)}")
    for reason in report.reasons:
        header_lines.append(f"• {escape_markup(reason)}")

    console.print(Panel("\n".join(header_lines), title=report.verdict, border_style=style))

    # 1. Collisions
    if report.collisions:
        t = Table(title="1. Collision & Duplicate Radar (Direct + 2-Hop + Hybrid Fulltext/Vector)")
        t.add_column("Type", style="cyan")
        t.add_column("Item", style="bold")
        t.add_column("State")
        t.add_column("Title")
        t.add_column("Evidence")
        for hit in report.collisions[:10]:
            if hit.is_own_draft:
                st_color = "yellow"
                state_label = f"{hit.state} (your draft)"
            elif hit.kind == "open_pr_file_overlap":
                st_color = "red"
                state_label = f"{hit.state} (draft)" if hit.draft else hit.state
            else:
                st_color = "dim"
                state_label = hit.state
            t.add_row(
                hit.kind,
                f"#{hit.number}",
                f"[{st_color}]{escape_markup(state_label)}[/{st_color}]",
                escape_markup(hit.title[:58]),
                escape_markup("; ".join(hit.evidence)),
            )
        console.print(t)
    else:
        console.print("[green]1. Collision Radar:[/green] No overlapping PRs or issues detected.")

    # 2. Reviewers
    if report.reviewers:
        t = Table(title="2. Governance-Aware Reviewer & Owner Map")
        t.add_column("Login", style="bold")
        t.add_column("Governance Role", style="magenta")
        t.add_column("GitHub Assoc")
        t.add_column("CODEOWNER")
        t.add_column("PRs Reviewed", justify="right")
        t.add_column("Notes")
        for rev in report.reviewers[:8]:
            note = "HIDDEN GOVERNANCE ROLE" if rev.hidden_governance_role else ""
            t.add_row(
                f"@{rev.login}",
                rev.governance_role or "-",
                rev.github_association or "-",
                "yes" if rev.is_codeowner else "-",
                str(rev.prs_reviewed),
                f"[bold yellow]{note}[/bold yellow]" if note else "",
            )
        console.print(t)

    # 3. Blast Radius & Dead Code
    if report.blast_radius:
        t = Table(title="3. Blast Radius, Covering Tests & Dead-Code Reachability")
        t.add_column("File", style="cyan")
        t.add_column("Workflows")
        t.add_column("Inbound Refs", justify="right")
        t.add_column("Tests")
        t.add_column("Co-Changed", justify="right")
        t.add_column("Status")
        ranked_blast = sorted(
            report.blast_radius,
            key=lambda b: (
                0 if b.probable_dead_code else 1,
                -(len(b.workflows_calling) * 5 + len(b.inbound_references) * 3 + len(b.co_changed_files)),
                b.path,
            ),
        )
        for item in ranked_blast[:12]:
            wf_str = ", ".join(w["name"] for w in item.workflows_calling[:3]) or "-"
            tests_str = ", ".join(Path(tp).name for tp in item.tests_covering[:2]) or "-"
            if item.exists_at_head is False:
                status = "[bold red]MISSING AT HEAD[/bold red]"
            elif item.probable_dead_code:
                status = f"[bold red]DEAD CODE: {escape_markup(item.dead_code_reason)}[/bold red]"
            elif item.exists_at_head is True:
                status = "[green]reachable (HEAD)[/green]"
            else:
                status = "[green]reachable[/green]"
            t.add_row(
                item.path,
                wf_str,
                str(len(item.inbound_references)),
                tests_str,
                str(len(item.co_changed_files)),
                status,
            )
        console.print(t)

    if report.missing_at_head:
        tm = Table(title="3b. Missing / Deleted Paths at HEAD")
        tm.add_column("Path", style="bold red", overflow="fold")
        tm.add_column("Kind", no_wrap=True)
        tm.add_column("Post-Issue Deletion", no_wrap=True)
        tm.add_column("Git Deletion Commit", overflow="fold")
        for m in report.missing_at_head[:12]:
            post_lbl = "[bold red]YES (stale)[/bold red]" if m.get("deleted_after_issue") else "[yellow]no / unknown[/yellow]"
            commit_info = (
                f"{m['deletion_commit']} ({m.get('deletion_date', '')[:10]}): {m.get('deletion_subject', '')[:60]}"
                if m.get("deletion_commit")
                else "-"
            )
            tm.add_row(
                escape_markup(str(m.get("path") or "")),
                escape_markup(str(m.get("kind") or "file")),
                post_lbl,
                escape_markup(commit_info),
            )
        console.print(tm)

    if report.partially_addressed_by:
        tp = Table(title="3c. Partially Addressed by Merged Same-Repo PRs")
        tp.add_column("PR", style="bold magenta", no_wrap=True)
        tp.add_column("Merged", no_wrap=True)
        tp.add_column("Title", overflow="fold", min_width=18)
        for p in report.partially_addressed_by[:10]:
            tp.add_row(
                f"#{int(p['number'])}",
                escape_markup(str(p.get("merged_at") or "")[:10] or "merged"),
                escape_markup(str(p.get("title") or "")[:90]),
            )
        console.print(tp)

    if report.parent_epics:
        tepic = Table(title="3d. Parent Epic Health")
        tepic.add_column("Epic", style="bold yellow", no_wrap=True)
        tepic.add_column("State", no_wrap=True)
        tepic.add_column("Title", overflow="fold", min_width=18, ratio=2)
        tepic.add_column("Health / Staffing Signals", overflow="fold", min_width=24, ratio=3)
        for pe in report.parent_epics[:5]:
            all_msgs = pe.warnings or pe.deprecation_signals
            health_txt = "; ".join(all_msgs[:2]) if all_msgs else "No staffing/priority warnings detected"
            health_style = "yellow" if all_msgs else "green"
            tepic.add_row(
                f"#{pe.number}",
                escape_markup(pe.state),
                escape_markup(pe.title[:80]),
                f"[{health_style}]{escape_markup(health_txt)}[/{health_style}]",
            )
        console.print(tepic)

    # 4. Lineage paths
    if report.lineage_paths:
        t = Table(title="4. Relate SHORTEST 1 Graph Lineage")
        t.add_column("From", style="bold")
        t.add_column("To", style="cyan")
        t.add_column("Hops", justify="right")
        t.add_column("Summary")
        for lp in report.lineage_paths[:8]:
            t.add_row(lp.source, lp.target, str(lp.hops), lp.summary)
        console.print(t)

    # 5. External cross-repo timeline references
    if report.external_references:
        te = Table(title="5. Cross-Repo References (GitHub Timeline)")
        te.add_column("Reference", style="bold cyan", overflow="fold", ratio=2)
        te.add_column("Kind", no_wrap=True)
        te.add_column("State", no_wrap=True)
        te.add_column("Title", overflow="fold", min_width=18, ratio=3)
        te.add_column("Author", no_wrap=True)
        for xref in report.external_references[:12]:
            st_color = "magenta" if xref.state == "merged" else ("green" if xref.state == "open" else "dim")
            state_lbl = f"{xref.state} (draft)" if xref.draft else xref.state
            who = f"@{xref.author}" if xref.author else (f"@{xref.actor}" if xref.actor else "-")
            te.add_row(
                escape_markup(xref.key),
                "PR" if xref.kind == "pr" else "Issue",
                f"[{st_color}]{escape_markup(state_lbl)}[/{st_color}]",
                escape_markup(xref.title[:90]),
                escape_markup(who),
            )
        console.print(te)


def _render_preflight_markdown(report: PreflightReport) -> str:
    icon = "🛑" if report.verdict.startswith("STOP") else ("⚠️" if report.verdict.startswith("CAUTION") else "✅")
    lines: list[str] = [f"### {icon} {report.verdict}"]
    if report.target_issue:
        ti = report.target_issue
        num = ti.get("number")
        ti_link = f"[#{num}]({ti['url']})" if ti.get("url") else f"#{num}"
        lines.append(
            f"> **Issue {ti_link}** ({ti.get('state', '')}) — {_md_escape_cell(str(ti.get('title', '')))} "
            f"(`{report.repo}`, {report.elapsed_ms} ms)"
        )
    else:
        lines.append(f"> `{report.repo}` ({report.elapsed_ms} ms)")
    if report.reasons:
        lines.append("")
        for reason in report.reasons:
            lines.append(f"- {_md_escape_cell(reason)}")
    if report.collisions:
        lines.extend(["", "#### Collision & Duplicate Radar", "| Type | Item | State | Title | Evidence |", "| --- | --- | --- | --- | --- |"])
        for hit in report.collisions[:10]:
            item_link = f"[#{hit.number}]({hit.url})" if hit.url else f"#{hit.number}"
            st = f"{hit.state} (your draft)" if hit.is_own_draft else (f"{hit.state} (draft)" if hit.draft else hit.state)
            lines.append(
                f"| `{hit.kind}` | {item_link} | {st} | {_md_escape_cell(hit.title[:60])} | "
                f"{_md_escape_cell('; '.join(hit.evidence))} |"
            )
    if report.reviewers:
        lines.extend(["", "#### Likely Reviewers & Owners"])
        for rev in report.reviewers[:6]:
            role = f" [{rev.governance_role}]" if rev.governance_role else ""
            lines.append(f"- `@{rev.login}`{role} ({rev.prs_reviewed} PR(s) reviewed)")
    if report.partially_addressed_by:
        lines.extend(["", "#### Partially Addressed by Merged Same-Repo PRs"])
        for p in report.partially_addressed_by[:8]:
            pr_link = f"[`#{int(p['number'])}`]({p['url']})" if p.get("url") else f"`#{int(p['number'])}`"
            lines.append(f"- {pr_link} — {_md_escape_cell(str(p.get('title') or '')[:90])}")
    if report.deprecation_signals:
        lines.extend(["", "#### Maintainer Deprecation / Roadmap Signals"])
        for sig in report.deprecation_signals[:5]:
            lines.append(f"- {_md_escape_cell(sig)}")
    if report.parent_epics:
        lines.extend(["", "#### Parent Epic Health"])
        for pe in report.parent_epics[:5]:
            pe_link = f"[`#{pe.number}`]({pe.url})" if pe.url else f"`#{pe.number}`"
            all_msgs = pe.warnings or pe.deprecation_signals
            detail = "; ".join(all_msgs[:2]) if all_msgs else "no staffing/priority warnings detected"
            lines.append(f"- {pe_link} (`{pe.state}`) — {_md_escape_cell(pe.title[:80])}: {_md_escape_cell(detail)}")
    if report.missing_at_head:
        lines.extend(["", "#### Missing / Deleted Paths at HEAD"])
        for m in report.missing_at_head[:8]:
            tag = "deleted after issue opened" if m.get("deleted_after_issue") else "missing at HEAD"
            commit_note = f" (`{m['deletion_commit']}`: {_md_escape_cell(str(m.get('deletion_subject') or '')[:60])})" if m.get("deletion_commit") else ""
            lines.append(f"- `{m.get('path', '')}` ({m.get('kind', 'file')}) — {tag}{commit_note}")
    if report.external_references:
        lines.extend(
            [
                "",
                "#### Cross-Repo References (GitHub Timeline)",
                "| Reference | Kind | State | Title |",
                "| --- | --- | --- | --- |",
            ]
        )
        for xref in report.external_references[:12]:
            ref_link = f"[`{xref.key}`]({xref.url})" if xref.url else f"`{xref.key}`"
            st = f"{xref.state} (draft)" if xref.draft else xref.state
            lines.append(
                f"| {ref_link} | {'PR' if xref.kind == 'pr' else 'Issue'} | {st} | "
                f"{_md_escape_cell(xref.title[:80])} |"
            )
    return "\n".join(lines) + "\n"


def _cmd_ingest(args: argparse.Namespace) -> int:
    if args.out:
        out_path = Path(args.out)
    else:
        if not is_valid_repo_slug(args.repo):
            raise ValueError(f"Invalid GitHub repository slug {args.repo!r}; expected 'owner/repo'.")
        owner, repo_name = args.repo.split("/", 1)
        out_path = _cache_dir("repos", base_dir=getattr(args, "dir", None)) / f"{owner}__{repo_name}.rl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    focus = tuple(p.strip() for p in args.focus.split(",") if p.strip()) if args.focus else None
    with ContriberossGraph(out_path) as g:
        summary = ingest_repository(
            args.repo,
            g,
            local_repo=args.local_repo,
            max_prs=args.max_prs,
            max_issues=args.max_issues,
            extra_prs=_parse_int_csv(args.prs),
            extra_issues=_parse_int_csv(args.issues),
            focus_prefixes=focus,
            incremental=bool(getattr(args, "incremental", False)),
        )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        stats = summary["graph_stats"]
        delta_note = (
            f" (delta: skipped {summary.get('skipped_unchanged_prs', 0)} unchanged PRs)"
            if summary.get("incremental")
            else ""
        )
        console.print(
            Panel(
                f"Ingested [bold]{args.repo}[/bold] into [cyan]{out_path}[/cyan]{delta_note}\n"
                f"PRs: {summary['prs']} | Issues: {summary['issues']} | Reviews: {summary['reviews']}\n"
                f"Graph: [bold]{stats['total_nodes']}[/bold] nodes, [bold]{stats['total_edges']}[/bold] edges\n"
                f"Nodes: {stats['nodes']}\nEdges: {stats['edges']}",
                title="contribeross ingest complete",
                border_style="green",
            )
        )
    return 0


def _cmd_preflight(args: argparse.Namespace) -> int:
    raw_target = (args.db or "").strip()
    parsed_target, parsed_num, _kind = _parse_check_target(raw_target, None)
    issue_num = args.issue if args.issue is not None else parsed_num
    db_target = parsed_target if parsed_num is not None else raw_target

    if issue_num is None and not (args.file or []) and not (args.query or "").strip():
        console.print("[red]Provide at least one target:[/red] --issue N, --file PATH, or --query TEXT.")
        return 2

    repo_dir = getattr(args, "repo_dir", None)
    db_path = _resolve_db_or_slug(
        db_target,
        refresh=bool(getattr(args, "refresh", False)),
        full_refresh=bool(getattr(args, "full_refresh", False)),
        cache_base=getattr(args, "dir", None),
        max_prs=int(getattr(args, "max_prs", 40)),
        max_issues=int(getattr(args, "max_issues", 40)),
        extra_issues=[issue_num] if issue_num is not None else None,
        ensure_issues=issue_num is not None,
        repo_dir=repo_dir,
    )
    if db_path is None or not db_path.exists():
        console.print(f"[red]Database not found:[/red] {escape_markup(str(db_target or args.db))}")
        return 1

    actor = detect_current_github_user(getattr(args, "actor", "") or "", repo_dir=repo_dir)
    with ContriberossGraph(db_path, read_only=True) as g:
        report = run_preflight(
            g,
            issue_number=issue_num,
            target_files=args.file or [],
            query_text=args.query or "",
            exclude_pr=args.exclude_pr,
            current_user=actor,
            repo_dir=repo_dir,
        )
    if args.viz:
        written = write_preflight_html(report, args.viz)
        if not args.json and not getattr(args, "markdown", False):
            console.print(f"[cyan]Interactive graph written to:[/cyan] {escape_markup(str(written))}")
    if args.json:
        payload = report.model_dump_json(indent=2) + "\n"
        if getattr(args, "out", None):
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(payload, encoding="utf-8")
        else:
            print(payload, end="")
    elif getattr(args, "markdown", False):
        md = _render_preflight_markdown(report)
        if getattr(args, "out", None):
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(md, encoding="utf-8")
        else:
            print(md, end="")
    else:
        _render_report_terminal(report)
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        console.print(f"[red]Database not found:[/red] {db_path}")
        return 1
    with ContriberossGraph(db_path, read_only=True) as g:
        st = g.stats()
    if args.json:
        print(json.dumps(st, indent=2))
    else:
        console.print(
            Panel(
                f"Path: [cyan]{db_path}[/cyan]\n"
                f"Total nodes: [bold]{st['total_nodes']}[/bold] — {st['nodes']}\n"
                f"Total edges: [bold]{st['total_edges']}[/bold] — {st['edges']}",
                title="Relate Graph Stats",
                border_style="blue",
            )
        )
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        console.print(f"[red]Database not found:[/red] {db_path}")
        return 1
    with ContriberossGraph(db_path, read_only=True) as g:
        rows = g.execute_read_only(args.cypher)
    print(json.dumps(rows, indent=2, default=str))
    return 0


def _cmd_viz(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        console.print(f"[red]Database not found:[/red] {db_path}")
        return 1
    with ContriberossGraph(db_path, read_only=True) as g:
        if args.issue is not None or args.file or args.query:
            report = run_preflight(
                g,
                issue_number=args.issue,
                target_files=args.file or [],
                query_text=args.query or "",
            )
            out = write_preflight_html(report, args.out)
        else:
            subgraph = build_repo_overview_subgraph(g)
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(
                render_subgraph_html(subgraph, title=f"contribeross — {db_path.name}"),
                encoding="utf-8",
            )
    console.print(f"[green]Interactive HTML graph written to:[/green] {out}")
    return 0


def _resolve_db_or_slug(
    raw: str,
    *,
    refresh: bool = False,
    full_refresh: bool = False,
    cache_base: str | Path | None = None,
    max_prs: int = 40,
    max_issues: int = 40,
    extra_prs: list[int] | None = None,
    extra_issues: list[int] | None = None,
    ensure_issues: bool = False,
    repo_dir: str | Path | None = None,
) -> Path | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        slug = detect_git_repo_slug(repo_dir or ".")
        if not slug:
            return None
        resolved = _resolve_ui_targets(
            [slug],
            refresh=refresh,
            full_refresh=full_refresh,
            max_prs=max_prs,
            max_issues=max_issues,
            extra_prs=extra_prs,
            extra_issues=extra_issues,
            ensure_issues=ensure_issues,
            cache_base=cache_base,
            yes=True,
        )
        return Path(resolved[0])
    p = Path(cleaned)
    if p.is_file() or (p.is_dir() and p.suffix.lower() == ".rl"):
        return p
    if p.is_dir():
        # Never pass a regular folder (e.g. `.`) directly to Relate — Relate opens non-.rl
        # directories as a Markdown vault (0 PRs/issues). Detect its GitHub remote slug instead.
        slug = detect_git_repo_slug(p)
        if not slug:
            return None
        resolved = _resolve_ui_targets(
            [slug],
            refresh=refresh,
            full_refresh=full_refresh,
            max_prs=max_prs,
            max_issues=max_issues,
            extra_prs=extra_prs,
            extra_issues=extra_issues,
            ensure_issues=ensure_issues,
            cache_base=cache_base,
            yes=True,
        )
        return Path(resolved[0])
    if is_valid_repo_slug(cleaned):
        resolved = _resolve_ui_targets(
            [cleaned],
            refresh=refresh,
            full_refresh=full_refresh,
            max_prs=max_prs,
            max_issues=max_issues,
            extra_prs=extra_prs,
            extra_issues=extra_issues,
            ensure_issues=ensure_issues,
            cache_base=cache_base,
            yes=True,
        )
        return Path(resolved[0])
    return None


def _cmd_triage(args: argparse.Namespace) -> int:
    db_path = _resolve_db_or_slug(
        args.db,
        refresh=bool(getattr(args, "refresh", False)),
        full_refresh=bool(getattr(args, "full_refresh", False)),
        cache_base=getattr(args, "dir", None),
        max_prs=int(getattr(args, "max_prs", 40)),
        max_issues=int(getattr(args, "max_issues", 40)),
        repo_dir=getattr(args, "repo_dir", None),
    )
    if db_path is None:
        console.print(f"[red]Database not found:[/red] {escape_markup(str(args.db))}")
        return 1
    with ContriberossGraph(db_path, read_only=True) as g:
        report = triage_open_issues(g, limit=args.limit)
    if args.json:
        print(report.model_dump_json(indent=2))
        return 0
    t = Table(
        title=f"Safe-to-Pick Open Issue Triage — {report.repo} ({report.total_open_issues} open, {report.elapsed_ms} ms)"
    )
    t.add_column("Score", justify="right", style="bold")
    t.add_column("Status")
    t.add_column("Issue", style="cyan")
    t.add_column("Title")
    t.add_column("Graph Signals")
    for cand in report.candidates:
        color = (
            "green"
            if cand.status.startswith(("SAFE", "CANDIDATE"))
            else ("red" if cand.status.startswith("AVOID") else "yellow")
        )
        t.add_row(
            f"{cand.score}/100",
            f"[{color}]{escape_markup(cand.status)}[/{color}]",
            f"#{cand.number}",
            escape_markup(cand.title[:54]),
            escape_markup("; ".join(cand.reasons[:2])),
        )
    console.print(t)
    return 0


def _cmd_contributor(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        console.print(f"[red]Database not found:[/red] {db_path}")
        return 1
    with ContriberossGraph(db_path, read_only=True) as g:
        report = contributor_profile(g, args.login)
    if args.json:
        print(report.model_dump_json(indent=2))
        return 0
    if not report.found:
        console.print(f"[yellow]Contributor @{report.login} not found in {db_path}.[/yellow]")
        return 1
    role_str = f" [{report.governance_role}]" if report.governance_role else ""
    authored_issue_total = report.authored_issues_total or len(report.authored_issues)
    console.print(
        Panel(
            f"[bold]@{escape_markup(report.login)}[/bold]{escape_markup(role_str)} on [cyan]{escape_markup(report.repo)}[/cyan] ({report.elapsed_ms} ms)\n"
            f"Authored PRs: {len(report.authored_prs)} | Authored issues: {authored_issue_total} | "
            f"Reviewed PRs: {len(report.reviewed_prs)} | Adjacent open issues: {len(report.adjacent_open_issues)}",
            title="Contributor Ego-Graph",
            border_style="cyan",
        )
    )
    if report.authored_prs:
        t = Table(title=f"Authored PRs by @{report.login} (with Live Conflict Radar)")
        t.add_column("PR", style="bold")
        t.add_column("State")
        t.add_column("Title")
        t.add_column("Conflicts")
        t.add_column("Reviewers")
        for pr in report.authored_prs:
            conf_str = (
                ", ".join(f"#{c['number']}" for c in pr.conflicting_open_prs)
                if pr.conflicting_open_prs
                else "-"
            )
            rev_str = ", ".join(f"@{r['login']}" for r in pr.reviewers[:3]) or "-"
            t.add_row(f"#{pr.number}", pr.state, escape_markup(pr.title[:48]), conf_str, escape_markup(rev_str))
        console.print(t)
    if report.authored_issues:
        showing_note = (
            f" (showing {len(report.authored_issues)} of {authored_issue_total})"
            if authored_issue_total > len(report.authored_issues)
            else ""
        )
        ti = Table(title=f"Authored Issues by @{report.login}{showing_note}")
        ti.add_column("Issue", style="bold")
        ti.add_column("State")
        ti.add_column("Title")
        ti.add_column("Labels")
        ti.add_column("Created")
        for iss in report.authored_issues:
            labels_str = ", ".join(str(lbl) for lbl in (iss.get("labels") or [])[:3]) or "-"
            created_str = str(iss.get("created_at") or "")[:10] or "-"
            ti.add_row(
                f"#{int(iss['number'])}",
                escape_markup(str(iss.get("state") or "")),
                escape_markup(str(iss.get("title") or "")[:56]),
                escape_markup(labels_str),
                escape_markup(created_str),
            )
        console.print(ti)
    return 0


def _cmd_hotspots(args: argparse.Namespace) -> int:
    db_path = _resolve_db_or_slug(
        args.db,
        refresh=bool(getattr(args, "refresh", False)),
        full_refresh=bool(getattr(args, "full_refresh", False)),
        cache_base=getattr(args, "dir", None),
    )
    if db_path is None:
        console.print(f"[red]Database not found:[/red] {escape_markup(str(args.db))}")
        return 1
    with ContriberossGraph(db_path, read_only=True) as g:
        report = repo_hotspots(g)
    if args.json:
        print(report.model_dump_json(indent=2))
        return 0
    console.print(
        Panel(
            f"[bold]{escape_markup(report.repo)}[/bold] ({report.elapsed_ms} ms)\n"
            f"Merge-conflict files (>=2 open PRs): {len(report.conflict_files)} | "
            f"Dead-code candidates: {len(report.dead_code_files)} | "
            f"Hidden governance maintainers: {len(report.hidden_maintainers)} | "
            f"Coupled file pairs: {len(report.coupled_pairs)}",
            title="Relate Repo Hotspots",
            border_style="yellow",
        )
    )
    if report.conflict_files:
        tc = Table(title="Merge-Conflict Magnets (>= 2 Open PRs)")
        tc.add_column("Open PRs", justify="right", style="bold red")
        tc.add_column("File", overflow="fold")
        tc.add_column("PR Numbers")
        for item in report.conflict_files[:12]:
            prs = ", ".join(f"#{p['number']}" for p in (item.get("prs") or [])[:5])
            tc.add_row(str(item.get("open_pr_count", 0)), escape_markup(str(item.get("path", ""))), prs)
        console.print(tc)
    if report.dead_code_files:
        td = Table(title="Dead-Code / Orphan Script Candidates")
        td.add_column("Signal", style="yellow")
        td.add_column("File", overflow="fold")
        td.add_column("Detail")
        for item in report.dead_code_files[:12]:
            mwf = str(item.get("missing_workflow_ref") or "")
            sig = "MISSING WORKFLOW" if mwf else "0 REFS"
            detail = f'Looks up deleted workflow "{mwf}"' if mwf else f"category={item.get('category', '')}"
            td.add_row(sig, escape_markup(str(item.get("path", ""))), escape_markup(detail))
        console.print(td)
    if report.hidden_maintainers:
        th = Table(title="Hidden Governance Maintainers (Private Org Membership)")
        th.add_column("Login", style="bold")
        th.add_column("Governance Role", style="magenta")
        th.add_column("GitHub Assoc")
        th.add_column("PRs Reviewed", justify="right")
        for item in report.hidden_maintainers[:12]:
            th.add_row(
                f"@{escape_markup(str(item.get('login', '')))}",
                escape_markup(str(item.get("role", ""))),
                escape_markup(str(item.get("github_association") or "hidden")),
                str(item.get("prs_reviewed", 0)),
            )
        console.print(th)
    if report.coupled_pairs:
        tp = Table(title="Frequently Co-Changed File Pairs")
        tp.add_column("Commits", justify="right", style="cyan")
        tp.add_column("File A", overflow="fold")
        tp.add_column("File B", overflow="fold")
        for item in report.coupled_pairs[:10]:
            tp.add_row(
                f"{item.get('count', 0)}x",
                escape_markup(str(item.get("file_a", ""))),
                escape_markup(str(item.get("file_b", ""))),
            )
        console.print(tp)
    return 0


def _cmd_overlay_asg(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        console.print(f"[red]Database not found:[/red] {db_path}")
        return 1
    exclude = {r.strip() for r in (args.exclude_rules or "").split(",") if r.strip()}
    with ContriberossGraph(db_path, read_only=False) as g:
        summary = overlay_security_report(
            g,
            args.report,
            only_known_files=args.only_known_files,
            exclude_rules=exclude,
            max_findings=args.max_findings,
        )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        console.print(
            Panel(
                f"Overlaid [bold]{summary['imported']}[/bold] finding(s) from [cyan]{args.report}[/cyan] "
                f"into [cyan]{db_path}[/cyan] (parsed={summary['parsed']}, skipped={summary['skipped']})",
                title="contribeross overlay-asg complete",
                border_style="green",
            )
        )
    return 0


def _cmd_security_triage(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        console.print(f"[red]Database not found:[/red] {db_path}")
        return 1
    with ContriberossGraph(db_path, read_only=True) as g:
        report = triage_security_findings(g, rule_id=args.rule or "", severity=args.severity or "")
    if args.json:
        print(report.model_dump_json(indent=2))
        return 0
    console.print(
        Panel(
            f"[bold]{escape_markup(report.repo)}[/bold] ({report.elapsed_ms} ms)\n"
            f"Total findings: {report.total_findings} | "
            f"[green]Actionable: {report.actionable_count}[/green] | "
            f"[cyan]Low priority: {report.low_priority_count}[/cyan] | "
            f"[red]Skip (open PR): {report.skipped_open_pr_count}[/red] | "
            f"[yellow]Low exposure (unreferenced script): {report.unreferenced_script_count}[/yellow] | "
            f"[yellow]Skip (dead code): {report.skipped_dead_code_count}[/yellow]",
            title="Graph-Triaged Security Findings",
            border_style="magenta",
        )
    )
    if report.findings:
        t = Table(title="Triaged Security Findings (Reachability + Open-PR Deduplication)")
        t.add_column("Status", no_wrap=True)
        t.add_column("Sev", no_wrap=True)
        t.add_column("Rule", style="cyan", no_wrap=True)
        t.add_column("Location", overflow="fold", ratio=2)
        t.add_column("Graph Context", overflow="fold", ratio=3)
        for f in report.findings[:20]:
            c = (
                "green"
                if f.status == "ACTIONABLE"
                else ("cyan" if f.status == "LOW PRIORITY" else ("red" if "OPEN PR" in f.status else "yellow"))
            )
            t.add_row(
                f"[{c}]{escape_markup(f.status)}[/{c}]",
                escape_markup(f.severity),
                escape_markup(f.rule_id),
                escape_markup(f"{f.path}:{f.line}"),
                escape_markup(f.reason),
            )
        console.print(t)
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        console.print(f"[red]Database not found:[/red] {db_path}")
        return 1
    with ContriberossGraph(db_path, read_only=True) as g:
        if args.pr is not None:
            md = build_pr_handoff(g, args.pr)
        elif args.contributor:
            md = build_contributor_handoff(g, args.contributor, open_only=not args.include_merged)
        elif args.security:
            md = build_security_handoff(g, rule_id=args.rule or "", severity=args.severity or "")
        else:
            md = build_preflight_handoff(
                g,
                issue_number=args.issue,
                target_files=args.file or [],
                query_text=args.query or "",
            )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
        console.print(f"[green]Agent Context Brief written to:[/green] {out_path}")
    else:
        print(md)
    return 0


def _cmd_profile(args: argparse.Namespace) -> int:
    manifest = PortfolioManifest.from_file(args.manifest) if args.manifest else PortfolioManifest(policy=args.policy)
    if args.db:
        db_path = Path(args.db)
        if not db_path.exists():
            console.print(f"[red]Database not found:[/red] {escape_markup(str(db_path))}")
            return 1
        with ContriberossGraph(db_path, read_only=True) as g:
            report = build_portfolio_report(g, args.login, policy=manifest.policy)
    else:
        out_path = Path(args.out) if args.out else Path(f"{args.login.lstrip('@')}-portfolio.rl")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        local_dirs = [p.strip() for p in (args.local_repos or "").split(",") if p.strip()]
        with ContriberossGraph(out_path, read_only=False) as g:
            ingest_contributor_profile(
                args.login,
                g,
                max_prs=args.max_prs,
                max_issues=args.max_issues,
                include_own_repos=not args.external_only,
                local_dirs=local_dirs,
                manifest=manifest,
            )
            report = build_portfolio_report(g, args.login, policy=manifest.policy)
        if not args.json:
            console.print(f"[green]Portfolio Relate graph written to:[/green] {escape_markup(str(out_path))}")

    if not report.found:
        console.print(f"[yellow]Contributor @{escape_markup(args.login.lstrip('@'))} not found.[/yellow]")
        return 1

    if args.html:
        written = write_portfolio_html(report, args.html)
        if not args.json:
            console.print(f"[cyan]Interactive Graph Portfolio HTML written to:[/cyan] {escape_markup(str(written))}")

    if args.json:
        print(report.model_dump_json(indent=2))
        return 0

    t = report.totals
    console.print(
        Panel(
            f"[bold]@{escape_markup(report.login)}[/bold]"
            + (f" ({escape_markup(report.name)})" if report.name else "")
            + f"  [dim]({report.elapsed_ms} ms)[/dim]\n"
            f"Upstream OSS: [bold magenta]{t.get('upstream_merged_prs', 0)} merged PRs[/bold magenta] · "
            f"[bold green]{t.get('upstream_open_prs', 0)} open PRs[/bold green] · "
            f"{t.get('upstream_issues', 0)} issues across [bold]{t.get('external_repos', 0)}[/bold] external repo(s)\n"
            f"Own Flagship Projects: [bold]{t.get('own_repos', 0)}[/bold] | "
            f"Verified Upstream Reviewers: [bold]{t.get('upstream_reviewers', 0)}[/bold]"
            + (f" | Activity: {report.earliest_activity} → {report.latest_activity}" if report.earliest_activity else ""),
            title="Contributor Graph Portfolio (Relate by Neo4j)",
            border_style="magenta",
        )
    )
    if report.external_repos:
        te = Table(title="Upstream Open-Source Contributions")
        te.add_column("Repository", style="bold cyan", overflow="fold")
        te.add_column("Lang")
        te.add_column("Merged", justify="right", style="magenta")
        te.add_column("Open", justify="right", style="green")
        te.add_column("Issues", justify="right")
        te.add_column("First Activity")
        for r in report.external_repos[:12]:
            te.add_row(
                escape_markup(r.full_name),
                escape_markup(r.language or "-"),
                str(r.merged_prs),
                str(r.open_prs),
                str(r.issues_authored),
                (r.first_activity or "-")[:10],
            )
        console.print(te)
    if report.reviewers:
        tr = Table(title="Verified Upstream Reviewers & Governance Authority")
        tr.add_column("Reviewer", style="bold")
        tr.add_column("Governance Role", style="magenta")
        tr.add_column("PRs Reviewed", justify="right")
        tr.add_column("Approvals", justify="right", style="green")
        tr.add_column("Repos", overflow="fold")
        for rv in report.reviewers[:10]:
            tr.add_row(
                f"@{escape_markup(rv.login)}",
                escape_markup(rv.governance_role or "-"),
                str(rv.prs_reviewed),
                str(rv.approvals),
                escape_markup(", ".join(rv.repos[:3])),
            )
        console.print(tr)
    return 0


_DEMO_SNAPSHOT_BASES = (
    "https://raw.githubusercontent.com/rctruta/contribeross/snapshots/",
    "https://raw.githubusercontent.com/rctruta/contribeross/main/examples/",
)
_DEMO_SNAPSHOTS = (
    "apache-datafusion-demo.rl",
    "datafusion-variant.rl",
    "contribeross-self.rl",
)
_MAX_DEMO_BYTES = 25 * 1024 * 1024


def _cache_dir(subdir: str, base_dir: str | Path | None = None) -> Path:
    root = Path(base_dir).expanduser() if base_dir else (Path.home() / ".cache" / "contribeross")
    d = root / subdir
    d.mkdir(parents=True, exist_ok=True)
    return d


def _confirm_demo_download(missing: list[str], dest_dir: Path) -> bool:
    """Ask explicit user permission before downloading prebuilt .rl snapshots from GitHub."""
    console.print(
        Panel(
            f"[bold]Download {len(missing)} public Relate demo snapshot(s) from GitHub?[/bold]\n"
            f"Source: [cyan]{_DEMO_SNAPSHOT_BASES[0]}[/cyan]\n"
            f"Files:  [dim]{', '.join(missing)}[/dim] (~1.7 MB total)\n"
            f"Save to: [cyan]{dest_dir}[/cyan]  [dim](override with --dir <path>)[/dim]",
            title="Download Confirmation",
            border_style="yellow",
        )
    )
    if not sys.stdin.isatty():
        raise PermissionError(
            f"Refusing to download demo snapshots without confirmation in non-interactive mode. "
            f"Re-run with --yes (and optional --dir {dest_dir}) or pass a local .rl file path."
        )
    try:
        answer = input("Proceed with download? [y/N]: ").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes"}


def _ensure_demo_snapshots(
    *,
    refresh: bool = False,
    cache_base: str | Path | None = None,
    yes: bool = False,
) -> list[str]:
    """Return local examples/ if inside a clone, or fetch prebuilt demo .rl snapshots with explicit consent."""
    local_examples = Path("examples")
    if not refresh and not cache_base and (local_examples / _DEMO_SNAPSHOTS[0]).is_file():
        console.print(
            "[yellow]Note:[/yellow] Loading frozen offline demo snapshots from [cyan]examples/[/cyan] "
            "(pass [bold]--refresh[/bold] for daily snapshots, or [bold]owner/repo[/bold] for live GitHub state)."
        )
        return [str(local_examples)]

    cache_dir = _cache_dir("demo", base_dir=cache_base)
    missing = [
        fname
        for fname in _DEMO_SNAPSHOTS
        if refresh or not (cache_dir / fname).is_file() or (cache_dir / fname).stat().st_size == 0
    ]
    if missing and not yes:
        if not _confirm_demo_download(missing, cache_dir):
            raise PermissionError(
                "Download cancelled. Pass a local .rl file path or run `contribeross ui owner/repo` instead."
            )

    paths: list[str] = []
    with httpx.Client(
        timeout=30.0,
        follow_redirects=True,
        headers={"User-Agent": f"contribeross/{__version__}"},
    ) as client:
        for fname in _DEMO_SNAPSHOTS:
            dest = cache_dir / fname
            if fname not in missing:
                paths.append(str(dest))
                continue
            console.print(f"[dim]Downloading demo snapshot {fname} -> {dest}...[/dim]")
            data: bytes | None = None
            last_exc: Exception | None = None
            for base in _DEMO_SNAPSHOT_BASES:
                try:
                    resp = client.get(f"{base}{fname}")
                    if resp.status_code == 200:
                        data = resp.content
                        break
                except httpx.HTTPError as exc:
                    last_exc = exc
            if data is None:
                if last_exc is not None:
                    raise last_exc
                raise FileNotFoundError(f"Could not download demo snapshot {fname}")
            if len(data) > _MAX_DEMO_BYTES:
                raise ValueError(f"Demo snapshot {fname} exceeds size limit")
            tmp = dest.with_name(f".{dest.stem}.tmp.rl")
            tmp.write_bytes(data)
            tmp.replace(dest)
            paths.append(str(dest))
    return paths


def _copy_existing_rl_nofollow(src: Path, dst: Path) -> bool:
    """Atomically copy an existing regular `.rl` file without following symlinks (CWE-367 safe)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(src, flags)
    except OSError:
        return False
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        rf = os.fdopen(fd, "rb")
        fd_owned = False
        with rf, dst.open("wb") as wf:
            shutil.copyfileobj(rf, wf)
        return True
    except OSError:
        return False
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass


def _resolve_ui_targets(
    targets: list[str],
    *,
    demo: bool = False,
    refresh: bool = False,
    full_refresh: bool = False,
    max_prs: int = 40,
    max_issues: int = 40,
    extra_prs: list[int] | None = None,
    extra_issues: list[int] | None = None,
    ensure_issues: bool = False,
    cache_base: str | Path | None = None,
    yes: bool = False,
) -> list[str]:
    """Resolve UI targets: local .rl path/dir, --demo snapshots, or live GitHub owner/repo slug."""
    if demo or not targets:
        return _ensure_demo_snapshots(refresh=refresh or full_refresh, cache_base=cache_base, yes=yes)

    resolved: list[str] = []
    for raw in targets:
        p = Path(raw)
        if p.is_file() or (p.is_dir() and (p.suffix.lower() == ".rl" or any(p.glob("*.rl")))):
            resolved.append(str(p))
            continue
        if p.is_dir():
            git_slug = detect_git_repo_slug(p)
            if git_slug:
                raw = git_slug
            else:
                raise FileNotFoundError(
                    f"Directory contains no Relate .rl snapshots and is not a GitHub git checkout: {raw}"
                )
        if is_valid_repo_slug(raw):
            owner, repo = raw.split("/", 1)
            cache_rl = _cache_dir("repos", base_dir=cache_base) / f"{owner}__{repo}.rl"
            # Clean up any legacy directory left by non-.rl temp suffix in <=0.2.1
            if cache_rl.is_dir():
                shutil.rmtree(cache_rl)
            need_ingest = refresh or full_refresh or not cache_rl.is_file()
            missing_extra_prs: list[int] = []
            missing_extra_issues: list[int] = []
            need_initial_issues = False
            if not need_ingest and (extra_prs or extra_issues or ensure_issues):
                with ContriberossGraph(cache_rl, read_only=True) as g_chk:
                    for pr_num in extra_prs or []:
                        found = g_chk.execute(
                            "MATCH (p:PullRequest {number: $n}) RETURN p.number AS n LIMIT 1",
                            {"n": int(pr_num)},
                        )
                        if not found:
                            missing_extra_prs.append(int(pr_num))
                    for iss_num in extra_issues or []:
                        found = g_chk.execute(
                            "MATCH (i:Issue {number: $n}) RETURN i.number AS n LIMIT 1",
                            {"n": int(iss_num)},
                        )
                        if not found:
                            missing_extra_issues.append(int(iss_num))
                    if ensure_issues and max_issues > 0:
                        cnt_rows = g_chk.execute("MATCH (i:Issue) RETURN count(i) AS c")
                        if not cnt_rows or int(cnt_rows[0].get("c") or 0) == 0:
                            need_initial_issues = True
                if missing_extra_prs or missing_extra_issues or need_initial_issues:
                    need_ingest = True
            if need_ingest:
                # Keep the `.rl` suffix so Relate writes a single portable .rl file (not a directory!)
                tmp_rl = cache_rl.with_name(f".{cache_rl.stem}.tmp.rl")
                if tmp_rl.is_dir():
                    shutil.rmtree(tmp_rl)
                else:
                    try:
                        tmp_rl.unlink()
                    except OSError:
                        pass
                use_incremental = (not full_refresh) and _copy_existing_rl_nofollow(cache_rl, tmp_rl)
                backfill_only = bool(
                    use_incremental
                    and not refresh
                    and not full_refresh
                    and not need_initial_issues
                    and (missing_extra_prs or missing_extra_issues)
                )
                issues_upgrade_only = bool(
                    use_incremental and not refresh and not full_refresh and need_initial_issues and not missing_extra_prs
                )
                if backfill_only:
                    labels: list[str] = []
                    if missing_extra_prs:
                        labels.append("PR " + ", ".join(f"#{n}" for n in missing_extra_prs))
                    if missing_extra_issues:
                        labels.append("Issue " + ", ".join(f"#{n}" for n in missing_extra_issues))
                    mode_label = f"Fetching {' & '.join(labels)} into cached"
                elif issues_upgrade_only:
                    mode_label = "Populating issues into cached"
                elif use_incremental:
                    mode_label = "Refreshing (incremental delta)"
                else:
                    mode_label = "Ingesting live GitHub repo"
                err_console.print(
                    f"[cyan]{mode_label} [bold]{escape_markup(raw)}[/bold] ({cache_rl})...[/cyan]"
                )
                ingest_kwargs: dict[str, Any] = {
                    "repo": raw,
                    "graph": None,  # filled inside context manager
                    "max_prs": 0 if (backfill_only or issues_upgrade_only) else max_prs,
                    "max_issues": 0 if backfill_only else max_issues,
                    "extra_prs": missing_extra_prs if backfill_only else extra_prs,
                    "incremental": use_incremental,
                }
                eff_extra_issues = missing_extra_issues if backfill_only else extra_issues
                if eff_extra_issues:
                    ingest_kwargs["extra_issues"] = eff_extra_issues
                with ContriberossGraph(tmp_rl, read_only=False) as g:
                    ingest_kwargs["graph"] = g
                    summary = ingest_repository(**ingest_kwargs)
                tmp_rl.replace(cache_rl)
                if summary.get("incremental") and not backfill_only:
                    err_console.print(
                        f"[dim]Delta refresh complete: updated {summary.get('prs', 0)} PR(s), "
                        f"{summary.get('issues', 0)} issue(s), skipped {summary.get('skipped_unchanged_prs', 0)} unchanged PR(s).[/dim]"
                    )
            resolved.append(str(cache_rl))
            continue
        raise FileNotFoundError(
            f"Not a local .rl path or valid GitHub owner/repo slug: {raw}"
        )
    return resolved


def _print_quickstart() -> None:
    console.print(
        Panel(
            "[bold]Embedded OSS Preflight & Contributor Graph powered by Relate by Neo4j[/bold]\n\n"
            "[bold cyan]1. Universal Check (Local Branch, PR URL/Ref, or Issue Preflight — auto-detected):[/bold cyan]\n"
            "   [green]uvx contribeross check[/green]                                              [dim]# check local branch before pushing[/dim]\n"
            "   [green]uvx contribeross check owner/repo#123[/green]                               [dim]# PR conflict check OR Issue preflight (auto-detects!)[/dim]\n"
            "   [green]uvx contribeross check https://github.com/owner/repo/pull/123[/green]       [dim]# paste any GitHub PR or Issue URL[/dim]\n"
            "   [green]uvx contribeross check --ui[/green]                                         [dim]# inspect conflicts visually[/dim]\n\n"
            "[bold cyan]2. Triage Open Issues & Map Your OSS Contributions:[/bold cyan]\n"
            "   [green]uvx contribeross triage <owner>/<repo>[/green]                              [dim]# rank safe-to-pick open issues[/dim]\n"
            "   [green]uvx contribeross profile <github-handle> --html portfolio.html[/green]      [dim]# zero-CDN interactive Graph Portfolio[/dim]\n\n"
            "[bold cyan]3. Automation (GitHub Actions Morning Digest / PR Check & MCP Server):[/bold cyan]\n"
            "   [green]uvx contribeross report <owner>/<repo> --refresh --out digest.md[/green]    [dim]# weekday cron step summary[/dim]\n"
            "   [green]uvx contribeross mcp --db repo.rl[/green]                                   [dim]# 14-tool FastMCP server[/dim]\n\n"
            "[dim]Run `contribeross --help` for Core vs. Advanced commands and flags.[/dim]",
            title=f"contribeross v{__version__}",
            border_style="blue",
        )
    )


def _launch_ui_focused(
    db_path: str,
    *,
    query_params: dict[str, Any] | None = None,
    port: int | None = None,
    open_browser: bool = True,
) -> int:
    requested_port = 8765 if port is None else int(port)
    auto_port = port is None
    server = create_ui_server([db_path], port=requested_port, auto_port=auto_port)
    qs = f"?{urlencode(query_params)}" if query_params else ""
    url = f"http://127.0.0.1:{server.server_port}/{qs}"
    console.print(
        Panel(
            f"Opening focused Relate Preflight Graph at [link={url}][bold cyan]{url}[/bold cyan][/link]\n"
            "[dim]Open link: Cmd+Click (macOS) or Ctrl+Click (Linux/Windows). Press Ctrl+C to stop.[/dim]",
            title="contribeross check --ui",
            border_style="blue",
        )
    )
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _parse_pr_arg(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.strip().lstrip("#")
    return int(cleaned) if cleaned.isdigit() else None


def _parse_check_target(target_arg: str, pr_arg_raw: str | None) -> tuple[str, int | None, str]:
    """Parse check inputs into `(target, number, kind_hint)` where `kind_hint` is `'pr' | 'issue' | ''`.

    Accepts GitHub PR/Issue URLs, `owner/repo#123`, `owner/repo 123`, or bare `123` / `#123`.
    """
    target = (target_arg or "").strip()
    pr_num = _parse_pr_arg(pr_arg_raw)
    if not target or pr_num is not None:
        return target, pr_num, ""

    # 1. GitHub PR or Issue URL: https://github.com/<owner>/<repo>/(pull|issues)/<num>
    lower = target.lower()
    if lower.startswith(("https://github.com/", "http://github.com/", "github.com/")):
        path_part = target.split("github.com/", 1)[1].split("?", 1)[0].split("#", 1)[0]
        parts = [p for p in path_part.split("/") if p]
        if len(parts) >= 4 and parts[2] in ("pull", "pulls") and parts[3].isdigit():
            slug = f"{parts[0]}/{parts[1]}"
            if is_valid_repo_slug(slug):
                return slug, int(parts[3]), "pr"
        if len(parts) >= 4 and parts[2] in ("issue", "issues") and parts[3].isdigit():
            slug = f"{parts[0]}/{parts[1]}"
            if is_valid_repo_slug(slug):
                return slug, int(parts[3]), "issue"

    # 2. Shorthand `owner/repo#123`
    if "#" in target and not Path(target).exists():
        left, right = target.rsplit("#", 1)
        if right.isdigit() and is_valid_repo_slug(left):
            return left, int(right), ""

    # 3. Single PR/Issue number inside a git checkout (`contribeross check 227` or `#227`)
    bare_num = _parse_pr_arg(target)
    if bare_num is not None and not Path(target).exists():
        return "", bare_num, ""

    return target, None, ""


def _parse_pr_target(target_arg: str, pr_arg_raw: str | None) -> tuple[str, int | None]:
    """Parse PR/Issue check inputs: GitHub URL, `owner/repo#123`, `owner/repo 123`, or bare `123`."""
    target, num, _kind = _parse_check_target(target_arg, pr_arg_raw)
    return target, num


def _md_escape_cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _render_pr_check_markdown(data: dict[str, Any]) -> str:
    pr = data["pr"]
    lifecycle = str(data.get("pr_lifecycle") or pr.get("state") or "open").lower()
    conflicts = list(data.get("conflicts") or [])
    recent_merges = list(data.get("recent_merges") or [])
    pr_link = f"[#{pr['number']}]({pr['url']})" if pr.get("url") else f"#{pr['number']}"
    merged_date = str(pr.get("merged_at") or "")[:10]

    lines: list[str] = []
    if lifecycle == "closed":
        lines.append(f"### ⚪ CLOSED — PR {pr_link} is closed (not merged)")
        lines.append(f"> **{_md_escape_cell(str(pr['title']))}** (`{data['repo']}`, {data['elapsed_ms']} ms)")
        return "\n".join(lines) + "\n"

    if lifecycle == "merged":
        if not conflicts:
            lines.append(
                f"### ✅ MERGED — PR {pr_link} (merged {merged_date or 'on base'}) has 0 overlapping open PRs"
            )
            lines.append(f"> **{_md_escape_cell(str(pr['title']))}** (`{data['repo']}`, {data['elapsed_ms']} ms)")
            return "\n".join(lines) + "\n"
        lines.append(
            f"### 🔀 MERGED IMPACT — PR {pr_link} (merged {merged_date or 'on base'}) "
            f"touches files still edited by {len(conflicts)} open PR(s)"
        )
        lines.append(f"> **{_md_escape_cell(str(pr['title']))}** (`{data['repo']}`, {data['elapsed_ms']} ms)")
        lines.append("")
        lines.append("#### Open PRs Impacted by This Merge (Rebase Check)")
        lines.append("| Open PR | Risk | Shared Files & Hunks | Recommended Action |")
        lines.append("| --- | --- | --- | --- |")
        for c in conflicts[:15]:
            c_link = f"[#{c['number']}]({c['url']})" if c.get("url") else f"#{c['number']}"
            if c.get("draft"):
                c_link += " (draft)"
            files_desc = "; ".join(
                f"`{d['path']}`" + (f" ({d['hunk_summary']})" if d.get("hunk_summary") else "")
                for d in (c.get("overlap_details") or [])[:3]
            )
            lines.append(
                f"| {c_link} | **{c['risk']}** | {_md_escape_cell(files_desc)} | "
                f"{_md_escape_cell(str(c.get('recommendation') or ''))} |"
            )
        return "\n".join(lines) + "\n"

    # Open PR
    if not conflicts and not recent_merges:
        lines.append(f"### ✅ PASS — PR {pr_link} has 0 overlapping open PRs or post-open merges")
        lines.append(f"> **{_md_escape_cell(str(pr['title']))}** (`{data['repo']}`, {data['elapsed_ms']} ms)")
        return "\n".join(lines) + "\n"

    high_n = sum(1 for c in conflicts if c.get("risk") == "HIGH")
    icon = "🛑" if high_n else "⚠️"
    if conflicts:
        verdict = f"{'STOP' if high_n else 'CAUTION'} — PR {pr_link} overlaps with {len(conflicts)} open PR(s)"
    else:
        verdict = f"CAUTION — PR {pr_link} has {len(recent_merges)} post-open merge(s) on shared files"
    lines.append(f"### {icon} {verdict}")
    lines.append(f"> **{_md_escape_cell(str(pr['title']))}** (`{data['repo']}`, {data['elapsed_ms']} ms)")
    if conflicts:
        lines.append("")
        lines.append("#### Overlapping Open PRs")
        lines.append("| PR | Risk | Shared Files & Hunks | Next Step |")
        lines.append("| --- | --- | --- | --- |")
        for c in conflicts[:15]:
            c_link = f"[#{c['number']}]({c['url']})" if c.get("url") else f"#{c['number']}"
            if c.get("draft"):
                c_link += " (draft)"
            files_desc = "; ".join(
                f"`{d['path']}`" + (f" ({d['hunk_summary']})" if d.get("hunk_summary") else "")
                for d in (c.get("overlap_details") or [])[:3]
            )
            lines.append(
                f"| {c_link} | **{c['risk']}** | {_md_escape_cell(files_desc)} | "
                f"{_md_escape_cell(str(c.get('recommendation') or ''))} |"
            )
    if recent_merges:
        lines.append("")
        lines.append("#### Merged Since PR Opened (Rebase Check)")
        lines.append("| Merged PR | Risk | Shared Files & Hunks | Next Step |")
        lines.append("| --- | --- | --- | --- |")
        for m in recent_merges[:10]:
            m_link = f"[#{m['number']}]({m['url']})" if m.get("url") else f"#{m['number']}"
            m_date = str(m.get("merged_at") or "")[:10]
            files_desc = "; ".join(
                f"`{d['path']}`" + (f" ({d['hunk_summary']})" if d.get("hunk_summary") else "")
                for d in (m.get("overlap_details") or [])[:3]
            )
            lines.append(
                f"| {m_link} ({m_date}) | **{m['risk']}** | {_md_escape_cell(files_desc)} | "
                f"{_md_escape_cell(str(m.get('recommendation') or ''))} |"
            )
    return "\n".join(lines) + "\n"


def _render_branch_check_markdown(report: Any) -> str:
    icon = "✅" if (not report.has_conflicts and not report.has_merge_lag) else ("🛑" if report.verdict.startswith("STOP") else "⚠️")
    lines = [
        f"### {icon} {report.verdict}",
        f"> Branch `{report.branch}` vs `{report.base_ref}` ({len(report.changed_files)} changed file(s), {report.elapsed_ms} ms)",
    ]
    if report.conflicts:
        lines.extend(["", "#### Colliding Open PRs", "| PR | Risk | File & Hunk Proximity | Action |", "| --- | --- | --- | --- |"])
        for c in report.conflicts[:15]:
            files_desc = "; ".join(
                f"`{d['path']}`" + (f" ({d['hunk_summary']})" if d.get("hunk_summary") else "")
                for d in c.overlap_details[:3]
            )
            lines.append(
                f"| #{c.number}{' (draft)' if c.draft else ''} | **{c.risk}** | "
                f"{_md_escape_cell(files_desc)} | {_md_escape_cell(c.recommendation)} |"
            )
    if report.recent_merged_conflicts:
        lines.extend(["", "#### Merged Since You Branched (Rebase Check)", "| Merged PR | Risk | File & Hunk Proximity | Action |", "| --- | --- | --- | --- |"])
        for m in report.recent_merged_conflicts[:10]:
            files_desc = "; ".join(
                f"`{d['path']}`" + (f" ({d['hunk_summary']})" if d.get("hunk_summary") else "")
                for d in m.overlap_details[:3]
            )
            lines.append(
                f"| #{m.number} ({m.merged_at[:10]}) | **{m.risk}** | "
                f"{_md_escape_cell(files_desc)} | {_md_escape_cell(m.recommendation)} |"
            )
    if getattr(report, "import_cycle_warnings", None):
        lines.extend(["", "#### Circular Import Cycles Touched"])
        for cyc in report.import_cycle_warnings[:10]:
            lines.append(f"- **[{cyc.get('severity', 'MEDIUM')}]** {_md_escape_cell(str(cyc.get('detail') or ''))}")
    return "\n".join(lines) + "\n"


def _render_graph_audit_markdown(report: GraphHealthReport, target_label: str) -> str:
    clean = report.is_code_dag and report.is_workflow_dag and not report.workflow_contention
    icon = "✅" if clean else "⚠️"
    lines = [
        f"### {icon} Graph Health Audit — `{_md_escape_cell(report.repo or target_label)}` ({report.elapsed_ms} ms)",
        "",
        "| Check | Status | Findings |",
        "| --- | --- | ---: |",
        f"| Code import DAG (`REFERENCES`) | {'PASS (DAG)' if report.is_code_dag else 'CYCLE DETECTED'} | {len(report.code_import_cycles)} |",
        f"| Workflow call/trigger DAG (`CALLS_WORKFLOW`) | {'PASS (DAG)' if not report.workflow_cycles else 'CYCLE DETECTED'} | {len(report.workflow_cycles)} |",
        f"| Workflow job `needs:` DAG | {'PASS (DAG)' if not report.workflow_job_cycles else 'CYCLE DETECTED'} | {len(report.workflow_job_cycles)} |",
        f"| Workflow branch-write contention | {'PASS' if not report.workflow_contention else 'RACE RISK'} | {len(report.workflow_contention)} |",
        f"| Open PR conflict islands | {'0 islands' if not report.pr_conflict_islands else f'{len(report.pr_conflict_islands)} island(s)'} | {len(report.pr_conflict_islands)} |",
    ]
    if report.code_import_cycles:
        lines.extend(["", "#### Circular Code Import Cycles"])
        for c in report.code_import_cycles[:20]:
            lines.append(f"- **[{c.severity}]** {_md_escape_cell(c.detail)}")
    if report.workflow_cycles or report.workflow_job_cycles:
        lines.extend(["", "#### Workflow DAG Cycles"])
        for c in [*report.workflow_cycles, *report.workflow_job_cycles][:20]:
            lines.append(f"- **[{c.severity}]** {_md_escape_cell(c.detail)}")
    if report.workflow_contention:
        lines.extend(["", "#### Workflow Resource Contention"])
        for w in report.workflow_contention[:20]:
            lines.append(f"- **[{w.severity}]** {_md_escape_cell(w.recommendation)}")
    if report.pr_conflict_islands:
        lines.extend(["", "#### PR Conflict Islands & Suggested Merge Order"])
        for isl in report.pr_conflict_islands[:10]:
            order = " → ".join(
                f"#{int(step['number'])}" + (" (draft)" if step.get("draft") else "")
                for step in isl.recommended_merge_order[:8]
            )
            lines.append(
                f"- **Island #{isl.island_id}** ({len(isl.pr_numbers)} PRs, {len(isl.shared_files)} shared file(s)): {order}"
            )
    return "\n".join(lines) + "\n"


def _peek_cached_item_kind(target_arg: str, item_num: int, cache_base: str | Path | None = None) -> str:
    """Return `'pr'`, `'issue'`, or `''` if an existing local/cached `.rl` already knows `#item_num`."""
    cand_path: Path | None = None
    p = Path(target_arg)
    if p.is_file() or (p.is_dir() and p.suffix.lower() == ".rl"):
        cand_path = p
    elif is_valid_repo_slug(target_arg):
        owner, repo = target_arg.split("/", 1)
        root = Path(cache_base).expanduser() if cache_base else (Path.home() / ".cache" / "contribeross")
        cached = root / "repos" / f"{owner}__{repo}.rl"
        if cached.is_file():
            cand_path = cached
    if cand_path is None:
        return ""
    try:
        with ContriberossGraph(cand_path, read_only=True) as g:
            if g.execute("MATCH (p:PullRequest {number: $n}) RETURN p.number AS n LIMIT 1", {"n": int(item_num)}):
                return "pr"
            if g.execute("MATCH (i:Issue {number: $n}) RETURN i.number AS n LIMIT 1", {"n": int(item_num)}):
                return "issue"
    except (relate.OperationalError, OSError):
        return ""
    return ""


def _emit_check_issue_report(report: PreflightReport, args: argparse.Namespace, db_path: str, issue_num: int) -> int:
    strict_fail = bool(args.strict and report.verdict.startswith("STOP"))
    if args.json:
        payload_text = report.model_dump_json(indent=2) + "\n"
        if getattr(args, "out", None):
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(payload_text, encoding="utf-8")
        else:
            print(payload_text, end="")
        return 1 if strict_fail else 0

    if getattr(args, "markdown", False):
        md_text = _render_preflight_markdown(report)
        if getattr(args, "out", None):
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(md_text, encoding="utf-8")
        else:
            print(md_text, end="")
        return 1 if strict_fail else 0

    _render_report_terminal(report)
    if args.ui:
        return _launch_ui_focused(db_path, query_params={"issue": issue_num}, port=args.port)
    return 1 if strict_fail else 0


def _cmd_check(args: argparse.Namespace) -> int:
    """Universal check: local git branch diff, GitHub PR conflict check, or Issue preflight (auto-detected)."""
    target_arg, pr_arg, kind_hint = _parse_check_target(args.target or "", args.pr)

    # Mode 1: Specific PR or Issue check (auto-detects PR vs Issue)
    if pr_arg is not None:
        if not target_arg:
            if args.db:
                target_arg = str(args.db)
            else:
                ctx = detect_local_git_context(args.repo_dir, base_ref=args.base or "")
                target_arg = ctx["repo_slug"]
                if not target_arg:
                    raise ValueError(
                        "Could not detect a GitHub remote slug from this checkout. "
                        "Pass a GitHub PR/Issue URL, `<owner>/<repo>#<num>`, or `--db <path.rl>` explicitly."
                    )

        actor = detect_current_github_user(getattr(args, "actor", "") or "", repo_dir=args.repo_dir)
        effective_issue_limit = int(args.max_issues) if int(args.max_issues) > 0 else 40

        if not kind_hint:
            kind_hint = _peek_cached_item_kind(target_arg, pr_arg, cache_base=args.dir)

        # Direct Issue route (GitHub /issues/<N> URL or already known as Issue in cached .rl)
        if kind_hint == "issue":
            db_paths = _resolve_ui_targets(
                [target_arg],
                refresh=bool(args.refresh),
                full_refresh=bool(getattr(args, "full_refresh", False)),
                max_prs=int(args.max_prs),
                max_issues=effective_issue_limit,
                extra_issues=[pr_arg],
                ensure_issues=True,
                cache_base=args.dir,
                yes=True,
            )
            db_path = db_paths[0]
            with ContriberossGraph(db_path, read_only=True) as g:
                issue_report = run_preflight(
                    g,
                    issue_number=pr_arg,
                    exclude_pr=args.exclude_pr,
                    current_user=actor,
                    repo_dir=args.repo_dir,
                )
            if issue_report.verdict == "NOT FOUND IN SNAPSHOT":
                console.print(f"[red]Issue #{pr_arg} not found in {escape_markup(db_path)}.[/red]")
                return 1
            return _emit_check_issue_report(issue_report, args, db_path, pr_arg)

        db_paths = _resolve_ui_targets(
            [target_arg],
            refresh=bool(args.refresh),
            full_refresh=bool(getattr(args, "full_refresh", False)),
            max_prs=int(args.max_prs),
            max_issues=int(args.max_issues),
            extra_prs=[pr_arg],
            cache_base=args.dir,
            yes=True,
        )
        db_path = db_paths[0]
        with ContriberossGraph(db_path, read_only=True) as g:
            data = conflict_focus(g, pr_arg)

        if not data.get("found"):
            # Auto-fallback: `#pr_arg` may be an Issue rather than a PR!
            if kind_hint != "pr":
                if is_valid_repo_slug(target_arg):
                    db_paths = _resolve_ui_targets(
                        [target_arg],
                        refresh=False,
                        full_refresh=False,
                        max_prs=int(args.max_prs),
                        max_issues=effective_issue_limit,
                        extra_issues=[pr_arg],
                        ensure_issues=True,
                        cache_base=args.dir,
                        yes=True,
                    )
                    db_path = db_paths[0]
                with ContriberossGraph(db_path, read_only=True) as g:
                    issue_report = run_preflight(
                        g,
                        issue_number=pr_arg,
                        exclude_pr=args.exclude_pr,
                        current_user=actor,
                        repo_dir=args.repo_dir,
                    )
                if issue_report.verdict != "NOT FOUND IN SNAPSHOT":
                    return _emit_check_issue_report(issue_report, args, db_path, pr_arg)
            console.print(f"[red]PR or Issue #{pr_arg} not found in {escape_markup(db_path)}.[/red]")
            return 1

        pr = data["pr"]
        lifecycle = str(data.get("pr_lifecycle") or pr.get("state") or "open").lower()
        conflicts = data["conflicts"]
        recent_merges = list(data.get("recent_merges") or [])
        strict_fail = bool(args.strict and lifecycle == "open" and conflicts)

        if args.json:
            payload_text = json.dumps(data, indent=2, default=str) + "\n"
            if getattr(args, "out", None):
                out_p = Path(args.out)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(payload_text, encoding="utf-8")
            else:
                print(payload_text, end="")
            return 1 if strict_fail else 0

        if getattr(args, "markdown", False):
            md_text = _render_pr_check_markdown(data)
            if getattr(args, "out", None):
                out_p = Path(args.out)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(md_text, encoding="utf-8")
            else:
                print(md_text, end="")
            return 1 if strict_fail else 0

        if lifecycle == "closed":
            console.print(
                Panel(
                    f"[bold dim]CLOSED — PR #{pr['number']} is closed (not merged)[/bold dim]\n"
                    f"[bold]{escape_markup(str(pr['title']))}[/bold] ({escape_markup(str(data['repo']))}, {data['elapsed_ms']} ms)",
                    title="contribeross check",
                    border_style="dim",
                )
            )
            return 0

        if lifecycle == "merged":
            merged_date = str(pr.get("merged_at") or "")[:10]
            if not conflicts:
                console.print(
                    Panel(
                        f"[bold green]MERGED — PR #{pr['number']} (merged {merged_date or 'on base'}) has 0 overlapping open PRs[/bold green]\n"
                        f"[bold]{escape_markup(str(pr['title']))}[/bold] ({escape_markup(str(data['repo']))}, {data['elapsed_ms']} ms)",
                        title="contribeross check",
                        border_style="green",
                    )
                )
                if args.ui:
                    return _launch_ui_focused(db_path, query_params={"pr": pr_arg}, port=args.port)
                return 0
            console.print(
                Panel(
                    f"[bold cyan]MERGED IMPACT — PR #{pr['number']} (merged {merged_date or 'on base'}) overlaps with {len(conflicts)} open PR(s) that may need a rebase[/bold cyan]\n"
                    f"[bold]{escape_markup(str(pr['title']))}[/bold] ({escape_markup(str(data['repo']))}, {data['elapsed_ms']} ms)\n"
                    f"[dim]Inspect visually: `contribeross check {escape_markup(target_arg)}#{pr_arg} --ui`[/dim]",
                    title="contribeross check",
                    border_style="cyan",
                )
            )
            t = Table(title=f"Open PRs Impacted by Merged PR #{pr['number']} (Rebase Check)")
            t.add_column("Open PR", style="cyan", no_wrap=True)
            t.add_column("Risk", no_wrap=True)
            t.add_column("Shared Files & Hunks", overflow="fold", ratio=2)
            t.add_column("Next Step", overflow="fold", ratio=2)
            for c in conflicts[:12]:
                rc = "red" if c["risk"] == "HIGH" else ("yellow" if c["risk"] == "MEDIUM" else "green")
                files_desc = "; ".join(
                    f"{d['path']}" + (f" [{d['hunk_summary']}]" if d.get("hunk_summary") else "")
                    for d in (c.get("overlap_details") or [])[:3]
                )
                t.add_row(
                    f"#{c['number']}" + (" (draft)" if c.get("draft") else ""),
                    f"[{rc}]{c['risk']}[/{rc}]",
                    escape_markup(files_desc),
                    escape_markup(str(c.get("recommendation") or "")),
                )
            console.print(t)
            if args.ui:
                return _launch_ui_focused(db_path, query_params={"pr": pr_arg}, port=args.port)
            return 0

        if not conflicts and not recent_merges:
            console.print(
                Panel(
                    f"[bold green]PASS — PR #{pr['number']} has 0 overlapping open PRs or post-open merges[/bold green]\n"
                    f"[bold]{escape_markup(str(pr['title']))}[/bold] ({escape_markup(str(data['repo']))}, {data['elapsed_ms']} ms)",
                    title="contribeross check",
                    border_style="green",
                )
            )
            if args.ui:
                return _launch_ui_focused(db_path, query_params={"pr": pr_arg}, port=args.port)
            return 0

        high_n = sum(1 for c in conflicts if c.get("risk") == "HIGH")
        border = "red" if high_n else "yellow"
        headline = (
            f"{'STOP' if high_n else 'CAUTION'} — PR #{pr['number']} overlaps with {len(conflicts)} open PR(s)"
            if conflicts
            else f"CAUTION — PR #{pr['number']} has {len(recent_merges)} post-open merge(s) on shared files (rebase check)"
        )
        console.print(
            Panel(
                f"[bold {border}]{headline}[/bold {border}]\n"
                f"[bold]{escape_markup(str(pr['title']))}[/bold] ({escape_markup(str(data['repo']))}, {data['elapsed_ms']} ms)\n"
                f"[dim]Inspect visually: `contribeross check {escape_markup(target_arg)}#{pr_arg} --ui`[/dim]",
                title="contribeross check",
                border_style=border,
            )
        )
        if conflicts:
            t = Table(title=f"Open PR Overlaps with PR #{pr['number']}")
            t.add_column("PR", style="cyan", no_wrap=True)
            t.add_column("Risk", no_wrap=True)
            t.add_column("Shared Files & Hunks", overflow="fold", ratio=2)
            t.add_column("Next Step", overflow="fold", ratio=2)
            for c in conflicts[:12]:
                rc = "red" if c["risk"] == "HIGH" else ("yellow" if c["risk"] == "MEDIUM" else "green")
                files_desc = "; ".join(
                    f"{d['path']}" + (f" [{d['hunk_summary']}]" if d.get("hunk_summary") else "")
                    for d in (c.get("overlap_details") or [])[:3]
                )
                t.add_row(
                    f"#{c['number']}" + (" (draft)" if c.get("draft") else ""),
                    f"[{rc}]{c['risk']}[/{rc}]",
                    escape_markup(files_desc),
                    escape_markup(str(c.get("recommendation") or "")),
                )
            console.print(t)
        if recent_merges:
            tm = Table(title=f"Merged Since PR #{pr['number']} Opened (Rebase Check)")
            tm.add_column("Merged PR", style="magenta", no_wrap=True)
            tm.add_column("Risk", no_wrap=True)
            tm.add_column("Shared Files & Hunks", overflow="fold", ratio=2)
            tm.add_column("Next Step", overflow="fold", ratio=2)
            for m in recent_merges[:8]:
                rc = "red" if m["risk"] == "HIGH" else ("yellow" if m["risk"] == "MEDIUM" else "green")
                files_desc = "; ".join(
                    f"{d['path']}" + (f" [{d['hunk_summary']}]" if d.get("hunk_summary") else "")
                    for d in (m.get("overlap_details") or [])[:3]
                )
                tm.add_row(
                    f"#{m['number']} ({str(m.get('merged_at') or '')[:10]})",
                    f"[{rc}]{m['risk']}[/{rc}]",
                    escape_markup(files_desc),
                    escape_markup(str(m.get("recommendation") or "")),
                )
            console.print(tm)
        if args.ui:
            return _launch_ui_focused(db_path, query_params={"pr": pr_arg}, port=args.port)
        return 1 if strict_fail else 0

    # Mode 2: Local git branch pre-submission check (contributor workflow)
    ctx = detect_local_git_context(args.repo_dir, base_ref=args.base or "")
    resolved_target = str(args.db) if args.db else (target_arg or ctx["repo_slug"])
    if not resolved_target:
        raise ValueError(
            "Could not detect a GitHub remote slug from this checkout. "
            "Pass `<owner>/<repo>` or `--db <path.rl>` explicitly."
        )
    db_paths = _resolve_ui_targets(
        [resolved_target],
        refresh=bool(args.refresh),
        full_refresh=bool(getattr(args, "full_refresh", False)),
        max_prs=int(args.max_prs),
        max_issues=int(args.max_issues),
        cache_base=args.dir,
        yes=True,
    )
    db_path = db_paths[0]
    with ContriberossGraph(db_path, read_only=True) as g:
        report = check_local_branch(
            g,
            ctx["files_hunks"],
            branch=ctx["branch"],
            base_ref=ctx["base_ref"],
            merge_base_date=ctx.get("merge_base_date", ""),
            exclude_pr=args.exclude_pr,
        )

    if args.json:
        payload_text = report.model_dump_json(indent=2) + "\n"
        if getattr(args, "out", None):
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(payload_text, encoding="utf-8")
        else:
            print(payload_text, end="")
        return 1 if (args.strict and report.has_conflicts) else 0

    if getattr(args, "markdown", False):
        md_text = _render_branch_check_markdown(report)
        if getattr(args, "out", None):
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(md_text, encoding="utf-8")
        else:
            print(md_text, end="")
        return 1 if (args.strict and report.has_conflicts) else 0

    if not report.has_conflicts and not report.has_merge_lag and not report.dead_code_warnings and not report.import_cycle_warnings:
        console.print(
            Panel(
                f"[bold green]{escape_markup(report.verdict)}[/bold green]\n"
                f"Branch [bold]{escape_markup(report.branch)}[/bold] vs [dim]{escape_markup(report.base_ref)}[/dim] "
                f"({len(report.changed_files)} changed file(s), {report.elapsed_ms} ms)",
                title=f"contribeross check — {escape_markup(report.repo or resolved_target)}",
                border_style="green",
            )
        )
        if report.reviewers:
            revs = ", ".join(
                f"@{r['login']}" + (f" [{r['governance_role']}]" if r.get("governance_role") else "")
                for r in report.reviewers[:4]
            )
            console.print(f"[dim]Likely reviewers: {escape_markup(revs)}[/dim]")
        if args.ui and report.focus_file:
            return _launch_ui_focused(db_path, query_params={"file": report.focus_file}, port=args.port)
        return 0

    border = "red" if report.verdict.startswith("STOP") else "yellow"
    console.print(
        Panel(
            f"[bold {border}]{escape_markup(report.verdict)}[/bold {border}]\n"
            f"Branch [bold]{escape_markup(report.branch)}[/bold] vs [dim]{escape_markup(report.base_ref)}[/dim] "
            f"({len(report.changed_files)} changed file(s), {report.elapsed_ms} ms)\n"
            f"[dim]Inspect visually: `contribeross check --ui`[/dim]",
            title=f"contribeross check — {escape_markup(report.repo or resolved_target)}",
            border_style=border,
        )
    )
    if report.conflicts:
        t = Table(title="Colliding Open PRs Touching Your Local Branch Files")
        t.add_column("PR", style="cyan", no_wrap=True)
        t.add_column("Risk", no_wrap=True)
        t.add_column("File & Hunk Proximity", overflow="fold", ratio=2)
        t.add_column("Action", overflow="fold", ratio=2)
        for c in report.conflicts[:12]:
            rc = "red" if c.risk == "HIGH" else ("yellow" if c.risk == "MEDIUM" else "green")
            files_desc = "; ".join(
                f"{d['path']}" + (f" [{d['hunk_summary']}]" if d.get("hunk_summary") else "")
                for d in c.overlap_details[:3]
            )
            t.add_row(
                f"#{c.number}" + (" (draft)" if c.draft else ""),
                f"[{rc}]{c.risk}[/{rc}]",
                escape_markup(files_desc),
                escape_markup(c.recommendation),
            )
        console.print(t)
    if report.recent_merged_conflicts:
        tm = Table(title="Merged Onto Base Since You Branched (Rebase Check)")
        tm.add_column("Merged PR", style="magenta", no_wrap=True)
        tm.add_column("Risk", no_wrap=True)
        tm.add_column("File & Hunk Proximity", overflow="fold", ratio=2)
        tm.add_column("Action", overflow="fold", ratio=2)
        for m in report.recent_merged_conflicts[:8]:
            rc = "red" if m.risk == "HIGH" else ("yellow" if m.risk == "MEDIUM" else "green")
            files_desc = "; ".join(
                f"{d['path']}" + (f" [{d['hunk_summary']}]" if d.get("hunk_summary") else "")
                for d in m.overlap_details[:3]
            )
            tm.add_row(
                f"#{m.number} ({m.merged_at[:10]})",
                f"[{rc}]{m.risk}[/{rc}]",
                escape_markup(files_desc),
                escape_markup(m.recommendation),
            )
        console.print(tm)
    if report.dead_code_warnings:
        for w in report.dead_code_warnings[:5]:
            console.print(f"[yellow]Dead-code warning:[/yellow] {escape_markup(w['path'])} — {escape_markup(w['reason'])}")
    if report.import_cycle_warnings:
        for cyc in report.import_cycle_warnings[:5]:
            console.print(f"[yellow]Import cycle warning:[/yellow] {escape_markup(str(cyc.get('detail') or ''))}")
    if args.ui and report.focus_file:
        return _launch_ui_focused(db_path, query_params={"file": report.focus_file}, port=args.port)
    return 1 if (args.strict and report.has_conflicts) else 0


def _cmd_graph_audit(args: argparse.Namespace) -> int:
    """Run Tarjan SCC cycle detection (code imports + workflow DAG), branch contention, and PR conflict islands."""
    raw_target = (args.target or ".").strip()
    p = Path(raw_target)
    target_label = raw_target

    if p.is_file() and p.suffix.lower() == ".rl":
        with ContriberossGraph(p, read_only=True) as g:
            report = analyze_repo_graph_health(g)
    elif p.is_dir():
        repo_slug = detect_git_repo_slug(p) or p.resolve().name
        target_label = repo_slug
        with tempfile.TemporaryDirectory(prefix="contribeross_audit_") as td:
            tmp_rl = Path(td) / "audit.rl"
            with ContriberossGraph(tmp_rl, read_only=False) as g:
                g.ensure_schema()
                g.upsert_repo(repo_slug)
                scan_local_repo(p, repo_slug, g, max_commits=0)
            with ContriberossGraph(tmp_rl, read_only=True) as g:
                report = analyze_repo_graph_health(g)
    else:
        db_path = _resolve_db_or_slug(
            raw_target,
            refresh=bool(args.refresh),
            full_refresh=bool(getattr(args, "full_refresh", False)),
            cache_base=args.dir,
            max_prs=int(args.max_prs),
            max_issues=0,
        )
        with ContriberossGraph(db_path, read_only=True) as g:
            report = analyze_repo_graph_health(g)

    has_dag_or_race_issues = (
        not report.is_code_dag or not report.is_workflow_dag or bool(report.workflow_contention)
    )
    strict_fail = bool(args.strict and has_dag_or_race_issues)

    if args.json:
        payload = report.model_dump_json(indent=2) + "\n"
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(payload, encoding="utf-8")
        else:
            print(payload, end="")
        return 1 if strict_fail else 0

    if args.markdown:
        md = _render_graph_audit_markdown(report, target_label)
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(md, encoding="utf-8")
        else:
            print(md, end="")
        return 1 if strict_fail else 0

    border = "green" if not has_dag_or_race_issues else "yellow"
    headline = (
        "PASS — Code imports and workflows form clean DAGs (0 cycles, 0 branch-write races)"
        if not has_dag_or_race_issues
        else (
            f"ISSUES FOUND — {len(report.code_import_cycles)} code cycle(s), "
            f"{len(report.workflow_cycles) + len(report.workflow_job_cycles)} workflow cycle(s), "
            f"{len(report.workflow_contention)} workflow race(s)"
        )
    )
    console.print(
        Panel(
            f"[bold {border}]{headline}[/bold {border}]\n"
            f"[dim]{escape_markup(report.repo or target_label)} · "
            f"{len(report.pr_conflict_islands)} PR conflict island(s) · {report.elapsed_ms} ms[/dim]",
            title="contribeross graph-audit",
            border_style=border,
        )
    )
    if report.code_import_cycles:
        t = Table(title="Circular Code Import Cycles (Tarjan SCC)")
        t.add_column("Severity", no_wrap=True)
        t.add_column("Cycle Path", overflow="fold")
        for c in report.code_import_cycles[:20]:
            t.add_row(f"[yellow]{c.severity}[/yellow]", escape_markup(" -> ".join(c.cycle_path)))
        console.print(t)
    if report.workflow_cycles or report.workflow_job_cycles:
        tw = Table(title="Workflow DAG Cycles (Tarjan SCC)")
        tw.add_column("Domain", no_wrap=True)
        tw.add_column("Details", overflow="fold")
        for c in [*report.workflow_cycles, *report.workflow_job_cycles][:20]:
            tw.add_row(f"[red]{c.domain}[/red]", escape_markup(c.detail))
        console.print(tw)
    if report.workflow_contention:
        tc = Table(title="Workflow Branch-Write Contention")
        tc.add_column("Branch", style="cyan", no_wrap=True)
        tc.add_column("Contending Workflows", overflow="fold")
        tc.add_column("Recommendation", overflow="fold")
        for w in report.workflow_contention[:20]:
            tc.add_row(escape_markup(w.resource), escape_markup(", ".join(w.workflows)), escape_markup(w.recommendation))
        console.print(tc)
    if report.pr_conflict_islands:
        ti = Table(title="Open PR Conflict Islands (Union-Find Merge Order)")
        ti.add_column("Island", no_wrap=True)
        ti.add_column("PRs", no_wrap=True)
        ti.add_column("Shared Files", no_wrap=True)
        ti.add_column("Suggested Merge Order", overflow="fold")
        for isl in report.pr_conflict_islands[:10]:
            order = " -> ".join(
                f"#{int(s['number'])}" + (" (draft)" if s.get("draft") else "")
                for s in isl.recommended_merge_order[:8]
            )
            ti.add_row(f"#{isl.island_id}", str(len(isl.pr_numbers)), str(len(isl.shared_files)), escape_markup(order))
        console.print(ti)
    return 1 if strict_fail else 0


def _cmd_report(args: argparse.Namespace) -> int:
    """Export a shareable Markdown checklist or JSON report projected from a Relate .rl graph."""
    db_path = _resolve_db_or_slug(
        args.target,
        refresh=bool(args.refresh),
        full_refresh=bool(args.full_refresh),
        cache_base=args.dir,
        max_prs=int(args.max_prs),
        max_issues=int(args.max_issues),
    )
    if db_path is None:
        console.print(f"[red]Database not found or invalid repo slug:[/red] {escape_markup(str(args.target))}")
        return 1
    with ContriberossGraph(db_path, read_only=True) as g:
        data = build_repo_report_data(g, triage_limit=int(args.limit))

    rendered = json.dumps(data, indent=2, default=str) if args.json else render_repo_report_markdown(data)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        s = data["summary"]
        console.print(
            Panel(
                f"Wrote {'JSON' if args.json else 'Markdown'} report for [bold]{escape_markup(str(data['repo'] or args.target))}[/bold] "
                f"to [cyan]{escape_markup(str(out_path))}[/cyan]\n"
                f"Conflicts: {s['conflict_files']} | Dead code: {s['dead_code_files']} | "
                f"Security: {s['security_actionable']}/{s['security_total']} actionable | "
                f"Open issues: {s['total_open_issues']} ({data['elapsed_ms']} ms)",
                title="contribeross report",
                border_style="green",
            )
        )
    else:
        print(rendered)
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    db_targets = _resolve_ui_targets(
        list(args.db or []),
        demo=bool(args.demo),
        refresh=bool(args.refresh),
        full_refresh=bool(getattr(args, "full_refresh", False)),
        max_prs=int(args.max_prs),
        max_issues=int(args.max_issues),
        cache_base=args.dir,
        yes=bool(args.yes),
    )
    requested_port = 8765 if args.port is None else int(args.port)
    auto_port = args.port is None
    server = create_ui_server(db_targets, port=requested_port, auto_port=auto_port)
    url = f"http://127.0.0.1:{server.server_port}"
    db_list = ", ".join(server.db_map.keys())
    port_note = (
        f"\n[yellow]Note: port {requested_port} was in use; bound to {server.server_port} automatically.[/yellow]"
        if server.server_port != requested_port
        else ""
    )
    console.print(
        Panel(
            f"Serving live Relate Preflight Explorer at [link={url}][bold cyan]{url}[/bold cyan][/link]{port_note}\n"
            f"[dim]Open link: Cmd+Click (macOS) or Ctrl+Click (Linux/Windows), or launch with --open[/dim]\n"
            f"Loaded snapshot(s): [dim]{db_list}[/dim] (read-only)\n"
            "Press Ctrl+C to stop.",
            title="contribeross ui",
            border_style="blue",
        )
    )
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    server = create_mcp_server(default_db=args.db)
    server.run()
    return 0


_CORE_COMMANDS: tuple[str, ...] = ("check", "triage", "profile", "ui")
_ADVANCED_COMMAND_ORDER: tuple[str, ...] = (
    "preflight",
    "report",
    "graph-audit",
    "hotspots",
    "ingest",
    "handoff",
    "security-triage",
    "overlay-asg",
    "contributor",
    "viz",
    "query",
    "stats",
    "mcp",
)


class _GroupedSubparsersFormatter(argparse.RawDescriptionHelpFormatter):
    """Render top-level subcommands grouped into Core vs. Advanced / Plumbing sections."""

    def _format_action(self, action: argparse.Action) -> str:
        if not isinstance(action, argparse._SubParsersAction):
            return super()._format_action(action)
        by_name: dict[str, argparse.Action] = {sub.dest: sub for sub in action._get_subactions()}
        core = [by_name[n] for n in _CORE_COMMANDS if n in by_name]
        adv_ordered = [by_name[n] for n in _ADVANCED_COMMAND_ORDER if n in by_name]
        seen = {a.dest for a in core} | {a.dest for a in adv_ordered}
        extra = [sub for sub in action._get_subactions() if sub.dest not in seen]
        advanced = [*adv_ordered, *extra]

        lines: list[str] = []
        if core:
            lines.append("Core commands:")
            for sub in core:
                lines.append(f"  {sub.dest:<18} {sub.help or ''}")
        if advanced:
            if lines:
                lines.append("")
            lines.append("Advanced / plumbing commands:")
            for sub in advanced:
                lines.append(f"  {sub.dest:<18} {sub.help or ''}")
        return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="contribeross",
        description="Embedded graph preflight for open-source contributors, powered by Relate by Neo4j.",
        formatter_class=_GroupedSubparsersFormatter,
    )
    parser.add_argument("-V", "--version", action="version", version=f"contribeross {__version__}")
    sub = parser.add_subparsers(dest="command", required=False, title="commands", metavar="<command>")

    p_ing = sub.add_parser("ingest", help="Ingest a GitHub repo (+ optional local checkout) into a Relate .rl graph.")
    p_ing.add_argument("repo", help="GitHub owner/repo (e.g. datafusion-contrib/datafusion-variant)")
    p_ing.add_argument("--out", "-o", default=None, help="Output Relate .rl file path (default: <cache>/repos/<owner>__<repo>.rl)")
    p_ing.add_argument(
        "--local-repo",
        "--repo-dir",
        dest="local_repo",
        default=None,
        help="Optional path to a local git checkout for AST/workflow/co-change edges",
    )
    p_ing.add_argument("--dir", default=None, help="Cache directory when --out is omitted (default: ~/.cache/contribeross)")
    p_ing.add_argument("--max-prs", type=int, default=40, help="Max recent PRs to ingest (default: 40)")
    p_ing.add_argument("--max-issues", type=int, default=40, help="Max recent issues to ingest (default: 40)")
    p_ing.add_argument("--prs", default=None, help="Comma-separated extra PR numbers to include")
    p_ing.add_argument("--issues", default=None, help="Comma-separated extra issue numbers to include")
    p_ing.add_argument("--focus", default=None, help="Comma-separated path prefixes when scanning huge local monorepos")
    p_ing.add_argument(
        "--incremental",
        "--refresh",
        dest="incremental",
        action="store_true",
        help="Only fetch issues/PRs updated since the graph's ingested_at watermark",
    )
    p_ing.add_argument("--json", action="store_true", help="Output JSON summary")
    p_ing.set_defaults(func=_cmd_ingest)

    p_pre = sub.add_parser(
        "preflight",
        help="Run 4-engine OSS contribution preflight against a .rl file, owner/repo, or owner/repo#issue.",
    )
    p_pre.add_argument(
        "db",
        nargs="?",
        default="",
        help="Relate .rl file, GitHub owner/repo, owner/repo#issue, or local checkout (default: current repo)",
    )
    p_pre.add_argument("--issue", type=int, default=None, help="Issue number to analyze")
    p_pre.add_argument("--file", "-f", action="append", default=[], help="Target file path(s) to check (repeatable)")
    p_pre.add_argument("--query", "-q", default="", help="Free-text topic or symbol query for hybrid search")
    p_pre.add_argument("--exclude-pr", type=int, default=None, help="Exclude a specific PR number from collisions")
    p_pre.add_argument("--actor", default="", help="Current GitHub login (downgrades own draft PRs to soft warnings; auto-detected if omitted)")
    p_pre.add_argument(
        "--repo-dir",
        "--local-repo",
        dest="repo_dir",
        default=".",
        help="Local git checkout directory for repo/actor detection (default: current directory)",
    )
    p_pre.add_argument("--dir", default=None, help="Cache directory for live-ingested .rl snapshots")
    p_pre.add_argument("--refresh", action="store_true", help="Incremental delta refresh when target is owner/repo")
    p_pre.add_argument("--full-refresh", action="store_true", help="Force full clean re-ingest when target is owner/repo")
    p_pre.add_argument("--max-prs", type=int, default=40, help="Max recent PRs when auto-ingesting (default: 40)")
    p_pre.add_argument("--max-issues", type=int, default=40, help="Max recent issues when auto-ingesting (default: 40)")
    p_pre.add_argument("--viz", default=None, help="Optional output .html path for interactive graph visualization")
    p_pre.add_argument("--markdown", action="store_true", help="Output clean GitHub-flavored Markdown")
    p_pre.add_argument("--out", "-o", default=None, help="Write --markdown or --json output to a file instead of stdout")
    p_pre.add_argument("--json", action="store_true", help="Output JSON report")
    p_pre.set_defaults(func=_cmd_preflight)

    p_st = sub.add_parser("stats", help="Show node and edge counts in a Relate .rl graph.")
    p_st.add_argument("db", help="Path to a Relate .rl graph file")
    p_st.add_argument("--json", action="store_true", help="Output JSON")
    p_st.set_defaults(func=_cmd_stats)

    p_q = sub.add_parser("query", help="Run a read-only Cypher query against a Relate .rl graph.")
    p_q.add_argument("db", help="Path to a Relate .rl graph file")
    p_q.add_argument("cypher", help="Read-only Cypher query")
    p_q.set_defaults(func=_cmd_query)

    p_v = sub.add_parser("viz", help="Export an interactive zero-CDN HTML graph from a Relate .rl file.")
    p_v.add_argument("db", help="Path to a Relate .rl graph file")
    p_v.add_argument("--out", "-o", required=True, help="Output .html file path")
    p_v.add_argument("--issue", type=int, default=None, help="Optional issue focus")
    p_v.add_argument("--file", "-f", action="append", default=[], help="Optional target file(s)")
    p_v.add_argument("--query", "-q", default="", help="Optional query focus")
    p_v.set_defaults(func=_cmd_viz)

    p_tr = sub.add_parser("triage", help="Rank open issues by Safe-to-Pick score using Relate graph signals.")
    p_tr.add_argument("db", nargs="?", default="", help="Relate .rl file, GitHub owner/repo slug, or local git checkout (default: current repo)")
    p_tr.add_argument("--limit", type=int, default=15, help="Max issues to display (default: 15)")
    p_tr.add_argument(
        "--repo-dir",
        "--local-repo",
        dest="repo_dir",
        default=".",
        help="Local git checkout directory when target is omitted (default: current directory)",
    )
    p_tr.add_argument("--refresh", action="store_true", help="Incremental delta refresh when target is owner/repo")
    p_tr.add_argument("--full-refresh", action="store_true", help="Force full clean re-ingest when target is owner/repo")
    p_tr.add_argument("--max-prs", type=int, default=40, help="Max recent PRs when auto-ingesting (default: 40; raise on high-velocity repos)")
    p_tr.add_argument("--max-issues", type=int, default=40, help="Max recent issues when auto-ingesting (default: 40)")
    p_tr.add_argument("--dir", default=None, help="Cache directory for live-ingested .rl snapshots")
    p_tr.add_argument("--json", action="store_true", help="Output JSON")
    p_tr.set_defaults(func=_cmd_triage)

    p_co = sub.add_parser("contributor", help="Inspect a contributor's PRs, live conflict radar, reviewers, and adjacent issues.")
    p_co.add_argument("db", help="Path to a Relate .rl graph file")
    p_co.add_argument("login", help="GitHub handle (<github-handle>)")
    p_co.add_argument("--json", action="store_true", help="Output JSON")
    p_co.set_defaults(func=_cmd_contributor)

    p_hs = sub.add_parser("hotspots", help="Surface repo-wide merge-conflict files, dead code, hidden committers, and coupled pairs.")
    p_hs.add_argument("db", nargs="?", default="", help="Relate .rl file, GitHub owner/repo slug, or local git checkout (default: current repo)")
    p_hs.add_argument("--refresh", action="store_true", help="Incremental delta refresh when target is owner/repo")
    p_hs.add_argument("--full-refresh", action="store_true", help="Force full clean re-ingest when target is owner/repo")
    p_hs.add_argument("--dir", default=None, help="Cache directory for live-ingested .rl snapshots")
    p_hs.add_argument("--json", action="store_true", help="Output JSON")
    p_hs.set_defaults(func=_cmd_hotspots)

    p_rep = sub.add_parser(
        "report",
        help="Export a shareable Markdown checklist or JSON report (conflicts, dead code, security, triage) from a .rl graph or GitHub repo.",
    )
    p_rep.add_argument(
        "target",
        nargs="?",
        default="",
        help="Relate .rl file, GitHub owner/repo slug, or local git checkout (default: auto-detect current git repo)",
    )
    p_rep.add_argument("--out", "-o", default=None, help="Write report to a file instead of stdout (e.g. report.md)")
    p_rep.add_argument("--json", action="store_true", help="Export machine-readable JSON instead of Markdown")
    p_rep.add_argument("--limit", type=int, default=25, help="Max open issues to include in triage section (default: 25)")
    p_rep.add_argument("--refresh", action="store_true", help="Incremental delta refresh when target is owner/repo")
    p_rep.add_argument("--full-refresh", action="store_true", help="Force full clean re-ingest when target is owner/repo")
    p_rep.add_argument("--max-prs", type=int, default=40, help="Max recent PRs when auto-ingesting (default: 40)")
    p_rep.add_argument("--max-issues", type=int, default=40, help="Max recent issues when auto-ingesting (default: 40)")
    p_rep.add_argument("--dir", default=None, help="Cache directory for live-ingested .rl snapshots")
    p_rep.set_defaults(func=_cmd_report)

    p_ov = sub.add_parser("overlay-asg", help="Overlay ai-sec-gate JSON or SARIF findings onto a Relate .rl graph.")
    p_ov.add_argument("db", help="Path to a Relate .rl graph file")
    p_ov.add_argument("report", help="Path to ai-sec-gate JSON or SARIF 2.1.0 report")
    p_ov.add_argument("--only-known-files", action="store_true", help="Only import findings for files already in the .rl graph")
    p_ov.add_argument("--exclude-rules", default="", help="Comma-separated rule IDs to skip (e.g. RS-UNSAFE-001)")
    p_ov.add_argument("--max-findings", type=int, default=250, help="Max findings to overlay (default: 250)")
    p_ov.add_argument("--json", action="store_true", help="Output JSON")
    p_ov.set_defaults(func=_cmd_overlay_asg)

    p_st2 = sub.add_parser("security-triage", help="Graph-triage overlaid security findings against open PRs & dead code.")
    p_st2.add_argument("db", help="Path to a Relate .rl graph file")
    p_st2.add_argument("--rule", default="", help="Filter by specific rule ID (e.g. CI-PERM-001)")
    p_st2.add_argument("--severity", default="", help="Filter by severity (CRITICAL/HIGH/MEDIUM/LOW)")
    p_st2.add_argument("--json", action="store_true", help="Output JSON")
    p_st2.set_defaults(func=_cmd_security_triage)

    p_ho = sub.add_parser("handoff", help="Generate a compact Markdown Agent Context Brief ready to paste into any coding agent.")
    p_ho.add_argument("db", help="Path to a Relate .rl graph file")
    p_ho.add_argument("--pr", type=int, default=None, help="Generate a conflict + review brief for a specific PR number")
    p_ho.add_argument("--contributor", default="", help="Generate a brief for a contributor's open PRs (<github-handle>)")
    p_ho.add_argument("--include-merged", action="store_true", help="Include merged/closed PRs with --contributor")
    p_ho.add_argument("--issue", type=int, default=None, help="Generate a preflight brief for an issue number")
    p_ho.add_argument("--file", "-f", action="append", default=[], help="Target file path(s) for preflight brief")
    p_ho.add_argument("--query", "-q", default="", help="Topic query for preflight brief")
    p_ho.add_argument("--security", action="store_true", help="Generate a graph-triaged security finding brief")
    p_ho.add_argument("--rule", default="", help="Optional rule ID filter with --security")
    p_ho.add_argument("--severity", default="", help="Optional severity filter with --security")
    p_ho.add_argument("--out", "-o", default=None, help="Write Markdown brief to a file instead of stdout")
    p_ho.set_defaults(func=_cmd_handoff)

    p_prof = sub.add_parser(
        "profile",
        help="Build or render a cross-repo Contributor Graph Portfolio (.rl + standalone shareable HTML).",
    )
    p_prof.add_argument("login", help="GitHub handle (<github-handle>)")
    p_prof.add_argument("--db", default=None, help="Read from an existing portfolio .rl graph offline (skip GitHub ingest)")
    p_prof.add_argument("--out", "-o", default=None, help="Output Relate .rl file path when ingesting live")
    p_prof.add_argument("--html", default=None, help="Export standalone zero-CDN interactive Graph Portfolio HTML")
    p_prof.add_argument("--max-prs", type=int, default=60, help="Max public PRs to ingest (default: 60)")
    p_prof.add_argument("--max-issues", type=int, default=30, help="Max public issues to ingest (default: 30)")
    p_prof.add_argument("--external-only", action="store_true", help="Only include external upstream repos (skip own repos)")
    p_prof.add_argument(
        "--local-repos",
        default="",
        help="Comma-separated local git checkout paths to record exact first-commit date & commit counts",
    )
    p_prof.add_argument(
        "--policy",
        choices=["curated", "all"],
        default="curated",
        help="Inclusion grammar: 'curated' excludes untagged coursework/exercises (default: curated)",
    )
    p_prof.add_argument(
        "--manifest",
        default=None,
        help="Optional YAML/JSON portfolio manifest defining explicit include/exclude rules",
    )
    p_prof.add_argument("--json", action="store_true", help="Output JSON report")
    p_prof.set_defaults(func=_cmd_profile)

    p_chk = sub.add_parser(
        "check",
        help="Check local branch diff, GitHub PR (`owner/repo#pr`), or Issue (`owner/repo#issue` preflight) — auto-detected.",
    )
    p_chk.add_argument(
        "target",
        nargs="?",
        default="",
        help="Optional GitHub PR/Issue URL, `owner/repo#num`, `owner/repo`, local .rl file, or #num (auto-detects local git repo if omitted)",
    )
    p_chk.add_argument(
        "pr",
        nargs="?",
        default=None,
        help="Optional PR or Issue number when target is `owner/repo` or `.rl` (omit to check local git branch diff)",
    )
    p_chk.add_argument("--db", default=None, help="Existing local Relate .rl snapshot to check against offline")
    p_chk.add_argument("--base", default="", help="Git base ref for local branch diff (auto-detects upstream/main or origin/main)")
    p_chk.add_argument("--exclude-pr", type=int, default=None, help="Exclude a specific PR number (auto-excluded if head_ref matches local branch)")
    p_chk.add_argument("--actor", default="", help="Current GitHub login (downgrades own draft PRs to soft warnings; auto-detected if omitted)")
    p_chk.add_argument(
        "--repo-dir",
        "--local-repo",
        dest="repo_dir",
        default=".",
        help="Local git checkout directory (default: current directory)",
    )
    p_chk.add_argument("--dir", default=None, help="Cache directory for live-ingested .rl snapshots")
    p_chk.add_argument("--refresh", action="store_true", help="Incremental delta refresh of cached GitHub snapshot before checking")
    p_chk.add_argument("--full-refresh", action="store_true", help="Force full clean re-ingest of GitHub snapshot before checking")
    p_chk.add_argument("--max-prs", type=int, default=40, help="Max recent PRs when auto-ingesting (default: 40)")
    p_chk.add_argument("--max-issues", type=int, default=0, help="Max recent issues when auto-ingesting (default: 0 for fast conflict checks)")
    p_chk.add_argument("--ui", action="store_true", help="Launch the interactive Web UI focused directly on the PR or conflicting file")
    p_chk.add_argument("--port", type=int, default=None, help="Local port for --ui (default: 8765)")
    p_chk.add_argument("--strict", action="store_true", help="Exit with code 1 when open PR collisions are found (for CI / pre-push hooks)")
    p_chk.add_argument("--markdown", action="store_true", help="Output clean GitHub-flavored Markdown (ideal for $GITHUB_STEP_SUMMARY)")
    p_chk.add_argument("--out", "-o", default=None, help="Write --markdown or --json output to a file instead of stdout")
    p_chk.add_argument("--json", action="store_true", help="Output JSON report")
    p_chk.set_defaults(func=_cmd_check)

    p_ga = sub.add_parser(
        "graph-audit",
        help="Validate code import & workflow DAGs (Tarjan SCC cycle detection), workflow branch races, and PR conflict islands.",
    )
    p_ga.add_argument(
        "target",
        nargs="?",
        default=".",
        help="Local git checkout directory (offline, default: '.'), Relate .rl file, or GitHub owner/repo slug",
    )
    p_ga.add_argument("--refresh", action="store_true", help="Incremental delta refresh when target is owner/repo")
    p_ga.add_argument("--full-refresh", action="store_true", help="Force full clean re-ingest when target is owner/repo")
    p_ga.add_argument("--max-prs", type=int, default=40, help="Max recent PRs when auto-ingesting owner/repo (default: 40)")
    p_ga.add_argument("--dir", default=None, help="Cache directory for live-ingested .rl snapshots")
    p_ga.add_argument("--out", "-o", default=None, help="Write --markdown or --json output to a file instead of stdout")
    p_ga.add_argument("--markdown", action="store_true", help="Output clean GitHub-flavored Markdown (ideal for $GITHUB_STEP_SUMMARY)")
    p_ga.add_argument("--json", action="store_true", help="Output JSON report")
    p_ga.add_argument("--strict", action="store_true", help="Exit with code 1 when code/workflow cycles or branch-write races are found")
    p_ga.set_defaults(func=_cmd_graph_audit)

    p_ui = sub.add_parser("ui", help="Launch live loopback-only interactive Relate web explorer.")
    p_ui.add_argument(
        "db",
        nargs="*",
        help="Path(s) to Relate .rl file(s)/folder, or GitHub owner/repo slug(s). Omit or pass --demo for prebuilt demo snapshots.",
    )
    p_ui.add_argument("--demo", action="store_true", help="Launch with the prebuilt 3-repo demo snapshots (prompts before downloading)")
    p_ui.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt when downloading demo snapshots")
    p_ui.add_argument("--dir", default=None, help="Directory to store downloaded/cached .rl files (default: ~/.cache/contribeross)")
    p_ui.add_argument("--refresh", action="store_true", help="Re-download demo snapshots or incremental delta refresh of live GitHub repo(s)")
    p_ui.add_argument("--full-refresh", action="store_true", help="Force full clean re-ingest of live GitHub repo(s)")
    p_ui.add_argument("--max-prs", type=int, default=40, help="Max recent PRs when auto-ingesting a GitHub owner/repo (default: 40)")
    p_ui.add_argument("--max-issues", type=int, default=40, help="Max recent issues when auto-ingesting a GitHub owner/repo (default: 40)")
    p_ui.add_argument("--port", type=int, default=None, help="Local port on 127.0.0.1 (default: 8765, auto-picks next free port if busy)")
    p_ui.add_argument("--open", action="store_true", help="Automatically open the explorer URL in your default browser")
    p_ui.set_defaults(func=_cmd_ui)

    p_m = sub.add_parser("mcp", help="Start the contribeross FastMCP server over stdio.")
    p_m.add_argument("--db", default=None, help="Default path to a Relate .rl graph file")
    p_m.set_defaults(func=_cmd_mcp)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        _print_quickstart()
        sys.exit(0)
    try:
        rc = args.func(args)
    except (relate.OperationalError, ValueError, FileNotFoundError, PermissionError, OSError, httpx.HTTPError) as exc:
        console.print(f"[red]Error:[/red] {escape_markup(str(exc))}")
        sys.exit(1)
    sys.exit(rc)


if __name__ == "__main__":
    main()
