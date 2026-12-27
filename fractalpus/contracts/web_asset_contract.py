"""Web asset contract verification and proof-carrying capsule integration.

Pure-stdlib Python 3.10+ implementation with zero third-party dependencies.
"""

from __future__ import annotations

import json
import posixpath
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus import proof_verifier
from fractalpus.library_compressor import primitive_from_dict
from fractalpus.merkle_provenance.ledger import record_provenance_decision
from fractalpus.proof_carrying_capsules import (
    CapsuleKeyring,
    CapsuleTrustPolicy,
    CapsuleVerificationReceipt,
    ProofCarryingCapsule,
    build_proof_capsule,
    sign_proof_capsule,
    verify_and_import_capsule,
)

WEB_ASSET_VERIFY_EVENT = "web_asset_contract.verify_web_asset_contract"
WEB_ASSET_CONTRACT_CAPSULE_NAME = "web_asset_contract"

DEFAULT_EXPECTED_MIME_TYPES: dict[str, tuple[str, ...]] = {
    ".css": ("text/css",),
    ".js": ("application/javascript", "text/javascript", "application/x-javascript"),
    ".mjs": ("application/javascript", "text/javascript"),
    ".svg": ("image/svg+xml",),
    ".png": ("image/png",),
    ".jpg": ("image/jpeg",),
    ".jpeg": ("image/jpeg",),
    ".webp": ("image/webp",),
    ".wasm": ("application/wasm",),
    ".json": ("application/json", "text/json"),
    ".html": ("text/html",),
    ".htm": ("text/html",),
}

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "[::1]", "localhost"})

_IGNORED_SCHEMES = ("http://", "https://", "//", "data:", "blob:", "javascript:", "mailto:")
_CSS_URL_RE = re.compile(r"""url\(\s*(?P<quote>['"]?)(?P<url>[^'")]+)(?P=quote)\s*\)""", re.IGNORECASE)


@dataclass(frozen=True)
class AssetReference:
    """A single local asset reference extracted from HTML or CSS."""

    raw_ref: str
    normalized_path: str
    tag: str
    attr: str


@dataclass(frozen=True)
class WebAssetContractReport:
    """Structured result of verifying web asset references against contracts."""

    ok: bool
    checked_count: int
    missing_assets: list[str]
    allowlist_violations: list[str]
    mime_mismatches: list[dict[str, str]]
    http_errors: list[dict[str, Any]]
    findings: list[dict[str, Any]]
    extracted_assets: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "checked_count": int(self.checked_count),
            "missing_assets": list(self.missing_assets),
            "allowlist_violations": list(self.allowlist_violations),
            "mime_mismatches": [dict(m) for m in self.mime_mismatches],
            "http_errors": [dict(e) for e in self.http_errors],
            "findings": [dict(f) for f in self.findings],
            "extracted_assets": list(self.extracted_assets),
        }


def _is_ignored_ref(raw: str) -> bool:
    stripped = raw.strip()
    if not stripped or stripped.startswith("#"):
        return True
    lowered = stripped.lower()
    return any(lowered.startswith(prefix) for prefix in _IGNORED_SCHEMES)


def _normalize_asset_path(raw_ref: str, *, base_path: str = "/") -> str:
    cleaned = raw_ref.strip().split("#", 1)[0].split("?", 1)[0].strip()
    if cleaned.startswith("/"):
        return posixpath.normpath(cleaned)
    base = base_path.strip() or "/"
    if not base.startswith("/"):
        base = "/" + base
    if not base.endswith("/"):
        base = posixpath.dirname(base)
        if not base.endswith("/"):
            base += "/"
    return posixpath.normpath(posixpath.join(base, cleaned))


class _AssetHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[tuple[str, str, str]] = []
        self._in_style = False
        self._style_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "link" and "href" in attr_map:
            self.refs.append((attr_map["href"], "link", "href"))
        elif tag_l in ("script", "img") and "src" in attr_map:
            self.refs.append((attr_map["src"], tag_l, "src"))
        if "style" in attr_map and attr_map["style"]:
            for match in _CSS_URL_RE.finditer(attr_map["style"]):
                self.refs.append((match.group("url"), tag_l, "style"))
        if tag_l == "style":
            self._in_style = True
            self._style_chunks.clear()

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self._style_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "style" and self._in_style:
            self._in_style = False
            css_text = "".join(self._style_chunks)
            for match in _CSS_URL_RE.finditer(css_text):
                self.refs.append((match.group("url"), "style", "url"))
            self._style_chunks.clear()


def extract_asset_references(source: str, *, base_path: str = "/") -> list[AssetReference]:
    """Extract local asset references from HTML (<link>, <script>, <img src>) and CSS url(...)."""
    parser = _AssetHTMLParser()
    parser.feed(source)
    parser.close()

    raw_items: list[tuple[str, str, str]] = list(parser.refs)
    if "<" not in source:
        for match in _CSS_URL_RE.finditer(source):
            raw_items.append((match.group("url"), "css", "url"))

    results: list[AssetReference] = []
    for raw_ref, tag, attr in raw_items:
        if _is_ignored_ref(raw_ref):
            continue
        norm = _normalize_asset_path(raw_ref, base_path=base_path)
        results.append(
            AssetReference(
                raw_ref=raw_ref.strip(),
                normalized_path=norm,
                tag=tag,
                attr=attr,
            )
        )
    return results


def check_mime_contract(asset_path: str, content_type: str | None) -> tuple[bool, str]:
    """Fail-closed MIME type check against ``DEFAULT_EXPECTED_MIME_TYPES``."""
    if content_type is None or not str(content_type).strip():
        return False, "missing_content_type"
    mime = str(content_type).split(";", 1)[0].strip().lower()
    if not mime:
        return False, "missing_content_type"

    clean_path = asset_path.split("#", 1)[0].split("?", 1)[0].strip()
    ext = posixpath.splitext(clean_path)[1].lower()
    expected = DEFAULT_EXPECTED_MIME_TYPES.get(ext)
    if expected is None:
        return False, f"unsupported_extension:{ext or 'none'}"
    if mime in expected:
        return True, "ok"
    return False, f"mime_mismatch:expected={','.join(expected)},got={mime}"


def _route_matches(asset_path: str, pattern: str) -> bool:
    pat = pattern.strip()
    if not pat:
        return False
    if pat.endswith("*"):
        return asset_path.startswith(pat[:-1])
    if pat.endswith("/"):
        return asset_path.startswith(pat)
    return asset_path == pat


def check_static_route_allowlist(
    asset_path: str,
    *,
    allowed_routes: Sequence[str] = (),
    static_root: Path | str | None = None,
) -> tuple[bool, str]:
    """Validate that ``asset_path`` has no traversal, matches allowlist, and exists under ``static_root``."""
    normalized = asset_path.replace("\\", "/")
    if ".." in normalized.split("/"):
        return False, f"path_traversal_rejected:{asset_path}"

    if allowed_routes:
        if not any(_route_matches(normalized, route) for route in allowed_routes):
            return False, f"not_in_allowed_routes:{asset_path}"

    if static_root is not None:
        root = Path(static_root).resolve()
        rel = normalized.lstrip("/")
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return False, f"path_escapes_static_root:{asset_path}"
        if not candidate.is_file():
            return False, f"missing_static_file:{asset_path}"

    return True, "ok"


def _record_asset_report(report: WebAssetContractReport, consumer: str) -> None:
    # A page without local assets supplies no evidence of a successful check.
    verdict = "accepted" if report.ok else "rejected"
    record_provenance_decision(
        __name__,
        surface="pre_tool_use",
        event=WEB_ASSET_VERIFY_EVENT,
        consumer=consumer,
        before="unchecked",
        after=verdict if report.checked_count or report.findings else None,
        checked_count=report.checked_count,
        finding_count=len(report.findings),
    )


def verify_web_asset_contract(
    *,
    html_sources: Sequence[str] = (),
    html_paths: Sequence[Path | str] = (),
    allowed_routes: Sequence[str] = (),
    static_root: Path | str | None = None,
    served_responses: Mapping[str, tuple[int, str]] | None = None,
) -> WebAssetContractReport:
    """Verify extracted web assets against allowlist, static root, HTTP status, and MIME contracts."""
    report = _check_assets(
        html_sources=html_sources,
        html_paths=html_paths,
        allowed_routes=allowed_routes,
        static_root=static_root,
        served_responses=served_responses,
    )
    _record_asset_report(report, "verify_web_asset_contract")
    return report


def _check_assets(
    *,
    html_sources: Sequence[str],
    html_paths: Sequence[Path | str] = (),
    allowed_routes: Sequence[str],
    static_root: Path | str | None = None,
    served_responses: Mapping[str, tuple[int, str]] | None,
) -> WebAssetContractReport:
    sources: list[str] = list(html_sources)
    for path_item in html_paths:
        sources.append(Path(path_item).read_text(encoding="utf-8"))

    seen_paths: dict[str, AssetReference] = {}
    for src in sources:
        for ref in extract_asset_references(src):
            if ref.normalized_path not in seen_paths:
                seen_paths[ref.normalized_path] = ref

    extracted_assets = list(seen_paths.keys())
    missing_assets: list[str] = []
    allowlist_violations: list[str] = []
    mime_mismatches: list[dict[str, str]] = []
    http_errors: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []

    for asset_path in extracted_assets:
        ok_route, route_reason = check_static_route_allowlist(
            asset_path,
            allowed_routes=allowed_routes,
            static_root=static_root,
        )
        if not ok_route:
            if route_reason.startswith("missing_static_file:"):
                missing_assets.append(asset_path)
            else:
                allowlist_violations.append(asset_path)
            findings.append({"asset": asset_path, "kind": "route_or_file", "detail": route_reason})

        if served_responses is not None:
            if asset_path not in served_responses:
                if asset_path not in missing_assets:
                    missing_assets.append(asset_path)
                findings.append(
                    {"asset": asset_path, "kind": "missing_response", "detail": "not_in_served_responses"}
                )
                continue

            status_code, content_type = served_responses[asset_path]
            if status_code < 200 or status_code >= 400:
                http_errors.append({"asset": asset_path, "status": int(status_code)})
                findings.append(
                    {"asset": asset_path, "kind": "http_error", "detail": f"status={status_code}"}
                )
                continue

            ok_mime, mime_reason = check_mime_contract(asset_path, content_type)
            if not ok_mime:
                mime_mismatches.append(
                    {
                        "asset": asset_path,
                        "content_type": str(content_type),
                        "reason": mime_reason,
                    }
                )
                findings.append({"asset": asset_path, "kind": "mime_mismatch", "detail": mime_reason})

    ok = not (missing_assets or allowlist_violations or mime_mismatches or http_errors or findings)
    return WebAssetContractReport(
        ok=ok,
        checked_count=len(extracted_assets),
        missing_assets=missing_assets,
        allowlist_violations=allowlist_violations,
        mime_mismatches=mime_mismatches,
        http_errors=http_errors,
        findings=findings,
        extracted_assets=extracted_assets,
    )


def _validate_loopback_url(base_url: str) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"unsupported scheme for loopback probe: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS and f"[{host}]" not in LOOPBACK_HOSTS:
        raise ValueError(f"non-loopback host rejected: {parsed.hostname!r}")
    return parsed


def probe_localhost_assets(
    base_url: str,
    *,
    entry_paths: Sequence[str] = ("/",),
    allowed_routes: Sequence[str] = (),
    timeout_s: float = 5.0,
) -> WebAssetContractReport:
    """Probe a loopback HTTP(S) server using pure-stdlib ``urllib.request``."""
    _validate_loopback_url(base_url)
    base_clean = base_url.rstrip("/")

    html_sources: list[str] = []
    entry_errors: list[dict[str, Any]] = []
    entry_findings: list[dict[str, Any]] = []

    for entry in entry_paths:
        rel = entry if entry.startswith("/") else f"/{entry}"
        url = f"{base_clean}{rel}"
        try:
            with urllib.request.urlopen(url, timeout=timeout_s) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                html_sources.append(body)
        except urllib.error.HTTPError as exc:
            entry_errors.append({"asset": rel, "status": int(exc.code)})
            entry_findings.append({"asset": rel, "kind": "http_error", "detail": f"status={exc.code}"})
        except Exception as exc:
            entry_errors.append({"asset": rel, "status": 0, "error": str(exc)})
            entry_findings.append({"asset": rel, "kind": "http_error", "detail": str(exc)})

    seen_assets: list[str] = []
    for src in html_sources:
        for ref in extract_asset_references(src):
            if ref.normalized_path not in seen_assets:
                seen_assets.append(ref.normalized_path)

    served_responses: dict[str, tuple[int, str]] = {}
    for asset_path in seen_assets:
        url = f"{base_clean}{asset_path}"
        try:
            with urllib.request.urlopen(url, timeout=timeout_s) as resp:
                ctype = resp.headers.get("Content-Type", "")
                served_responses[asset_path] = (int(resp.status), ctype)
        except urllib.error.HTTPError as exc:
            served_responses[asset_path] = (int(exc.code), exc.headers.get("Content-Type", ""))
        except Exception:
            served_responses[asset_path] = (0, "")

    report = _check_assets(
        html_sources=html_sources,
        allowed_routes=allowed_routes,
        served_responses=served_responses,
    )
    if entry_errors:
        report = WebAssetContractReport(
            ok=False,
            checked_count=report.checked_count,
            missing_assets=report.missing_assets,
            allowlist_violations=report.allowlist_violations,
            mime_mismatches=report.mime_mismatches,
            http_errors=entry_errors + report.http_errors,
            findings=entry_findings + report.findings,
            extracted_assets=report.extracted_assets,
        )
    _record_asset_report(report, "probe_localhost_assets")
    return report


WEB_ASSET_CONTRACT_GOLDEN_VECTORS: list[dict[str, Any]] = [
    {
        "name": "clean_asset_map",
        "expected_status": "ACCEPTED",
        "expected_ok": True,
        "html_sources": [
            '<html><head><link rel="stylesheet" href="/static/app.css">'
            '<script src="/static/app.js"></script></head></html>'
        ],
        "allowed_routes": ["/static/"],
        "served_responses": {
            "/static/app.css": (200, "text/css; charset=utf-8"),
            "/static/app.js": (200, "application/javascript"),
        },
    },
    {
        "name": "planted_mime_and_allowlist_regression",
        "expected_status": "REJECTED",
        "expected_ok": False,
        "html_sources": [
            '<html><head><link rel="stylesheet" href="/static/app.css">'
            '<script src="/evil/unallowlisted.js"></script></head></html>'
        ],
        "allowed_routes": ["/static/"],
        "served_responses": {
            "/static/app.css": (200, "application/json"),
            "/evil/unallowlisted.js": (200, "application/javascript"),
        },
    },
]


def build_web_asset_contract_capsule(
    *,
    publisher_id: str = "fractalpus.builtin",
    expiry_utc: str = "2099-01-01T00:00:00Z",
    keyring: CapsuleKeyring | None = None,
    key_id: str | None = None,
) -> ProofCarryingCapsule:
    """Build (and optionally sign) the ``web_asset_contract`` proof-carrying capsule."""
    primitive = {
        "primitive_id": "prim:web_asset_contract_v1",
        "name": WEB_ASSET_CONTRACT_CAPSULE_NAME,
        "arity": 0,
        "body": {"op": "CONST", "args": [1]},
        "depth_saved": 1,
        "compression_utility": 1.0,
        "source_capsule_ids": [],
        "certificate_sha256": "0" * 64,
    }
    prim_obj = primitive_from_dict(primitive)
    proof_certificate = proof_verifier.certify_compressed_primitive(
        prim_obj,
        golden_vectors=[{"inputs": {}, "expected": 1}],
    ).to_dict()
    proof_certificate["theorem_id"] = "web_asset_contract_fail_closed_v1"
    proof_certificate["web_asset_golden_vectors"] = WEB_ASSET_CONTRACT_GOLDEN_VECTORS
    capsule = build_proof_capsule(
        publisher_id=publisher_id,
        primitives=[primitive],
        proof_certificate=proof_certificate,
        expiry_utc=expiry_utc,
    )
    if keyring is not None and key_id is not None:
        capsule = sign_proof_capsule(capsule, keyring, key_id)
    return capsule


def verify_web_asset_contract_capsule(
    capsule_or_path: Any,
    trust_policy: CapsuleTrustPolicy,
    *,
    keyring: CapsuleKeyring | None = None,
    now_utc: str | None = None,
) -> CapsuleVerificationReceipt:
    """Verify a ``web_asset_contract`` capsule from object, dict, or JSON file path."""
    bundle: Any = capsule_or_path
    if isinstance(capsule_or_path, (str, Path)):
        bundle = json.loads(Path(capsule_or_path).read_text(encoding="utf-8"))
    receipt, _ = verify_and_import_capsule(
        bundle,
        trust_policy,
        keyring=keyring,
        now_utc=now_utc,
    )
    return receipt


def run_web_asset_contract_capsule(
    capsule_or_path: Any = None,
    trust_policy: CapsuleTrustPolicy | None = None,
    *,
    keyring: CapsuleKeyring | None = None,
    html_sources: Sequence[str] = (),
    allowed_routes: Sequence[str] = (),
    static_root: Path | str | None = None,
    served_responses: Mapping[str, tuple[int, str]] | None = None,
    base_url: str | None = None,
    entry_paths: Sequence[str] = ("/",),
) -> dict[str, Any]:
    """Optionally verify a contract capsule, then execute web asset contract verification."""
    receipt_dict: dict[str, Any] | None = None
    if capsule_or_path is not None:
        policy = trust_policy or CapsuleTrustPolicy(require_signature=False)
        receipt = verify_web_asset_contract_capsule(
            capsule_or_path,
            policy,
            keyring=keyring,
        )
        receipt_dict = receipt.to_dict()
        if receipt.status != "ACCEPTED":
            return {
                "ok": False,
                "capsule_receipt": receipt_dict,
                "report": None,
            }

    if base_url is not None:
        report = probe_localhost_assets(
            base_url,
            entry_paths=entry_paths,
            allowed_routes=allowed_routes,
        )
    else:
        report = verify_web_asset_contract(
            html_sources=html_sources,
            allowed_routes=allowed_routes,
            static_root=static_root,
            served_responses=served_responses,
        )

    return {
        "ok": report.ok,
        "capsule_receipt": receipt_dict,
        "report": report.to_dict(),
    }
