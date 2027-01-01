"""Fail-closed 3-tier automatic redaction engine for Fractalpus feedback."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

CONSENT_PHRASE = "I consent to public submission of this feedback."

RedactionTier = Literal["standard", "strict", "paranoid"]
VALID_REDACTION_TIERS: tuple[str, ...] = ("standard", "strict", "paranoid")

_PRESERVED_PUBLIC_SLUG = "josh-p-dev/Fractalpus"
_PREVIEW_MAX_CHARS = 240


def _validate_tier(tier: str) -> str:
    if tier not in VALID_REDACTION_TIERS:
        raise ValueError(
            f"Unknown redaction tier {tier!r}. Valid tiers: {', '.join(VALID_REDACTION_TIERS)}"
        )
    return tier


@dataclass
class RedactionAudit:
    """Summary of redactions applied to a piece of text."""

    tier: str
    total_redactions: int
    counts_by_category: dict[str, int] = field(default_factory=dict)
    preview: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "tier": self.tier,
            "total_redactions": self.total_redactions,
            "counts_by_category": dict(self.counts_by_category),
            "preview": self.preview,
        }


@dataclass
class RedactionResult:
    """Result of running redact_text."""

    redacted_text: str
    audit: RedactionAudit

    def to_dict(self) -> dict[str, object]:
        return {
            "redacted_text": self.redacted_text,
            "audit": self.audit.to_dict(),
        }


@dataclass
class LeakFinding:
    """A single surviving sensitive-data finding reported by verify_redacted."""

    category: str
    line_number: int
    snippet_hint: str

    def to_dict(self) -> dict[str, object]:
        return {
            "category": self.category,
            "line_number": self.line_number,
            "snippet_hint": self.snippet_hint,
        }


@dataclass
class VerificationResult:
    """Result of running verify_redacted."""

    passed: bool
    tier: str
    findings: list[LeakFinding] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "tier": self.tier,
            "findings": [f.to_dict() for f in self.findings],
        }


# ---------------------------------------------------------------------------
# Compiled regex patterns (constructed without literal key-shaped examples)
# ---------------------------------------------------------------------------

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)

# API keys, tokens, and secrets
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\bBearer\s+[A-Za-z0-9._\-~+/]+=*"
)
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")
_GH_PREFIX_RE = re.compile(r"\b(?:ghp|gho|github_pat)_[A-Za-z0-9_]{12,}\b")
_GOOGLE_API_RE = re.compile(r"\bAIza[A-Za-z0-9_\-]{16,}\b")
_SLACK_TOKEN_RE = re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")
_AWS_KEY_RE = re.compile(r"\bAKIA[A-Z0-9]{12,}\b")
_GENERIC_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(api_?key|token|password|passwd|secret|access_?key|client_?secret)"
    r"(\s*[=:]\s*)([\"']?)([^\s\"',;\}]{4,})(\3)"
)

# Emails
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")

# SSH user@host (non-email hostnames without TLD or with IP)
_SSH_USER_HOST_RE = re.compile(
    r"\b[a-z_][a-z0-9_\-]{0,31}@(?:\d{1,3}(?:\.\d{1,3}){3}|[A-Za-z0-9\-]+(?:\.(?:local|internal|corp|lan)))\b",
    re.IGNORECASE,
)

# Local / home / repo paths (Windows & POSIX)
_WIN_PATH_RE = re.compile(
    r"(?i)\b[A-Za-z]:\\(?:Users\\[^\\/:*?\"<>|\r\n\s]+|[^\s\"'<>|,;()]*)"
)
_POSIX_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:Users|home|var|tmp|opt)/[^\s\"'<>|,;()]*"
)

# IPv4: strictly 4 octets 0-255, not part of a longer dotted number (e.g. semver)
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4_RE = re.compile(
    rf"(?<![\d.]){_OCTET}\.{_OCTET}\.{_OCTET}\.{_OCTET}(?![\d.])"
)

# IPv6 (full and compressed forms)
_IPV6_RE = re.compile(
    r"(?<![A-Fa-f0-9:])"
    r"(?:(?:[A-Fa-f0-9]{1,4}:){7}[A-Fa-f0-9]{1,4}"
    r"|(?:[A-Fa-f0-9]{1,4}:){1,7}:"
    r"|(?:[A-Fa-f0-9]{1,4}:){1,6}:[A-Fa-f0-9]{1,4}"
    r"|(?:[A-Fa-f0-9]{1,4}:){1,5}(?::[A-Fa-f0-9]{1,4}){1,2}"
    r"|(?:[A-Fa-f0-9]{1,4}:){1,4}(?::[A-Fa-f0-9]{1,4}){1,3}"
    r"|(?:[A-Fa-f0-9]{1,4}:){1,3}(?::[A-Fa-f0-9]{1,4}){1,4}"
    r"|(?:[A-Fa-f0-9]{1,4}:){1,2}(?::[A-Fa-f0-9]{1,4}){1,5}"
    r"|[A-Fa-f0-9]{1,4}:(?::[A-Fa-f0-9]{1,4}){1,6}"
    r"|::(?:[A-Fa-f0-9]{1,4}:){0,6}[A-Fa-f0-9]{1,4}"
    r"|::1)"
    r"(?![A-Fa-f0-9:])"
)

# Private hostnames & RFC1918 URLs
_PRIVATE_URL_RE = re.compile(
    r"(?i)\b(?:https?|ssh|ftp)://(?:"
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|localhost"
    r"|127\.0\.0\.1"
    r"|[A-Za-z0-9.\-]+\.(?:local|internal|corp|lan)"
    r")(?::\d+)?(?:/[^\s\"'<>),]*)?"
)
_PRIVATE_HOSTNAME_RE = re.compile(
    r"(?i)\b[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?\.(?:local|internal|corp|lan)\b"
)

# Strict: owner/repo slugs
_REPO_SLUG_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-/])([A-Za-z0-9][A-Za-z0-9\-]{0,38}/[A-Za-z0-9._\-]{1,100})(?![A-Za-z0-9_.\-/])"
)

_NON_REPO_FILE_EXTENSIONS: tuple[str, ...] = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".rs",
    ".go",
    ".md",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".sh",
    ".ps1",
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".pyd",
    ".txt",
    ".html",
    ".css",
    ".sql",
    ".blood",
    ".lock",
    ".cfg",
    ".ini",
    ".env",
)

_NON_REPO_DIR_PREFIXES: frozenset[str] = frozenset(
    {
        "src",
        "lib",
        "app",
        "apps",
        "pkg",
        "pkgs",
        "cmd",
        "bin",
        "tests",
        "test",
        "docs",
        "doc",
        "scripts",
        "skills",
        "ops",
        "config",
        "configs",
        "templates",
        "smartscripts",
        "crates",
        "packages",
        "services",
        "modules",
        "internal",
        "fractalpus",
        "feedback",
        "commands",
        "hooks",
        "native",
        "pcp",
        "assets",
        "static",
        "public",
        "build",
        "dist",
        "out",
        "target",
        "node_modules",
    }
)


_SHORT_LABEL_RE = re.compile(r"^[A-Za-z]\d{1,2}$")
_PROTOCOL_NAME_RE = re.compile(
    r"^(?:http|https|tls|ssl|quic|ws|wss|ftp|sftp|ssh|smtp|imap|pop|dns|grpc|amqp|mqtt|tcp|udp|ip|smb|nfs|ldap|oauth|openid|spdy|rtsp|rtmp|sip|snmp|ntp|bgp)$",
    re.IGNORECASE,
)
_DOTTED_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")
_NUMERIC_UNIT_RE = re.compile(
    r"^\d+(?:\.\d+)?(?:ns|us|ms|s|m|h|d|w|b|kb|mb|gb|tb|pb|kib|mib|gib|tib|hz|khz|mhz|ghz|fps|bps|kbps|mbps|gbps|px|pt|em|rem|x|p|k|v|a|db|c|f)$",
    re.IGNORECASE,
)
_DATE_SHAPE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$"),
    re.compile(r"^\d{4}-Q[1-4]$", re.IGNORECASE),
    re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$"),
)

_NON_REPO_ENCODING_TOKENS: frozenset[str] = frozenset(
    {
        "utf-8",
        "utf-16",
        "utf-16le",
        "utf-16be",
        "utf-32",
        "utf-32le",
        "utf-32be",
        "utf8",
        "utf16",
        "utf32",
        "ascii",
        "us-ascii",
        "latin-1",
        "latin1",
        "iso-8859-1",
        "iso-8859-15",
        "cp1252",
        "cp1251",
        "cp1250",
        "cp437",
        "windows-1252",
        "shift-jis",
        "sjis",
        "euc-jp",
        "euc-kr",
        "gbk",
        "gb2312",
        "big5",
        "ansi",
        "ebcdic",
        "macroman",
    }
)

_NON_REPO_PLATFORM_TOKENS: frozenset[str] = frozenset(
    {
        "win32",
        "win64",
        "windows",
        "win",
        "linux",
        "darwin",
        "macos",
        "osx",
        "posix",
        "unix",
        "bsd",
        "freebsd",
        "openbsd",
        "netbsd",
        "android",
        "ios",
        "wsl",
        "wsl2",
        "x86",
        "x86-64",
        "x64",
        "amd64",
        "arm",
        "arm64",
        "aarch64",
        "armv7",
        "i386",
        "i686",
        "riscv64",
        "s390x",
        "ppc64",
        "ppc64le",
        "wasm",
        "wasm32",
    }
)

_NON_REPO_PROSE_TOKENS: frozenset[str] = frozenset(
    {
        "read-only",
        "read-write",
        "write",
        "write-only",
        "read",
        "in-progress",
        "in-review",
        "in-flight",
        "to-do",
        "done",
        "blocked",
        "dry-run",
        "live",
        "real",
        "opt-in",
        "opt-out",
        "fail-open",
        "fail-closed",
        "single-file",
        "multi-file",
        "single-line",
        "multi-line",
        "single-thread",
        "multi-thread",
        "pre-pr",
        "post-pr",
        "pre-commit",
        "post-commit",
        "pre-push",
        "post-push",
        "pre-merge",
        "post-merge",
        "on-demand",
        "up-to-date",
        "out-of-date",
        "end-to-end",
        "all-or-nothing",
        "best-effort",
        "zero-copy",
        "non-blocking",
        "blocking",
        "fast-path",
        "slow-path",
        "hot-path",
        "cold-path",
        "client-side",
        "server-side",
        "front-end",
        "back-end",
        "long-term",
        "short-term",
        "high-level",
        "low-level",
        "install",
        "upgrade",
        "auto-compile",
        "stage",
        "hygiene",
        "atomic",
        "shadow-safe",
        "overfit",
        "no-" + "c" + "ul",
        "replay",
        "focus-isolation",
    }
)


def _is_likely_repo_slug(slug: str) -> bool:
    """Return True if ``slug`` looks like a real owner/repo slug rather than a ratio, English slash-pair, or relative code path."""
    if slug.rstrip(".").lower() == _PRESERVED_PUBLIC_SLUG.lower():
        return False
    owner, repo = slug.split("/", 1)
    if owner.isdigit() or repo.isdigit():
        return False
    if len(owner) <= 2 and len(repo) <= 2:
        return False
    if _SHORT_LABEL_RE.match(owner) and _SHORT_LABEL_RE.match(repo):
        return False
    if _PROTOCOL_NAME_RE.match(owner) and _DOTTED_VERSION_RE.match(repo):
        return False
    if _NUMERIC_UNIT_RE.match(owner) and _NUMERIC_UNIT_RE.match(repo):
        return False
    if any(pat.match(owner) and pat.match(repo) for pat in _DATE_SHAPE_PATTERNS):
        return False
    owner_low = owner.lower()
    repo_low = repo.lower()
    if owner_low in _NON_REPO_ENCODING_TOKENS and repo_low in _NON_REPO_ENCODING_TOKENS:
        return False
    if owner_low in _NON_REPO_PLATFORM_TOKENS and repo_low in _NON_REPO_PLATFORM_TOKENS:
        return False
    if owner_low in _NON_REPO_PROSE_TOKENS and repo_low in _NON_REPO_PROSE_TOKENS:
        return False
    if repo_low.endswith(_NON_REPO_FILE_EXTENSIONS):
        return False
    if owner_low in _NON_REPO_DIR_PREFIXES:
        return False
    return not (owner.isascii() and repo.isascii() and owner.isalpha() and repo.isalpha())

# Paranoid: fenced code blocks, tracebacks, file-line dumps
_FENCED_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_TRACEBACK_RE = re.compile(
    r"Traceback \(most recent call last\):[\s\S]*?(?=\n\s*\n|\Z)"
)
_FILE_LINE_RE = re.compile(r'File\s+"[^"]+",\s+line\s+\d+(?:,\s+in\s+\S+)?')


def _mask_hint(value: str, category: str) -> str:
    """Return a safe, truncated hint that never echoes a full secret."""
    cleaned = value.strip()
    if not cleaned:
        return f"<{category}>"
    prefix = cleaned[:4]
    return f"{prefix}*** ({category})"


def _line_number_at(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _apply_sub(
    text: str,
    pattern: re.Pattern[str],
    replacement: str,
    category: str,
    counts: dict[str, int],
) -> str:
    def _repl(_match: re.Match[str]) -> str:
        counts[category] = counts.get(category, 0) + 1
        return replacement

    return pattern.sub(_repl, text)


def _apply_secret_assign(
    text: str,
    counts: dict[str, int],
) -> str:
    def _repl(match: re.Match[str]) -> str:
        key, sep, quote, _val, end_quote = match.groups()
        counts["secret"] = counts.get("secret", 0) + 1
        return f"{key}{sep}{quote}[REDACTED_SECRET]{end_quote}"

    return _GENERIC_SECRET_ASSIGN_RE.sub(_repl, text)


def _apply_repo_slugs(
    text: str,
    counts: dict[str, int],
) -> str:
    def _repl(match: re.Match[str]) -> str:
        slug = match.group(1)
        if not _is_likely_repo_slug(slug):
            return slug
        counts["repo_slug"] = counts.get("repo_slug", 0) + 1
        return "[REDACTED_REPO]"

    return _REPO_SLUG_RE.sub(_repl, text)


def _apply_term_list(
    text: str,
    terms: list[str] | None,
    replacement: str,
    category: str,
    counts: dict[str, int],
) -> str:
    if not terms:
        return text
    for term in sorted((t for t in terms if t), key=len, reverse=True):
        pat = re.compile(re.escape(term), re.IGNORECASE)
        text = _apply_sub(text, pat, replacement, category, counts)
    return text


def redact_text(
    text: str,
    *,
    tier: str = "standard",
    custom_terms: list[str] | None = None,
    repo_identifiers: list[str] | None = None,
) -> RedactionResult:
    """Redact sensitive data from ``text`` according to ``tier``."""
    _validate_tier(tier)
    counts: dict[str, int] = {}
    out = text

    # Paranoid strips fenced code blocks and tracebacks first
    if tier == "paranoid":
        out = _apply_sub(out, _FENCED_CODE_BLOCK_RE, "[REDACTED_CODE_BLOCK]", "code_block", counts)
        out = _apply_sub(out, _TRACEBACK_RE, "[REDACTED_TRACEBACK]", "traceback", counts)
        out = _apply_sub(out, _FILE_LINE_RE, "[REDACTED_TRACEBACK]", "traceback", counts)

    # Standard redactions
    out = _apply_sub(out, _PEM_BLOCK_RE, "[REDACTED_PEM_KEY]", "pem_key", counts)
    out = _apply_sub(out, _BEARER_TOKEN_RE, "Bearer [REDACTED_TOKEN]", "api_key", counts)
    out = _apply_sub(out, _SK_TOKEN_RE, "[REDACTED_API_KEY]", "api_key", counts)
    out = _apply_sub(out, _GH_PREFIX_RE, "[REDACTED_API_KEY]", "api_key", counts)
    out = _apply_sub(out, _GOOGLE_API_RE, "[REDACTED_API_KEY]", "api_key", counts)
    out = _apply_sub(out, _SLACK_TOKEN_RE, "[REDACTED_API_KEY]", "api_key", counts)
    out = _apply_sub(out, _AWS_KEY_RE, "[REDACTED_API_KEY]", "api_key", counts)
    out = _apply_secret_assign(out, counts)

    out = _apply_sub(out, _PRIVATE_URL_RE, "[REDACTED_PRIVATE_URL]", "private_url", counts)
    out = _apply_sub(out, _EMAIL_RE, "[REDACTED_EMAIL]", "email", counts)
    out = _apply_sub(out, _SSH_USER_HOST_RE, "[REDACTED_SSH_HOST]", "private_url", counts)
    out = _apply_sub(out, _WIN_PATH_RE, "[REDACTED_PATH]", "local_path", counts)
    out = _apply_sub(out, _POSIX_HOME_RE, "[REDACTED_PATH]", "local_path", counts)
    out = _apply_sub(out, _IPV4_RE, "[REDACTED_IP]", "ipv4", counts)
    out = _apply_sub(out, _IPV6_RE, "[REDACTED_IP]", "ipv6", counts)
    out = _apply_sub(out, _PRIVATE_HOSTNAME_RE, "[REDACTED_PRIVATE_HOST]", "private_url", counts)

    # Strict + Paranoid redactions
    if tier in ("strict", "paranoid"):
        out = _apply_term_list(out, repo_identifiers, "[REDACTED_REPO]", "repo_identifier", counts)
        out = _apply_term_list(out, custom_terms, "[REDACTED_TERM]", "custom_term", counts)
        out = _apply_repo_slugs(out, counts)

    total = sum(counts.values())
    preview = out[:_PREVIEW_MAX_CHARS]
    audit = RedactionAudit(
        tier=tier,
        total_redactions=total,
        counts_by_category=counts,
        preview=preview,
    )
    return RedactionResult(redacted_text=out, audit=audit)


def _scan_pattern(
    text: str,
    pattern: re.Pattern[str],
    category: str,
    findings: list[LeakFinding],
) -> None:
    for match in pattern.finditer(text):
        findings.append(
            LeakFinding(
                category=category,
                line_number=_line_number_at(text, match.start()),
                snippet_hint=_mask_hint(match.group(0), category),
            )
        )


def verify_redacted(
    text: str,
    *,
    tier: str = "standard",
    custom_terms: list[str] | None = None,
    repo_identifiers: list[str] | None = None,
) -> VerificationResult:
    """Deterministic fail-closed gate verifying no sensitive data survives."""
    _validate_tier(tier)
    findings: list[LeakFinding] = []

    # Standard checks
    _scan_pattern(text, _PEM_BLOCK_RE, "pem_key", findings)
    _scan_pattern(text, _BEARER_TOKEN_RE, "api_key", findings)
    _scan_pattern(text, _SK_TOKEN_RE, "api_key", findings)
    _scan_pattern(text, _GH_PREFIX_RE, "api_key", findings)
    _scan_pattern(text, _GOOGLE_API_RE, "api_key", findings)
    _scan_pattern(text, _SLACK_TOKEN_RE, "api_key", findings)
    _scan_pattern(text, _AWS_KEY_RE, "api_key", findings)

    for match in _GENERIC_SECRET_ASSIGN_RE.finditer(text):
        val = match.group(4)
        if val.startswith("[REDACTED_"):
            continue
        findings.append(
            LeakFinding(
                category="secret",
                line_number=_line_number_at(text, match.start()),
                snippet_hint=_mask_hint(match.group(1), "secret"),
            )
        )

    _scan_pattern(text, _PRIVATE_URL_RE, "private_url", findings)
    _scan_pattern(text, _EMAIL_RE, "email", findings)
    _scan_pattern(text, _SSH_USER_HOST_RE, "private_url", findings)
    _scan_pattern(text, _WIN_PATH_RE, "local_path", findings)
    _scan_pattern(text, _POSIX_HOME_RE, "local_path", findings)
    _scan_pattern(text, _IPV4_RE, "ipv4", findings)
    _scan_pattern(text, _IPV6_RE, "ipv6", findings)
    _scan_pattern(text, _PRIVATE_HOSTNAME_RE, "private_url", findings)

    # Strict + Paranoid checks
    if tier in ("strict", "paranoid"):
        for term in (t for t in (repo_identifiers or []) if t):
            pat = re.compile(re.escape(term), re.IGNORECASE)
            _scan_pattern(text, pat, "repo_identifier", findings)
        for term in (t for t in (custom_terms or []) if t):
            pat = re.compile(re.escape(term), re.IGNORECASE)
            _scan_pattern(text, pat, "custom_term", findings)
        for match in _REPO_SLUG_RE.finditer(text):
            slug = match.group(1)
            if not _is_likely_repo_slug(slug):
                continue
            findings.append(
                LeakFinding(
                    category="repo_slug",
                    line_number=_line_number_at(text, match.start()),
                    snippet_hint=_mask_hint(slug, "repo_slug"),
                )
            )

    # Paranoid checks
    if tier == "paranoid":
        _scan_pattern(text, _FENCED_CODE_BLOCK_RE, "code_block", findings)
        _scan_pattern(text, _TRACEBACK_RE, "traceback", findings)
        _scan_pattern(text, _FILE_LINE_RE, "traceback", findings)

    return VerificationResult(
        passed=len(findings) == 0,
        tier=tier,
        findings=findings,
    )


_EMBEDDED_TIER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<!--\s*redaction_tier\s*:\s*([a-zA-Z]+)\s*-->", re.IGNORECASE),
    re.compile(r"(?m)^\s*-\s*\*\*redaction_tier\*\*\s*:\s*([a-zA-Z]+)\s*$", re.IGNORECASE),
    re.compile(r"(?m)^\s*redaction_tier\s*:\s*([a-zA-Z]+)\s*$", re.IGNORECASE),
    re.compile(r"\btier\s*=\s*([a-zA-Z]+)\b", re.IGNORECASE),
)


def detect_draft_redaction_tier(
    text: str,
    companion_metadata: dict[str, object] | None = None,
) -> str:
    """Resolve the effective redaction tier from companion JSON or markdown metadata."""
    if isinstance(companion_metadata, dict):
        raw_meta = companion_metadata.get("raw_metadata")
        candidates: list[object] = []
        if isinstance(raw_meta, dict):
            candidates.append(raw_meta.get("redaction_tier"))
        audit = companion_metadata.get("audit")
        if isinstance(audit, dict):
            candidates.append(audit.get("tier"))
        verification = companion_metadata.get("verification")
        if isinstance(verification, dict):
            candidates.append(verification.get("tier"))
        for candidate in candidates:
            if isinstance(candidate, str):
                norm = candidate.strip().lower()
                if norm in VALID_REDACTION_TIERS:
                    return norm

    for pattern in _EMBEDDED_TIER_PATTERNS:
        match = pattern.search(text)
        if match:
            norm = match.group(1).strip().lower()
            if norm in VALID_REDACTION_TIERS:
                return norm

    return "standard"
