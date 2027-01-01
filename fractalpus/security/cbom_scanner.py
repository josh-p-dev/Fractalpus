"""Cryptographic Bill of Materials (CBOM) and PQC hygiene scanner.

Classifies cryptographic primitives across Python (AST-aware, skipping
docstrings and comments) and line-based languages (Blood, Rust, YAML)
into CNSA 2.0 approved, transitional, and deprecated/blocked tiers.
"""

from __future__ import annotations

import ast
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.security.license_and_dep_gate import (
    DependencyLicenseGateReceipt,
    DependencySnapshot,
    LicensePolicy,
    evaluate_dependency_and_license_gate,
)

SCHEMA_VERSION = "1.0"
TOOL_NAME = "fractalpus.security.cbom_scanner"

STATUS_CNSA2_APPROVED = "cnsa2_approved"
STATUS_TRANSITIONAL = "transitional"
STATUS_DEPRECATED_BLOCKED = "deprecated_blocked"

SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".py": "python",
    ".blood": "blood",
    ".rs": "rust",
    ".yml": "yaml",
    ".yaml": "yaml",
}

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".worktrees",
        ".ops",
        "target",
        "dist",
        "build",
        "__pycache__",
        "node_modules",
        ".blood-cache",
        "neg_compile_test",
        "negative_compile",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

_HYBRID_PQC_RE = re.compile(
    r"(?<![a-zA-Z0-9])(?:ml[-_]?dsa|slh[-_]?dsa|ml[-_]?kem|hybrid)(?![a-zA-Z0-9])",
    re.IGNORECASE,
)

# Each rule: (compiled_regex, primitive_name_or_None_for_dynamic, category, status)
_CLASSIFICATION_RULES: tuple[tuple[re.Pattern[str], str | None, str, str], ...] = (
    # CNSA 2.0 approved
    (
        re.compile(r"(?<![a-zA-Z0-9])sha[-_]?384(?![a-zA-Z0-9])", re.IGNORECASE),
        "SHA-384",
        "hash",
        STATUS_CNSA2_APPROVED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])sha[-_]?512(?![a-zA-Z0-9])", re.IGNORECASE),
        "SHA-512",
        "hash",
        STATUS_CNSA2_APPROVED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])slh[-_]?dsa(?![a-zA-Z0-9])", re.IGNORECASE),
        "SLH-DSA",
        "signature",
        STATUS_CNSA2_APPROVED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])ml[-_]?dsa[-_]?87(?![a-zA-Z0-9])", re.IGNORECASE),
        "ML-DSA-87",
        "signature",
        STATUS_CNSA2_APPROVED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])ml[-_]?kem[-_]?1024(?![a-zA-Z0-9])", re.IGNORECASE),
        "ML-KEM-1024",
        "kem",
        STATUS_CNSA2_APPROVED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])aes[-_]?256(?![a-zA-Z0-9])", re.IGNORECASE),
        "AES-256",
        "symmetric",
        STATUS_CNSA2_APPROVED,
    ),
    # Transitional
    (
        re.compile(r"(?<![a-zA-Z0-9])sha[-_]?256(?![a-zA-Z0-9])", re.IGNORECASE),
        "SHA-256",
        "hash",
        STATUS_TRANSITIONAL,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])rsa[-_]?3072(?![a-zA-Z0-9])", re.IGNORECASE),
        "RSA-3072",
        "signature",
        STATUS_TRANSITIONAL,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])rsa[-_]?4096(?![a-zA-Z0-9])", re.IGNORECASE),
        "RSA-4096",
        "signature",
        STATUS_TRANSITIONAL,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])x25519(?![a-zA-Z0-9])", re.IGNORECASE),
        "X25519",
        "kex",
        STATUS_TRANSITIONAL,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])ml[-_]?kem[-_]?768(?![a-zA-Z0-9])", re.IGNORECASE),
        "ML-KEM-768",
        "kem",
        STATUS_TRANSITIONAL,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])ml[-_]?dsa[-_]?65(?![a-zA-Z0-9])", re.IGNORECASE),
        "ML-DSA-65",
        "signature",
        STATUS_TRANSITIONAL,
    ),
    # Deprecated / blocked
    (
        re.compile(
            r"(?<![a-zA-Z0-9])(?<!slh-)(?<!slh_)(?<!ml-)(?<!ml_)dsa(?:privatekey|publickey|parameters)?(?![a-zA-Z0-9])",
            re.IGNORECASE,
        ),
        "DSA",
        "signature",
        STATUS_DEPRECATED_BLOCKED,
    ),
    (
        re.compile(
            r"(?<![a-zA-Z0-9])dh[ _-]*group[ _-]*(22|23|24)(?![a-zA-Z0-9])",
            re.IGNORECASE,
        ),
        None,  # formatted as DH-group-<N>
        "kex",
        STATUS_DEPRECATED_BLOCKED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])bn[-_]?254(?![a-zA-Z0-9])", re.IGNORECASE),
        "BN254",
        "pairing",
        STATUS_DEPRECATED_BLOCKED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])bls12[-_]?381(?![a-zA-Z0-9])", re.IGNORECASE),
        "BLS12-381",
        "pairing",
        STATUS_DEPRECATED_BLOCKED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])ec[-_]pairing(?![a-zA-Z0-9])", re.IGNORECASE),
        "ec_pairing",
        "pairing",
        STATUS_DEPRECATED_BLOCKED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])p[-_]?256(?![a-zA-Z0-9])", re.IGNORECASE),
        "P-256",
        "elliptic_curve",
        STATUS_DEPRECATED_BLOCKED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])secp256r1(?![a-zA-Z0-9])", re.IGNORECASE),
        "SECP256R1",
        "elliptic_curve",
        STATUS_DEPRECATED_BLOCKED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])prime256v1(?![a-zA-Z0-9])", re.IGNORECASE),
        "prime256v1",
        "elliptic_curve",
        STATUS_DEPRECATED_BLOCKED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])sha[-_]?1(?![a-zA-Z0-9])", re.IGNORECASE),
        "SHA-1",
        "hash",
        STATUS_DEPRECATED_BLOCKED,
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9])md[-_]?5(?![a-zA-Z0-9])", re.IGNORECASE),
        "MD5",
        "hash",
        STATUS_DEPRECATED_BLOCKED,
    ),
)

_ED25519_RE = re.compile(
    r"(?<![a-zA-Z0-9])ed25519(?:privatekey|publickey)?(?![a-zA-Z0-9])",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Finding:
    """Single classified cryptographic primitive occurrence."""

    file: str
    line: int
    language: str
    primitive: str
    category: str
    status: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize finding with the canonical CBOM field set."""
        return {
            "file": self.file,
            "line": self.line,
            "language": self.language,
            "primitive": self.primitive,
            "category": self.category,
            "status": self.status,
        }


def _relative_posix_path(path: Path, repo_root: Path | None) -> str:
    if repo_root is not None:
        try:
            return path.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            pass
    return path.resolve().as_posix()


def _classify_text(
    text: str,
    rel_file: str,
    line: int,
    language: str,
    context_text: str | None = None,
) -> list[Finding]:
    """Classify all cryptographic primitives appearing in ``text``."""
    results: list[Finding] = []
    if not text:
        return results

    hybrid_context = context_text if context_text is not None else text

    for pattern, fixed_primitive, category, status in _CLASSIFICATION_RULES:
        for match in pattern.finditer(text):
            primitive = (
                fixed_primitive
                if fixed_primitive is not None
                else f"DH-group-{match.group(1)}"
            )
            results.append(
                Finding(
                    file=rel_file,
                    line=line,
                    language=language,
                    primitive=primitive,
                    category=category,
                    status=status,
                )
            )

    if _ED25519_RE.search(text):
        if _HYBRID_PQC_RE.search(hybrid_context):
            results.append(
                Finding(
                    file=rel_file,
                    line=line,
                    language=language,
                    primitive="Ed25519-hybrid",
                    category="signature",
                    status=STATUS_TRANSITIONAL,
                )
            )
        else:
            results.append(
                Finding(
                    file=rel_file,
                    line=line,
                    language=language,
                    primitive="Ed25519",
                    category="signature",
                    status=STATUS_DEPRECATED_BLOCKED,
                )
            )

    return results


def _collect_docstring_node_ids(tree: ast.AST) -> set[int]:
    """Return object ids of all module, class, and function docstring constants."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            if not node.body:
                continue
            first_stmt = node.body[0]
            if (
                isinstance(first_stmt, ast.Expr)
                and isinstance(first_stmt.value, ast.Constant)
                and isinstance(first_stmt.value.value, str)
            ):
                ids.add(id(first_stmt.value))
    return ids


def _strip_python_inline_comment(line: str) -> str:
    """Strip a trailing ``#`` comment from a Python source line, respecting quotes."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote is not None:
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "#":
            return line[:idx]
    return line


def _scan_python(source: str, rel_file: str) -> list[Finding]:
    """Scan Python source using ``ast`` while skipping docstrings and comments."""
    try:
        tree = ast.parse(source, filename=rel_file)
    except SyntaxError:
        return []

    source_lines = source.splitlines()
    docstring_ids = _collect_docstring_node_ids(tree)
    findings: list[Finding] = []

    def _line_context(lineno: int) -> str:
        if 1 <= lineno <= len(source_lines):
            return _strip_python_inline_comment(source_lines[lineno - 1])
        return ""

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            ctx = _line_context(node.lineno)
            for alias in node.names:
                findings.extend(
                    _classify_text(alias.name, rel_file, node.lineno, "python", ctx)
                )
        elif isinstance(node, ast.ImportFrom):
            ctx = _line_context(node.lineno)
            if node.module:
                findings.extend(
                    _classify_text(node.module, rel_file, node.lineno, "python", ctx)
                )
            for alias in node.names:
                findings.extend(
                    _classify_text(alias.name, rel_file, node.lineno, "python", ctx)
                )
        elif isinstance(node, ast.Call):
            ctx = _line_context(node.lineno)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "new"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "hashlib"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                findings.extend(
                    _classify_text(
                        node.args[0].value, rel_file, node.args[0].lineno, "python", ctx
                    )
                )
        elif isinstance(node, ast.Attribute):
            ctx = _line_context(node.lineno)
            findings.extend(
                _classify_text(node.attr, rel_file, node.lineno, "python", ctx)
            )
        elif isinstance(node, ast.Name):
            ctx = _line_context(node.lineno)
            findings.extend(
                _classify_text(node.id, rel_file, node.lineno, "python", ctx)
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstring_ids:
                continue
            ctx = _line_context(node.lineno)
            if _HYBRID_PQC_RE.search(node.value):
                ctx = f"{ctx} {node.value}"
            findings.extend(
                _classify_text(node.value, rel_file, node.lineno, "python", ctx)
            )

    return findings


def _strip_slash_comment(line: str) -> str:
    """Strip ``//`` comments outside quoted strings."""
    in_quote: str | None = None
    escaped = False
    i = 0
    length = len(line)
    while i < length:
        ch = line[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\" and in_quote is not None:
            escaped = True
            i += 1
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "/" and i + 1 < length and line[i + 1] == "/":
            return line[:i]
        i += 1
    return line


def _strip_yaml_comment(line: str) -> str:
    """Strip trailing ``#`` comments preceded by whitespace outside quotes."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote is not None:
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "#" and idx > 0 and line[idx - 1].isspace():
            return line[:idx]
    return line


def _scan_lines(source: str, rel_file: str, language: str) -> list[Finding]:
    """Scan non-Python source files line by line, skipping pure/trailing comments."""
    findings: list[Finding] = []
    in_block_comment = False

    for lineno, raw_line in enumerate(source.splitlines(), start=1):
        line = raw_line
        if language in ("blood", "rust"):
            if in_block_comment:
                end_idx = line.find("*/")
                if end_idx == -1:
                    continue
                line = line[end_idx + 2 :]
                in_block_comment = False

            while "/*" in line:
                start_idx = line.find("/*")
                end_idx = line.find("*/", start_idx + 2)
                if end_idx == -1:
                    line = line[:start_idx]
                    in_block_comment = True
                    break
                line = f"{line[:start_idx]} {line[end_idx + 2 :]}"

            stripped = line.lstrip()
            if stripped.startswith("//"):
                continue
            code_line = _strip_slash_comment(line)
        else:
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            code_line = _strip_yaml_comment(line)

        if not code_line.strip():
            continue
        findings.extend(_classify_text(code_line, rel_file, lineno, language))

    return findings


def _deduplicate_and_sort(findings: Sequence[Finding]) -> list[Finding]:
    """Deduplicate findings and return them in deterministic sorted order."""
    seen: set[tuple[str, int, str, str, str]] = set()
    unique: list[Finding] = []
    for item in findings:
        dedup_key = (item.file, item.line, item.category, item.primitive, item.status)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        unique.append(item)

    unique.sort(key=lambda f: (f.file, f.line, f.status, f.category, f.primitive))
    return unique


def scan_file(path: Path, repo_root: Path | None = None) -> list[Finding]:
    """Scan a single supported file and return sorted, deduplicated findings."""
    file_path = Path(path)
    language = SUPPORTED_EXTENSIONS.get(file_path.suffix.lower())
    if language is None or not file_path.is_file():
        return []

    try:
        source = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []

    rel_file = _relative_posix_path(file_path, repo_root)
    if language == "python":
        raw_findings = _scan_python(source, rel_file)
    else:
        raw_findings = _scan_lines(source, rel_file, language)

    return _deduplicate_and_sort(raw_findings)


def _iter_repo_files(
    repo_root: Path, changed_files: Sequence[str | Path] | None
) -> list[Path]:
    """Collect supported files to scan either from ``changed_files`` or full walk."""
    resolved_root = repo_root.resolve()
    candidates: list[Path] = []
    seen_paths: set[Path] = set()

    if changed_files is not None:
        for entry in changed_files:
            raw_path = Path(entry)
            resolved = (
                raw_path.resolve()
                if raw_path.is_absolute()
                else (resolved_root / raw_path).resolve()
            )
            if not resolved.is_file():
                continue
            if resolved.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            candidates.append(resolved)
    else:
        for dirpath, dirnames, filenames in os.walk(resolved_root):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
            base = Path(dirpath)
            for filename in sorted(filenames):
                file_path = base / filename
                if file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                    continue
                resolved = file_path.resolve()
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                candidates.append(resolved)

    candidates.sort(key=lambda p: _relative_posix_path(p, resolved_root))
    return candidates


def check_cbom_dependency_and_license_gate(
    declared: Sequence[DependencySnapshot],
    installed: Sequence[DependencySnapshot],
    *,
    policy: LicensePolicy | None = None,
) -> DependencyLicenseGateReceipt:
    """Evaluate dependency drift and SPDX license compliance alongside CBOM scans."""
    return evaluate_dependency_and_license_gate(declared, installed, policy=policy)


def check_cbom_cnsa2_compliance(
    report: dict[str, Any],
    *,
    zero_tolerance: bool = True,
) -> dict[str, Any]:
    """Validate a CBOM report against CNSA 2.0 policy and return the attestation dict."""
    from fractalpus.security.cbom_cnsa2_compliance_verifier import (
        verify_cbom_cnsa2_compliance,
    )

    return verify_cbom_cnsa2_compliance(
        report, zero_tolerance=zero_tolerance
    ).to_dict()


def scan_repository(
    repo_root: Path,
    changed_files: Sequence[str | Path] | None = None,
    *,
    declared_dependencies: Sequence[DependencySnapshot] | None = None,
    installed_dependencies: Sequence[DependencySnapshot] | None = None,
    license_policy: LicensePolicy | None = None,
) -> dict[str, Any]:
    """Scan a repository (or a subset of changed files) and build a CBOM report."""
    root = Path(repo_root).resolve()
    files = _iter_repo_files(root, changed_files)

    all_findings: list[Finding] = []
    for file_path in files:
        all_findings.extend(scan_file(file_path, repo_root=root))

    sorted_findings = _deduplicate_and_sort(all_findings)

    status_counts = {
        STATUS_CNSA2_APPROVED: 0,
        STATUS_TRANSITIONAL: 0,
        STATUS_DEPRECATED_BLOCKED: 0,
    }
    by_language: dict[str, int] = {}
    by_category: dict[str, int] = {}

    for finding in sorted_findings:
        if finding.status in status_counts:
            status_counts[finding.status] += 1
        by_language[finding.language] = by_language.get(finding.language, 0) + 1
        by_category[finding.category] = by_category.get(finding.category, 0) + 1

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "tool": TOOL_NAME,
        "findings": [f.to_dict() for f in sorted_findings],
        "summary": {
            "total": len(sorted_findings),
            "cnsa2_approved": status_counts[STATUS_CNSA2_APPROVED],
            "transitional": status_counts[STATUS_TRANSITIONAL],
            "deprecated_blocked": status_counts[STATUS_DEPRECATED_BLOCKED],
            "files_scanned": len(files),
            "by_language": dict(sorted(by_language.items())),
            "by_category": dict(sorted(by_category.items())),
        },
    }

    if declared_dependencies is not None or installed_dependencies is not None:
        receipt = check_cbom_dependency_and_license_gate(
            declared_dependencies or (),
            installed_dependencies or (),
            policy=license_policy,
        )
        report["dependency_license_gate"] = receipt.to_dict()

    return report


def write_cbom_json(report: dict[str, Any], output_path: Path) -> Path:
    """Write a deterministic, sorted JSON CBOM report to ``output_path``."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, indent=2, sort_keys=True) + "\n"
    target.write_text(payload, encoding="utf-8")
    return target


def has_blocked_findings(report: dict[str, Any]) -> bool:
    """Return ``True`` when the CBOM report contains any deprecated/blocked finding."""
    return int(report.get("summary", {}).get("deprecated_blocked", 0)) > 0


def format_blocked_findings(report: dict[str, Any]) -> list[str]:
    """Format deprecated/blocked findings as ``file:line [category] primitive`` lines."""
    lines: list[str] = []
    for entry in report.get("findings", []):
        if entry.get("status") == STATUS_DEPRECATED_BLOCKED:
            lines.append(
                f"{entry['file']}:{entry['line']} [{entry['category']}] {entry['primitive']}"
            )
    return lines


__all__ = [
    "EXCLUDED_DIRS",
    "SCHEMA_VERSION",
    "STATUS_CNSA2_APPROVED",
    "STATUS_DEPRECATED_BLOCKED",
    "STATUS_TRANSITIONAL",
    "SUPPORTED_EXTENSIONS",
    "Finding",
    "check_cbom_cnsa2_compliance",
    "check_cbom_dependency_and_license_gate",
    "format_blocked_findings",
    "has_blocked_findings",
    "scan_file",
    "scan_repository",
    "write_cbom_json",
]
