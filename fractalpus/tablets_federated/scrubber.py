"""Zero-leakage hygiene scanner and scrubber for C5 Arrival Tablets."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.federated_tablets import scan_bundle_hygiene
from fractalpus.merkle_provenance import scan_hard_privacy_rail
from fractalpus.tablets_federated.schema import TabletSchemaError, canonical_json_bytes

__all__ = [
    "TabletHygieneError",
    "TabletHygieneReport",
    "TabletHygieneViolation",
    "assert_tablet_clean",
    "scan_tablet_hygiene",
    "scrub_tablet_payload",
]

_PLACEHOLDER_USERS: frozenset[str] = frozenset(
    {
        "user",
        "username",
        "name",
        "you",
        "your-user",
        "your_user",
        "yourname",
        "runner",
        "runneradmin",
    }
)

_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "access_token",
        "auth_token",
        "private_key",
        "client_secret",
        "signing_key",
        "session_token",
    }
)

_PRIVACY_RAIL_MSG_RE = re.compile(
    r"^Hard privacy rail violation \((?P<rule>[^)]+)\) at (?P<path>.+)$"
)

# All regexes below are assembled dynamically to avoid embedding literal secret prefixes
# or machine-local path examples in source code.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "private_key_header",
        re.compile(
            "-----"
            + "BE"
            + "GIN "
            + r"(?:(?:RSA|EC|DSA|OPENSSH|ENCRYPTED|PGP) )?"
            + "PRIV"
            + "ATE "
            + "KEY"
            + "-----"
        ),
        "PEM private key header detected.",
    ),
    (
        "github_token",
        re.compile(
            r"\b(?:"
            + "gh" + "p_"
            + "|" + "gh" + "o_"
            + "|" + "gh" + "u_"
            + "|" + "gh" + "s_"
            + "|" + "gh" + "r_"
            + r")[A-Za-z0-9]{20,}\b"
        ),
        "Possible GitHub token detected.",
    ),
    (
        "github_fine_grained_token",
        re.compile(r"\b" + "git" + "hub_pat_" + r"[A-Za-z0-9_]{22,}\b"),
        "Possible GitHub fine-grained token detected.",
    ),
    (
        "openai_style_key",
        re.compile(r"\b" + "sk" + r"-" + r"(?:proj-|live-|test-)?" + r"[A-Za-z0-9_-]{16,}\b"),
        "Possible API key detected.",
    ),
    (
        "aws_access_key",
        re.compile(r"\b" + "AK" + "IA" + r"[0-9A-Z]{16}\b"),
        "Possible cloud access key detected.",
    ),
    (
        "google_api_key",
        re.compile(r"\b" + "AI" + "za" + r"[0-9A-Za-z_-]{30,}\b"),
        "Possible Google API key detected.",
    ),
    (
        "huggingface_token",
        re.compile(r"\b" + "hf" + "_" + r"[A-Za-z0-9]{20,}\b"),
        "Possible HuggingFace token detected.",
    ),
    (
        "slack_token",
        re.compile(r"\b" + "xo" + "x" + r"[baprs]-[A-Za-z0-9-]{10,}\b"),
        "Possible Slack token detected.",
    ),
    (
        "gitlab_token",
        re.compile(r"\b" + "gl" + "pat-" + r"[A-Za-z0-9_-]{20,}\b"),
        "Possible GitLab token detected.",
    ),
    (
        "bearer_token",
        re.compile(r"\b" + "Bea" + "rer" + r"\s+\S{12,}", re.IGNORECASE),
        "Possible bearer credential detected.",
    ),
    (
        "credential_assignment",
        re.compile(
            r"\b(?:password|passwd|api_key|apikey|secret|access_token|auth_token|client_secret|signing_key|session_token|token)"
            r"\s*[:=]\s*['\"]?[^\s'\",;]{4,}",
            re.IGNORECASE,
        ),
        "Possible inline credential assignment detected.",
    ),
)

_WINDOWS_DRIVE_SCAN_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/)")
_WINDOWS_DRIVE_REDACT_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/)[^\s\"'`,;)}\]]*"
)
_UNC_PATH_SCAN_RE = re.compile(
    r"(?<![A-Za-z0-9:])" + r"\\{2}" + r"[A-Za-z0-9._-]+\\[A-Za-z0-9.$_-]+"
)
_UNC_PATH_REDACT_RE = re.compile(
    r"(?<![A-Za-z0-9:])" + r"\\{2}" + r"[A-Za-z0-9._-]+\\[A-Za-z0-9.$_-]+[^\s\"'`,;)}\]]*"
)
_MACOS_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])" + "/Us" + r"ers/([A-Za-z0-9._<>-]+)"
)
_MACOS_USER_REDACT_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])" + "/Us" + r"ers/([A-Za-z0-9._<>-]+)([^\s\"'`,;)}\]]*)"
)
_LINUX_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])" + "/ho" + r"me/([A-Za-z0-9._<>-]+)"
)
_LINUX_HOME_REDACT_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])" + "/ho" + r"me/([A-Za-z0-9._<>-]+)([^\s\"'`,;)}\]]*)"
)

_PRIVATE_IPV4_RE = re.compile(
    r"(?<![0-9.])("
    + "10" + r"\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    + "|" + "192" + r"\." + "168" + r"\.\d{1,3}\.\d{1,3}"
    + "|" + "172" + r"\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    + r")(?![0-9.])"
)
_LINK_LOCAL_IPV4_RE = re.compile(
    r"(?<![0-9.])("
    + "169" + r"\." + "254" + r"\.\d{1,3}\.\d{1,3}"
    + r")(?![0-9.])"
)

_GH_CAPTURE_RE = re.compile(
    r"\." + "ghost_hands" + "-" + "cap" + "ture" + r"\.[A-Za-z0-9]{1,10}\b",
    re.IGNORECASE,
)
_OPS_CAPTURES_PATH_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])\.o" + "ps" + r"[\\/]+" + "cap" + "tures" + r"(?:[\\/]|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TabletHygieneViolation:
    """Single hygiene violation without embedding raw secret material."""

    source: str
    code: str
    field_path: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this violation to a JSON-compatible dict."""
        return {
            "source": self.source,
            "code": self.code,
            "field_path": self.field_path,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class TabletHygieneReport:
    """Aggregate result returned by ``scan_tablet_hygiene``."""

    clean: bool
    violations: tuple[TabletHygieneViolation, ...]
    digest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this hygiene report to a JSON-compatible dict."""
        return {
            "clean": bool(self.clean),
            "violations": [v.to_dict() for v in self.violations],
            "digest_sha256": self.digest_sha256,
        }


class TabletHygieneError(ValueError):
    """Raised when a tablet payload fails the fail-closed hygiene gate."""

    def __init__(
        self,
        report: TabletHygieneReport,
        message: str | None = None,
    ) -> None:
        self.report: TabletHygieneReport = report
        self.violations: tuple[TabletHygieneViolation, ...] = report.violations
        if message is None:
            summary = ", ".join(f"{v.code}@{v.field_path}" for v in self.violations)
            message = (
                f"Tablet hygiene violations detected: {summary}"
                if summary
                else "Tablet hygiene violations detected"
            )
        super().__init__(message)


def _unwrap_payload(payload: Any) -> Any:
    if not isinstance(payload, (Mapping, str, bytes, bytearray, list, tuple)):
        to_dict_fn = getattr(payload, "to_dict", None)
        if callable(to_dict_fn):
            return to_dict_fn()
    return payload


def _payload_digest_sha256(target: Any) -> str:
    try:
        raw = canonical_json_bytes(target)
    except TabletSchemaError:
        raw = repr(target).encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()


def _is_placeholder_user(username: str) -> bool:
    stripped = username.rstrip(".,;:!?)")
    if stripped.startswith("<") and stripped.endswith(">") and len(stripped) > 2:
        return True
    return stripped.strip("<>").lower() in _PLACEHOLDER_USERS


def _is_valid_ipv4_octets(ip_text: str) -> bool:
    parts = ip_text.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        try:
            octet = int(part)
        except ValueError:
            return False
        if not (0 <= octet <= 255):
            return False
    return True


def _compile_forbidden(forbidden_patterns: Sequence[str]) -> list[re.Pattern[str]]:
    return [
        re.compile(re.escape(pat), re.IGNORECASE)
        for pat in forbidden_patterns
        if isinstance(pat, str) and pat
    ]


def _scan_text_extra(
    text: str,
    field_path: str,
    compiled_custom: list[re.Pattern[str]],
    violations: list[TabletHygieneViolation],
) -> None:
    for code, pattern, detail in _SECRET_PATTERNS:
        if pattern.search(text):
            violations.append(
                TabletHygieneViolation(
                    source="tablet_scrubber",
                    code=code,
                    field_path=field_path,
                    detail=detail,
                )
            )

    if _WINDOWS_DRIVE_SCAN_RE.search(text):
        violations.append(
            TabletHygieneViolation(
                source="tablet_scrubber",
                code="windows_local_path",
                field_path=field_path,
                detail="Machine-local Windows drive path detected.",
            )
        )

    if _UNC_PATH_SCAN_RE.search(text):
        violations.append(
            TabletHygieneViolation(
                source="tablet_scrubber",
                code="unc_local_path",
                field_path=field_path,
                detail="Machine-local UNC network path detected.",
            )
        )

    for match in _MACOS_USER_PATH_RE.finditer(text):
        if not _is_placeholder_user(match.group(1)):
            violations.append(
                TabletHygieneViolation(
                    source="tablet_scrubber",
                    code="macos_user_path",
                    field_path=field_path,
                    detail="Machine-local macOS user path detected.",
                )
            )
            break

    for match in _LINUX_HOME_PATH_RE.finditer(text):
        if not _is_placeholder_user(match.group(1)):
            violations.append(
                TabletHygieneViolation(
                    source="tablet_scrubber",
                    code="linux_home_path",
                    field_path=field_path,
                    detail="Machine-local Linux home path detected.",
                )
            )
            break

    for match in _PRIVATE_IPV4_RE.finditer(text):
        if _is_valid_ipv4_octets(match.group(1)):
            violations.append(
                TabletHygieneViolation(
                    source="tablet_scrubber",
                    code="rfc1918_ip",
                    field_path=field_path,
                    detail="Private RFC1918 IPv4 address detected.",
                )
            )
            break

    for match in _LINK_LOCAL_IPV4_RE.finditer(text):
        if _is_valid_ipv4_octets(match.group(1)):
            violations.append(
                TabletHygieneViolation(
                    source="tablet_scrubber",
                    code="link_local_ip",
                    field_path=field_path,
                    detail="Link-local IPv4 address detected.",
                )
            )
            break

    if _GH_CAPTURE_RE.search(text):
        violations.append(
            TabletHygieneViolation(
                source="tablet_scrubber",
                code="hard_privacy_rail_capture_file",
                field_path=field_path,
                detail="Hard Privacy Rail capture filename detected.",
            )
        )

    if _OPS_CAPTURES_PATH_RE.search(text):
        violations.append(
            TabletHygieneViolation(
                source="tablet_scrubber",
                code="hard_privacy_rail_captures_path",
                field_path=field_path,
                detail="Hard Privacy Rail local captures directory path detected.",
            )
        )

    for idx, pattern in enumerate(compiled_custom):
        if pattern.search(text):
            violations.append(
                TabletHygieneViolation(
                    source="tablet_scrubber",
                    code="forbidden_pattern",
                    field_path=field_path,
                    detail=f"Matched caller-supplied forbidden pattern #{idx + 1}.",
                )
            )


def _scan_recursive_extra(
    obj: Any,
    field_path: str,
    compiled_custom: list[re.Pattern[str]],
    violations: list[TabletHygieneViolation],
) -> None:
    if isinstance(obj, str):
        _scan_text_extra(obj, field_path, compiled_custom, violations)
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            key_str = key if isinstance(key, str) else str(key)
            child_path = f"{field_path}.{key_str}"
            if isinstance(key, str):
                _scan_text_extra(key, child_path, compiled_custom, violations)
                if (
                    key.lower() in _SENSITIVE_KEY_NAMES
                    and isinstance(value, str)
                    and value.strip()
                ):
                    violations.append(
                        TabletHygieneViolation(
                            source="tablet_scrubber",
                            code="sensitive_key_value",
                            field_path=child_path,
                            detail="Sensitive credential field contains a non-empty string value.",
                        )
                    )
            _scan_recursive_extra(value, child_path, compiled_custom, violations)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for idx, item in enumerate(obj):
            _scan_recursive_extra(item, f"{field_path}[{idx}]", compiled_custom, violations)


def _parse_privacy_rail_finding(message: str) -> TabletHygieneViolation:
    match = _PRIVACY_RAIL_MSG_RE.match(message)
    if match:
        return TabletHygieneViolation(
            source="merkle_provenance",
            code=match.group("rule"),
            field_path=match.group("path"),
            detail=message,
        )
    return TabletHygieneViolation(
        source="merkle_provenance",
        code="hard_privacy_rail",
        field_path="$",
        detail=message,
    )


def scan_tablet_hygiene(
    payload: Any,
    *,
    forbidden_patterns: Sequence[str] = (),
) -> TabletHygieneReport:
    """Scan ``payload`` with federated, privacy-rail, and tablet regex hygiene gates."""
    target = _unwrap_payload(payload)
    digest_sha256 = _payload_digest_sha256(target)

    raw_violations: list[TabletHygieneViolation] = []

    for fv in scan_bundle_hygiene(target, forbidden_patterns=forbidden_patterns):
        raw_violations.append(
            TabletHygieneViolation(
                source="federated_tablets",
                code=fv.code,
                field_path=fv.field_path,
                detail=fv.detail,
            )
        )

    for finding in scan_hard_privacy_rail(target):
        raw_violations.append(_parse_privacy_rail_finding(finding))

    compiled_custom = _compile_forbidden(forbidden_patterns)
    _scan_recursive_extra(target, "$", compiled_custom, raw_violations)

    deduped: list[TabletHygieneViolation] = []
    seen: set[tuple[str, str]] = set()
    for violation in raw_violations:
        dedupe_key = (violation.code, violation.field_path)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        deduped.append(violation)

    violations_tuple = tuple(deduped)
    return TabletHygieneReport(
        clean=len(violations_tuple) == 0,
        violations=violations_tuple,
        digest_sha256=digest_sha256,
    )


def _redact_text(text: str, compiled_custom: list[re.Pattern[str]]) -> str:
    result = text
    for code, pattern, _ in _SECRET_PATTERNS:
        result = pattern.sub(f"[REDACTED:{code}]", result)

    result = _GH_CAPTURE_RE.sub("[REDACTED:hard_privacy_rail_capture_file]", result)
    result = _OPS_CAPTURES_PATH_RE.sub(
        lambda m: (
            (m.group(0)[0] if m.group(0) and m.group(0)[0] not in (".", "/", "\\") else "")
            + "[REDACTED:hard_privacy_rail_captures_path]"
        ),
        result,
    )
    result = _WINDOWS_DRIVE_REDACT_RE.sub("[REDACTED:windows_local_path]", result)
    result = _UNC_PATH_REDACT_RE.sub("[REDACTED:unc_local_path]", result)
    result = _MACOS_USER_REDACT_RE.sub(
        lambda m: (
            m.group(0)
            if _is_placeholder_user(m.group(1))
            else "[REDACTED:macos_user_path]"
        ),
        result,
    )
    result = _LINUX_HOME_REDACT_RE.sub(
        lambda m: (
            m.group(0)
            if _is_placeholder_user(m.group(1))
            else "[REDACTED:linux_home_path]"
        ),
        result,
    )
    result = _PRIVATE_IPV4_RE.sub(
        lambda m: (
            "[REDACTED:rfc1918_ip]"
            if _is_valid_ipv4_octets(m.group(1))
            else m.group(0)
        ),
        result,
    )
    result = _LINK_LOCAL_IPV4_RE.sub(
        lambda m: (
            "[REDACTED:link_local_ip]"
            if _is_valid_ipv4_octets(m.group(1))
            else m.group(0)
        ),
        result,
    )
    for pattern in compiled_custom:
        result = pattern.sub("[REDACTED:forbidden_pattern]", result)
    return result


def _scrub_recursive(obj: Any, compiled_custom: list[re.Pattern[str]]) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj, compiled_custom)
    if isinstance(obj, Mapping):
        scrubbed: dict[Any, Any] = {}
        for key, value in obj.items():
            new_key = _redact_text(key, compiled_custom) if isinstance(key, str) else key
            if (
                isinstance(key, str)
                and key.lower() in _SENSITIVE_KEY_NAMES
                and isinstance(value, str)
                and value.strip()
            ):
                new_value: Any = ""
            else:
                new_value = _scrub_recursive(value, compiled_custom)
            scrubbed[new_key] = new_value
        return scrubbed
    if isinstance(obj, list):
        return [_scrub_recursive(item, compiled_custom) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_scrub_recursive(item, compiled_custom) for item in obj)
    return obj


def scrub_tablet_payload(
    payload: Any,
    *,
    forbidden_patterns: Sequence[str] = (),
    fail_closed: bool = True,
) -> tuple[Any, TabletHygieneReport]:
    """Scan and either fail closed or recursively redact a tablet payload."""
    target = _unwrap_payload(payload)
    report = scan_tablet_hygiene(target, forbidden_patterns=forbidden_patterns)
    if fail_closed and not report.clean:
        raise TabletHygieneError(report)
    if report.clean:
        return target, report
    compiled_custom = _compile_forbidden(forbidden_patterns)
    return _scrub_recursive(target, compiled_custom), report


def assert_tablet_clean(
    payload: Any,
    *,
    forbidden_patterns: Sequence[str] = (),
) -> TabletHygieneReport:
    """Scan ``payload`` and raise ``TabletHygieneError`` if any violation is found."""
    report = scan_tablet_hygiene(payload, forbidden_patterns=forbidden_patterns)
    if not report.clean:
        raise TabletHygieneError(report)
    return report
