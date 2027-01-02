"""Cross-harness Dual-Surface & ``*maxx`` Handoff Auditor (#5721 / SG-2)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
MOBILE_FIRST_DESCRIPTION_MAX_CHARS: int = 80
REQUIRED_DESCRIPTION_END_TAG: str = "(Fractalpus)"
CANONICAL_PERSONALITY_VISIBLE_SKILLS: frozenset[str] = frozenset(
    {"megaswarm", "ambitionmaxx", "anti-monkey-paw", "exorcise"}
)

_TRUTHY_YAML_VALUES: frozenset[str] = frozenset({"true", "yes", "on", "1"})
_SKILL_DESCRIPTION_RULES: frozenset[str] = frozenset(
    {
        "skill_description_missing",
        "skill_description_brand_prefix",
        "skill_description_missing_end_tag",
        "skill_description_too_long",
    }
)
_CANONICAL_INVARIANT_RULES: frozenset[str] = frozenset(
    {
        "canonical_skill_missing",
        "canonical_skill_hidden",
        "smartscripts_invariant_violation",
    }
)
_BRAND_PREFIX_RE = re.compile(r"^fractalpus\b", re.IGNORECASE)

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
class _SkillFrontmatter:
    """Parsed subset of YAML frontmatter from a SKILL.md file."""

    present: bool
    name: str | None = None
    name_line: int = 1
    description: str | None = None
    description_line: int = 1
    disable_slash_command: bool = False
    disable_slash_command_line: int = 1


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
    skill_description_violation_count: int = 0
    canonical_invariant_violation_count: int = 0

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
                "skill_description_violation": self.skill_description_violation_count,
                "canonical_invariant_violation": self.canonical_invariant_violation_count,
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


def _unquote_yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        return inner.replace('\\"', '"').replace("\\n", " ").replace("\\\\", "\\").strip()
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'").strip()
    return value


def _parse_skill_frontmatter(text: str) -> _SkillFrontmatter:
    """Parse optional YAML frontmatter (``--- ... ---``) from a SKILL.md string."""
    if not isinstance(text, str):
        raise TypeError(f"text must be a str, got {type(text).__name__}")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if not lines or lines[0].strip() != "---":
        return _SkillFrontmatter(present=False)

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return _SkillFrontmatter(present=False)

    name: str | None = None
    name_line = 1
    description: str | None = None
    description_line = 1
    disable_slash_command = False
    disable_slash_command_line = 1

    idx = 1
    while idx < end_idx:
        raw_line = lines[idx]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        # Only parse top-level keys (not indented continuation lines)
        if raw_line[0].isspace() or ":" not in raw_line:
            idx += 1
            continue

        key, rest = raw_line.split(":", 1)
        key = key.strip()
        value = rest.strip()
        line_num = idx + 1

        if key == "name":
            name = _unquote_yaml_scalar(value)
            name_line = line_num
        elif key == "disable-slash-command":
            disable_slash_command = (
                _unquote_yaml_scalar(value).lower() in _TRUTHY_YAML_VALUES
            )
            disable_slash_command_line = line_num
        elif key == "description":
            description_line = line_num
            if value in {">", ">-", ">+", "|", "|-", "|+"}:
                block_lines: list[str] = []
                idx += 1
                while idx < end_idx:
                    cont = lines[idx]
                    if not cont.strip():
                        block_lines.append("")
                        idx += 1
                        continue
                    if cont[0].isspace():
                        block_lines.append(cont.strip())
                        idx += 1
                        continue
                    break
                if value.startswith(">"):
                    parts = [p for p in block_lines if p]
                    description = " ".join(parts).strip()
                else:
                    description = "\n".join(block_lines).strip()
                continue
            description = _unquote_yaml_scalar(value)

        idx += 1

    return _SkillFrontmatter(
        present=True,
        name=name,
        name_line=name_line,
        description=description,
        description_line=description_line,
        disable_slash_command=disable_slash_command,
        disable_slash_command_line=disable_slash_command_line,
    )


def audit_skill_descriptions(
    repo_root: Path | None = None,
    *,
    max_prefix_chars: int = MOBILE_FIRST_DESCRIPTION_MAX_CHARS,
) -> list[HandoffFinding]:
    """Validate mobile-first YAML ``description`` rules on visible SKILL.md files."""
    if isinstance(max_prefix_chars, bool) or not isinstance(max_prefix_chars, int) or max_prefix_chars <= 0:
        raise ValueError(f"max_prefix_chars must be a positive int, got {max_prefix_chars!r}")
    root = (repo_root or Path.cwd()).expanduser().resolve()
    skills_dir = root / "skills"
    if not skills_dir.is_dir():
        return []

    findings: list[HandoffFinding] = []
    for skill_path in sorted(skills_dir.glob("*/SKILL.md")):
        if not skill_path.is_file():
            continue
        rel_path = skill_path.relative_to(root).as_posix()
        text = skill_path.read_text(encoding="utf-8", errors="replace")
        fm = _parse_skill_frontmatter(text)
        if not fm.present or fm.disable_slash_command:
            continue

        desc = (fm.description or "").strip()
        if not desc:
            findings.append(
                HandoffFinding(
                    file=rel_path,
                    line=fm.description_line,
                    rule="skill_description_missing",
                    surface="antigravity_skill",
                    snippet="",
                    remediation=(
                        "Add a non-empty mobile-first YAML 'description' ending "
                        f"with '{REQUIRED_DESCRIPTION_END_TAG}'."
                    ),
                )
            )
            continue

        if _BRAND_PREFIX_RE.match(desc):
            findings.append(
                HandoffFinding(
                    file=rel_path,
                    line=fm.description_line,
                    rule="skill_description_brand_prefix",
                    surface="antigravity_skill",
                    snippet=desc,
                    remediation=(
                        "Remove the leading 'Fractalpus' prefix from 'description' "
                        "and put the value proposition first."
                    ),
                )
            )

        has_end_tag = desc.endswith(REQUIRED_DESCRIPTION_END_TAG)
        if not has_end_tag:
            findings.append(
                HandoffFinding(
                    file=rel_path,
                    line=fm.description_line,
                    rule="skill_description_missing_end_tag",
                    surface="antigravity_skill",
                    snippet=desc,
                    remediation=(
                        f"End 'description' with '{REQUIRED_DESCRIPTION_END_TAG}'."
                    ),
                )
            )

        prefix = (
            desc[: -len(REQUIRED_DESCRIPTION_END_TAG)].strip()
            if has_end_tag
            else desc
        )
        if len(prefix) > max_prefix_chars:
            findings.append(
                HandoffFinding(
                    file=rel_path,
                    line=fm.description_line,
                    rule="skill_description_too_long",
                    surface="antigravity_skill",
                    snippet=desc,
                    remediation=(
                        f"Shorten description text before '{REQUIRED_DESCRIPTION_END_TAG}' "
                        f"from {len(prefix)} to <= {max_prefix_chars} characters."
                    ),
                )
            )

    return findings


def audit_canonical_skill_invariants(
    repo_root: Path | None = None,
) -> list[HandoffFinding]:
    """Validate canonical personality visible skills and smartscripts invariants."""
    root = (repo_root or Path.cwd()).expanduser().resolve()
    findings: list[HandoffFinding] = []

    for skill_name in sorted(CANONICAL_PERSONALITY_VISIBLE_SKILLS):
        rel_path = f"skills/{skill_name}/SKILL.md"
        skill_path = root / "skills" / skill_name / "SKILL.md"
        if not skill_path.is_file():
            findings.append(
                HandoffFinding(
                    file=rel_path,
                    line=1,
                    rule="canonical_skill_missing",
                    surface="antigravity_skill",
                    snippet=skill_name,
                    remediation=(
                        f"Restore canonical visible skill '{skill_name}' at '{rel_path}'."
                    ),
                )
            )
            continue

        text = skill_path.read_text(encoding="utf-8", errors="replace")
        fm = _parse_skill_frontmatter(text)
        if fm.present and fm.disable_slash_command:
            findings.append(
                HandoffFinding(
                    file=rel_path,
                    line=fm.disable_slash_command_line,
                    rule="canonical_skill_hidden",
                    surface="antigravity_skill",
                    snippet="disable-slash-command: true",
                    remediation=(
                        f"Canonical personality skill '{skill_name}' must stay visible; "
                        "remove or set 'disable-slash-command: false'."
                    ),
                )
            )

    smartscripts_rel = "skills/smartscripts/SKILL.md"
    smartscripts_path = root / "skills" / "smartscripts" / "SKILL.md"
    if not smartscripts_path.is_file():
        findings.append(
            HandoffFinding(
                file=smartscripts_rel,
                line=1,
                rule="smartscripts_invariant_violation",
                surface="antigravity_skill",
                snippet="missing",
                remediation=(
                    "Restore 'skills/smartscripts/SKILL.md' with 'name: smartscripts' "
                    "and 'disable-slash-command: true'."
                ),
            )
        )
    else:
        text = smartscripts_path.read_text(encoding="utf-8", errors="replace")
        fm = _parse_skill_frontmatter(text)
        if not fm.present or fm.name != "smartscripts":
            findings.append(
                HandoffFinding(
                    file=smartscripts_rel,
                    line=fm.name_line,
                    rule="smartscripts_invariant_violation",
                    surface="antigravity_skill",
                    snippet=f"name: {fm.name!r}",
                    remediation=(
                        "'skills/smartscripts/SKILL.md' must keep exact "
                        "'name: smartscripts'."
                    ),
                )
            )
        if not fm.present or not fm.disable_slash_command:
            findings.append(
                HandoffFinding(
                    file=smartscripts_rel,
                    line=fm.disable_slash_command_line,
                    rule="smartscripts_invariant_violation",
                    surface="antigravity_skill",
                    snippet="disable-slash-command",
                    remediation=(
                        "'skills/smartscripts/SKILL.md' must set "
                        "'disable-slash-command: true'."
                    ),
                )
            )

    return findings


def audit_handoffs(
    repo_root: Path | None = None,
    *,
    check_skill_descriptions: bool = False,
    check_canonical_invariants: bool = False,
) -> HandoffAuditReport:
    """Audit Dual-Surface handoff links and ``*maxx`` naming across a repository."""
    root = (repo_root or Path.cwd()).expanduser().resolve()
    if repo_root is not None and not root.is_dir():
        raise ValueError(f"repo_root must be an existing directory: {root}")
    targets = _collect_target_files(root)
    findings: list[HandoffFinding] = []

    for file_path, surface in targets:
        rel_path = file_path.relative_to(root).as_posix()
        text = file_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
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

    if check_skill_descriptions:
        findings.extend(audit_skill_descriptions(root))
    if check_canonical_invariants:
        findings.extend(audit_canonical_skill_invariants(root))

    dual_surface_leak_count = sum(
        1 for f in findings if f.rule == "dual_surface_leak"
    )
    malformed_slash_command_count = sum(
        1 for f in findings if f.rule == "malformed_slash_command"
    )
    maxx_naming_drift_count = sum(
        1 for f in findings if f.rule == "maxx_naming_drift"
    )
    skill_description_violation_count = sum(
        1 for f in findings if f.rule in _SKILL_DESCRIPTION_RULES
    )
    canonical_invariant_violation_count = sum(
        1 for f in findings if f.rule in _CANONICAL_INVARIANT_RULES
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
        skill_description_violation_count=skill_description_violation_count,
        canonical_invariant_violation_count=canonical_invariant_violation_count,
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
