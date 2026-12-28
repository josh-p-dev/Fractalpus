"""Zero-ceremony Auto-CUL Visual PR Gate with optional Jev-1.16.0 vision reflex.

Detects changed visual/UI files (SVG, HTML, CSS, TSX/JSX/Vue/Svelte, README.md),
runs Tier-0 structural checks and optional VisualPrGate pair diffing, renders
Dual-Theme (Dark + Light) previews via a single headless Chromium instance (with
graceful deterministic raster fallback), checks DOM/clipping/contrast/blank-frame
invariants including light-mode dark-slab detection, and optionally calls live
``jev-1.16.0`` vision QA on 512x512 auto-padded PNGs with hash-chained receipt
verification and honest offline fallback.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import html as html_lib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable
import xml.etree.ElementTree as ET

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from fractalpus.cul.jev_vision_pyramid import (
    encode_png_rgb,
    load_png_rgb,
    pad_png_min_size,
)
from fractalpus.cul.visual_pr_gate import (
    VisualPrGate,
    check_svg_structural_invariants,
    diff_html_snapshots,
    rasterize_svg_to_rgb,
)
from fractalpus.jev_receipts import redact_error_summary, verify_receipt_chain

__all__ = [
    "UI_VISUAL_EXTENSIONS",
    "UI_VISUAL_BASENAMES",
    "DEFAULT_JEV_MODEL",
    "is_visual_file",
    "detect_changed_visual_files",
    "append_cul_outcome",
    "format_pr_comment_markdown",
    "run_auto_pr_visual_reflex",
    "main",
]

UI_VISUAL_EXTENSIONS: frozenset[str] = frozenset(
    {".svg", ".html", ".htm", ".css", ".tsx", ".jsx", ".vue", ".svelte"}
)
UI_VISUAL_BASENAMES: frozenset[str] = frozenset({"README.md"})
DEFAULT_JEV_MODEL: str = "jev-1.16.0"

_BLOCKING_SVG_EXACT: frozenset[str] = frozenset(
    {
        "empty_svg_document",
        "missing_viewBox_and_dimensions",
        "forbidden_script_tag",
        "blank_frame_no_drawable_elements",
    }
)
_BLOCKING_SVG_PREFIXES: tuple[str, ...] = (
    "invalid_xml:",
    "root_not_svg:",
    "malformed_viewBox:",
    "zero_or_negative_viewBox:",
    "non_numeric_viewBox:",
    "broken_asset_link:",
)
_NON_BLOCKING_SVG_WARNINGS: frozenset[str] = frozenset(
    {"missing_prefers_reduced_motion_for_animation"}
)
_BLOCKING_HTML_FINDINGS: frozenset[str] = frozenset(
    {"empty_candidate_dom", "unexpected_script_tag_added"}
)

_DARK_BG_HEX = "#0d1117"
_DARK_BG_RGB = (13, 17, 23)
_LIGHT_BG_HEX = "#ffffff"
_LIGHT_BG_RGB = (255, 255, 255)
_DEFAULT_VIEWPORT_W = 1280
_DEFAULT_VIEWPORT_H = 720
_MAX_VIEWPORT_W = 1920
_MAX_VIEWPORT_H = 1440
_LIGHT_SLAB_LUMA_THRESHOLD = 0.25
_JEV_SEVERE_DEFECT_THRESHOLD = 0.80
_JEV_MIN_SIDE_PX = 512

_SCRIPT_TAG_RE = re.compile(r"<script\b[^>]*>.*?</script\s*>", re.IGNORECASE | re.DOTALL)
_PREFERS_LIGHT_RE = re.compile(r"prefers-color-scheme\s*:\s*light", re.IGNORECASE)
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")

_DOM_INSPECT_JS = r"""(isSvg) => {
  const docEl = document.documentElement;
  const bodyEl = document.body;
  const clientW = docEl ? docEl.clientWidth : window.innerWidth;
  const scrollW = Math.max(docEl ? docEl.scrollWidth : 0, bodyEl ? bodyEl.scrollWidth : 0);
  const horizontalOverflowPx = Math.max(0, scrollW - clientW);
  const result = {
    clientWidth: clientW,
    scrollWidth: scrollW,
    horizontalOverflowPx: horizontalOverflowPx,
    rootWidth: 0,
    rootHeight: 0,
    svgBbox: null,
    clippedTexts: [],
    hasRenderableContent: false,
  };
  if (isSvg) {
    const svg = document.querySelector("svg");
    if (svg) {
      const r = svg.getBoundingClientRect();
      result.rootWidth = r.width;
      result.rootHeight = r.height;
      result.svgBbox = { x: r.x, y: r.y, width: r.width, height: r.height };
      result.hasRenderableContent = r.width > 0 && r.height > 0;
      const texts = Array.from(svg.querySelectorAll("text"));
      for (const t of texts) {
        const rawText = (t.textContent || "").trim();
        if (!rawText) continue;
        const cs = window.getComputedStyle(t);
        if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.01) {
          continue;
        }
        const tr = t.getBoundingClientRect();
        if (tr.width <= 0 && tr.height <= 0) continue;
        const overflowLeft = r.left - tr.left;
        const overflowRight = tr.right - r.right;
        const overflowTop = r.top - tr.top;
        const overflowBottom = tr.bottom - r.bottom;
        const maxOv = Math.max(overflowLeft, overflowRight, overflowTop, overflowBottom);
        if (maxOv > 2.0) {
          result.clippedTexts.push({
            text: rawText.slice(0, 64),
            overflowPx: Math.round(maxOv * 100) / 100,
          });
        }
      }
    }
  } else {
    const main = document.querySelector("#fp-preview-root") || document.body;
    if (main) {
      const r = main.getBoundingClientRect();
      result.rootWidth = r.width;
      result.rootHeight = r.height;
      result.hasRenderableContent = r.width > 0 && r.height > 0;
    }
  }
  return result;
}"""


def is_visual_file(path: str | Path) -> bool:
    """Return True when ``path`` matches a tracked visual/UI extension or basename."""
    p = Path(path)
    if p.name in UI_VISUAL_BASENAMES:
        return True
    return p.suffix.lower() in UI_VISUAL_EXTENSIONS


def _unquote_git_path(raw: str) -> str:
    """Decode git C-quoted path strings cleanly."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out = bytearray()
        i = 0
        n = len(inner)
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt in "01234567" and i + 3 < n and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                    out.append(int(inner[i + 1 : i + 4], 8))
                    i += 4
                    continue
                esc_map = {
                    "n": ord("\n"),
                    "t": ord("\t"),
                    "r": ord("\r"),
                    "b": ord("\b"),
                    "f": ord("\f"),
                    "\\": ord("\\"),
                    '"': ord('"'),
                }
                if nxt in esc_map:
                    out.append(esc_map[nxt])
                    i += 2
                    continue
            out.extend(ch.encode("utf-8"))
            i += 1
        return out.decode("utf-8", errors="replace")
    return s


def _split_porcelain_rename(path_field: str) -> str:
    """Extract the destination path from a porcelain rename/copy field."""
    if " -> " not in path_field:
        return _unquote_git_path(path_field)
    in_quotes = False
    escaped = False
    n = len(path_field)
    for i in range(n - 3):
        ch = path_field[i]
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if not in_quotes and path_field[i : i + 4] == " -> ":
            return _unquote_git_path(path_field[i + 4 :])
    return _unquote_git_path(path_field.split(" -> ")[-1])


def _normalize_repo_rel_posix(raw_path: str, repo_root: Path) -> str:
    """Normalize a path relative to ``repo_root`` using POSIX slashes."""
    cleaned = _unquote_git_path(raw_path)
    p = Path(cleaned)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(repo_root).as_posix()
        except ValueError:
            return p.as_posix()
    posix = cleaned.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    return posix


def _run_git(repo_root: Path, args: Sequence[str], *, binary: bool = False) -> subprocess.CompletedProcess[Any] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=not binary,
            encoding=None if binary else "utf-8",
            errors=None if binary else "replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_show_bytes(repo_root: Path, ref: str, rel_posix: str) -> bytes | None:
    """Return baseline file bytes from ``git show <ref>:<rel_posix>``, or None if absent."""
    res = _run_git(repo_root, ["show", f"{ref}:{rel_posix}"], binary=True)
    if res is None or res.returncode != 0:
        return None
    return bytes(res.stdout)


def detect_changed_visual_files(
    repo_root: str | Path,
    *,
    base_ref: str = "origin/main",
    head_ref: str = "HEAD",
    explicit_files: Sequence[str] | None = None,
) -> list[str]:
    """Detect changed visual/UI files relative to ``repo_root``.

    When ``explicit_files`` is provided (not None), normalizes relative to
    ``repo_root`` when inside it, filters by :func:`is_visual_file`, deduplicates,
    and sorts. Otherwise inspects git diffs between ``base_ref`` and ``head_ref``
    (plus uncommitted working-tree changes when ``head_ref`` is HEAD or WORKTREE),
    filtering to existing visual files under ``repo_root``.
    """
    root = Path(repo_root).resolve()
    if explicit_files is not None:
        normalized: set[str] = set()
        for item in explicit_files:
            rel = _normalize_repo_rel_posix(str(item), root)
            if rel and is_visual_file(rel):
                normalized.add(rel)
        return sorted(normalized)

    candidates: set[str] = set()

    # Committed diff between base_ref and head_ref
    diff_res = _run_git(root, ["diff", "--name-only", "--diff-filter=ACMR", f"{base_ref}...{head_ref}"])
    if diff_res is None or diff_res.returncode != 0:
        diff_res = _run_git(root, ["diff", "--name-only", "--diff-filter=ACMR", f"{base_ref}..{head_ref}"])
    if diff_res is not None and diff_res.returncode == 0:
        for line in diff_res.stdout.splitlines():
            if line.strip():
                candidates.add(_normalize_repo_rel_posix(line, root))

    # Union uncommitted working-tree changes when inspecting HEAD/WORKTREE
    if head_ref.strip().upper() in {"HEAD", "WORKTREE"}:
        wt_res = _run_git(root, ["diff", "--name-only", "--diff-filter=ACMR", base_ref])
        if wt_res is None or wt_res.returncode != 0:
            wt_res = _run_git(root, ["diff", "--name-only", "--diff-filter=ACMR"])
        if wt_res is not None and wt_res.returncode == 0:
            for line in wt_res.stdout.splitlines():
                if line.strip():
                    candidates.add(_normalize_repo_rel_posix(line, root))

        status_res = _run_git(root, ["status", "--porcelain"])
        if status_res is not None and status_res.returncode == 0:
            for line in status_res.stdout.splitlines():
                if len(line) < 4:
                    continue
                xy = line[:2]
                if "D" in xy and "R" not in xy and "C" not in xy:
                    continue
                if xy[1] == "D":
                    continue
                raw_field = line[3:]
                dest_path = _split_porcelain_rename(raw_field)
                if dest_path:
                    candidates.add(_normalize_repo_rel_posix(dest_path, root))

    visual_existing: list[str] = []
    for rel in sorted(candidates):
        if not rel or not is_visual_file(rel):
            continue
        target = root / rel
        if target.is_file():
            visual_existing.append(rel)
    return visual_existing


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.auto_pr_visual_reflex"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def append_cul_outcome(
    record: dict[str, Any],
    *,
    outcomes_path: str | Path = ".ops/cul_outcomes.jsonl",
) -> Path:
    """Safely append a JSONL CUL outcome record with cross-platform file locking."""
    target = Path(outcomes_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(lock_fd, "r+b") as lock_file:
        if os.name == "nt":
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                with open(target, "ab") as out_file:
                    out_file.write(payload)
                    out_file.flush()
                    os.fsync(out_file.fileno())
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                with open(target, "ab") as out_file:
                    out_file.write(payload)
                    out_file.flush()
                    os.fsync(out_file.fileno())
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    _emit_organ_decision_effect(
        action="append_cul_outcome",
        consumer_id="fractalpus.cul.outcomes_ledger",
        activation_mechanism="fractalpus.cul.auto_pr_visual_reflex:append_cul_outcome",
        before="outcome_record",
        after=f"appended:{target.name}",
        receipt_id=str(record.get("jev_call_id") or record.get("target") or "cul_outcome"),
        effective=True,
        ops_dir=None,
        detail={"filename": target.name, "verdict": str(record.get("verdict") or "")},
    )
    return target


def _classify_svg_findings(findings: Sequence[str]) -> tuple[list[str], list[str]]:
    blocking: list[str] = []
    warnings: list[str] = []
    for item in findings:
        if item in _BLOCKING_SVG_EXACT or item.startswith(_BLOCKING_SVG_PREFIXES):
            blocking.append(item)
        elif item in _NON_BLOCKING_SVG_WARNINGS:
            warnings.append(item)
        else:
            warnings.append(item)
    return blocking, warnings


def _extract_svg_viewport(svg_text: str) -> tuple[int, int]:
    """Compute viewport size from SVG viewBox/width/height with clean padding."""
    vb_w = float(_DEFAULT_VIEWPORT_W - 48)
    vb_h = float(_DEFAULT_VIEWPORT_H - 48)
    try:
        root = ET.fromstring(svg_text)
        vb = root.attrib.get("viewBox", "").strip()
        if vb:
            parts = vb.replace(",", " ").split()
            if len(parts) == 4:
                vb_w = float(parts[2])
                vb_h = float(parts[3])
        else:
            w_raw = re.sub(r"[^0-9.]", "", root.attrib.get("width", ""))
            h_raw = re.sub(r"[^0-9.]", "", root.attrib.get("height", ""))
            if w_raw and h_raw:
                vb_w = float(w_raw)
                vb_h = float(h_raw)
    except (ET.ParseError, ValueError):
        pass

    vw = max(_DEFAULT_VIEWPORT_W, min(_MAX_VIEWPORT_W, int(math.ceil(vb_w + 48))))
    vh = max(_DEFAULT_VIEWPORT_H, min(_MAX_VIEWPORT_H, int(math.ceil(vb_h + 48))))
    return vw, vh


def _build_svg_preview_html(svg_text: str, *, theme: str) -> str:
    bg = _DARK_BG_HEX if theme == "dark" else _LIGHT_BG_HEX
    fg = "#e6edf3" if theme == "dark" else "#1f2328"
    return (
        "<!doctype html>\n"
        f'<html lang="en" style="color-scheme:{theme};">\n'
        "<head><meta charset=\"utf-8\">"
        "<style>"
        f"html,body{{margin:0;padding:16px;background:{bg};color:{fg};box-sizing:border-box;"
        "display:flex;justify-content:center;align-items:flex-start;min-height:100vh;}}"
        "svg{display:block;max-width:100%;height:auto;}"
        "</style></head>\n"
        f"<body>\n{svg_text}\n</body></html>"
    )


def _build_readme_preview_html(
    md_text: str,
    *,
    file_dir: Path,
    repo_root: Path,
    theme: str,
) -> str:
    bg = _DARK_BG_HEX if theme == "dark" else _LIGHT_BG_HEX
    fg = "#e6edf3" if theme == "dark" else "#1f2328"
    card_bg = "#161b22" if theme == "dark" else "#f6f8fa"
    border = "#30363d" if theme == "dark" else "#d0d7de"

    def _replace_img(match: re.Match[str]) -> str:
        # match.group(1) and match.group(2) are already HTML-escaped by the caller.
        alt = match.group(1)
        parts = html_lib.unescape(match.group(2)).strip().split()
        if not parts:
            return f'<span class="missing-img">[missing image: {alt}]</span>'
        raw_src = parts[0]
        lower_src = raw_src.lower()
        if lower_src.startswith(("http://", "https://", "javascript:", "data:")):
            return f'<span class="ext-img">[image: {alt}]</span>'
        try:
            resolved = (file_dir / raw_src).resolve()
            resolved.relative_to(repo_root)
            if resolved.is_file():
                uri = html_lib.escape(resolved.as_uri(), quote=True)
                return f'<img alt="{alt}" src="{uri}" style="max-width:100%;height:auto;">'
        except (OSError, ValueError):
            pass
        return f'<span class="missing-img">[missing image: {alt}]</span>'

    lines_out: list[str] = []
    in_code = False
    for raw_line in md_text.splitlines():
        if raw_line.strip().startswith("```"):
            if in_code:
                lines_out.append("</code></pre>")
                in_code = False
            else:
                lines_out.append("<pre><code>")
                in_code = True
            continue
        if in_code:
            lines_out.append(html_lib.escape(raw_line))
            continue
        hm = _MD_HEADING_RE.match(raw_line)
        if hm:
            lvl = min(6, len(hm.group(1)))
            txt = html_lib.escape(hm.group(2))
            lines_out.append(f"<h{lvl}>{txt}</h{lvl}>")
            continue
        stripped = raw_line.strip()
        if not stripped:
            continue
        # Escape raw HTML first, then convert safe markdown image syntax
        escaped = html_lib.escape(raw_line)
        escaped = _MD_IMAGE_RE.sub(_replace_img, escaped)
        lines_out.append(f"<p>{escaped}</p>")
    if in_code:
        lines_out.append("</code></pre>")

    body = "\n".join(lines_out)
    return (
        "<!doctype html>\n"
        f'<html lang="en" style="color-scheme:{theme};">\n'
        "<head><meta charset=\"utf-8\">"
        "<style>"
        f"body{{margin:0;padding:24px;background:{bg};color:{fg};font-family:system-ui,sans-serif;line-height:1.5;}}"
        f"#fp-preview-root{{max-width:980px;margin:0 auto;padding:24px;background:{card_bg};border:1px solid {border};border-radius:8px;overflow-wrap:anywhere;}}"
        "pre{overflow-x:auto;padding:12px;border-radius:6px;background:rgba(127,127,127,0.12);}"
        "</style></head>\n"
        f'<body><main id="fp-preview-root">{body}</main></body></html>'
    )


def _build_source_preview_html(rel_posix: str, source_text: str, *, theme: str) -> str:
    bg = _DARK_BG_HEX if theme == "dark" else _LIGHT_BG_HEX
    fg = "#e6edf3" if theme == "dark" else "#1f2328"
    card_bg = "#161b22" if theme == "dark" else "#f6f8fa"
    border = "#30363d" if theme == "dark" else "#d0d7de"
    ext = Path(rel_posix).suffix.lower()

    swatches_html = ""
    if ext == ".css":
        seen: list[str] = []
        for match in _HEX_COLOR_RE.findall(source_text):
            low = match.lower()
            if low not in seen:
                seen.append(low)
            if len(seen) >= 16:
                break
        if seen:
            chips = "".join(
                f'<span style="display:inline-flex;align-items:center;gap:6px;padding:4px 8px;'
                f'border:1px solid {border};border-radius:4px;font-size:12px;">'
                f'<span style="width:14px;height:14px;background:{html_lib.escape(c, quote=True)};'
                f'border:1px solid {border};display:inline-block;"></span>'
                f"{html_lib.escape(c)}</span>"
                for c in seen
            )
            swatches_html = f'<div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:16px;">{chips}</div>'

    snippet = html_lib.escape("\n".join(source_text.splitlines()[:200]))
    title = html_lib.escape(rel_posix)
    return (
        "<!doctype html>\n"
        f'<html lang="en" style="color-scheme:{theme};">\n'
        "<head><meta charset=\"utf-8\">"
        "<style>"
        f"body{{margin:0;padding:24px;background:{bg};color:{fg};font-family:ui-monospace,SFMono-Regular,Menlo,monospace;}}"
        f"#fp-preview-root{{max-width:1100px;margin:0 auto;padding:20px;background:{card_bg};border:1px solid {border};border-radius:8px;}}"
        "pre{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;line-height:1.45;}"
        "</style></head>\n"
        f'<body><div id="fp-preview-root"><h2 style="margin:0 0 12px 0;font-size:16px;">{title}</h2>'
        f"{swatches_html}<pre><code>{snippet}</code></pre></div></body></html>"
    )


def _build_html_preview(html_text: str, *, theme: str) -> str:
    """Wrap or sanitize HTML for safe offline dual-theme preview (strips scripts)."""
    sanitized = _SCRIPT_TAG_RE.sub("", html_text)
    if "<html" in sanitized.lower():
        return sanitized
    bg = _DARK_BG_HEX if theme == "dark" else _LIGHT_BG_HEX
    fg = "#e6edf3" if theme == "dark" else "#1f2328"
    return (
        "<!doctype html>\n"
        f'<html lang="en" style="color-scheme:{theme};">\n'
        f'<head><meta charset="utf-8"><style>body{{margin:0;padding:16px;background:{bg};color:{fg};}}</style></head>\n'
        f'<body><div id="fp-preview-root">{sanitized}</div></body></html>'
    )


def _render_deterministic_fallback_png(
    rel_posix: str,
    text: str,
    *,
    theme: str,
    width: int = 512,
    height: int = 512,
) -> tuple[bytes, dict[str, Any]]:
    """Rasterize SVG assets deterministically when Playwright/Chromium is unavailable.

    Raises ``RuntimeError`` for non-SVG files rather than fabricating placeholder
    colored-stripe images.
    """
    del theme
    ext = Path(rel_posix).suffix.lower()
    if ext == ".svg":
        sw, sh, srgb = rasterize_svg_to_rgb(text, default_width=width, default_height=height)
        png_bytes = encode_png_rgb(sw, sh, srgb)
        dom_info = {
            "clientWidth": sw,
            "scrollWidth": sw,
            "horizontalOverflowPx": 0,
            "rootWidth": sw,
            "rootHeight": sh,
            "svgBbox": {"x": 0, "y": 0, "width": sw, "height": sh},
            "clippedTexts": [],
            "hasRenderableContent": sw > 0 and sh > 0,
        }
        return png_bytes, dom_info

    raise RuntimeError(f"non_svg_render_unavailable:{ext or 'unknown'}")


def _compute_luma_variance(png_bytes: bytes) -> tuple[float, int, int, bytes]:
    """Load PNG and return ``(luma_variance, width, height, rgb_bytes)``."""
    w, h, rgb = load_png_rgb(png_bytes)
    total_px = w * h
    if total_px <= 0:
        return 0.0, w, h, rgb
    step = max(1, total_px // 4096)
    samples: list[float] = []
    for px_idx in range(0, total_px, step):
        off = px_idx * 3
        r = rgb[off]
        g = rgb[off + 1]
        b = rgb[off + 2]
        samples.append((0.299 * r + 0.587 * g + 0.114 * b) / 255.0)
    mean = sum(samples) / len(samples)
    var = sum((s - mean) ** 2 for s in samples) / len(samples)
    return var, w, h, rgb


def _measure_border_luminance(
    width: int,
    height: int,
    rgb: bytes,
    bbox: dict[str, Any] | None,
) -> float:
    """Measure average corner/border luminance inside the rendered SVG region."""
    if bbox is not None:
        x0 = max(0, min(width - 1, int(round(float(bbox.get("x", 0))))))
        y0 = max(0, min(height - 1, int(round(float(bbox.get("y", 0))))))
        bw = max(1, int(round(float(bbox.get("width", width)))))
        bh = max(1, int(round(float(bbox.get("height", height)))))
        x1 = max(x0 + 1, min(width, x0 + bw)) - 1
        y1 = max(y0 + 1, min(height, y0 + bh)) - 1
    else:
        x0, y0, x1, y1 = 0, 0, max(0, width - 1), max(0, height - 1)

    inset_x = min(6, max(0, (x1 - x0) // 16))
    inset_y = min(6, max(0, (y1 - y0) // 16))
    lx = x0 + inset_x
    rx = x1 - inset_x
    ty = y0 + inset_y
    by = y1 - inset_y
    mx = (lx + rx) // 2
    my = (ty + by) // 2

    sample_points = [
        (lx, ty),
        (rx, ty),
        (lx, by),
        (rx, by),
        (mx, ty),
        (mx, by),
        (lx, my),
        (rx, my),
    ]
    lumas: list[float] = []
    for px, py in sample_points:
        off = (py * width + px) * 3
        if off + 2 < len(rgb):
            r, g, b = rgb[off], rgb[off + 1], rgb[off + 2]
            lumas.append((0.299 * r + 0.587 * g + 0.114 * b) / 255.0)
    return round(sum(lumas) / len(lumas), 4) if lumas else 1.0


class _DualThemeRenderer:
    """Reuses a single headless Chromium browser across all files and themes."""

    def __init__(self) -> None:
        self._pw: Any = None
        self._browser: Any = None
        self._failed = False
        self.fallback_reason: str | None = None
        self.backend: str = "playwright_chromium"

    def _ensure_browser(self) -> Any:
        if self._browser is not None:
            return self._browser
        if self._failed:
            return None
        try:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=True)
            return self._browser
        except Exception as exc:
            self._failed = True
            self.backend = "raster_fallback"
            self.fallback_reason = redact_error_summary(f"{type(exc).__name__}: {exc}")
            self.close()
            return None

    @staticmethod
    def _failed_render_dom(reason: str) -> dict[str, Any]:
        return {
            "clientWidth": 0,
            "scrollWidth": 0,
            "horizontalOverflowPx": 0,
            "rootWidth": 0,
            "rootHeight": 0,
            "svgBbox": None,
            "clippedTexts": [],
            "hasRenderableContent": False,
            "renderFailed": True,
            "renderError": reason,
        }

    def render(
        self,
        *,
        rel_posix: str,
        file_text: str,
        html: str,
        theme: str,
        viewport_w: int,
        viewport_h: int,
        is_svg: bool,
    ) -> tuple[bytes, dict[str, Any], str]:
        browser = self._ensure_browser()
        if browser is None:
            try:
                png_bytes, dom_info = _render_deterministic_fallback_png(
                    rel_posix, file_text, theme=theme
                )
                return png_bytes, dom_info, "raster_fallback"
            except Exception as fb_exc:
                reason = redact_error_summary(f"{type(fb_exc).__name__}: {fb_exc}")
                return b"", self._failed_render_dom(reason), "render_failed"

        context = None
        try:
            context = browser.new_context(
                viewport={"width": viewport_w, "height": viewport_h},
                color_scheme=theme,
                device_scale_factor=1,
            )
            page = context.new_page()
            # Block external network fetches so renders remain fast and offline-safe
            page.route(
                re.compile(r"^https?://", re.IGNORECASE),
                lambda route: route.abort(),
            )
            page.set_content(html, wait_until="load", timeout=15000)
            page.wait_for_timeout(80)
            dom_info = page.evaluate(_DOM_INSPECT_JS, is_svg)
            png_bytes = page.screenshot(full_page=False)
            return bytes(png_bytes), dict(dom_info), "playwright_chromium"
        except Exception as exc:
            self.fallback_reason = redact_error_summary(f"{type(exc).__name__}: {exc}")
            try:
                png_bytes, dom_info = _render_deterministic_fallback_png(
                    rel_posix, file_text, theme=theme
                )
                return png_bytes, dom_info, "raster_fallback"
            except Exception as fb_exc:
                reason = redact_error_summary(f"{type(fb_exc).__name__}: {fb_exc}")
                return b"", self._failed_render_dom(reason), "render_failed"
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass

    def close(self) -> None:
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None


def _extract_answer_map(decision: Any) -> dict[str, Any]:
    ans = getattr(decision, "answer", None)
    if isinstance(decision, Mapping) and ans is None:
        ans = decision.get("answer")
    if isinstance(ans, Mapping):
        inner = ans.get("answers")
        if isinstance(inner, Mapping):
            return dict(inner)
        if isinstance(inner, list):
            out: dict[str, Any] = {}
            for idx, item in enumerate(inner):
                if isinstance(item, Mapping):
                    out[str(item.get("id", idx))] = dict(item)
            return out
        return dict(ans)
    return {}


def _extract_noul_value(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return max(0.0, min(1.0, float(raw)))
    if isinstance(raw, Mapping):
        for key in ("noul", "probability", "score"):
            val = raw.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return max(0.0, min(1.0, float(val)))
    return None


def _extract_choice_value(raw: Any) -> str | None:
    if isinstance(raw, str):
        return raw.strip().lower()
    if isinstance(raw, Mapping):
        for key in ("choice", "answer", "label"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        probs = raw.get("probabilities")
        if isinstance(probs, Mapping) and probs:
            best_k = max(probs.items(), key=lambda kv: float(kv[1]))[0]
            return str(best_k).strip().lower()
    return None


def _run_jev_vision_for_file(
    *,
    rel_posix: str,
    dark_png: bytes,
    light_png: bytes,
    model: str,
    receipts_path: Path | None,
    ask_pack_fn: Callable[..., Any] | None,
) -> dict[str, Any]:
    dark_padded, dark_w, dark_h = pad_png_min_size(dark_png, min_side=_JEV_MIN_SIDE_PX)
    light_padded, light_w, light_h = pad_png_min_size(light_png, min_side=_JEV_MIN_SIDE_PX)

    assets = {
        "dark_png": {
            "type": "image",
            "format": "png",
            "data_base64": base64.b64encode(dark_padded).decode("ascii"),
        },
        "light_png": {
            "type": "image",
            "format": "png",
            "data_base64": base64.b64encode(light_padded).decode("ascii"),
        },
    }
    state = {
        "task": "auto_pr_visual_reflex",
        "file": rel_posix,
        "themes": ["dark", "light"],
        "dark_padded_dimensions": [dark_w, dark_h],
        "light_padded_dimensions": [light_w, light_h],
    }
    questions = [
        {
            "id": "text_legible",
            "type": "noul",
            "instructions": (
                f"Are text labels and visual elements legible in both dark_png and light_png renders of {rel_posix}?"
            ),
        },
        {
            "id": "clipping_or_overlap_defect",
            "type": "noul",
            "instructions": (
                f"Is there a severe clipping, text overflow, blank frame, or element overlap defect in dark_png or light_png of {rel_posix}?"
            ),
        },
        {
            "id": "theme_contrast_harmony",
            "type": "choice",
            "instructions": (
                f"Assess Dark/Light theme contrast harmony between dark_png and light_png for {rel_posix}."
            ),
            "criteria": {
                "good": "Both themes adapt cleanly with readable contrast and harmonious surfaces.",
                "acceptable": "Readable in both themes with minor contrast or border mismatch.",
                "poor": "Poor contrast, unreadable text, or jarring dark slab on white light-mode canvas.",
            },
        },
    ]

    caller = ask_pack_fn
    if caller is None:
        from fractalpus.jev_adapter import ask_pack as _default_ask_pack

        caller = _default_ask_pack

    t0 = time.perf_counter()
    try:
        decision = caller(
            state,
            questions,
            model=model,
            assets=assets,
            enable_images=True,
            caller_scope="fractalpus.cul.auto_pr_visual_reflex",
            capture_provenance="repo_static_asset",
            receipt_ledger_path=receipts_path,
            emit_receipt=True,
            timeout_s=20.0,
        )
    except Exception as exc:
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "jev_vision_live": False,
            "live_verified": False,
            "evidence_class": "local_deterministic",
            "status": "unavailable",
            "call_id": None,
            "answered_model": None,
            "latency_ms": elapsed_ms,
            "image_digests": [],
            "receipt_verified": False,
            "cost_usd_est": 0.0,
            "fallback_reason": redact_error_summary(f"{type(exc).__name__}: {exc}"),
            "answers": {},
            "blocking_findings": [],
            "warnings": [],
        }

    elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
    status = getattr(decision, "status", None)
    if status is None and isinstance(decision, Mapping):
        status = decision.get("status")
    status_str = str(status or "unavailable")

    receipt_verified = False
    if receipts_path is not None and receipts_path.is_file():
        try:
            receipt_verified = bool(verify_receipt_chain(receipts_path).get("ok"))
        except Exception:
            receipt_verified = False

    if status_str != "ok":
        raw_err = (
            getattr(decision, "http_error_summary", None)
            or getattr(decision, "fallback_reason", None)
            or getattr(decision, "error_code", None)
            or (decision.get("fallback_reason") if isinstance(decision, Mapping) else None)
            or f"jev_status_{status_str}"
        )
        return {
            "jev_vision_live": False,
            "live_verified": False,
            "evidence_class": "local_deterministic",
            "status": status_str,
            "call_id": getattr(decision, "call_id", None)
            if not isinstance(decision, Mapping)
            else decision.get("call_id"),
            "answered_model": getattr(decision, "answered_model", None)
            if not isinstance(decision, Mapping)
            else decision.get("answered_model"),
            "latency_ms": int(
                (getattr(decision, "latency_ms", None) if not isinstance(decision, Mapping) else decision.get("latency_ms"))
                or elapsed_ms
            ),
            "image_digests": [
                dict(d)
                for d in (
                    (getattr(decision, "image_digests", None) if not isinstance(decision, Mapping) else decision.get("image_digests"))
                    or ()
                )
            ],
            "receipt_verified": receipt_verified,
            "cost_usd_est": 0.0,
            "fallback_reason": redact_error_summary(str(raw_err)),
            "answers": {},
            "blocking_findings": [],
            "warnings": [],
        }

    answer_map = _extract_answer_map(decision)
    clipping_prob = _extract_noul_value(answer_map.get("clipping_or_overlap_defect"))
    legible_prob = _extract_noul_value(answer_map.get("text_legible"))
    contrast_choice = _extract_choice_value(answer_map.get("theme_contrast_harmony"))

    blocking: list[str] = []
    warnings: list[str] = []
    if clipping_prob is not None and clipping_prob >= _JEV_SEVERE_DEFECT_THRESHOLD:
        blocking.append(f"jev_severe_defect:clipping_or_overlap_defect={clipping_prob:.2f}")
    if contrast_choice == "poor":
        warnings.append("jev_poor_theme_contrast_harmony")

    raw_cost = (
        getattr(decision, "cost_usd_est", None)
        if not isinstance(decision, Mapping)
        else decision.get("cost_usd_est")
    )
    cost_est = float(raw_cost) if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) else 0.0

    return {
        "jev_vision_live": True,
        "live_verified": bool(receipts_path is None or receipt_verified),
        "evidence_class": "jev_vision_live",
        "status": "ok",
        "call_id": getattr(decision, "call_id", None)
        if not isinstance(decision, Mapping)
        else decision.get("call_id"),
        "answered_model": (
            getattr(decision, "answered_model", None)
            if not isinstance(decision, Mapping)
            else decision.get("answered_model")
        )
        or model,
        "latency_ms": int(
            (getattr(decision, "latency_ms", None) if not isinstance(decision, Mapping) else decision.get("latency_ms"))
            or elapsed_ms
        ),
        "image_digests": [
            dict(d)
            for d in (
                (getattr(decision, "image_digests", None) if not isinstance(decision, Mapping) else decision.get("image_digests"))
                or ()
            )
        ],
        "receipt_verified": receipt_verified,
        "cost_usd_est": round(cost_est, 8),
        "fallback_reason": None,
        "answers": {
            "text_legible": legible_prob,
            "clipping_or_overlap_defect": clipping_prob,
            "theme_contrast_harmony": contrast_choice,
        },
        "blocking_findings": blocking,
        "warnings": warnings,
    }


def _safe_file_stem(rel_posix: str) -> str:
    no_ext = str(Path(rel_posix).with_suffix("")).replace("\\", "/")
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", no_ext).strip("_")
    return cleaned or "visual_target"


def format_pr_comment_markdown(report: dict[str, Any]) -> str:
    """Format an Auto-CUL Visual PR Reflex report as GitHub PR comment Markdown."""
    verdict = str(report.get("verdict", "PASS")).upper()
    activated = bool(report.get("activated", False))
    evidence_class = str(report.get("evidence_class", "not_activated"))
    renderer = str(report.get("renderer", "none"))
    cost_usd = float(report.get("cost_usd", 0.0) or 0.0)
    jev_live = bool(report.get("jev_vision_live", False))
    live_verified = bool(report.get("live_verified", False))

    lines = [
        f"## Auto-CUL Visual PR Reflex — **{verdict}**",
        "",
        f"- **Activated:** `{activated}` ({report.get('reason', 'ok')})",
        f"- **Renderer:** `{renderer}`",
        f"- **Evidence Class:** `{evidence_class}` | **Jev Live:** `{jev_live}` | **Live Verified:** `{live_verified}`",
        f"- **Cost:** `${cost_usd:.6f}` | **Elapsed:** `{report.get('elapsed_ms', 0)} ms`",
    ]

    files = report.get("files") or []
    if not files:
        lines.extend(["", "_No visual/UI files changed — fast-path PASS._"])
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            "",
            "| File | Verdict | Tier-0 | Light Luma | Dark Slab | Jev | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for entry in files:
        fpath = entry.get("file", "?")
        fverdict = entry.get("verdict", "PASS")
        t0 = "PASS" if not entry.get("blocking_findings") else "BLOCK"
        light_luma = entry.get("light_canvas_luminance")
        luma_str = f"{light_luma:.3f}" if isinstance(light_luma, (int, float)) else "-"
        dark_slab = "WARN" if entry.get("light_mode_dark_slab_detected") else "no"
        jev_info = entry.get("jev") or {}
        if jev_info.get("jev_vision_live"):
            jev_str = f"`{jev_info.get('answered_model') or DEFAULT_JEV_MODEL}` (`{str(jev_info.get('call_id') or '')[:8]}`)"
        elif jev_info.get("fallback_reason"):
            jev_str = f"fallback ({jev_info.get('fallback_reason')})"
        else:
            jev_str = "local"
        notes = list(entry.get("blocking_findings") or []) + list(entry.get("warnings") or [])
        notes_str = "; ".join(str(n) for n in notes[:4]) if notes else "clean"
        notes_str = notes_str.replace("|", "\\|")
        lines.append(
            f"| `{fpath}` | **{fverdict}** | {t0} | {luma_str} | {dark_slab} | {jev_str} | {notes_str} |"
        )

    return "\n".join(lines) + "\n"


def _has_jev_credentials() -> bool:
    return bool(
        (os.environ.get("JEV_API_KEY") or "").strip()
        or (os.environ.get("TYPESAFE_API_KEY") or "").strip()
        or (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    )


def run_auto_pr_visual_reflex(
    *,
    repo_root: str | Path = ".",
    base_ref: str = "origin/main",
    head_ref: str = "HEAD",
    explicit_files: Sequence[str] | None = None,
    live: bool | None = None,
    offline: bool = False,
    screenshots_dir: str | Path | None = None,
    outcomes_path: str | Path | None = None,
    receipts_path: str | Path | None = None,
    model: str = DEFAULT_JEV_MODEL,
    strict: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the Auto-CUL Visual PR Gate and optional Jev-1.16.0 vision reflex."""
    t_start = time.perf_counter()
    root = Path(repo_root).resolve()
    ts_utc = datetime.now(timezone.utc).isoformat()
    effective_live = (
        False
        if offline
        else (
            bool(live)
            if live is not None
            else (_has_jev_credentials() or ask_pack_fn is not None)
        )
    )
    changed_files = detect_changed_visual_files(
        root,
        base_ref=base_ref,
        head_ref=head_ref,
        explicit_files=explicit_files,
    )

    if not changed_files:
        elapsed_ms = int(round((time.perf_counter() - t_start) * 1000))
        report: dict[str, Any] = {
            "schema_version": "1.0",
            "activated": False,
            "verdict": "PASS",
            "reason": "no_visual_files_changed",
            "base_ref": base_ref,
            "head_ref": head_ref,
            "files": [],
            "blocking_findings": [],
            "warnings": [],
            "cost_usd": 0.0,
            "live_verified": False,
            "jev_vision_live": False,
            "evidence_class": "not_activated",
            "renderer": "none",
            "strict": bool(strict),
            "elapsed_ms": elapsed_ms,
            "outcomes_path": str(outcomes_path) if outcomes_path is not None else None,
            "receipts_path": str(receipts_path) if receipts_path is not None else None,
            "timestamp_utc": ts_utc,
        }
        report["markdown_comment"] = format_pr_comment_markdown(report)
        _emit_organ_decision_effect(
            action="run_auto_pr_visual_reflex",
            consumer_id="fractalpus.cul.auto_pr_visual_reflex.pr_comment",
            activation_mechanism="fractalpus.cul.auto_pr_visual_reflex:run_auto_pr_visual_reflex",
            before="diff_check",
            after="no_visual_files",
            receipt_id=f"reflex:skip:{head_ref}",
            effective=False,
            ops_dir=None,
            detail={"verdict": "PASS", "files_count": 0},
        )
        return report

    shots_dir = Path(screenshots_dir) if screenshots_dir is not None else None
    if shots_dir is not None:
        shots_dir.mkdir(parents=True, exist_ok=True)
    eff_receipts_path = Path(receipts_path) if receipts_path is not None else None
    eff_outcomes_path = Path(outcomes_path) if outcomes_path is not None else None

    renderer = _DualThemeRenderer()
    file_reports: list[dict[str, Any]] = []
    all_blocking: list[str] = []
    all_warnings: list[str] = []
    total_cost_usd = 0.0
    any_jev_live = False
    any_render_failed = False
    all_live_verified = True if (effective_live and not offline) else False
    renderers_used: set[str] = set()

    try:
        for rel_posix in changed_files:
            f_start = time.perf_counter()
            file_path = root / rel_posix
            ext = Path(rel_posix).suffix.lower()
            is_svg = ext == ".svg"
            is_html = ext in {".html", ".htm"}
            is_readme = Path(rel_posix).name in UI_VISUAL_BASENAMES

            file_blocking: list[str] = []
            file_warnings: list[str] = []
            tier0_findings: list[str] = []
            vpg_summary: dict[str, Any] | None = None

            if not file_path.is_file():
                file_blocking.append(f"missing_file:{rel_posix}")
                file_entry: dict[str, Any] = {
                    "file": rel_posix,
                    "verdict": "BLOCK",
                    "blocking_findings": file_blocking,
                    "warnings": file_warnings,
                    "tier0_findings": file_blocking,
                    "renderer": "none",
                    "screenshots": {},
                    "dom": {},
                    "light_canvas_luminance": None,
                    "light_mode_dark_slab_detected": False,
                    "has_prefers_color_scheme_light": False,
                    "visual_pr_gate": None,
                    "jev": {
                        "jev_vision_live": False,
                        "live_verified": False,
                        "evidence_class": "local_deterministic",
                        "fallback_reason": "missing_file",
                    },
                }
                file_reports.append(file_entry)
                all_blocking.extend(f"{rel_posix}:{b}" for b in file_blocking)
                all_live_verified = False
                continue

            candidate_bytes = file_path.read_bytes()
            candidate_text = candidate_bytes.decode("utf-8", errors="replace")
            baseline_bytes = _git_show_bytes(root, base_ref, rel_posix)

            # Tier-0 structural checks
            if is_svg:
                _t0_ok, svg_findings = check_svg_structural_invariants(candidate_text)
                tier0_findings.extend(svg_findings)
                b_items, w_items = _classify_svg_findings(svg_findings)
                file_blocking.extend(b_items)
                file_warnings.extend(w_items)

                if baseline_bytes is not None and not b_items:
                    try:
                        receipt = VisualPrGate().verify_pair(
                            baseline_bytes,
                            candidate_bytes,
                            mode="headless_ci",
                            target_label=rel_posix,
                        )
                        vpg_summary = {
                            "verdict": receipt.verdict,
                            "tiles_total": receipt.tiles_total,
                            "tiles_pruned": receipt.tiles_pruned,
                            "prune_ratio": receipt.prune_ratio,
                            "mutated_tiles_count": len(receipt.mutated_tiles),
                            "tier0_passed": receipt.tier0_passed,
                            "tier0_findings": list(receipt.tier0_findings),
                        }
                    except Exception as exc:
                        vpg_summary = {
                            "error": redact_error_summary(f"{type(exc).__name__}: {exc}")
                        }
            elif is_html:
                if baseline_bytes is not None:
                    base_text = baseline_bytes.decode("utf-8", errors="replace")
                    _h_ok, h_findings = diff_html_snapshots(base_text, candidate_text)
                else:
                    _h_ok, h_findings = diff_html_snapshots(candidate_text, candidate_text)
                tier0_findings.extend(h_findings)
                for hf in h_findings:
                    if hf in _BLOCKING_HTML_FINDINGS:
                        file_blocking.append(hf)

            # Dual-theme HTML generation & viewport sizing
            if is_svg:
                vp_w, vp_h = _extract_svg_viewport(candidate_text)
                dark_html = _build_svg_preview_html(candidate_text, theme="dark")
                light_html = _build_svg_preview_html(candidate_text, theme="light")
            elif is_html:
                vp_w, vp_h = _DEFAULT_VIEWPORT_W, _DEFAULT_VIEWPORT_H
                dark_html = _build_html_preview(candidate_text, theme="dark")
                light_html = _build_html_preview(candidate_text, theme="light")
            elif is_readme:
                vp_w, vp_h = _DEFAULT_VIEWPORT_W, _DEFAULT_VIEWPORT_H
                dark_html = _build_readme_preview_html(
                    candidate_text, file_dir=file_path.parent, repo_root=root, theme="dark"
                )
                light_html = _build_readme_preview_html(
                    candidate_text, file_dir=file_path.parent, repo_root=root, theme="light"
                )
            else:
                vp_w, vp_h = _DEFAULT_VIEWPORT_W, _DEFAULT_VIEWPORT_H
                dark_html = _build_source_preview_html(rel_posix, candidate_text, theme="dark")
                light_html = _build_source_preview_html(rel_posix, candidate_text, theme="light")

            dark_png, dark_dom, dark_backend = renderer.render(
                rel_posix=rel_posix,
                file_text=candidate_text,
                html=dark_html,
                theme="dark",
                viewport_w=vp_w,
                viewport_h=vp_h,
                is_svg=is_svg,
            )
            light_png, light_dom, light_backend = renderer.render(
                rel_posix=rel_posix,
                file_text=candidate_text,
                html=light_html,
                theme="light",
                viewport_w=vp_w,
                viewport_h=vp_h,
                is_svg=is_svg,
            )
            renderers_used.add(dark_backend)
            renderers_used.add(light_backend)
            file_renderer = dark_backend if dark_backend == light_backend else f"{dark_backend}+{light_backend}"
            file_render_failed = (
                dark_backend == "render_failed"
                or light_backend == "render_failed"
                or bool(dark_dom.get("renderFailed"))
                or bool(light_dom.get("renderFailed"))
            )
            if file_render_failed:
                any_render_failed = True

            # Persist screenshots if requested
            shot_paths: dict[str, str] = {}
            if shots_dir is not None and dark_png and light_png:
                stem = _safe_file_stem(rel_posix)
                dark_path = shots_dir / f"{stem}_dark.png"
                light_path = shots_dir / f"{stem}_light.png"
                dark_path.write_bytes(dark_png)
                light_path.write_bytes(light_png)
                shot_paths["dark"] = str(dark_path)
                shot_paths["light"] = str(light_path)

            # DOM / Clipping / Contrast / Blank-frame assertions
            light_luma: float | None = None
            dark_slab_detected = False
            has_prefers_light = bool(_PREFERS_LIGHT_RE.search(candidate_text)) if is_svg else False

            for theme_name, png_bytes, dom_info in (
                ("dark", dark_png, dark_dom),
                ("light", light_png, light_dom),
            ):
                if dom_info.get("renderFailed") or not png_bytes:
                    err_reason = dom_info.get("renderError") or renderer.fallback_reason or "render_unavailable"
                    file_blocking.append(f"render_failed:{theme_name}:{err_reason}")
                    continue
                if float(dom_info.get("rootWidth", 0)) <= 0 or float(dom_info.get("rootHeight", 0)) <= 0:
                    file_blocking.append(f"zero_bounding_box:{theme_name}")
                ov_px = float(dom_info.get("horizontalOverflowPx", 0))
                if ov_px > 2.0:
                    file_blocking.append(f"horizontal_overflow:{theme_name}:{ov_px:.1f}px")
                for clipped in dom_info.get("clippedTexts") or []:
                    file_blocking.append(
                        f"clipped_svg_text:{theme_name}:{clipped.get('overflowPx', 0)}px"
                    )
                try:
                    var, lw, lh, lrgb = _compute_luma_variance(png_bytes)
                    if var <= 0.0:
                        file_blocking.append(f"blank_rendered_frame:{theme_name}")
                    if is_svg and theme_name == "light":
                        light_luma = _measure_border_luminance(
                            lw, lh, lrgb, dom_info.get("svgBbox")
                        )
                        is_banner = "banner" in Path(rel_posix).name.lower()
                        if not is_banner and light_luma < _LIGHT_SLAB_LUMA_THRESHOLD:
                            dark_slab_detected = True
                            file_warnings.append(
                                f"light_mode_dark_slab:luma={light_luma:.3f}:prefers_light={has_prefers_light}"
                            )
                except Exception as exc:
                    file_blocking.append(
                        f"png_decode_error:{theme_name}:{redact_error_summary(str(exc))}"
                    )

            # Optional live Jev-1.16.0 vision QA
            if file_render_failed:
                all_live_verified = False
                jev_result = {
                    "jev_vision_live": False,
                    "live_verified": False,
                    "evidence_class": "render_failed",
                    "status": "render_failed",
                    "call_id": None,
                    "answered_model": None,
                    "latency_ms": 0,
                    "image_digests": [],
                    "receipt_verified": False,
                    "cost_usd_est": 0.0,
                    "fallback_reason": "render_failed",
                    "answers": {},
                    "blocking_findings": [],
                    "warnings": [],
                }
            elif effective_live and not offline:
                jev_result = _run_jev_vision_for_file(
                    rel_posix=rel_posix,
                    dark_png=dark_png,
                    light_png=light_png,
                    model=model,
                    receipts_path=eff_receipts_path,
                    ask_pack_fn=ask_pack_fn,
                )
                total_cost_usd += float(jev_result.get("cost_usd_est", 0.0) or 0.0)
                file_blocking.extend(jev_result.get("blocking_findings") or [])
                file_warnings.extend(jev_result.get("warnings") or [])
                if jev_result.get("jev_vision_live"):
                    any_jev_live = True
                    if not jev_result.get("live_verified"):
                        all_live_verified = False
                else:
                    all_live_verified = False
                    fb = jev_result.get("fallback_reason") or "unavailable"
                    file_warnings.append(f"jev_live_fallback:{fb}")
            elif live is True and offline:
                all_live_verified = False
                file_warnings.append("jev_live_skipped_offline")
                jev_result = {
                    "jev_vision_live": False,
                    "live_verified": False,
                    "evidence_class": "local_deterministic",
                    "status": "offline",
                    "call_id": None,
                    "answered_model": None,
                    "latency_ms": 0,
                    "image_digests": [],
                    "receipt_verified": False,
                    "cost_usd_est": 0.0,
                    "fallback_reason": "offline_flag_enabled",
                    "answers": {},
                    "blocking_findings": [],
                    "warnings": [],
                }
            else:
                all_live_verified = False
                jev_result = {
                    "jev_vision_live": False,
                    "live_verified": False,
                    "evidence_class": "local_deterministic",
                    "status": "local_only",
                    "call_id": None,
                    "answered_model": None,
                    "latency_ms": 0,
                    "image_digests": [],
                    "receipt_verified": False,
                    "cost_usd_est": 0.0,
                    "fallback_reason": None,
                    "answers": {},
                    "blocking_findings": [],
                    "warnings": [],
                }

            file_verdict = (
                "BLOCK"
                if file_blocking
                else ("WARN" if file_warnings else "PASS")
            )
            file_elapsed_ms = int(round((time.perf_counter() - f_start) * 1000))

            if eff_outcomes_path is not None:
                for theme_name in ("dark", "light"):
                    outcome_row = {
                        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                        "command": "auto_pr_visual_reflex",
                        "backend": file_renderer,
                        "task_success": file_verdict != "BLOCK",
                        "action_latency_ms": file_elapsed_ms,
                        "dirty_rect_hit": False,
                        "preempted": False,
                        "abstained": False,
                        "budget_exhausted": False,
                        "tier": 3 if jev_result.get("jev_vision_live") else 0,
                        "assertion_id": f"auto_pr_visual_reflex:{theme_name}",
                        "target": rel_posix,
                        "zero_dollar_local": not bool(jev_result.get("jev_vision_live")),
                        "verdict": file_verdict,
                        "theme": theme_name,
                        "file": rel_posix,
                        "jev_call_id": jev_result.get("call_id"),
                    }
                    append_cul_outcome(outcome_row, outcomes_path=eff_outcomes_path)

            file_reports.append(
                {
                    "file": rel_posix,
                    "verdict": file_verdict,
                    "blocking_findings": file_blocking,
                    "warnings": file_warnings,
                    "tier0_findings": tier0_findings,
                    "renderer": file_renderer,
                    "render_failed": file_render_failed,
                    "screenshots": shot_paths,
                    "dom": {"dark": dark_dom, "light": light_dom},
                    "light_canvas_luminance": light_luma,
                    "light_mode_dark_slab_detected": dark_slab_detected,
                    "has_prefers_color_scheme_light": has_prefers_light,
                    "visual_pr_gate": vpg_summary,
                    "jev": jev_result,
                    "elapsed_ms": file_elapsed_ms,
                }
            )
            all_blocking.extend(f"{rel_posix}:{b}" for b in file_blocking)
            all_warnings.extend(f"{rel_posix}:{w}" for w in file_warnings)
    finally:
        renderer.close()

    overall_verdict = (
        "BLOCK"
        if all_blocking
        else ("WARN" if all_warnings else "PASS")
    )
    overall_renderer = (
        next(iter(renderers_used))
        if len(renderers_used) == 1
        else ("+".join(sorted(renderers_used)) if renderers_used else "none")
    )
    if any_jev_live and not any_render_failed:
        evidence_class = "jev_vision_live"
    elif any_render_failed:
        evidence_class = "render_failed"
    else:
        evidence_class = "local_deterministic"
    elapsed_ms = int(round((time.perf_counter() - t_start) * 1000))

    report = {
        "schema_version": "1.0",
        "activated": True,
        "verdict": overall_verdict,
        "reason": "visual_files_checked",
        "base_ref": base_ref,
        "head_ref": head_ref,
        "files": file_reports,
        "blocking_findings": all_blocking,
        "warnings": all_warnings,
        "cost_usd": round(total_cost_usd, 8),
        "live_verified": bool(any_jev_live and all_live_verified and not any_render_failed),
        "jev_vision_live": any_jev_live,
        "evidence_class": evidence_class,
        "renderer": overall_renderer,
        "render_failed": any_render_failed,
        "renderer_fallback_reason": renderer.fallback_reason,
        "strict": bool(strict),
        "elapsed_ms": elapsed_ms,
        "outcomes_path": str(eff_outcomes_path) if eff_outcomes_path is not None else None,
        "receipts_path": str(eff_receipts_path) if eff_receipts_path is not None else None,
        "timestamp_utc": ts_utc,
    }
    report["markdown_comment"] = format_pr_comment_markdown(report)
    _emit_organ_decision_effect(
        action="run_auto_pr_visual_reflex",
        consumer_id="fractalpus.cul.auto_pr_visual_reflex.pr_comment",
        activation_mechanism="fractalpus.cul.auto_pr_visual_reflex:run_auto_pr_visual_reflex",
        before=f"files:{len(changed_files)}",
        after=f"verdict:{overall_verdict}",
        receipt_id=f"reflex:{overall_verdict}:{len(changed_files)}",
        effective=not any_render_failed,
        ops_dir=None,
        detail={
            "verdict": overall_verdict,
            "files_count": len(changed_files),
            "blocking_count": len(all_blocking),
            "warnings_count": len(all_warnings),
            "jev_vision_live": bool(any_jev_live),
            "renderer": overall_renderer,
            "render_failed": any_render_failed,
        },
    )
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auto_pr_visual_reflex",
        description="Zero-ceremony Auto-CUL Visual PR Gate with optional Jev-1.16.0 vision reflex.",
    )
    parser.add_argument("--repo-root", default=".", help="Repository root path (default: .)")
    parser.add_argument("--base", default="origin/main", help="Git base ref (default: origin/main)")
    parser.add_argument("--head", default="HEAD", help="Git head ref (default: HEAD)")
    parser.add_argument("--files", nargs="*", default=None, help="Explicit file list to evaluate")
    parser.add_argument("--live", action="store_true", help="Enable live Jev vision QA")
    parser.add_argument("--offline", action="store_true", help="Force offline deterministic mode")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    parser.add_argument("--markdown-out", default=None, help="Write PR comment Markdown to path")
    parser.add_argument("--screenshots-dir", default=None, help="Directory to save dark/light PNGs")
    parser.add_argument("--outcomes-path", default=None, help="JSONL path for CUL outcome telemetry")
    parser.add_argument("--receipts-path", default=None, help="JSONL path for Jev receipt ledger")
    parser.add_argument("--model", default=DEFAULT_JEV_MODEL, help=f"Jev model (default: {DEFAULT_JEV_MODEL})")
    parser.add_argument("--strict", action="store_true", help="Return exit code 1 on WARN as well as BLOCK")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for Auto-CUL Visual PR Reflex."""
    args = _build_parser().parse_args(argv)
    report = run_auto_pr_visual_reflex(
        repo_root=args.repo_root,
        base_ref=args.base,
        head_ref=args.head,
        explicit_files=args.files,
        live=args.live,
        offline=args.offline,
        screenshots_dir=args.screenshots_dir,
        outcomes_path=args.outcomes_path,
        receipts_path=args.receipts_path,
        model=args.model,
        strict=args.strict,
    )

    if args.markdown_out:
        md_path = Path(args.markdown_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(str(report["markdown_comment"]), encoding="utf-8")

    if args.as_json:
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(str(report["markdown_comment"]))

    verdict = str(report.get("verdict", "PASS")).upper()
    if verdict == "BLOCK":
        return 1
    if args.strict and verdict == "WARN":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
