"""Automated dependency drift and SPDX license compliance gate.

Validates declared/locked dependency manifests against observed/installed
snapshots for version pinning, cryptographic hash integrity (SHA-256 / SHA-384),
undeclared or missing packages, and SPDX license expression compliance.

Pure Python 3.10+ standard library implementation.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

DEFAULT_ALLOWED_SPDX: frozenset[str] = frozenset(
    {
        "MIT",
        "Apache-2.0",
        "BSD-3-Clause",
        "BSD-2-Clause",
        "ISC",
        "PSF-2.0",
        "MPL-2.0",
    }
)

DEFAULT_DENIED_SPDX: frozenset[str] = frozenset(
    {
        "AGPL-3.0-only",
        "AGPL-3.0-or-later",
        "GPL-3.0-only",
        "GPL-3.0-or-later",
        "GPL-2.0-only",
        "GPL-2.0-or-later",
        "SSPL-1.0",
    }
)

VIOLATION_VERSION_DRIFT = "VERSION_DRIFT"
VIOLATION_HASH_DRIFT = "HASH_DRIFT"
VIOLATION_UNPINNED_DEPENDENCY = "UNPINNED_DEPENDENCY"
VIOLATION_UNDECLARED_EXTRA_PACKAGE = "UNDECLARED_EXTRA_PACKAGE"
VIOLATION_MISSING_DECLARED_PACKAGE = "MISSING_DECLARED_PACKAGE"
VIOLATION_SPDX_DENIED_LICENSE = "SPDX_DENIED_LICENSE"
VIOLATION_SPDX_UNKNOWN_LICENSE = "SPDX_UNKNOWN_LICENSE"

_UNKNOWN_MARKERS: frozenset[str] = frozenset({"", "unknown", "none", "noassertion"})
_PEP503_RE = re.compile(r"[-_.]+")
_SPDX_TOKEN_RE = re.compile(r"\(|\)|[A-Za-z0-9.\-+]+")


def normalize_package_name(name: str) -> str:
    """Normalize a package name according to PEP 503."""
    return _PEP503_RE.sub("-", name).strip().lower()


def _normalize_digest(digest: str | None) -> str | None:
    if digest is None:
        return None
    cleaned = digest.strip().lower()
    return cleaned or None


def _normalize_version(version: str | None) -> str | None:
    if version is None:
        return None
    cleaned = version.strip()
    return cleaned or None


@dataclass(frozen=True, slots=True)
class LicensePolicy:
    """SPDX license allow/deny policy with configurable unknown fail-closed behavior."""

    allowed_spdx: frozenset[str] = DEFAULT_ALLOWED_SPDX
    denied_spdx: frozenset[str] = DEFAULT_DENIED_SPDX
    fail_closed_unknown: bool = True

    def allowed_lookup(self) -> frozenset[str]:
        """Return lowercased allowed SPDX identifiers."""
        return frozenset(item.strip().lower() for item in self.allowed_spdx if item.strip())

    def denied_lookup(self) -> frozenset[str]:
        """Return lowercased denied SPDX identifiers."""
        return frozenset(item.strip().lower() for item in self.denied_spdx if item.strip())


@dataclass(frozen=True, slots=True)
class DependencySnapshot:
    """Declared or observed package metadata used for drift and license checks."""

    name: str
    version: str | None = None
    sha256: str | None = None
    sha384: str | None = None
    spdx_license: str | None = None
    pinned: bool = True

    def normalized_name(self) -> str:
        """Return the PEP 503 normalized package name."""
        return normalize_package_name(self.name)


@dataclass(frozen=True, slots=True)
class DependencyLicenseViolation:
    """Single dependency drift or SPDX license compliance violation."""

    code: str
    package: str
    detail: str
    expected: str | None = None
    observed: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize violation to a JSON-compatible dictionary."""
        return {
            "code": self.code,
            "package": self.package,
            "detail": self.detail,
            "expected": self.expected,
            "observed": self.observed,
        }


@dataclass(frozen=True, slots=True)
class DependencyLicenseGateReceipt:
    """Structured receipt emitted by the dependency drift and SPDX license gate."""

    compliant: bool
    timestamp: str
    violations: tuple[DependencyLicenseViolation, ...]
    checked_packages: int
    offending_packages: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        return {
            "compliant": self.compliant,
            "timestamp": self.timestamp,
            "violations": [v.to_dict() for v in self.violations],
            "checked_packages": self.checked_packages,
            "offending_packages": list(self.offending_packages),
        }


class _SpdxParseError(ValueError):
    """Raised when an SPDX compound expression cannot be parsed cleanly."""


class _SpdxEvaluator:
    """Recursive-descent evaluator for SPDX expressions (parentheses, AND, OR)."""

    def __init__(self, tokens: list[str], policy: LicensePolicy) -> None:
        self._tokens = tokens
        self._pos = 0
        self._allowed = policy.allowed_lookup()
        self._denied = policy.denied_lookup()

    def _peek(self) -> str | None:
        if self._pos < len(self._tokens):
            return self._tokens[self._pos]
        return None

    def _consume(self) -> str:
        tok = self._tokens[self._pos]
        self._pos += 1
        return tok

    def evaluate(self) -> str:
        """Evaluate the full token stream to ``allowed``, ``denied``, or ``unknown``."""
        if not self._tokens:
            raise _SpdxParseError("empty SPDX expression")
        result = self._parse_or()
        if self._peek() is not None:
            raise _SpdxParseError(f"unexpected trailing token: {self._peek()!r}")
        return result

    def _parse_or(self) -> str:
        results = [self._parse_and()]
        while (tok := self._peek()) is not None and tok.upper() == "OR":
            self._consume()
            results.append(self._parse_and())
        if len(results) == 1:
            return results[0]
        if "allowed" in results:
            return "allowed"
        if "denied" in results:
            return "denied"
        return "unknown"

    def _parse_and(self) -> str:
        results = [self._parse_primary()]
        while (tok := self._peek()) is not None and tok.upper() == "AND":
            self._consume()
            results.append(self._parse_primary())
        if len(results) == 1:
            return results[0]
        if "denied" in results:
            return "denied"
        if "unknown" in results:
            return "unknown"
        return "allowed"

    def _parse_primary(self) -> str:
        tok = self._peek()
        if tok is None:
            raise _SpdxParseError("unexpected end of SPDX expression")
        if tok == "(":
            self._consume()
            inner = self._parse_or()
            closing = self._peek()
            if closing != ")":
                raise _SpdxParseError("unclosed parenthesis in SPDX expression")
            self._consume()
            return inner
        if tok == ")" or tok.upper() in ("AND", "OR", "WITH"):
            raise _SpdxParseError(f"unexpected token in SPDX expression: {tok!r}")

        ident = self._consume().lower()
        # Handle optional SPDX exception clause: `<license> WITH <exception>`.
        next_tok = self._peek()
        if next_tok is not None and next_tok.upper() == "WITH":
            self._consume()
            exc_tok = self._peek()
            if exc_tok is None or exc_tok in ("(", ")") or exc_tok.upper() in ("AND", "OR", "WITH"):
                raise _SpdxParseError("missing exception identifier after WITH")
            self._consume()

        if ident in _UNKNOWN_MARKERS:
            return "unknown"
        if ident in self._denied:
            return "denied"
        if ident in self._allowed:
            return "allowed"
        return "unknown"


def _tokenize_spdx(expression: str) -> list[str]:
    tokens: list[str] = []
    pos = 0
    length = len(expression)
    while pos < length:
        if expression[pos].isspace():
            pos += 1
            continue
        match = _SPDX_TOKEN_RE.match(expression, pos)
        if match is None:
            raise _SpdxParseError(f"invalid character in SPDX expression at index {pos}")
        tokens.append(match.group(0))
        pos = match.end()
    return tokens


def evaluate_spdx_expression(
    expression: str | None,
    policy: LicensePolicy | None = None,
) -> tuple[str, str]:
    """Evaluate an SPDX license expression against ``policy``.

    Returns ``(status, detail)`` where ``status`` is one of:
    ``"allowed"``, ``"denied"``, or ``"unknown"``.
    """
    active_policy = policy if policy is not None else LicensePolicy()
    if expression is None:
        return ("unknown", "missing SPDX license identifier")

    raw = expression.strip()
    if raw.lower() in _UNKNOWN_MARKERS:
        return ("unknown", f"unknown or empty SPDX license identifier: {expression!r}")

    try:
        tokens = _tokenize_spdx(raw)
        status = _SpdxEvaluator(tokens, active_policy).evaluate()
    except _SpdxParseError as exc:
        return ("unknown", f"malformed SPDX expression {raw!r}: {exc}")

    if status == "allowed":
        return ("allowed", f"SPDX expression {raw!r} is allowed by policy")
    if status == "denied":
        return ("denied", f"SPDX expression {raw!r} is denied by policy")
    return ("unknown", f"SPDX expression {raw!r} is unrecognized under policy")


def _check_license(
    pkg_name: str,
    expression: str | None,
    policy: LicensePolicy,
    violations: list[DependencyLicenseViolation],
) -> None:
    status, detail = evaluate_spdx_expression(expression, policy)
    if status == "denied":
        violations.append(
            DependencyLicenseViolation(
                code=VIOLATION_SPDX_DENIED_LICENSE,
                package=pkg_name,
                detail=detail,
                expected="allowed SPDX license",
                observed=expression,
            )
        )
    elif status == "unknown" and policy.fail_closed_unknown:
        violations.append(
            DependencyLicenseViolation(
                code=VIOLATION_SPDX_UNKNOWN_LICENSE,
                package=pkg_name,
                detail=detail,
                expected="known allowed SPDX license",
                observed=expression,
            )
        )


def evaluate_dependency_and_license_gate(
    declared: Sequence[DependencySnapshot],
    installed: Sequence[DependencySnapshot],
    policy: LicensePolicy | None = None,
) -> DependencyLicenseGateReceipt:
    """Evaluate declared vs installed dependencies for drift and SPDX compliance."""
    active_policy = policy if policy is not None else LicensePolicy()
    declared_map: dict[str, DependencySnapshot] = {
        snap.normalized_name(): snap for snap in declared
    }
    installed_map: dict[str, DependencySnapshot] = {
        snap.normalized_name(): snap for snap in installed
    }

    violations: list[DependencyLicenseViolation] = []
    all_names = sorted(set(declared_map) | set(installed_map))

    for pkg_name in all_names:
        decl = declared_map.get(pkg_name)
        inst = installed_map.get(pkg_name)

        if decl is not None and inst is None:
            violations.append(
                DependencyLicenseViolation(
                    code=VIOLATION_MISSING_DECLARED_PACKAGE,
                    package=pkg_name,
                    detail=f"declared package {pkg_name!r} is not installed",
                    expected=_normalize_version(decl.version) or "installed",
                    observed=None,
                )
            )
            _check_license(pkg_name, decl.spdx_license, active_policy, violations)
            continue

        if decl is None and inst is not None:
            violations.append(
                DependencyLicenseViolation(
                    code=VIOLATION_UNDECLARED_EXTRA_PACKAGE,
                    package=pkg_name,
                    detail=f"installed package {pkg_name!r} is not declared in manifest",
                    expected=None,
                    observed=_normalize_version(inst.version) or "installed",
                )
            )
            _check_license(pkg_name, inst.spdx_license, active_policy, violations)
            continue

        assert decl is not None and inst is not None
        decl_version = _normalize_version(decl.version)
        inst_version = _normalize_version(inst.version)

        if not decl.pinned or decl_version is None:
            violations.append(
                DependencyLicenseViolation(
                    code=VIOLATION_UNPINNED_DEPENDENCY,
                    package=pkg_name,
                    detail=f"declared package {pkg_name!r} is not pinned to an exact version",
                    expected="pinned exact version",
                    observed=decl.version,
                )
            )
        elif inst_version != decl_version:
            violations.append(
                DependencyLicenseViolation(
                    code=VIOLATION_VERSION_DRIFT,
                    package=pkg_name,
                    detail=(
                        f"version drift for {pkg_name!r}: "
                        f"declared {decl_version!r}, installed {inst_version!r}"
                    ),
                    expected=decl_version,
                    observed=inst_version,
                )
            )

        decl_sha256 = _normalize_digest(decl.sha256)
        inst_sha256 = _normalize_digest(inst.sha256)
        if decl_sha256 is not None and inst_sha256 != decl_sha256:
            violations.append(
                DependencyLicenseViolation(
                    code=VIOLATION_HASH_DRIFT,
                    package=pkg_name,
                    detail=f"SHA-256 hash drift for {pkg_name!r}",
                    expected=decl_sha256,
                    observed=inst_sha256,
                )
            )

        decl_sha384 = _normalize_digest(decl.sha384)
        inst_sha384 = _normalize_digest(inst.sha384)
        if decl_sha384 is not None and inst_sha384 != decl_sha384:
            violations.append(
                DependencyLicenseViolation(
                    code=VIOLATION_HASH_DRIFT,
                    package=pkg_name,
                    detail=f"SHA-384 hash drift for {pkg_name!r}",
                    expected=decl_sha384,
                    observed=inst_sha384,
                )
            )

        effective_license = (
            inst.spdx_license if inst.spdx_license is not None else decl.spdx_license
        )
        _check_license(pkg_name, effective_license, active_policy, violations)

    offending = tuple(sorted({v.package for v in violations}))
    return DependencyLicenseGateReceipt(
        compliant=len(violations) == 0,
        timestamp=datetime.now(timezone.utc).isoformat(),
        violations=tuple(violations),
        checked_packages=len(all_names),
        offending_packages=offending,
    )


__all__ = [
    "DEFAULT_ALLOWED_SPDX",
    "DEFAULT_DENIED_SPDX",
    "VIOLATION_HASH_DRIFT",
    "VIOLATION_MISSING_DECLARED_PACKAGE",
    "VIOLATION_SPDX_DENIED_LICENSE",
    "VIOLATION_SPDX_UNKNOWN_LICENSE",
    "VIOLATION_UNDECLARED_EXTRA_PACKAGE",
    "VIOLATION_UNPINNED_DEPENDENCY",
    "VIOLATION_VERSION_DRIFT",
    "DependencyLicenseGateReceipt",
    "DependencyLicenseViolation",
    "DependencySnapshot",
    "LicensePolicy",
    "evaluate_dependency_and_license_gate",
    "evaluate_spdx_expression",
    "normalize_package_name",
]
