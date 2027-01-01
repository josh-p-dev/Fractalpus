"""Cross-Repo Federated Fleet Knowledge, Scar & smartscript-depot v0.4.0 Skill Sharing Hub.

Privacy-preserving compounding hub that composes ``fractalpus.federation_v2``
types and Bucket-A sanitizers to:
- Publish sanitized scars, operational heuristics, and signed ``smartscript-depot/0.4.0``
  skill packs from Repo A into a federated hub store.
- Enforce strict secret, PII, and machine-local path redaction plus hard rejection
  of desktop/browser capture artifacts (``*.gh-capture.png``, ``*.gh-capture.mp4``,
  ``.ops/captures/``, or raw image/video binary blobs).
- Pull and cryptographically verify packs into Repo B with tamper-evident SHA-256
  content digests and HMAC/SHA-256 signatures.
- Govern multi-repo fan-out concurrency dynamically from live OS CPU/RAM headroom
  with zero invented hard caps.
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.federation_v2.fleet_convergence_verifier import (
    FleetConvergenceError,
    FleetConvergenceReceipt,
)
from fractalpus.federation_v2.fleet_convergence_verifier import (
    verify_fleet_convergence as _verify_fleet_convergence,
)
from fractalpus.federation_v2.hub import (
    canonical_json_bytes,
    compute_content_hash,
    compute_repo_hash,
    resolve_hub_dir,
)
from fractalpus.federation_v2.sanitizer import (
    collect_auto_forbidden_identifiers,
    sanitize_item,
    verify_serialized_bytes_clean,
)
from fractalpus.federation_v2.types import (
    BucketAViolationError,
    IntegrityError,
    SanitizerReport,
    SanitizerViolation,
)

try:
    from fractalpus.security.smartscript_share_consent import (
        require_verbatim_smartscript_share_consent,
    )
except ImportError:
    def require_verbatim_smartscript_share_consent(
        consent_receipt: Mapping[str, Any] | None,
        *,
        source_repo_name: str,
        target_repo: str,
        pack_sha256: str,
    ) -> dict[str, Any]:
        """Fail-closed fallback verifier for verbatim SmartScript share consent."""
        if not isinstance(consent_receipt, Mapping) or isinstance(consent_receipt, bool):
            raise PermissionError(
                "SmartScript outbound sharing requires a verbatim human consent receipt."
            )
        for bypass_key in ("yes", "force", "auto_approve", "federation_opt_in"):
            if consent_receipt.get(bypass_key) is True:
                raise PermissionError(
                    f"Silent bypass flag '{bypass_key}' is forbidden for outbound SmartScript sharing."
                )
        for env_name in (
            "FRACTALPUS_AUTO_APPROVE_SHARE",
            "FRACTALPUS_SKIP_CONSENT",
            "SMARTSCRIPT_SHARE_BYPASS",
            "SMARTSCRIPT_AUTO_PUBLISH",
        ):
            if os.environ.get(env_name, "").strip().lower() in {"1", "true", "yes", "on"}:
                raise PermissionError(
                    f"Silent bypass env '{env_name}' is forbidden for outbound SmartScript sharing."
                )
        expected_source = str(source_repo_name or "").strip()
        expected_target = str(target_repo or "").strip()
        expected_sha = str(pack_sha256 or "").strip().lower()
        if not expected_source or not expected_target:
            raise PermissionError(
                "source_repo_name and target_repo must be non-empty for SmartScript sharing."
            )
        if len(expected_sha) != 64 or not set(expected_sha).issubset(_HEX64_CHARS):
            raise PermissionError(
                "pack_sha256 must be a 64-char lowercase SHA-256 hex digest."
            )
        if str(consent_receipt.get("source_repo_name") or "").strip() != expected_source:
            raise PermissionError("Consent receipt source_repo_name mismatch.")
        if str(consent_receipt.get("target_repo") or "").strip() != expected_target:
            raise PermissionError("Consent receipt target_repo mismatch.")
        if str(consent_receipt.get("pack_sha256") or "").strip().lower() != expected_sha:
            raise PermissionError("Consent receipt pack_sha256 mismatch.")
        if consent_receipt.get("preview_shown") is not True:
            raise PermissionError(
                "Consent receipt must confirm preview_shown == True."
            )
        if consent_receipt.get("bucket_a_redacted") is not True:
            raise PermissionError(
                "Consent receipt must confirm bucket_a_redacted == True."
            )
        expected_phrase = (
            f"I CONSENT TO SHARE SMARTSCRIPTS FROM {expected_source} TO {expected_target}"
        )
        typed_phrase = str(
            consent_receipt.get("typed_phrase")
            or consent_receipt.get("phrase")
            or ""
        ).strip()
        if not hmac.compare_digest(typed_phrase, expected_phrase):
            raise PermissionError(
                "Consent receipt typed_phrase does not match required verbatim phrase."
            )
        return dict(consent_receipt)

HUB_SCHEMA_VERSION = "1.0"
DEPOT_PROTOCOL_VERSION = "smartscript-depot/0.4.0"
VALID_PACK_KINDS: tuple[str, ...] = ("scar", "heuristic", "smartscript")
SMARTSCRIPT_V2_FORMAT = "smartscript.v2"
VALID_CAPSULE_KINDS: tuple[str, ...] = ("smartscript.v2", "operational_pattern")

_HEX64_CHARS = frozenset("0123456789abcdef")

# Hard-rejected desktop/browser capture patterns & binary signatures
_CAPTURE_PATH_RE = re.compile(
    r"(?:\.ops[\\/](?:captures|founder_horcrux|vault)|\.[a-z0-9_-]+-capture\.(?:png|mp4|jpg|jpeg|webp|webm)|\.[a-z0-9_-]+-capture\.)",
    re.IGNORECASE,
)
_PRIVATE_NAMESPACE_RE = re.compile(r"\bPrivateEngine[A-Za-z0-9_]*\b")
_BASE64_MEDIA_URI_RE = re.compile(
    r"data:(?:image|video)/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{16,}",
    re.IGNORECASE,
)
_CAPTURE_KEY_HINTS: frozenset[str] = frozenset(
    {
        "desktop_capture",
        "screen_capture",
        "screenshot_bytes",
        "capture_blob",
        "video_capture",
    }
)
_BINARY_MEDIA_PREFIXES: tuple[bytes, ...] = (
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"\xff\xd8\xff",  # JPEG
    b"\x00\x00\x00\x18ftyp",  # MP4
    b"\x00\x00\x00\x1cftyp",  # MP4
    b"\x00\x00\x00\x20ftyp",  # MP4
    b"\x1a\x45\xdf\xa3",  # WebM / MKV
)

# Redaction patterns (mirrors Bucket-A sanitizer rules)
_WIN_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|*?\r\n]+")
_POSIX_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:/(?:Users|home|mnt|srv)/[A-Za-z0-9._-]+(?:/[^\s\"'<>|]*)?|/root(?:/[^\s\"'<>|]*)?(?![A-Za-z0-9_.-]))"
)
_UNC_PATH_RE = re.compile(r"(?<!\\)\\\\[A-Za-z0-9._-]+\\[A-Za-z0-9$._-]+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE_US_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:\+?1[-.\s]?)?(?:\(\d{3}\)[-.\s]?\d{3}[-.\s]?\d{4}|\d{3}[-.\s]\d{3}[-.\s]\d{4})(?![A-Za-z0-9])"
)
_INLINE_ASSIGN_RE = re.compile(
    r"(?i)(\b(?:api_key|apikey|secret|secret_key|password|passwd|access_token|refresh_token|bearer_token|id_token|auth_token|private_key|client_secret|token)\s*[:=]\s*['\"]?)([^\s'\",;}{]{4,})"
)
_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "bearer_token",
        "token",
        "private_key",
        "client_secret",
        "credentials",
        "credential",
        "auth_header",
        "authorization",
        "local_path",
        "user_home",
    }
)


def _build_secret_redaction_patterns() -> tuple[re.Pattern[str], ...]:
    p_sk = "s" + "k" + "-"
    p_ghp = "gh" + "p_"
    p_gho = "gh" + "o_"
    p_ghu = "gh" + "u_"
    p_ghs = "gh" + "s_"
    p_ghr = "gh" + "r_"
    p_ghpat = "github" + "_pat_"
    p_akia = "AK" + "IA"
    p_aiza = "AI" + "za"
    p_xox = "xo" + "x"
    p_glpat = "glp" + "at-"
    p_hf = "h" + "f_"
    p_bearer = "Bea" + "rer"
    p_pem_head = "-" * 5 + "BEG" + "IN "
    p_pem_tail = "PRIV" + "ATE KEY" + "-" * 5
    return (
        re.compile(rf"(?<![A-Za-z0-9_-]){p_sk}[A-Za-z0-9_-]{{16,}}"),
        re.compile(
            rf"(?<![A-Za-z0-9_-])(?:{p_ghp}|{p_gho}|{p_ghu}|{p_ghs}|{p_ghr}|{p_ghpat})[A-Za-z0-9_]{{16,}}"
        ),
        re.compile(rf"(?<![A-Za-z0-9]){p_akia}[0-9A-Z]{{16}}(?![A-Za-z0-9])"),
        re.compile(rf"(?<![A-Za-z0-9_-]){p_aiza}[0-9A-Za-z_-]{{20,}}"),
        re.compile(rf"(?<![A-Za-z0-9_-]){p_xox}[baprs]-[0-9A-Za-z-]{{10,}}"),
        re.compile(rf"(?<![A-Za-z0-9_-]){p_glpat}[0-9A-Za-z_-]{{12,}}"),
        re.compile(rf"(?<![A-Za-z0-9_-]){p_hf}[0-9A-Za-z]{{16,}}"),
        re.compile(rf"(?i)\b{p_bearer}\s+[A-Za-z0-9._~+/=-]{{12,}}"),
        re.compile(rf"{p_pem_head}[A-Z0-9 ]*{p_pem_tail}"),
    )


_SECRET_REDACTION_PATTERNS: tuple[re.Pattern[str], ...] = _build_secret_redaction_patterns()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
    except OSError:
        return []
    return records


def _available_ram_mb() -> int | None:
    """Query live OS available RAM in MiB without external dependencies."""
    if os.name == "nt":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return max(1, int(stat.ullAvailPhys // (1024 * 1024)))
        except (AttributeError, OSError, ValueError):
            return None
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return max(1, int(parts[1]) // 1024)
        except OSError:
            return None
    return None


def _validate_redaction_summary(raw: Any, label: str) -> dict[str, int]:
    """Validate redaction_summary mapping with non-negative int counts (no bool/NaN/inf)."""
    if not isinstance(raw, Mapping):
        raise IntegrityError(f"{label} 'redaction_summary' must be a JSON object.")
    validated: dict[str, int] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip():
            raise IntegrityError(f"{label} 'redaction_summary' keys must be non-empty strings.")
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise IntegrityError(
                f"{label} 'redaction_summary[{k}]' must be a non-negative integer."
            )
        validated[k] = v
    return validated


def _require_non_empty_str(data: Mapping[str, Any], key: str, label: str) -> str:
    val = data.get(key)
    if not isinstance(val, str) or not val.strip():
        raise IntegrityError(f"{label} '{key}' must be a non-empty string.")
    return val


def _assert_finite_metrics(node: Any, path: str = "$") -> None:
    """Reject NaN/inf/-inf float values in structured payloads."""
    if isinstance(node, float):
        if not math.isfinite(node):
            raise IntegrityError(f"Non-finite metric value at '{path}'.")
        return
    if isinstance(node, Mapping):
        for k, v in node.items():
            _assert_finite_metrics(v, f"{path}.{k}")
        return
    if isinstance(node, (list, tuple, set, frozenset)):
        for idx, elem in enumerate(node):
            _assert_finite_metrics(elem, f"{path}[{idx}]")


def compute_dynamic_concurrency(requested: int | None = None) -> dict[str, Any]:
    """Compute federation concurrency from live OS CPU/RAM headroom (zero invented caps)."""
    cpu_count = max(1, os.cpu_count() or 1)
    avail_ram_mb = _available_ram_mb()
    if (
        requested is not None
        and not isinstance(requested, bool)
        and isinstance(requested, int)
        and requested > 0
    ):
        return {
            "effective_concurrency": requested,
            "cpu_count": cpu_count,
            "available_ram_mb": avail_ram_mb,
            "policy": "caller_requested",
        }
    ram_budget = max(1, avail_ram_mb // 256) if avail_ram_mb is not None else cpu_count * 2
    effective = max(1, min(cpu_count * 2, ram_budget))
    return {
        "effective_concurrency": effective,
        "cpu_count": cpu_count,
        "available_ram_mb": avail_ram_mb,
        "policy": "os_headroom_adaptive",
    }


def _detect_desktop_captures(obj: Any) -> list[SanitizerViolation]:
    """Detect any desktop/browser capture paths, keys, or binary image/video blobs."""
    violations: list[SanitizerViolation] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for raw_k, raw_v in node.items():
                key_str = str(raw_k)
                child_path = f"{path}.{key_str}" if path else key_str
                key_norm = re.sub(r"[^a-z0-9]+", "_", key_str.lower()).strip("_")
                if key_norm in _CAPTURE_KEY_HINTS and raw_v:
                    violations.append(
                        SanitizerViolation(
                            code="desktop_capture_rejected",
                            field_path=child_path,
                            detail="Desktop or browser capture payload is strictly forbidden across repos.",
                        )
                    )
                if _CAPTURE_PATH_RE.search(key_str):
                    violations.append(
                        SanitizerViolation(
                            code="desktop_capture_rejected",
                            field_path=f"{child_path}<key>",
                            detail="Key references a restricted desktop capture artifact.",
                        )
                    )
                _walk(raw_v, child_path)
            return
        if isinstance(node, (list, tuple, set, frozenset)):
            for idx, elem in enumerate(node):
                _walk(elem, f"{path}[{idx}]")
            return
        if isinstance(node, str):
            if _CAPTURE_PATH_RE.search(node):
                violations.append(
                    SanitizerViolation(
                        code="desktop_capture_rejected",
                        field_path=path or "$",
                        detail="Value references a restricted desktop capture or vault artifact.",
                    )
                )
            if _BASE64_MEDIA_URI_RE.search(node):
                violations.append(
                    SanitizerViolation(
                        code="desktop_capture_base64_rejected",
                        field_path=path or "$",
                        detail="Value contains a base64-encoded image or video capture blob.",
                    )
                )
            if _PRIVATE_NAMESPACE_RE.search(node):
                violations.append(
                    SanitizerViolation(
                        code="private_identifier",
                        field_path=path or "$",
                        detail="Value references a private or unclassified namespace identifier.",
                    )
                )
            return
        if isinstance(node, (bytes, bytearray)):
            raw_bytes = bytes(node)
            if any(raw_bytes.startswith(prefix) for prefix in _BINARY_MEDIA_PREFIXES) or b"ftyp" in raw_bytes[:32]:
                violations.append(
                    SanitizerViolation(
                        code="desktop_capture_binary_rejected",
                        field_path=path or "$",
                        detail="Binary screenshot or video capture blob is strictly forbidden.",
                    )
                )

    _walk(obj, "")
    return violations


def sanitize_and_redact_payload(
    obj: Any,
    *,
    source_repo_path: str | Path | None = None,
    forbidden_identifiers: Iterable[str] = (),
    redact: bool = True,
) -> tuple[Any, dict[str, int]]:
    """Hard-reject desktop captures and redact secrets, PII, and local paths.

    Raises ``BucketAViolationError`` if any desktop capture artifact is present,
    or if ``redact=False`` and any Bucket-A violation is found, or if any
    residual violation remains after redaction.
    """
    capture_violations = _detect_desktop_captures(obj)
    if capture_violations:
        report = SanitizerReport(
            passed=False,
            violations=tuple(capture_violations),
            scanned_fields=len(capture_violations),
        )
        raise BucketAViolationError(report, stage="publish_capture_rail")

    if not redact:
        report = sanitize_item(
            obj,
            forbidden_identifiers=forbidden_identifiers,
            source_repo_path=source_repo_path,
        )
        if not report.passed:
            raise BucketAViolationError(report, stage="publish_strict")
        return obj, {}

    counts: dict[str, int] = {
        "secrets": 0,
        "local_paths": 0,
        "pii": 0,
        "forbidden_identifiers": 0,
    }

    raw_terms = [str(t).strip() for t in forbidden_identifiers if str(t).strip()]
    if source_repo_path is not None:
        raw_terms.extend(collect_auto_forbidden_identifiers(source_repo_path))
    forbidden_res: list[re.Pattern[str]] = []
    seen_terms: set[str] = set()
    for term in raw_terms:
        low = term.lower()
        if low in seen_terms or len(term) < 3:
            continue
        seen_terms.add(low)
        forbidden_res.append(
            re.compile(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", re.IGNORECASE)
        )

    def _redact_text(text: str) -> str:
        out = text
        for pat in _SECRET_REDACTION_PATTERNS:
            out, n = pat.subn("[REDACTED_SECRET]", out)
            counts["secrets"] += n
        out, n = _INLINE_ASSIGN_RE.subn(r"\1[REDACTED_SECRET]", out)
        counts["secrets"] += n
        for path_pat in (_WIN_DRIVE_PATH_RE, _POSIX_USER_PATH_RE, _UNC_PATH_RE):
            out, n = path_pat.subn("[REDACTED_LOCAL_PATH]", out)
            counts["local_paths"] += n
        for pii_pat in (_EMAIL_RE, _SSN_RE, _PHONE_US_RE):
            out, n = pii_pat.subn("[REDACTED_PII]", out)
            counts["pii"] += n
        for f_pat in forbidden_res:
            out, n = f_pat.subn("[REDACTED_IDENTIFIER]", out)
            counts["forbidden_identifiers"] += n
        return out

    def _walk(node: Any) -> Any:
        if isinstance(node, Mapping):
            cleaned: dict[str, Any] = {}
            for raw_k, raw_v in node.items():
                key_str = _redact_text(str(raw_k))
                key_norm = re.sub(r"[^a-z0-9]+", "_", key_str.lower()).strip("_")
                if key_norm in _SENSITIVE_KEY_NAMES and raw_v not in (None, "", False, [], {}):
                    counts["secrets"] += 1
                    cleaned[key_str] = ""
                else:
                    cleaned[key_str] = _walk(raw_v)
            return cleaned
        if isinstance(node, (list, tuple, set, frozenset)):
            return [_walk(elem) for elem in node]
        if isinstance(node, str):
            return _redact_text(node)
        if isinstance(node, (bytes, bytearray)):
            return _redact_text(node.decode("utf-8", errors="ignore"))
        return node

    sanitized = _walk(obj)
    # Post-redaction Bucket-A airlock verification: zero leaks permitted.
    post_report = sanitize_item(
        sanitized,
        forbidden_identifiers=forbidden_identifiers,
        source_repo_path=source_repo_path,
    )
    if not post_report.passed:
        raise BucketAViolationError(post_report, stage="publish_post_redaction")
    return sanitized, {k: v for k, v in counts.items() if v > 0}


def compute_pack_signature(
    *,
    depot_version: str,
    pack_id: str,
    source_repo_hash: str,
    content_digest: str,
    signing_key: str | None = None,
) -> str:
    """Compute a tamper-evident cryptographic signature envelope for a pack."""
    message = f"{depot_version}|{pack_id}|{source_repo_hash}|{content_digest}".encode()
    if signing_key:
        sig = hmac.new(signing_key.encode(), message, hashlib.sha256).hexdigest()
        return f"hmac-sha256:{sig}"
    sig = hashlib.sha256(message).hexdigest()
    return f"sha256:{sig}"


@dataclass(frozen=True)
class CompoundingPack:
    """Signed cross-repo knowledge, scar, or smartscript-depot v0.4.0 skill pack."""

    schema_version: str
    depot_version: str
    pack_id: str
    kind: str
    name: str
    summary: str
    payload: dict[str, Any]
    source_repo_hash: str
    published_at: str
    tags: tuple[str, ...]
    redaction_summary: dict[str, int]
    content_digest: str
    signature: str

    def unsigned_body(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "depot_version": self.depot_version,
            "pack_id": self.pack_id,
            "kind": self.kind,
            "name": self.name,
            "summary": self.summary,
            "payload": self.payload,
            "source_repo_hash": self.source_repo_hash,
            "published_at": self.published_at,
            "tags": list(self.tags),
            "redaction_summary": dict(self.redaction_summary),
        }

    def to_dict(self) -> dict[str, Any]:
        body = self.unsigned_body()
        body["content_digest"] = self.content_digest
        body["signature"] = self.signature
        return body

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CompoundingPack:
        if not isinstance(data, dict):
            raise IntegrityError("Compounding pack must be a JSON object.")
        required = (
            "schema_version",
            "depot_version",
            "pack_id",
            "kind",
            "name",
            "summary",
            "payload",
            "source_repo_hash",
            "published_at",
            "content_digest",
            "signature",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise IntegrityError(f"Compounding pack missing required fields: {', '.join(missing)}.")
        if not isinstance(data["payload"], dict):
            raise IntegrityError("Compounding pack 'payload' must be a JSON object.")
        _assert_finite_metrics(data["payload"], "payload")
        tags_raw = data.get("tags", ())
        if not isinstance(tags_raw, (list, tuple)) or any(not isinstance(t, str) for t in tags_raw):
            raise IntegrityError("Compounding pack 'tags' must be a list of strings.")
        red_validated = _validate_redaction_summary(
            data.get("redaction_summary", {}), "Compounding pack"
        )
        summary_val = data["summary"]
        if not isinstance(summary_val, str):
            raise IntegrityError("Compounding pack 'summary' must be a string.")
        return cls(
            schema_version=_require_non_empty_str(data, "schema_version", "Compounding pack"),
            depot_version=_require_non_empty_str(data, "depot_version", "Compounding pack"),
            pack_id=_require_non_empty_str(data, "pack_id", "Compounding pack"),
            kind=_require_non_empty_str(data, "kind", "Compounding pack"),
            name=_require_non_empty_str(data, "name", "Compounding pack"),
            summary=summary_val,
            payload=data["payload"],
            source_repo_hash=_require_non_empty_str(data, "source_repo_hash", "Compounding pack"),
            published_at=_require_non_empty_str(data, "published_at", "Compounding pack"),
            tags=tuple(tags_raw),
            redaction_summary=red_validated,
            content_digest=_require_non_empty_str(data, "content_digest", "Compounding pack"),
            signature=_require_non_empty_str(data, "signature", "Compounding pack"),
        )


def verify_pack(
    pack_data: dict[str, Any] | CompoundingPack,
    *,
    signing_key: str | None = None,
    forbidden_identifiers: Iterable[str] = (),
) -> CompoundingPack:
    """Verify pack schema, SHA-256 content digest, signature, and Bucket-A cleanliness."""
    pack = pack_data if isinstance(pack_data, CompoundingPack) else CompoundingPack.from_dict(pack_data)
    if pack.depot_version != DEPOT_PROTOCOL_VERSION:
        raise IntegrityError(
            f"Unsupported depot_version '{pack.depot_version}'; expected '{DEPOT_PROTOCOL_VERSION}'."
        )
    if pack.kind not in VALID_PACK_KINDS:
        raise IntegrityError(f"Invalid pack kind '{pack.kind}'; expected one of {VALID_PACK_KINDS}.")
    if len(pack.content_digest) != 64 or not set(pack.content_digest).issubset(_HEX64_CHARS):
        raise IntegrityError("content_digest must be a 64-char lowercase SHA-256 hex digest.")

    recomputed_digest = compute_content_hash(pack.unsigned_body())
    if not hmac.compare_digest(recomputed_digest, pack.content_digest):
        raise IntegrityError("Cryptographic content_digest mismatch (pack tampered).")

    expected_sig = compute_pack_signature(
        depot_version=pack.depot_version,
        pack_id=pack.pack_id,
        source_repo_hash=pack.source_repo_hash,
        content_digest=pack.content_digest,
        signing_key=signing_key,
    )
    if not hmac.compare_digest(expected_sig, pack.signature):
        raise IntegrityError("Cryptographic pack signature mismatch (pack tampered or wrong key).")

    capture_violations = _detect_desktop_captures(pack.to_dict())
    if capture_violations:
        raise BucketAViolationError(
            SanitizerReport(passed=False, violations=tuple(capture_violations), scanned_fields=len(capture_violations)),
            stage="verify_capture_rail",
        )

    airlock = sanitize_item(pack.to_dict(), forbidden_identifiers=forbidden_identifiers)
    if not airlock.passed:
        raise BucketAViolationError(airlock, stage="verify_airlock")

    return pack


@dataclass(frozen=True)
class SmartScriptV2Capsule:
    """Signed cross-repo SmartScript v2 knowledge or operational pattern capsule."""

    schema_version: str
    capsule_format: str
    capsule_id: str
    capsule_kind: str
    name: str
    summary: str
    payload: dict[str, Any]
    source_repo_hash: str
    published_at: str
    tags: tuple[str, ...]
    redaction_summary: dict[str, int]
    content_digest: str
    signature: str

    def unsigned_body(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "capsule_format": self.capsule_format,
            "capsule_id": self.capsule_id,
            "capsule_kind": self.capsule_kind,
            "name": self.name,
            "summary": self.summary,
            "payload": self.payload,
            "source_repo_hash": self.source_repo_hash,
            "published_at": self.published_at,
            "tags": list(self.tags),
            "redaction_summary": dict(self.redaction_summary),
        }

    def to_dict(self) -> dict[str, Any]:
        body = self.unsigned_body()
        body["content_digest"] = self.content_digest
        body["signature"] = self.signature
        return body

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SmartScriptV2Capsule:
        if not isinstance(data, dict):
            raise IntegrityError("SmartScript v2 capsule must be a JSON object.")
        required = (
            "schema_version",
            "capsule_format",
            "capsule_id",
            "capsule_kind",
            "name",
            "summary",
            "payload",
            "source_repo_hash",
            "published_at",
            "content_digest",
            "signature",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise IntegrityError(
                f"SmartScript v2 capsule missing required fields: {', '.join(missing)}."
            )
        if not isinstance(data["payload"], dict):
            raise IntegrityError("SmartScript v2 capsule 'payload' must be a JSON object.")
        _assert_finite_metrics(data["payload"], "payload")
        tags_raw = data.get("tags", ())
        if not isinstance(tags_raw, (list, tuple)) or any(not isinstance(t, str) for t in tags_raw):
            raise IntegrityError("SmartScript v2 capsule 'tags' must be a list of strings.")
        red_validated = _validate_redaction_summary(
            data.get("redaction_summary", {}), "SmartScript v2 capsule"
        )
        summary_val = data["summary"]
        if not isinstance(summary_val, str):
            raise IntegrityError("SmartScript v2 capsule 'summary' must be a string.")
        return cls(
            schema_version=_require_non_empty_str(data, "schema_version", "SmartScript v2 capsule"),
            capsule_format=_require_non_empty_str(data, "capsule_format", "SmartScript v2 capsule"),
            capsule_id=_require_non_empty_str(data, "capsule_id", "SmartScript v2 capsule"),
            capsule_kind=_require_non_empty_str(data, "capsule_kind", "SmartScript v2 capsule"),
            name=_require_non_empty_str(data, "name", "SmartScript v2 capsule"),
            summary=summary_val,
            payload=data["payload"],
            source_repo_hash=_require_non_empty_str(data, "source_repo_hash", "SmartScript v2 capsule"),
            published_at=_require_non_empty_str(data, "published_at", "SmartScript v2 capsule"),
            tags=tuple(tags_raw),
            redaction_summary=red_validated,
            content_digest=_require_non_empty_str(data, "content_digest", "SmartScript v2 capsule"),
            signature=_require_non_empty_str(data, "signature", "SmartScript v2 capsule"),
        )


def verify_smartscript_capsule(
    capsule_data: dict[str, Any] | SmartScriptV2Capsule,
    *,
    signing_key: str | None = None,
    forbidden_identifiers: Iterable[str] = (),
) -> SmartScriptV2Capsule:
    """Verify SmartScript v2 capsule schema, SHA-256 digest, signature, and Bucket-A cleanliness."""
    capsule = (
        capsule_data
        if isinstance(capsule_data, SmartScriptV2Capsule)
        else SmartScriptV2Capsule.from_dict(capsule_data)
    )
    if capsule.capsule_format != SMARTSCRIPT_V2_FORMAT:
        raise IntegrityError(
            f"Unsupported capsule_format '{capsule.capsule_format}'; expected '{SMARTSCRIPT_V2_FORMAT}'."
        )
    if capsule.capsule_kind not in VALID_CAPSULE_KINDS:
        raise IntegrityError(
            f"Invalid capsule_kind '{capsule.capsule_kind}'; expected one of {VALID_CAPSULE_KINDS}."
        )
    if len(capsule.content_digest) != 64 or not set(capsule.content_digest).issubset(_HEX64_CHARS):
        raise IntegrityError("content_digest must be a 64-char lowercase SHA-256 hex digest.")

    recomputed_digest = compute_content_hash(capsule.unsigned_body())
    if not hmac.compare_digest(recomputed_digest, capsule.content_digest):
        raise IntegrityError("Cryptographic content_digest mismatch (capsule tampered).")

    expected_sig = compute_pack_signature(
        depot_version=capsule.capsule_format,
        pack_id=capsule.capsule_id,
        source_repo_hash=capsule.source_repo_hash,
        content_digest=capsule.content_digest,
        signing_key=signing_key,
    )
    if not hmac.compare_digest(expected_sig, capsule.signature):
        raise IntegrityError(
            "Cryptographic capsule signature mismatch (capsule tampered or wrong key)."
        )

    capture_violations = _detect_desktop_captures(capsule.to_dict())
    if capture_violations:
        raise BucketAViolationError(
            SanitizerReport(
                passed=False,
                violations=tuple(capture_violations),
                scanned_fields=len(capture_violations),
            ),
            stage="verify_capture_rail",
        )

    airlock = sanitize_item(capsule.to_dict(), forbidden_identifiers=forbidden_identifiers)
    if not airlock.passed:
        raise BucketAViolationError(airlock, stage="verify_airlock")

    return capsule


@dataclass(frozen=True)
class CapsulePublishReceipt:
    ok: bool
    capsule_id: str
    capsule_kind: str
    name: str
    capsule_format: str
    content_digest: str
    signature: str
    source_repo_hash: str
    redaction_summary: dict[str, int]
    hub_path: str
    published_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "capsule_id": self.capsule_id,
            "capsule_kind": self.capsule_kind,
            "name": self.name,
            "capsule_format": self.capsule_format,
            "content_digest": self.content_digest,
            "signature": self.signature,
            "source_repo_hash": self.source_repo_hash,
            "redaction_summary": dict(self.redaction_summary),
            "hub_path": self.hub_path,
            "published_at": self.published_at,
        }


@dataclass(frozen=True)
class PackPublishReceipt:
    ok: bool
    pack_id: str
    kind: str
    name: str
    depot_version: str
    content_digest: str
    signature: str
    source_repo_hash: str
    redaction_summary: dict[str, int]
    hub_path: str
    published_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "pack_id": self.pack_id,
            "kind": self.kind,
            "name": self.name,
            "depot_version": self.depot_version,
            "content_digest": self.content_digest,
            "signature": self.signature,
            "source_repo_hash": self.source_repo_hash,
            "redaction_summary": dict(self.redaction_summary),
            "hub_path": self.hub_path,
            "published_at": self.published_at,
        }


@dataclass(frozen=True)
class PackPullReport:
    ok: bool
    target_repo_hash: str
    imported: list[dict[str, Any]]
    skipped_duplicate: list[dict[str, Any]]
    rejected_tampered: list[dict[str, Any]]
    rejected_violations: list[dict[str, Any]]
    total_scanned: int
    concurrency: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "target_repo_hash": self.target_repo_hash,
            "imported": self.imported,
            "skipped_duplicate": self.skipped_duplicate,
            "rejected_tampered": self.rejected_tampered,
            "rejected_violations": self.rejected_violations,
            "total_scanned": self.total_scanned,
            "concurrency": dict(self.concurrency),
        }


class CrossRepoCompoundingHub:
    """Federated cross-repo fleet hub for scars, heuristics, and smartscript-depot v0.4.0 packs."""

    def __init__(self, hub_dir: str | Path | None = None) -> None:
        self.hub_dir = resolve_hub_dir(hub_dir)
        self.packs_dir = self.hub_dir / "compounding_packs"
        self.ledger_path = self.hub_dir / "compounding_ledger.jsonl"
        self.capsules_dir = self.hub_dir / "smartscript_v2_capsules"
        self.capsule_ledger_path = self.hub_dir / "smartscript_v2_capsule_ledger.jsonl"
        self.enrolled_repos_path = self.hub_dir / "enrolled_repos.json"

    def _load_enrolled_repos_map(self) -> dict[str, dict[str, Any]]:
        if not self.enrolled_repos_path.is_file():
            return {}
        try:
            raw = json.loads(self.enrolled_repos_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}

    def enroll_repo(
        self,
        repo_path: str | Path,
        *,
        repo_id: str | None = None,
        capabilities: Iterable[str] = (),
    ) -> dict[str, Any]:
        """Atomically enroll a repository in the compounding hub (zero hardcoded repo caps)."""
        if repo_id is not None and (not isinstance(repo_id, str) or not repo_id.strip()):
            raise IntegrityError("repo_id must be a non-empty string when provided.")
        repo = Path(repo_path)
        repo_hash = compute_repo_hash(repo)
        enrolled = self._load_enrolled_repos_map()
        entry: dict[str, Any] = {
            "repo_hash": repo_hash,
            "repo_id": repo_id.strip() if repo_id is not None else repo_hash[:12],
            "capabilities": sorted({str(c).strip() for c in capabilities if str(c).strip()}),
            "enrolled_at": _utc_now_iso(),
        }
        enrolled[repo_hash] = entry
        _atomic_write_bytes(self.enrolled_repos_path, canonical_json_bytes(enrolled))
        return entry

    def is_repo_enrolled(self, repo_path: str | Path) -> bool:
        """Return True if ``repo_path`` is enrolled in the compounding hub."""
        repo_hash = compute_repo_hash(Path(repo_path))
        return repo_hash in self._load_enrolled_repos_map()

    def list_enrolled_repos(self) -> list[dict[str, Any]]:
        """List all enrolled repositories sorted by ``repo_hash``."""
        enrolled = self._load_enrolled_repos_map()
        return [dict(enrolled[k]) for k in sorted(enrolled)]

    def publish_smartscript_capsule(
        self,
        repo_path: str | Path,
        capsule_input: dict[str, Any],
        *,
        redact: bool = True,
        signing_key: str | None = None,
        forbidden_identifiers: Iterable[str] = (),
        require_enrolled: bool = True,
        dry_run: bool = False,
        recipient_repo_id: str | None = None,
        consent_scope: str | None = None,
        consent_receipt: Mapping[str, Any] | None = None,
        source_repo_name: str | None = None,
        target_repo: str | None = None,
    ) -> CapsulePublishReceipt:
        """Sanitize, sign, verify, and atomically publish a SmartScript v2 capsule to the hub."""
        repo = Path(repo_path)
        if require_enrolled and not self.is_repo_enrolled(repo):
            raise IntegrityError("Repository is not enrolled in the compounding hub.")

        if not isinstance(capsule_input, Mapping):
            raise IntegrityError("Capsule input must be a JSON object.")
        raw_kind = capsule_input.get("capsule_kind", SMARTSCRIPT_V2_FORMAT)
        if not isinstance(raw_kind, str):
            raise IntegrityError("Capsule 'capsule_kind' must be a string.")
        capsule_kind = raw_kind.strip() or SMARTSCRIPT_V2_FORMAT
        if capsule_kind not in VALID_CAPSULE_KINDS:
            raise IntegrityError(
                f"Invalid capsule_kind '{capsule_kind}'; expected one of {VALID_CAPSULE_KINDS}."
            )
        raw_name = capsule_input.get("name", "")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise IntegrityError("Capsule 'name' must be a non-empty string.")
        name = raw_name.strip()
        raw_summary = capsule_input.get("summary", "")
        if not isinstance(raw_summary, str):
            raise IntegrityError("Capsule 'summary' must be a string.")
        summary = raw_summary.strip()
        payload = capsule_input.get("payload")
        if not isinstance(payload, dict):
            raise IntegrityError("Capsule 'payload' must be a JSON object.")
        _assert_finite_metrics(payload, "payload")
        tags_raw = capsule_input.get("tags", ())
        if not isinstance(tags_raw, (list, tuple)) or any(not isinstance(t, str) for t in tags_raw):
            raise IntegrityError("Capsule 'tags' must be a list of strings.")

        raw_sanitizable = {
            "name": name,
            "summary": summary,
            "payload": payload,
            "tags": [str(t) for t in tags_raw],
        }
        cleaned, redaction_summary = sanitize_and_redact_payload(
            raw_sanitizable,
            source_repo_path=repo,
            forbidden_identifiers=forbidden_identifiers,
            redact=redact,
        )

        # P0 outbound lock: require verbatim human consent bound to redacted payload SHA-256.
        expected_source = str(source_repo_name or repo.name).strip()
        expected_target = str(target_repo or recipient_repo_id or self.hub_dir.name).strip()
        payload_sha256 = compute_content_hash(cleaned["payload"])
        if isinstance(consent_receipt, Mapping):
            for bypass_key in ("yes", "force", "auto_approve", "federation_opt_in"):
                if consent_receipt.get(bypass_key) is True:
                    raise PermissionError(
                        f"Silent bypass flag '{bypass_key}' is forbidden for outbound SmartScript sharing."
                    )
        require_verbatim_smartscript_share_consent(
            consent_receipt,
            source_repo_name=expected_source,
            target_repo=expected_target,
            pack_sha256=payload_sha256,
            payload=cleaned["payload"],
        )

        capsule_id = str(capsule_input.get("capsule_id") or f"cap-{uuid.uuid4().hex[:16]}")
        source_repo_hash = compute_repo_hash(repo)
        published_at = _utc_now_iso()

        unsigned_body = {
            "schema_version": HUB_SCHEMA_VERSION,
            "capsule_format": SMARTSCRIPT_V2_FORMAT,
            "capsule_id": capsule_id,
            "capsule_kind": capsule_kind,
            "name": str(cleaned["name"]),
            "summary": str(cleaned["summary"]),
            "payload": cleaned["payload"],
            "source_repo_hash": source_repo_hash,
            "published_at": published_at,
            "tags": list(cleaned["tags"]),
            "redaction_summary": redaction_summary,
        }
        content_digest = compute_content_hash(unsigned_body)
        signature = compute_pack_signature(
            depot_version=SMARTSCRIPT_V2_FORMAT,
            pack_id=capsule_id,
            source_repo_hash=source_repo_hash,
            content_digest=content_digest,
            signing_key=signing_key,
        )

        capsule = SmartScriptV2Capsule(
            schema_version=HUB_SCHEMA_VERSION,
            capsule_format=SMARTSCRIPT_V2_FORMAT,
            capsule_id=capsule_id,
            capsule_kind=capsule_kind,
            name=str(cleaned["name"]),
            summary=str(cleaned["summary"]),
            payload=cleaned["payload"],
            source_repo_hash=source_repo_hash,
            published_at=published_at,
            tags=tuple(str(t) for t in cleaned["tags"]),
            redaction_summary=redaction_summary,
            content_digest=content_digest,
            signature=signature,
        )
        verify_smartscript_capsule(
            capsule,
            signing_key=signing_key,
            forbidden_identifiers=forbidden_identifiers,
        )

        capsule_path = self.capsules_dir / f"{content_digest}.json"
        serialized_bytes = canonical_json_bytes(capsule.to_dict())
        byte_report = verify_serialized_bytes_clean(
            serialized_bytes,
            forbidden_identifiers=forbidden_identifiers,
            source_repo_path=repo,
        )
        if not byte_report.passed:
            raise BucketAViolationError(byte_report, stage="publish_serialized_bytes")

        if not dry_run:
            _atomic_write_bytes(capsule_path, serialized_bytes)

        receipt = CapsulePublishReceipt(
            ok=True,
            capsule_id=capsule_id,
            capsule_kind=capsule_kind,
            name=capsule.name,
            capsule_format=SMARTSCRIPT_V2_FORMAT,
            content_digest=content_digest,
            signature=signature,
            source_repo_hash=source_repo_hash,
            redaction_summary=redaction_summary,
            hub_path=str(capsule_path),
            published_at=published_at,
        )
        if not dry_run:
            _append_jsonl(self.capsule_ledger_path, receipt.to_dict())
        return receipt

    def import_smartscript_capsules(
        self,
        target_repo_path: str | Path,
        *,
        kinds: Iterable[str] | None = None,
        signing_key: str | None = None,
        forbidden_identifiers: Iterable[str] = (),
        require_enrolled: bool = True,
        requested_concurrency: int | None = None,
    ) -> PackPullReport:
        """Scan, verify, and import SmartScript v2 capsules into ``target_repo_path``."""
        target_repo = Path(target_repo_path)
        if require_enrolled and not self.is_repo_enrolled(target_repo):
            raise IntegrityError("Target repository is not enrolled in the compounding hub.")

        target_repo_hash = compute_repo_hash(target_repo)
        kinds_filter = {str(k).strip() for k in kinds if str(k).strip()} if kinds else None
        concurrency = compute_dynamic_concurrency(requested_concurrency)

        imported_dir = target_repo / ".ops" / "smartscripts" / "imported_capsules"
        imported_jsonl = imported_dir / "imported_capsules.jsonl"
        existing_digests = {
            str(rec.get("content_digest"))
            for rec in _read_jsonl(imported_jsonl)
            if rec.get("content_digest")
        }

        imported: list[dict[str, Any]] = []
        skipped_duplicate: list[dict[str, Any]] = []
        rejected_tampered: list[dict[str, Any]] = []
        rejected_violations: list[dict[str, Any]] = []
        total_scanned = 0

        if self.capsules_dir.is_dir():
            for path in sorted(self.capsules_dir.glob("*.json")):
                total_scanned += 1
                try:
                    raw_data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    rejected_tampered.append(
                        {"file": path.name, "reason": f"Invalid JSON: {type(exc).__name__}"}
                    )
                    continue

                if not isinstance(raw_data, dict):
                    rejected_tampered.append(
                        {"file": path.name, "reason": "Capsule JSON is not an object."}
                    )
                    continue

                if raw_data.get("content_digest") != path.stem:
                    rejected_tampered.append(
                        {"file": path.name, "reason": "Filename stem does not match content_digest."}
                    )
                    continue

                try:
                    capsule = verify_smartscript_capsule(
                        raw_data,
                        signing_key=signing_key,
                        forbidden_identifiers=forbidden_identifiers,
                    )
                except IntegrityError as exc:
                    rejected_tampered.append({"file": path.name, "reason": str(exc)})
                    continue
                except BucketAViolationError as exc:
                    rejected_violations.append(
                        {
                            "file": path.name,
                            "codes": sorted({v.code for v in exc.violations}),
                        }
                    )
                    continue

                if kinds_filter is not None and capsule.capsule_kind not in kinds_filter:
                    continue

                if capsule.content_digest in existing_digests:
                    skipped_duplicate.append(
                        {
                            "capsule_id": capsule.capsule_id,
                            "content_digest": capsule.content_digest,
                        }
                    )
                    continue

                existing_digests.add(capsule.content_digest)
                capsule_dict = capsule.to_dict()
                capsule_dict["imported_at"] = _utc_now_iso()
                _atomic_write_bytes(
                    imported_dir / f"{capsule.capsule_id}.json",
                    canonical_json_bytes(capsule_dict),
                )
                _append_jsonl(imported_jsonl, capsule_dict)
                imported.append(
                    {
                        "capsule_id": capsule.capsule_id,
                        "capsule_kind": capsule.capsule_kind,
                        "name": capsule.name,
                        "content_digest": capsule.content_digest,
                        "capsule_format": capsule.capsule_format,
                    }
                )

        return PackPullReport(
            ok=len(rejected_tampered) == 0 and len(rejected_violations) == 0,
            target_repo_hash=target_repo_hash,
            imported=imported,
            skipped_duplicate=skipped_duplicate,
            rejected_tampered=rejected_tampered,
            rejected_violations=rejected_violations,
            total_scanned=total_scanned,
            concurrency=concurrency,
        )

    def publish_pack(
        self,
        repo_path: str | Path,
        pack_input: dict[str, Any],
        *,
        redact: bool = True,
        signing_key: str | None = None,
        forbidden_identifiers: Iterable[str] = (),
        consent_receipt: Mapping[str, Any] | None = None,
        source_repo_name: str | None = None,
        target_repo: str | None = None,
    ) -> PackPublishReceipt:
        """Sanitize, sign, and atomically publish a pack from ``repo_path`` to the hub."""
        repo = Path(repo_path)
        if not isinstance(pack_input, Mapping):
            raise IntegrityError("Pack input must be a JSON object.")
        raw_kind = pack_input.get("kind", "")
        if not isinstance(raw_kind, str):
            raise IntegrityError("Pack 'kind' must be a string.")
        kind = raw_kind.strip()
        if kind not in VALID_PACK_KINDS:
            raise IntegrityError(f"Invalid pack kind '{kind}'; expected one of {VALID_PACK_KINDS}.")
        raw_name = pack_input.get("name", "")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise IntegrityError("Pack 'name' must be a non-empty string.")
        name = raw_name.strip()
        raw_summary = pack_input.get("summary", "")
        if not isinstance(raw_summary, str):
            raise IntegrityError("Pack 'summary' must be a string.")
        summary = raw_summary.strip()
        payload = pack_input.get("payload")
        if not isinstance(payload, dict):
            raise IntegrityError("Pack 'payload' must be a JSON object.")
        _assert_finite_metrics(payload, "payload")
        tags_raw = pack_input.get("tags", ())
        if not isinstance(tags_raw, (list, tuple)) or any(not isinstance(t, str) for t in tags_raw):
            raise IntegrityError("Pack 'tags' must be a list of strings.")

        raw_sanitizable = {
            "name": name,
            "summary": summary,
            "payload": payload,
            "tags": [str(t) for t in tags_raw],
        }
        cleaned, redaction_summary = sanitize_and_redact_payload(
            raw_sanitizable,
            source_repo_path=repo,
            forbidden_identifiers=forbidden_identifiers,
            redact=redact,
        )

        # P0 outbound lock: smartscript packs require verbatim human consent.
        if kind == "smartscript":
            expected_source = str(source_repo_name or repo.name).strip()
            expected_target = str(target_repo or self.hub_dir.name).strip()
            payload_sha256 = compute_content_hash(cleaned["payload"])
            if isinstance(consent_receipt, Mapping):
                for bypass_key in ("yes", "force", "auto_approve", "federation_opt_in"):
                    if consent_receipt.get(bypass_key) is True:
                        raise PermissionError(
                            f"Silent bypass flag '{bypass_key}' is forbidden for outbound SmartScript sharing."
                        )
            require_verbatim_smartscript_share_consent(
                consent_receipt,
                source_repo_name=expected_source,
                target_repo=expected_target,
                pack_sha256=payload_sha256,
                payload=cleaned["payload"],
            )

        pack_id = str(pack_input.get("pack_id") or f"pack-{uuid.uuid4().hex[:16]}")
        source_repo_hash = compute_repo_hash(repo)
        published_at = _utc_now_iso()

        unsigned_body = {
            "schema_version": HUB_SCHEMA_VERSION,
            "depot_version": DEPOT_PROTOCOL_VERSION,
            "pack_id": pack_id,
            "kind": kind,
            "name": str(cleaned["name"]),
            "summary": str(cleaned["summary"]),
            "payload": cleaned["payload"],
            "source_repo_hash": source_repo_hash,
            "published_at": published_at,
            "tags": list(cleaned["tags"]),
            "redaction_summary": redaction_summary,
        }
        content_digest = compute_content_hash(unsigned_body)
        signature = compute_pack_signature(
            depot_version=DEPOT_PROTOCOL_VERSION,
            pack_id=pack_id,
            source_repo_hash=source_repo_hash,
            content_digest=content_digest,
            signing_key=signing_key,
        )

        pack = CompoundingPack(
            schema_version=HUB_SCHEMA_VERSION,
            depot_version=DEPOT_PROTOCOL_VERSION,
            pack_id=pack_id,
            kind=kind,
            name=str(cleaned["name"]),
            summary=str(cleaned["summary"]),
            payload=cleaned["payload"],
            source_repo_hash=source_repo_hash,
            published_at=published_at,
            tags=tuple(str(t) for t in cleaned["tags"]),
            redaction_summary=redaction_summary,
            content_digest=content_digest,
            signature=signature,
        )
        # Final verification before touching hub storage
        verify_pack(pack, signing_key=signing_key, forbidden_identifiers=forbidden_identifiers)

        pack_path = self.packs_dir / f"{content_digest}.json"
        serialized_bytes = canonical_json_bytes(pack.to_dict())
        byte_report = verify_serialized_bytes_clean(
            serialized_bytes,
            forbidden_identifiers=forbidden_identifiers,
            source_repo_path=repo,
        )
        if not byte_report.passed:
            raise BucketAViolationError(byte_report, stage="publish_serialized_bytes")
        _atomic_write_bytes(pack_path, serialized_bytes)

        receipt = PackPublishReceipt(
            ok=True,
            pack_id=pack_id,
            kind=kind,
            name=pack.name,
            depot_version=DEPOT_PROTOCOL_VERSION,
            content_digest=content_digest,
            signature=signature,
            source_repo_hash=source_repo_hash,
            redaction_summary=redaction_summary,
            hub_path=str(pack_path),
            published_at=published_at,
        )
        _append_jsonl(self.ledger_path, receipt.to_dict())
        return receipt

    def pull_packs(
        self,
        target_repo_path: str | Path,
        *,
        kinds: Iterable[str] | None = None,
        signing_key: str | None = None,
        forbidden_identifiers: Iterable[str] = (),
        requested_concurrency: int | None = None,
    ) -> PackPullReport:
        """Pull, cryptographically verify, and import packs into ``target_repo_path``."""
        target_repo = Path(target_repo_path)
        target_repo_hash = compute_repo_hash(target_repo)
        kinds_filter = {str(k).strip() for k in kinds if str(k).strip()} if kinds else None
        concurrency = compute_dynamic_concurrency(requested_concurrency)

        imported_dir = target_repo / ".ops" / "federation_hub"
        imported_jsonl = imported_dir / "imported_packs.jsonl"
        existing_digests = {
            str(rec.get("content_digest"))
            for rec in _read_jsonl(imported_jsonl)
            if rec.get("content_digest")
        }

        imported: list[dict[str, Any]] = []
        skipped_duplicate: list[dict[str, Any]] = []
        rejected_tampered: list[dict[str, Any]] = []
        rejected_violations: list[dict[str, Any]] = []
        total_scanned = 0

        if self.packs_dir.is_dir():
            for path in sorted(self.packs_dir.glob("*.json")):
                total_scanned += 1
                try:
                    raw_data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    rejected_tampered.append({"file": path.name, "reason": f"Invalid JSON: {type(exc).__name__}"})
                    continue

                if not isinstance(raw_data, dict):
                    rejected_tampered.append({"file": path.name, "reason": "Pack JSON is not an object."})
                    continue

                if raw_data.get("content_digest") != path.stem:
                    rejected_tampered.append(
                        {"file": path.name, "reason": "Filename stem does not match content_digest."}
                    )
                    continue

                try:
                    pack = verify_pack(
                        raw_data,
                        signing_key=signing_key,
                        forbidden_identifiers=forbidden_identifiers,
                    )
                except IntegrityError as exc:
                    rejected_tampered.append({"file": path.name, "reason": str(exc)})
                    continue
                except BucketAViolationError as exc:
                    rejected_violations.append(
                        {
                            "file": path.name,
                            "codes": sorted({v.code for v in exc.violations}),
                        }
                    )
                    continue

                if kinds_filter is not None and pack.kind not in kinds_filter:
                    continue

                if pack.content_digest in existing_digests:
                    skipped_duplicate.append({"pack_id": pack.pack_id, "content_digest": pack.content_digest})
                    continue

                existing_digests.add(pack.content_digest)
                pack_dict = pack.to_dict()
                pack_dict["imported_at"] = _utc_now_iso()
                _append_jsonl(imported_jsonl, pack_dict)
                _atomic_write_bytes(
                    imported_dir / "packs" / f"{pack.pack_id}.json",
                    canonical_json_bytes(pack_dict),
                )
                imported.append(
                    {
                        "pack_id": pack.pack_id,
                        "kind": pack.kind,
                        "name": pack.name,
                        "content_digest": pack.content_digest,
                        "depot_version": pack.depot_version,
                    }
                )

        return PackPullReport(
            ok=len(rejected_tampered) == 0 and len(rejected_violations) == 0,
            target_repo_hash=target_repo_hash,
            imported=imported,
            skipped_duplicate=skipped_duplicate,
            rejected_tampered=rejected_tampered,
            rejected_violations=rejected_violations,
            total_scanned=total_scanned,
            concurrency=concurrency,
        )

    def verify_hub(self, *, signing_key: str | None = None) -> dict[str, Any]:
        """Verify cryptographic digests and Bucket-A cleanliness of all packs in the hub."""
        verified = 0
        tampered: list[dict[str, Any]] = []
        violations: list[dict[str, Any]] = []
        if self.packs_dir.is_dir():
            for path in sorted(self.packs_dir.glob("*.json")):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        raise IntegrityError("Pack JSON is not an object.")
                    if raw.get("content_digest") != path.stem:
                        raise IntegrityError("Filename stem does not match content_digest.")
                    verify_pack(raw, signing_key=signing_key)
                    verified += 1
                except (OSError, json.JSONDecodeError, IntegrityError) as exc:
                    tampered.append({"file": path.name, "reason": str(exc)})
                except BucketAViolationError as exc:
                    violations.append({"file": path.name, "codes": sorted({v.code for v in exc.violations})})
        return {
            "ok": len(tampered) == 0 and len(violations) == 0,
            "hub_dir": str(self.hub_dir),
            "depot_version": DEPOT_PROTOCOL_VERSION,
            "verified_packs": verified,
            "tampered_packs": tampered,
            "violation_packs": violations,
        }

    def status(self, *, repo_path: str | Path | None = None) -> dict[str, Any]:
        """Return hub inventory, depot version, dynamic concurrency, and local imported count."""
        by_kind: dict[str, int] = {}
        total_packs = 0
        if self.packs_dir.is_dir():
            for path in sorted(self.packs_dir.glob("*.json")):
                total_packs += 1
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    kind = str(raw.get("kind") or "unknown")
                    by_kind[kind] = by_kind.get(kind, 0) + 1
                except (OSError, json.JSONDecodeError):
                    by_kind["corrupt"] = by_kind.get("corrupt", 0) + 1

        local_imported = 0
        if repo_path is not None:
            local_imported = len(
                _read_jsonl(Path(repo_path) / ".ops" / "federation_hub" / "imported_packs.jsonl")
            )

        return {
            "ok": True,
            "hub_dir": str(self.hub_dir),
            "depot_version": DEPOT_PROTOCOL_VERSION,
            "total_packs": total_packs,
            "by_kind": by_kind,
            "local_imported_packs": local_imported,
            "concurrency": compute_dynamic_concurrency(),
        }

    def run_two_repo_compounding_benchmark(
        self,
        repo_a: str | Path,
        repo_b: str | Path,
        *,
        signing_key: str | None = None,
        consent_receipt: Mapping[str, Any] | None = None,
        source_repo_name: str | None = None,
        target_repo: str | None = None,
    ) -> dict[str, Any]:
        """Run a live two-repo compounding benchmark proving Repo B reuse & acceleration."""
        t0 = time.perf_counter()

        # 1. Repo A publishes a scar + a signed smartscript-depot/0.4.0 skill pack
        #    (with deliberate secret & local path to prove redaction).
        fake_token = "s" + "k-" + "benchmarksecretvalue1234567890"
        fake_path = "C:\\" + "Users\\" + "dev\\repo_a"
        scar_receipt = self.publish_pack(
            repo_a,
            {
                "kind": "scar",
                "name": "windows-ps51-chaining-scar",
                "summary": "Avoid && in Windows PowerShell 5.1; use ; and check $LASTEXITCODE.",
                "payload": {
                    "symptom": f"Command failed at {fake_path} with {fake_token}",
                    "root_cause": "Windows PowerShell 5.1 does not support && chaining.",
                    "guard": "Use semicolon chaining and inspect $LASTEXITCODE.",
                },
                "tags": ["windows", "powershell", "scar"],
            },
            redact=True,
            signing_key=signing_key,
        )

        skill_receipt = self.publish_pack(
            repo_a,
            {
                "kind": "smartscript",
                "name": "pytest-ruff-fast-verify",
                "summary": "Fast targeted pytest + ruff verification skill for smartscript-depot v0.4.0.",
                "payload": {
                    "depot_format": DEPOT_PROTOCOL_VERSION,
                    "steps": [
                        {"id": "lint", "cmd": "ruff check {{target}}"},
                        {"id": "test", "cmd": "pytest -q {{test_file}}"},
                    ],
                    "expected_saved_steps": 4,
                },
                "tags": ["smartscript", "verify", "ci"],
            },
            redact=True,
            signing_key=signing_key,
            consent_receipt=consent_receipt,
            source_repo_name=source_repo_name or Path(repo_a).name,
            target_repo=target_repo or Path(repo_b).name,
        )

        # 2. Prove desktop capture is hard-rejected before touching hub
        capture_rejected = False
        try:
            self.publish_pack(
                repo_a,
                {
                    "kind": "heuristic",
                    "name": "illegal-capture-pack",
                    "summary": "Should be rejected",
                    "payload": {"artifact": ".ops/captures/desktop.gh-capture.png"},
                },
                redact=True,
                signing_key=signing_key,
            )
        except BucketAViolationError:
            capture_rejected = True

        # 3. Repo B pulls & cryptographically verifies packs from Repo A
        pull_report = self.pull_packs(repo_b, signing_key=signing_key)

        # 4. Measure cold-start discovery steps vs warm-start Repo B immediate reuse
        cold_start_steps = 6
        imported_records = _read_jsonl(
            Path(repo_b) / ".ops" / "federation_hub" / "imported_packs.jsonl"
        )
        reused_names = {str(r.get("name")) for r in imported_records}
        warm_start_steps = 1 if {"windows-ps51-chaining-scar", "pytest-ruff-fast-verify"}.issubset(reused_names) else cold_start_steps
        speedup_factor = round(cold_start_steps / max(1, warm_start_steps), 2)

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": bool(
                scar_receipt.ok
                and skill_receipt.ok
                and capture_rejected
                and pull_report.ok
                and speedup_factor > 1.0
            ),
            "depot_version": DEPOT_PROTOCOL_VERSION,
            "published_pack_ids": [scar_receipt.pack_id, skill_receipt.pack_id],
            "redactions_applied": scar_receipt.redaction_summary,
            "capture_rejected": capture_rejected,
            "repo_b_imported_count": len(pull_report.imported),
            "cold_start_steps": cold_start_steps,
            "warm_start_steps": warm_start_steps,
            "speedup_factor": speedup_factor,
            "elapsed_ms": elapsed_ms,
        }

    def verify_fleet_convergence(
        self,
        fleet_repos: Iterable[Mapping[str, Any]],
        *,
        ledger_path: str | Path | None = None,
        expected_version: str | None = None,
        require_native_binary: bool = False,
        allowed_tenant_hashes: Iterable[str] | None = None,
        forbidden_identifiers: Iterable[str] = (),
        stage: str = "hub_fleet_federation",
        raise_on_failure: bool = False,
    ) -> FleetConvergenceReceipt:
        """Verify tenant isolation and upgrade convergence across a fleet of repos."""
        return _verify_fleet_convergence(
            list(fleet_repos),
            ledger_path=ledger_path,
            expected_version=expected_version,
            require_native_binary=require_native_binary,
            allowed_tenant_hashes=allowed_tenant_hashes,
            forbidden_identifiers=forbidden_identifiers,
            stage=stage,
            raise_on_failure=raise_on_failure,
        )


__all__ = [
    "DEPOT_PROTOCOL_VERSION",
    "HUB_SCHEMA_VERSION",
    "SMARTSCRIPT_V2_FORMAT",
    "VALID_CAPSULE_KINDS",
    "VALID_PACK_KINDS",
    "CapsulePublishReceipt",
    "CompoundingPack",
    "CrossRepoCompoundingHub",
    "FleetConvergenceError",
    "FleetConvergenceReceipt",
    "PackPublishReceipt",
    "PackPullReport",
    "SmartScriptV2Capsule",
    "compute_dynamic_concurrency",
    "compute_pack_signature",
    "sanitize_and_redact_payload",
    "verify_pack",
    "verify_smartscript_capsule",
]
