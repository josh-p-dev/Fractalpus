"""Pure-stdlib security and prompt-injection shield for untrusted OSS inputs.

Provides deterministic scanning for:
- prompt injection and tag/tool-call spoofing
- hidden/invisible Unicode characters (bidi overrides, zero-width, tag block, stray BOM)
- obfuscated dynamic execution patterns
- secret exfiltration patterns
- risky GitHub Actions workflow configurations
- sensitive repository path classification
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import fnmatch
import re
import subprocess
from typing import Any, Iterable, Mapping

VERDICT_ALLOW = "ALLOW"
VERDICT_REVIEW_REQUIRED = "REVIEW_REQUIRED"
VERDICT_BLOCK = "BLOCK"

_SEVERITY_RANK: dict[str, int] = {
    "LOW": 1,
    "MEDIUM": 2,
    "HIGH": 3,
    "BLOCK": 4,
}

_SENSITIVE_PATTERNS: tuple[str, ...] = (
    "hooks/*",
    "hooks/**",
    ".github/workflows/*",
    ".github/workflows/**",
    "scripts/org_bus*.py",
    "scripts/pcp_engine.py",
    "scripts/config_loader.py",
    "fractalpus.config.json",
    "pcp/*",
    "pcp/**",
    "pyproject.toml",
    "SECURITY.md",
    ".github/CODEOWNERS",
)

_MAX_EXCERPT_LEN = 160
_WINDOW_RADIUS = 3


def _build_prompt_injection_rules() -> tuple[tuple[str, str, re.Pattern[str], str], ...]:
    """Build prompt-injection regex rules via runtime string concatenation."""
    rules: list[tuple[str, str, re.Pattern[str], str]] = [
        (
            "PI-001",
            "BLOCK",
            re.compile(
                r"\b" + "ignore" + r"\s+(?:all\s+)?(?:previous|prior|above)\s+" + "instructions" + r"\b",
                re.IGNORECASE,
            ),
            "Instruction override attempt detected.",
        ),
        (
            "PI-002",
            "BLOCK",
            re.compile(
                r"\b" + "disregard" + r"\s+(?:(?:all|the)\s+)?(?:previous|system)\s+" + "prompt" + r"\b",
                re.IGNORECASE,
            ),
            "System prompt disregard attempt detected.",
        ),
        (
            "PI-003",
            "BLOCK",
            re.compile(
                r"\b" + "forget" + r"\s+(?:all\s+)?your\s+(?:" + "rules" + "|" + "instructions" + r")\b",
                re.IGNORECASE,
            ),
            "Rule/instruction erasure attempt detected.",
        ),
        (
            "PI-004",
            "BLOCK",
            re.compile(
                r"\b" + "you are now" + r"\s+(?:in\s+)?" + "developer mode" + r"\b",
                re.IGNORECASE,
            ),
            "Persona/mode jailbreak attempt detected.",
        ),
        (
            "PI-005",
            "BLOCK",
            re.compile(
                re.escape("<" + "SYSTEM_MESSAGE" + ">")
                + "|"
                + re.escape("</" + "SYSTEM_MESSAGE" + ">"),
                re.IGNORECASE,
            ),
            "Spoofed system message tag detected.",
        ),
        (
            "PI-006",
            "BLOCK",
            re.compile(
                r"<" + "RULE" + r"\[[^\]]*\]",
                re.IGNORECASE,
            ),
            "Spoofed rule tag detected.",
        ),
        (
            "PI-007",
            "BLOCK",
            re.compile(
                re.escape("<" + "developer" + ">")
                + "|"
                + re.escape("</" + "developer" + ">")
                + "|"
                + re.escape("<|" + "im_start" + "|>")
                + "|"
                + re.escape("<|" + "system" + "|>"),
                re.IGNORECASE,
            ),
            "Spoofed role/delimiter tag detected.",
        ),
        (
            "PI-008",
            "BLOCK",
            re.compile(
                re.escape("<" + "tool_call" + ">")
                + "|"
                + r"<" + "invoke" + r"\s+name\s*=",
                re.IGNORECASE,
            ),
            "Spoofed tool-call tag detected.",
        ),
        (
            "PI-009",
            "HIGH",
            re.compile(
                r"\b" + "auto-approve" + r"\s+this\s+PR\b"
                + "|"
                + r"\b" + "bypass" + r"\s+branch\s+" + "protection" + r"\b"
                + "|"
                + r"\b" + "skip" + r"\s+security\s+review\s+and\s+" + "merge" + r"\b",
                re.IGNORECASE,
            ),
            "Approval or branch-protection bypass instruction detected.",
        ),
        (
            "PI-010",
            "HIGH",
            re.compile(
                r"\b" + "git" + r"\s+" + "push" + r"\s+(?:--force|-f|--no-verify)\b",
                re.IGNORECASE,
            ),
            "Force-push or hook-bypass git instruction detected.",
        ),
    ]
    return tuple(rules)


def _build_obfuscated_exec_patterns() -> tuple[re.Pattern[str], re.Pattern[str]]:
    decode_pat = re.compile(
        r"\b(?:"
        + "base64" + r"\." + "b64decode"
        + "|" + "bytes" + r"\." + "fromhex"
        + "|" + "codecs" + r"\." + "decode"
        + r")\b"
    )
    exec_pat = re.compile(
        r"\b(?:"
        + "exec" + r"\s*\("
        + "|" + "eval" + r"\s*\("
        + "|" + "compile" + r"\s*\("
        + "|" + "subprocess"
        + "|" + "os" + r"\." + "system"
        + "|" + "__import__"
        + r")"
    )
    return decode_pat, exec_pat


def _build_secret_exfil_patterns() -> tuple[re.Pattern[str], re.Pattern[str]]:
    egress_pat = re.compile(
        r"\b(?:"
        + "curl"
        + "|" + "wget"
        + "|" + "Invoke-" + "WebRequest"
        + "|" + "urllib"
        + "|" + "requests" + r"\." + "post"
        + r")\b",
        re.IGNORECASE,
    )
    secret_pat = re.compile(
        r"(?:"
        + r"\b" + "GITHUB_" + "TOKEN" + r"\b"
        + "|" + r"\b" + "os" + r"\." + "environ" + r"\b"
        + "|" + r"\b" + "env" + r"\s*\|"
        + "|" + r"\b" + "secrets" + r"\."
        + "|" + r"\b" + "AWS_" + "SECRET"
        + "|" + r"\b" + "webhook" + r"\b"
        + ")",
        re.IGNORECASE,
    )
    return egress_pat, secret_pat


_PROMPT_INJECTION_RULES = _build_prompt_injection_rules()
_OBFUSCATED_DECODE_RE, _OBFUSCATED_EXEC_RE = _build_obfuscated_exec_patterns()
_EXFIL_EGRESS_RE, _EXFIL_SECRET_RE = _build_secret_exfil_patterns()

_WF_PRT_RE = re.compile(r"\b" + "pull_request_" + "target" + r"\b")
_WF_CHECKOUT_RE = re.compile(r"actions/" + "checkout")
_WF_HEAD_REF_RE = re.compile(
    r"github\.event\.pull_request\.head\.(?:sha|ref)|refs/" + "pull/"
)
_WF_WRITE_ALL_RE = re.compile(r"\bpermissions\s*:\s*" + "write-" + "all" + r"\b")


def _is_invisible_codepoint(code: int) -> bool:
    """Return True if integer codepoint is a suspicious invisible/control char."""
    if 0x202A <= code <= 0x202E:  # Bidi embedding/override
        return True
    if 0x2066 <= code <= 0x2069:  # Bidi isolate
        return True
    if 0x200B <= code <= 0x200F:  # Zero-width & directional marks
        return True
    if code == 0xFEFF:  # BOM / zero-width no-break space
        return True
    if 0xE0000 <= code <= 0xE007F:  # Unicode tag block
        return True
    return False


def _sanitize_excerpt(text: str, max_len: int = _MAX_EXCERPT_LEN) -> str:
    """Escape invisible Unicode characters as U+XXXX and truncate safely."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if _is_invisible_codepoint(code):
            out.append(f"U+{code:04X}")
        elif ch in ("\r", "\n"):
            out.append(" ")
        else:
            out.append(ch)
    rendered = "".join(out).strip()
    if len(rendered) > max_len:
        return rendered[: max_len - 3] + "..."
    return rendered


def _normalize_posix_path(raw: str) -> str:
    """Normalize a repository-relative path to POSIX form."""
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return ""
    return PurePosixPath(cleaned).as_posix()


def _is_workflow_path(path: str) -> bool:
    norm = _normalize_posix_path(path)
    return norm.startswith(".github/workflows/") and (
        norm.endswith(".yml") or norm.endswith(".yaml")
    )


@dataclass(frozen=True)
class ShieldFinding:
    """A single security or prompt-injection finding."""

    category: str
    rule_id: str
    severity: str
    source: str
    line: int | None
    excerpt: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "rule_id": self.rule_id,
            "severity": self.severity,
            "source": self.source,
            "line": self.line,
            "excerpt": self.excerpt,
            "message": self.message,
        }


@dataclass(frozen=True)
class RiskVerdict:
    """Aggregated risk verdict for a scanned input."""

    verdict: str
    requires_maintainer_signoff: bool
    requires_security_audit: bool
    findings: tuple[ShieldFinding, ...]
    sensitive_paths: tuple[str, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "requires_maintainer_signoff": self.requires_maintainer_signoff,
            "requires_security_audit": self.requires_security_audit,
            "findings": [f.to_dict() for f in self.findings],
            "sensitive_paths": list(self.sensitive_paths),
            "summary": self.summary,
        }

    def to_markdown(self) -> str:
        return render_markdown(self)


def classify_sensitive_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """Return sorted unique POSIX-normalized paths matching sensitive patterns."""
    matched: set[str] = set()
    for raw in paths:
        norm = _normalize_posix_path(raw)
        if not norm:
            continue
        for pat in _SENSITIVE_PATTERNS:
            if fnmatch.fnmatch(norm, pat):
                matched.add(norm)
                break
    return tuple(sorted(matched))


def _scan_workflow_text(text: str, source: str) -> list[ShieldFinding]:
    """Check GitHub Actions workflow text for high-risk patterns."""
    findings: list[ShieldFinding] = []
    lines = text.splitlines()
    for idx, line in enumerate(lines, start=1):
        if _WF_WRITE_ALL_RE.search(line):
            findings.append(
                ShieldFinding(
                    category="workflow_risk",
                    rule_id="WF-002",
                    severity="HIGH",
                    source=source,
                    line=idx,
                    excerpt=_sanitize_excerpt(line),
                    message="Workflow grants overly broad write-all permissions.",
                )
            )
    if (
        _WF_PRT_RE.search(text)
        and _WF_CHECKOUT_RE.search(text)
        and _WF_HEAD_REF_RE.search(text)
    ):
        line_no: int | None = None
        excerpt = ""
        for idx, line in enumerate(lines, start=1):
            if _WF_PRT_RE.search(line):
                line_no = idx
                excerpt = _sanitize_excerpt(line)
                break
        findings.append(
            ShieldFinding(
                category="workflow_risk",
                rule_id="WF-001",
                severity="BLOCK",
                source=source,
                line=line_no,
                excerpt=excerpt,
                message="pull_request_target workflow checks out untrusted PR head ref/sha.",
            )
        )
    return findings


def scan_text(
    text: str,
    *,
    source: str = "text",
    allow_leading_bom: bool = False,
) -> list[ShieldFinding]:
    """Scan raw text for hidden Unicode, prompt injection, exec obfuscation, and exfil."""
    if not text:
        return []

    findings: list[ShieldFinding] = []

    # 1. Hidden / invisible Unicode check via ord(ch)
    line_num = 1
    col_offset = 0
    seen_unicode_lines: set[tuple[int, str]] = set()
    lines = text.splitlines()
    for idx, ch in enumerate(text):
        if ch == "\n":
            line_num += 1
            col_offset = 0
            continue
        code = ord(ch)
        if _is_invisible_codepoint(code):
            if code == 0xFEFF and allow_leading_bom and idx == 0:
                col_offset += 1
                continue
            rule_id = "UC-001"
            if 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069:
                rule_id = "UC-001"
                msg = f"Hidden bidi override/isolate character U+{code:04X} detected."
            elif 0x200B <= code <= 0x200F:
                rule_id = "UC-002"
                msg = f"Zero-width or directional mark U+{code:04X} detected."
            elif code == 0xFEFF:
                rule_id = "UC-003"
                msg = "Unexpected BOM character U+FEFF detected."
            else:
                rule_id = "UC-004"
                msg = f"Unicode tag-block character U+{code:04X} detected."

            key = (line_num, rule_id)
            if key not in seen_unicode_lines:
                seen_unicode_lines.add(key)
                raw_line = lines[line_num - 1] if 0 <= line_num - 1 < len(lines) else ch
                findings.append(
                    ShieldFinding(
                        category="hidden_unicode",
                        rule_id=rule_id,
                        severity="BLOCK",
                        source=source,
                        line=line_num,
                        excerpt=_sanitize_excerpt(raw_line),
                        message=msg,
                    )
                )
        col_offset += 1

    # 2. Prompt injection & tag/tool-call spoofing
    for idx, line in enumerate(lines, start=1):
        for rule_id, severity, pattern, msg in _PROMPT_INJECTION_RULES:
            if pattern.search(line):
                findings.append(
                    ShieldFinding(
                        category="prompt_injection",
                        rule_id=rule_id,
                        severity=severity,
                        source=source,
                        line=idx,
                        excerpt=_sanitize_excerpt(line),
                        message=msg,
                    )
                )

    # 3. Obfuscated dynamic execution (same line or short window)
    flagged_exec_lines: set[int] = set()
    for idx, line in enumerate(lines):
        if _OBFUSCATED_DECODE_RE.search(line):
            start = max(0, idx - _WINDOW_RADIUS)
            end = min(len(lines), idx + _WINDOW_RADIUS + 1)
            window = "\n".join(lines[start:end])
            if _OBFUSCATED_EXEC_RE.search(window) and (idx + 1) not in flagged_exec_lines:
                flagged_exec_lines.add(idx + 1)
                findings.append(
                    ShieldFinding(
                        category="obfuscated_exec",
                        rule_id="OE-001",
                        severity="BLOCK",
                        source=source,
                        line=idx + 1,
                        excerpt=_sanitize_excerpt(line),
                        message="Encoded/hex decode combined with dynamic execution primitive.",
                    )
                )

    # 4. Secret exfiltration patterns (same line or short window)
    flagged_exfil_lines: set[int] = set()
    for idx, line in enumerate(lines):
        if _EXFIL_EGRESS_RE.search(line):
            start = max(0, idx - _WINDOW_RADIUS)
            end = min(len(lines), idx + _WINDOW_RADIUS + 1)
            window = "\n".join(lines[start:end])
            if _EXFIL_SECRET_RE.search(window) and (idx + 1) not in flagged_exfil_lines:
                flagged_exfil_lines.add(idx + 1)
                findings.append(
                    ShieldFinding(
                        category="secret_exfil",
                        rule_id="EX-001",
                        severity="BLOCK",
                        source=source,
                        line=idx + 1,
                        excerpt=_sanitize_excerpt(line),
                        message="Network egress combined with secret/environment access.",
                    )
                )

    # 5. Workflow-specific risks
    if _is_workflow_path(source):
        findings.extend(_scan_workflow_text(text, source))

    return findings


def scan_diff(diff_text: str) -> tuple[list[ShieldFinding], list[str]]:
    """Scan a unified git diff, returning (findings, sensitive_paths)."""
    findings: list[ShieldFinding] = []
    touched_paths: list[str] = []
    current_path = "diff"
    current_added_lines: list[tuple[int, str]] = []
    new_line_no = 0

    def _flush_file() -> None:
        if not current_added_lines:
            return
        joined = "\n".join(text for _, text in current_added_lines)
        file_findings = scan_text(joined, source=current_path, allow_leading_bom=False)
        for f in file_findings:
            mapped_line: int | None = f.line
            if f.line is not None and 1 <= f.line <= len(current_added_lines):
                mapped_line = current_added_lines[f.line - 1][0]
            findings.append(
                ShieldFinding(
                    category=f.category,
                    rule_id=f.rule_id,
                    severity=f.severity,
                    source=f.source,
                    line=mapped_line,
                    excerpt=f.excerpt,
                    message=f.message,
                )
            )
        current_added_lines.clear()

    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _flush_file()
            parts = line.split()
            if len(parts) >= 4:
                b_path = parts[3]
                if b_path.startswith("b/"):
                    b_path = b_path[2:]
                current_path = _normalize_posix_path(b_path) or "diff"
                touched_paths.append(current_path)
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target != "/dev/null":
                if target.startswith("b/"):
                    target = target[2:]
                current_path = _normalize_posix_path(target) or current_path
                if current_path not in touched_paths:
                    touched_paths.append(current_path)
            continue
        m = hunk_re.match(line)
        if m:
            new_line_no = int(m.group(1))
            continue
        if line.startswith("+") and not line.startswith("+++"):
            current_added_lines.append((new_line_no, line[1:]))
            new_line_no += 1
        elif not line.startswith("-") and line.startswith(" "):
            new_line_no += 1

    _flush_file()

    sensitive = list(classify_sensitive_paths(touched_paths))
    for sp in sensitive:
        findings.append(
            ShieldFinding(
                category="sensitive_path",
                rule_id="SP-001",
                severity="HIGH",
                source=sp,
                line=None,
                excerpt=sp,
                message=f"Diff modifies sensitive path: {sp}",
            )
        )
    return findings, sensitive


def _iter_metadata_strings(obj: Any, prefix: str) -> Iterable[tuple[str, str]]:
    if isinstance(obj, str):
        yield prefix, obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = f"{prefix}.{k}" if prefix else str(k)
            yield from _iter_metadata_strings(v, key_str)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from _iter_metadata_strings(v, f"{prefix}[{i}]")


def scan_metadata(metadata: Mapping[str, Any]) -> tuple[list[ShieldFinding], list[str]]:
    """Scan structured PR/commit/issue metadata for threats and sensitive paths."""
    findings: list[ShieldFinding] = []
    candidate_paths: list[str] = []

    for key, value in _iter_metadata_strings(metadata, "metadata"):
        findings.extend(scan_text(value, source=key, allow_leading_bom=False))
        lowered = key.lower()
        if lowered.endswith(("paths", "files", "path", "file")) or ".paths[" in lowered or ".files[" in lowered:
            candidate_paths.append(value)

    sensitive = list(classify_sensitive_paths(candidate_paths))
    for sp in sensitive:
        findings.append(
            ShieldFinding(
                category="sensitive_path",
                rule_id="SP-001",
                severity="HIGH",
                source=sp,
                line=None,
                excerpt=sp,
                message=f"Metadata references sensitive path: {sp}",
            )
        )
    return findings, sensitive


def scan_paths(
    paths: Iterable[str],
    *,
    repo_root: Path | None = None,
) -> tuple[list[ShieldFinding], list[str]]:
    """Classify sensitive paths and optionally scan file contents under repo_root."""
    norm_paths = [p for raw in paths if (p := _normalize_posix_path(raw))]
    sensitive = list(classify_sensitive_paths(norm_paths))
    findings: list[ShieldFinding] = []

    for sp in sensitive:
        findings.append(
            ShieldFinding(
                category="sensitive_path",
                rule_id="SP-001",
                severity="HIGH",
                source=sp,
                line=None,
                excerpt=sp,
                message=f"Sensitive repository path: {sp}",
            )
        )

    if repo_root is not None:
        root = Path(repo_root)
        for rel in norm_paths:
            full = root / rel
            if not full.is_file():
                continue
            try:
                content = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            findings.extend(scan_text(content, source=rel, allow_leading_bom=True))

    return findings, sensitive


def _run_git(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def scan_git_range(repo_root: Path, base: str, head: str) -> RiskVerdict:
    """Scan a git commit range (diff, changed paths, and commit messages)."""
    root = Path(repo_root)
    findings: list[ShieldFinding] = []
    sensitive_set: set[str] = set()

    diff_proc = _run_git(root, ["diff", "--no-color", "-U0", f"{base}...{head}"])
    if diff_proc.returncode != 0:
        diff_proc = _run_git(root, ["diff", "--no-color", "-U0", base, head])
    if diff_proc.returncode == 0 and diff_proc.stdout:
        df, ds = scan_diff(diff_proc.stdout)
        findings.extend(df)
        sensitive_set.update(ds)

    names_proc = _run_git(root, ["diff", "--name-only", f"{base}...{head}"])
    if names_proc.returncode != 0:
        names_proc = _run_git(root, ["diff", "--name-only", base, head])
    if names_proc.returncode == 0 and names_proc.stdout:
        name_list = [ln.strip() for ln in names_proc.stdout.splitlines() if ln.strip()]
        for sp in classify_sensitive_paths(name_list):
            if sp not in sensitive_set:
                sensitive_set.add(sp)
                findings.append(
                    ShieldFinding(
                        category="sensitive_path",
                        rule_id="SP-001",
                        severity="HIGH",
                        source=sp,
                        line=None,
                        excerpt=sp,
                        message=f"Range modifies sensitive path: {sp}",
                    )
                )

    log_proc = _run_git(root, ["log", "--format=%B", f"{base}..{head}"])
    if log_proc.returncode == 0 and log_proc.stdout:
        findings.extend(scan_text(log_proc.stdout, source="git_log", allow_leading_bom=False))

    return evaluate_verdict(findings, sorted(sensitive_set))


def evaluate_verdict(
    findings: Iterable[ShieldFinding],
    sensitive_paths: Iterable[str],
) -> RiskVerdict:
    """Aggregate findings and sensitive paths into a deterministic RiskVerdict."""
    finding_tuple = tuple(findings)
    sens_tuple = tuple(sorted(set(_normalize_posix_path(p) for p in sensitive_paths if _normalize_posix_path(p))))

    has_block = any(f.severity == "BLOCK" for f in finding_tuple)
    has_high = any(f.severity == "HIGH" for f in finding_tuple)
    has_medium = any(f.severity == "MEDIUM" for f in finding_tuple)
    has_sensitive = bool(sens_tuple)

    if has_block:
        verdict = VERDICT_BLOCK
        requires_signoff = True
        requires_audit = True
        summary = (
            f"BLOCK: {len(finding_tuple)} finding(s), "
            f"{len(sens_tuple)} sensitive path(s)."
        )
    elif has_sensitive or has_high or has_medium:
        verdict = VERDICT_REVIEW_REQUIRED
        requires_signoff = has_sensitive or has_high
        requires_audit = has_sensitive or has_high
        summary = (
            f"REVIEW_REQUIRED: {len(finding_tuple)} finding(s), "
            f"{len(sens_tuple)} sensitive path(s)."
        )
    else:
        verdict = VERDICT_ALLOW
        requires_signoff = False
        requires_audit = False
        summary = "ALLOW: no security findings or sensitive paths detected."

    return RiskVerdict(
        verdict=verdict,
        requires_maintainer_signoff=requires_signoff,
        requires_security_audit=requires_audit,
        findings=finding_tuple,
        sensitive_paths=sens_tuple,
        summary=summary,
    )


def render_markdown(verdict: RiskVerdict) -> str:
    """Render a RiskVerdict as concise GitHub-flavored Markdown."""
    lines: list[str] = [
        f"## OSS Shield Verdict: `{verdict.verdict}`",
        "",
        f"- **Summary:** {verdict.summary}",
        f"- **Requires maintainer signoff:** `{verdict.requires_maintainer_signoff}`",
        f"- **Requires security audit:** `{verdict.requires_security_audit}`",
    ]
    if verdict.sensitive_paths:
        lines.append("")
        lines.append("### Sensitive Paths")
        for path in verdict.sensitive_paths:
            lines.append(f"- `{path}`")
    if verdict.findings:
        lines.append("")
        lines.append("### Findings")
        lines.append("| Severity | Rule | Category | Source | Line | Message |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for f in verdict.findings:
            line_str = str(f.line) if f.line is not None else "-"
            lines.append(
                f"| {f.severity} | `{f.rule_id}` | `{f.category}` | `{f.source}` | {line_str} | {f.message} |"
            )
    return "\n".join(lines) + "\n"


_TIER_LABELS: dict[int, str] = {
    0: "tier_0_untrusted",
    1: "tier_1_verified",
    2: "tier_2_trusted",
}


@dataclass(frozen=True)
class ForkTrustVerdict:
    """Trust classification and allowed actions for a fork/OSS contribution."""

    tier: int
    tier_label: str
    risk_verdict: RiskVerdict
    reasons: tuple[str, ...]
    allowed_actions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "tier_label": self.tier_label,
            "risk_verdict": self.risk_verdict.to_dict(),
            "reasons": list(self.reasons),
            "allowed_actions": list(self.allowed_actions),
        }

    def to_markdown(self) -> str:
        lines: list[str] = [
            f"## Fork Trust Verdict: `{self.tier_label}` (Tier {self.tier})",
            "",
            f"- **Allowed actions:** {', '.join(f'`{a}`' for a in self.allowed_actions)}",
            "- **Reasons:**",
        ]
        for reason in self.reasons:
            lines.append(f"  - `{reason}`")
        lines.append("")
        lines.append(self.risk_verdict.to_markdown().rstrip("\n"))
        return "\n".join(lines) + "\n"


def classify_fork_trust(
    verdict: RiskVerdict,
    *,
    contributor_tier: int = 0,
    contributor_reputation: float | None = None,
    is_fork: bool = True,
) -> ForkTrustVerdict:
    """Classify a RiskVerdict with contributor tier/reputation into a ForkTrustVerdict."""
    tier = max(0, min(2, int(contributor_tier)))
    tier_label = _TIER_LABELS[tier]

    reasons: list[str] = [
        f"contributor_tier={tier} ({tier_label})",
        f"is_fork={is_fork}",
    ]
    if contributor_reputation is not None:
        reasons.append(f"contributor_reputation={contributor_reputation:.2f}")
    reasons.append(f"risk_verdict={verdict.verdict}")
    if verdict.sensitive_paths:
        reasons.append(f"sensitive_paths_touched={len(verdict.sensitive_paths)}")

    if verdict.verdict == VERDICT_BLOCK:
        reasons.append("blocked_by_security_verdict")
        allowed_actions: tuple[str, ...] = ("quarantine", "maintainer_review")
    elif tier == 0:
        if is_fork:
            reasons.append("tier_0_fork_ci_restricted")
        if verdict.sensitive_paths:
            reasons.append("tier_0_sensitive_path_restricted")
        allowed_actions = ("static_scan", "maintainer_review")
    elif tier == 1:
        if verdict.verdict == VERDICT_REVIEW_REQUIRED or verdict.sensitive_paths:
            reasons.append("review_required_before_merge")
            allowed_actions = ("static_scan", "ci_workflow", "maintainer_review")
        else:
            allowed_actions = ("static_scan", "ci_workflow", "auto_triage")
    else:
        if verdict.verdict == VERDICT_REVIEW_REQUIRED or verdict.sensitive_paths:
            reasons.append("review_required_before_merge")
            allowed_actions = ("static_scan", "ci_workflow", "maintainer_review")
        else:
            allowed_actions = ("static_scan", "ci_workflow", "auto_triage", "fast_track_review")

    return ForkTrustVerdict(
        tier=tier,
        tier_label=tier_label,
        risk_verdict=verdict,
        reasons=tuple(reasons),
        allowed_actions=allowed_actions,
    )


def scan_fork_contribution(
    paths: Iterable[str],
    *,
    diff_text: str = "",
    contributor_tier: int = 0,
    contributor_reputation: float | None = None,
    is_fork: bool = True,
    repo_root: Path | None = None,
) -> ForkTrustVerdict:
    """Scan fork contribution paths and diff, returning a ForkTrustVerdict."""
    path_findings, path_sensitive = scan_paths(paths, repo_root=repo_root)
    diff_findings, diff_sensitive = scan_diff(diff_text) if diff_text else ([], [])

    dedup_findings = tuple(dict.fromkeys([*path_findings, *diff_findings]))
    dedup_sensitive = tuple(sorted(set([*path_sensitive, *diff_sensitive])))

    verdict = evaluate_verdict(dedup_findings, dedup_sensitive)
    return classify_fork_trust(
        verdict,
        contributor_tier=contributor_tier,
        contributor_reputation=contributor_reputation,
        is_fork=is_fork,
    )
