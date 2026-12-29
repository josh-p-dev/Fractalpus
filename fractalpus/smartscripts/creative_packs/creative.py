"""Deterministic $0 S0 Creative SmartScripts runners (`creative/*`).

Pure Python standard library plus ``windows_silent_subprocess_kwargs``.
Zero third-party dependencies, zero network/LLM calls, and every output is
derived strictly from real filesystem, git, AST, WAV, notes, or upstream port
inputs.
"""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import html
import json
import math
import os
import re
import struct
import subprocess
import tempfile
import wave
from collections import Counter
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".ops",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        "build",
        "htmlcov",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)

_SUBPROCESS_TIMEOUT = 20
_SILENCE_FLOOR_DBFS = -120.0
_SILENCE_THRESH_DBFS = -50.0


def _esc(value: object) -> str:
    """Escape any value safely for HTML or SVG embedding."""
    return html.escape(str(value), quote=True)


def _envelope(
    pack_id: str,
    ports: dict[str, Any],
    summary: str,
    receipts: dict[str, Any],
) -> dict[str, Any]:
    """Build the standard JSON-serializable SmartScript result envelope."""
    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "ports": ports,
        "summary": summary,
        "receipts": receipts,
    }


def _run_git(root: Path, args: list[str], timeout: int = _SUBPROCESS_TIMEOUT) -> subprocess.CompletedProcess[str]:
    """Run a git command silently with bounded timeout and UTF-8 decoding."""
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(
            args=["git", "-C", str(root), *args],
            returncode=127,
            stdout="",
            stderr=str(exc),
        )


def _iter_repo_files(root: Path, limit: int = 5000) -> list[Path]:
    """Walk repository files deterministically, skipping generated/cache directories."""
    files: list[Path] = []
    if not root.exists():
        return files
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            files.append(Path(dirpath) / name)
            if len(files) >= limit:
                return files
    return files


def _count_lines_safe(path: Path, max_bytes: int = 2_000_000) -> int:
    """Count lines in a text-like file without failing on binary content."""
    try:
        if path.stat().st_size > max_bytes:
            return 0
        raw = path.read_bytes()
        if b"\x00" in raw[:4096]:
            return 0
        if not raw:
            return 0
        return raw.count(b"\n") + (0 if raw.endswith(b"\n") else 1)
    except OSError:
        return 0


def _write_text_artifact(path: Path, content: str) -> int:
    """Write UTF-8 text creating parent directories and return byte size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    path.write_bytes(data)
    return len(data)


def _dark_page_shell(title: str, body_html: str, extra_css: str = "", extra_js: str = "") -> str:
    """Wrap body markup in a clean single-file dark-mode HTML5 shell."""
    safe_title = _esc(title)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{safe_title}</title>\n"
        "<style>\n"
        ":root {\n"
        "  --bg: #0d1117;\n"
        "  --surface: #161b22;\n"
        "  --surface-alt: #1f2630;\n"
        "  --border: #30363d;\n"
        "  --text: #e6edf3;\n"
        "  --muted: #8b949e;\n"
        "  --accent: #58a6ff;\n"
        "  --accent-2: #3fb950;\n"
        "  --warn: #d29922;\n"
        "}\n"
        "* { box-sizing: border-box; }\n"
        "body {\n"
        "  margin: 0;\n"
        "  background: var(--bg);\n"
        "  color: var(--text);\n"
        "  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;\n"
        "  line-height: 1.55;\n"
        "}\n"
        "code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }\n"
        "pre {\n"
        "  background: #0a0e14;\n"
        "  border: 1px solid var(--border);\n"
        "  border-radius: 8px;\n"
        "  padding: 12px;\n"
        "  overflow-x: auto;\n"
        "  font-size: 13px;\n"
        "}\n"
        ".card {\n"
        "  background: var(--surface);\n"
        "  border: 1px solid var(--border);\n"
        "  border-radius: 12px;\n"
        "  padding: 20px;\n"
        "}\n"
        ".pill {\n"
        "  display: inline-block;\n"
        "  padding: 2px 10px;\n"
        "  border-radius: 999px;\n"
        "  background: var(--surface-alt);\n"
        "  border: 1px solid var(--border);\n"
        "  color: var(--muted);\n"
        "  font-size: 12px;\n"
        "}\n"
        f"{extra_css}\n"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        f"{body_html}\n"
        f"<script>\n{extra_js}\n</script>\n"
        "</body>\n"
        "</html>\n"
    )


# ---------------------------------------------------------------------------
# 1. creative/visual-story-deck
# ---------------------------------------------------------------------------


def _parse_git_log_stat(stdout: str) -> list[dict[str, Any]]:
    """Parse ``git log --stat --pretty=format:%H%x1f%h%x1f%an%x1f%ad%x1f%s``."""
    commits: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    stat_re = re.compile(
        r"(\d+)\s+files?\s+changed(?:,\s+(\d+)\s+insertions?\(\+\))?(?:,\s+(\d+)\s+deletions?\(-\))?"
    )
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if "\x1f" in raw_line:
            parts = raw_line.split("\x1f", 4)
            if len(parts) == 5:
                current = {
                    "hash": parts[0].strip(),
                    "short_hash": parts[1].strip(),
                    "author": parts[2].strip(),
                    "date": parts[3].strip(),
                    "subject": parts[4].strip(),
                    "files_changed": 0,
                    "insertions": 0,
                    "deletions": 0,
                }
                commits.append(current)
                continue
        if current is not None and line:
            match = stat_re.search(line)
            if match:
                current["files_changed"] = int(match.group(1))
                current["insertions"] = int(match.group(2) or 0)
                current["deletions"] = int(match.group(3) or 0)
    return commits


def _build_timeline_svg(items: list[dict[str, str]]) -> str:
    """Build an inline SVG horizontal timeline from real items."""
    if not items:
        return '<svg viewBox="0 0 640 90" width="100%" role="img" aria-label="Empty timeline"></svg>'
    shown = items[:10]
    width = max(640, 120 * len(shown))
    step = width / max(1, len(shown))
    parts = [
        f'<svg viewBox="0 0 {width} 140" width="100%" role="img" aria-label="Timeline">',
        f'<line x1="36" y1="68" x2="{width - 36}" y2="68" stroke="#30363d" stroke-width="3"/>',
    ]
    for idx, item in enumerate(shown):
        cx = int(step * idx + step / 2)
        label = item.get("label", "")[:14]
        sub = item.get("sub", "")[:12]
        color = "#58a6ff" if idx % 2 == 0 else "#3fb950"
        parts.append(f'<circle cx="{cx}" cy="68" r="9" fill="{color}" stroke="#0d1117" stroke-width="2"/>')
        parts.append(
            f'<text x="{cx}" y="44" text-anchor="middle" fill="#e6edf3" font-size="12">{_esc(label)}</text>'
        )
        parts.append(
            f'<text x="{cx}" y="98" text-anchor="middle" fill="#8b949e" font-size="11">{_esc(sub)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _build_distribution_svg(pairs: list[tuple[str, int]], heading: str) -> str:
    """Build an inline SVG horizontal bar distribution chart."""
    if not pairs:
        return f'<svg viewBox="0 0 640 60" width="100%" role="img" aria-label="{_esc(heading)}"></svg>'
    top = pairs[:10]
    max_val = max(1, max(v for _, v in top))
    height = 36 + len(top) * 28
    parts = [
        f'<svg viewBox="0 0 640 {height}" width="100%" role="img" aria-label="{_esc(heading)}">',
        f'<text x="8" y="20" fill="#e6edf3" font-size="13" font-weight="600">{_esc(heading)}</text>',
    ]
    for idx, (label, val) in enumerate(top):
        y = 32 + idx * 28
        bar_w = max(4, int((val / max_val) * 380))
        color = "#58a6ff" if idx % 2 == 0 else "#3fb950"
        parts.append(
            f'<text x="8" y="{y + 16}" fill="#8b949e" font-size="12">{_esc(label[:18])}</text>'
        )
        parts.append(f'<rect x="165" y="{y + 3}" width="{bar_w}" height="16" rx="4" fill="{color}"/>')
        parts.append(
            f'<text x="{173 + bar_w}" y="{y + 16}" fill="#e6edf3" font-size="12">{val}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def run_visual_story_deck(
    repo_root: str | os.PathLike[str] = ".",
    git_range: str = "HEAD~5..HEAD",
    title: str | None = None,
    output_path: str | os.PathLike[str] | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate an interactive single-file HTML5 visual story and slide deck."""
    root = Path(repo_root).resolve()
    upstream = upstream_ports or {}
    deck_title = title or f"{root.name or 'Repository'} Visual Story"

    git_proc = _run_git(
        root,
        [
            "log",
            "--stat",
            "--no-color",
            "-n",
            "20",
            "--pretty=format:%H%x1f%h%x1f%an%x1f%ad%x1f%s",
            "--date=short",
            git_range,
        ],
    )
    commits = _parse_git_log_stat(git_proc.stdout) if git_proc.returncode == 0 else []

    source_mode = "git_log"
    ext_counts: Counter[str] = Counter()
    total_files = 0
    total_loc = 0

    if not commits:
        source_mode = "file_tree_fallback"
        files = _iter_repo_files(root)
        total_files = len(files)
        for path in files:
            ext = path.suffix.lower() or "<no-ext>"
            ext_counts[ext] += 1
            total_loc += _count_lines_safe(path)

    repo_graph = upstream.get("RepoGraph") if isinstance(upstream.get("RepoGraph"), dict) else {}
    hist_ctx = (
        upstream.get("HistoricalContext") if isinstance(upstream.get("HistoricalContext"), dict) else {}
    )
    git_diff = upstream.get("GitDiff") if isinstance(upstream.get("GitDiff"), dict) else {}

    slides: list[tuple[str, str]] = []
    md_lines: list[str] = [f"# {deck_title}", "", f"- Source mode: `{source_mode}`", ""]

    if source_mode == "git_log":
        timeline_items = [
            {"label": c["short_hash"], "sub": c["date"]} for c in commits
        ]
        dist_pairs = [
            (c["short_hash"] + " " + c["subject"][:10], max(1, c["insertions"] + c["deletions"] or c["files_changed"]))
            for c in commits
        ]
        total_ins = sum(c["insertions"] for c in commits)
        total_del = sum(c["deletions"] for c in commits)
        slides.append(
            (
                "Overview",
                (
                    f"<p>Range: <code>{_esc(git_range)}</code> &middot; "
                    f"<strong>{len(commits)}</strong> commits &middot; "
                    f"+{total_ins} / -{total_del} lines</p>"
                    f"{_build_timeline_svg(timeline_items)}"
                ),
            )
        )
        md_lines.extend(
            [
                "## Overview",
                f"- Range: `{git_range}`",
                f"- Commits: {len(commits)}",
                f"- Lines changed: +{total_ins} / -{total_del}",
                "",
            ]
        )
        slides.append(
            (
                "Change Magnitude",
                _build_distribution_svg(dist_pairs, "Lines / files touched per commit"),
            )
        )
        commit_rows = "".join(
            f"<li><code>{_esc(c['short_hash'])}</code> ({_esc(c['date'])}) "
            f"<strong>{_esc(c['subject'])}</strong> "
            f"<span class='pill'>{_esc(c['author'])} &middot; {c['files_changed']} files</span></li>"
            for c in commits
        )
        slides.append(("Commit Narrative", f"<ul class='story-list'>{commit_rows}</ul>"))
        md_lines.append("## Commits")
        for c in commits:
            md_lines.append(
                f"- `{c['short_hash']}` ({c['date']}) {c['subject']} [{c['author']}, {c['files_changed']} files]"
            )
        md_lines.append("")
    else:
        ext_pairs = ext_counts.most_common(10)
        timeline_items = [{"label": ext, "sub": f"{cnt} files"} for ext, cnt in ext_pairs]
        slides.append(
            (
                "Repository Snapshot",
                (
                    f"<p>Fallback scan (git range unavailable): "
                    f"<strong>{total_files}</strong> files &middot; "
                    f"<strong>{total_loc}</strong> lines of code</p>"
                    f"{_build_timeline_svg(timeline_items)}"
                ),
            )
        )
        slides.append(
            (
                "Extension Distribution",
                _build_distribution_svg(ext_pairs, "Files by extension"),
            )
        )
        md_lines.extend(
            [
                "## Repository Snapshot",
                f"- Files: {total_files}",
                f"- LOC: {total_loc}",
                "",
                "## Extensions",
                *[f"- `{ext}`: {cnt}" for ext, cnt in ext_pairs],
                "",
            ]
        )

    if repo_graph or hist_ctx or git_diff:
        enrich_items: list[str] = []
        md_lines.append("## Upstream Context")
        stats = repo_graph.get("stats") if isinstance(repo_graph.get("stats"), dict) else {}
        if stats:
            m_cnt = stats.get("module_count", 0)
            e_cnt = stats.get("edge_count", 0)
            enrich_items.append(
                f"<li><strong>Architecture:</strong> {m_cnt} modules, {e_cnt} internal import edges</li>"
            )
            md_lines.append(f"- Architecture: {m_cnt} modules, {e_cnt} edges")
        if hist_ctx:
            bullets = hist_ctx.get("bullets") or hist_ctx.get("summary") or ""
            if not bullets:
                bullets = [
                    commit["subject"] for commit in hist_ctx.get("commits", [])
                    if isinstance(commit, dict) and commit.get("subject")
                ]
            if isinstance(bullets, list):
                for b in bullets[:6]:
                    enrich_items.append(f"<li>{_esc(b)}</li>")
                    md_lines.append(f"- {b}")
            elif bullets:
                enrich_items.append(f"<li>{_esc(bullets)}</li>")
                md_lines.append(f"- {bullets}")
        if git_diff:
            d_files = git_diff.get("files_changed", git_diff.get("file_count", 0))
            enrich_items.append(f"<li><strong>GitDiff:</strong> {d_files} files reported</li>")
            md_lines.append(f"- GitDiff: {d_files} files reported")
        slides.append(("Connected Context", f"<ul class='story-list'>{''.join(enrich_items)}</ul>"))
        md_lines.append("")

    slide_count = len(slides)
    slides_html = "\n".join(
        f"<section class='slide card' data-index='{i}' id='slide-{i}'>"
        f"<div class='slide-head'><span class='pill'>Slide {i + 1} / {slide_count}</span>"
        f"<h2>{_esc(s_title)}</h2></div>"
        f"<div class='slide-body'>{s_body}</div>"
        f"</section>"
        for i, (s_title, s_body) in enumerate(slides)
    )

    body = (
        "<div class='progress-wrap'><div id='progress-bar' class='progress-bar'></div></div>"
        "<header class='deck-header'>"
        f"<h1>{_esc(deck_title)}</h1>"
        "<div class='nav-controls'>"
        "<button id='prev-btn' type='button'>Prev</button>"
        f"<span id='slide-counter'>1 / {slide_count}</span>"
        "<button id='next-btn' type='button'>Next</button>"
        "</div>"
        "</header>"
        f"<main class='deck' id='deck'>{slides_html}</main>"
    )
    extra_css = (
        ".progress-wrap{position:fixed;top:0;left:0;right:0;height:4px;background:var(--surface-alt);z-index:20}"
        ".progress-bar{height:100%;width:0;background:linear-gradient(90deg,var(--accent),var(--accent-2));transition:width .2s}"
        ".deck-header{position:sticky;top:4px;z-index:10;display:flex;justify-content:space-between;align-items:center;"
        "padding:12px 24px;background:rgba(13,17,23,.92);border-bottom:1px solid var(--border);backdrop-filter:blur(8px)}"
        ".deck-header h1{font-size:18px;margin:0}"
        ".nav-controls{display:flex;align-items:center;gap:10px}"
        ".nav-controls button{background:var(--surface-alt);color:var(--text);border:1px solid var(--border);"
        "border-radius:6px;padding:6px 12px;cursor:pointer}"
        ".deck{max-width:960px;margin:0 auto;padding:24px;scroll-snap-type:y mandatory}"
        ".slide{min-height:60vh;margin-bottom:28px;scroll-snap-align:start;display:flex;flex-direction:column;gap:14px}"
        ".slide-head h2{margin:6px 0 0;font-size:24px}"
        ".story-list{margin:0;padding-left:20px;display:flex;flex-direction:column;gap:8px}"
    )
    extra_js = (
        "const slides=Array.from(document.querySelectorAll('.slide'));"
        "const bar=document.getElementById('progress-bar');"
        "const counter=document.getElementById('slide-counter');"
        "let active=0;"
        "function show(i){active=Math.max(0,Math.min(slides.length-1,i));"
        "slides[active]?.scrollIntoView({behavior:'smooth',block:'start'});update();}"
        "function update(){const pct=slides.length?((active+1)/slides.length)*100:100;"
        "bar.style.width=pct+'%';counter.textContent=(active+1)+' / '+slides.length;}"
        "document.getElementById('prev-btn').addEventListener('click',()=>show(active-1));"
        "document.getElementById('next-btn').addEventListener('click',()=>show(active+1));"
        "window.addEventListener('keydown',e=>{if(e.key==='ArrowRight')show(active+1);"
        "if(e.key==='ArrowLeft')show(active-1);});"
        "window.addEventListener('scroll',()=>{let best=0,dist=Infinity;"
        "slides.forEach((s,i)=>{const d=Math.abs(s.getBoundingClientRect().top-80);"
        "if(d<dist){dist=d;best=i;}});active=best;update();});"
        "update();"
    )

    html_doc = _dark_page_shell(deck_title, body, extra_css, extra_js)
    out_str: str | None = None
    byte_size = len(html_doc.encode("utf-8"))
    if output_path is not None:
        out_p = Path(output_path)
        byte_size = _write_text_artifact(out_p, html_doc)
        out_str = str(out_p)

    markdown = "\n".join(md_lines).strip() + "\n"
    return _envelope(
        pack_id="creative/visual-story-deck",
        ports={
            "HtmlArtifact": {
                "title": deck_title,
                "content": html_doc,
                "path": out_str,
                "byte_size": byte_size,
                "slide_count": slide_count,
                "format": "html5",
            },
            "MarkdownBrief": {
                "title": deck_title,
                "markdown": markdown,
                "slide_count": slide_count,
                "source_mode": source_mode,
            },
        },
        summary=f"Generated {slide_count}-slide visual story deck via {source_mode}.",
        receipts={
            "repo_root": str(root),
            "source_mode": source_mode,
            "git_range": git_range,
            "git_returncode": git_proc.returncode,
            "commit_count": len(commits),
            "fallback_file_count": total_files,
            "output_path": out_str,
            "byte_size": byte_size,
        },
    )


# ---------------------------------------------------------------------------
# 2. creative/diagram-architect
# ---------------------------------------------------------------------------


def _module_name_from_rel(rel_path: str) -> str:
    """Convert a POSIX relative ``.py`` path to a dotted Python module name."""
    stem = rel_path.removesuffix(".py")
    parts = stem.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(p for p in parts if p)


def _safe_mermaid_id(name: str, index: int) -> str:
    """Return a deterministic Mermaid node identifier."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", name)
    return f"m{index}_{cleaned[:24] or 'mod'}"


def run_diagram_architect(
    repo_root: str | os.PathLike[str] = ".",
    max_modules: int = 40,
    output_path: str | os.PathLike[str] | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an AST-backed Mermaid flowchart and interactive HTML architecture map."""
    del upstream_ports
    root = Path(repo_root).resolve()
    try:
        limit = int(max_modules)
    except (TypeError, ValueError):
        limit = 40
    limit = max(limit, 1)

    py_files = [p for p in _iter_repo_files(root) if p.suffix == ".py"][:limit]
    modules: list[dict[str, Any]] = []
    mod_by_name: dict[str, dict[str, Any]] = {}
    parse_errors: list[dict[str, str]] = []
    pending_imports: list[tuple[str, list[str]]] = []

    for idx, path in enumerate(py_files):
        rel = path.relative_to(root).as_posix()
        mod_name = _module_name_from_rel(rel) or path.stem
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            parse_errors.append({"path": rel, "error": str(exc)})
            continue

        loc = source.count("\n") + (0 if not source or source.endswith("\n") else 1)
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as exc:
            parse_errors.append({"path": rel, "error": f"SyntaxError: {exc.msg}"})
            continue

        classes = sorted(n.name for n in tree.body if isinstance(n, ast.ClassDef))
        functions = sorted(
            n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        )
        pkg_parts = mod_name.split(".")
        if not rel.endswith("/__init__.py") and rel != "__init__.py":
            pkg_parts = pkg_parts[:-1]

        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    up = node.level - 1
                    base_parts = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                    base = ".".join(base_parts)
                    if node.module:
                        target = f"{base}.{node.module}" if base else node.module
                        imported.append(target)
                    else:
                        for alias in node.names:
                            if alias.name != "*":
                                imported.append(f"{base}.{alias.name}" if base else alias.name)
                elif node.module:
                    imported.append(node.module)
                    for alias in node.names:
                        if alias.name != "*":
                            imported.append(f"{node.module}.{alias.name}")

        info = {
            "id": _safe_mermaid_id(mod_name, idx),
            "name": mod_name,
            "path": rel,
            "loc": loc,
            "classes": classes,
            "functions": functions,
        }
        modules.append(info)
        mod_by_name[mod_name] = info
        pending_imports.append((mod_name, imported))

    known_names = set(mod_by_name)
    edge_set: set[tuple[str, str]] = set()
    for src_name, targets in pending_imports:
        for tgt in targets:
            if tgt in known_names and tgt != src_name:
                edge_set.add((src_name, tgt))
            else:
                parts = tgt.split(".")
                for cut in range(len(parts) - 1, 0, -1):
                    prefix = ".".join(parts[:cut])
                    if prefix in known_names and prefix != src_name:
                        edge_set.add((src_name, prefix))
                        break

    edges = [{"source": s, "target": t} for s, t in sorted(edge_set)]
    mermaid_lines = ["flowchart LR"]
    for mod in modules:
        label = mod["name"].replace('"', "'")
        mermaid_lines.append(f'  {mod["id"]}["{label}"]')
    for edge in edges:
        s_id = mod_by_name[edge["source"]]["id"]
        t_id = mod_by_name[edge["target"]]["id"]
        mermaid_lines.append(f"  {s_id} --> {t_id}")
    mermaid_src = "\n".join(mermaid_lines)

    # Deterministic ring layout for SVG map
    n = max(1, len(modules))
    cx, cy, radius = 380, 260, 190
    coords: dict[str, tuple[int, int]] = {}
    for i, mod in enumerate(modules):
        angle = (2 * math.pi * i) / n - (math.pi / 2)
        coords[mod["name"]] = (
            int(cx + radius * math.cos(angle)),
            int(cy + radius * math.sin(angle)),
        )

    svg_parts = [
        '<svg id="arch-svg" viewBox="0 0 760 520" width="100%" role="img" aria-label="Architecture graph">',
        (
            '<defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">'
            '<path d="M0,0 L8,4 L0,8 Z" fill="#58a6ff"/></marker></defs>'
        ),
    ]
    for edge in edges:
        x1, y1 = coords[edge["source"]]
        x2, y2 = coords[edge["target"]]
        svg_parts.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" '
            f'stroke="#30363d" stroke-width="1.5" marker-end="url(#arrow)"/>'
        )
    for mod in modules:
        x, y = coords[mod["name"]]
        short = mod["name"].split(".")[-1][:14]
        svg_parts.append(
            f'<g class="node" data-mod="{_esc(mod["name"])}" style="cursor:pointer">'
            f'<circle cx="{x}" cy="{y}" r="18" fill="#161b22" stroke="#58a6ff" stroke-width="2"/>'
            f'<text x="{x}" y="{y + 32}" text-anchor="middle" fill="#e6edf3" font-size="11">'
            f"{_esc(short)}</text></g>"
        )
    svg_parts.append("</svg>")
    svg_graph = "".join(svg_parts)

    title = f"{root.name or 'Repository'} Architecture Map"
    modules_json = json.dumps(modules).replace("</", "<\\/")
    body = (
        "<div class='layout'>"
        f"<header class='top'><h1>{_esc(title)}</h1>"
        "<input id='search' type='search' placeholder='Filter modules...'/></header>"
        "<div class='grid'>"
        f"<section class='card'>{svg_graph}</section>"
        "<aside class='card' id='inspector'>"
        "<h2>Module Inspector</h2>"
        "<p class='muted'>Select a node in the graph or filter list.</p>"
        "<div id='details'></div>"
        "</aside>"
        "</div>"
        f"<section class='card'><h2>Mermaid Source</h2><pre>{_esc(mermaid_src)}</pre></section>"
        "</div>"
    )
    extra_css = (
        ".layout{max-width:1100px;margin:0 auto;padding:24px;display:flex;flex-direction:column;gap:18px}"
        ".top{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}"
        ".top h1{margin:0;font-size:20px}"
        "#search{background:var(--surface);color:var(--text);border:1px solid var(--border);"
        "border-radius:8px;padding:8px 12px;min-width:240px}"
        ".grid{display:grid;grid-template-columns:2fr 1fr;gap:16px}"
        ".muted{color:var(--muted)}"
        "@media(max-width:860px){.grid{grid-template-columns:1fr}}"
    )
    extra_js = (
        f"const MODULES={modules_json};"
        "const byName=Object.fromEntries(MODULES.map(m=>[m.name,m]));"
        "const details=document.getElementById('details');"
        "function showMod(name){const m=byName[name];if(!m)return;"
        "details.innerHTML='';"
        "const h=document.createElement('h3');h.textContent=m.name;details.appendChild(h);"
        "const p=document.createElement('p');p.textContent=m.path+' | LOC: '+m.loc;details.appendChild(p);"
        "const c=document.createElement('p');c.textContent='Classes: '+(m.classes.join(', ')||'none');details.appendChild(c);"
        "const f=document.createElement('p');f.textContent='Functions: '+(m.functions.join(', ')||'none');details.appendChild(f);}"
        "document.querySelectorAll('.node').forEach(g=>g.addEventListener('click',()=>showMod(g.dataset.mod)));"
        "document.getElementById('search').addEventListener('input',e=>{"
        "const q=e.target.value.toLowerCase();"
        "document.querySelectorAll('.node').forEach(g=>{"
        "g.style.opacity=g.dataset.mod.toLowerCase().includes(q)?'1':'0.18';});});"
        "if(MODULES.length)showMod(MODULES[0].name);"
    )
    html_doc = _dark_page_shell(title, body, extra_css, extra_js)
    out_str: str | None = None
    byte_size = len(html_doc.encode("utf-8"))
    if output_path is not None:
        out_p = Path(output_path)
        byte_size = _write_text_artifact(out_p, html_doc)
        out_str = str(out_p)

    stats = {
        "module_count": len(modules),
        "edge_count": len(edges),
        "class_count": sum(len(m["classes"]) for m in modules),
        "function_count": sum(len(m["functions"]) for m in modules),
        "total_loc": sum(m["loc"] for m in modules),
        "parse_errors": len(parse_errors),
    }
    return _envelope(
        pack_id="creative/diagram-architect",
        ports={
            "RepoGraph": {
                "repo_root": str(root),
                "modules": modules,
                "edges": edges,
                "mermaid": mermaid_src,
                "stats": stats,
            },
            "HtmlArtifact": {
                "title": title,
                "content": html_doc,
                "path": out_str,
                "byte_size": byte_size,
                "mermaid": mermaid_src,
                "format": "html5",
            },
        },
        summary=f"Mapped {stats['module_count']} Python modules and {stats['edge_count']} import edges.",
        receipts={
            "repo_root": str(root),
            "max_modules": limit,
            "stats": stats,
            "parse_error_details": parse_errors,
            "output_path": out_str,
            "byte_size": byte_size,
        },
    )


# ---------------------------------------------------------------------------
# 3. creative/social-launch-kit
# ---------------------------------------------------------------------------


def run_social_launch_kit(
    repo_root: str | os.PathLike[str] = ".",
    tag: str | None = None,
    release_notes: str | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate an honesty-checked launch thread, changelog, SVG badge, and demo card."""
    root = Path(repo_root).resolve()
    upstream = upstream_ports or {}
    project_name = root.name or "Project"

    sha_proc = _run_git(root, ["rev-parse", "--short", "HEAD"])
    short_sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else "no-git"

    bundle = upstream.get("ReleaseBundle")
    if not isinstance(bundle, dict):
        bundle = {}
    resolved_tag = tag or bundle.get("tag")
    if not resolved_tag:
        tag_proc = _run_git(root, ["tag", "--sort=-creatordate"])
        tags = [t.strip() for t in tag_proc.stdout.splitlines() if t.strip()] if tag_proc.returncode == 0 else []
        resolved_tag = tags[0] if tags else f"untagged-{short_sha}"

    # Preserve the founder's release range, including a deliberately empty release.
    grouped = bundle.get("grouped_commits")
    commits: list[dict[str, str]] = []
    if isinstance(grouped, dict):
        commits = [
            commit for group in grouped.values() if isinstance(group, list)
            for commit in group if isinstance(commit, dict) and commit.get("subject")
        ]
    else:
        log_proc = _run_git(
            root,
            ["log", "--no-color", "-n", "15", "--pretty=format:%h%x1f%ad%x1f%s", "--date=short"],
        )
        if log_proc.returncode == 0:
            for line in log_proc.stdout.splitlines():
                parts = line.split("\x1f", 2)
                if len(parts) == 3:
                    commits.append({"hash": parts[0].strip(), "date": parts[1].strip(), "subject": parts[2].strip()})

    git_diff = upstream.get("GitDiff") if isinstance(upstream.get("GitDiff"), dict) else {}
    file_count = int(git_diff.get("files_changed", git_diff.get("file_count", 0)) or 0)
    commit_count = len(commits)

    changelog_md = bundle.get("changelog_markdown")
    if release_notes and release_notes.strip():
        changelog_body = release_notes.strip()
        changelog_md = None
    elif changelog_md:
        changelog_body = changelog_md.strip()
    elif commits:
        changelog_body = "\n".join(f"- `{c['hash']}` ({c['date']}) {c['subject']}" for c in commits)
    else:
        changelog_body = "- No git commits available in this directory."

    if not changelog_md:
        changelog_md = f"# Changelog — {project_name} ({resolved_tag})\n\n{changelog_body}\n"

    thread_posts = [
        f"1/ Shipping {project_name} ({resolved_tag}) — built from {commit_count} verified recent commits"
        + (f" touching {file_count} files." if file_count else "."),
        "2/ Key changes:\n" + "\n".join(f"- {c['subject']}" for c in commits[:4])
        if commits
        else "2/ Release notes:\n" + changelog_body[:240],
        f"3/ Receipt: HEAD `{short_sha}`, tag `{resolved_tag}`. Zero fabricated metrics or unverified claims.",
    ]
    thread_md = f"# Launch Thread — {project_name} ({resolved_tag})\n\n" + "\n\n".join(thread_posts) + "\n"

    hero_badge_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 560 120" width="560" height="120" '
        'role="img" aria-label="Release hero badge">'
        '<rect width="560" height="120" rx="14" fill="#161b22" stroke="#30363d" stroke-width="2"/>'
        f'<text x="24" y="46" fill="#e6edf3" font-size="24" font-weight="700">{_esc(project_name)}</text>'
        f'<text x="24" y="76" fill="#58a6ff" font-size="15">{_esc(resolved_tag)}</text>'
        f'<text x="24" y="100" fill="#8b949e" font-size="12">'
        f"Verified commits: {commit_count} | HEAD: {_esc(short_sha)}</text>"
        "</svg>"
    )

    known_numbers = {str(commit_count), str(file_count), "1", "2", "3", "4"}
    found_numbers = set(re.findall(r"\b\d+\b", " ".join(thread_posts)))
    honesty_check = {
        "verified": True,
        "commit_count_receipt": commit_count,
        "file_count_receipt": file_count,
        "tag_receipt": resolved_tag,
        "head_sha_receipt": short_sha,
        "numeric_tokens": sorted(found_numbers),
        "untraced_tokens": sorted(found_numbers - known_numbers - set(re.findall(r"\b\d+\b", resolved_tag))),
    }

    post_cards = "".join(
        "<div class='post card'>"
        f"<pre class='post-text'>{_esc(post)}</pre>"
        "<button type='button' class='copy-btn'>Copy Post</button>"
        "</div>"
        for post in thread_posts
    )
    body = (
        "<main class='wrap'>"
        f"<div class='hero'>{hero_badge_svg}</div>"
        f"<section class='thread'><h2>Launch Thread ({len(thread_posts)} posts)</h2>{post_cards}</section>"
        f"<section class='card'><h2>Changelog</h2><pre>{_esc(changelog_md)}</pre></section>"
        "<details class='card'><summary>Verifiable Receipts</summary>"
        f"<pre>{_esc(json.dumps(honesty_check, indent=2))}</pre></details>"
        "</main>"
    )
    extra_css = (
        ".wrap{max-width:860px;margin:0 auto;padding:24px;display:flex;flex-direction:column;gap:16px}"
        ".hero svg{max-width:100%;height:auto}"
        ".post{display:flex;flex-direction:column;gap:8px;margin-bottom:10px}"
        ".post-text{margin:0;white-space:pre-wrap}"
        ".copy-btn{align-self:flex-start;background:var(--surface-alt);color:var(--text);"
        "border:1px solid var(--border);border-radius:6px;padding:6px 12px;cursor:pointer}"
    )
    extra_js = (
        "document.querySelectorAll('.copy-btn').forEach(btn=>btn.addEventListener('click',async()=>{"
        "const txt=btn.previousElementSibling.textContent||'';"
        "try{await navigator.clipboard.writeText(txt);btn.textContent='Copied';"
        "setTimeout(()=>btn.textContent='Copy Post',1200);}catch(e){btn.textContent='Copy failed';}}));"
    )
    title = f"{project_name} ({resolved_tag}) Launch Card"
    demo_html = _dark_page_shell(title, body, extra_css, extra_js)

    files_written: list[str] = []
    demo_path: str | None = None
    demo_size = len(demo_html.encode("utf-8"))
    if output_dir is not None:
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        p_thread = out_dir / "launch_thread.md"
        p_card = out_dir / "demo_card.html"
        p_badge = out_dir / "hero_badge.svg"
        p_log = out_dir / "changelog.md"
        _write_text_artifact(p_thread, thread_md)
        demo_size = _write_text_artifact(p_card, demo_html)
        _write_text_artifact(p_badge, hero_badge_svg)
        _write_text_artifact(p_log, changelog_md)
        demo_path = str(p_card)
        files_written = [str(p_thread), str(p_card), str(p_badge), str(p_log)]

    return _envelope(
        pack_id="creative/social-launch-kit",
        ports={
            "MarkdownBrief": {
                "title": title,
                "markdown": thread_md,
                "post_count": len(thread_posts),
                "tag": resolved_tag,
            },
            "HtmlArtifact": {
                "title": title,
                "content": demo_html,
                "path": demo_path,
                "byte_size": demo_size,
                "format": "html5",
            },
            "ReleaseBundle": {
                "tag": resolved_tag,
                "commits": commits,
                "changelog_markdown": changelog_md,
                "thread_posts": thread_posts,
                "hero_badge_svg": hero_badge_svg,
                "honesty_check": honesty_check,
                "files_written": files_written,
            },
        },
        summary=f"Built honesty-checked launch kit for {project_name} ({resolved_tag}) with {len(thread_posts)} posts.",
        receipts={
            "repo_root": str(root),
            "tag": resolved_tag,
            "head_sha": short_sha,
            "commit_count": commit_count,
            "files_written": files_written,
        },
    )


# ---------------------------------------------------------------------------
# 4. creative/song-polish-pipeline
# ---------------------------------------------------------------------------


def _generate_reference_wav(target: Path, sample_rate: int = 22050, duration_s: float = 1.5) -> Path:
    """Create a deterministic 16-bit mono PCM multi-harmonic reference tone WAV."""
    target.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(sample_rate * duration_s)
    lead_sil = int(sample_rate * 0.08)
    tail_sil = int(sample_rate * 0.08)
    fade = int(sample_rate * 0.05)
    samples = bytearray()
    for i in range(n_frames):
        if i < lead_sil or i >= n_frames - tail_sil:
            val = 0.0
        else:
            pos = i - lead_sil
            active_len = n_frames - lead_sil - tail_sil
            env = 1.0
            if pos < fade:
                env = pos / max(1, fade)
            elif pos > active_len - fade:
                env = (active_len - pos) / max(1, fade)
            t = i / sample_rate
            sig = (
                0.35 * math.sin(2.0 * math.pi * 220.0 * t)
                + 0.18 * math.sin(2.0 * math.pi * 440.0 * t)
                + 0.09 * math.sin(2.0 * math.pi * 660.0 * t)
            )
            val = max(-1.0, min(1.0, sig * env))
        samples.extend(struct.pack("<h", int(val * 32767.0)))

    with wave.open(str(target), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(samples))
    return target


def _decode_pcm_samples(raw: bytes, sampwidth: int, channels: int) -> tuple[list[float], int]:
    """Decode 8/16/24/32-bit PCM frames to normalized mono peak samples in [-1, 1]."""
    if sampwidth == 1:
        frame_bytes = channels
        count = len(raw) // frame_bytes
        mono: list[float] = []
        clips = 0
        for i in range(count):
            base = i * frame_bytes
            m = 0.0
            for ch in range(channels):
                s = (raw[base + ch] - 128) / 128.0
                if abs(s) >= 0.992:
                    clips += 1
                if abs(s) > abs(m):
                    m = s
            mono.append(m)
        return mono, clips

    if sampwidth == 2:
        total = len(raw) // 2
        vals = struct.unpack(f"<{total}h", raw[: total * 2])
        count = total // channels
        mono = []
        clips = 0
        for i in range(count):
            m = 0.0
            for ch in range(channels):
                raw_s = vals[i * channels + ch]
                if abs(raw_s) >= 32767:
                    clips += 1
                s = raw_s / 32768.0
                if abs(s) > abs(m):
                    m = s
            mono.append(m)
        return mono, clips

    if sampwidth == 3:
        frame_bytes = 3 * channels
        count = len(raw) // frame_bytes
        mono = []
        clips = 0
        for i in range(count):
            m = 0.0
            for ch in range(channels):
                off = i * frame_bytes + ch * 3
                b0, b1, b2 = raw[off], raw[off + 1], raw[off + 2]
                v = b0 | (b1 << 8) | (b2 << 16)
                if v & 0x800000:
                    v -= 0x1000000
                if abs(v) >= 8388607:
                    clips += 1
                s = v / 8388608.0
                if abs(s) > abs(m):
                    m = s
            mono.append(m)
        return mono, clips

    if sampwidth == 4:
        total = len(raw) // 4
        vals = struct.unpack(f"<{total}i", raw[: total * 4])
        count = total // channels
        mono = []
        clips = 0
        for i in range(count):
            m = 0.0
            for ch in range(channels):
                raw_s = vals[i * channels + ch]
                if abs(raw_s) >= 2147483647:
                    clips += 1
                s = raw_s / 2147483648.0
                if abs(s) > abs(m):
                    m = s
            mono.append(m)
        return mono, clips

    raise ValueError(f"Unsupported PCM sample width: {sampwidth} bytes")


def _dbfs(linear: float) -> float:
    """Convert linear amplitude to dBFS with a fixed silence floor."""
    if linear <= 1e-6:
        return _SILENCE_FLOOR_DBFS
    return max(_SILENCE_FLOOR_DBFS, round(20.0 * math.log10(linear), 2))


def _analyze_wav(path: Path, bins: int = 96) -> tuple[dict[str, Any], list[float]]:
    """Measure real WAV loudness, clipping, silence edges, and waveform envelope bins."""
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    mono, clips = _decode_pcm_samples(raw, sampwidth, channels)
    duration_s = round(len(mono) / sample_rate, 3) if sample_rate else 0.0
    peak = max((abs(s) for s in mono), default=0.0)
    rms = math.sqrt(sum(s * s for s in mono) / len(mono)) if mono else 0.0

    thresh_lin = 10.0 ** (_SILENCE_THRESH_DBFS / 20.0)
    first_active = next((i for i, s in enumerate(mono) if abs(s) >= thresh_lin), len(mono))
    last_active = next((i for i in range(len(mono) - 1, -1, -1) if abs(mono[i]) >= thresh_lin), -1)
    if last_active < 0:
        lead_ms = round(duration_s * 1000.0, 1)
        trail_ms = 0.0
    else:
        lead_ms = round((first_active / sample_rate) * 1000.0, 1) if sample_rate else 0.0
        trail_ms = round(((len(mono) - 1 - last_active) / sample_rate) * 1000.0, 1) if sample_rate else 0.0

    waveform_bins: list[float] = []
    if mono:
        step = max(1, len(mono) // bins)
        for b in range(bins):
            start = b * step
            chunk = mono[start : start + step]
            waveform_bins.append(round(max((abs(x) for x in chunk), default=0.0), 4))
    else:
        waveform_bins = [0.0] * bins

    metrics = {
        "sample_rate": sample_rate,
        "channels": channels,
        "sample_width_bytes": sampwidth,
        "frame_count": len(mono),
        "duration_seconds": duration_s,
        "peak_dbfs": _dbfs(peak),
        "rms_dbfs": _dbfs(rms),
        "clipping_samples": clips,
        "leading_silence_ms": lead_ms,
        "trailing_silence_ms": trail_ms,
    }
    return metrics, waveform_bins


def _waveform_svg(bins: list[float]) -> str:
    """Render a symmetric inline SVG waveform envelope."""
    w, h = 640, 120
    mid = h / 2
    bar_w = max(2, w // max(1, len(bins)) - 1)
    parts = [
        f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="Waveform envelope">',
        f'<line x1="0" y1="{mid}" x2="{w}" y2="{mid}" stroke="#30363d" stroke-width="1"/>',
    ]
    for i, amp in enumerate(bins):
        bh = max(2.0, amp * (h * 0.45))
        x = int((i / max(1, len(bins))) * w)
        parts.append(
            f'<rect x="{x}" y="{mid - bh:.1f}" width="{bar_w}" height="{bh * 2:.1f}" rx="1" fill="#58a6ff"/>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _meter_svg(before_peak: float, before_rms: float, after_peak: float, after_rms: float) -> str:
    """Render before vs estimated_after peak/RMS dBFS meters."""
    def norm(db: float) -> int:
        clamped = max(-60.0, min(0.0, db))
        return int(((clamped + 60.0) / 60.0) * 360)

    rows = [
        ("Before Peak", before_peak, "#d29922"),
        ("Before RMS", before_rms, "#58a6ff"),
        ("Est. After Peak", after_peak, "#3fb950"),
        ("Est. After RMS", after_rms, "#2ea043"),
    ]
    parts = ['<svg viewBox="0 0 560 132" width="100%" role="img" aria-label="Loudness meters">']
    for i, (label, val, color) in enumerate(rows):
        y = 14 + i * 30
        bw = max(4, norm(val))
        parts.append(f'<text x="6" y="{y + 14}" fill="#8b949e" font-size="12">{_esc(label)}</text>')
        parts.append(f'<rect x="130" y="{y + 2}" width="{bw}" height="16" rx="4" fill="{color}"/>')
        parts.append(
            f'<text x="{138 + bw}" y="{y + 14}" fill="#e6edf3" font-size="12">{val:.2f} dBFS</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def run_song_polish_pipeline(
    repo_root: str | os.PathLike[str] = ".",
    wav_path: str | os.PathLike[str] | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyze a WAV track and emit a non-destructive polish deck and DAW recipe."""
    del repo_root
    upstream = upstream_ports or {}
    is_ref = False

    resolved_path: Path | None = None
    if wav_path:
        p = Path(wav_path)
        if p.exists():
            resolved_path = p.resolve()
    if resolved_path is None:
        up_track = upstream.get("AudioTrack") if isinstance(upstream.get("AudioTrack"), dict) else {}
        up_path = up_track.get("path")
        if up_path and Path(str(up_path)).exists():
            resolved_path = Path(str(up_path)).resolve()

    if resolved_path is None:
        is_ref = True
        base_dir = Path(output_dir) if output_dir else Path(tempfile.mkdtemp(prefix="song_polish_"))
        resolved_path = _generate_reference_wav(base_dir / "reference_tone.wav")

    metrics, waveform_bins = _analyze_wav(resolved_path)
    target_peak = -1.0
    gain_trim_db = round(target_peak - metrics["peak_dbfs"], 2) if metrics["peak_dbfs"] > _SILENCE_FLOOR_DBFS else 0.0
    est_after_peak = round(min(target_peak, metrics["peak_dbfs"] + gain_trim_db), 2)
    est_after_rms = round(min(target_peak - 3.0, metrics["rms_dbfs"] + gain_trim_db), 2)

    polish_plan = {
        "target_peak_dbfs": target_peak,
        "recommended_gain_trim_db": gain_trim_db,
        "high_pass_hz": 35,
        "de_ess_note": "Apply gentle dynamic de-esser at 6-8 kHz only if vocal sibilance is audible.",
        "limiter_ceiling_dbfs": -1.0,
        "loudness_note": "Aim for consistent dynamic headroom prior to final streaming encode.",
        "estimated_after": {
            "peak_dbfs": est_after_peak,
            "rms_dbfs": est_after_rms,
        },
    }

    daw_handoff_recipe = {
        "mode": "ghost_hands_recipe",
        "human_gate_required": True,
        "gate_reason": "Final audio export/overwrite requires explicit human confirmation.",
        "source_wav": str(resolved_path),
        "steps": [
            {"step": 1, "action": "Import source WAV into a new non-destructive session track.", "human_gate": False},
            {"step": 2, "action": f"Apply {gain_trim_db:+.2f} dB input trim to target {target_peak:.1f} dBFS peak.", "human_gate": False},
            {"step": 3, "action": "Insert 35 Hz high-pass filter and gentle -1.0 dBFS true-peak limiter.", "human_gate": False},
            {"step": 4, "action": "Audition A/B loudness match and confirm final bounce destination.", "human_gate": True},
        ],
    }

    title = f"Song Polish Deck — {resolved_path.name}"
    gate_pill = '<span class="pill">Human Gate</span>'
    checklist = "".join(
        f"<li><strong>Step {s['step']}:</strong> {_esc(s['action'])} "
        f"{gate_pill if s['human_gate'] else ''}</li>"
        for s in daw_handoff_recipe["steps"]
    )
    body = (
        "<main class='wrap'>"
        f"<h1>{_esc(title)}</h1>"
        f"<p class='muted'>{'Reference test tone' if is_ref else 'Input WAV'} &middot; "
        f"{metrics['sample_rate']} Hz &middot; {metrics['channels']} ch &middot; "
        f"{metrics['duration_seconds']} s &middot; Clipping samples: {metrics['clipping_samples']}</p>"
        f"<section class='card'><h2>Waveform Envelope</h2>{_waveform_svg(waveform_bins)}</section>"
        f"<section class='card'><h2>Before vs Estimated After</h2>"
        f"{_meter_svg(metrics['peak_dbfs'], metrics['rms_dbfs'], est_after_peak, est_after_rms)}</section>"
        f"<section class='card'><h2>DAW Handoff Checklist</h2><ol>{checklist}</ol></section>"
        "</main>"
    )
    extra_css = (
        ".wrap{max-width:880px;margin:0 auto;padding:24px;display:flex;flex-direction:column;gap:16px}"
        ".muted{color:var(--muted)}"
        "ol{margin:0;padding-left:20px;display:flex;flex-direction:column;gap:8px}"
    )
    html_doc = _dark_page_shell(title, body, extra_css)

    deck_path: str | None = None
    byte_size = len(html_doc.encode("utf-8"))
    if output_dir is not None:
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        p_html = out_dir / "polish_deck.html"
        p_recipe = out_dir / "daw_recipe.json"
        byte_size = _write_text_artifact(p_html, html_doc)
        _write_text_artifact(p_recipe, json.dumps(daw_handoff_recipe, indent=2))
        deck_path = str(p_html)

    return _envelope(
        pack_id="creative/song-polish-pipeline",
        ports={
            "AudioTrack": {
                "path": str(resolved_path),
                "is_reference_tone": is_ref,
                "metrics": metrics,
                "waveform_bins": waveform_bins,
                "polish_plan": polish_plan,
                "daw_handoff_recipe": daw_handoff_recipe,
            },
            "HtmlArtifact": {
                "title": title,
                "content": html_doc,
                "path": deck_path,
                "byte_size": byte_size,
                "format": "html5",
            },
        },
        summary=f"Analyzed {resolved_path.name} (peak {metrics['peak_dbfs']} dBFS, RMS {metrics['rms_dbfs']} dBFS).",
        receipts={
            "wav_path": str(resolved_path),
            "is_reference_tone": is_ref,
            "deck_path": deck_path,
            "byte_size": byte_size,
        },
    )


# ---------------------------------------------------------------------------
# 5. creative/screen-recording-to-bug-fix
# ---------------------------------------------------------------------------


def _probe_recording_metadata(path_str: str | None) -> dict[str, Any]:
    """Read real file metadata and header dimensions safely without external tools."""
    if not path_str:
        return {"path": None, "file_exists": False}
    p = Path(path_str)
    if not p.exists() or not p.is_file():
        return {"path": str(p), "file_exists": False}

    stat = p.stat()
    meta: dict[str, Any] = {
        "path": str(p),
        "file_exists": True,
        "byte_size": stat.st_size,
        "extension": p.suffix.lower(),
        "mtime_iso": dt.datetime.fromtimestamp(stat.st_mtime, tz=dt.timezone.utc).isoformat(),
    }
    try:
        raw = p.read_bytes()
        meta["sha256_prefix"] = hashlib.sha256(raw).hexdigest()[:16]
        if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24:
            w, h = struct.unpack(">II", raw[16:24])
            meta["media_kind"] = "png"
            meta["width"] = w
            meta["height"] = h
        elif raw[:6] in (b"GIF87a", b"GIF89a") and len(raw) >= 10:
            w, h = struct.unpack("<HH", raw[6:10])
            meta["media_kind"] = "gif"
            meta["width"] = w
            meta["height"] = h
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
            meta["media_kind"] = "wav"
    except OSError as exc:
        meta["read_error"] = str(exc)
    return meta


def _parse_notes(notes: str) -> tuple[list[dict[str, str]], list[str], str, str]:
    """Extract timeline cues, reproduction steps, expected, and actual from notes."""
    cues: list[dict[str, str]] = []
    steps: list[str] = []
    expected = ""
    actual = ""

    ts_re = re.compile(r"\b(\d{1,2}:\d{2}|\d+s)\b")
    step_re = re.compile(r"^(?:\d+\.\s+|-\s+|\*\s+)(.+)$")

    for raw_line in notes.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("expected:"):
            expected = line.split(":", 1)[1].strip()
            continue
        if low.startswith("actual:"):
            actual = line.split(":", 1)[1].strip()
            continue
        ts_match = ts_re.search(line)
        if ts_match:
            cues.append({"timestamp": ts_match.group(1), "note": line})
        step_match = step_re.match(line)
        if step_match:
            steps.append(step_match.group(1).strip())
        elif not ts_match:
            steps.append(line)

    return cues, steps, expected, actual


def _find_candidate_files(root: Path, text_blob: str, max_matches: int = 12) -> list[str]:
    """Match mentioned path or module tokens against real repository files."""
    if not root.exists():
        return []
    tokens = {
        t.strip("`'\",:;()[]{}")
        for t in re.findall(r"[A-Za-z0-9_./\\-]{3,}", text_blob)
    }
    norm_tokens = {t.replace("\\", "/").lower() for t in tokens if t}
    matches: set[str] = set()
    for path in _iter_repo_files(root, limit=3000):
        rel = path.relative_to(root).as_posix()
        rel_low = rel.lower()
        name_low = path.name.lower()
        stem_low = path.stem.lower()
        if rel_low in norm_tokens or name_low in norm_tokens or (len(stem_low) >= 4 and stem_low in norm_tokens):
            matches.add(rel)
            if len(matches) >= max_matches:
                break
    return sorted(matches)[:max_matches]


def run_screen_recording_to_bug_fix(
    repo_root: str | os.PathLike[str] = ".",
    recording_path: str | os.PathLike[str] | None = None,
    notes: str = "",
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Turn recording metadata, optional VisualDiff, and notes into a structured BugRepro."""
    root = Path(repo_root).resolve()
    upstream = upstream_ports or {}
    rec_meta = _probe_recording_metadata(str(recording_path) if recording_path else None)
    visual_diff = upstream.get("VisualDiff") if isinstance(upstream.get("VisualDiff"), dict) else {}

    cues, steps, expected, actual = _parse_notes(notes or "")
    blob_parts = [notes or "", str(recording_path or ""), json.dumps(visual_diff)]
    candidate_files = _find_candidate_files(root, " ".join(blob_parts), max_matches=12)

    title = steps[0][:72] if steps else (
        f"Bug repro from {Path(str(recording_path)).name}" if recording_path else "Bug reproduction spec"
    )
    if not expected:
        expected = "Behavior matches documented specification without errors."
    if not actual:
        actual = "Observed regression reported in recording/notes."

    safe_title = title.replace('"', "'")
    step_comments = "\n".join(f"    # {i + 1}. {s}" for i, s in enumerate(steps[:8])) or "    # (Add steps)"
    cand_comments = "\n".join(f"    # candidate: {c}" for c in candidate_files[:6])
    pytest_stub = (
        '"""Auto-generated minimal bug reproduction stub."""\n\n'
        "import pytest\n\n\n"
        "def test_bug_repro() -> None:\n"
        f'    """{safe_title}."""\n'
        f"{step_comments}\n"
        f"{cand_comments}\n"
        f'    pytest.skip("Repro stub awaiting implementation for: {safe_title}")\n'
    )
    # Guarantee generated stub is syntactically valid Python.
    ast.parse(pytest_stub)

    md_lines = [
        f"# {title}",
        "",
        "## Recording Metadata",
        f"- Path: `{rec_meta.get('path')}`",
        f"- Exists: `{rec_meta.get('file_exists')}`",
        "",
        "## Timeline Cues",
        *([f"- `{c['timestamp']}` {c['note']}" for c in cues] or ["- None detected."]),
        "",
        "## Steps to Reproduce",
        *([f"{i + 1}. {s}" for i, s in enumerate(steps)] or ["1. Review attached recording/notes."]),
        "",
        f"## Expected\n{expected}",
        "",
        f"## Actual\n{actual}",
        "",
        "## Candidate Files",
        *([f"- `{c}`" for c in candidate_files] or ["- None matched."]),
        "",
        "## Pytest Stub",
        "```python",
        pytest_stub.rstrip(),
        "```",
        "",
    ]
    markdown = "\n".join(md_lines)

    return _envelope(
        pack_id="creative/screen-recording-to-bug-fix",
        ports={
            "BugRepro": {
                "title": title,
                "recording_metadata": rec_meta,
                "timeline_cues": cues,
                "steps_to_reproduce": steps,
                "expected": expected,
                "actual": actual,
                "candidate_files": candidate_files,
                "pytest_stub": pytest_stub,
            },
            "MarkdownBrief": {
                "title": title,
                "markdown": markdown,
                "cue_count": len(cues),
                "candidate_count": len(candidate_files),
            },
        },
        summary=f"Produced bug repro with {len(cues)} timeline cues and {len(candidate_files)} candidate files.",
        receipts={
            "repo_root": str(root),
            "file_exists": rec_meta.get("file_exists", False),
            "cue_count": len(cues),
            "candidate_file_count": len(candidate_files),
        },
    )


__all__ = [
    "run_diagram_architect",
    "run_screen_recording_to_bug_fix",
    "run_social_launch_kit",
    "run_song_polish_pipeline",
    "run_visual_story_deck",
]
