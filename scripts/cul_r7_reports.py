"""Static, self-contained, XSS-escaped Dad-Proof reports for Fractalpus CUL v3.0.0 R7.

Pure Python 3.10+ stdlib only. Zero ``sys.path`` mutations, zero external CSS/JS/font/image
assets, zero ``<script>`` tags, and zero external LLM/Astra/Codex calls.
"""

from __future__ import annotations

import hashlib
import html
import importlib.util
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

SCHEMA_VERSION = "fractalpus.cul.r7_report.v1"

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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_url_guard() -> ModuleType:
    """Lazy-load sibling ``cul_url_guard`` without mutating ``sys.path``."""
    try:
        from scripts._sibling_loader import load_sibling_module
    except ImportError:
        try:
            from _sibling_loader import load_sibling_module  # type: ignore[no-redef]
        except ImportError:
            _loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
            _loader_spec = importlib.util.spec_from_file_location("_sibling_loader", _loader_path)
            if _loader_spec is None or _loader_spec.loader is None:
                raise ImportError(f"Could not load _sibling_loader from {_loader_path}")
            _loader_mod = importlib.util.module_from_spec(_loader_spec)
            _loader_spec.loader.exec_module(_loader_mod)
            load_sibling_module = _loader_mod.load_sibling_module
    return load_sibling_module("cul_url_guard", base_dir=Path(__file__).resolve().parent)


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
    mode: str = "mock",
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
    mode: str = "mock",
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
    mode: str = "mock",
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
    try:
        from scripts._sibling_loader import try_load_sibling_module  # type: ignore[import-not-found]
    except Exception:
        return None
    mod = try_load_sibling_module("cul_web_rag", base_dir=Path(__file__).resolve().parent)
    if mod is None:
        return None
    runner = getattr(mod, "run_web_rag", None)
    return runner if callable(runner) else None


def _invoke_web_rag_runner(
    runner: Callable[..., Mapping[str, Any]],
    *,
    topic: str,
    urls: list[str],
    max_tabs: int,
    mode: str,
    jev_live: bool,
) -> Mapping[str, Any]:
    sig = inspect.signature(runner)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    candidate_kwargs: dict[str, Any] = {
        "urls": urls,
        "max_concurrency": max_tabs,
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
    max_tabs: int = 6,
    mode: str = "mock",
    jev_live: bool = False,
    web_rag_runner: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a Dad-Proof multi-URL digest report backed by ``web_rag_runner`` or ``cul_web_rag``."""
    clean_urls = [str(u).strip() for u in urls if str(u).strip()]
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
            metadata={"topic": topic, "urls": [], "max_tabs": max_tabs, "mode": mode, "jev_live": jev_live},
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
                max_tabs=max_tabs,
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
        highlights.append(f"Collected {len(sources)} evidence item(s) for {topic!r} (max_tabs={max_tabs}).")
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
        highlights.append(f"Prepared {len(clean_urls)} URL(s) for topic {topic!r} (max_tabs={max_tabs}, mode={mode}).")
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
            "max_tabs": max_tabs,
            "mode": mode,
            "jev_live": jev_live,
        },
    )


__all__ = [
    "SCHEMA_VERSION",
    "REQUIRED_SECTIONS",
    "build_report_payload",
    "render_markdown_report",
    "render_html_report",
    "write_report_bundle",
    "build_review_ux_report",
    "build_check_frames_report",
    "build_compare_report",
    "build_digest_report",
]
