"""Cross-harness Dual-Surface & ``*maxx`` Handoff Auditor (#5721 / SG-2)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"

_FENCE_RE = re.compile(r"^\s*(?:`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_GITHUB_SLASH_LEAK_RE = re.compile(r"\[[^\]]*\]\(\s*slashCommand;[^)]*\)")
_ANY_SLASH_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*slashCommand[^)]*\)")
_VALID_SLASH_LINK_RE = re.compile(
    r"^\[[a-z0-9][a-z0-9_-]*\]\(slashCommand;[a-z0-9][a-z0-9_-]*\)$"
)
_MAXX_DRIFT_RE = re.compile(
    r"\b(ambition-maxx|ambition-max|ambitionmax|token-maxx|token-max|tokenmax)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HandoffFinding:
    """Single deterministic audit finding with plain-English remediation."""

    file: str
    line: int
    rule: str
    surface: str
    snippet: str
    remediation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "line": self.line,
            "rule": self.rule,
            "surface": self.surface,
            "snippet": self.snippet,
            "remediation": self.remediation,
        }


@dataclass(frozen=True)
class HandoffAuditReport:
    """Structured result of a cross-harness handoff audit."""

    schema_version: str
    repo_root: str
    ok: bool
    files_scanned: int
    findings: list[HandoffFinding]
    dual_surface_leak_count: int
    malformed_slash_command_count: int
    maxx_naming_drift_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "ok": self.ok,
            "files_scanned": self.files_scanned,
            "summary": {
                "total_findings": len(self.findings),
                "dual_surface_leak": self.dual_surface_leak_count,
                "malformed_slash_command": self.malformed_slash_command_count,
                "maxx_naming_drift": self.maxx_naming_drift_count,
            },
            "findings": [finding.to_dict() for finding in self.findings],
        }


def _collect_target_files(repo_root: Path) -> list[tuple[Path, str]]:
    """Collect (path, surface) pairs in deterministic sorted order."""
    targets: list[tuple[Path, str]] = []

    readme = repo_root / "README.md"
    if readme.is_file():
        targets.append((readme, "github_doc"))

    docs_dir = repo_root / "docs"
    if docs_dir.is_dir():
        for doc_path in sorted(docs_dir.glob("*.md")):
            if doc_path.is_file():
                targets.append((doc_path, "github_doc"))

    skills_dir = repo_root / "skills"
    if skills_dir.is_dir():
        for skill_path in sorted(skills_dir.glob("*/SKILL.md")):
            if skill_path.is_file():
                targets.append((skill_path, "antigravity_skill"))

    for vault_rel in (".ops/prompts", "prompts"):
        vault_dir = repo_root / vault_rel
        if vault_dir.is_dir():
            for vault_path in sorted(vault_dir.glob("*.md")):
                if vault_path.is_file():
                    targets.append((vault_path, "prompt_vault"))

    return targets


def _canonical_maxx_name(drift_token: str) -> str:
    lowered = drift_token.lower()
    if lowered.startswith("ambition"):
        return "ambitionmaxx"
    return "tokenmaxx"


def _audit_line(
    *,
    rel_path: str,
    line_num: int,
    raw_line: str,
    surface: str,
    findings: list[HandoffFinding],
) -> None:
    stripped_inline = _INLINE_CODE_RE.sub("", raw_line)

    if surface == "github_doc":
        for match in _GITHUB_SLASH_LEAK_RE.finditer(stripped_inline):
            snippet = match.group(0)
            target = snippet.split("slashCommand;", 1)[1].rstrip(")").strip()
            clean_cmd = f"/{target.lstrip('/')}" if target else "/<cmd>"
            findings.append(
                HandoffFinding(
                    file=rel_path,
                    line=line_num,
                    rule="dual_surface_leak",
                    surface=surface,
                    snippet=snippet,
                    remediation=(
                        f"GitHub-rendered docs must not leak Antigravity-internal "
                        f"slashCommand links; replace '{snippet}' with '{clean_cmd}'."
                    ),
                )
            )
    else:
        for match in _ANY_SLASH_LINK_RE.finditer(stripped_inline):
            snippet = match.group(0)
            if not _VALID_SLASH_LINK_RE.match(snippet):
                findings.append(
                    HandoffFinding(
                        file=rel_path,
                        line=line_num,
                        rule="malformed_slash_command",
                        surface=surface,
                        snippet=snippet,
                        remediation=(
                            f"Malformed Antigravity handoff link '{snippet}'; use "
                            "lowercase '[cmd](slashCommand;cmd)' with a semicolon, "
                            "no leading '/', and no whitespace."
                        ),
                    )
                )

    for match in _MAXX_DRIFT_RE.finditer(stripped_inline):
        drift_token = match.group(0)
        canonical = _canonical_maxx_name(drift_token)
        findings.append(
            HandoffFinding(
                file=rel_path,
                line=line_num,
                rule="maxx_naming_drift",
                surface=surface,
                snippet=drift_token,
                remediation=(
                    f"Use '{canonical}' (double 'xx', no hyphen) instead of "
                    f"'{drift_token}'."
                ),
            )
        )


def audit_handoffs(repo_root: Path | None = None) -> HandoffAuditReport:
    """Audit Dual-Surface handoff links and ``*maxx`` naming across a repository."""
    root = (repo_root or Path.cwd()).expanduser().resolve()
    targets = _collect_target_files(root)
    findings: list[HandoffFinding] = []

    for file_path, surface in targets:
        rel_path = file_path.relative_to(root).as_posix()
        text = file_path.read_text(encoding="utf-8", errors="replace")
        in_fence = False
        for line_num, raw_line in enumerate(text.splitlines(), start=1):
            if _FENCE_RE.match(raw_line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            _audit_line(
                rel_path=rel_path,
                line_num=line_num,
                raw_line=raw_line,
                surface=surface,
                findings=findings,
            )

    dual_surface_leak_count = sum(
        1 for f in findings if f.rule == "dual_surface_leak"
    )
    malformed_slash_command_count = sum(
        1 for f in findings if f.rule == "malformed_slash_command"
    )
    maxx_naming_drift_count = sum(
        1 for f in findings if f.rule == "maxx_naming_drift"
    )

    return HandoffAuditReport(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        ok=len(findings) == 0,
        files_scanned=len(targets),
        findings=findings,
        dual_surface_leak_count=dual_surface_leak_count,
        malformed_slash_command_count=malformed_slash_command_count,
        maxx_naming_drift_count=maxx_naming_drift_count,
    )


def format_handoff_audit_report(report: HandoffAuditReport) -> str:
    """Format a HandoffAuditReport as a concise plain-English report."""
    status = "PASS" if report.ok else "FAIL"
    lines = [
        (
            f"handoff-audit {status}: files_scanned={report.files_scanned} "
            f"findings={len(report.findings)} "
            f"dual_surface_leak={report.dual_surface_leak_count} "
            f"malformed_slash_command={report.malformed_slash_command_count} "
            f"maxx_naming_drift={report.maxx_naming_drift_count}"
        )
    ]
    for finding in report.findings:
        lines.append(
            f"  - [{finding.rule}] {finding.file}:{finding.line} "
            f"({finding.surface}) snippet={finding.snippet!r} -> {finding.remediation}"
        )
    return "\n".join(lines)
