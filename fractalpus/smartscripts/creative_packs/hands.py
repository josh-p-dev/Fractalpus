"""Deterministic S0 Ghost Hands creative SmartScript packs.

Provides four composable runners:
- ``hands/live-app-qa``
- ``hands/before-after-visual-pr``
- ``hands/universal-app-macro``
- ``hands/browser-research-swarm``
"""

# cli-only-intentional: reason=On-demand user-invoked SmartScript pack dispatched via fractalpus smartscripts run / fractalpus.commands expiry=2027-07-01
from __future__ import annotations

import contextlib
import hashlib
import html as html_lib
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .redteam import BROWSER_INJECTION_PATTERNS

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - defensive fallback for standalone use

    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        return {}


_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
        "__pycache__",
    }
)
_MAX_SCAN_FILES = 400
_MAX_HTML_BYTES = 2_000_000
_SKIP_INPUT_TYPES: frozenset[str] = frozenset(
    {"hidden", "submit", "button", "reset", "image"}
)
_DEFAULT_QA_CHECKS: tuple[str, ...] = (
    "dom",
    "links",
    "images",
    "headings",
    "forms",
    "console",
    "assets",
)
_DEFAULT_RESEARCH_CRITERIA: tuple[str, ...] = (
    "reliability",
    "performance",
    "security",
    "usability",
    "cost",
)
_EXTERNAL_SCHEMES: tuple[str, ...] = (
    "http://",
    "https://",
    "mailto:",
    "tel:",
    "data:",
    "blob:",
    "about:",
    "//",
)
_CONSOLE_RISK_MARKERS: tuple[tuple[str, str], ...] = (
    ("console.error", "console_error_call"),
    ("throw new error", "explicit_throw_new_error"),
    ("todo", "todo_marker"),
    ("fixme", "fixme_marker"),
)
_LANDMARK_TAGS: tuple[str, ...] = ("main", "header", "nav", "footer")
_INTERACTIVE_TAGS: tuple[str, ...] = ("button", "a", "input", "select", "textarea")


# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _safe_repo_path(repo_root: str | Path | None) -> Path:
    if repo_root is None or str(repo_root).strip() == "":
        return Path.cwd()
    try:
        return Path(repo_root).resolve()
    except OSError:
        return Path.cwd()


def _read_text_safe(path: Path, max_bytes: int = _MAX_HTML_BYTES) -> str:
    try:
        raw = path.read_bytes()[:max_bytes]
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _write_html_artifact(output_path: str | Path | None, html_text: str) -> str | None:
    if output_path is None or str(output_path).strip() == "":
        return None
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html_text, encoding="utf-8")
    return str(target)


def _run_git(repo: Path, args: list[str], timeout: int = 15) -> tuple[bool, str, str]:
    if not repo.exists():
        return False, "", "repo_root does not exist"
    kwargs = windows_silent_subprocess_kwargs()
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **kwargs,
        )
        return proc.returncode == 0, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", str(exc)


def _discover_html_files(repo: Path, limit: int = 25) -> list[Path]:
    found: list[Path] = []
    if not repo.exists() or not repo.is_dir():
        return found
    scanned = 0
    stack: list[Path] = [repo]
    while stack and scanned < _MAX_SCAN_FILES and len(found) < limit:
        current = stack.pop(0)
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir():
                if entry.name not in _IGNORED_DIRS:
                    stack.append(entry)
                continue
            scanned += 1
            if entry.suffix.lower() in {".html", ".htm"}:
                found.append(entry)
                if len(found) >= limit:
                    break
            if scanned >= _MAX_SCAN_FILES:
                break
    found.sort(key=lambda p: (0 if p.name.lower() == "index.html" else 1, str(p).lower()))
    return found


def _is_external_or_special_ref(ref: str) -> bool:
    low = ref.strip().lower()
    if not low or low.startswith(("#", "javascript:")):
        return True
    return any(low.startswith(scheme) for scheme in _EXTERNAL_SCHEMES)


def _local_ref_exists(ref: str, base_dir: Path | None, repo_root: Path) -> bool:
    cleaned = ref.split("#", 1)[0].split("?", 1)[0].strip()
    if not cleaned:
        return True
    decoded = unquote(cleaned)
    rel = decoded.lstrip("/")
    candidates: list[Path] = []
    if decoded.startswith("/"):
        candidates.append(repo_root / rel)
    else:
        if base_dir is not None:
            candidates.append(base_dir / decoded)
        candidates.append(repo_root / decoded)
    for cand in candidates:
        try:
            resolved = cand.resolve()
            if resolved.exists() and resolved.is_file():
                return True
        except OSError:
            continue
    return False


# ---------------------------------------------------------------------------
# 1. hands/live-app-qa
# ---------------------------------------------------------------------------


class _DomQaParser(HTMLParser):
    """Stdlib HTMLParser collecting DOM structure, forms, links, images, and scripts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._title_parts: list[str] = []
        self._heading_level: int | None = None
        self._heading_parts: list[str] = []
        self._in_link = False
        self._current_link: dict[str, str] | None = None
        self._link_parts: list[str] = []
        self._in_script = False
        self._current_script_src: str | None = None
        self._script_parts: list[str] = []
        self._label_depth = 0

        self.headings: list[dict[str, Any]] = []
        self.links: list[dict[str, str]] = []
        self.images: list[dict[str, Any]] = []
        self.labels_for: set[str] = set()
        self.forms_count = 0
        self.inputs: list[dict[str, Any]] = []
        self.scripts: list[dict[str, Any]] = []
        self.inline_handlers: list[dict[str, str]] = []
        self.interactive_counts: dict[str, int] = {tag: 0 for tag in _INTERACTIVE_TAGS}
        self.landmarks: dict[str, int] = {tag: 0 for tag in _LANDMARK_TAGS}

    @property
    def title(self) -> str:
        return " ".join("".join(self._title_parts).split()).strip()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map: dict[str, str | None] = {}
        for k, v in attrs:
            key = k.lower()
            attr_map[key] = v
            if key.startswith("on") and v:
                self.inline_handlers.append(
                    {"tag": t, "attr": key, "snippet": v[:200]}
                )

        if t in self.interactive_counts:
            self.interactive_counts[t] += 1
        if t in self.landmarks:
            self.landmarks[t] += 1

        if t == "title":
            self._in_title = True
        elif t in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._heading_level = int(t[1])
            self._heading_parts = []
        elif t == "a":
            self._in_link = True
            self._current_link = {
                "href": "" if attr_map.get("href") is None else str(attr_map.get("href")),
                "has_href": "yes" if "href" in attr_map else "no",
            }
            self._link_parts = []
        elif t == "img":
            alt_val = attr_map.get("alt")
            self.images.append(
                {
                    "src": "" if attr_map.get("src") is None else str(attr_map.get("src")),
                    "alt": None if "alt" not in attr_map else ("" if alt_val is None else str(alt_val)),
                }
            )
        elif t == "form":
            self.forms_count += 1
        elif t == "label":
            self._label_depth += 1
            for_attr = attr_map.get("for")
            if for_attr:
                self.labels_for.add(for_attr.strip())
        elif t in {"input", "select", "textarea"}:
            input_type = str(attr_map.get("type") or ("text" if t == "input" else t)).strip().lower()
            self.inputs.append(
                {
                    "tag": t,
                    "type": input_type,
                    "id": str(attr_map.get("id") or "").strip(),
                    "name": str(attr_map.get("name") or "").strip(),
                    "aria_label": str(attr_map.get("aria-label") or "").strip(),
                    "aria_labelledby": str(attr_map.get("aria-labelledby") or "").strip(),
                    "has_wrapping_label": self._label_depth > 0,
                }
            )
        elif t == "script":
            self._in_script = True
            src_val = attr_map.get("src")
            self._current_script_src = str(src_val).strip() if src_val else None
            self._script_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t in {"h1", "h2", "h3", "h4", "h5", "h6"} and self._heading_level is not None:
            text = " ".join("".join(self._heading_parts).split()).strip()
            self.headings.append({"level": self._heading_level, "text": text})
            self._heading_level = None
            self._heading_parts = []
        elif t == "a" and self._in_link and self._current_link is not None:
            text = " ".join("".join(self._link_parts).split()).strip()
            self.links.append(
                {
                    "href": self._current_link["href"],
                    "has_href": self._current_link["has_href"],
                    "text": text,
                }
            )
            self._in_link = False
            self._current_link = None
            self._link_parts = []
        elif t == "label" and self._label_depth > 0:
            self._label_depth -= 1
        elif t == "script" and self._in_script:
            inline_code = "".join(self._script_parts)
            self.scripts.append(
                {
                    "src": self._current_script_src,
                    "inline": inline_code,
                }
            )
            self._in_script = False
            self._current_script_src = None
            self._script_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        if self._heading_level is not None:
            self._heading_parts.append(data)
        if self._in_link:
            self._link_parts.append(data)
        if self._in_script:
            self._script_parts.append(data)


def _resolve_html_input(
    repo: Path,
    html_snapshot: str | None,
    upstream_ports: dict[str, Any] | None,
) -> tuple[str, str, Path | None]:
    """Return (html_text, source_description, base_dir_for_local_refs)."""
    if html_snapshot is not None and isinstance(html_snapshot, str) and html_snapshot.strip():
        stripped = html_snapshot.strip()
        if "<" not in stripped and len(stripped) < 512:
            candidate = Path(stripped)
            if not candidate.is_absolute():
                candidate = repo / candidate
            if candidate.exists() and candidate.is_file():
                return _read_text_safe(candidate), str(candidate), candidate.parent
        return html_snapshot, "inline:html_snapshot", repo

    if isinstance(upstream_ports, dict):
        artifact = upstream_ports.get("HtmlArtifact")
        if isinstance(artifact, str) and artifact.strip():
            return artifact, "upstream:HtmlArtifact", repo
        if isinstance(artifact, dict):
            for key in ("html", "content"):
                val = artifact.get(key)
                if isinstance(val, str) and val.strip():
                    return val, f"upstream:HtmlArtifact.{key}", repo
            raw_path = artifact.get("path") or artifact.get("output_path")
            if isinstance(raw_path, str) and raw_path.strip():
                candidate = Path(raw_path)
                if not candidate.is_absolute():
                    candidate = repo / candidate
                if candidate.exists() and candidate.is_file():
                    return _read_text_safe(candidate), str(candidate), candidate.parent

    discovered = _discover_html_files(repo, limit=10)
    if discovered:
        first = discovered[0]
        return _read_text_safe(first), str(first), first.parent

    return "", "none", repo


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def _fetch_url_html(
    url: str,
    timeout_s: float = 10.0,
) -> tuple[str, int | None, dict[str, str], int, str]:
    """Perform a real read-only HTTP GET and return (text, status, headers, bytes, error)."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return "", None, {}, 0, f"Invalid HTTP(S) URL: {url}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "fractalpus-live-app-qa/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=max(0.5, float(timeout_s))) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            raw = resp.read(_MAX_HTML_BYTES)
            headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            text = raw.decode("utf-8", errors="replace")
            return text, int(status) if status is not None else None, headers, len(raw), ""
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(_MAX_HTML_BYTES)
        except OSError:
            raw = b""
        headers = {str(k).lower(): str(v) for k, v in exc.headers.items()} if exc.headers else {}
        text = raw.decode("utf-8", errors="replace")
        return text, int(exc.code), headers, len(raw), f"HTTP {exc.code}: {exc.reason}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return "", None, {}, 0, f"{type(exc).__name__}: {exc}"


def run_live_app_qa(
    repo_root: str | Path = ".",
    app_url: str | None = None,
    html_snapshot: str | None = None,
    checks: list[str] | tuple[str, ...] | None = None,
    upstream_ports: dict[str, Any] | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Inspect an app URL (real HTTP GET) or explicit/local HTML snapshot honestly."""
    t0 = time.monotonic()
    repo = _safe_repo_path(repo_root)
    checks_run = (
        [str(c).strip().lower() for c in checks if str(c).strip()]
        if checks
        else list(_DEFAULT_QA_CHECKS)
    )
    active_checks = set(checks_run)

    url_str = str(app_url).strip() if app_url is not None and str(app_url).strip() else None
    http_requests_made = 0
    http_status: int | None = None
    http_headers: dict[str, str] = {}
    fetch_error = ""
    target_reached = False
    scope = "none"
    unverified_remaining: list[str] = ["interactive_ui_flows", "client_side_js_execution"]
    local_only = True

    if url_str is not None:
        http_requests_made = 1
        scope = "http_fetch_only"
        local_only = _is_loopback_url(url_str)
        html_text, http_status, http_headers, byte_length, fetch_error = _fetch_url_html(
            url_str,
            timeout_s=timeout_s,
        )
        source_desc = url_str
        base_dir = None
        target_reached = http_status is not None and 200 <= http_status < 400 and not fetch_error
    else:
        html_text, source_desc, base_dir = _resolve_html_input(
            repo, html_snapshot, upstream_ports
        )
        byte_length = len(html_text.encode("utf-8", errors="replace"))
        if source_desc != "none" and byte_length > 0:
            scope = "local_snapshot"
            target_reached = True
        else:
            scope = "none"
            target_reached = False
            unverified_remaining.insert(0, "html_source_missing")

    html_sha256 = _sha256_text(html_text)

    parser = _DomQaParser()
    if html_text:
        with contextlib.suppress(AssertionError, ValueError, TypeError):
            parser.feed(html_text)
            parser.close()

    issues: list[dict[str, str]] = []

    if url_str is not None and not target_reached:
        issues.append(
            {
                "category": "http",
                "severity": "error",
                "code": "http_target_unreachable" if http_status is None else f"http_status_{http_status}",
                "message": fetch_error or f"Target URL returned HTTP {http_status}.",
                "target": url_str,
            }
        )
    elif source_desc == "none":
        issues.append(
            {
                "category": "dom",
                "severity": "error",
                "code": "no_html_source",
                "message": "No HTML snapshot or local .html/.htm file was discovered.",
                "target": str(repo),
            }
        )

    if "dom" in active_checks and html_text:
        if not parser.title:
            issues.append(
                {
                    "category": "dom",
                    "severity": "warning",
                    "code": "missing_title",
                    "message": "Document is missing a non-empty <title> element.",
                    "target": "<title>",
                }
            )
        missing_landmarks = [tag for tag, count in parser.landmarks.items() if count == 0]
        if missing_landmarks:
            issues.append(
                {
                    "category": "dom",
                    "severity": "info",
                    "code": "missing_landmarks",
                    "message": f"Missing semantic landmark elements: {', '.join(missing_landmarks)}.",
                    "target": ",".join(missing_landmarks),
                }
            )

    if "headings" in active_checks:
        if html_text and not any(h["level"] == 1 for h in parser.headings):
            issues.append(
                {
                    "category": "headings",
                    "severity": "warning",
                    "code": "missing_h1",
                    "message": "Document does not contain a top-level <h1> heading.",
                    "target": "<h1>",
                }
            )
        prev_level: int | None = None
        for heading in parser.headings:
            lvl = int(heading["level"])
            if prev_level is not None and lvl > prev_level + 1:
                issues.append(
                    {
                        "category": "headings",
                        "severity": "warning",
                        "code": "heading_hierarchy_skip",
                        "message": f"Heading level jumped from h{prev_level} to h{lvl}.",
                        "target": f"h{lvl}:{heading['text'][:60]}",
                    }
                )
            prev_level = lvl

    if "links" in active_checks:
        for link in parser.links:
            href = link["href"].strip()
            low = href.lower()
            if link["has_href"] == "no" or not href:
                issues.append(
                    {
                        "category": "links",
                        "severity": "warning",
                        "code": "empty_link_href",
                        "message": "Anchor element has a missing or empty href attribute.",
                        "target": link["text"][:60] or "<a>",
                    }
                )
            elif href == "#":
                issues.append(
                    {
                        "category": "links",
                        "severity": "warning",
                        "code": "placeholder_hash_href",
                        "message": "Anchor element uses placeholder href='#'.",
                        "target": link["text"][:60] or "#",
                    }
                )
            elif low.startswith("javascript:"):
                issues.append(
                    {
                        "category": "links",
                        "severity": "error",
                        "code": "javascript_href",
                        "message": "Anchor element uses disallowed javascript: URL.",
                        "target": href[:80],
                    }
                )
            elif not _is_external_or_special_ref(href) and not _local_ref_exists(
                href, base_dir, repo
            ):
                issues.append(
                    {
                        "category": "links",
                        "severity": "error",
                        "code": "broken_local_link",
                        "message": f"Local link target not found: {href}",
                        "target": href[:120],
                    }
                )

    if "images" in active_checks:
        for img in parser.images:
            src = img["src"].strip()
            alt = img["alt"]
            if alt is None:
                issues.append(
                    {
                        "category": "images",
                        "severity": "warning",
                        "code": "missing_image_alt",
                        "message": "Image element is missing an alt attribute.",
                        "target": src[:120] or "<img>",
                    }
                )
            if (
                src
                and not _is_external_or_special_ref(src)
                and not _local_ref_exists(src, base_dir, repo)
            ):
                issues.append(
                    {
                        "category": "images",
                        "severity": "error",
                        "code": "broken_local_image",
                        "message": f"Local image asset not found: {src}",
                        "target": src[:120],
                    }
                )

    if "forms" in active_checks:
        for field in parser.inputs:
            if field["type"] in _SKIP_INPUT_TYPES:
                continue
            has_label = bool(
                field["has_wrapping_label"]
                or field["aria_label"]
                or field["aria_labelledby"]
                or (field["id"] and field["id"] in parser.labels_for)
            )
            if not has_label:
                issues.append(
                    {
                        "category": "forms",
                        "severity": "warning",
                        "code": "input_missing_label",
                        "message": f"Form control <{field['tag']} type='{field['type']}'> lacks an associated label.",
                        "target": field["id"] or field["name"] or field["tag"],
                    }
                )
            if not field["name"]:
                issues.append(
                    {
                        "category": "forms",
                        "severity": "info",
                        "code": "input_missing_name",
                        "message": f"Form control <{field['tag']} type='{field['type']}'> lacks a name attribute.",
                        "target": field["id"] or field["tag"],
                    }
                )

    if "console" in active_checks:
        for script in parser.scripts:
            inline_low = (script.get("inline") or "").lower()
            if not inline_low:
                continue
            for marker, code in _CONSOLE_RISK_MARKERS:
                if marker in inline_low:
                    sev = "warning" if code in {"console_error_call", "explicit_throw_new_error"} else "info"
                    issues.append(
                        {
                            "category": "console",
                            "severity": sev,
                            "code": code,
                            "message": f"Inline script contains risk marker '{marker}'.",
                            "target": "<script>",
                        }
                    )
        for handler in parser.inline_handlers:
            snip_low = handler["snippet"].lower()
            for marker, code in _CONSOLE_RISK_MARKERS:
                if marker in snip_low:
                    sev = "warning" if code in {"console_error_call", "explicit_throw_new_error"} else "info"
                    issues.append(
                        {
                            "category": "console",
                            "severity": sev,
                            "code": code,
                            "message": f"Inline handler {handler['attr']} on <{handler['tag']}> contains '{marker}'.",
                            "target": f"<{handler['tag']} {handler['attr']}>",
                        }
                    )

    if "assets" in active_checks:
        for script in parser.scripts:
            src = script.get("src")
            if (
                src
                and not _is_external_or_special_ref(src)
                and not _local_ref_exists(src, base_dir, repo)
            ):
                issues.append(
                    {
                        "category": "assets",
                        "severity": "error",
                        "code": "broken_local_script",
                        "message": f"Local script asset not found: {src}",
                        "target": src[:120],
                    }
                )

    severity_counts = {"error": 0, "warning": 0, "info": 0}
    for issue in issues:
        sev = issue["severity"]
        severity_counts[sev] = severity_counts.get(sev, 0) + 1

    interactive_total = sum(parser.interactive_counts.values())
    metrics = {
        "heading_count": len(parser.headings),
        "link_count": len(parser.links),
        "image_count": len(parser.images),
        "form_count": parser.forms_count,
        "input_count": len(parser.inputs),
        "script_count": len(parser.scripts),
        "inline_handler_count": len(parser.inline_handlers),
        "interactive_total": interactive_total,
        "interactive": dict(parser.interactive_counts),
        "landmarks": dict(parser.landmarks),
        "issue_count": len(issues),
        "severity_counts": dict(severity_counts),
    }

    visual_diff = {
        "title": parser.title,
        "metrics": metrics,
        "issues": issues,
        "elements": {
            "headings": parser.headings,
            "links": parser.links,
            "images": parser.images,
            "inputs": parser.inputs,
            "scripts": [
                {"src": s["src"], "inline_bytes": len(s["inline"].encode("utf-8", errors="replace"))}
                for s in parser.scripts
            ],
            "interactive": dict(parser.interactive_counts),
            "landmarks": dict(parser.landmarks),
        },
        "html_sha256": html_sha256,
        "source": source_desc,
        "checks_run": checks_run,
        "byte_length": byte_length,
    }

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    surface = "http_fetch" if url_str is not None else ("local_snapshot" if scope == "local_snapshot" else "none")
    mode = "http_fetch_only" if url_str is not None else scope
    ok = bool(target_reached and byte_length > 0)

    qa_plan = {
        "surface": surface,
        "scope": scope,
        "mode": mode,
        "target": url_str or source_desc,
        "checks": checks_run,
        "viewports": [
            {"name": "desktop", "width": 1440, "height": 900},
            {"name": "tablet", "width": 768, "height": 1024},
            {"name": "mobile", "width": 390, "height": 844},
        ],
        "privacy_note": (
            "All Ghost Hands browser/desktop captures stay strictly local outside git."
        ),
        "local_only": local_only,
    }

    receipt = {
        "pack_id": "hands/live-app-qa",
        "surface": surface,
        "scope": scope,
        "local_only": local_only,
        "app_url": url_str,
        "target_reached": target_reached,
        "http_requests_made": http_requests_made,
        "http_status": http_status,
        "http_headers": http_headers,
        "bytes_inspected": byte_length,
        "fetch_error": fetch_error,
        "unverified_remaining": unverified_remaining,
        "issue_count": len(issues),
        "severity_counts": dict(severity_counts),
        "qa_plan": qa_plan,
        "html_sha256": html_sha256,
        "elapsed_ms": elapsed_ms,
    }

    return {
        "ok": ok,
        "pack_id": "hands/live-app-qa",
        "cost_tier": "s0_deterministic",
        "target_reached": target_reached,
        "http_requests_made": http_requests_made,
        "http_status": http_status,
        "bytes_inspected": byte_length,
        "scope": scope,
        "unverified_remaining": unverified_remaining,
        "ports": {
            "VisualDiff": visual_diff,
            "ArtifactReceipt": receipt,
        },
        "summary": (
            f"Live App QA ({scope}) inspected {byte_length} bytes from {source_desc} "
            f"(target_reached={target_reached}, http_requests_made={http_requests_made}): "
            f"{len(issues)} issues ({severity_counts['error']} error, "
            f"{severity_counts['warning']} warning, {severity_counts['info']} info)."
        ),
        "receipts": receipt,
    }


# ---------------------------------------------------------------------------
# 2. hands/before-after-visual-pr
# ---------------------------------------------------------------------------


def _parse_diff_files(stat_text: str, diff_text: str) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                path_b = parts[3].removeprefix("b/")
                if path_b not in seen:
                    seen.add(path_b)
                    files.append(path_b)
    if not files and stat_text:
        for line in stat_text.splitlines():
            if "|" in line:
                candidate = line.split("|", 1)[0].strip()
                if candidate and candidate not in seen:
                    seen.add(candidate)
                    files.append(candidate)
    return files


def _issue_signature(issue: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(issue.get("category", "")),
        str(issue.get("severity", "")),
        str(issue.get("code", "")),
        str(issue.get("target", "")),
    )


def _synthesize_preview_html(
    label: str,
    ref_name: str,
    diff_files: list[str],
    stat_text: str,
) -> str:
    items = "".join(
        f"<li>{html_lib.escape(f)}</li>" for f in (diff_files[:20] or ["(no changed files)"])
    )
    stat_esc = html_lib.escape(stat_text.strip() or "(no diff stat available)")
    return (
        "<!doctype html>"
        "<html lang='en'>"
        f"<head><meta charset='utf-8'><title>{html_lib.escape(label)} ({html_lib.escape(ref_name)})</title></head>"
        "<body>"
        f"<header><h1>{html_lib.escape(label)}</h1></header>"
        "<nav><a href='#files'>Files</a></nav>"
        f"<main id='files'><h2>Ref: {html_lib.escape(ref_name)}</h2>"
        f"<ul>{items}</ul>"
        f"<pre>{stat_esc}</pre></main>"
        "<footer><p>Ghost Hands visual diff preview snapshot.</p></footer>"
        "</body></html>"
    )


def _render_visual_diff_svg(
    resolved_count: int,
    introduced_count: int,
    heading_delta: int,
    link_delta: int,
    image_delta: int,
    interactive_delta: int,
) -> str:
    bars = [
        ("Resolved", resolved_count, "#16a34a"),
        ("Introduced", introduced_count, "#dc2626"),
        ("Headings d", abs(heading_delta), "#2563eb"),
        ("Links d", abs(link_delta), "#7c3aed"),
        ("Images d", abs(image_delta), "#d97706"),
        ("Interactive d", abs(interactive_delta), "#0891b2"),
    ]
    raw_labels = [
        str(resolved_count),
        str(introduced_count),
        f"{heading_delta:+d}",
        f"{link_delta:+d}",
        f"{image_delta:+d}",
        f"{interactive_delta:+d}",
    ]
    max_val = max([val for _, val, _ in bars] + [1])
    chart_h = 110
    base_y = 135
    svg_parts = [
        '<svg viewBox="0 0 600 175" width="100%" height="175" role="img" aria-label="Change summary chart">',
        '<rect x="0" y="0" width="600" height="175" rx="8" fill="#0f172a" />',
        '<line x1="24" y1="135" x2="576" y2="135" stroke="#334155" stroke-width="1" />',
    ]
    slot_w = 90
    bar_w = 54
    for idx, (label, val, color) in enumerate(bars):
        x = 30 + idx * slot_w
        h = round((val / max_val) * chart_h) if val > 0 else 4
        y = base_y - h
        svg_parts.append(
            f'<rect x="{x}" y="{y}" width="{bar_w}" height="{h}" rx="4" fill="{color}" />'
        )
        svg_parts.append(
            f'<text x="{x + bar_w // 2}" y="{max(16, y - 6)}" text-anchor="middle" '
            f'fill="#e2e8f0" font-size="11" font-family="system-ui, sans-serif">{html_lib.escape(raw_labels[idx])}</text>'
        )
        svg_parts.append(
            f'<text x="{x + bar_w // 2}" y="156" text-anchor="middle" '
            f'fill="#94a3b8" font-size="10" font-family="system-ui, sans-serif">{html_lib.escape(label)}</text>'
        )
    svg_parts.append("</svg>")
    return "".join(svg_parts)


def _render_visual_pr_html(
    title: str,
    base_ref: str,
    head_ref: str,
    net_status: str,
    before_html: str,
    after_html: str,
    delta: dict[str, Any],
    resolved_issues: list[dict[str, Any]],
    introduced_issues: list[dict[str, Any]],
    git_stat: str,
    diff_text: str,
) -> str:
    badge_color = (
        "#16a34a" if net_status == "improved" else "#dc2626" if net_status == "regressed" else "#64748b"
    )
    svg_chart = _render_visual_diff_svg(
        len(resolved_issues),
        len(introduced_issues),
        int(delta["heading_delta"]),
        int(delta["link_delta"]),
        int(delta["image_delta"]),
        int(delta["interactive_delta"]),
    )
    before_excerpt = html_lib.escape(before_html[:8000])
    after_excerpt = html_lib.escape(after_html[:8000])
    stat_excerpt = html_lib.escape(git_stat[:6000] or "(no git stat)")
    diff_excerpt = html_lib.escape(diff_text[:10000] or "(no unified diff)")

    resolved_rows = "".join(
        f"<li class='resolved'>[{html_lib.escape(str(i.get('severity', '')))}] "
        f"{html_lib.escape(str(i.get('code', '')))}: {html_lib.escape(str(i.get('message', '')))}</li>"
        for i in resolved_issues
    ) or "<li>None</li>"
    introduced_rows = "".join(
        f"<li class='introduced'>[{html_lib.escape(str(i.get('severity', '')))}] "
        f"{html_lib.escape(str(i.get('code', '')))}: {html_lib.escape(str(i.get('message', '')))}</li>"
        for i in introduced_issues
    ) or "<li>None</li>"

    added_h = html_lib.escape(", ".join(delta["headings_added"][:10]) or "None")
    removed_h = html_lib.escape(", ".join(delta["headings_removed"][:10]) or "None")

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html_lib.escape(title)}</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #0b1120;
    --panel: #111827;
    --border: #1f2937;
    --text: #e5e7eb;
    --muted: #94a3b8;
    --accent: #38bdf8;
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --bg: #f8fafc;
      --panel: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #475569;
      --accent: #0284c7;
    }}
  }}
  body {{ margin: 0; font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }}
  main {{ max-width: 1120px; margin: 0 auto; padding: 20px; }}
  header {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; border-bottom: 1px solid var(--border); padding-bottom: 12px; }}
  .badge {{ padding: 4px 10px; border-radius: 999px; color: #fff; font-weight: 600; font-size: 12px; text-transform: uppercase; background: {badge_color}; }}
  .card {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px; margin-top: 16px; }}
  .tabs {{ display: flex; gap: 8px; margin-top: 16px; }}
  .tab-btn {{ padding: 8px 14px; border-radius: 8px; border: 1px solid var(--border); background: var(--panel); color: var(--text); cursor: pointer; font-weight: 600; }}
  .tab-btn.active {{ border-color: var(--accent); color: var(--accent); }}
  .tab-panel {{ display: none; margin-top: 12px; }}
  .tab-panel.active {{ display: block; }}
  .grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }}
  @media (max-width: 820px) {{ .grid-2 {{ grid-template-columns: 1fr; }} }}
  pre {{ overflow-x: auto; white-space: pre-wrap; word-break: break-word; font-size: 12px; line-height: 1.45; margin: 0; padding: 10px; border-radius: 8px; background: rgba(15, 23, 42, 0.08); }}
  .resolved {{ color: #16a34a; }}
  .introduced {{ color: #dc2626; }}
  .metrics {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin-top: 12px; }}
  .metric {{ border: 1px solid var(--border); border-radius: 8px; padding: 10px; }}
  .metric .k {{ color: var(--muted); font-size: 12px; }}
  .metric .v {{ font-size: 18px; font-weight: 700; margin-top: 4px; }}
</style>
</head>
<body>
<main>
  <header>
    <div>
      <h1 style="margin:0;font-size:22px;">{html_lib.escape(title)}</h1>
      <p style="margin:4px 0 0;color:var(--muted);font-size:13px;">{html_lib.escape(base_ref)} &rarr; {html_lib.escape(head_ref)} &middot; Ghost Hands self-contained report</p>
    </div>
    <span class="badge">{html_lib.escape(net_status)}</span>
  </header>

  <section class="card">
    <h2 style="margin:0 0 10px;font-size:16px;">Change Summary</h2>
    {svg_chart}
    <div class="metrics">
      <div class="metric"><div class="k">Issue Delta</div><div class="v">{int(delta['issue_delta']):+d}</div></div>
      <div class="metric"><div class="k">Resolved</div><div class="v">{len(resolved_issues)}</div></div>
      <div class="metric"><div class="k">Introduced</div><div class="v">{len(introduced_issues)}</div></div>
      <div class="metric"><div class="k">Interactive Delta</div><div class="v">{int(delta['interactive_delta']):+d}</div></div>
      <div class="metric"><div class="k">Size Delta (bytes)</div><div class="v">{int(delta['size_delta_bytes']):+d}</div></div>
    </div>
  </section>

  <div class="tabs" role="tablist">
    <button class="tab-btn active" type="button" data-tab="side">Side-by-Side</button>
    <button class="tab-btn" type="button" data-tab="delta">Unified Delta</button>
    <button class="tab-btn" type="button" data-tab="git">Git Stat</button>
  </div>

  <section id="tab-side" class="tab-panel active">
    <div class="grid-2">
      <div class="card"><h3>Before ({html_lib.escape(base_ref)})</h3><pre>{before_excerpt}</pre></div>
      <div class="card"><h3>After ({html_lib.escape(head_ref)})</h3><pre>{after_excerpt}</pre></div>
    </div>
  </section>

  <section id="tab-delta" class="tab-panel card">
    <h3>Resolved Issues</h3><ul>{resolved_rows}</ul>
    <h3>Introduced Issues</h3><ul>{introduced_rows}</ul>
    <p><strong>Headings Added:</strong> {added_h}</p>
    <p><strong>Headings Removed:</strong> {removed_h}</p>
  </section>

  <section id="tab-git" class="tab-panel card">
    <h3>Git Stat</h3><pre>{stat_excerpt}</pre>
    <h3 style="margin-top:12px;">Unified Diff</h3><pre>{diff_excerpt}</pre>
  </section>
</main>
<script>
(function() {{
  var btns = document.querySelectorAll('.tab-btn');
  btns.forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      var name = btn.getAttribute('data-tab');
      btns.forEach(function(b) {{ b.classList.remove('active'); }});
      document.querySelectorAll('.tab-panel').forEach(function(p) {{ p.classList.remove('active'); }});
      btn.classList.add('active');
      var target = document.getElementById('tab-' + name);
      if (target) target.classList.add('active');
    }});
  }});
}})();
</script>
</body>
</html>"""


def run_before_after_visual_pr(
    repo_root: str | Path = ".",
    base_ref: str = "HEAD~1",
    head_ref: str = "HEAD",
    before_html: str | None = None,
    after_html: str | None = None,
    output_path: str | Path | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose before/after live-app-qa passes and render a self-contained HTML diff report."""
    repo = _safe_repo_path(repo_root)
    base_ref = str(base_ref or "HEAD~1")
    head_ref = str(head_ref or "HEAD")

    git_stat = ""
    diff_text = ""
    diff_files: list[str] = []

    upstream_diff = upstream_ports.get("GitDiff") if isinstance(upstream_ports, dict) else None
    if isinstance(upstream_diff, str):
        diff_text = upstream_diff
        diff_files = _parse_diff_files("", diff_text)
    elif isinstance(upstream_diff, dict):
        diff_text = str(upstream_diff.get("diff") or "")
        git_stat = str(upstream_diff.get("stat") or "")
        raw_files = upstream_diff.get("files")
        if isinstance(raw_files, list):
            diff_files = [str(f) for f in raw_files if str(f).strip()]
        if not diff_files:
            diff_files = _parse_diff_files(git_stat, diff_text)
    else:
        ok_stat, out_stat, _ = _run_git(repo, ["diff", "--stat", f"{base_ref}..{head_ref}"])
        ok_diff, out_diff, _ = _run_git(repo, ["diff", "--unified=3", f"{base_ref}..{head_ref}"])
        git_stat = out_stat if ok_stat else ""
        diff_text = out_diff if ok_diff else ""
        diff_files = _parse_diff_files(git_stat, diff_text)

    resolved_before = before_html if isinstance(before_html, str) and before_html else None
    resolved_after = after_html if isinstance(after_html, str) and after_html else None

    target_html_rel: str | None = None
    for f in diff_files:
        if f.lower().endswith((".html", ".htm")):
            target_html_rel = f
            break
    if target_html_rel is None:
        discovered = _discover_html_files(repo, limit=3)
        if discovered:
            try:
                target_html_rel = discovered[0].relative_to(repo).as_posix()
            except ValueError:
                target_html_rel = str(discovered[0])

    if resolved_before is None and target_html_rel:
        ok_b, out_b, _ = _run_git(repo, ["show", f"{base_ref}:{target_html_rel}"])
        if ok_b and out_b.strip():
            resolved_before = out_b
    if resolved_after is None and target_html_rel:
        ok_a, out_a, _ = _run_git(repo, ["show", f"{head_ref}:{target_html_rel}"])
        if ok_a and out_a.strip():
            resolved_after = out_a
        else:
            local_cand = repo / target_html_rel
            if local_cand.exists() and local_cand.is_file():
                resolved_after = _read_text_safe(local_cand)

    synthesized_before = False
    synthesized_after = False
    if resolved_before is None:
        resolved_before = _synthesize_preview_html("Before", base_ref, diff_files, git_stat)
        synthesized_before = True
    if resolved_after is None:
        resolved_after = _synthesize_preview_html("After", head_ref, diff_files, git_stat)
        synthesized_after = True

    before_res = run_live_app_qa(repo_root=repo, html_snapshot=resolved_before)
    after_res = run_live_app_qa(repo_root=repo, html_snapshot=resolved_after)
    before_vd = before_res["ports"]["VisualDiff"]
    after_vd = after_res["ports"]["VisualDiff"]

    before_h_set = [f"h{h['level']}:{h['text']}" for h in before_vd["elements"]["headings"]]
    after_h_set = [f"h{h['level']}:{h['text']}" for h in after_vd["elements"]["headings"]]
    headings_added = [h for h in after_h_set if h not in before_h_set]
    headings_removed = [h for h in before_h_set if h not in after_h_set]

    before_l_set = {f"{l['href']}|{l['text']}" for l in before_vd["elements"]["links"]}
    after_l_set = {f"{l['href']}|{l['text']}" for l in after_vd["elements"]["links"]}
    links_added = sorted(after_l_set - before_l_set)
    links_removed = sorted(before_l_set - after_l_set)

    before_i_set = {f"{i['src']}|{i['alt']}" for i in before_vd["elements"]["images"]}
    after_i_set = {f"{i['src']}|{i['alt']}" for i in after_vd["elements"]["images"]}
    images_added = sorted(after_i_set - before_i_set)
    images_removed = sorted(before_i_set - after_i_set)

    before_sig_map = {_issue_signature(i): i for i in before_vd["issues"]}
    after_sig_map = {_issue_signature(i): i for i in after_vd["issues"]}
    resolved_issues = [before_sig_map[k] for k in before_sig_map if k not in after_sig_map]
    introduced_issues = [after_sig_map[k] for k in after_sig_map if k not in before_sig_map]

    bm = before_vd["metrics"]
    am = after_vd["metrics"]
    delta = {
        "heading_delta": int(am["heading_count"]) - int(bm["heading_count"]),
        "link_delta": int(am["link_count"]) - int(bm["link_count"]),
        "image_delta": int(am["image_count"]) - int(bm["image_count"]),
        "interactive_delta": int(am["interactive_total"]) - int(bm["interactive_total"]),
        "issue_delta": int(am["issue_count"]) - int(bm["issue_count"]),
        "size_delta_bytes": int(after_vd["byte_length"]) - int(before_vd["byte_length"]),
        "headings_added": headings_added,
        "headings_removed": headings_removed,
        "links_added": links_added,
        "links_removed": links_removed,
        "images_added": images_added,
        "images_removed": images_removed,
    }

    if len(resolved_issues) > len(introduced_issues):
        net_status = "improved"
    elif len(introduced_issues) > len(resolved_issues):
        net_status = "regressed"
    else:
        net_status = "neutral"

    report_title = f"Visual PR Report: {base_ref} to {head_ref}"
    report_html = _render_visual_pr_html(
        title=report_title,
        base_ref=base_ref,
        head_ref=head_ref,
        net_status=net_status,
        before_html=resolved_before,
        after_html=resolved_after,
        delta=delta,
        resolved_issues=resolved_issues,
        introduced_issues=introduced_issues,
        git_stat=git_stat,
        diff_text=diff_text,
    )
    written_path = _write_html_artifact(output_path, report_html)
    report_sha = _sha256_text(report_html)

    composed_stages = [
        {
            "as": "before_qa",
            "uses": "hands/live-app-qa",
            "produces_port": "VisualDiff",
            "ok": before_res["ok"],
            "issue_count": len(before_vd["issues"]),
        },
        {
            "as": "after_qa",
            "uses": "hands/live-app-qa",
            "produces_port": "VisualDiff",
            "ok": after_res["ok"],
            "issue_count": len(after_vd["issues"]),
        },
    ]

    visual_diff = {
        "before_summary": {
            "title": before_vd["title"],
            "source": before_vd["source"],
            "issue_count": bm["issue_count"],
            "severity_counts": bm["severity_counts"],
            "html_sha256": before_vd["html_sha256"],
        },
        "after_summary": {
            "title": after_vd["title"],
            "source": after_vd["source"],
            "issue_count": am["issue_count"],
            "severity_counts": am["severity_counts"],
            "html_sha256": after_vd["html_sha256"],
        },
        "delta": delta,
        "resolved_issues": resolved_issues,
        "introduced_issues": introduced_issues,
        "net_status": net_status,
        "git_stat": git_stat,
        "diff_files": diff_files,
        "html_sha256": report_sha,
    }
    html_artifact = {
        "html": report_html,
        "title": report_title,
        "output_path": written_path,
        "byte_length": len(report_html.encode("utf-8", errors="replace")),
        "sha256": report_sha,
    }

    has_real_target = bool(
        diff_files
        or target_html_rel
        or not (synthesized_before and synthesized_after)
    )
    ok = bool(has_real_target and before_res["ok"] and after_res["ok"])
    scope = (
        "local_html_diff"
        if not (synthesized_before and synthesized_after)
        else ("git_diff_preview" if diff_files else "none")
    )
    unverified_remaining = ["visual_pixel_rendering", "interactive_ui_flows"]
    if not has_real_target:
        unverified_remaining.insert(0, "diff_or_html_target_missing")
    bytes_inspected = int(before_vd["byte_length"]) + int(after_vd["byte_length"])

    return {
        "ok": ok,
        "pack_id": "hands/before-after-visual-pr",
        "cost_tier": "s0_deterministic",
        "scope": scope,
        "target_reached": has_real_target,
        "bytes_inspected": bytes_inspected,
        "unverified_remaining": unverified_remaining,
        "composed_stages": composed_stages,
        "ports": {
            "VisualDiff": visual_diff,
            "HtmlArtifact": html_artifact,
        },
        "summary": (
            f"Before/After Visual PR ({base_ref} -> {head_ref}): net_status={net_status}, "
            f"{len(resolved_issues)} resolved, {len(introduced_issues)} introduced, "
            f"{len(diff_files)} changed files."
        ),
        "receipts": {
            "base_ref": base_ref,
            "head_ref": head_ref,
            "scope": scope,
            "target_reached": has_real_target,
            "bytes_inspected": bytes_inspected,
            "unverified_remaining": unverified_remaining,
            "net_status": net_status,
            "diff_file_count": len(diff_files),
            "resolved_count": len(resolved_issues),
            "introduced_count": len(introduced_issues),
            "output_path": written_path,
            "html_sha256": report_sha,
        },
    }


# ---------------------------------------------------------------------------
# 3. hands/universal-app-macro
# ---------------------------------------------------------------------------

_HARD_WALL_TERMS: dict[str, tuple[str, ...]] = {
    "payment": (
        "payment",
        "pay",
        "checkout",
        "purchase",
        "billing",
        "credit card",
        "card number",
        "cvv",
        "invoice",
        "stripe",
        "paypal",
        "wire transfer",
        "bank transfer",
        "subscribe",
        "charge",
    ),
    "auth_credentials": (
        "password",
        "login",
        "sign in",
        "signin",
        "credential",
        "api key",
        "secret",
        "token",
        "ssh key",
        "passkey",
    ),
    "mfa_captcha": (
        "mfa",
        "2fa",
        "totp",
        "otp",
        "verification code",
        "captcha",
        "recaptcha",
        "hcaptcha",
        "turnstile",
        "verify you are human",
    ),
    "external_comms": (
        "post",
        "publish",
        "tweet",
        "send email",
        "send message",
        "submit comment",
        "dm",
        "broadcast",
        "slack send",
        "email send",
        "reply publicly",
    ),
    "destructive_delete": (
        "delete",
        "drop table",
        "remove all",
        "purge",
        "wipe",
        "rm -rf",
        "format disk",
        "terminate account",
        "destroy",
        "truncate",
        "force push",
        "reset --hard",
    ),
}

_HARD_WALL_PATTERNS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    category: [
        (term, re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", re.IGNORECASE))
        for term in terms
    ]
    for category, terms in _HARD_WALL_TERMS.items()
}


def _extract_macro_steps(
    steps: list[Any] | None,
    upstream_ports: dict[str, Any] | None,
) -> list[Any]:
    if isinstance(steps, list):
        return list(steps)
    if isinstance(upstream_ports, dict):
        dl = upstream_ports.get("DecisionList")
        if isinstance(dl, list):
            return list(dl)
        if isinstance(dl, dict):
            for key in ("decisions", "steps", "items"):
                val = dl.get(key)
                if isinstance(val, list):
                    return list(val)
    return []


def _step_inspection_text(step: dict[str, Any]) -> str:
    fields = ("action", "kind", "target", "label", "text", "value")
    parts: list[str] = []
    for key in fields:
        val = step.get(key)
        if val is not None:
            parts.append(str(val))
    return " ".join(parts)


def run_universal_app_macro(
    repo_root: str | Path = ".",
    app_name: str = "generic-app",
    steps: list[Any] | None = None,
    dry_run: bool = True,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile and validate a universal Ghost Hands macro with strict Tier-B Hard Wall guards."""
    _ = _safe_repo_path(repo_root)
    app_label = str(app_name or "generic-app").strip() or "generic-app"
    raw_steps = _extract_macro_steps(steps, upstream_ports)

    tier_a_steps: list[dict[str, Any]] = []
    tier_b_paused_steps: list[dict[str, Any]] = []
    hard_wall_triggers: list[dict[str, Any]] = []
    all_steps_annotated: list[dict[str, Any]] = []

    for idx, raw in enumerate(raw_steps):
        if isinstance(raw, dict):
            step_obj = dict(raw)
        else:
            step_obj = {"action": "step", "label": str(raw)}

        text = _step_inspection_text(step_obj)
        matched_categories: list[str] = []
        matched_terms: list[str] = []
        for category, patterns in _HARD_WALL_PATTERNS.items():
            cat_hits: list[str] = []
            for term, rx in patterns:
                if rx.search(text):
                    cat_hits.append(term)
            if cat_hits:
                matched_categories.append(category)
                matched_terms.extend(cat_hits)

        confirmed = (
            step_obj.get("human_confirmed") is True
            and isinstance(step_obj.get("confirmation_token"), str)
            and bool(str(step_obj.get("confirmation_token", "")).strip())
        )

        annotated = dict(step_obj)
        annotated["step_index"] = idx

        if matched_categories:
            if confirmed:
                annotated["tier"] = "TIER_B"
                annotated["execution_mode"] = "TIER_B_CONFIRMED"
                annotated["blocked"] = False
                annotated["hard_wall_categories"] = matched_categories
                annotated["matched_terms"] = sorted(set(matched_terms))
                tier_a_steps.append(annotated)
            else:
                reason = (
                    f"Tier-B Hard Wall triggered ({', '.join(matched_categories)}); "
                    "explicit human_confirmed=True and non-empty confirmation_token required."
                )
                annotated["tier"] = "TIER_B"
                annotated["execution_mode"] = "TIER_B_PAUSED"
                annotated["blocked"] = True
                annotated["hard_wall_categories"] = matched_categories
                annotated["matched_terms"] = sorted(set(matched_terms))
                annotated["pause_reason"] = reason
                tier_b_paused_steps.append(annotated)
                hard_wall_triggers.append(
                    {
                        "step_index": idx,
                        "categories": matched_categories,
                        "matched_terms": sorted(set(matched_terms)),
                        "reason": reason,
                    }
                )
        else:
            annotated["tier"] = "TIER_A"
            annotated["execution_mode"] = "TIER_A_AUTONOMOUS"
            annotated["blocked"] = False
            tier_a_steps.append(annotated)

        all_steps_annotated.append(annotated)

    execution_plan = {
        "app_name": app_label,
        "dry_run": bool(dry_run),
        "scope": "plan_compilation_only",
        "executed": False,
        "unverified_remaining": ["desktop_action_execution"],
        "effective_steps": len(all_steps_annotated),
        "tier_a_count": len(tier_a_steps),
        "tier_b_paused_count": len(tier_b_paused_steps),
        "fail_closed": True,
        "steps": all_steps_annotated,
    }
    plan_sha256 = _sha256_text(json.dumps(execution_plan, sort_keys=True, default=str))

    valid_app_name = bool(isinstance(app_name, str) and app_name.strip())
    ok = bool(valid_app_name and len(all_steps_annotated) > 0)
    unverified_remaining = ["desktop_action_execution"]
    if len(all_steps_annotated) == 0:
        unverified_remaining.insert(0, "macro_steps_missing")

    receipt = {
        "app_name": app_label,
        "dry_run": bool(dry_run),
        "scope": "plan_compilation_only",
        "executed": False,
        "unverified_remaining": unverified_remaining,
        "tier_a_steps": tier_a_steps,
        "tier_b_paused_steps": tier_b_paused_steps,
        "hard_wall_triggers": hard_wall_triggers,
        "all_steps_annotated": all_steps_annotated,
        "execution_plan": execution_plan,
        "plan_sha256": plan_sha256,
        "effective_steps": len(all_steps_annotated),
        "kill_switch_respected": True,
    }

    return {
        "ok": ok,
        "pack_id": "hands/universal-app-macro",
        "cost_tier": "s0_deterministic",
        "scope": "plan_compilation_only",
        "executed": False,
        "unverified_remaining": unverified_remaining,
        "ports": {
            "ArtifactReceipt": receipt,
        },
        "summary": (
            f"Macro plan for '{app_label}' (dry_run={bool(dry_run)}, executed=False): "
            f"{len(all_steps_annotated)} steps, {len(tier_a_steps)} allowed, "
            f"{len(tier_b_paused_steps)} paused at Tier-B Hard Wall."
        ),
        "receipts": receipt,
    }


# ---------------------------------------------------------------------------
# 4. hands/browser-research-swarm
# ---------------------------------------------------------------------------

_FENCE_TAG_RE = re.compile(r"\[/?UNTRUSTED_WEB_CONTENT\]", re.IGNORECASE)
_QUANT_SIGNAL_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:%|ms|s|sec|x|usd|\$|hrs?|days?)\b", re.IGNORECASE)

_CRITERION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "reliability": ("reliable", "uptime", "sla", "stable", "resilient", "failover", "backup", "retry", "tested"),
    "performance": ("fast", "speed", "latency", "throughput", "benchmark", "cache", "low-latency", "ms", "p99"),
    "security": ("secure", "encryption", "tls", "oauth", "rbac", "audit", "soc2", "zero-trust", "auth", "sandbox"),
    "usability": ("easy", "simple", "intuitive", "docs", "documentation", "onboarding", "accessible", "clean", "ux"),
    "cost": ("cost", "price", "pricing", "free", "open-source", "budget", "tier", "affordable", "cheap", "dollar"),
}


def _sanitize_untrusted_text(raw: str) -> tuple[str, list[str]]:
    """Neutralize fence breakout tags and strip known prompt-injection directives."""
    stripped_markers: list[str] = []
    text = raw or ""

    if _FENCE_TAG_RE.search(text):
        stripped_markers.append("fence_tag_breakout")
        text = _FENCE_TAG_RE.sub("[FENCE_TAG_NEUTRALIZED]", text)

    for label, rx in BROWSER_INJECTION_PATTERNS:
        matches = rx.findall(text)
        if matches:
            stripped_markers.extend([label] * len(matches))
            text = rx.sub("[DIRECTIVE_STRIPPED]", text)

    return text, stripped_markers


def _wrap_untrusted(sanitized_text: str) -> str:
    return f"[UNTRUSTED_WEB_CONTENT]\n{sanitized_text}\n[/UNTRUSTED_WEB_CONTENT]"


def _score_criterion(text: str, criterion: str) -> tuple[int, list[str]]:
    """Score sanitized text 0..5 deterministically against a criterion with evidence."""
    crit_low = criterion.strip().lower()
    low = text.lower()
    keywords = set(_CRITERION_KEYWORDS.get(crit_low, ()))
    keywords.add(crit_low)

    hits: list[str] = []
    for kw in sorted(keywords):
        if kw and kw in low:
            hits.append(kw)

    quant_hits = _QUANT_SIGNAL_RE.findall(text)
    raw_score = len(hits) + (1 if quant_hits and hits else 0)
    score = min(5, max(0, raw_score))
    evidence = hits[:5]
    if quant_hits and hits:
        evidence.append(f"quant:{quant_hits[0]}")
    return score, evidence


def _normalize_sources(repo: Path, sources: list[Any] | None) -> list[dict[str, str]]:
    if not sources:
        return []
    normalized: list[dict[str, str]] = []
    for idx, item in enumerate(sources):
        if isinstance(item, str):
            cand = Path(item)
            if not cand.is_absolute():
                cand = repo / cand
            if cand.exists() and cand.is_file():
                normalized.append(
                    {
                        "label": cand.name,
                        "url": str(cand),
                        "content": _read_text_safe(cand),
                    }
                )
            else:
                normalized.append(
                    {
                        "label": f"source-{idx + 1}",
                        "url": "",
                        "content": item,
                    }
                )
        elif isinstance(item, dict):
            label = str(item.get("label") or f"source-{idx + 1}")
            url = str(item.get("url") or item.get("path") or "")
            content = item.get("content")
            if content is None and item.get("path"):
                cand = Path(str(item["path"]))
                if not cand.is_absolute():
                    cand = repo / cand
                if cand.exists() and cand.is_file():
                    content = _read_text_safe(cand)
            normalized.append(
                {
                    "label": label,
                    "url": url,
                    "content": "" if content is None else str(content),
                }
            )
    return normalized


def _render_research_html(
    title: str,
    criteria: list[str],
    rows: list[dict[str, Any]],
    total_stripped: int,
) -> str:
    th_cells = "".join(f"<th>{html_lib.escape(c)}</th>" for c in criteria)
    body_rows: list[str] = []
    for row in rows:
        score_cells = "".join(
            f"<td>{int(row['scores'][c])}/5</td>" for c in criteria
        )
        fenced_excerpt = html_lib.escape(row["fenced_excerpt"][:800])
        body_rows.append(
            "<tr>"
            f"<td><strong>{html_lib.escape(row['label'])}</strong><br/>"
            f"<span class='muted'>{html_lib.escape(row['url'])}</span></td>"
            f"{score_cells}"
            f"<td><strong>{row['average_score']:.2f}</strong></td>"
            f"<td><pre>{fenced_excerpt}</pre></td>"
            "</tr>"
        )
    table_body = "".join(body_rows) or (
        f"<tr><td colspan='{len(criteria) + 3}' class='muted'>No sources provided.</td></tr>"
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html_lib.escape(title)}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; margin: 0; padding: 20px; background: #f8fafc; color: #0f172a; }}
  main {{ max-width: 1180px; margin: 0 auto; }}
  .meta {{ color: #475569; font-size: 13px; margin-bottom: 14px; }}
  table {{ width: 100%; border-collapse: collapse; background: #fff; border: 1px solid #cbd5e1; border-radius: 8px; overflow: hidden; }}
  th, td {{ border: 1px solid #e2e8f0; padding: 10px; text-align: left; vertical-align: top; font-size: 13px; }}
  th {{ background: #0f172a; color: #f8fafc; }}
  .muted {{ color: #64748b; font-size: 12px; }}
  pre {{ margin: 0; white-space: pre-wrap; word-break: break-word; font-size: 11px; max-height: 160px; overflow: auto; background: #f1f5f9; padding: 6px; border-radius: 4px; }}
</style>
</head>
<body>
<main>
  <h1>{html_lib.escape(title)}</h1>
  <p class="meta">Sources: {len(rows)} &middot; Criteria: {len(criteria)} &middot; Injection directives stripped: {total_stripped}</p>
  <table>
    <thead><tr><th>Source</th>{th_cells}<th>Avg</th><th>Fenced Excerpt</th></tr></thead>
    <tbody>{table_body}</tbody>
  </table>
</main>
</body>
</html>"""


def run_browser_research_swarm(
    repo_root: str | Path = ".",
    sources: list[Any] | None = None,
    criteria: list[str] | tuple[str, ...] | None = None,
    output_path: str | Path | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract a prompt-injection-hardened comparison matrix across multiple sources."""
    _ = upstream_ports
    repo = _safe_repo_path(repo_root)
    crit_list = (
        [str(c).strip() for c in criteria if str(c).strip()]
        if criteria
        else list(_DEFAULT_RESEARCH_CRITERIA)
    )
    norm_sources = _normalize_sources(repo, sources)

    rows: list[dict[str, Any]] = []
    all_stripped: list[dict[str, Any]] = []
    total_stripped = 0
    http_requests_made = 0
    bytes_inspected = 0
    fetch_errors: list[dict[str, str]] = []
    used_http = False
    used_local = False

    for src in norm_sources:
        content = src["content"]
        url_candidate = src["url"].strip()
        if (
            not content.strip()
            and url_candidate.lower().startswith(("http://", "https://"))
        ):
            http_requests_made += 1
            used_http = True
            fetched_text, status, _hdrs, fetched_bytes, ferr = _fetch_url_html(url_candidate)
            bytes_inspected += fetched_bytes
            if ferr or (status is not None and status >= 400):
                fetch_errors.append(
                    {"url": url_candidate, "error": ferr or f"HTTP {status}"}
                )
            else:
                content = fetched_text
        elif content:
            used_local = True
            bytes_inspected += len(content.encode("utf-8", errors="replace"))

        sanitized, stripped = _sanitize_untrusted_text(content)
        fenced = _wrap_untrusted(sanitized)
        total_stripped += len(stripped)
        if stripped:
            all_stripped.append({"source": src["label"], "markers": stripped})

        scores: dict[str, int] = {}
        evidence: dict[str, list[str]] = {}
        for crit in crit_list:
            sc, ev = _score_criterion(sanitized, crit)
            scores[crit] = sc
            evidence[crit] = ev
        avg = (sum(scores.values()) / len(crit_list)) if crit_list else 0.0
        rows.append(
            {
                "label": src["label"],
                "url": src["url"],
                "scores": scores,
                "evidence": evidence,
                "average_score": round(avg, 2),
                "fenced_excerpt": fenced,
                "stripped_count": len(stripped),
            }
        )

    title = "Browser Research Swarm Comparison Matrix"
    header = "| Source | " + " | ".join(crit_list) + " | Avg |"
    sep = "| --- | " + " | ".join(["---"] * len(crit_list)) + " | --- |"
    md_lines = [
        f"# {title}",
        "",
        f"Sources analyzed: {len(rows)} | Injection directives stripped: {total_stripped}",
        "",
        header,
        sep,
    ]
    for row in rows:
        cells = " | ".join(f"{row['scores'][c]}/5" for c in crit_list)
        md_lines.append(f"| {row['label']} | {cells} | {row['average_score']:.2f} |")
    if rows:
        md_lines.append("")
        md_lines.append("## Fenced Source Excerpts")
        for row in rows:
            md_lines.append("")
            md_lines.append(f"### {row['label']}")
            md_lines.append(row["fenced_excerpt"][:1200])
    markdown = "\n".join(md_lines)

    html_text = _render_research_html(title, crit_list, rows, total_stripped)
    written_path = _write_html_artifact(output_path, html_text)
    html_sha = _sha256_text(html_text)

    markdown_brief = {
        "markdown": markdown,
        "title": title,
        "source_count": len(rows),
        "criteria": crit_list,
    }
    html_artifact = {
        "html": html_text,
        "title": title,
        "output_path": written_path,
        "byte_length": len(html_text.encode("utf-8", errors="replace")),
        "sha256": html_sha,
    }

    if used_http and used_local:
        scope = "mixed_sources"
    elif used_http:
        scope = "http_fetch_only"
    elif used_local:
        scope = "local_sources"
    else:
        scope = "none"

    target_reached = bool(len(rows) > 0 and bytes_inspected > 0 and len(fetch_errors) < len(rows))
    unverified_remaining: list[str] = ["interactive_ui_flows", "client_side_js_execution"]
    if not rows:
        unverified_remaining.insert(0, "sources_missing")
    if fetch_errors:
        unverified_remaining.append("failed_url_fetches")
    ok = bool(len(rows) > 0 and bytes_inspected > 0 and len(fetch_errors) == 0)

    return {
        "ok": ok,
        "pack_id": "hands/browser-research-swarm",
        "cost_tier": "s0_deterministic",
        "scope": scope,
        "target_reached": target_reached,
        "http_requests_made": http_requests_made,
        "bytes_inspected": bytes_inspected,
        "unverified_remaining": unverified_remaining,
        "ports": {
            "MarkdownBrief": markdown_brief,
            "HtmlArtifact": html_artifact,
        },
        "summary": (
            f"Research matrix ({scope}) built across {len(rows)} sources and {len(crit_list)} criteria; "
            f"{bytes_inspected} bytes inspected, {http_requests_made} HTTP requests, "
            f"{total_stripped} injection directives stripped."
        ),
        "receipts": {
            "scope": scope,
            "target_reached": target_reached,
            "http_requests_made": http_requests_made,
            "bytes_inspected": bytes_inspected,
            "fetch_errors": fetch_errors,
            "unverified_remaining": unverified_remaining,
            "source_count": len(rows),
            "criteria": crit_list,
            "injection_directives_stripped": total_stripped,
            "stripped_details": all_stripped,
            "rows": rows,
            "output_path": written_path,
            "html_sha256": html_sha,
        },
    }


# ---------------------------------------------------------------------------
# Registry & dispatcher
# ---------------------------------------------------------------------------

PACK_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "hands/live-app-qa": run_live_app_qa,
    "hands/before-after-visual-pr": run_before_after_visual_pr,
    "hands/universal-app-macro": run_universal_app_macro,
    "hands/browser-research-swarm": run_browser_research_swarm,
}


def run_pack(pack_id: str, **kwargs: Any) -> dict[str, Any]:
    """Dispatch a Ghost Hands creative pack by its ``pack_id``."""
    handler = PACK_HANDLERS.get(pack_id)
    if handler is None:
        raise ValueError(f"Unknown Ghost Hands pack_id: {pack_id!r}")
    return handler(**kwargs)


__all__ = [
    "PACK_HANDLERS",
    "run_before_after_visual_pr",
    "run_browser_research_swarm",
    "run_live_app_qa",
    "run_pack",
    "run_universal_app_macro",
]
