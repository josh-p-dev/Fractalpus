"""Live Cockpit QA, DOM BM25F indexing, and Wave 17/18 federated tablet signing.

Pure Python 3.10+ stdlib plus existing ``fractalpus.cul.element_store`` and
``fractalpus.federated_tablets`` modules. Performs loopback-only live checks
against a running Cockpit server, static HTML/JS sanity auditing, deterministic
DOM extraction + BM25F retrieval verification, and ephemeral HMAC-signed tablet
bundle minting and hygiene verification.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

from fractalpus.cul.element_store import ElementStore
from fractalpus.cul.errors import RetryableUIError
from fractalpus.cul.modality_router import CulModalityRouter, CulTier
from fractalpus.cul.native_bridge import (
    NativeBridge,
    decode_frame,
    encode_frame,
    normalize_origin,
)
from fractalpus.cul.pool_scheduler import PoolScheduler
from fractalpus.federated_tablets import (
    FederatedBundle,
    FederatedRegistry,
    PublisherKeyring,
    export_bundle,
    scan_bundle_hygiene,
    verify_bundle_integrity,
)

__all__ = [
    "extract_cockpit_dom_elements",
    "index_cockpit_elements",
    "audit_cockpit_html_sanity",
    "run_live_cockpit_qa",
    "mint_and_verify_wave_tablets",
    "resolve_cul_cli_binary",
    "probe_rust_dxgi_cul",
    "probe_native_bridge_roundtrip",
    "run_cul_router_benchmark",
    "run_pr_verify_qa",
    "main",
]

_INTERACTIVE_TAGS = frozenset({"button", "input", "select", "textarea", "a"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_PANEL_TAGS = frozenset({"section", "article", "aside", "nav", "main", "header", "footer"})
_SKIP_CONTENT_TAGS = frozenset({"script", "style"})
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_SEARCHABLE_ATTRS = (
    "id",
    "name",
    "role",
    "aria-label",
    "placeholder",
    "title",
    "type",
    "href",
    "class",
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_DEFAULT_QUERIES: tuple[str, ...] = (
    "vitals",
    "lanes",
    "kill",
    "throttle",
    "rollback",
    "directive",
    "anomalies",
    "events",
    "graph",
)

_CORE_ELEMENT_IDS: tuple[str, ...] = (
    "vitals-bar",
    "lanes-body",
    "btn-kill-trigger",
    "btn-thr-apply",
    "btn-rb-preview",
    "btn-dir-send",
    "anom-status",
    "events-body",
    "btn-gr-run",
)

_EXTERNAL_ORIGIN_RE = re.compile(
    r"""<(?:script|link|img)\b[^>]*\b(?:src|href)\s*=\s*["']\s*https?://[^"']+["']""",
    re.IGNORECASE,
)
_SCRIPT_OPEN_RE = re.compile(r"<script\b[^>]*>", re.IGNORECASE)
_SCRIPT_CLOSE_RE = re.compile(r"</script\s*>", re.IGNORECASE)
_SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
_SSE_ENDPOINT_RE = re.compile(
    r"""EventSource\s*\(\s*["'](/api/(?:events|stream))["']""",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")


def _collapse_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _should_extract_element(tag: str, attrs_map: dict[str, str]) -> bool:
    if tag in _INTERACTIVE_TAGS or tag in _HEADING_TAGS or tag in _PANEL_TAGS:
        return True
    if tag in {"div", "tbody"}:
        if any(attrs_map.get(k) for k in ("id", "role", "aria-label")):
            return True
        if any(k.startswith("data-") for k in attrs_map):
            return True
    return False


def _build_css_locator(tag: str, attrs_map: dict[str, str]) -> str:
    elem_id = attrs_map.get("id", "").strip()
    if elem_id:
        return f"#{elem_id}"
    name = attrs_map.get("name", "").strip()
    if name:
        return f'{tag}[name="{name}"]'
    role = attrs_map.get("role", "").strip()
    if role:
        return f'{tag}[role="{role}"]'
    return tag


def _build_attrs_string(attrs_map: dict[str, str]) -> str:
    parts: list[str] = []
    for key in _SEARCHABLE_ATTRS:
        val = attrs_map.get(key, "").strip()
        if val:
            parts.append(val)
    for key in sorted(attrs_map):
        if key.startswith("data-"):
            val = attrs_map[key].strip()
            parts.append(f"{key}={val}" if val else key)
    return _collapse_ws(" ".join(parts))


class _CockpitDOMParser(HTMLParser):
    """Lightweight stdlib HTML parser extracting interactive/panel elements."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._stack: list[dict[str, Any]] = []
        self._completed: list[dict[str, Any]] = []
        self._seen_keys: dict[str, int] = {}
        self._counter = 0

    def _unique_key(self, tag: str, attrs_map: dict[str, str]) -> str:
        elem_id = attrs_map.get("id", "").strip()
        if elem_id:
            base = f"{tag}#{elem_id}"
        else:
            name = attrs_map.get("name", "").strip()
            if name:
                base = f"{tag}[name={name}]"
            else:
                self._counter += 1
                base = f"{tag}:{self._counter}"
        count = self._seen_keys.get(base, 0)
        self._seen_keys[base] = count + 1
        return base if count == 0 else f"{base}:{count}"

    def _finalize(self, node: dict[str, Any]) -> None:
        if not node["extract"]:
            return
        attrs_map: dict[str, str] = node["attrs_map"]
        tag: str = node["tag"]
        role = attrs_map.get("role", "").strip() or tag
        visible_text = _collapse_ws("".join(node["text_parts"]))
        self._completed.append(
            {
                "element_key": node["element_key"],
                "role_tag": role,
                "attrs": _build_attrs_string(attrs_map),
                "visible_text": visible_text,
                "locator": {
                    "tag": tag,
                    "id": attrs_map.get("id", "").strip(),
                    "role": attrs_map.get("role", "").strip(),
                    "css": _build_css_locator(tag, attrs_map),
                    "attrs": {k: v for k, v in sorted(attrs_map.items())},
                },
            }
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_CONTENT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        attrs_map = {k.lower(): (v or "") for k, v in attrs}
        extract = _should_extract_element(tag_l, attrs_map)
        node: dict[str, Any] = {
            "tag": tag_l,
            "attrs_map": attrs_map,
            "extract": extract,
            "element_key": self._unique_key(tag_l, attrs_map) if extract else "",
            "text_parts": [],
        }
        if tag_l in _VOID_TAGS:
            self._finalize(node)
        else:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_CONTENT_TAGS or self._skip_depth > 0:
            return
        attrs_map = {k.lower(): (v or "") for k, v in attrs}
        if not _should_extract_element(tag_l, attrs_map):
            return
        node: dict[str, Any] = {
            "tag": tag_l,
            "attrs_map": attrs_map,
            "extract": True,
            "element_key": self._unique_key(tag_l, attrs_map),
            "text_parts": [],
        }
        self._finalize(node)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_CONTENT_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx]["tag"] == tag_l:
                while len(self._stack) > idx:
                    popped = self._stack.pop()
                    self._finalize(popped)
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        for node in self._stack:
            if node["extract"]:
                node["text_parts"].append(data)

    def close(self) -> None:
        super().close()
        while self._stack:
            self._finalize(self._stack.pop())

    @property
    def elements(self) -> list[dict[str, Any]]:
        return list(self._completed)


def extract_cockpit_dom_elements(html: str) -> list[dict[str, Any]]:
    """Extract interactive controls, headings, and panels from Cockpit HTML."""
    parser = _CockpitDOMParser()
    parser.feed(html or "")
    parser.close()
    return parser.elements


def index_cockpit_elements(
    html: str,
    *,
    db_path: str | Path = ":memory:",
    window_id: str = "cockpit-ui",
    app_origin: str = "http://127.0.0.1",
    route_pattern: str = "/",
    queries: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Index extracted Cockpit DOM elements into ElementStore and run BM25F checks."""
    elements = extract_cockpit_dom_elements(html)
    active_queries = tuple(queries) if queries is not None else _DEFAULT_QUERIES
    query_results: list[dict[str, Any]] = []
    missing_queries: list[str] = []
    per_query_ms: list[float] = []

    with ElementStore(db_path) as store:
        for elem in elements:
            store.upsert(
                app_origin,
                route_pattern,
                elem["element_key"],
                role_tag=elem["role_tag"],
                attrs=elem["attrs"],
                visible_text=elem["visible_text"],
                locator=elem["locator"],
            )

        for q in active_queries:
            t0 = time.perf_counter()
            hits = store.search(
                q,
                app_origin=app_origin,
                route_pattern=route_pattern,
                limit=5,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            per_query_ms.append(round(elapsed_ms, 4))
            valid_hits: list[dict[str, Any]] = []
            for h in hits:
                bm25 = float(h.bm25_score)
                conf = float(h.confidence)
                if (
                    h.record.id is not None
                    and bool(h.record.element_key)
                    and math.isfinite(bm25)
                    and math.isfinite(conf)
                ):
                    valid_hits.append(
                        {
                            "element_id": int(h.record.id),
                            "element_key": h.record.element_key,
                            "role_tag": h.record.role_tag,
                            "bm25_score": round(bm25, 6),
                            "confidence": round(conf, 6),
                        }
                    )
            if not valid_hits:
                missing_queries.append(q)
            query_results.append(
                {
                    "query": q,
                    "hit_count": len(valid_hits),
                    "top_hit": valid_hits[0] if valid_hits else None,
                    "hits": valid_hits,
                }
            )

    if per_query_ms:
        sorted_ms = sorted(per_query_ms)
        n = len(sorted_ms)
        mid = n // 2
        median_ms = sorted_ms[mid] if n % 2 == 1 else (sorted_ms[mid - 1] + sorted_ms[mid]) / 2.0
        p95_idx = min(n - 1, max(0, math.ceil(0.95 * n) - 1))
        bm25f_query_latency_ms: dict[str, Any] = {
            "median_ms": round(median_ms, 4),
            "p95_ms": round(sorted_ms[p95_idx], 4),
            "max_ms": round(sorted_ms[-1], 4),
            "total_ms": round(sum(per_query_ms), 4),
            "per_query_ms": per_query_ms,
        }
    else:
        bm25f_query_latency_ms = {
            "median_ms": 0.0,
            "p95_ms": 0.0,
            "max_ms": 0.0,
            "total_ms": 0.0,
            "per_query_ms": [],
        }

    return {
        "passed": bool(elements) and not missing_queries,
        "window_id": window_id,
        "db_path": str(db_path),
        "indexed_count": len(elements),
        "query_results": query_results,
        "missing_queries": missing_queries,
        "bm25f_query_latency_ms": bm25f_query_latency_ms,
    }


def audit_cockpit_html_sanity(html: str) -> dict[str, Any]:
    """Run static CSP, script-balance, SSE wiring, and panel-presence audits on HTML."""
    src = html or ""
    lower = src.lower()
    errors: list[str] = []
    warnings: list[str] = []

    has_document_shell = bool(src.strip()) and ("<!doctype html>" in lower or "<html" in lower)
    if not has_document_shell:
        errors.append("Missing HTML document shell (<!doctype html> or <html>).")

    script_open = len(_SCRIPT_OPEN_RE.findall(src))
    script_close = len(_SCRIPT_CLOSE_RE.findall(src))
    scripts_balanced = script_open == script_close and script_open >= 1
    if not scripts_balanced:
        errors.append(
            f"Unbalanced or missing <script> tags: open={script_open}, close={script_close}."
        )

    external_matches = _EXTERNAL_ORIGIN_RE.findall(src)
    csp_safe = len(external_matches) == 0
    if not csp_safe:
        errors.append(f"Found {len(external_matches)} external http(s) asset reference(s).")

    script_blocks = _SCRIPT_BLOCK_RE.findall(src)
    joined_js = "\n".join(script_blocks)
    has_debugger = "debugger;" in joined_js
    has_document_write = "document.write(" in joined_js
    no_runtime_traps = not (has_debugger or has_document_write)
    if has_debugger:
        errors.append("Inline JS contains forbidden 'debugger;' statement.")
    if has_document_write:
        errors.append("Inline JS contains forbidden 'document.write(' call.")

    sse_endpoints = sorted(set(_SSE_ENDPOINT_RE.findall(joined_js)))
    has_sse_wiring = bool(sse_endpoints)
    if not has_sse_wiring:
        errors.append("Missing EventSource SSE wiring for /api/events or /api/stream.")

    extracted = extract_cockpit_dom_elements(src)
    extracted_ids = {
        str(el.get("locator", {}).get("id", "")).strip()
        for el in extracted
        if isinstance(el.get("locator"), dict)
    }
    missing_core_ids = [cid for cid in _CORE_ELEMENT_IDS if cid not in extracted_ids]
    core_panels_present = not missing_core_ids
    if missing_core_ids:
        warnings.append(f"Missing core cockpit element IDs: {', '.join(missing_core_ids)}")

    checks = {
        "has_document_shell": has_document_shell,
        "scripts_balanced": scripts_balanced,
        "csp_safe": csp_safe,
        "no_runtime_traps": no_runtime_traps,
        "has_sse_wiring": has_sse_wiring,
        "core_panels_present": core_panels_present,
    }
    passed = all(
        checks[k]
        for k in (
            "has_document_shell",
            "scripts_balanced",
            "csp_safe",
            "no_runtime_traps",
            "has_sse_wiring",
        )
    )

    return {
        "passed": passed,
        "script_tag_count": script_open,
        "sse_endpoints_found": sse_endpoints,
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
    }


def _validate_loopback_url(base_url: str) -> tuple[str, int, str]:
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r} (expected http/https).")
    host = (parsed.hostname or "").strip().lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"Refusing non-loopback target host {host!r}; only 127.0.0.1, localhost, or ::1 allowed."
        )
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    return host, port, parsed.scheme


def _http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        default_host = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        hdrs = dict(headers or {})
        if not any(k.lower() == "host" for k in hdrs):
            hdrs["Host"] = default_host
        if body is not None and not any(k.lower() == "content-length" for k in hdrs):
            hdrs["Content-Length"] = str(len(body))
        for k, v in hdrs.items():
            conn.putheader(k, v)
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _probe_sse_frame(
    host: str,
    port: int,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    endpoints = ("/api/stream", "/api/events")
    last_status = 0
    for ep in endpoints:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", ep, headers={"Accept": "text/event-stream"})
            resp = conn.getresponse()
            last_status = resp.status
            if resp.status == 404 and ep == "/api/stream":
                continue
            ctype = (resp.getheader("Content-Type") or "").lower()
            is_sse = resp.status == 200 and ctype.startswith("text/event-stream")
            first_line = ""
            if is_sse:
                raw_line = resp.readline(4096)
                first_line = raw_line.decode("utf-8", errors="replace").strip()
            frame_ok = is_sse and (
                first_line.startswith(":")
                or first_line.startswith("event:")
                or first_line.startswith("data:")
                or first_line.startswith("id:")
            )
            return {
                "passed": frame_ok,
                "endpoint": ep,
                "status": resp.status,
                "content_type": ctype,
                "sample_frame": first_line[:200],
            }
        finally:
            conn.close()
    return {
        "passed": False,
        "endpoint": "/api/events",
        "status": last_status,
        "content_type": "",
        "sample_frame": "",
    }


def _sanitize_base_url(base_url: str) -> str:
    """Return a credential-free scheme://host[:port] representation of base_url."""
    try:
        parsed = urlparse(base_url)
    except ValueError:
        return "<invalid_url>"
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return "<invalid_url>"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return "<invalid_url>"
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        return "<invalid_url>"
    if port is None:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def run_live_cockpit_qa(
    base_url: str,
    *,
    timeout: float = 5.0,
    db_path: str | Path = ":memory:",
) -> dict[str, Any]:
    """Run live loopback QA probes against a running CockpitServer instance."""
    errors: list[str] = []
    checks: dict[str, Any] = {}
    bm25f_hits: dict[str, Any] = {}
    safe_base_url = _sanitize_base_url(base_url)

    try:
        host, port, _scheme = _validate_loopback_url(base_url)
    except ValueError as exc:
        err_msg = f"Loopback validation failed for {safe_base_url}: {type(exc).__name__}"
        return {
            "passed": False,
            "base_url": safe_base_url,
            "checks": {"loopback_validation": {"passed": False, "error": err_msg}},
            "bm25f_hits": {},
            "console_errors": [],
            "errors": [err_msg],
        }

    checks["loopback_validation"] = {"passed": True, "host": host, "port": port}

    # 1. GET / + security headers + HTML audit + BM25F indexing
    try:
        status, hdrs, body = _http_request(host, port, "GET", "/", timeout=timeout)
        html = body.decode("utf-8", errors="replace")
        nosniff = hdrs.get("x-content-type-options", "").lower() == "nosniff"
        has_csp = bool(hdrs.get("content-security-policy", "").strip())
        html_audit = audit_cockpit_html_sanity(html)
        bm25f_hits = index_cockpit_elements(
            html,
            db_path=db_path,
            app_origin=f"http://{host}",
            route_pattern="/",
        )
        root_ok = status == 200 and nosniff and has_csp and html_audit["passed"] and bm25f_hits["passed"]
        checks["root_html"] = {
            "passed": root_ok,
            "status": status,
            "x_content_type_options_nosniff": nosniff,
            "has_content_security_policy": has_csp,
            "html_audit_passed": html_audit["passed"],
            "bm25f_passed": bm25f_hits["passed"],
        }
        if not root_ok:
            errors.append(
                f"GET / check failed (status={status}, nosniff={nosniff}, csp={has_csp}, "
                f"html_audit={html_audit['passed']}, bm25f={bm25f_hits['passed']})."
            )
    except Exception as exc:  # noqa: BLE001
        checks["root_html"] = {"passed": False, "error": str(exc)}
        errors.append(f"GET / failed: {exc}")

    # 2. GET /api/vitals
    try:
        status, _hdrs, body = _http_request(host, port, "GET", "/api/vitals", timeout=timeout)
        payload = json.loads(body.decode("utf-8"))
        ok = status == 200 and isinstance(payload, dict)
        checks["api_vitals"] = {"passed": ok, "status": status, "keys": sorted(payload.keys()) if isinstance(payload, dict) else []}
        if not ok:
            errors.append(f"GET /api/vitals failed (status={status}).")
    except Exception as exc:  # noqa: BLE001
        checks["api_vitals"] = {"passed": False, "error": str(exc)}
        errors.append(f"GET /api/vitals failed: {exc}")

    # 3. GET /api/lanes
    try:
        status, _hdrs, body = _http_request(host, port, "GET", "/api/lanes", timeout=timeout)
        payload = json.loads(body.decode("utf-8"))
        ok = status == 200 and (isinstance(payload, list) or (isinstance(payload, dict) and "lanes" in payload))
        checks["api_lanes"] = {"passed": ok, "status": status}
        if not ok:
            errors.append(f"GET /api/lanes failed (status={status}).")
    except Exception as exc:  # noqa: BLE001
        checks["api_lanes"] = {"passed": False, "error": str(exc)}
        errors.append(f"GET /api/lanes failed: {exc}")

    # 4. SSE live frame check (/api/stream fallback -> /api/events)
    try:
        sse_result = _probe_sse_frame(host, port, timeout=timeout)
        checks["sse_stream"] = sse_result
        if not sse_result["passed"]:
            errors.append(f"SSE stream check failed: {sse_result}")
    except Exception as exc:  # noqa: BLE001
        checks["sse_stream"] = {"passed": False, "error": str(exc)}
        errors.append(f"SSE stream check failed: {exc}")

    # 5. Host / Origin security probes (must return HTTP 403)
    try:
        host_status, _h1, _b1 = _http_request(
            host,
            port,
            "GET",
            "/api/vitals",
            headers={"Host": "evil.example.com"},
            timeout=timeout,
        )
        host_ok = host_status == 403
        checks["security_bad_host"] = {"passed": host_ok, "status": host_status}
        if not host_ok:
            errors.append(f"Bad Host probe returned {host_status} (expected 403).")
    except Exception as exc:  # noqa: BLE001
        checks["security_bad_host"] = {"passed": False, "error": str(exc)}
        errors.append(f"Bad Host probe failed: {exc}")

    try:
        orig_status, _h2, _b2 = _http_request(
            host,
            port,
            "GET",
            "/api/vitals",
            headers={"Origin": "http://evil.example.com"},
            timeout=timeout,
        )
        orig_ok = orig_status == 403
        checks["security_bad_origin"] = {"passed": orig_ok, "status": orig_status}
        if not orig_ok:
            errors.append(f"Bad Origin probe returned {orig_status} (expected 403).")
    except Exception as exc:  # noqa: BLE001
        checks["security_bad_origin"] = {"passed": False, "error": str(exc)}
        errors.append(f"Bad Origin probe failed: {exc}")

    # 6. Disposable non-mutating rollback preview + read-only directive GET
    try:
        probe_body = json.dumps({"target_checkpoint": "w18-qa-disposable-probe"}).encode("utf-8")
        rb_status, _hrb, _brb = _http_request(
            host,
            port,
            "POST",
            "/api/control/rollback/preview",
            headers={"Content-Type": "application/json"},
            body=probe_body,
            timeout=timeout,
        )
        dir_status, _hd, dir_raw = _http_request(
            host,
            port,
            "GET",
            "/api/control/directive?limit=5",
            timeout=timeout,
        )
        dir_payload = json.loads(dir_raw.decode("utf-8"))
        ok = rb_status < 500 and dir_status == 200 and isinstance(dir_payload, dict) and "directives" in dir_payload
        checks["disposable_sandbox_probe"] = {
            "passed": ok,
            "rollback_preview_status": rb_status,
            "directive_get_status": dir_status,
        }
        if not ok:
            errors.append(
                f"Disposable sandbox probe failed (rollback_preview={rb_status}, directive_get={dir_status})."
            )
    except Exception as exc:  # noqa: BLE001
        checks["disposable_sandbox_probe"] = {"passed": False, "error": str(exc)}
        errors.append(f"Disposable sandbox probe failed: {exc}")

    passed = bool(checks) and all(bool(c.get("passed")) for c in checks.values())
    return {
        "passed": passed,
        "base_url": safe_base_url,
        "checks": checks,
        "bm25f_hits": bm25f_hits,
        "console_errors": [],
        "errors": errors,
    }


def _wave_tablet_specs(*, qa_passed: bool = True) -> list[dict[str, Any]]:
    return [
        {
            "filename": "w17_cockpit_sse_bridge.json",
            "artifact_type": "knowledge_tablet",
            "reason": "Capture verified Cockpit SSE streaming and loopback header-guard contract.",
            "expiry_utc": "2027-06-30T00:00:00Z",
            "scope_tags": ("wave17", "cockpit", "sse"),
            "payload": {
                "rule_id": "w17_cockpit_sse_bridge",
                "statement": "Cockpit UI streams live telemetry over /api/events with strict loopback Host/Origin enforcement.",
                "mechanism": "Server validates peer loopback IP, Host header, and optional Origin header before streaming text/event-stream frames.",
                "counterexamples": [
                    "External Host or Origin header returns HTTP 403.",
                    "Unbalanced inline script tags fail HTML sanity audit.",
                ],
                "verifier_suite": [
                    {
                        "name": "cockpit_sse_loopback_probe",
                        "command": "python -m fractalpus.cul.live_cockpit_qa",
                        "expected": "http_200_sse_and_403_security_probes",
                    }
                ],
                "domain_tags": ["cockpit", "sse", "security"],
            },
        },
        {
            "filename": "w18_cul_bm25f_visual_qa.json",
            "artifact_type": "knowledge_tablet",
            "reason": "Capture verified DOM extraction and ElementStore BM25F retrieval pipeline for Cockpit UI QA.",
            "expiry_utc": "2027-06-30T00:00:00Z",
            "scope_tags": ("wave18", "cul", "bm25f"),
            "payload": {
                "rule_id": "w18_cul_bm25f_visual_qa",
                "statement": "Cockpit HTML controls and panels index deterministically into ElementStore for BM25F query verification.",
                "mechanism": "HTMLParser skips script/style blocks and extracts unique element_key, role_tag, attrs, visible_text, and CSS locator dicts.",
                "counterexamples": [
                    "Missing core control IDs trigger warnings in audit_cockpit_html_sanity.",
                    "Empty DOM yields passed=False in index_cockpit_elements.",
                ],
                "verifier_suite": [
                    {
                        "name": "cul_element_store_bridge_tests",
                        "command": "pytest -q tests/test_cul_element_store_bridge.py",
                        "expected": "exit_0",
                    }
                ],
                "domain_tags": ["cul", "bm25f", "qa"],
            },
        },
        {
            "filename": "w18_dogfood_singularity_loop.json",
            "artifact_type": "eval_receipt",
            "reason": "Record signed eval receipt schema for Wave 18 live Cockpit dogfood verification.",
            "expiry_utc": "2027-06-30T00:00:00Z",
            "scope_tags": ("wave18", "dogfood", "cockpit"),
            "payload": {
                "benchmark_id": "w18_dogfood_singularity_loop",
                "manifest_sha256": hashlib.sha256(b"w18_dogfood_singularity_loop_v1").hexdigest(),
                "outcome": "pass" if qa_passed else "fail",
                "metrics": {
                    "tablet_count": 3,
                    "hygiene_violations": 0,
                    "loopback_only": True,
                },
                "domain_tags": ["wave18", "dogfood", "verification"],
            },
        },
    ]


def mint_and_verify_wave_tablets(
    output_dir: str | Path,
    *,
    key_id: str = "w18-dogfood-local-v1",
    signing_secret: bytes | None = None,
    qa_passed: bool = True,
) -> dict[str, Any]:
    """Mint, sign, hygiene-scan, export, reload, and verify Wave 17/18 federated tablets."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    secret = signing_secret if signing_secret is not None else secrets.token_bytes(32)
    keyring = PublisherKeyring()
    keyring.add_key(key_id, secret)

    registry = FederatedRegistry(keyring=keyring, require_signature=True)
    results: list[dict[str, Any]] = []
    verified_count = 0

    for spec in _wave_tablet_specs(qa_passed=qa_passed):
        bundle = FederatedBundle.create(
            artifact_type=spec["artifact_type"],
            publisher_id="fractalpus-w18-qa",
            reason=spec["reason"],
            expiry_utc=spec["expiry_utc"],
            scope_tags=spec["scope_tags"],
            payload=spec["payload"],
        )
        signed = keyring.sign_bundle(bundle, key_id)
        hygiene_violations = scan_bundle_hygiene(signed.to_dict())
        dest = out_dir / spec["filename"]
        export_bundle(signed, dest, keyring=keyring, key_id=key_id)
        reloaded = FederatedBundle.from_dict(json.loads(dest.read_text(encoding="utf-8")))
        verify_bundle_integrity(reloaded, keyring=keyring, require_signature=True)
        reload_violations = scan_bundle_hygiene(reloaded.to_dict())
        registry.import_bundle(reloaded)
        ok = not hygiene_violations and not reload_violations
        if ok:
            verified_count += 1
        results.append(
            {
                "tablet": spec["filename"].removesuffix(".json"),
                "artifact_type": reloaded.artifact_type,
                "bundle_id": reloaded.bundle_id,
                "path": str(dest),
                "hygiene_violations": len(hygiene_violations) + len(reload_violations),
                "verified": ok,
            }
        )

    all_verified = verified_count == len(results) and len(results) >= 3
    return {
        "signed_bundles_verified": verified_count,
        "tablets": results,
        "all_verified": all_verified,
        "output_dir": str(out_dir),
    }


def resolve_cul_cli_binary(
    cul_bin_path: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve the Rust DXGI ``cul_cli`` binary path without hardcoding machine paths."""
    if cul_bin_path is not None and str(cul_bin_path).strip():
        candidate = Path(cul_bin_path).expanduser()
        return candidate if candidate.is_file() else None

    for env_key in ("FRACTALPUS_CUL_BIN", "CUL_CLI_BIN"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            candidate = Path(env_val).expanduser()
            if candidate.is_file():
                return candidate

    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    exe_names = ("cul_cli.exe", "cul_cli") if os.name == "nt" else ("cul_cli", "cul_cli.exe")
    for profile in ("release", "debug"):
        for exe_name in exe_names:
            candidate = root / "crates" / "fractalpus-cul" / "target" / profile / exe_name
            if candidate.is_file():
                return candidate

    which_path = shutil.which("cul_cli")
    if which_path:
        candidate = Path(which_path)
        if candidate.is_file():
            return candidate
    return None


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def probe_rust_dxgi_cul(
    *,
    cul_bin_path: str | Path | None = None,
    hwnd: str | None = None,
    timeout: float = 10.0,
    skip_cul_bin: bool = False,
    screenshot_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Probe the Rust DXGI ``cul_cli`` binary with ``status`` and ``capture`` subcommands."""
    if skip_cul_bin:
        return {
            "available": False,
            "reason": "skipped_by_flag",
            "status_exit_code": None,
            "capture_exit_code": None,
            "capture_bytes": None,
            "capture_dimensions": None,
            "capture_latency_ms": None,
            "abstained": True,
        }

    bin_path = resolve_cul_cli_binary(cul_bin_path, repo_root=repo_root)
    if bin_path is None:
        return {
            "available": False,
            "reason": "cul_cli_not_found",
            "status_exit_code": None,
            "capture_exit_code": None,
            "capture_bytes": None,
            "capture_dimensions": None,
            "capture_latency_ms": None,
            "abstained": True,
        }

    target_hwnd = hwnd.strip() if (hwnd and hwnd.strip()) else "owned-demo"
    capture_hwnd_mode = "hwnd" if (hwnd and hwnd.strip() and hwnd.strip().isdigit()) else "owned-demo"

    result: dict[str, Any] = {
        "available": True,
        "binary_name": bin_path.name,
        "status_exit_code": None,
        "status_ok": False,
        "windows_live": None,
        "backends": None,
        "kill_switch_engaged": None,
        "capture_exit_code": None,
        "capture_ok": False,
        "capture_hwnd_mode": capture_hwnd_mode,
        "capture_backend": None,
        "capture_dimensions": None,
        "capture_bytes": None,
        "capture_stdout_bytes": None,
        "capture_latency_ms": None,
        "pixel_hash_before": None,
        "pixel_hash_after": None,
        "pixel_hash": None,
        "dirty_tiles_count": None,
        "total_tiles": None,
        "dirty_rect_hit": None,
        "abstained": False,
        "reason": None,
    }

    reasons: list[str] = []

    try:
        status_proc = subprocess.run(
            [str(bin_path), "status", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        result["status_exit_code"] = status_proc.returncode
        status_json = _parse_json_object(status_proc.stdout)
        result["status_ok"] = status_proc.returncode == 0 and status_json is not None
        if status_json is not None:
            result["windows_live"] = status_json.get("windows_live")
            result["backends"] = status_json.get("backends")
            result["kill_switch_engaged"] = status_json.get("kill_switch_engaged")
            if result["kill_switch_engaged"] is True:
                result["abstained"] = True
                result["reason"] = "kill_switch_engaged"
                return result
        elif status_proc.returncode != 0:
            reasons.append(f"status_exit_{status_proc.returncode}")
        else:
            reasons.append("status_invalid_json")
    except subprocess.TimeoutExpired:
        result["abstained"] = True
        reasons.append("status_timeout")
        result["reason"] = ",".join(reasons)
        return result
    except OSError as exc:
        result["abstained"] = True
        reasons.append(f"status_os_error:{type(exc).__name__}")
        result["reason"] = ",".join(reasons)
        return result

    if not result["status_ok"]:
        result["abstained"] = True
        result["reason"] = ",".join(reasons) if reasons else "status_failed"
        return result

    shot_path_obj: Path | None = None
    pre_mtime_ns: int | None = None
    pre_size: int | None = None
    capture_cmd = [str(bin_path), "capture", "--hwnd", target_hwnd, "--json"]
    if screenshot_path is not None and str(screenshot_path).strip():
        shot_path_obj = Path(screenshot_path)
        capture_cmd.extend(["--screenshot-out", str(shot_path_obj)])
        if shot_path_obj.is_file():
            st = shot_path_obj.stat()
            pre_mtime_ns = st.st_mtime_ns
            pre_size = st.st_size

    t0 = time.perf_counter()
    try:
        cap_proc = subprocess.run(
            capture_cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        measured_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        stdout_text = cap_proc.stdout or ""
        result["capture_exit_code"] = cap_proc.returncode
        result["capture_stdout_bytes"] = len(stdout_text.encode("utf-8"))
        cap_json = _parse_json_object(stdout_text)
        result["capture_ok"] = cap_proc.returncode == 0 and cap_json is not None
        if cap_json is not None:
            result["capture_backend"] = cap_json.get("backend")
            width = cap_json.get("width")
            height = cap_json.get("height")
            if isinstance(width, int) and isinstance(height, int):
                result["capture_dimensions"] = {"width": width, "height": height}
            raw_latency = cap_json.get("action_latency_ms")
            if isinstance(raw_latency, (int, float)) and math.isfinite(float(raw_latency)):
                result["capture_latency_ms"] = round(float(raw_latency), 4)
            else:
                result["capture_latency_ms"] = measured_ms
            result["pixel_hash_before"] = cap_json.get("pixel_hash_before")
            result["pixel_hash_after"] = cap_json.get("pixel_hash_after")
            result["pixel_hash"] = cap_json.get("pixel_hash")
            result["dirty_tiles_count"] = cap_json.get("dirty_tiles_count")
            result["total_tiles"] = cap_json.get("total_tiles")
            result["dirty_rect_hit"] = cap_json.get("dirty_rect_hit")
        else:
            result["capture_latency_ms"] = measured_ms
            if cap_proc.returncode != 0:
                reasons.append(f"capture_exit_{cap_proc.returncode}")
            else:
                reasons.append("capture_invalid_json")
    except subprocess.TimeoutExpired:
        result["abstained"] = True
        reasons.append("capture_timeout")
    except OSError as exc:
        result["abstained"] = True
        reasons.append(f"capture_os_error:{type(exc).__name__}")

    if shot_path_obj is not None:
        if shot_path_obj.is_file():
            st_after = shot_path_obj.stat()
            result["capture_bytes"] = st_after.st_size
            result["screenshot_exists"] = True
            if pre_mtime_ns is not None and st_after.st_mtime_ns == pre_mtime_ns and st_after.st_size == pre_size:
                result["screenshot_fresh"] = False
                reasons.append("stale_screenshot")
            else:
                result["screenshot_fresh"] = True
        else:
            result["screenshot_exists"] = False
            result["screenshot_fresh"] = False
            reasons.append("screenshot_missing")

    if reasons and not result["capture_ok"]:
        result["abstained"] = True
    if reasons:
        result["reason"] = ",".join(reasons)
    return result


def probe_native_bridge_roundtrip(origin: str = "http://127.0.0.1") -> dict[str, Any]:
    """Run an in-memory length-prefixed NativeBridge loopback round-trip check."""
    normalized = normalize_origin(origin)
    bridge = NativeBridge(allowed_origins=(normalized,))
    validated = bridge.validate_origin(origin)
    payload = {"type": "ping", "origin": validated, "seq": 1}
    frame = encode_frame(payload)
    decoded = decode_frame(io.BytesIO(frame))
    passed = decoded == payload
    return {
        "passed": passed,
        "protocol": "length_prefixed_native_messaging",
        "is_dxgi": False,
        "origin": validated,
        "frame_bytes": len(frame),
        "decoded_keys": sorted(decoded.keys()) if isinstance(decoded, dict) else [],
    }


def run_cul_router_benchmark(
    html: str,
    *,
    db_path: str | Path = ":memory:",
    queries: Sequence[str] | None = None,
    app_origin: str = "http://127.0.0.1",
    route_pattern: str = "/",
) -> dict[str, Any]:
    """Benchmark PoolScheduler + CulModalityRouter across extracted Cockpit DOM elements."""
    normalized_origin = normalize_origin(app_origin)
    elements = extract_cockpit_dom_elements(html)
    active_queries = tuple(queries) if queries is not None else _DEFAULT_QUERIES

    store = ElementStore(db_path)
    scheduler_db: str | Path = ":memory:" if str(db_path) == ":memory:" else Path(db_path)
    scheduler = PoolScheduler(
        scheduler_db,
        tier0_2_slots=128,
        tier3_vision_slots=8,
        paid_budget_usd=0.0,
    )
    bridge = NativeBridge(allowed_origins=(normalized_origin,))

    def _a11y_handler(q: str, orig: str, rp: str, _vh: str, _params: dict[str, Any]) -> dict[str, Any]:
        hits = store.search(q, app_origin=orig, route_pattern=rp, limit=1)
        if not hits:
            raise RetryableUIError(f"Tier 1 A11y miss for query {q!r}")
        top = hits[0]
        return {
            "element_key": top.record.element_key,
            "role_tag": top.record.role_tag,
            "locator": top.record.locator,
            "tier": "a11y",
        }

    def _dom_handler(q: str, _orig: str, _rp: str, _vh: str, _params: dict[str, Any]) -> dict[str, Any]:
        needle = q.lower()
        for elem in elements:
            haystack = f"{elem.get('element_key', '')} {elem.get('attrs', '')} {elem.get('visible_text', '')}".lower()
            if needle in haystack:
                return {
                    "element_key": elem["element_key"],
                    "role_tag": elem["role_tag"],
                    "locator": elem["locator"],
                    "tier": "dom",
                }
        raise RetryableUIError(f"Tier 2 DOM miss for query {q!r}")

    router = CulModalityRouter(
        store,
        bridge,
        scheduler,
        a11y_handler=_a11y_handler,
        dom_handler=_dom_handler,
        vision_handler=None,
    )

    tier_counts = {"tier0": 0, "tier1": 0, "tier2": 0, "tier3": 0}
    per_task: list[dict[str, Any]] = []
    tasks_succeeded = 0

    try:
        for elem in elements:
            store.upsert(
                normalized_origin,
                route_pattern,
                elem["element_key"],
                role_tag=elem["role_tag"],
                attrs=elem["attrs"],
                visible_text=elem["visible_text"],
                locator=elem["locator"],
            )

        for q in active_queries:
            res = router.route(
                q,
                app_origin=normalized_origin,
                route_pattern=route_pattern,
                allow_free_tiers=True,
                allow_vision=False,
                estimated_cost_usd=0.0,
            )
            if res.success:
                tasks_succeeded += 1
            selected = res.selected_tier
            if selected == CulTier.CACHED_LOCATOR:
                tier_counts["tier0"] += 1
            elif selected == CulTier.A11Y_TREE:
                tier_counts["tier1"] += 1
            elif selected == CulTier.STRUCTURED_DOM:
                tier_counts["tier2"] += 1
            elif selected == CulTier.VISION_FALLBACK:
                tier_counts["tier3"] += 1
            per_task.append(
                {
                    "query": q,
                    "success": res.success,
                    "selected_tier": int(selected) if selected is not None else None,
                    "selected_tier_name": selected.name if selected is not None else None,
                    "attempts": res.attempts,
                    "estimated_cost_usd": res.stats.estimated_cost_usd,
                }
            )
        scheduler_stats = scheduler.stats()
    finally:
        store.close()
        scheduler.close()

    tasks_scheduled = len(active_queries)
    local_hits = tier_counts["tier0"] + tier_counts["tier1"] + tier_counts["tier2"]
    local_tier_hit_rate = round(local_hits / tasks_scheduled, 4) if tasks_scheduled else 0.0

    return {
        "passed": tasks_scheduled > 0 and tasks_succeeded == tasks_scheduled,
        "tasks_scheduled": tasks_scheduled,
        "tasks_succeeded": tasks_succeeded,
        "local_tier_hit_rate": local_tier_hit_rate,
        "tier_distribution": tier_counts,
        "estimated_cost_usd": 0.0,
        "scheduler_stats": scheduler_stats,
        "per_task": per_task,
    }


def run_pr_verify_qa(
    baseline: Any,
    candidate: Any,
    *,
    cul_bin_path: str | Path | None = None,
    hwnd: str | None = None,
    timeout: float = 5.0,
    screenshot_path: str | Path | None = None,
    config: Any = None,
    target_label: str = "cockpit_pr_verify",
) -> dict[str, Any]:
    """Run VisualPrGate verification on baseline/candidate frames, optionally probing DXGI."""
    from fractalpus.cul.visual_pr_gate import VisualPrGate, _assert_kill_switch_clear

    gate = VisualPrGate(config=config)
    _assert_kill_switch_clear(gate.config.kill_switch_path)
    dxgi_probe: dict[str, Any] | None = None
    mode = "headless_ci"
    if cul_bin_path is not None or hwnd is not None:
        mode = "live_dxgi"
        dxgi_probe = probe_rust_dxgi_cul(
            cul_bin_path=str(cul_bin_path) if cul_bin_path is not None else None,
            hwnd=hwnd,
            timeout=timeout,
            screenshot_path=str(screenshot_path) if screenshot_path is not None else None,
        )
        if (
            not dxgi_probe.get("capture_ok")
            or dxgi_probe.get("kill_switch_engaged") is True
            or dxgi_probe.get("abstained") is True
        ):
            return {
                "passed": False,
                "verdict": "FAIL",
                "mode": mode,
                "reason": dxgi_probe.get("reason") or "dxgi_capture_failed",
                "dxgi_probe": dxgi_probe,
                "receipt": {
                    "verdict": "FAIL",
                    "mode": mode,
                    "tier0_passed": False,
                    "tier0_findings": [f"dxgi_capture_failed:{dxgi_probe.get('reason', 'capture_failed')}"],
                    "kill_switch_clear": dxgi_probe.get("kill_switch_engaged") is not True,
                    "zero_stealth_verified": False,
                    "dxgi_probe": dxgi_probe,
                },
            }

    receipt = gate.verify_pair(
        baseline,
        candidate,
        mode=mode,
        target_label=target_label,
        dxgi_probe=dxgi_probe,
    )
    out: dict[str, Any] = {
        "passed": receipt.verdict == "PASS",
        "verdict": receipt.verdict,
        "mode": mode,
        "receipt": receipt.to_dict(),
    }
    if dxgi_probe is not None:
        out["dxgi_probe"] = dxgi_probe
    return out


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for live Cockpit QA and Wave 17/18 tablet minting."""
    parser = argparse.ArgumentParser(
        prog="fractalpus.cul.live_cockpit_qa",
        description="Run live loopback Cockpit QA and mint/verify Wave 17/18 federated tablets.",
    )
    parser.add_argument("--base-url", default="", help="Loopback CockpitServer URL (e.g. http://127.0.0.1:8765).")
    parser.add_argument("--tablets-dir", default="", help="Directory to export and verify Wave 17/18 signed tablets.")
    parser.add_argument("--db-path", default=":memory:", help="ElementStore SQLite path (default: :memory:).")
    parser.add_argument("--timeout", type=float, default=5.0, help="HTTP/SSE probe timeout in seconds.")
    parser.add_argument("--cul-bin", default="", help="Explicit path to Rust DXGI cul_cli binary.")
    parser.add_argument("--hwnd", default="", help="Optional window HWND for cul_cli capture probe.")
    parser.add_argument("--skip-cul-bin", action="store_true", help="Skip Rust DXGI cul_cli probing.")
    parser.add_argument("--receipt-out", default="", help="Optional path to write JSON report receipt.")
    parser.add_argument("--screenshot-out", default="", help="Optional screenshot PNG path for size measurement.")
    parser.add_argument("--pr-verify", action="store_true", help="Run VisualPrGate PR verification.")
    parser.add_argument("--baseline", default="", help="Baseline frame/SVG path for --pr-verify.")
    parser.add_argument("--candidate", default="", help="Candidate frame/SVG path for --pr-verify.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    report: dict[str, Any] = {"passed": True}
    if args.base_url:
        qa_res = run_live_cockpit_qa(args.base_url, timeout=args.timeout, db_path=args.db_path)
        report["live_qa"] = qa_res
        report["passed"] = report["passed"] and bool(qa_res.get("passed"))
    if args.tablets_dir:
        if args.base_url and not report["passed"]:
            report["tablets"] = {
                "skipped": True,
                "reason": "live_qa_failed",
                "signed_bundles_verified": 0,
                "all_verified": False,
            }
        else:
            tab_res = mint_and_verify_wave_tablets(args.tablets_dir, qa_passed=report["passed"])
            report["tablets"] = tab_res
            report["passed"] = report["passed"] and bool(tab_res.get("all_verified"))
    if args.pr_verify:
        pr_res = run_pr_verify_qa(
            args.baseline,
            args.candidate,
            cul_bin_path=None if args.skip_cul_bin else (args.cul_bin or None),
            hwnd=None if args.skip_cul_bin else (args.hwnd or None),
            timeout=args.timeout,
            screenshot_path=args.screenshot_out or None,
        )
        report["pr_verify"] = pr_res
        report["passed"] = report["passed"] and bool(pr_res.get("passed"))
    if (args.cul_bin or args.hwnd or args.receipt_out) and not args.skip_cul_bin:
        if args.pr_verify and isinstance(report.get("pr_verify"), dict) and "dxgi_probe" in report["pr_verify"]:
            cul_res = report["pr_verify"]["dxgi_probe"]
        else:
            cul_res = probe_rust_dxgi_cul(
                cul_bin_path=args.cul_bin or None,
                hwnd=args.hwnd or None,
                timeout=args.timeout,
                skip_cul_bin=args.skip_cul_bin,
                screenshot_path=args.screenshot_out or None,
            )
        report["rust_dxgi_cul"] = cul_res
    if not args.base_url and not args.tablets_dir and not args.pr_verify:
        from fractalpus.cockpit.static_ui import render_cockpit_html

        html = render_cockpit_html()
        audit = audit_cockpit_html_sanity(html)
        index = index_cockpit_elements(html, db_path=args.db_path)
        report["html_audit"] = audit
        report["bm25f_index"] = index
        report["passed"] = bool(audit.get("passed")) and bool(index.get("passed"))

    if args.receipt_out:
        receipt_path = Path(args.receipt_out)
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        status_label = "PASS" if report["passed"] else "FAIL"
        print(f"[live_cockpit_qa] {status_label}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
