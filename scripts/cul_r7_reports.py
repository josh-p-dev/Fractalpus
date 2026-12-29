"""Static, self-contained, XSS-escaped Dad-Proof reports for Fractalpus Ghost Hands v3.0.0 R7.

Pure Python 3.10+ stdlib only. Zero ``sys.path`` mutations, zero external CSS/JS/font/image
assets, zero ``<script>`` tags, and zero external LLM/Astra/Codex calls.
"""

from __future__ import annotations

import hashlib
import html
import importlib.util
import inspect
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

SCHEMA_VERSION = "fractalpus.ghost_hands.r7_report.v1"

ALLOWED_LINK_SCHEMES = frozenset({"http", "https"})
SUPPORTED_FRAME_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
DESKTOP_VIEWPORT = {"name": "desktop", "width": 1280, "height": 720}
MOBILE_VIEWPORT = {"name": "mobile", "width": 390, "height": 844}

REQUIRED_SECTIONS = (
    "Summary",
    "What Looks Great",
    "Issues to Fix",
    "Sources & Proof",
)

PRIOR_ART_DOSSIER_SCHEMA_VERSION = "fractalpus.prior_art_pyramid.v1"
PRIOR_ART_PYRAMID_TIERS = (
    "primary_papers",
    "reference_implementations",
    "lab_blogs_and_docs",
    "community_and_web",
)
UNTRUSTED_WEB_CONTENT_START = "[UNTRUSTED_WEB_CONTENT]"
UNTRUSTED_WEB_CONTENT_END = "[/UNTRUSTED_WEB_CONTENT]"

_UNTRUSTED_OPEN_RE = re.compile(re.escape(UNTRUSTED_WEB_CONTENT_START), re.IGNORECASE)
_UNTRUSTED_CLOSE_RE = re.compile(re.escape(UNTRUSTED_WEB_CONTENT_END), re.IGNORECASE)
_ARXIV_NEW_ID_RE = re.compile(r"(?<!\d)(\d{4}\.\d{4,5}(?:v\d+)?)(?!\d)", re.IGNORECASE)
_ARXIV_OLD_ID_RE = re.compile(r"([a-z\-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)", re.IGNORECASE)
_RFC_ID_RE = re.compile(r"\brfc[\s\-_]*(\d{3,5})\b", re.IGNORECASE)

_VALID_HONESTY_STATUSES = frozenset(
    {
        "live_verified",
        "live_verified_scout_fallback_jev",
        "unit_verified",
    }
)
_PAPER_SOURCE_KINDS = frozenset({"arxiv", "paper", "rfc", "preprint"})
_IMPL_SOURCE_KINDS = frozenset({"github", "repo", "code", "package"})
_LAB_DOCS_SOURCE_KINDS = frozenset({"lab_blog", "docs", "documentation", "blog"})
_PAPER_HOST_SUFFIXES = (
    "arxiv.org",
    "rfc-editor.org",
    "datatracker.ietf.org",
    "openreview.net",
    "aclanthology.org",
    "dl.acm.org",
    "ieeexplore.ieee.org",
    "semanticscholar.org",
    "papers.nips.cc",
    "proceedings.neurips.cc",
    "proceedings.mlr.press",
    "biorxiv.org",
    "medrxiv.org",
    "doi.org",
)
_IMPL_HOST_SUFFIXES = (
    "github.com",
    "gitlab.com",
    "pypi.org",
    "crates.io",
    "npmjs.com",
)
_LAB_DOCS_HOST_SUFFIXES = (
    "deepmind.google",
    "openai.com",
    "anthropic.com",
    "research.google",
    "ai.meta.com",
    "readthedocs.io",
)
_GITHUB_RESERVED_SEGMENTS = frozenset(
    {
        "orgs",
        "topics",
        "explore",
        "features",
        "settings",
        "search",
        "marketplace",
        "sponsors",
        "about",
        "pricing",
        "login",
        "signup",
        "collections",
        "events",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _get_sibling_loader() -> ModuleType:
    """Load sibling ``_sibling_loader`` cleanly under ``PYTHONPATH=""`` without mutating ``sys.path``."""
    try:
        import scripts._sibling_loader as loader_mod  # type: ignore[import-not-found]
        return loader_mod
    except ImportError:
        try:
            import _sibling_loader as loader_mod  # type: ignore[import-not-found,no-redef]
            return loader_mod
        except ImportError:
            loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
            loader_spec = importlib.util.spec_from_file_location("_sibling_loader", loader_path)
            if loader_spec is None or loader_spec.loader is None:
                raise ImportError(f"Could not load _sibling_loader from {loader_path}")
            loader_mod = importlib.util.module_from_spec(loader_spec)
            loader_spec.loader.exec_module(loader_mod)
            return loader_mod


def _load_url_guard() -> ModuleType:
    """Lazy-load sibling ``cul_url_guard`` without mutating ``sys.path``."""
    loader = _get_sibling_loader()
    return loader.load_sibling_module("cul_url_guard", base_dir=Path(__file__).resolve().parent)


def _safe_http_url(raw_url: str | None) -> str | None:
    """Return stripped URL only when its scheme is strictly http or https."""
    if not raw_url:
        return None
    candidate = str(raw_url).strip()
    if not candidate:
        return None
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_LINK_SCHEMES or not parsed.netloc:
        return None
    return candidate


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _format_value(value: Any, *, default: str = "n/a") -> str:
    if value is None or value == "":
        return default
    return str(value)


def _normalize_issue(item: Mapping[str, Any] | str) -> dict[str, str]:
    if isinstance(item, Mapping):
        return {
            "title": str(item.get("title") or item.get("summary") or "Issue"),
            "severity": str(item.get("severity") or "info").lower(),
            "detail": str(item.get("detail") or item.get("message") or item.get("reason") or ""),
            "fix_hint": str(item.get("fix_hint") or item.get("hint") or item.get("action") or ""),
        }
    text = str(item).strip()
    return {
        "title": text or "Issue",
        "severity": "info",
        "detail": "",
        "fix_hint": "",
    }


def _normalize_source(item: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = dict(item)
    out["title"] = str(item.get("title") or item.get("label") or item.get("url") or item.get("path") or "Source")
    if "url" in item and item["url"] is not None:
        out["url"] = str(item["url"])
    if "path" in item and item["path"] is not None:
        out["path"] = str(item["path"])
    if "snippet" in item and item["snippet"] is not None:
        out["snippet"] = str(item["snippet"])
    return out


def _normalize_receipt(item: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a proof/receipt mapping to the canonical R7 receipt schema."""
    nested = item.get("jev_receipt") if isinstance(item.get("jev_receipt"), Mapping) else {}

    def _pick(key: str, fallback: Any = None) -> Any:
        val = item.get(key)
        if val is not None and val != "":
            return val
        nested_val = nested.get(key)
        if nested_val is not None and nested_val != "":
            return nested_val
        return fallback

    latency_raw = _pick("latency_ms", 0.0)
    try:
        latency_ms: float | int = float(latency_raw)
    except (TypeError, ValueError):
        latency_ms = 0.0

    cost_raw = _pick("cost_usd_est", 0.0)
    try:
        cost_usd_est = float(cost_raw)
    except (TypeError, ValueError):
        cost_usd_est = 0.0

    conf_raw = _pick("confidence", None)
    confidence: float | None
    if conf_raw is None or conf_raw == "":
        confidence = None
    else:
        try:
            confidence = float(conf_raw)
        except (TypeError, ValueError):
            confidence = None

    screenshot_sha = _pick("screenshot_sha256", None)
    if screenshot_sha is not None:
        screenshot_sha = str(screenshot_sha)

    return {
        "call_id": str(_pick("call_id", "local-synthetic")),
        "modality": str(_pick("modality", "text")),
        "input_sha256": str(_pick("input_sha256", "")),
        "latency_ms": latency_ms,
        "cost_usd_est": cost_usd_est,
        "parent_event_id": str(_pick("parent_event_id", "root")),
        "screenshot_sha256": screenshot_sha,
        "confidence": confidence,
        "timestamp_utc": str(_pick("timestamp_utc", _utc_now_iso())),
    }


def build_report_payload(
    *,
    workflow: str,
    title: str,
    summary: str,
    highlights: Sequence[str],
    issues: Sequence[Mapping[str, Any] | str],
    sources: Sequence[Mapping[str, Any]],
    receipts: Sequence[Mapping[str, Any]] = (),
    honesty_label: str = "unit_verified",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a normalized, schema-versioned R7 Dad-Proof report dictionary."""
    norm_issues = [_normalize_issue(item) for item in issues]
    norm_sources = [_normalize_source(item) for item in sources]
    norm_receipts = [_normalize_receipt(item) for item in receipts]

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "workflow": str(workflow),
        "title": str(title),
        "honesty_label": str(honesty_label),
        "summary": str(summary),
        "highlights": [str(h) for h in highlights],
        "issues": norm_issues,
        "sources": norm_sources,
        "receipts": norm_receipts,
        "metadata": dict(metadata) if metadata is not None else {},
    }


def render_markdown_report(report: Mapping[str, Any]) -> str:
    """Render a Dad-Proof Markdown report with all 4 required sections and proof fields."""
    title = str(report.get("title") or "R7 Report")
    workflow = str(report.get("workflow") or "unknown")
    honesty_label = str(report.get("honesty_label") or "unit_verified")
    generated_utc = str(report.get("generated_utc") or "")
    schema_version = str(report.get("schema_version") or SCHEMA_VERSION)
    summary = str(report.get("summary") or "No summary provided.")
    highlights = list(report.get("highlights") or ())
    issues = [_normalize_issue(i) for i in (report.get("issues") or ())]
    sources = list(report.get("sources") or ())
    receipts = [_normalize_receipt(r) for r in (report.get("receipts") or ())]

    lines: list[str] = [
        f"# {title}",
        "",
        f"- **Workflow:** `{workflow}`",
        f"- **Honesty Label:** `{honesty_label}`",
        f"- **Generated UTC:** `{generated_utc}`",
        f"- **Schema:** `{schema_version}`",
        "",
        "## Summary",
        "",
        summary,
        "",
        "## What Looks Great",
        "",
    ]

    if highlights:
        for item in highlights:
            lines.append(f"- {item}")
    else:
        lines.append("- No highlights recorded yet.")

    lines.extend(["", "## Issues to Fix", ""])
    if issues:
        for issue in issues:
            sev = issue["severity"].upper()
            line = f"- **[{sev}] {issue['title']}**"
            if issue["detail"]:
                line += f" — {issue['detail']}"
            lines.append(line)
            if issue["fix_hint"]:
                lines.append(f"  - Fix hint: {issue['fix_hint']}")
    else:
        lines.append("- No issues found.")

    lines.extend(["", "## Sources & Proof", ""])
    if sources:
        lines.append("### Sources")
        lines.append("")
        for src in sources:
            s_title = str(src.get("title") or src.get("url") or src.get("path") or "Source")
            raw_url = src.get("url")
            safe_url = _safe_http_url(str(raw_url) if raw_url is not None else None)
            if safe_url:
                lines.append(f"- [{s_title}]({safe_url})")
            elif raw_url:
                lines.append(f"- {s_title} (`{raw_url}` — non-http link blocked)")
            elif src.get("path"):
                lines.append(f"- {s_title} (`{src['path']}`)")
            else:
                lines.append(f"- {s_title}")
            if src.get("size_bytes") is not None:
                lines.append(f"  - size_bytes: `{src['size_bytes']}`")
            if src.get("screenshot_sha256"):
                lines.append(f"  - screenshot_sha256: `{src['screenshot_sha256']}`")
            if src.get("snippet"):
                lines.append(f"  - snippet: {src['snippet']}")
        lines.append("")

    if receipts:
        lines.append("### Verifiable Receipts")
        lines.append("")
        for r in receipts:
            lines.append(f"- **call_id:** `{r['call_id']}`")
            lines.append(f"  - modality: `{r['modality']}`")
            lines.append(f"  - input_sha256: `{_format_value(r['input_sha256'])}`")
            lines.append(f"  - latency_ms: `{r['latency_ms']}`")
            lines.append(f"  - cost_usd_est: `{r['cost_usd_est']}`")
            lines.append(f"  - parent_event_id: `{r['parent_event_id']}`")
            if r.get("screenshot_sha256"):
                lines.append(f"  - screenshot_sha256: `{r['screenshot_sha256']}`")
            lines.append(f"  - confidence: `{_format_value(r['confidence'])}`")
            lines.append(f"  - timestamp_utc: `{r['timestamp_utc']}`")
    elif not sources:
        lines.append("- No sources or receipts recorded.")

    lines.append("")
    return "\n".join(lines)


_HTML_STYLE = """
body {
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  line-height: 1.55;
  color: #182026;
  background: #f6f8fa;
  margin: 0;
  padding: 24px;
}
.container {
  max-width: 920px;
  margin: 0 auto;
  background: #ffffff;
  border: 1px solid #d0d7de;
  border-radius: 10px;
  padding: 28px 32px;
}
header {
  border-bottom: 1px solid #d8dee4;
  padding-bottom: 14px;
  margin-bottom: 20px;
}
h1 {
  margin: 0 0 8px 0;
  font-size: 1.65rem;
}
.meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 0.85rem;
  color: #4b5563;
}
.badge {
  display: inline-block;
  background: #eef2ff;
  color: #1e3a8a;
  border: 1px solid #c7d2fe;
  border-radius: 999px;
  padding: 2px 10px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.8rem;
}
h2 {
  font-size: 1.2rem;
  margin: 22px 0 10px 0;
  padding-bottom: 4px;
  border-bottom: 1px solid #e5e7eb;
}
ul {
  margin: 6px 0 12px 20px;
  padding: 0;
}
li {
  margin-bottom: 6px;
}
.card {
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
  padding: 12px 14px;
  margin-bottom: 10px;
}
.sev-error, .sev-high, .sev-critical {
  color: #991b1b;
  font-weight: 600;
}
.sev-warning, .sev-medium, .sev-warn {
  color: #92400e;
  font-weight: 600;
}
.sev-info, .sev-low {
  color: #1e40af;
  font-weight: 600;
}
code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.86em;
  background: #f1f5f9;
  padding: 1px 4px;
  border-radius: 4px;
  word-break: break-all;
}
.receipt-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 6px 14px;
  font-size: 0.88rem;
}
.muted {
  color: #6b7280;
}
a {
  color: #0969da;
  text-decoration: underline;
}
footer {
  margin-top: 24px;
  padding-top: 10px;
  border-top: 1px solid #e5e7eb;
  font-size: 0.8rem;
  color: #6b7280;
}
""".strip()


def render_html_report(report: Mapping[str, Any]) -> str:
    """Render a static, self-contained, XSS-escaped HTML report.

    All user and web strings are escaped with ``html.escape(..., quote=True)``.
    Only ``http`` and ``https`` URLs verified via ``urllib.parse.urlsplit`` are
    rendered as ``<a href="...">``; all other schemes are rendered as plain escaped text.
    Zero external stylesheets, scripts, fonts, images, or CDN requests.
    """
    title = _esc(report.get("title") or "R7 Report")
    workflow = _esc(report.get("workflow") or "unknown")
    honesty_label = _esc(report.get("honesty_label") or "unit_verified")
    generated_utc = _esc(report.get("generated_utc") or "")
    schema_version = _esc(report.get("schema_version") or SCHEMA_VERSION)
    summary = _esc(report.get("summary") or "No summary provided.")
    highlights = list(report.get("highlights") or ())
    issues = [_normalize_issue(i) for i in (report.get("issues") or ())]
    sources = list(report.get("sources") or ())
    receipts = [_normalize_receipt(r) for r in (report.get("receipts") or ())]

    highlights_html = (
        "<ul>" + "".join(f"<li>{_esc(item)}</li>" for item in highlights) + "</ul>"
        if highlights
        else '<p class="muted">No highlights recorded yet.</p>'
    )

    if issues:
        issue_items: list[str] = []
        for issue in issues:
            sev_raw = issue["severity"].lower()
            sev_cls = sev_raw if sev_raw in {"error", "high", "critical", "warning", "medium", "warn", "info", "low"} else "info"
            detail_html = f"<div>{_esc(issue['detail'])}</div>" if issue["detail"] else ""
            hint_html = f'<div class="muted">Fix hint: {_esc(issue["fix_hint"])}</div>' if issue["fix_hint"] else ""
            issue_items.append(
                f'<div class="card">'
                f'<div><span class="sev-{sev_cls}">[{_esc(sev_raw.upper())}]</span> '
                f'<strong>{_esc(issue["title"])}</strong></div>'
                f"{detail_html}{hint_html}"
                f"</div>"
            )
        issues_html = "".join(issue_items)
    else:
        issues_html = '<p class="muted">No issues found.</p>'

    source_cards: list[str] = []
    for src in sources:
        s_title = _esc(src.get("title") or src.get("url") or src.get("path") or "Source")
        raw_url = src.get("url")
        safe_url = _safe_http_url(str(raw_url) if raw_url is not None else None)
        if safe_url:
            link_html = f'<a href="{_esc(safe_url)}" rel="noopener noreferrer">{s_title}</a>'
        elif raw_url is not None and str(raw_url).strip():
            link_html = f'<span>{s_title} (blocked unsafe link: <code>{_esc(raw_url)}</code>)</span>'
        elif src.get("path"):
            link_html = f'<span>{s_title} (<code>{_esc(src["path"])}</code>)</span>'
        else:
            link_html = f"<span>{s_title}</span>"

        details: list[str] = []
        if src.get("size_bytes") is not None:
            details.append(f'<div><strong>size_bytes:</strong> <code>{_esc(src["size_bytes"])}</code></div>')
        if src.get("screenshot_sha256"):
            details.append(f'<div><strong>screenshot_sha256:</strong> <code>{_esc(src["screenshot_sha256"])}</code></div>')
        if src.get("snippet"):
            details.append(f'<div>{_esc(src["snippet"])}</div>')

        source_cards.append(f'<div class="card"><div>{link_html}</div>{"".join(details)}</div>')

    receipt_cards: list[str] = []
    for r in receipts:
        screenshot_html = (
            f'<div><strong>screenshot_sha256:</strong> <code>{_esc(r["screenshot_sha256"])}</code></div>'
            if r.get("screenshot_sha256")
            else ""
        )
        receipt_cards.append(
            '<div class="card"><div class="receipt-grid">'
            f'<div><strong>call_id:</strong> <code>{_esc(r["call_id"])}</code></div>'
            f'<div><strong>modality:</strong> <code>{_esc(r["modality"])}</code></div>'
            f'<div><strong>input_sha256:</strong> <code>{_esc(_format_value(r["input_sha256"]))}</code></div>'
            f'<div><strong>latency_ms:</strong> <code>{_esc(r["latency_ms"])}</code></div>'
            f'<div><strong>cost_usd_est:</strong> <code>{_esc(r["cost_usd_est"])}</code></div>'
            f'<div><strong>parent_event_id:</strong> <code>{_esc(r["parent_event_id"])}</code></div>'
            f"{screenshot_html}"
            f'<div><strong>confidence:</strong> <code>{_esc(_format_value(r["confidence"]))}</code></div>'
            f'<div><strong>timestamp_utc:</strong> <code>{_esc(r["timestamp_utc"])}</code></div>'
            "</div></div>"
        )

    proof_parts: list[str] = []
    if source_cards:
        proof_parts.append("<h3>Sources</h3>" + "".join(source_cards))
    if receipt_cards:
        proof_parts.append("<h3>Verifiable Receipts</h3>" + "".join(receipt_cards))
    proof_html = "".join(proof_parts) if proof_parts else '<p class="muted">No sources or receipts recorded.</p>'

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{title}</title>\n"
        f"<style>{_HTML_STYLE}</style>\n"
        "</head>\n"
        "<body>\n"
        '<main class="container">\n'
        "<header>\n"
        f"<h1>{title}</h1>\n"
        '<div class="meta">'
        f'<span class="badge">workflow: {workflow}</span>'
        f'<span class="badge">honesty: {honesty_label}</span>'
        f'<span class="badge">generated: {generated_utc}</span>'
        f'<span class="badge">schema: {schema_version}</span>'
        "</div>\n"
        "</header>\n"
        "<section>\n"
        "<h2>Summary</h2>\n"
        f"<p>{summary}</p>\n"
        "</section>\n"
        "<section>\n"
        "<h2>What Looks Great</h2>\n"
        f"{highlights_html}\n"
        "</section>\n"
        "<section>\n"
        "<h2>Issues to Fix</h2>\n"
        f"{issues_html}\n"
        "</section>\n"
        "<section>\n"
        "<h2>Sources &amp; Proof</h2>\n"
        f"{proof_html}\n"
        "</section>\n"
        "<footer>Static self-contained R7 report. No external assets or scripts.</footer>\n"
        "</main>\n"
        "</body>\n"
        "</html>\n"
    )


def write_report_bundle(report: Mapping[str, Any], out_path: str | Path) -> dict[str, str]:
    """Write report output matching ``out_path`` extension.

    - ``.html`` writes self-contained HTML plus sibling ``.proof.json`` with full payload.
    - ``.md`` / ``.markdown`` writes Markdown.
    - ``.json`` writes JSON.
    """
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    ext = target.suffix.lower()

    written: dict[str, str] = {}
    if ext == ".html":
        html_content = render_html_report(report)
        target.write_text(html_content, encoding="utf-8")
        proof_path = target.with_suffix(".proof.json")
        proof_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        written["html"] = str(target)
        written["json"] = str(proof_path)
    elif ext in {".md", ".markdown"}:
        md_content = render_markdown_report(report)
        target.write_text(md_content, encoding="utf-8")
        written["markdown"] = str(target)
    elif ext == ".json":
        target.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        written["json"] = str(target)
    else:
        raise ValueError(
            f"Unsupported report extension {ext!r} for {target}; expected .html, .md, .markdown, or .json"
        )
    return written


def build_review_ux_report(
    url: str,
    *,
    desktop: bool = True,
    mobile: bool = False,
    brief: str = "",
    mode: str = "auto",
) -> dict[str, Any]:
    """Build a Dad-Proof UX review report for a target URL."""
    url_guard = _load_url_guard()
    check = url_guard.validate_url(url)
    viewports: list[dict[str, Any]] = []
    if desktop:
        viewports.append(dict(DESKTOP_VIEWPORT))
    if mobile:
        viewports.append(dict(MOBILE_VIEWPORT))
    if not viewports:
        viewports.append(dict(DESKTOP_VIEWPORT))

    vp_names = [v["name"] for v in viewports]
    vp_desc = ", ".join(f"{v['name']} ({v['width']}x{v['height']})" for v in viewports)
    digest_input = json.dumps(
        {"url": url, "viewports": viewports, "brief": brief, "mode": mode},
        sort_keys=True,
    )
    input_sha256 = _sha256_text(digest_input)

    highlights: list[str] = []
    issues: list[dict[str, str]] = []
    sources: list[dict[str, Any]] = []
    metadata: dict[str, Any] = {
        "url": url,
        "safe_url": None,
        "viewports": viewports,
        "brief": brief,
        "mode": mode,
    }

    if not check.allowed:
        safe_url: str | None = None
        reason = str(check.reason or "BLOCKED_SSRF")
        detail = str(check.detail or "ssrf_blocked")
        issues.append(
            {
                "title": f"Target URL blocked ({reason})",
                "severity": "error",
                "detail": f"Blocked target URL {url!r}: {reason} ({detail})",
                "fix_hint": "Pass a valid public http:// or https:// URL; private, loopback, link-local, and non-http(s) URLs are blocked.",
            }
        )
        summary = f"UX review blocked target URL ({url!r}) with {reason} ({detail}) for viewports: {vp_desc}."
        sources.append(
            {
                "title": f"Blocked target URL ({reason}): {url}",
                "url": url,
                "snippet": f"Blocked: {reason} ({detail})",
            }
        )
        metadata["blocked_reason"] = reason
        metadata["blocked_detail"] = detail
    else:
        safe_url = _safe_http_url(check.normalized_url or url)
        metadata["safe_url"] = safe_url
        if safe_url is None:
            issues.append(
                {
                    "title": "Invalid URL scheme or host",
                    "severity": "error",
                    "detail": f"Expected an http:// or https:// URL, received: {url!r}",
                    "fix_hint": "Pass a valid http:// or https:// URL to review-ux.",
                }
            )
            summary = f"UX review could not validate target URL ({url!r}) for viewports: {vp_desc}."
            sources.append({"title": f"Invalid target URL: {url}", "url": url, "snippet": "Blocked non-http(s) URL."})
        else:
            highlights.append(f"Target URL validated for safe scheme: {safe_url}")
            highlights.append(f"Configured viewports: {vp_desc}")
            if brief:
                highlights.append(f"Review brief captured: {brief}")
            summary = (
                f"Prepared UX review plan in {mode!r} mode for {safe_url} covering {vp_desc}. "
                "No live browser screenshot was fetched in mock/offline mode."
            )
            if mode == "live":
                issues.append(
                    {
                        "title": "Live UX capture not executed in offline report builder",
                        "severity": "warning",
                        "detail": "No live browser frame capture was attached to this report.",
                        "fix_hint": "Run with culd/CDP capture hooks or attach frames via check-frames.",
                    }
                )
            sources.append(
                {
                    "title": f"UX review target ({', '.join(vp_names)})",
                    "url": safe_url,
                    "snippet": brief or f"Viewports: {vp_desc}",
                }
            )

    receipts = [
        {
            "call_id": f"review-ux-{input_sha256[:12]}",
            "modality": "text",
            "input_sha256": input_sha256,
            "latency_ms": 0.0,
            "cost_usd_est": 0.0,
            "parent_event_id": "r7.review_ux",
            "screenshot_sha256": None,
            "confidence": 1.0 if safe_url else 0.0,
            "timestamp_utc": _utc_now_iso(),
        }
    ]

    return build_report_payload(
        workflow="review-ux",
        title=f"UX Review: {safe_url or url}",
        summary=summary,
        highlights=highlights,
        issues=issues,
        sources=sources,
        receipts=receipts,
        honesty_label="unit_verified",
        metadata=metadata,
    )


def build_check_frames_report(
    frames_dir: str | Path,
    *,
    brief: str = "",
    mode: str = "auto",
) -> dict[str, Any]:
    """Read real frame files from ``frames_dir`` and compute verifiable SHA-256 digests."""
    directory = Path(frames_dir)
    highlights: list[str] = []
    issues: list[dict[str, str]] = []
    sources: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    now_iso = _utc_now_iso()

    if not directory.exists() or not directory.is_dir():
        issues.append(
            {
                "title": "Frames directory missing or invalid",
                "severity": "error",
                "detail": f"Directory not found: {directory}",
                "fix_hint": "Provide an existing directory containing .png, .jpg, .jpeg, or .webp frames.",
            }
        )
        input_sha = _sha256_text(f"{directory}|{brief}|{mode}")
        receipts.append(
            {
                "call_id": f"check-frames-missing-{input_sha[:10]}",
                "modality": "image",
                "input_sha256": input_sha,
                "latency_ms": 0.0,
                "cost_usd_est": 0.0,
                "parent_event_id": "r7.check_frames",
                "screenshot_sha256": None,
                "confidence": 0.0,
                "timestamp_utc": now_iso,
            }
        )
        return build_report_payload(
            workflow="check-frames",
            title=f"Frame Check: {directory.name or str(directory)}",
            summary=f"Could not inspect frames because directory does not exist: {directory}",
            highlights=highlights,
            issues=issues,
            sources=sources,
            receipts=receipts,
            honesty_label="unit_verified",
            metadata={"frames_dir": str(directory), "frame_count": 0, "brief": brief, "mode": mode},
        )

    frame_paths = sorted(
        (p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_FRAME_EXTENSIONS),
        key=lambda p: p.name.lower(),
    )

    if not frame_paths:
        issues.append(
            {
                "title": "No frame images found",
                "severity": "warning",
                "detail": f"No .png/.jpg/.jpeg/.webp files found in {directory}",
                "fix_hint": "Capture or copy frame images into the target directory and re-run check-frames.",
            }
        )
        input_sha = _sha256_text(f"{directory}|empty|{brief}|{mode}")
        receipts.append(
            {
                "call_id": f"check-frames-empty-{input_sha[:10]}",
                "modality": "image",
                "input_sha256": input_sha,
                "latency_ms": 0.0,
                "cost_usd_est": 0.0,
                "parent_event_id": "r7.check_frames",
                "screenshot_sha256": None,
                "confidence": 1.0,
                "timestamp_utc": now_iso,
            }
        )
        return build_report_payload(
            workflow="check-frames",
            title=f"Frame Check: {directory.name or str(directory)}",
            summary=f"Inspected {directory}, found 0 supported image frames.",
            highlights=highlights,
            issues=issues,
            sources=sources,
            receipts=receipts,
            honesty_label="unit_verified",
            metadata={"frames_dir": str(directory), "frame_count": 0, "brief": brief, "mode": mode},
        )

    total_bytes = 0
    for idx, frame_path in enumerate(frame_paths, start=1):
        data = frame_path.read_bytes()
        sha = _sha256_bytes(data)
        size_bytes = len(data)
        total_bytes += size_bytes
        sources.append(
            {
                "title": frame_path.name,
                "path": str(frame_path),
                "size_bytes": size_bytes,
                "screenshot_sha256": sha,
                "snippet": f"SHA-256 verified local frame ({size_bytes} bytes).",
            }
        )
        receipts.append(
            {
                "call_id": f"frame-{idx:03d}-{sha[:10]}",
                "modality": "image",
                "input_sha256": sha,
                "latency_ms": 0.0,
                "cost_usd_est": 0.0,
                "parent_event_id": "r7.check_frames",
                "screenshot_sha256": sha,
                "confidence": 1.0,
                "timestamp_utc": now_iso,
            }
        )

    highlights.append(f"Hashed {len(frame_paths)} frame file(s) ({total_bytes} total bytes) with SHA-256.")
    if brief:
        highlights.append(f"Check brief: {brief}")

    return build_report_payload(
        workflow="check-frames",
        title=f"Frame Check: {directory.name or str(directory)}",
        summary=f"Verified {len(frame_paths)} image frame(s) from {directory} ({total_bytes} bytes total).",
        highlights=highlights,
        issues=issues,
        sources=sources,
        receipts=receipts,
        honesty_label="unit_verified",
        metadata={
            "frames_dir": str(directory),
            "frame_count": len(frame_paths),
            "total_bytes": total_bytes,
            "brief": brief,
            "mode": mode,
        },
    )


def _inspect_compare_target(label: str, target: str) -> dict[str, Any]:
    safe_url = _safe_http_url(target)
    if safe_url is not None:
        digest = _sha256_text(safe_url)
        return {
            "label": label,
            "target": target,
            "kind": "url",
            "safe_url": safe_url,
            "exists": False,
            "size_bytes": None,
            "input_sha256": digest,
            "screenshot_sha256": None,
        }

    path = Path(target)
    if path.exists() and path.is_file():
        data = path.read_bytes()
        digest = _sha256_bytes(data)
        return {
            "label": label,
            "target": str(path),
            "kind": "file",
            "safe_url": None,
            "exists": True,
            "size_bytes": len(data),
            "input_sha256": digest,
            "screenshot_sha256": digest,
        }

    digest = _sha256_text(target)
    return {
        "label": label,
        "target": target,
        "kind": "missing_file",
        "safe_url": None,
        "exists": False,
        "size_bytes": None,
        "input_sha256": digest,
        "screenshot_sha256": None,
    }


def build_compare_report(
    target_a: str,
    target_b: str,
    *,
    brief: str = "",
    mode: str = "auto",
) -> dict[str, Any]:
    """Compare two local files (by real SHA-256) or URLs honestly."""
    info_a = _inspect_compare_target("A", target_a)
    info_b = _inspect_compare_target("B", target_b)
    now_iso = _utc_now_iso()

    highlights: list[str] = []
    issues: list[dict[str, str]] = []
    sources: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []

    for info in (info_a, info_b):
        src: dict[str, Any] = {
            "title": f"Target {info['label']}: {info['target']}",
            "snippet": f"kind={info['kind']}",
        }
        if info["kind"] == "url":
            src["url"] = info["safe_url"]
        else:
            src["path"] = info["target"]
        if info["size_bytes"] is not None:
            src["size_bytes"] = info["size_bytes"]
        if info["screenshot_sha256"] is not None:
            src["screenshot_sha256"] = info["screenshot_sha256"]
        sources.append(src)

        receipts.append(
            {
                "call_id": f"compare-{info['label'].lower()}-{info['input_sha256'][:10]}",
                "modality": "image" if info["kind"] == "file" else "text",
                "input_sha256": info["input_sha256"],
                "latency_ms": 0.0,
                "cost_usd_est": 0.0,
                "parent_event_id": "r7.compare",
                "screenshot_sha256": info["screenshot_sha256"],
                "confidence": 1.0 if info["kind"] != "missing_file" else 0.0,
                "timestamp_utc": now_iso,
            }
        )

        if info["kind"] == "missing_file":
            issues.append(
                {
                    "title": f"Target {info['label']} local file not found",
                    "severity": "error",
                    "detail": f"Path does not exist: {info['target']}",
                    "fix_hint": "Pass an existing local file path or a valid http(s) URL.",
                }
            )

    comparison_status = "inconclusive"
    if info_a["kind"] == "file" and info_b["kind"] == "file":
        if info_a["input_sha256"] == info_b["input_sha256"]:
            comparison_status = "byte_identical"
            highlights.append(
                f"Targets A and B are byte-identical (SHA-256 {info_a['input_sha256']}, {info_a['size_bytes']} bytes)."
            )
            summary = "Local file comparison shows Targets A and B are byte-identical."
        else:
            comparison_status = "different"
            issues.append(
                {
                    "title": "Targets A and B differ",
                    "severity": "warning",
                    "detail": (
                        f"A ({info_a['size_bytes']} bytes, {info_a['input_sha256'][:16]}...) != "
                        f"B ({info_b['size_bytes']} bytes, {info_b['input_sha256'][:16]}...)"
                    ),
                    "fix_hint": "Inspect both artifacts to verify whether the difference is intentional.",
                }
            )
            summary = "Local file comparison shows Targets A and B have different SHA-256 digests."
    elif info_a["kind"] == "url" and info_b["kind"] == "url":
        comparison_status = "url_targets_recorded"
        if info_a["safe_url"] == info_b["safe_url"]:
            highlights.append("Targets A and B point to the exact same URL.")
            summary = f"Recorded comparison for identical URL targets ({info_a['safe_url']})."
        else:
            highlights.append("Recorded two distinct http(s) URL targets for comparison.")
            summary = f"Recorded comparison plan for {info_a['safe_url']} vs {info_b['safe_url']} in {mode!r} mode."
    else:
        summary = f"Recorded comparison between {info_a['kind']} ({target_a}) and {info_b['kind']} ({target_b})."

    if brief:
        highlights.append(f"Comparison brief: {brief}")

    return build_report_payload(
        workflow="compare",
        title=f"Compare: {Path(target_a).name if info_a['kind'] == 'file' else target_a} vs {Path(target_b).name if info_b['kind'] == 'file' else target_b}",
        summary=summary,
        highlights=highlights,
        issues=issues,
        sources=sources,
        receipts=receipts,
        honesty_label="unit_verified",
        metadata={
            "comparison_status": comparison_status,
            "target_a": info_a,
            "target_b": info_b,
            "brief": brief,
            "mode": mode,
        },
    )


def _load_default_web_rag_runner() -> Callable[..., Mapping[str, Any]] | None:
    """Lazy-load sibling ``cul_web_rag.run_web_rag`` without mutating ``sys.path``."""
    try:
        loader = _get_sibling_loader()
    except Exception:
        return None
    try_load = getattr(loader, "try_load_sibling_module", None)
    if not callable(try_load):
        return None
    mod = try_load("cul_web_rag", base_dir=Path(__file__).resolve().parent)
    if mod is None:
        return None
    runner = getattr(mod, "run_web_rag", None)
    return runner if callable(runner) else None


def _invoke_web_rag_runner(
    runner: Callable[..., Mapping[str, Any]],
    *,
    topic: str,
    urls: list[str],
    max_tabs: int | None,
    mode: str,
    jev_live: bool | None,
) -> Mapping[str, Any]:
    sig = inspect.signature(runner)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    effective_max_tabs = None if max_tabs is None else max(1, int(max_tabs))

    candidate_kwargs: dict[str, Any] = {
        "urls": urls,
        "max_concurrency": effective_max_tabs,
        "scout_mode": mode,
        "jev_live": jev_live,
    }
    if "query" in params:
        candidate_kwargs["query"] = topic
    elif "topic" in params:
        candidate_kwargs["topic"] = topic
    elif accepts_var_kw:
        candidate_kwargs["query"] = topic

    filtered_kwargs = (
        candidate_kwargs
        if accepts_var_kw
        else {k: v for k, v in candidate_kwargs.items() if k in params}
    )
    return runner(**filtered_kwargs)


def build_digest_report(
    topic: str,
    urls: Sequence[str],
    *,
    max_tabs: int | None = None,
    mode: str = "auto",
    jev_live: bool | None = None,
    web_rag_runner: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a Dad-Proof multi-URL digest report backed by ``web_rag_runner`` or ``cul_web_rag``."""
    clean_urls = [str(u).strip() for u in urls if str(u).strip()]
    effective_max_tabs = None if max_tabs is None else max(1, int(max_tabs))
    max_tabs_label = "unbounded/live_ram_adaptive" if effective_max_tabs is None else str(effective_max_tabs)
    now_iso = _utc_now_iso()
    highlights: list[str] = []
    issues: list[dict[str, str]] = []
    sources: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    honesty_label = "unit_verified"

    if not clean_urls:
        issues.append(
            {
                "title": "No URLs provided for digest",
                "severity": "warning",
                "detail": f"Digest topic {topic!r} had an empty URL list.",
                "fix_hint": "Provide one or more http(s) URLs via --urls or --urls-file.",
            }
        )
        input_sha = _sha256_text(f"{topic}|empty|{mode}")
        receipts.append(
            {
                "call_id": f"digest-empty-{input_sha[:10]}",
                "modality": "text",
                "input_sha256": input_sha,
                "latency_ms": 0.0,
                "cost_usd_est": 0.0,
                "parent_event_id": "r7.digest",
                "screenshot_sha256": None,
                "confidence": 0.0,
                "timestamp_utc": now_iso,
            }
        )
        return build_report_payload(
            workflow="digest",
            title=f"Digest: {topic}",
            summary=f"No URLs were provided to digest for topic {topic!r}.",
            highlights=highlights,
            issues=issues,
            sources=sources,
            receipts=receipts,
            honesty_label="unit_verified",
            metadata={"topic": topic, "urls": [], "max_tabs": effective_max_tabs, "mode": mode, "jev_live": jev_live},
        )

    runner = web_rag_runner
    if runner is None and mode != "mock":
        runner = _load_default_web_rag_runner()

    runner_result: Mapping[str, Any] | None = None
    if runner is not None:
        try:
            runner_result = _invoke_web_rag_runner(
                runner,
                topic=topic,
                urls=clean_urls,
                max_tabs=effective_max_tabs,
                mode=mode,
                jev_live=jev_live,
            )
        except Exception as exc:
            issues.append(
                {
                    "title": "Web RAG runner failed",
                    "severity": "error",
                    "detail": f"{type(exc).__name__}: {exc}",
                    "fix_hint": "Verify runner configuration, network permissions, or retry in mock mode.",
                }
            )

    if runner_result is not None:
        returned_honesty = str(runner_result.get("honesty_label") or "unit_verified")
        honesty_label = "live_verified" if returned_honesty == "live_verified" else "unit_verified"

        evidence_items = list(
            runner_result.get("evidence")
            or runner_result.get("sources")
            or runner_result.get("items")
            or ()
        )
        for idx, item in enumerate(evidence_items, start=1):
            if not isinstance(item, Mapping):
                continue
            item_url = item.get("url")
            item_title = str(item.get("title") or item_url or f"Source {idx}")
            snippet = str(item.get("snippet") or item.get("summary") or item.get("excerpt") or "")
            src_entry: dict[str, Any] = {"title": item_title, "snippet": snippet}
            if item_url is not None:
                src_entry["url"] = str(item_url)
            if item.get("screenshot_sha256"):
                src_entry["screenshot_sha256"] = str(item["screenshot_sha256"])
            sources.append(src_entry)

            raw_receipt = item.get("jev_receipt")
            if isinstance(raw_receipt, Mapping):
                merged = dict(raw_receipt)
                if item.get("screenshot_sha256") and not merged.get("screenshot_sha256"):
                    merged["screenshot_sha256"] = item["screenshot_sha256"]
                receipts.append(merged)
            elif any(k in item for k in ("call_id", "input_sha256", "screenshot_sha256")):
                receipts.append(item)

        top_receipts = runner_result.get("receipts") or runner_result.get("jev_receipts") or ()
        for rec in top_receipts:
            if isinstance(rec, Mapping):
                receipts.append(rec)

        for err in runner_result.get("errors") or runner_result.get("issues") or ():
            issues.append(_normalize_issue(err))

        runner_summary = str(runner_result.get("summary") or "")
        summary = (
            runner_summary
            if runner_summary
            else f"Digested {len(sources)} source(s) across {len(clean_urls)} URL(s) for topic {topic!r}."
        )
        highlights.append(f"Collected {len(sources)} evidence item(s) for {topic!r} (max_tabs={max_tabs_label}).")
        if not receipts:
            input_sha = _sha256_text(json.dumps({"topic": topic, "urls": clean_urls}, sort_keys=True))
            receipts.append(
                {
                    "call_id": f"digest-{input_sha[:10]}",
                    "modality": "text",
                    "input_sha256": input_sha,
                    "latency_ms": 0.0,
                    "cost_usd_est": 0.0,
                    "parent_event_id": "r7.digest",
                    "screenshot_sha256": None,
                    "confidence": 1.0,
                    "timestamp_utc": now_iso,
                }
            )
    else:
        for idx, raw_url in enumerate(clean_urls, start=1):
            safe_url = _safe_http_url(raw_url)
            input_sha = _sha256_text(f"{topic}|{raw_url}|{mode}")
            sources.append(
                {
                    "title": f"Queued URL #{idx}",
                    "url": raw_url,
                    "snippet": "Mock/offline digest entry (no live fetch performed)."
                    if safe_url
                    else "Blocked non-http(s) URL.",
                }
            )
            if safe_url is None:
                issues.append(
                    {
                        "title": f"Blocked invalid URL #{idx}",
                        "severity": "warning",
                        "detail": f"URL does not use http/https scheme: {raw_url!r}",
                        "fix_hint": "Remove non-http(s) URLs before running a live digest.",
                    }
                )
            receipts.append(
                {
                    "call_id": f"digest-mock-{idx:03d}-{input_sha[:10]}",
                    "modality": "text",
                    "input_sha256": input_sha,
                    "latency_ms": 0.0,
                    "cost_usd_est": 0.0,
                    "parent_event_id": "r7.digest",
                    "screenshot_sha256": None,
                    "confidence": 1.0 if safe_url else 0.0,
                    "timestamp_utc": now_iso,
                }
            )
        highlights.append(f"Prepared {len(clean_urls)} URL(s) for topic {topic!r} (max_tabs={max_tabs_label}, mode={mode}).")
        summary = (
            f"Prepared offline digest for topic {topic!r} across {len(clean_urls)} URL(s). "
            "No live network fetch was performed."
        )

    return build_report_payload(
        workflow="digest",
        title=f"Digest: {topic}",
        summary=summary,
        highlights=highlights,
        issues=issues,
        sources=sources,
        receipts=receipts,
        honesty_label=honesty_label,
        metadata={
            "topic": topic,
            "urls": clean_urls,
            "max_tabs": effective_max_tabs,
            "mode": mode,
            "jev_live": jev_live,
        },
    )


def _neutralize_untrusted_fences(text: Any) -> str:
    """Neutralize embedded untrusted-content fence tags case-insensitively."""
    raw = "" if text is None else str(text)
    sanitized = _UNTRUSTED_OPEN_RE.sub("[UNTRUSTED_WEB_CONTENT_ESCAPED]", raw)
    sanitized = _UNTRUSTED_CLOSE_RE.sub("[/UNTRUSTED_WEB_CONTENT_ESCAPED]", sanitized)
    return sanitized


def _fence_untrusted_web_content(text: Any) -> str:
    """Wrap sanitized untrusted web content in canonical fence markers."""
    sanitized = _neutralize_untrusted_fences(text).strip()
    return f"{UNTRUSTED_WEB_CONTENT_START}\n{sanitized}\n{UNTRUSTED_WEB_CONTENT_END}"


def _host_matches(host: str, suffixes: tuple[str, ...]) -> bool:
    clean = host.lower().strip(".")
    if not clean:
        return False
    return any(clean == suffix or clean.endswith(f".{suffix}") for suffix in suffixes)


def _normalize_honesty_status(value: Any, *, default: str = "unit_verified") -> str:
    candidate = str(value or "").strip().lower()
    if candidate in _VALID_HONESTY_STATUSES:
        return candidate
    fallback = default if default in _VALID_HONESTY_STATUSES else "unit_verified"
    return fallback


def _extract_arxiv_id(url: str, title: str) -> str | None:
    for text in (url, title):
        match = _ARXIV_NEW_ID_RE.search(text)
        if match:
            return f"arXiv:{match.group(1)}"
        old_match = _ARXIV_OLD_ID_RE.search(text)
        if old_match:
            return f"arXiv:{old_match.group(1)}"
    return None


def _extract_rfc_id(url: str, title: str) -> str | None:
    for text in (url, title):
        match = _RFC_ID_RE.search(text)
        if match:
            return f"RFC {match.group(1)}"
    return None


def _extract_github_repo(path: str) -> str | None:
    parts = [segment for segment in path.split("/") if segment]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if owner.lower() in _GITHUB_RESERVED_SEGMENTS:
        return None
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        return None
    return f"{owner}/{repo}"


def _classify_prior_art_item(
    *,
    url: str,
    title: str,
    raw_source_kind: str,
    explicit_citation_id: str,
) -> tuple[str, str, str]:
    """Return ``(pyramid_tier, source_kind, citation_id)`` for one evidence item."""
    kind_in = raw_source_kind.strip().lower()
    host = ""
    path = ""
    if url:
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").lower()
            path = parsed.path or ""
        except ValueError:
            host = ""
            path = ""
    path_lower = path.lower()

    is_arxiv_host = _host_matches(host, ("arxiv.org",))
    is_rfc_host = _host_matches(host, ("rfc-editor.org", "datatracker.ietf.org"))
    is_github_host = _host_matches(host, ("github.com",))

    # Tier classification: explicit source_kind first, then host/path heuristics.
    if kind_in in _PAPER_SOURCE_KINDS:
        tier = "primary_papers"
        source_kind = kind_in
    elif kind_in in _IMPL_SOURCE_KINDS:
        tier = "reference_implementations"
        source_kind = kind_in
    elif kind_in in _LAB_DOCS_SOURCE_KINDS:
        tier = "lab_blogs_and_docs"
        source_kind = kind_in
    elif is_arxiv_host:
        tier = "primary_papers"
        source_kind = "arxiv"
    elif is_rfc_host or "/rfc/rfc" in path_lower:
        tier = "primary_papers"
        source_kind = "rfc"
    elif _host_matches(host, _PAPER_HOST_SUFFIXES):
        tier = "primary_papers"
        source_kind = "paper"
    elif is_github_host:
        tier = "reference_implementations"
        source_kind = "github"
    elif _host_matches(host, _IMPL_HOST_SUFFIXES):
        tier = "reference_implementations"
        source_kind = "package" if _host_matches(host, ("pypi.org", "crates.io", "npmjs.com")) else "repo"
    elif (
        host.startswith("docs.")
        or _host_matches(host, _LAB_DOCS_HOST_SUFFIXES)
        or "/docs/" in path_lower
        or path_lower.endswith("/docs")
        or "/blog/" in path_lower
        or path_lower.endswith("/blog")
    ):
        tier = "lab_blogs_and_docs"
        if "/docs/" in path_lower or path_lower.endswith("/docs") or host.startswith("docs.") or _host_matches(host, ("readthedocs.io",)):
            source_kind = "docs"
        else:
            source_kind = "lab_blog"
    else:
        tier = "community_and_web"
        source_kind = kind_in or "web"

    citation_id = explicit_citation_id.strip()
    if not citation_id:
        if source_kind == "arxiv" or is_arxiv_host:
            citation_id = _extract_arxiv_id(url, title) or ""
        elif source_kind == "rfc" or is_rfc_host or "/rfc/rfc" in path_lower:
            citation_id = _extract_rfc_id(url, title) or ""
        elif source_kind == "github" or is_github_host:
            citation_id = _extract_github_repo(path) or ""

        if not citation_id and tier == "primary_papers":
            citation_id = _extract_arxiv_id(url, title) or _extract_rfc_id(url, title) or ""
        if not citation_id:
            if host and path and path != "/":
                citation_id = f"{host}{path[:64]}"
            elif host:
                citation_id = host
            else:
                citation_id = f"src-{_sha256_text(url or title)[:12]}"

    return tier, source_kind, citation_id


def _distill_core_mechanism(snippet: str, title: str, citation_id: str) -> str:
    clean_snippet = " ".join(snippet.split())
    if clean_snippet:
        if len(clean_snippet) <= 240:
            return clean_snippet
        return clean_snippet[:237].rstrip() + "..."
    return f"Mechanism documented in {title} ({citation_id})."


def _to_finite_float(value: Any, *, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _format_scoring_engine_note(jev_mode: str, scoring_engine: str) -> str:
    if scoring_engine == "hosted_jev_1.16.0" or jev_mode == "live":
        return f"`{scoring_engine}` (hosted `jev-1.16.0` API)"
    if scoring_engine == "local_bm25_tfidf_fallback" or jev_mode == "fallback":
        return f"`{scoring_engine}` (hosted `jev-1.16.0` API unavailable/skipped; `$0` local deterministic BM25/TF-IDF fallback)"
    return f"`{scoring_engine}` (hosted `jev-1.16.0` API with `$0` local deterministic BM25/TF-IDF fallback)"


def build_prior_art_pyramid_dossier(
    query: str,
    evidence: Sequence[Mapping[str, Any]],
    *,
    honesty_label: str = "unit_verified",
    scout_mode: str = "auto",
    jev_mode: str = "fallback",
    scoring_engine: str = "local_bm25_tfidf_fallback",
    telemetry: Mapping[str, Any] | None = None,
    dedup_stats: Mapping[str, Any] | None = None,
    blocked_urls: Sequence[Mapping[str, Any]] = (),
    handoff_urls: Sequence[Mapping[str, Any]] = (),
    receipts: Sequence[Mapping[str, Any]] = (),
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a schema-versioned Prior-Art Pyramid dossier from scored evidence.

    Describes scoring transparently: hosted ``jev-1.16.0`` API when live, with
    ``$0`` local deterministic BM25/TF-IDF fallback otherwise.
    """
    clean_query = str(query or "").strip()
    dossier_honesty = _normalize_honesty_status(honesty_label, default="unit_verified")
    tier_rank = {tier: idx for idx, tier in enumerate(PRIOR_ART_PYRAMID_TIERS)}
    norm_entries: list[dict[str, Any]] = []

    for idx, raw_item in enumerate(evidence, start=1):
        if not isinstance(raw_item, Mapping):
            continue
        url = str(raw_item.get("url") or "").strip()
        final_url = str(raw_item.get("final_url") or url).strip()
        safe_url = _safe_http_url(final_url or url)
        if safe_url is None and url:
            safe_url = _safe_http_url(url)
        title = str(raw_item.get("title") or url or f"Source {idx}").strip()
        snippet = str(raw_item.get("snippet") or raw_item.get("summary") or raw_item.get("excerpt") or "").strip()
        category = str(raw_item.get("category") or "general").strip()

        raw_source_kind = str(raw_item.get("source_kind") or "")
        explicit_cid = str(raw_item.get("citation_id") or "")
        tier, source_kind, citation_id = _classify_prior_art_item(
            url=final_url or url,
            title=title,
            raw_source_kind=raw_source_kind,
            explicit_citation_id=explicit_cid,
        )

        content_sha = str(raw_item.get("content_sha256") or raw_item.get("content_hash") or "").strip()
        if not content_sha:
            content_sha = _sha256_text(f"{url}|{title}|{snippet}")

        score_raw = raw_item.get("relevance_score")
        if score_raw is None:
            score_raw = raw_item.get("score", 0.0)
        relevance_score = _to_finite_float(score_raw, default=0.0)

        item_scoring_engine = str(raw_item.get("scoring_engine") or scoring_engine)
        item_honesty = _normalize_honesty_status(
            raw_item.get("honesty_verification_status") or raw_item.get("honesty_label"),
            default=dossier_honesty,
        )

        explicit_mechanism = str(raw_item.get("core_mechanism") or "").strip()
        core_mechanism = explicit_mechanism or _distill_core_mechanism(snippet, title, citation_id)

        explicit_recomb = str(raw_item.get("box_a_z_recombination") or "").strip()
        box_a_z_recombination = explicit_recomb or (
            f"Combine {citation_id} ({tier}) mechanism with '{clean_query or category}' "
            f"to test a concrete cross-domain recombination hypothesis."
        )

        explicit_takeaway = str(raw_item.get("falsifiable_takeaway") or "").strip()
        falsifiable_takeaway = explicit_takeaway or (
            f"Run a controlled check verifying whether {citation_id} improves '{category}' "
            f"outcomes for '{clean_query or title}' against the current baseline."
        )

        norm_entries.append(
            {
                "citation": {
                    "title": title,
                    "url": url,
                    "safe_url": safe_url,
                    "final_url": final_url,
                    "source_kind": source_kind,
                    "citation_id": citation_id,
                    "pyramid_tier": tier,
                    "content_sha256": content_sha,
                },
                "core_mechanism": core_mechanism,
                "box_a_z_recombination": box_a_z_recombination,
                "falsifiable_takeaway": falsifiable_takeaway,
                "honesty_verification_status": item_honesty,
                "category": category,
                "relevance_score": relevance_score,
                "scoring_engine": item_scoring_engine,
                "untrusted_content": True,
            }
        )

    norm_entries.sort(
        key=lambda entry: (
            tier_rank.get(entry["citation"]["pyramid_tier"], len(PRIOR_ART_PYRAMID_TIERS)),
            -entry["relevance_score"],
        )
    )

    tiers: dict[str, list[dict[str, Any]]] = {tier: [] for tier in PRIOR_ART_PYRAMID_TIERS}
    for entry in norm_entries:
        tiers[entry["citation"]["pyramid_tier"]].append(entry)

    tier_counts = {tier: len(items) for tier, items in tiers.items()}
    norm_telemetry = dict(telemetry) if isinstance(telemetry, Mapping) else {}
    norm_dedup = dict(dedup_stats) if isinstance(dedup_stats, Mapping) else {}
    norm_blocked = [dict(item) if isinstance(item, Mapping) else {"url": str(item)} for item in blocked_urls]
    norm_handoff = [dict(item) if isinstance(item, Mapping) else {"url": str(item)} for item in handoff_urls]
    norm_receipts = [_normalize_receipt(item) for item in receipts if isinstance(item, Mapping)]

    return {
        "schema_version": PRIOR_ART_DOSSIER_SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "query": clean_query,
        "honesty_verification_status": dossier_honesty,
        "scout_mode": str(scout_mode),
        "jev_mode": str(jev_mode),
        "scoring_engine": str(scoring_engine),
        "pyramid_summary": {
            "tier_counts": tier_counts,
            "total_entries": len(norm_entries),
            "telemetry": norm_telemetry,
            "dedup_stats": norm_dedup,
        },
        "tiers": tiers,
        "entries": norm_entries,
        "blocked_urls": norm_blocked,
        "handoff_urls": norm_handoff,
        "receipts": norm_receipts,
        "metadata": dict(metadata) if isinstance(metadata, Mapping) else {},
    }


def _md_inline(value: Any) -> str:
    return _neutralize_untrusted_fences(value).replace("\r", " ").replace("\n", " ").strip()


def _format_citation_markdown(citation: Mapping[str, Any]) -> str:
    title = _md_inline(citation.get("title") or citation.get("url") or "Source")
    raw_url = citation.get("safe_url") or citation.get("final_url") or citation.get("url")
    safe_url = _safe_http_url(str(raw_url) if raw_url is not None else None)
    if safe_url:
        return f"[{title}]({_neutralize_untrusted_fences(safe_url)})"
    if raw_url:
        return f"{title} (`{_md_inline(raw_url)}` — unsafe link blocked)"
    return title


def render_prior_art_dossier_markdown(dossier: Mapping[str, Any]) -> str:
    """Render a Prior-Art Pyramid dossier as ``/research-plan``-ready Markdown."""
    query = _md_inline(dossier.get("query") or "Untitled Research Query")
    schema_version = _md_inline(dossier.get("schema_version") or PRIOR_ART_DOSSIER_SCHEMA_VERSION)
    generated_utc = _md_inline(dossier.get("generated_utc") or "")
    honesty_status = _md_inline(dossier.get("honesty_verification_status") or "unit_verified")
    scout_mode = _md_inline(dossier.get("scout_mode") or "auto")
    jev_mode = _md_inline(dossier.get("jev_mode") or "fallback")
    scoring_engine = _md_inline(dossier.get("scoring_engine") or "local_bm25_tfidf_fallback")

    summary = dossier.get("pyramid_summary") if isinstance(dossier.get("pyramid_summary"), Mapping) else {}
    tier_counts = summary.get("tier_counts") if isinstance(summary.get("tier_counts"), Mapping) else {}
    telemetry = summary.get("telemetry") if isinstance(summary.get("telemetry"), Mapping) else {}
    dedup_stats = summary.get("dedup_stats") if isinstance(summary.get("dedup_stats"), Mapping) else {}
    entries = list(dossier.get("entries") or ())
    total_entries = summary.get("total_entries", len(entries))
    blocked_urls = list(dossier.get("blocked_urls") or ())
    handoff_urls = list(dossier.get("handoff_urls") or ())
    receipts = [_normalize_receipt(r) for r in (dossier.get("receipts") or ()) if isinstance(r, Mapping)]

    lines: list[str] = [
        f"# Prior-Art Pyramid Dossier: {query}",
        "",
        f"- **Schema Version:** `{schema_version}`",
        f"- **Generated UTC:** `{generated_utc}`",
        f"- **Honesty Verification Status:** `{honesty_status}`",
        f"- **Scout Mode:** `{scout_mode}`",
        f"- **Jev Mode:** `{jev_mode}`",
        f"- **Scoring Engine:** {_format_scoring_engine_note(jev_mode, scoring_engine)}",
        f"- **Total Entries:** `{total_entries}`",
    ]

    if telemetry:
        parts = [f"{k}=`{_md_inline(v)}`" for k, v in telemetry.items()]
        lines.append("- **Telemetry:** " + ", ".join(parts))
    if dedup_stats:
        parts = [f"{k}=`{_md_inline(v)}`" for k, v in dedup_stats.items()]
        lines.append("- **Dedup Stats:** " + ", ".join(parts))

    lines.extend(
        [
            "",
            "## Pyramid Overview",
            "",
            "| Pyramid Tier | Count |",
            "| :--- | ---: |",
        ]
    )
    for tier in PRIOR_ART_PYRAMID_TIERS:
        count = tier_counts.get(tier, 0)
        lines.append(f"| `{tier}` | {count} |")

    lines.extend(["", "## Prior-Art Entries", ""])
    if entries:
        for idx, entry in enumerate(entries, start=1):
            if not isinstance(entry, Mapping):
                continue
            citation = entry.get("citation") if isinstance(entry.get("citation"), Mapping) else {}
            citation_md = _format_citation_markdown(citation)
            cid = _md_inline(citation.get("citation_id") or "")
            tier = _md_inline(citation.get("pyramid_tier") or "community_and_web")
            source_kind = _md_inline(citation.get("source_kind") or "web")
            sha256 = _md_inline(citation.get("content_sha256") or "")
            core_mechanism = _neutralize_untrusted_fences(entry.get("core_mechanism") or "").strip()
            recomb = _neutralize_untrusted_fences(entry.get("box_a_z_recombination") or "").strip()
            takeaway = _neutralize_untrusted_fences(entry.get("falsifiable_takeaway") or "").strip()
            item_honesty = _md_inline(entry.get("honesty_verification_status") or honesty_status)
            category = _md_inline(entry.get("category") or "general")
            score = _to_finite_float(entry.get("relevance_score"), default=0.0)
            entry_engine = _md_inline(entry.get("scoring_engine") or scoring_engine)

            body_lines = [
                f"- **Citation:** {citation_md} | id=`{cid}` | tier=`{tier}` | kind=`{source_kind}` | sha256=`{sha256}`",
                f"- **Core Mechanism:** {core_mechanism}",
                f"- **Box A+Z Recombination:** {recomb}",
                f"- **Falsifiable Takeaway:** {takeaway}",
                f"- **Honesty Verification Status:** `{item_honesty}`",
                f"- **Category / Relevance:** `{category}` | score=`{score:.3f}` | engine=`{entry_engine}`",
            ]
            fenced_block = _fence_untrusted_web_content("\n".join(body_lines))
            lines.append(f"### {idx}. {citation_md} (`{cid}`)")
            lines.append("")
            lines.append(fenced_block)
            lines.append("")
    else:
        lines.append("- No prior-art entries recorded.")
        lines.append("")

    if blocked_urls or handoff_urls:
        lines.extend(["## Blocked & Human-Handoff Sources", ""])
        for item in blocked_urls:
            if not isinstance(item, Mapping):
                lines.append(f"- **Blocked:** `{_md_inline(item)}`")
                continue
            b_url = _md_inline(item.get("url") or "unknown")
            b_reason = _md_inline(item.get("block_reason") or item.get("reason") or "BLOCKED")
            lines.append(f"- **Blocked (`{b_reason}`):** `{b_url}`")
        for item in handoff_urls:
            if not isinstance(item, Mapping):
                lines.append(f"- **Human Handoff (`HUMAN_HANDOFF_REQUIRED`):** `{_md_inline(item)}`")
                continue
            h_url = _md_inline(item.get("url") or "unknown")
            h_reason = _md_inline(
                item.get("reason")
                or (item.get("handoff") or {}).get("reason")
                or item.get("block_reason")
                or "HUMAN_HANDOFF_REQUIRED"
            )
            lines.append(f"- **Human Handoff (`HUMAN_HANDOFF_REQUIRED` / `{h_reason}`):** `{h_url}`")
        lines.append("")

    if receipts:
        lines.extend(["## Verifiable Receipts", ""])
        for r in receipts:
            lines.append(f"- **call_id:** `{_md_inline(r['call_id'])}`")
            lines.append(f"  - modality: `{_md_inline(r['modality'])}`")
            lines.append(f"  - input_sha256: `{_md_inline(_format_value(r['input_sha256']))}`")
            lines.append(f"  - latency_ms: `{r['latency_ms']}`")
            lines.append(f"  - cost_usd_est: `{r['cost_usd_est']}`")
            lines.append(f"  - parent_event_id: `{_md_inline(r['parent_event_id'])}`")
            if r.get("screenshot_sha256"):
                lines.append(f"  - screenshot_sha256: `{_md_inline(r['screenshot_sha256'])}`")
            lines.append(f"  - confidence: `{_format_value(r['confidence'])}`")
            lines.append(f"  - timestamp_utc: `{_md_inline(r['timestamp_utc'])}`")
        lines.append("")

    return "\n".join(lines)


def _dossier_to_r7_report(dossier: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a Prior-Art Pyramid dossier into an R7 Dad-Proof report payload."""
    query = str(dossier.get("query") or "Prior-Art Pyramid Dossier")
    honesty_status = _normalize_honesty_status(dossier.get("honesty_verification_status"), default="unit_verified")
    summary_obj = dossier.get("pyramid_summary") if isinstance(dossier.get("pyramid_summary"), Mapping) else {}
    tier_counts = summary_obj.get("tier_counts") if isinstance(summary_obj.get("tier_counts"), Mapping) else {}
    entries = list(dossier.get("entries") or ())
    total_entries = summary_obj.get("total_entries", len(entries))
    blocked_urls = list(dossier.get("blocked_urls") or ())
    handoff_urls = list(dossier.get("handoff_urls") or ())
    receipts = list(dossier.get("receipts") or ())

    highlights = [
        f"{tier}: {tier_counts.get(tier, 0)} source(s)"
        for tier in PRIOR_ART_PYRAMID_TIERS
    ]
    issues: list[dict[str, str]] = []
    for item in blocked_urls:
        b_url = str(item.get("url") if isinstance(item, Mapping) else item)
        b_reason = str(item.get("block_reason") or item.get("reason") or "BLOCKED") if isinstance(item, Mapping) else "BLOCKED"
        issues.append(
            {
                "title": f"Blocked source ({b_reason})",
                "severity": "warning",
                "detail": b_url,
                "fix_hint": "Source failed URL/robots guardrails and was excluded.",
            }
        )
    for item in handoff_urls:
        h_url = str(item.get("url") if isinstance(item, Mapping) else item)
        h_reason = (
            str(item.get("reason") or item.get("block_reason") or "HUMAN_HANDOFF_REQUIRED")
            if isinstance(item, Mapping)
            else "HUMAN_HANDOFF_REQUIRED"
        )
        issues.append(
            {
                "title": f"Human handoff required ({h_reason})",
                "severity": "warning",
                "detail": h_url,
                "fix_hint": "Complete authentication or verification manually in a visible browser.",
            }
        )

    sources: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        citation = entry.get("citation") if isinstance(entry.get("citation"), Mapping) else {}
        src_entry: dict[str, Any] = {
            "title": str(citation.get("title") or citation.get("citation_id") or "Source"),
            "snippet": (
                f"[{citation.get('pyramid_tier', 'community_and_web')} | {citation.get('citation_id', '')}] "
                f"Mechanism: {entry.get('core_mechanism', '')} | "
                f"Recombination: {entry.get('box_a_z_recombination', '')} | "
                f"Takeaway: {entry.get('falsifiable_takeaway', '')} | "
                f"Honesty: {entry.get('honesty_verification_status', honesty_status)}"
            ),
        }
        raw_url = citation.get("safe_url") or citation.get("final_url") or citation.get("url")
        if raw_url:
            src_entry["url"] = str(raw_url)
        sources.append(src_entry)

    return build_report_payload(
        workflow="prior-art-dossier",
        title=f"Prior-Art Pyramid Dossier: {query}",
        summary=(
            f"Synthesized {total_entries} prior-art entry(ies) for {query!r} "
            f"(honesty={honesty_status}, scout_mode={dossier.get('scout_mode', 'mock')}, "
            f"jev_mode={dossier.get('jev_mode', 'fallback')}, "
            f"scoring_engine={dossier.get('scoring_engine', 'local_bm25_tfidf_fallback')})."
        ),
        highlights=highlights,
        issues=issues,
        sources=sources,
        receipts=receipts,
        honesty_label=honesty_status,
        metadata={"prior_art_dossier": dict(dossier)},
    )


def write_prior_art_dossier_bundle(dossier: Mapping[str, Any], out_path: str | Path) -> dict[str, str]:
    """Write a Prior-Art Pyramid dossier bundle to disk.

    - Directory or path without suffix -> ``prior_art_dossier.md`` + ``prior_art_dossier.json``.
    - ``.md`` / ``.markdown`` -> Markdown + sibling ``.json``.
    - ``.json`` -> JSON + sibling ``.md``.
    - ``.html`` -> self-contained XSS-escaped HTML + ``.proof.json`` + sibling ``.md``.
    """
    target = Path(out_path)
    md_content = render_prior_art_dossier_markdown(dossier)
    json_content = json.dumps(dossier, indent=2, sort_keys=True)

    if target.is_dir() or not target.suffix:
        target.mkdir(parents=True, exist_ok=True)
        md_path = target / "prior_art_dossier.md"
        json_path = target / "prior_art_dossier.json"
        md_path.write_text(md_content, encoding="utf-8")
        json_path.write_text(json_content, encoding="utf-8")
        return {"markdown": str(md_path), "json": str(json_path)}

    ext = target.suffix.lower()
    target.parent.mkdir(parents=True, exist_ok=True)

    if ext in {".md", ".markdown"}:
        json_path = target.with_suffix(".json")
        target.write_text(md_content, encoding="utf-8")
        json_path.write_text(json_content, encoding="utf-8")
        return {"markdown": str(target), "json": str(json_path)}

    if ext == ".json":
        md_path = target.with_suffix(".md")
        target.write_text(json_content, encoding="utf-8")
        md_path.write_text(md_content, encoding="utf-8")
        return {"json": str(target), "markdown": str(md_path)}

    if ext == ".html":
        report_payload = _dossier_to_r7_report(dossier)
        written = write_report_bundle(report_payload, target)
        md_path = target.with_suffix(".md")
        md_path.write_text(md_content, encoding="utf-8")
        written["markdown"] = str(md_path)
        return written

    raise ValueError(
        f"Unsupported dossier extension {ext!r} for {target}; expected directory, .md, .markdown, .json, or .html"
    )


__all__ = [
    "SCHEMA_VERSION",
    "REQUIRED_SECTIONS",
    "PRIOR_ART_DOSSIER_SCHEMA_VERSION",
    "PRIOR_ART_PYRAMID_TIERS",
    "UNTRUSTED_WEB_CONTENT_START",
    "UNTRUSTED_WEB_CONTENT_END",
    "build_report_payload",
    "render_markdown_report",
    "render_html_report",
    "write_report_bundle",
    "build_review_ux_report",
    "build_check_frames_report",
    "build_compare_report",
    "build_digest_report",
    "build_prior_art_pyramid_dossier",
    "render_prior_art_dossier_markdown",
    "write_prior_art_dossier_bundle",
]
