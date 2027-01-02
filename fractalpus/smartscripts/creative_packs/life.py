"""Life & Everyday Superpower SmartScripts pack (`life/*`).

Pure Python 3.10+ standard library plus ``windows_silent_subprocess_kwargs``.
Zero third-party dependencies, zero network/LLM calls, and every output is
derived strictly from real inputs, repository files, or upstream ports.
"""

# cli-only-intentional: reason=On-demand user-invoked SmartScript pack dispatched via fractalpus smartscripts run / fractalpus.commands expiry=2027-07-01
from __future__ import annotations

import csv
import datetime as dt
import html
import importlib
import inspect
import io
import json
import re
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs  # noqa: F401

__all__ = [
    "PACK_HANDLERS",
    "run_cross_app_pipeline",
    "run_meeting_or_video_to_playbook",
    "run_repo_onboarding_tutor",
    "run_voice_braindump_to_action",
]


# ---------------------------------------------------------------------------
# Shared Helpers
# ---------------------------------------------------------------------------


def _esc(value: object) -> str:
    """Escape any value safely for HTML or SVG embedding."""
    return html.escape(str(value), quote=True)


def _slugify(value: str, default: str = "item") -> str:
    """Return a clean lowercase kebab-case slug."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return cleaned or default


def _norm_root(repo_root: str | Path) -> Path:
    return Path(repo_root).expanduser().resolve()


def _resolve_input_path(root: Path, raw_path: str | Path) -> Path:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    return candidate.resolve()


def _write_utf8(path: Path, content: str) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    path.write_bytes(raw)
    return len(raw)


def _error_envelope(
    pack_id: str,
    summary: str,
    ports: dict[str, Any] | None = None,
    receipts: dict[str, Any] | None = None,
    composed_stages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "ports": ports if ports is not None else {},
        "summary": summary,
        "receipts": receipts if receipts is not None else {},
    }
    if composed_stages is not None:
        out["composed_stages"] = composed_stages
    return out


def _invoke_stage(fn: Callable[..., Any], **candidates: Any) -> Any:
    """Invoke a stage callable passing only kwargs accepted by its signature."""
    sig = inspect.signature(fn)
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if accepts_var_kw:
        kwargs = {k: v for k, v in candidates.items() if v is not None}
    else:
        kwargs = {
            k: v
            for k, v in candidates.items()
            if k in sig.parameters and v is not None
        }
    return fn(**kwargs)


def _extract_text_input(
    root: Path,
    transcript: str,
    transcript_path: str | Path | None,
    upstream_ports: dict[str, Any] | None,
) -> tuple[str, str]:
    """Read raw text from direct transcript, file path, or upstream ports."""
    if transcript and str(transcript).strip():
        return str(transcript), "transcript"

    if transcript_path is not None and str(transcript_path).strip():
        path = _resolve_input_path(root, transcript_path)
        if not path.is_file():
            return "", f"missing_file:{path}"
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return "", f"read_error:{exc}"
        return text, f"file:{path}"

    if isinstance(upstream_ports, dict):
        brief = upstream_ports.get("MarkdownBrief")
        if isinstance(brief, str) and brief.strip():
            return brief, "upstream:MarkdownBrief"
        if isinstance(brief, dict):
            for key in ("markdown", "content", "text", "body"):
                val = brief.get(key)
                if isinstance(val, str) and val.strip():
                    return val, f"upstream:MarkdownBrief.{key}"
        for key, val in upstream_ports.items():
            if isinstance(val, str) and val.strip():
                return val, f"upstream:{key}"

    return "", "empty"


def _page_shell(title: str, body: str, extra_css: str = "", extra_js: str = "") -> str:
    """Wrap HTML body inside a self-contained dark-mode page shell (zero CDN)."""
    safe_title = _esc(title)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{safe_title}</title>\n"
        "<style>\n"
        ":root{--bg:#0d1117;--surface:#161b22;--surface-alt:#1f2630;"
        "--border:#30363d;--text:#e6edf3;--muted:#8b949e;"
        "--accent:#58a6ff;--green:#3fb950;--warn:#d29922;--danger:#f85149;}\n"
        "*{box-sizing:border-box;}\n"
        "body{margin:0;background:var(--bg);color:var(--text);"
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;"
        "line-height:1.55;}\n"
        "code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;}\n"
        "pre{background:#0a0e14;border:1px solid var(--border);border-radius:8px;"
        "padding:12px;overflow-x:auto;font-size:13px;}\n"
        ".container{max-width:1120px;margin:0 auto;padding:24px;}\n"
        ".card{background:var(--surface);border:1px solid var(--border);"
        "border-radius:12px;padding:18px;margin-bottom:16px;}\n"
        ".pill{display:inline-block;padding:2px 10px;border-radius:999px;"
        "background:var(--surface-alt);border:1px solid var(--border);"
        "color:var(--muted);font-size:12px;}\n"
        "table{width:100%;border-collapse:collapse;font-size:13px;}\n"
        "th,td{border:1px solid var(--border);padding:8px 10px;text-align:left;vertical-align:top;}\n"
        "th{background:var(--surface-alt);color:var(--text);font-weight:600;}\n"
        "a{color:var(--accent);}\n"
        f"{extra_css}\n"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        f"{body}\n"
        f"<script>\n{extra_js}\n</script>\n"
        "</body>\n"
        "</html>\n"
    )


# ---------------------------------------------------------------------------
# 1. life/repo-onboarding-tutor (Flagship Composite #4)
# ---------------------------------------------------------------------------


def _run_or_reuse_upstream(
    stage_id: str,
    pack_id: str,
    module_path: str,
    func_name: str,
    produced_port: str,
    consumed_ports: list[str],
    upstream_ports: dict[str, Any],
    call_kwargs: dict[str, Any],
) -> tuple[bool, Any, dict[str, Any]]:
    """Reuse pre-supplied port or lazy-import and execute real upstream runner."""
    t0 = time.perf_counter()
    if upstream_ports.get(produced_port):
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        val = upstream_ports[produced_port]
        receipt = {
            "stage_id": stage_id,
            "pack_id": pack_id,
            "entrypoint": f"{module_path}:{func_name}",
            "consumed_ports": list(consumed_ports),
            "produced_port": produced_port,
            "status": "reused_upstream",
            "elapsed_ms": elapsed,
            "receipt_summary": f"Reused pre-supplied {produced_port} port.",
        }
        return True, val, receipt

    try:
        mod = importlib.import_module(module_path)
    except (ModuleNotFoundError, ImportError) as exc:
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        receipt = {
            "stage_id": stage_id,
            "pack_id": pack_id,
            "entrypoint": f"{module_path}:{func_name}",
            "consumed_ports": list(consumed_ports),
            "produced_port": produced_port,
            "status": "missing_module",
            "elapsed_ms": elapsed,
            "receipt_summary": f"ImportError: {exc}",
        }
        return False, None, receipt

    fn = getattr(mod, func_name, None)
    if not callable(fn):
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        receipt = {
            "stage_id": stage_id,
            "pack_id": pack_id,
            "entrypoint": f"{module_path}:{func_name}",
            "consumed_ports": list(consumed_ports),
            "produced_port": produced_port,
            "status": "missing_entrypoint",
            "elapsed_ms": elapsed,
            "receipt_summary": f"Entrypoint {func_name} not found in {module_path}.",
        }
        return False, None, receipt

    try:
        result = _invoke_stage(fn, **call_kwargs)
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive stage boundary
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        receipt = {
            "stage_id": stage_id,
            "pack_id": pack_id,
            "entrypoint": f"{module_path}:{func_name}",
            "consumed_ports": list(consumed_ports),
            "produced_port": produced_port,
            "status": "error",
            "elapsed_ms": elapsed,
            "receipt_summary": f"{type(exc).__name__}: {exc}",
        }
        return False, None, receipt

    elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
    if not isinstance(result, dict) or not result.get("ok"):
        summary = (
            str(result.get("summary", "Upstream runner returned ok=False."))
            if isinstance(result, dict)
            else f"Unexpected upstream return type: {type(result).__name__}"
        )
        receipt = {
            "stage_id": stage_id,
            "pack_id": pack_id,
            "entrypoint": f"{module_path}:{func_name}",
            "consumed_ports": list(consumed_ports),
            "produced_port": produced_port,
            "status": "failed",
            "elapsed_ms": elapsed,
            "receipt_summary": summary,
        }
        return False, None, receipt

    ports_out = result.get("ports") or {}
    produced_val = ports_out.get(produced_port)
    if produced_val is None:
        receipt = {
            "stage_id": stage_id,
            "pack_id": pack_id,
            "entrypoint": f"{module_path}:{func_name}",
            "consumed_ports": list(consumed_ports),
            "produced_port": produced_port,
            "status": "missing_port",
            "elapsed_ms": elapsed,
            "receipt_summary": f"Upstream succeeded but did not emit {produced_port}.",
        }
        return False, None, receipt

    receipt = {
        "stage_id": stage_id,
        "pack_id": pack_id,
        "entrypoint": f"{module_path}:{func_name}",
        "consumed_ports": list(consumed_ports),
        "produced_port": produced_port,
        "status": "ok",
        "elapsed_ms": elapsed,
        "receipt_summary": str(result.get("summary", "ok")),
    }
    return True, produced_val, receipt


def run_repo_onboarding_tutor(
    repo_root: str | Path = ".",
    focus_path: str | None = None,
    output_dir: str | Path | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose git archaeology, architecture diagram, and story deck into a 2-minute tour."""
    pack_id = "life/repo-onboarding-tutor"
    root = _norm_root(repo_root)
    if not root.exists():
        return _error_envelope(
            pack_id,
            f"Repository root does not exist: {root}",
            ports={"HtmlArtifact": {}, "MarkdownBrief": ""},
            receipts={"repo_root": str(root)},
            composed_stages=[],
        )

    supplied = dict(upstream_ports) if isinstance(upstream_ports, dict) else {}
    composed_stages: list[dict[str, Any]] = []

    # Stage 1: detective/git-archaeologist -> HistoricalContext
    ok_hist, hist_ctx, hist_receipt = _run_or_reuse_upstream(
        stage_id="stage_1_history",
        pack_id="detective/git-archaeologist",
        module_path="fractalpus.smartscripts.creative_packs.detective",
        func_name="run_git_archaeologist",
        produced_port="HistoricalContext",
        consumed_ports=[],
        upstream_ports=supplied,
        call_kwargs={
            "repo_root": str(root),
            "target_path": focus_path,
            "focus_path": focus_path,
            "path": focus_path,
            "symbol": None,
            "max_commits": 25,
            "upstream_ports": supplied,
        },
    )
    composed_stages.append(hist_receipt)
    if not ok_hist:
        return _error_envelope(
            pack_id,
            f"Onboarding stage 1 failed ({hist_receipt['status']}): {hist_receipt['receipt_summary']}",
            ports={"HtmlArtifact": {}, "MarkdownBrief": ""},
            receipts={"repo_root": str(root), "failed_stage": "stage_1_history"},
            composed_stages=composed_stages,
        )

    # Stage 2: creative/diagram-architect -> RepoGraph
    ok_graph, repo_graph, graph_receipt = _run_or_reuse_upstream(
        stage_id="stage_2_architecture",
        pack_id="creative/diagram-architect",
        module_path="fractalpus.smartscripts.creative_packs.creative",
        func_name="run_diagram_architect",
        produced_port="RepoGraph",
        consumed_ports=[],
        upstream_ports=supplied,
        call_kwargs={
            "repo_root": str(root),
            "max_modules": 40,
            "output_path": None,
            "upstream_ports": supplied,
        },
    )
    composed_stages.append(graph_receipt)
    if not ok_graph:
        return _error_envelope(
            pack_id,
            f"Onboarding stage 2 failed ({graph_receipt['status']}): {graph_receipt['receipt_summary']}",
            ports={"HtmlArtifact": {}, "MarkdownBrief": ""},
            receipts={"repo_root": str(root), "failed_stage": "stage_2_architecture"},
            composed_stages=composed_stages,
        )

    # Stage 3: creative/visual-story-deck -> HtmlArtifact
    deck_upstream = {
        **supplied,
        "HistoricalContext": hist_ctx,
        "RepoGraph": repo_graph,
    }
    repo_label = root.name or "Repository"
    deck_title = f"{repo_label} Story Deck"
    ok_deck, story_deck, deck_receipt = _run_or_reuse_upstream(
        stage_id="stage_3_story_deck",
        pack_id="creative/visual-story-deck",
        module_path="fractalpus.smartscripts.creative_packs.creative",
        func_name="run_visual_story_deck",
        produced_port="HtmlArtifact",
        consumed_ports=["HistoricalContext", "RepoGraph"],
        upstream_ports=supplied,
        call_kwargs={
            "repo_root": str(root),
            "git_range": "HEAD~5..HEAD",
            "title": deck_title,
            "output_path": None,
            "upstream_ports": deck_upstream,
        },
    )
    composed_stages.append(deck_receipt)
    if not ok_deck:
        return _error_envelope(
            pack_id,
            f"Onboarding stage 3 failed ({deck_receipt['status']}): {deck_receipt['receipt_summary']}",
            ports={"HtmlArtifact": {}, "MarkdownBrief": ""},
            receipts={"repo_root": str(root), "failed_stage": "stage_3_story_deck"},
            composed_stages=composed_stages,
        )

    # Extract real details from upstream ports
    commits = hist_ctx.get("commits", []) if isinstance(hist_ctx, dict) else []
    hotspots = hist_ctx.get("hotspots", []) if isinstance(hist_ctx, dict) else []
    authors = hist_ctx.get("authors", {}) if isinstance(hist_ctx, dict) else {}
    issue_refs = hist_ctx.get("issue_refs", []) if isinstance(hist_ctx, dict) else []
    total_commits = hist_ctx.get("total_commits", len(commits)) if isinstance(hist_ctx, dict) else 0
    total_ins = hist_ctx.get("total_insertions", 0) if isinstance(hist_ctx, dict) else 0
    total_del = hist_ctx.get("total_deletions", 0) if isinstance(hist_ctx, dict) else 0

    modules = repo_graph.get("modules", []) if isinstance(repo_graph, dict) else []
    edges = repo_graph.get("edges", []) if isinstance(repo_graph, dict) else []
    graph_stats = repo_graph.get("stats", {}) if isinstance(repo_graph, dict) else {}
    mermaid_src = repo_graph.get("mermaid", "") if isinstance(repo_graph, dict) else ""
    module_count = graph_stats.get("module_count", len(modules))
    edge_count = graph_stats.get("edge_count", len(edges))
    total_loc = graph_stats.get("total_loc", sum(int(m.get("loc", 0)) for m in modules if isinstance(m, dict)))

    deck_html = ""
    deck_slide_count = 0
    if isinstance(story_deck, dict):
        deck_html = str(story_deck.get("html") or story_deck.get("content") or "")
        deck_slide_count = int(story_deck.get("slide_count", 0))
    elif isinstance(story_deck, str):
        deck_html = story_deck

    top_modules = sorted(
        [m for m in modules if isinstance(m, dict)],
        key=lambda m: -int(m.get("loc", 0)),
    )[:10]
    first_reads: list[str] = []
    for h in hotspots[:5]:
        if isinstance(h, dict) and h.get("path"):
            first_reads.append(str(h["path"]))
    for m in top_modules[:5]:
        p = str(m.get("path") or "")
        if p and p not in first_reads:
            first_reads.append(p)
    first_reads = first_reads[:8]

    tour_title = f"{repo_label} — 2-Minute Onboarding Tour"
    sections = [
        {"id": "quickstart", "title": "1. Quickstart"},
        {"id": "history", "title": "2. Git History"},
        {"id": "architecture", "title": "3. Architecture"},
        {"id": "story-deck", "title": "4. Story Deck"},
    ]

    hotspot_rows = "".join(
        f"<tr><td><code>{_esc(h.get('path', ''))}</code></td>"
        f"<td>{_esc(h.get('touches', 0))}</td>"
        f"<td>+{_esc(h.get('insertions', 0))} / -{_esc(h.get('deletions', 0))}</td>"
        f"<td>{_esc(h.get('churn', 0))}</td></tr>"
        for h in hotspots[:10]
        if isinstance(h, dict)
    ) or "<tr><td colspan='4'>No hotspot churn recorded.</td></tr>"

    commit_rows = "".join(
        f"<tr><td><code>{_esc(c.get('short_sha', ''))}</code></td>"
        f"<td>{_esc(str(c.get('date', ''))[:10])}</td>"
        f"<td>{_esc(c.get('author', ''))}</td>"
        f"<td>{_esc(c.get('subject', ''))}</td></tr>"
        for c in commits[:10]
        if isinstance(c, dict)
    ) or "<tr><td colspan='4'>No commits found in range.</td></tr>"

    module_rows = "".join(
        f"<tr><td><code>{_esc(m.get('name', ''))}</code></td>"
        f"<td><code>{_esc(m.get('path', ''))}</code></td>"
        f"<td>{_esc(m.get('loc', 0))}</td>"
        f"<td>{_esc(len(m.get('classes', [])))}</td>"
        f"<td>{_esc(len(m.get('functions', [])))}</td></tr>"
        for m in top_modules
    ) or "<tr><td colspan='5'>No Python modules indexed.</td></tr>"

    first_read_items = "".join(
        f"<li><code>{_esc(path)}</code></li>" for path in first_reads
    ) or "<li>Explore repository root files.</li>"

    deck_preview_html = (
        f"<p class='muted'>Embedded story deck preview ({deck_slide_count} slide(s)).</p>"
        f"<iframe title='{_esc(deck_title)}' sandbox='allow-scripts' "
        f"style='width:100%;height:520px;border:1px solid var(--border);border-radius:10px;background:#0d1117;' "
        f"srcdoc=\"{_esc(deck_html)}\"></iframe>"
        if deck_html
        else "<p>No story deck HTML content available.</p>"
    )

    tab_buttons = "".join(
        f"<button type='button' class='tab-btn{' active' if idx == 0 else ''}' "
        f"data-tab='{_esc(sec['id'])}'>{_esc(sec['title'])}</button>"
        for idx, sec in enumerate(sections)
    )

    mermaid_block = (
        f"<h3>Mermaid Architecture Diagram</h3><pre>{_esc(mermaid_src)}</pre>"
        if mermaid_src
        else ""
    )

    body = (
        "<div class='container'>"
        "<header class='card'>"
        f"<span class='pill'>life/repo-onboarding-tutor</span>"
        f"<h1 style='margin:8px 0 4px;'>{_esc(tour_title)}</h1>"
        f"<p class='muted' style='margin:0;'>Focus: <code>{_esc(focus_path or '(entire repo)')}</code>"
        f" · {total_commits} commits · {module_count} modules · {edge_count} edges · {total_loc} LOC</p>"
        f"<nav class='tabs' role='tablist'>{tab_buttons}</nav>"
        "</header>"
        "<section class='tab-panel active card' id='panel-quickstart'>"
        "<h2>2-Minute Quickstart</h2>"
        "<div class='kpi-grid'>"
        f"<div class='kpi'><span class='kpi-label'>Commits</span><span class='kpi-val'>{total_commits}</span></div>"
        f"<div class='kpi'><span class='kpi-label'>Authors</span><span class='kpi-val'>{len(authors)}</span></div>"
        f"<div class='kpi'><span class='kpi-label'>Modules</span><span class='kpi-val'>{module_count}</span></div>"
        f"<div class='kpi'><span class='kpi-label'>Import Edges</span><span class='kpi-val'>{edge_count}</span></div>"
        "</div>"
        "<h3>Recommended First Reads</h3>"
        f"<ol>{first_read_items}</ol>"
        f"<p class='muted'>Recent churn: +{total_ins} / -{total_del} · "
        f"Issue/PR refs: {_esc(', '.join(issue_refs[:12]) if issue_refs else 'none')}</p>"
        "</section>"
        "<section class='tab-panel card' id='panel-history'>"
        "<h2>Git History &amp; Hotspots</h2>"
        "<h3>Top Churn Hotspots</h3>"
        "<table><thead><tr><th>Path</th><th>Touches</th><th>Diff</th><th>Churn</th></tr></thead>"
        f"<tbody>{hotspot_rows}</tbody></table>"
        "<h3>Recent Commits</h3>"
        "<table><thead><tr><th>SHA</th><th>Date</th><th>Author</th><th>Subject</th></tr></thead>"
        f"<tbody>{commit_rows}</tbody></table>"
        "</section>"
        "<section class='tab-panel card' id='panel-architecture'>"
        "<h2>Architecture Overview</h2>"
        "<table><thead><tr><th>Module</th><th>Path</th><th>LOC</th><th>Classes</th><th>Functions</th></tr></thead>"
        f"<tbody>{module_rows}</tbody></table>"
        f"{mermaid_block}"
        "</section>"
        "<section class='tab-panel card' id='panel-story-deck'>"
        "<h2>Visual Story Deck</h2>"
        f"{deck_preview_html}"
        "</section>"
        "</div>"
    )
    extra_css = (
        ".muted{color:var(--muted);}"
        ".tabs{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px;}"
        ".tab-btn{background:var(--surface-alt);color:var(--text);border:1px solid var(--border);"
        "border-radius:8px;padding:8px 14px;cursor:pointer;font-size:13px;}"
        ".tab-btn.active{background:var(--accent);color:#0d1117;border-color:var(--accent);font-weight:600;}"
        ".tab-panel{display:none;}.tab-panel.active{display:block;}"
        ".kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin:14px 0;}"
        ".kpi{background:var(--surface-alt);border:1px solid var(--border);border-radius:10px;padding:12px;}"
        ".kpi-label{display:block;font-size:12px;color:var(--muted);}"
        ".kpi-val{display:block;font-size:24px;font-weight:700;margin-top:4px;}"
    )
    extra_js = (
        "const buttons=Array.from(document.querySelectorAll('.tab-btn'));"
        "const panels=Array.from(document.querySelectorAll('.tab-panel'));"
        "function activate(id){"
        "buttons.forEach(b=>b.classList.toggle('active',b.dataset.tab===id));"
        "panels.forEach(p=>p.classList.toggle('active',p.id==='panel-'+id));}"
        "buttons.forEach(b=>b.addEventListener('click',()=>activate(b.dataset.tab)));"
    )
    tour_html = _page_shell(tour_title, body, extra_css, extra_js)

    md_lines = [
        f"# {tour_title}",
        "",
        f"- **Repository:** `{root}`",
        f"- **Focus path:** `{focus_path or '(entire repo)'}`",
        f"- **Commits analyzed:** {total_commits} (+{total_ins} / -{total_del}) across {len(authors)} author(s)",
        f"- **Architecture:** {module_count} module(s), {edge_count} import edge(s), {total_loc} LOC",
        f"- **Story deck:** {deck_slide_count} slide(s)",
        f"- **Issue/PR references:** {', '.join(issue_refs[:12]) if issue_refs else 'none'}",
        "",
        "## Recommended First Reads",
        "",
    ]
    for idx, path in enumerate(first_reads, start=1):
        md_lines.append(f"{idx}. `{path}`")
    if not first_reads:
        md_lines.append("1. Start with the repository root README and entrypoints.")

    if hotspots:
        md_lines.extend(["", "## Top Churn Hotspots", ""])
        for h in hotspots[:8]:
            if isinstance(h, dict):
                md_lines.append(
                    f"- `{h.get('path', '')}` — {h.get('touches', 0)} touches, churn {h.get('churn', 0)}"
                )

    if top_modules:
        md_lines.extend(["", "## Largest Modules", ""])
        for m in top_modules[:8]:
            md_lines.append(
                f"- `{m.get('name', '')}` (`{m.get('path', '')}`) — {m.get('loc', 0)} LOC"
            )

    if commits:
        md_lines.extend(["", "## Recent History", ""])
        for c in commits[:8]:
            if isinstance(c, dict):
                md_lines.append(
                    f"- `{c.get('short_sha', '')}` ({str(c.get('date', ''))[:10]}) "
                    f"{c.get('author', '')}: {c.get('subject', '')}"
                )

    md_brief = "\n".join(md_lines) + "\n"

    output_files: list[str] = []
    html_file_path: str | None = None
    md_file_path: str | None = None
    if output_dir is not None and str(output_dir).strip():
        out_dir = _resolve_input_path(root, output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        html_p = out_dir / "repo-onboarding-tour.html"
        md_p = out_dir / "repo-onboarding-quickstart.md"
        _write_utf8(html_p, tour_html)
        _write_utf8(md_p, md_brief)
        html_file_path = str(html_p)
        md_file_path = str(md_p)
        output_files = [html_file_path, md_file_path]

    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "scope": "local_repo_onboarding_artifacts",
        "unverified_remaining": ["visual_browser_rendering", "interactive_slide_clicks"],
        "ports": {
            "HtmlArtifact": {
                "title": tour_title,
                "format": "html",
                "html": tour_html,
                "sections": sections,
                "file_path": html_file_path,
            },
            "MarkdownBrief": md_brief,
        },
        "summary": (
            f"Built 2-minute onboarding tour for {repo_label}: "
            f"{total_commits} commits, {module_count} modules, {deck_slide_count} slides."
        ),
        "receipts": {
            "scope": "local_repo_onboarding_artifacts",
            "unverified_remaining": ["visual_browser_rendering", "interactive_slide_clicks"],
            "repo_root": str(root),
            "focus_path": focus_path,
            "total_commits": total_commits,
            "module_count": module_count,
            "edge_count": edge_count,
            "slide_count": deck_slide_count,
            "output_files": output_files,
            "markdown_path": md_file_path,
            "html_path": html_file_path,
        },
        "composed_stages": composed_stages,
    }


# ---------------------------------------------------------------------------
# 2. life/voice-braindump-to-action
# ---------------------------------------------------------------------------

_FILLER_PHRASES = (
    "you know what i mean",
    "sort of",
    "kind of",
    "you know",
    "i mean",
    "so yeah",
    "uh yeah",
    "um yeah",
    "right so",
)

_FILLER_WORD_RE = re.compile(
    r"\b(?:um+|uh+|er+|ah+|hmm+|basically|actually|literally|like)\b",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(
    r"(?:\r?\n+|;\s*|[.!?]+\s+|,\s+(?=(?:and then|oh and|also|plus|next|after that|"
    r"need to|we should|i need to|don't forget|remember to|make sure)\b)|"
    r"\b(?:and then|oh and|after that)\b)",
    re.IGNORECASE,
)

_ACTION_PREFIX_RE = re.compile(
    r"^(?:[-*•]\s+|\d+[.)]\s+|(?:so|and|also|plus|next|oh|well|hey|okay|ok|"
    r"we need to|i need to|need to|we should|i should|should|we must|i must|"
    r"don't forget to|don't forget|remember to|make sure to|make sure we|"
    r"let's|please|todo:?|action:?)\s+)+",
    re.IGNORECASE,
)

_CHATTER_ONLY_RE = re.compile(
    r"^(?:yeah|yep|yup|okay|ok|cool|great|thanks|thank you|bye|hello|hi|"
    r"anyway|anyways|alright|so|and|that's it|thats it|all good|sounds good|"
    r"never mind|nevermind|hmm|nothing else)\W*$",
    re.IGNORECASE,
)

_P0_TERMS = (
    "urgent",
    "asap",
    "blocker",
    "blocking",
    "critical",
    "immediately",
    "right now",
    "p0",
    "sev0",
    "sev1",
    "outage",
    "broken",
    "emergency",
    "due today",
)

_P1_TERMS = (
    "today",
    "tonight",
    "tomorrow",
    "soon",
    "important",
    "this week",
    "high priority",
    "must",
    "p1",
    "before release",
    "before meeting",
    "follow up",
)

_P2_TERMS = (
    "later",
    "eventually",
    "someday",
    "nice to have",
    "backlog",
    "maybe",
    "low priority",
    "next sprint",
    "next month",
    "p2",
)

_DOMAIN_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bugfix", ("fix", "bug", "broken", "crash", "error", "outage", "patch", "hotfix", "regression")),
    ("testing", ("test", "pytest", "ruff", "lint", "qa", "verify", "check", "ci", "coverage")),
    ("docs", ("doc", "docs", "readme", "wiki", "guide", "notes", "writeup", "document", "changelog")),
    ("ops", ("deploy", "release", "server", "docker", "backup", "infra", "monitor", "alert", "migrate")),
    ("comms", ("email", "slack", "call", "ping", "message", "reply", "send", "follow up", "update team", "meeting")),
    ("design", ("design", "ui", "ux", "layout", "mockup", "wireframe", "icon", "style", "theme", "css")),
    ("research", ("research", "investigate", "compare", "evaluate", "spike", "explore", "benchmark", "audit")),
    ("planning", ("plan", "roadmap", "scope", "ticket", "issue", "prioritize", "schedule", "sprint", "agenda")),
    ("admin", ("invoice", "budget", "expense", "legal", "contract", "renew", "billing", "hr", "approve")),
    ("engineering", ("build", "implement", "refactor", "ship", "api", "endpoint", "database", "schema", "feature")),
)

_PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2}

_DEADLINE_RE = re.compile(
    r"\b(?:by\s+(?:today|tonight|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday|eod|end of day|end of week|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2})|"
    r"due\s+(?:today|tonight|tomorrow|\d{4}-\d{2}-\d{2})|this week|next week|next sprint|next month)\b",
    re.IGNORECASE,
)

_OWNER_MENTION_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_-]{1,24})")


def _strip_fillers(text: str) -> tuple[str, int]:
    removed = 0
    cleaned = text
    for phrase in _FILLER_PHRASES:
        pat = re.compile(rf"\b{re.escape(phrase)}\b", re.IGNORECASE)
        cleaned, count = pat.subn(" ", cleaned)
        removed += count
    cleaned, word_count = _FILLER_WORD_RE.subn(" ", cleaned)
    removed += word_count
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned, removed


def _classify_priority(text: str) -> str:
    low = text.lower()
    if any(term in low for term in _P0_TERMS):
        return "P0"
    if any(term in low for term in _P1_TERMS):
        return "P1"
    if any(term in low for term in _P2_TERMS):
        return "P2"
    return "P2"


def _classify_domain(text: str) -> str:
    low = text.lower()
    for domain, terms in _DOMAIN_KEYWORDS:
        if any(re.search(rf"\b{re.escape(t)}\b", low) for t in terms):
            return domain
    return "engineering"


def run_voice_braindump_to_action(
    repo_root: str | Path = ".",
    transcript: str = "",
    transcript_path: str | Path | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Turn rambling voice notes into prioritized, deduplicated parallel workstreams."""
    pack_id = "life/voice-braindump-to-action"
    root = _norm_root(repo_root)
    raw_text, source = _extract_text_input(root, transcript, transcript_path, upstream_ports)
    if not raw_text.strip():
        return _error_envelope(
            pack_id,
            f"No non-empty transcript input provided (source={source}).",
            ports={"DecisionList": {}, "MarkdownBrief": ""},
            receipts={"source": source, "input_chars": 0},
        )

    cleaned_text, filler_removed = _strip_fillers(raw_text)
    raw_clauses = [c.strip(" \t\r\n-,") for c in _CLAUSE_SPLIT_RE.split(cleaned_text)]
    clauses = [c for c in raw_clauses if c]

    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    deduped_count = 0

    for clause in clauses:
        if _CHATTER_ONLY_RE.match(clause):
            continue
        candidate = _ACTION_PREFIX_RE.sub("", clause).strip(" \t-:;,.")
        candidate = re.sub(r"\s+", " ", candidate)
        if len(candidate) < 4 or _CHATTER_ONLY_RE.match(candidate):
            continue
        words = candidate.split()
        if len(words) < 2 and len(candidate) < 8:
            continue

        norm_key = re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip()
        if not norm_key:
            continue
        if norm_key in seen_keys:
            deduped_count += 1
            continue
        seen_keys.add(norm_key)

        priority = _classify_priority(clause)
        domain = _classify_domain(candidate)
        dl_match = _DEADLINE_RE.search(clause)
        owner_match = _OWNER_MENTION_RE.search(clause)
        title = candidate[0].upper() + candidate[1:] if len(candidate) > 1 else candidate.upper()

        items.append(
            {
                "id": f"task-{len(items) + 1:02d}",
                "title": title,
                "priority": priority,
                "domain": domain,
                "deadline_hint": dl_match.group(0) if dl_match else None,
                "owner_hint": owner_match.group(1) if owner_match else None,
            }
        )

    items.sort(key=lambda item: (_PRIORITY_RANK[item["priority"]], item["domain"], item["id"]))
    priority_counts = {"P0": 0, "P1": 0, "P2": 0}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        priority_counts[item["priority"]] += 1
        grouped[item["domain"]].append(item)

    workstreams: list[dict[str, Any]] = []
    for domain, ws_items in sorted(
        grouped.items(),
        key=lambda kv: (min(_PRIORITY_RANK[i["priority"]] for i in kv[1]), -len(kv[1]), kv[0]),
    ):
        workstreams.append(
            {
                "workstream": domain,
                "highest_priority": ws_items[0]["priority"],
                "task_count": len(ws_items),
                "tasks": ws_items,
            }
        )

    md_lines = [
        "# Voice Braindump Action Plan",
        "",
        f"- **Source:** `{source}`",
        f"- **Tasks extracted:** {len(items)} (deduped {deduped_count}, fillers removed {filler_removed})",
        f"- **Priority breakdown:** P0={priority_counts['P0']}, P1={priority_counts['P1']}, P2={priority_counts['P2']}",
        f"- **Parallel workstreams:** {len(workstreams)}",
        "",
    ]
    for ws in workstreams:
        md_lines.append(
            f"## Workstream: {ws['workstream']} ({ws['task_count']} task(s), top {ws['highest_priority']})"
        )
        md_lines.append("")
        for task in ws["tasks"]:
            extras: list[str] = []
            if task["owner_hint"]:
                extras.append(f"@{task['owner_hint']}")
            if task["deadline_hint"]:
                extras.append(f"due: {task['deadline_hint']}")
            suffix = f" ({', '.join(extras)})" if extras else ""
            md_lines.append(f"- [ ] **[{task['priority']}]** {task['title']}{suffix}")
        md_lines.append("")

    if not items:
        md_lines.append("_No actionable tasks detected in the provided transcript._\n")

    md_brief = "\n".join(md_lines).strip() + "\n"
    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "scope": "text_extraction_only",
        "unverified_remaining": ["audio_transcription", "task_tracker_sync"],
        "ports": {
            "DecisionList": {
                "items": items,
                "workstreams": workstreams,
                "priority_counts": priority_counts,
                "total_tasks": len(items),
            },
            "MarkdownBrief": md_brief,
        },
        "summary": (
            f"Extracted {len(items)} action item(s) into {len(workstreams)} parallel "
            f"workstream(s) (P0={priority_counts['P0']}, P1={priority_counts['P1']}, P2={priority_counts['P2']})."
        ),
        "receipts": {
            "scope": "text_extraction_only",
            "unverified_remaining": ["audio_transcription", "task_tracker_sync"],
            "source": source,
            "input_chars": len(raw_text),
            "filler_tokens_removed": filler_removed,
            "clauses_parsed": len(clauses),
            "tasks_extracted": len(items),
            "deduped_count": deduped_count,
            "workstream_count": len(workstreams),
            "priority_counts": priority_counts,
        },
    }


# ---------------------------------------------------------------------------
# 3. life/meeting-or-video-to-playbook
# ---------------------------------------------------------------------------

_TIMESTAMP_RE = re.compile(r"\[?(\d{1,2}:\d{2}(?::\d{2})?)\]?")
_SPEAKER_RE = re.compile(r"^(?:\*\*)?([A-Z][A-Za-z0-9_ .-]{1,28})(?:\*\*)?:\s+(.*)$")
_FENCED_BLOCK_RE = re.compile(r"```(?:[A-Za-z0-9_+-]*)\r?\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\r\n]{2,120})`")
_CLI_PREFIXES = (
    "git",
    "pytest",
    "ruff",
    "python",
    "python3",
    "npm",
    "pnpm",
    "yarn",
    "cargo",
    "docker",
    "gh",
    "make",
    "uv",
    "pip",
    "fractalpus",
    "kubectl",
    "terraform",
    "node",
)
_CLI_CMD_RE = re.compile(
    rf"\b({'|'.join(_CLI_PREFIXES)})\s+[^\n`|;]+",
    re.IGNORECASE,
)
_OWNER_WILL_RE = re.compile(
    r"\b([A-Z][a-zA-Z]{1,24})\s+(?:will|to|should|needs to|must)\s+(.+)"
)
_OWNER_EXPLICIT_RE = re.compile(r"\bowner:\s*([A-Za-z0-9_-]+)", re.IGNORECASE)
_ACTION_FOR_RE = re.compile(r"\baction(?:\s+item)?\s+for\s+([A-Z][a-zA-Z0-9_-]{1,24}):?\s*(.*)", re.IGNORECASE)
_NUMBERED_STEP_RE = re.compile(r"^\d+[.)]\s+(.*)$")
_BULLET_RE = re.compile(r"^[-*•]\s+(.*)$")
_IMPERATIVE_STARTS = (
    "run",
    "create",
    "update",
    "open",
    "merge",
    "deploy",
    "check",
    "verify",
    "test",
    "install",
    "configure",
    "set",
    "add",
    "remove",
    "delete",
    "review",
    "send",
    "write",
    "build",
    "push",
    "pull",
    "clone",
    "enable",
    "disable",
    "restart",
    "backup",
    "restore",
)


def _is_cli_like(snippet: str) -> bool:
    first = snippet.strip().split(" ", 1)[0].lower()
    return first in _CLI_PREFIXES


def run_meeting_or_video_to_playbook(
    repo_root: str | Path = ".",
    transcript: str = "",
    transcript_path: str | Path | None = None,
    playbook_name: str = "extracted-playbook",
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert meeting/video notes into a checklist, commands list, and draft smartscript.v2 JSON."""
    pack_id = "life/meeting-or-video-to-playbook"
    root = _norm_root(repo_root)
    raw_text, source = _extract_text_input(root, transcript, transcript_path, upstream_ports)
    if not raw_text.strip():
        return _error_envelope(
            pack_id,
            f"No non-empty meeting/video transcript provided (source={source}).",
            ports={"MarkdownBrief": ""},
            receipts={"source": source, "playbook_slug": _slugify(playbook_name, "extracted-playbook")},
        )

    slug = _slugify(playbook_name, "extracted-playbook")
    commands: list[str] = []
    tools: set[str] = set()
    seen_cmds: set[str] = set()

    def _record_command(cmd_text: str) -> None:
        cleaned = cmd_text.strip().rstrip(".,;")
        if not cleaned or len(cleaned) < 4:
            return
        if cleaned not in seen_cmds:
            seen_cmds.add(cleaned)
            commands.append(cleaned)
        head = cleaned.split(" ", 1)[0].lower()
        if head in _CLI_PREFIXES:
            tools.add(head)

    # Extract fenced code blocks first (as text only, never executed)
    for block in _FENCED_BLOCK_RE.findall(raw_text):
        for line in block.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and _is_cli_like(stripped):
                _record_command(stripped)

    # Strip fenced blocks for line-by-line dialogue parsing
    text_no_fences = _FENCED_BLOCK_RE.sub("", raw_text)

    action_items: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    decisions: list[str] = []
    open_questions: list[str] = []
    seen_steps: set[str] = set()
    seen_actions: set[str] = set()

    for raw_line in text_no_fences.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Capture inline code and CLI mentions
        for inline in _INLINE_CODE_RE.findall(line):
            if _is_cli_like(inline):
                _record_command(inline)
        for match in _CLI_CMD_RE.finditer(line):
            _record_command(match.group(0))

        if line.startswith("#"):
            continue

        timestamp: str | None = None
        ts_match = _TIMESTAMP_RE.match(line)
        if ts_match:
            timestamp = ts_match.group(1)
            line = line[ts_match.end():].strip(" -:|")
            if not line:
                continue
        else:
            inline_ts = _TIMESTAMP_RE.search(line)
            if inline_ts:
                timestamp = inline_ts.group(1)

        speaker: str | None = None
        sp_match = _SPEAKER_RE.match(line)
        if sp_match:
            candidate_speaker = sp_match.group(1).strip()
            if candidate_speaker.lower() not in {"decision", "note", "action", "todo", "question", "risk", "step", "owner"}:
                speaker = candidate_speaker
                line = sp_match.group(2).strip()

        num_match = _NUMBERED_STEP_RE.match(line)
        bul_match = _BULLET_RE.match(line)
        content = (num_match.group(1) if num_match else bul_match.group(1) if bul_match else line).strip()
        if not content:
            continue
        low = content.lower()

        # Decisions
        if any(k in low for k in ("decided:", "decision:", "we decided", "agreed to", "approved:")):
            cleaned_dec = re.sub(r"^(?:decision|decided|approved):\s*", "", content, flags=re.IGNORECASE).strip()
            if cleaned_dec and cleaned_dec not in decisions:
                decisions.append(cleaned_dec)

        # Open questions / risks
        if (
            content.endswith("?")
            or any(k in low for k in ("open question", "risk:", "blocker:", "tbd", "unclear"))
        ) and content not in open_questions:
            open_questions.append(content)

        # Action items & inferred owners
        owner: str | None = None
        task_text = ""
        exp_owner = _OWNER_EXPLICIT_RE.search(content)
        act_for = _ACTION_FOR_RE.search(content)
        at_owner = _OWNER_MENTION_RE.search(content)
        will_match = _OWNER_WILL_RE.search(content)

        if act_for:
            owner = act_for.group(1)
            task_text = act_for.group(2).strip() or content
        elif exp_owner:
            owner = exp_owner.group(1)
            task_text = content
        elif will_match:
            owner = will_match.group(1)
            task_text = will_match.group(2).strip()
        elif any(k in low for k in ("todo", "action item", "follow up", "don't forget", "need to", "must ")):
            owner = at_owner.group(1) if at_owner else speaker
            task_text = re.sub(r"^(?:todo|action item|action):\s*", "", content, flags=re.IGNORECASE).strip()

        dl_match = _DEADLINE_RE.search(content)
        if task_text:
            act_key = task_text.lower()
            if act_key not in seen_actions:
                seen_actions.add(act_key)
                action_items.append(
                    {
                        "owner": owner or "unassigned",
                        "task": task_text,
                        "deadline": dl_match.group(0) if dl_match else None,
                        "timestamp": timestamp,
                    }
                )

        # Runnable checklist steps
        first_word = content.split(" ", 1)[0].lower().rstrip(":,.")
        is_step = bool(num_match) or (first_word in _IMPERATIVE_STARTS) or bool(task_text)
        if is_step:
            step_text = task_text if (task_text and not num_match) else content
            step_key = step_text.lower()
            if step_key not in seen_steps:
                seen_steps.add(step_key)
                step_cmds = [c for c in commands if c.lower() in step_text.lower()]
                steps.append(
                    {
                        "order": len(steps) + 1,
                        "title": step_text,
                        "timestamp": timestamp,
                        "commands": step_cmds,
                    }
                )

    stages = [
        {
            "id": f"step_{s['order']:02d}",
            "name": s["title"][:80],
            "kind": "manual_or_command",
            "command_hints": s["commands"],
            "timestamp": s["timestamp"],
        }
        for s in steps
    ]

    draft_manifest_raw: dict[str, Any] = {
        "schema_version": "smartscript.v2",
        "id": f"life/{slug}",
        "category": "life",
        "cost_tier": "s0_deterministic",
        "name": playbook_name,
        "description": f"Draft playbook extracted from {source} ({len(steps)} step(s), {len(action_items)} action item(s)).",
        "tags": ["life", "playbook", "extracted", *sorted(tools)],
        "consumes": [],
        "produces": ["MarkdownBrief"],
        "input_schema": {
            "type": "object",
            "properties": {
                "repo_root": {"type": "string", "default": "."},
                "dry_run": {"type": "boolean", "default": True},
            },
        },
        "stages": stages,
        "action_items": action_items,
        "tools_mentioned": sorted(tools),
    }
    # Validate strict JSON round-trip
    draft_manifest: dict[str, Any] = json.loads(json.dumps(draft_manifest_raw))

    md_lines = [
        f"# Playbook: {playbook_name}",
        "",
        f"- **Slug:** `life/{slug}`",
        f"- **Source:** `{source}`",
        (
            f"- **Summary:** {len(decisions)} decision(s), {len(action_items)} action item(s), "
            f"{len(steps)} step(s), {len(commands)} command(s), {len(open_questions)} open question(s)."
        ),
        "",
        "## Key Decisions",
        "",
    ]
    if decisions:
        md_lines.extend(f"- {d}" for d in decisions)
    else:
        md_lines.append("- _No explicit decisions recorded._")

    md_lines.extend(["", "## Action Items", ""])
    if action_items:
        md_lines.extend(["| Owner | Task | Deadline | Timestamp |", "| --- | --- | --- | --- |"])
        for item in action_items:
            md_lines.append(
                f"| {item['owner']} | {item['task']} | {item['deadline'] or '-'} | {item['timestamp'] or '-'} |"
            )
    else:
        md_lines.append("_No explicit action items detected._")

    md_lines.extend(["", "## Step-by-Step Runnable Checklist", ""])
    if steps:
        for s in steps:
            ts = f" `[{s['timestamp']}]`" if s["timestamp"] else ""
            md_lines.append(f"- [ ] **{s['order']}.** {s['title']}{ts}")
    else:
        md_lines.append("- [ ] Review transcript and add runnable steps.")

    md_lines.extend(["", "## Commands & Tools (Text Only — Not Executed)", ""])
    if tools:
        md_lines.append(f"- **Tools mentioned:** {', '.join(f'`{t}`' for t in sorted(tools))}")
    if commands:
        for cmd in commands:
            md_lines.append(f"- `{cmd}`")
    else:
        md_lines.append("- _No CLI commands detected._")

    md_lines.extend(["", "## Open Questions & Risks", ""])
    if open_questions:
        md_lines.extend(f"- {q}" for q in open_questions)
    else:
        md_lines.append("- _No open questions detected._")

    md_lines.extend(
        [
            "",
            "## Draft `smartscript.v2` Manifest",
            "",
            "```json",
            json.dumps(draft_manifest, indent=2),
            "```",
            "",
        ]
    )

    md_brief = "\n".join(md_lines)
    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "scope": "text_playbook_compilation",
        "unverified_remaining": ["video_audio_transcription", "command_execution"],
        "ports": {
            "MarkdownBrief": md_brief,
        },
        "summary": (
            f"Generated playbook '{playbook_name}' with {len(action_items)} action item(s), "
            f"{len(steps)} step(s), and {len(commands)} command hint(s)."
        ),
        "receipts": {
            "scope": "text_playbook_compilation",
            "unverified_remaining": ["video_audio_transcription", "command_execution"],
            "playbook_slug": slug,
            "source": source,
            "action_item_count": len(action_items),
            "step_count": len(steps),
            "command_count": len(commands),
            "tool_count": len(tools),
            "decision_count": len(decisions),
            "open_question_count": len(open_questions),
            "draft_manifest": draft_manifest,
            "commands": commands,
            "tools": sorted(tools),
        },
    }


# ---------------------------------------------------------------------------
# 4. life/cross-app-pipeline (Flagship Composite #5)
# ---------------------------------------------------------------------------


def _coerce_number(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    text = str(val).strip()
    if not text:
        return None
    cleaned = text.replace(",", "").replace("$", "").replace("%", "").strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _detect_format(raw_text: str, explicit: str | None, source_name: str) -> str:
    if explicit and explicit.strip().lower() in {"csv", "json", "markdown", "md"}:
        fmt = explicit.strip().lower()
        return "markdown" if fmt == "md" else fmt
    suffix = Path(source_name).suffix.lower() if source_name else ""
    if suffix == ".json":
        return "json"
    if suffix == ".csv":
        return "csv"
    if suffix in {".md", ".markdown"}:
        return "markdown"
    stripped = raw_text.lstrip()
    if stripped.startswith(("{", "[")):
        return "json"
    if "|" in raw_text and re.search(r"^\s*\|?\s*:?-{2,}:?\s*\|", raw_text, re.MULTILINE):
        return "markdown"
    return "csv"


def _parse_markdown_table(text: str) -> list[dict[str, Any]]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("|")]
    if len(lines) >= 2:
        headers = [c.strip() for c in lines[0].strip("|").split("|")]
        start_idx = 2 if re.match(r"^[:\s|-]+$", lines[1].strip("|")) else 1
        rows: list[dict[str, Any]] = []
        for ln in lines[start_idx:]:
            cells = [c.strip() for c in ln.strip("|").split("|")]
            if not any(cells):
                continue
            row = {
                headers[i] if i < len(headers) else f"col_{i + 1}": (cells[i] if i < len(cells) else "")
                for i in range(max(len(headers), len(cells)))
            }
            rows.append(row)
        if rows:
            return rows

    # Fallback: parse markdown bullet items
    bullets = [
        {"item": ln.lstrip("-*• ").strip(), "kind": "bullet"}
        for ln in text.splitlines()
        if re.match(r"^\s*[-*•]\s+.+", ln)
    ]
    return bullets


def _normalize_records(records: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]]]:
    headers: list[str] = []
    seen: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        for key in rec:
            k = str(key)
            if k not in seen:
                seen.add(k)
                headers.append(k)
    norm_rows: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        norm_rows.append({h: rec.get(h) for h in headers})
    return headers, norm_rows


def _stage_normalize_and_profile(
    root: Path,
    input_path: str | Path | None,
    raw_data: Any,
    input_format: str | None,
    upstream_ports: dict[str, Any] | None,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
    t0 = time.perf_counter()
    source_name = ""
    raw_text = ""
    pre_records: list[dict[str, Any]] | None = None
    detected_format = "json"

    if raw_data is not None:
        if isinstance(raw_data, list):
            pre_records = [r if isinstance(r, dict) else {"value": r} for r in raw_data]
            source_name = "raw_data:list"
            detected_format = "json"
        elif isinstance(raw_data, dict):
            list_values = [v for v in raw_data.values() if isinstance(v, list) and v and isinstance(v[0], dict)]
            pre_records = list_values[0] if list_values else [raw_data]
            source_name = "raw_data:dict"
            detected_format = "json"
        else:
            raw_text = str(raw_data)
            source_name = "raw_data:str"
    elif input_path is not None and str(input_path).strip():
        resolved = _resolve_input_path(root, input_path)
        if not resolved.is_file():
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            return (
                False,
                None,
                {
                    "stage_id": "stage_1_normalize_and_profile",
                    "pack_id": "life/cross-app-pipeline",
                    "consumed_ports": [],
                    "produced_port": "NormalizedDataset",
                    "status": "missing_file",
                    "elapsed_ms": elapsed,
                    "metrics": {"input_path": str(resolved)},
                },
            )
        raw_text = resolved.read_text(encoding="utf-8", errors="replace")
        source_name = str(resolved)
    elif isinstance(upstream_ports, dict):
        dl = upstream_ports.get("DecisionList")
        if isinstance(dl, dict) and isinstance(dl.get("items"), list) and dl["items"]:
            pre_records = [r if isinstance(r, dict) else {"value": r} for r in dl["items"]]
            source_name = "upstream:DecisionList.items"
            detected_format = "json"
        else:
            brief = upstream_ports.get("MarkdownBrief")
            if isinstance(brief, dict):
                brief = brief.get("markdown") or brief.get("content") or ""
            if isinstance(brief, str) and brief.strip():
                raw_text = brief
                source_name = "upstream:MarkdownBrief"
                detected_format = "markdown"

    if pre_records is None:
        if not raw_text.strip():
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            return (
                False,
                None,
                {
                    "stage_id": "stage_1_normalize_and_profile",
                    "pack_id": "life/cross-app-pipeline",
                    "consumed_ports": [],
                    "produced_port": "NormalizedDataset",
                    "status": "empty_input",
                    "elapsed_ms": elapsed,
                    "metrics": {"reason": "No input data provided."},
                },
            )
        detected_format = _detect_format(raw_text, input_format, source_name)
        try:
            if detected_format == "json":
                parsed = json.loads(raw_text)
                if isinstance(parsed, list):
                    pre_records = [r if isinstance(r, dict) else {"value": r} for r in parsed]
                elif isinstance(parsed, dict):
                    list_values = [
                        v for v in parsed.values() if isinstance(v, list) and v and isinstance(v[0], dict)
                    ]
                    pre_records = list_values[0] if list_values else [parsed]
                else:
                    pre_records = [{"value": parsed}]
            elif detected_format == "csv":
                reader = csv.DictReader(io.StringIO(raw_text))
                pre_records = [dict(row) for row in reader]
            else:
                pre_records = _parse_markdown_table(raw_text)
        except Exception as exc:  # noqa: BLE001
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            return (
                False,
                None,
                {
                    "stage_id": "stage_1_normalize_and_profile",
                    "pack_id": "life/cross-app-pipeline",
                    "consumed_ports": [],
                    "produced_port": "NormalizedDataset",
                    "status": "parse_error",
                    "elapsed_ms": elapsed,
                    "metrics": {"error": f"{type(exc).__name__}: {exc}", "format": detected_format},
                },
            )

    headers, rows = _normalize_records(pre_records or [])
    if not headers or not rows:
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        return (
            False,
            None,
            {
                "stage_id": "stage_1_normalize_and_profile",
                "pack_id": "life/cross-app-pipeline",
                "consumed_ports": [],
                "produced_port": "NormalizedDataset",
                "status": "no_records",
                "elapsed_ms": elapsed,
                "metrics": {"format": detected_format, "source": source_name},
            },
        )

    column_stats: dict[str, dict[str, Any]] = {}
    for col in headers:
        non_null_vals = [r[col] for r in rows if r[col] is not None and str(r[col]).strip() != ""]
        null_count = len(rows) - len(non_null_vals)
        unique_count = len({str(v) for v in non_null_vals})
        num_vals = [_coerce_number(v) for v in non_null_vals]
        valid_nums = [n for n in num_vals if n is not None]

        if not non_null_vals:
            kind = "empty"
        elif len(valid_nums) == len(non_null_vals):
            kind = "numeric"
        elif not valid_nums:
            kind = "categorical"
        else:
            kind = "mixed"

        stat: dict[str, Any] = {
            "kind": kind,
            "non_null_count": len(non_null_vals),
            "null_count": null_count,
            "unique_count": unique_count,
        }
        if kind == "numeric" and valid_nums:
            stat["min"] = round(min(valid_nums), 4)
            stat["max"] = round(max(valid_nums), 4)
            stat["sum"] = round(sum(valid_nums), 4)
            stat["avg"] = round(statistics.fmean(valid_nums), 4)
            stat["median"] = round(statistics.median(valid_nums), 4)
        elif non_null_vals:
            top = Counter(str(v) for v in non_null_vals).most_common(5)
            stat["top_values"] = [{"value": val, "count": cnt} for val, cnt in top]
        column_stats[col] = stat

    dataset = {
        "source": source_name,
        "source_format": detected_format,
        "headers": headers,
        "rows": rows,
        "row_count": len(rows),
        "column_count": len(headers),
        "column_stats": column_stats,
    }
    elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
    return (
        True,
        dataset,
        {
            "stage_id": "stage_1_normalize_and_profile",
            "pack_id": "life/cross-app-pipeline",
            "consumed_ports": [],
            "produced_port": "NormalizedDataset",
            "status": "ok",
            "elapsed_ms": elapsed,
            "metrics": {
                "source_format": detected_format,
                "row_count": len(rows),
                "column_count": len(headers),
            },
        },
    )


def _stage_render_visual_summary(
    dataset: dict[str, Any],
    note_title: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    t0 = time.perf_counter()
    headers = dataset["headers"]
    rows = dataset["rows"]
    stats = dataset["column_stats"]

    numeric_cols = [h for h in headers if stats[h]["kind"] == "numeric"]
    categorical_cols = [h for h in headers if stats[h]["kind"] in {"categorical", "mixed"}]
    label_col = categorical_cols[0] if categorical_cols else headers[0]

    bars: list[tuple[str, float]] = []
    if numeric_cols:
        chart_metric = numeric_cols[0]
        for idx, row in enumerate(rows[:15]):
            num = _coerce_number(row.get(chart_metric))
            if num is None:
                continue
            lbl = str(row.get(label_col) or f"row-{idx + 1}")[:18]
            bars.append((lbl, num))
    else:
        chart_metric = f"{label_col} (count)"
        for entry in stats[label_col].get("top_values", [])[:10]:
            bars.append((str(entry["value"])[:18], float(entry["count"])))

    svg_width = 760
    svg_height = 280
    pad_left = 54
    pad_bottom = 52
    pad_top = 24
    chart_w = svg_width - pad_left - 24
    chart_h = svg_height - pad_top - pad_bottom
    max_val = max((v for _, v in bars), default=1.0) or 1.0

    svg_parts = [
        (
            f'<svg viewBox="0 0 {svg_width} {svg_height}" width="100%" role="img" '
            f'aria-label="{_esc(chart_metric)} bar chart">'
        ),
        f'<line x1="{pad_left}" y1="{pad_top}" x2="{pad_left}" y2="{pad_top + chart_h}" stroke="#30363d" stroke-width="1.5"/>',
        f'<line x1="{pad_left}" y1="{pad_top + chart_h}" x2="{pad_left + chart_w}" y2="{pad_top + chart_h}" stroke="#30363d" stroke-width="1.5"/>',
    ]
    if bars:
        slot = chart_w / max(1, len(bars))
        bar_w = max(12.0, slot * 0.65)
        for idx, (lbl, val) in enumerate(bars):
            bh = max(2.0, (max(0.0, val) / max_val) * chart_h)
            x = pad_left + idx * slot + (slot - bar_w) / 2
            y = pad_top + chart_h - bh
            svg_parts.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
                f'rx="3" fill="#58a6ff"><title>{_esc(lbl)}: {_esc(round(val, 4))}</title></rect>'
            )
            svg_parts.append(
                f'<text x="{x + bar_w / 2:.1f}" y="{pad_top + chart_h + 16}" '
                f'text-anchor="middle" fill="#8b949e" font-size="10">{_esc(lbl[:10])}</text>'
            )
            svg_parts.append(
                f'<text x="{x + bar_w / 2:.1f}" y="{max(12.0, y - 4):.1f}" '
                f'text-anchor="middle" fill="#e6edf3" font-size="10">{_esc(round(val, 2))}</text>'
            )
    svg_parts.append("</svg>")
    svg_chart = "".join(svg_parts)

    stat_rows_html = ""
    for col in headers:
        s = stats[col]
        detail = (
            f"min={s['min']}, avg={s['avg']}, max={s['max']}, sum={s['sum']}, median={s['median']}"
            if s["kind"] == "numeric" and "avg" in s
            else ", ".join(f"{tv['value']} ({tv['count']})" for tv in s.get("top_values", [])[:3]) or "-"
        )
        stat_rows_html += (
            f"<tr><td><code>{_esc(col)}</code></td><td>{_esc(s['kind'])}</td>"
            f"<td>{_esc(s['non_null_count'])} / {_esc(s['null_count'])}</td>"
            f"<td>{_esc(s['unique_count'])}</td><td>{_esc(detail)}</td></tr>"
        )

    th_html = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    tr_html = "".join(
        "<tr>" + "".join(f"<td>{_esc('' if r.get(h) is None else r.get(h))}</td>" for h in headers) + "</tr>"
        for r in rows[:200]
    )

    body = (
        "<div class='container'>"
        "<header class='card'>"
        "<span class='pill'>life/cross-app-pipeline</span>"
        f"<h1 style='margin:8px 0 4px;'>{_esc(note_title)}</h1>"
        f"<p class='muted' style='margin:0;'>Format: <code>{_esc(dataset['source_format'])}</code> · "
        f"{dataset['row_count']} rows · {dataset['column_count']} columns · Chart: {_esc(chart_metric)}</p>"
        "</header>"
        "<div class='kpi-grid'>"
        f"<div class='kpi'><span class='kpi-label'>Rows</span><span class='kpi-val'>{dataset['row_count']}</span></div>"
        f"<div class='kpi'><span class='kpi-label'>Columns</span><span class='kpi-val'>{dataset['column_count']}</span></div>"
        f"<div class='kpi'><span class='kpi-label'>Numeric Cols</span><span class='kpi-val'>{len(numeric_cols)}</span></div>"
        f"<div class='kpi'><span class='kpi-label'>Format</span><span class='kpi-val'>{_esc(dataset['source_format'].upper())}</span></div>"
        "</div>"
        "<section class='card'>"
        f"<h2>Visual Summary — {_esc(chart_metric)}</h2>"
        f"{svg_chart}"
        "</section>"
        "<section class='card'>"
        "<h2>Column Statistics</h2>"
        "<table><thead><tr><th>Column</th><th>Kind</th><th>Non-Null / Null</th><th>Unique</th><th>Summary</th></tr></thead>"
        f"<tbody>{stat_rows_html}</tbody></table>"
        "</section>"
        "<section class='card'>"
        "<div style='display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px;'>"
        "<h2 style='margin:0;'>Data Preview</h2>"
        "<input id='tbl-filter' type='search' placeholder='Filter rows...' "
        "style='background:var(--surface-alt);color:var(--text);border:1px solid var(--border);"
        "border-radius:8px;padding:6px 10px;min-width:220px;'/>"
        "</div>"
        f"<table id='data-table'><thead><tr>{th_html}</tr></thead><tbody>{tr_html}</tbody></table>"
        "</section>"
        "</div>"
    )
    extra_css = (
        ".muted{color:var(--muted);}"
        ".kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:16px;}"
        ".kpi{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:12px;}"
        ".kpi-label{display:block;font-size:12px;color:var(--muted);}"
        ".kpi-val{display:block;font-size:24px;font-weight:700;margin-top:4px;}"
    )
    extra_js = (
        "const input=document.getElementById('tbl-filter');"
        "const bodyRows=Array.from(document.querySelectorAll('#data-table tbody tr'));"
        "if(input){input.addEventListener('input',()=>{"
        "const q=input.value.toLowerCase();"
        "bodyRows.forEach(tr=>{tr.style.display=tr.textContent.toLowerCase().includes(q)?'':'none';});});}"
    )
    html_doc = _page_shell(note_title, body, extra_css, extra_js)
    artifact = {
        "title": note_title,
        "format": "html",
        "html": html_doc,
        "chart_metric": chart_metric,
        "row_count": dataset["row_count"],
        "file_path": None,
    }
    elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
    return (
        artifact,
        {
            "stage_id": "stage_2_render_visual_summary",
            "pack_id": "life/cross-app-pipeline",
            "consumed_ports": ["NormalizedDataset"],
            "produced_port": "HtmlArtifact",
            "status": "ok",
            "elapsed_ms": elapsed,
            "metrics": {"chart_metric": chart_metric, "bars_rendered": len(bars)},
        },
    )


def _stage_render_obsidian_note(
    dataset: dict[str, Any],
    note_title: str,
) -> tuple[str, dict[str, Any]]:
    t0 = time.perf_counter()
    headers = dataset["headers"]
    rows = dataset["rows"]
    stats = dataset["column_stats"]
    created = dt.date.today().isoformat()

    top_links: list[str] = ["[[SmartScripts Hub]]", "[[Data Summaries]]"]
    for col in headers:
        s = stats[col]
        if s["kind"] == "categorical":
            for tv in s.get("top_values", [])[:2]:
                val = str(tv["value"]).strip()
                if val and len(val) <= 32 and val not in {"", "None"}:
                    link = f"[[{val}]]"
                    if link not in top_links:
                        top_links.append(link)
            break

    safe_yaml_title = note_title.replace('"', "'")
    lines = [
        "---",
        f'title: "{safe_yaml_title}"',
        f"created: {created}",
        f"source_format: {dataset['source_format']}",
        f"row_count: {dataset['row_count']}",
        f"column_count: {dataset['column_count']}",
        "tags:",
        "  - smartscripts",
        "  - cross-app-pipeline",
        f"  - format-{dataset['source_format']}",
        "---",
        "",
        f"# {note_title}",
        "",
        "> [!summary]",
        (
            f"> Normalized **{dataset['row_count']}** record(s) across **{dataset['column_count']}** column(s) "
            f"from `{dataset['source_format']}` input (`{dataset['source']}`)."
        ),
        "",
        "> [!info] Related Notes",
        f"> {' · '.join(top_links)}",
        "",
        "## Column Statistics",
        "",
        "| Column | Kind | Non-Null | Null | Unique | Highlights |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for col in headers:
        s = stats[col]
        if s["kind"] == "numeric" and "avg" in s:
            hi = f"min={s['min']}, avg={s['avg']}, max={s['max']}, sum={s['sum']}"
        else:
            hi = ", ".join(f"{tv['value']} ({tv['count']})" for tv in s.get("top_values", [])[:3]) or "-"
        lines.append(
            f"| `{col}` | {s['kind']} | {s['non_null_count']} | {s['null_count']} | {s['unique_count']} | {hi} |"
        )

    lines.extend(
        [
            "",
            "## Sample Records",
            "",
            "| " + " | ".join(headers) + " |",
            "| " + " | ".join("---" for _ in headers) + " |",
        ]
    )
    for row in rows[:15]:
        vals = [str("" if row.get(h) is None else row.get(h)).replace("|", "\\|") for h in headers]
        lines.append("| " + " | ".join(vals) + " |")

    lines.extend(
        [
            "",
            "> [!tip] Reuse",
            "> Open the paired HTML visual summary for interactive filtering and inline SVG charts.",
            "",
        ]
    )
    note_md = "\n".join(lines)
    elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
    return (
        note_md,
        {
            "stage_id": "stage_3_render_obsidian_note",
            "pack_id": "life/cross-app-pipeline",
            "consumed_ports": ["NormalizedDataset"],
            "produced_port": "MarkdownBrief",
            "status": "ok",
            "elapsed_ms": elapsed,
            "metrics": {"wikilinks": len(top_links), "sample_rows": min(15, len(rows))},
        },
    )


def run_cross_app_pipeline(
    repo_root: str | Path = ".",
    input_path: str | Path | None = None,
    raw_data: Any = None,
    input_format: str | None = None,
    note_title: str = "Cross-App Summary",
    output_dir: str | Path | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize CSV/JSON/Markdown data into an interactive HTML chart and Obsidian note."""
    pack_id = "life/cross-app-pipeline"
    root = _norm_root(repo_root)
    composed_stages: list[dict[str, Any]] = []

    ok_norm, dataset, norm_receipt = _stage_normalize_and_profile(
        root=root,
        input_path=input_path,
        raw_data=raw_data,
        input_format=input_format,
        upstream_ports=upstream_ports,
    )
    composed_stages.append(norm_receipt)
    if not ok_norm or dataset is None:
        return _error_envelope(
            pack_id,
            f"Normalization stage failed ({norm_receipt['status']}).",
            ports={"HtmlArtifact": {}, "MarkdownBrief": ""},
            receipts={"repo_root": str(root), "failed_stage": norm_receipt["stage_id"]},
            composed_stages=composed_stages,
        )

    html_artifact, html_receipt = _stage_render_visual_summary(dataset, note_title)
    composed_stages.append(html_receipt)

    obsidian_md, md_receipt = _stage_render_obsidian_note(dataset, note_title)
    composed_stages.append(md_receipt)

    output_files: list[str] = []
    if output_dir is not None and str(output_dir).strip():
        out_dir = _resolve_input_path(root, output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        slug = _slugify(note_title, "cross-app-summary")
        html_p = out_dir / f"{slug}.html"
        md_p = out_dir / f"{slug}.md"
        _write_utf8(html_p, html_artifact["html"])
        _write_utf8(md_p, obsidian_md)
        html_artifact["file_path"] = str(html_p)
        output_files = [str(html_p), str(md_p)]

    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "scope": "local_data_pipeline",
        "unverified_remaining": ["visual_browser_rendering", "external_app_sync"],
        "ports": {
            "HtmlArtifact": html_artifact,
            "MarkdownBrief": obsidian_md,
        },
        "summary": (
            f"Processed {dataset['row_count']} row(s) x {dataset['column_count']} column(s) "
            f"({dataset['source_format']}) into visual HTML summary and Obsidian note."
        ),
        "receipts": {
            "scope": "local_data_pipeline",
            "unverified_remaining": ["visual_browser_rendering", "external_app_sync"],
            "source": dataset["source"],
            "source_format": dataset["source_format"],
            "row_count": dataset["row_count"],
            "column_count": dataset["column_count"],
            "chart_metric": html_artifact["chart_metric"],
            "output_files": output_files,
        },
        "composed_stages": composed_stages,
    }


PACK_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "life/repo-onboarding-tutor": run_repo_onboarding_tutor,
    "life/voice-braindump-to-action": run_voice_braindump_to_action,
    "life/meeting-or-video-to-playbook": run_meeting_or_video_to_playbook,
    "life/cross-app-pipeline": run_cross_app_pipeline,
}
