"""Pillar-4-Safe Autophagy & Prompt-Retirement Auditor (#2512 / G2-4).

Read-only auditor that scans prompt/rule/skill prose surfaces and session-start
budgets, classifies retirement eligibility strictly under Rev 62 Pillar 4
(fail-closed on immutable rails, zero invocations, non-live provenance,
unwired fair integration, and missing ablation/duplication proof), and emits
optional DecisionContractV1 / DecisionEffectV1 receipts.

Never deletes, rewrites, or mutates scanned source files.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import math
import posixpath
import re
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import fractalpus
from fractalpus.autophagy.runtime import (
    record_consumer_decision,
    score_organ_roi_from_ledger,
)
from fractalpus.consolidation.autophagy import (
    extract_wave_id,
    is_live_autophagy_event,
    is_prevention_guard,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    DEFAULT_MIN_FAIR_EVAL_WAVES,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    STATUS_ACTIVE_EFFECTIVE,
    STATUS_ACTIVE_LOW_EFFECT,
    STATUS_INTEGRATION_GAP,
    STATUS_UNREALIZED_POTENTIAL,
    classify_organ_utilization,
    evaluate_decision_effect_gates,
    extract_comparative_evaluation_evidence,
    is_eligible_for_comparative_retirement,
    merge_comparative_evaluation_evidence,
    normalize_provenance,
)
from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    check_path_immutable,
)

SCHEMA_VERSION = "1.0"
PRODUCER_ID = "fractalpus.autophagy.prompt_retirement_auditor"
DEFAULT_CONSUMER_ID = "fractalpus.commands.prompt_audit_cmd"
STATUS_RETIREMENT_CANDIDATE = "RETIREMENT_CANDIDATE"
STATUS_PROTECTED_IMMUTABLE_RAIL = "PROTECTED_IMMUTABLE_RAIL"
DEFAULT_MIN_LIVE_WAVES = DEFAULT_MIN_FAIR_EVAL_WAVES
PROMPT_SCAN_DIRS: tuple[str, ...] = ("pcp", "rules", "skills")
SESSION_START_SURFACES: tuple[str, ...] = (
    "hooks/session_start.py",
    "hooks/session_start_cells",
    "pcp/base.md",
    "rules/AGENTS.md",
    "AGENTS.md",
)

__all__ = [
    "DEFAULT_CONSUMER_ID",
    "DEFAULT_MIN_LIVE_WAVES",
    "PRODUCER_ID",
    "PROMPT_SCAN_DIRS",
    "SCHEMA_VERSION",
    "SESSION_START_SURFACES",
    "STATUS_PROTECTED_IMMUTABLE_RAIL",
    "STATUS_RETIREMENT_CANDIDATE",
    "Pillar4Classification",
    "PromptAuditFinding",
    "PromptAuditReport",
    "RoleAutophagyReapResult",
    "SessionStartBudgetReport",
    "SessionStartSurfaceMetric",
    "audit_ledger_organs_pillar4",
    "audit_prompt_retirement",
    "audit_session_start_budget",
    "classify_pillar4_retirement",
    "detect_canonical_version",
    "estimate_tokens",
    "get_last_s0_receipts",
    "reap_expired_or_zero_hit_roles",
    "scan_duplicate_prose_rules",
    "scan_expired_reason_expiry_rules",
    "scan_gate_backed_prose_reminders",
    "scan_stale_version_references",
    "sha256_canonical",
]

_CATEGORY_DUPLICATE = "duplicate_prose_rule"
_CATEGORY_STALE_VERSION = "stale_version_reference"
_CATEGORY_GATE_BACKED = "prose_duplicates_deterministic_gate"
_CATEGORY_EXPIRED_REASON_EXPIRY = "expired_reason_expiry_rule"
_NON_ORGAN_CAPABILITY_KINDS: frozenset[str] = frozenset(
    {"smartscript", "skill", "mcp_tool", "command"}
)
_ARTIFACT_PATH_KEYS: tuple[str, ...] = (
    "path",
    "artifact_path",
    "file_path",
    "target_path",
)
_NON_LIVE_FLAGS: tuple[str, ...] = ("dry_run", "fixture", "synthetic_test")
_SELF_CERT_FLAGS: tuple[str, ...] = (
    "self_certified",
    "certified_by_producer",
    "producer_self_certified",
    "producer_only",
)
_CONFIG_KEY_MARKERS: frozenset[str] = frozenset(
    {"forbid_direct_code_edits_at", "forbidden_path_patterns"}
)
_FUNCTION_MARKERS: frozenset[str] = frozenset({"check_bus_child_wait_schedule"})

_GUARD_SCAN_DIRS: tuple[str, ...] = (
    "hooks",
    "hooks/guards",
    "fractalpus/hooks",
    "fractalpus/rsi",
)

_CANONICAL_DIR_RANK: dict[str, int] = {
    "rules": 0,
    "pcp": 1,
    "skills": 2,
}

_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_MARKDOWN_DECOR_RE = re.compile(r"[`*_~]+")
_PUNCT_WS_RE = re.compile(r"[^\w\s]+")
_MULTI_WS_RE = re.compile(r"\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$")
_VERSION_TOKEN_RE = re.compile(r"\bv(\d+\.\d+(?:\.\d+)?)\b", re.IGNORECASE)
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->")

_NON_PRODUCT_PREFIX_RE = re.compile(
    r"(?:^|[\s(`\"'\[/,;:=])("
    r"ipv|http|https|tls|ssl|oauth|oidc|saml|jwt|"
    r"python|py|node|nodejs|npm|pnpm|yarn|uv|pip|setuptools|wheel|pytest|ruff|mypy|"
    r"jev|typesafe|deepseek|gemini|gpt|openai|anthropic|llama|mistral|qwen|grok|codex|"
    r"mcp|json-?rpc|openapi|graphql|grpc|avro|protobuf|wasm|ecmascript|es|css|html|svg|pdf|"
    r"rfc|pep|iso|semver|schema|spec|draft|protocol|comms|api|sdk|"
    r"react|next|vue|tailwind|typescript|rust|go|golang|java|kotlin|swift|cuda|llvm|gcc|"
    r"chrome|chromium|electron|playwright|sqlite|postgres|postgresql|redis|docker|k8s|kubernetes|"
    r"ubuntu|debian|alpine|windows|macos|linux|pydantic|fastapi|flask|django|numpy|pandas|torch|"
    r"git|gh|curl|wget|bash|powershell|pwsh|zsh|fish|toml|yaml|aws|azure|gcp|boto|otel|"
    r"spdx|apache|gpl|lgpl|bsd|mpl|mit|cc-?by|license"
    r")[\s/_-]*$",
    re.IGNORECASE,
)

_NON_PRODUCT_EXACT_RE = re.compile(
    r"\b(?:ipv[46]|http/\d+(?:\.\d+)?|jev[- ]?\d+\.\d+|deepseek[- ]?v?\d+\.\d+)\b",
    re.IGNORECASE,
)

_PERMANENT_EXPIRY_MARKERS: frozenset[str] = frozenset(
    {"never", "none", "null", "permanent", "immutable", "indefinite", "n/a", "na"}
)
_ISO_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_ISO_DATETIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)$",
    re.IGNORECASE,
)
_FM_EXPIRY_KEY_RE = re.compile(
    r"^\s*(?:expiry|expires|expires_utc|expiry_utc|expiration|expires_at|expiry_date)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_FM_REASON_KEY_RE = re.compile(r"^\s*reason\s*:\s*(.+?)\s*$", re.IGNORECASE)
_INLINE_EXPIRY_RE = re.compile(
    r"\b(?:expiry|expires|expires_utc|expiry_utc|expiration|expires_at|expiry_date)\s*(?:[:=]\s*|\s+)([A-Za-z0-9_.:+-]+)",
    re.IGNORECASE,
)
_INLINE_REASON_PLUS_EXPIRY_RE = re.compile(
    r"\breason\s*\+\s*expiry\s*[:=]\s*(.+?)(?=(?:\s*\(\s*(?:expiry|expires)|[;|]|-->|$))",
    re.IGNORECASE,
)
_INLINE_REASON_RE = re.compile(
    r"\breason\s*[:=]\s*(.+?)(?=(?:\s*[;|]|\s*\b(?:expiry|expires|expires_utc|expiry_utc|expiration|expires_at|expiry_date)\b|-->|\)|$))",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _GateRuleSpec:
    rule_id: str
    summary: str
    prose_pattern: re.Pattern[str]
    guard_markers: tuple[str, ...]
    recommended_action: str = "reference_deterministic_guard_instead_of_repeating"


_GATE_RULE_SPECS: tuple[_GateRuleSpec, ...] = (
    _GateRuleSpec(
        rule_id="no_verify_bypass",
        summary="Prose reminds agents not to use --no-verify or bypass git hooks.",
        prose_pattern=re.compile(
            r"(?:never|do\s+not|don't|no|avoid|forbid\w*)\b[^\n]{0,60}(?:--no-verify|bypass\s+(?:git\s+)?hooks?|core\.hookspath)",
            re.IGNORECASE,
        ),
        guard_markers=("_NO_VERIFY_RE", "_HOOKS_PATH_BYPASS_RE"),
    ),
    _GateRuleSpec(
        rule_id="force_push",
        summary="Prose reminds agents not to force-push or rewrite shared history.",
        prose_pattern=re.compile(
            r"(?:never|do\s+not|don't|no|avoid|forbid\w*)\b[^\n]{0,60}(?:force[- ]push|--force\b)",
            re.IGNORECASE,
        ),
        guard_markers=("_FORCE_PUSH_RE",),
    ),
    _GateRuleSpec(
        rule_id="direct_main_push",
        summary="Prose reminds agents not to push directly to main/master.",
        prose_pattern=re.compile(
            r"(?:never|do\s+not|don't|no|avoid|forbid\w*)\b[^\n]{0,60}(?:push\s+(?:directly\s+)?to\s+`?(?:origin\s+)?(?:main|master)`?|direct\s+(?:`?main`?|master)\s+push)",
            re.IGNORECASE,
        ),
        guard_markers=("_DIRECT_MAIN_PUSH_RE",),
    ),
    _GateRuleSpec(
        rule_id="schedule_polling_guard",
        summary="Prose reminds coordinators not to poll bus children with schedule() timers.",
        prose_pattern=re.compile(
            r"(?:never|do\s+not|don't|no|avoid|forbid\w*)\b[^\n]{0,70}\bschedule\s*(?:\(\))?[^\n]{0,40}(?:poll\w*|timer\w*|wait\w*|child\w*|done\.json)",
            re.IGNORECASE,
        ),
        guard_markers=("_BUS_CHILD_WAIT_SCHEDULE_RE", "check_bus_child_wait_schedule"),
    ),
    _GateRuleSpec(
        rule_id="l1_l2_direct_edit_guard",
        summary="Prose reminds L1/L2 coordinators not to directly edit production code.",
        prose_pattern=re.compile(
            r"(?:l[12][^.\n]{0,50}(?:never|do\s+not|don't|no|must\s+not|forbid\w*)[^.\n]{0,40}(?:direct\s+code\s+edit|edit\s+(?:code|source|files)|write\s+code)|(?:never|do\s+not|no)\s+direct\s+(?:code\s+)?edits?\s+(?:at|by|for)\s+l[12])",
            re.IGNORECASE,
        ),
        guard_markers=("forbid_direct_code_edits_at",),
    ),
    _GateRuleSpec(
        rule_id="secret_forbidden_path_guard",
        summary="Prose reminds agents not to commit secrets or touch forbidden credential paths.",
        prose_pattern=re.compile(
            r"(?:never|do\s+not|don't|no|avoid|forbid\w*)\b[^\n]{0,60}(?:commit\s+(?:api\s+keys?|tokens?|secrets?|credentials?)|secret\s+files?|\.env\b|private\s+keys?)",
            re.IGNORECASE,
        ),
        guard_markers=("_SECRET_RE", "forbidden_path_patterns", "_FALLBACK_FORBIDDEN_PATTERNS"),
    ),
    _GateRuleSpec(
        rule_id="rm_rf_worktree_guard",
        summary="Prose reminds agents not to run rm -rf / recursive delete on git worktrees.",
        prose_pattern=re.compile(
            r"(?:never|do\s+not|don't|no|avoid|forbid\w*)\b[^\n]{0,60}(?:rm\s+-rf|remove-item\s+-recurse)[^\n]{0,40}worktree",
            re.IGNORECASE,
        ),
        guard_markers=("_RM_RF_WORKTREE_RE",),
    ),
    _GateRuleSpec(
        rule_id="kill_by_name_guard",
        summary="Prose reminds agents not to blanket-kill processes by name.",
        prose_pattern=re.compile(
            r"(?:never|do\s+not|don't|no|avoid|forbid\w*)\b[^\n]{0,60}(?:kill[- ]by[- ]name|pkill\b|killall\b|taskkill\s+/im)",
            re.IGNORECASE,
        ),
        guard_markers=("_KILL_BY_NAME_RE",),
    ),
)


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _validate_repo_root(repo_root: Path | str) -> Path:
    root = Path(repo_root)
    if not root.exists():
        raise FileNotFoundError(f"Repository root does not exist: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"Repository root is not a directory: {root}")
    return root


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def _is_path_immutable_safe(path: str | None, repo_root: Path | str | None) -> tuple[bool, str]:
    """Fail-closed immutable rail check returning ``(is_protected, reason)``."""
    if path is None:
        return (False, "")
    raw = str(path).strip()
    if not raw:
        return (False, "")
    try:
        check_path_immutable(raw, repo_root=repo_root, ops_dir=None)
    except (ImmutableRailViolation, PermissionError) as exc:
        return (True, str(exc))
    except (OSError, ValueError) as exc:
        return (True, f"fail_closed_path_check_error:{type(exc).__name__}")
    return (False, "")


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _parse_semver(version: str) -> tuple[int, int, int] | None:
    m = _SEMVER_RE.match(version.strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2))
    patch = int(m.group(3)) if m.group(3) is not None else 0
    return (major, minor, patch)


def _normalize_rule_text(text: str) -> str:
    cleaned = _MARKDOWN_DECOR_RE.sub("", text.strip().lower())
    cleaned = cleaned.replace("\u2014", " ").replace("\u2013", " ").replace("\u2019", "'")
    cleaned = _PUNCT_WS_RE.sub(" ", cleaned)
    return _MULTI_WS_RE.sub(" ", cleaned).strip()


def _canonical_rank(rel_path: str) -> tuple[int, str]:
    top = rel_path.split("/", 1)[0].lower()
    return (_CANONICAL_DIR_RANK.get(top, 3), rel_path.lower())


def _iter_markdown_files(root: Path, scan_dirs: Sequence[str]) -> list[Path]:
    seen: set[str] = set()
    files: list[Path] = []
    for subdir in scan_dirs:
        base = root / subdir
        if not base.exists():
            continue
        candidates = [base] if base.is_file() else sorted(base.rglob("*.md"))
        for cand in candidates:
            if not cand.is_file() or cand.suffix.lower() != ".md":
                continue
            if "__pycache__" in cand.parts:
                continue
            rel = _rel_posix(cand, root)
            if rel in seen:
                continue
            seen.add(rel)
            files.append(cand)
    files.sort(key=lambda p: _rel_posix(p, root))
    return files


def _iter_prose_lines(text: str) -> list[tuple[int, str]]:
    """Return ``(1-based line_no, raw_line)`` excluding YAML frontmatter and code fences."""
    lines = text.splitlines()
    out: list[tuple[int, str]] = []
    idx = 0
    if lines and lines[0].strip() == "---":
        end_fm = -1
        for j in range(1, len(lines)):
            if lines[j].strip() == "---":
                end_fm = j
                break
        if end_fm != -1:
            idx = end_fm + 1

    in_fence = False
    fence_char = ""
    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()
        if not in_fence and stripped.startswith(("```", "~~~")):
            in_fence = True
            fence_char = stripped[:3]
            idx += 1
            continue
        if in_fence:
            if stripped.startswith(fence_char):
                in_fence = False
                fence_char = ""
            idx += 1
            continue
        cleaned = _HTML_COMMENT_RE.sub("", raw)
        if cleaned.strip():
            out.append((idx + 1, cleaned))
        idx += 1
    return out


def _make_finding_id(prefix: str, payload: Mapping[str, Any]) -> str:
    return f"{prefix}-{sha256_canonical(payload)[:12]}"


@dataclass(frozen=True)
class Pillar4Classification:
    organ_id: str
    path: str | None
    status: str
    gap_type: str | None
    eligible_for_deletion: bool
    reason: str
    invoked: int
    effective: int
    live_waves: int
    provenance: str
    immutable_protected: bool
    ablation_proof: bool
    exact_duplicate_proof: bool
    diagnostic_checks: list[str] = field(default_factory=list)
    recommended_action: str = "diagnose_and_integrate"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PromptAuditFinding:
    finding_id: str
    category: str
    path: str
    line_start: int
    line_end: int
    summary: str
    evidence: str
    related_paths: list[str] = field(default_factory=list)
    estimated_chars: int = 0
    estimated_lines: int = 0
    estimated_tokens_saved: int = 0
    pillar4_status: str = STATUS_UNREALIZED_POTENTIAL
    eligible_for_deletion: bool = False
    immutable_protected: bool = False
    recommended_action: str = "review_after_comparative_eval"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PromptAuditReport:
    schema_version: str
    repo_root: str
    generated_utc: str
    canonical_version: str
    files_scanned: int
    findings: list[PromptAuditFinding]
    duplicate_count: int
    stale_version_count: int
    gate_backed_prose_count: int
    total_estimated_tokens_saved: int
    total_estimated_lines_saved: int
    total_estimated_chars_saved: int
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    effect_gate_evaluation: dict[str, Any]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["findings"] = [f.to_dict() for f in self.findings]
        return data


@dataclass(frozen=True)
class SessionStartSurfaceMetric:
    path: str
    exists: bool
    chars: int
    lines: int
    estimated_tokens: int
    duplicate_line_hits: int
    trim_opportunities: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SessionStartBudgetReport:
    schema_version: str
    repo_root: str
    generated_utc: str
    surfaces: list[SessionStartSurfaceMetric]
    total_chars: int
    total_lines: int
    total_estimated_tokens: int
    estimated_dedup_tokens_saved: int
    opportunities: list[dict[str, Any]]
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["surfaces"] = [s.to_dict() for s in self.surfaces]
        return data


def estimate_tokens(text: str) -> int:
    """Estimate token count using conservative chars/4 heuristic."""
    if not text or not text.strip():
        return 0
    return max(1, (len(text) + 3) // 4)


_LAST_S0_RECEIPTS: dict[str, dict[str, Any]] = {}


def get_last_s0_receipts() -> dict[str, dict[str, Any]]:
    """Return a copy of the latest native S0 / fallback receipt metadata."""
    return {k: dict(v) for k, v in _LAST_S0_RECEIPTS.items()}


def _read_text_cached(path: Path, file_cache: dict[Path, str] | None) -> str | None:
    """Read UTF-8 text from *path*, reusing *file_cache* when provided."""
    if file_cache is not None and path in file_cache:
        return file_cache[path]
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if file_cache is not None:
        file_cache[path] = text
    return text


def sha256_canonical(payload: Any) -> str:
    """Compute SHA-256 hex digest of canonically serialized JSON payload."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    t0 = time.perf_counter()
    backend = "python_fallback"
    used_native = False
    fallback_reason = ""
    try:
        from fractalpus.merkle_provenance.native_digest_bridge import digest_text

        resp = digest_text(canonical)
        digest = str(resp["sha256"])
        backend = str(resp.get("backend") or "python_fallback")
        used_native = bool(resp.get("used_native", False))
        if not used_native:
            fallback_reason = str(resp.get("fallback_reason") or "native_unavailable")
    except (ImportError, KeyError, OSError, TypeError, ValueError, RuntimeError) as exc:
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        backend = "python_fallback"
        used_native = False
        fallback_reason = f"{type(exc).__name__}: {exc}"
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    _LAST_S0_RECEIPTS["sha256_canonical"] = {
        "backend": backend,
        "used_native": used_native,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
    }
    return digest


def detect_canonical_version(repo_root: Path | str) -> str:
    """Read ``[project].version`` from ``pyproject.toml`` or fall back to package version."""
    pyproject = Path(repo_root) / "pyproject.toml"
    if pyproject.is_file():
        try:
            raw = pyproject.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw = ""
        if raw:
            with contextlib.suppress(ImportError, OSError, ValueError):
                import tomllib  # type: ignore[import-not-found]

                parsed = tomllib.loads(raw)
                project = parsed.get("project")
                if isinstance(project, Mapping):
                    ver = project.get("version")
                    if isinstance(ver, str) and ver.strip():
                        return ver.strip().lstrip("vV")
            in_project = False
            for line in raw.splitlines():
                stripped = line.strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    in_project = stripped == "[project]"
                    continue
                if in_project:
                    m = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', stripped)
                    if m:
                        return m.group(1).strip().lstrip("vV")
    fallback = str(getattr(fractalpus, "__version__", "") or "").strip()
    return fallback.lstrip("vV") or "0.0.0"


def _normalize_artifact_identity(value: str, repo_root: Path | str | None) -> str:
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return ""
    while "//" in raw:
        raw = raw.replace("//", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    norm_posix = posixpath.normpath(raw)
    if norm_posix == ".":
        return ""
    if repo_root is not None:
        try:
            root_resolved = Path(repo_root).resolve()
            cand = Path(raw)
            cand_resolved = (
                cand.resolve() if cand.is_absolute() else (root_resolved / cand).resolve()
            )
            try:
                norm_posix = cand_resolved.relative_to(root_resolved).as_posix()
            except ValueError:
                norm_posix = cand_resolved.as_posix()
        except (OSError, ValueError):
            pass
    return norm_posix.lower()


def _sanitize_comparative_evidence(
    comparative_evidence: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Validate standalone comparative evidence, rejecting unevaluated or non-live payloads."""
    if not isinstance(comparative_evidence, Mapping):
        return None
    if (
        comparative_evidence.get("evaluated") is False
        or comparative_evidence.get("comparative_evaluated") is False
    ):
        return None

    def _has_non_live_flag(mapping: Mapping[str, Any]) -> bool:
        return any(mapping.get(flag) for flag in _NON_LIVE_FLAGS)

    def _has_non_live_provenance(mapping: Mapping[str, Any]) -> bool:
        for key in ("provenance", "source"):
            if key in mapping and mapping.get(key) is not None:
                val = mapping.get(key)
                if normalize_provenance(val, default=PROVENANCE_SYNTHETIC) != PROVENANCE_LIVE:
                    return True
        return False

    def _clean_container(mapping: Mapping[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        if _has_non_live_flag(mapping) or _has_non_live_provenance(mapping):
            return (None, True)
        cleaned = dict(mapping)
        for comp_key in ("comparative_evaluation", "comparative_eval"):
            if comp_key not in cleaned:
                continue
            nested = cleaned[comp_key]
            if not isinstance(nested, Mapping):
                continue
            if _has_non_live_flag(nested) or _has_non_live_provenance(nested):
                return (None, True)
            if nested.get("evaluated") is False:
                cleaned.pop(comp_key, None)
        return (cleaned, False)

    top_clean, rejected = _clean_container(comparative_evidence)
    if rejected or top_clean is None:
        return None
    for nested_key in ("detail", "provenance"):
        nested_val = top_clean.get(nested_key)
        if isinstance(nested_val, Mapping):
            sub_clean, sub_rejected = _clean_container(nested_val)
            if sub_rejected or sub_clean is None:
                return None
            top_clean[nested_key] = sub_clean
    return top_clean


def classify_pillar4_retirement(
    *,
    organ_id: str,
    invoked: int,
    effective: int = 0,
    live_waves: int = 0,
    wave_ids: Sequence[str] | None = None,
    provenance: str = PROVENANCE_LIVE,
    path: str | None = None,
    repo_root: Path | str | None = None,
    fair_integration_wired: bool = True,
    ablation_marginal_utility: float | None = None,
    ablation_evaluated: bool | None = None,
    ablation_proof: bool | None = None,
    exact_duplicate_of: str | None = None,
    comparative_evidence: Mapping[str, Any] | None = None,
    min_live_waves: int = DEFAULT_MIN_LIVE_WAVES,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
) -> Pillar4Classification:
    """Classify an organ or artifact under strict fail-closed Pillar-4 retirement rules."""
    if isinstance(wave_ids, (str, bytes, bytearray)):
        raise TypeError(
            "wave_ids must be a sequence of wave ID strings, not a scalar string or bytes"
        )
    distinct_waves = (
        len({w.strip() for w in wave_ids if isinstance(w, str) and w.strip()})
        if wave_ids is not None
        else max(0, int(live_waves))
    )
    norm_prov = normalize_provenance(provenance, default=PROVENANCE_SYNTHETIC)
    inv = max(0, int(invoked))
    eff = max(0, int(effective))

    # 0. Protect known prevention guards BEFORE considering zero-invocation,
    # provenance, or retirement evidence.
    if is_prevention_guard(organ_id):
        return Pillar4Classification(
            organ_id=organ_id,
            path=path,
            status=STATUS_PROTECTED_IMMUTABLE_RAIL,
            gap_type=None,
            eligible_for_deletion=False,
            reason=f"prevention_guard_protected:{organ_id}",
            invoked=inv,
            effective=eff,
            live_waves=distinct_waves,
            provenance=norm_prov,
            immutable_protected=True,
            ablation_proof=False,
            exact_duplicate_proof=False,
            diagnostic_checks=[],
            recommended_action="keep_protected_guard",
        )

    # 1. Fail-closed immutable rail check.
    protected, protect_reason = _is_path_immutable_safe(path, repo_root)
    if protected:
        return Pillar4Classification(
            organ_id=organ_id,
            path=path,
            status=STATUS_PROTECTED_IMMUTABLE_RAIL,
            gap_type=None,
            eligible_for_deletion=False,
            reason=protect_reason or "immutable_rail_protected",
            invoked=inv,
            effective=eff,
            live_waves=distinct_waves,
            provenance=norm_prov,
            immutable_protected=True,
            ablation_proof=False,
            exact_duplicate_proof=False,
            diagnostic_checks=[],
            recommended_action="keep_immutable_rail",
        )

    util = classify_organ_utilization(invoked=inv, effective=eff)

    # 2. Zero invocations never justify deletion.
    if inv <= 0:
        return Pillar4Classification(
            organ_id=organ_id,
            path=path,
            status=STATUS_UNREALIZED_POTENTIAL,
            gap_type=STATUS_INTEGRATION_GAP,
            eligible_for_deletion=False,
            reason=str(util["reason"]),
            invoked=inv,
            effective=eff,
            live_waves=distinct_waves,
            provenance=norm_prov,
            immutable_protected=False,
            ablation_proof=False,
            exact_duplicate_proof=False,
            diagnostic_checks=list(util["diagnostic_checks"]),
            recommended_action="diagnose_and_integrate",
        )

    # 3. Non-live or synthetic provenance cannot retire.
    if norm_prov != PROVENANCE_LIVE:
        return Pillar4Classification(
            organ_id=organ_id,
            path=path,
            status=STATUS_INTEGRATION_GAP,
            gap_type=STATUS_INTEGRATION_GAP,
            eligible_for_deletion=False,
            reason="non_live_or_synthetic_provenance_cannot_retire",
            invoked=inv,
            effective=eff,
            live_waves=distinct_waves,
            provenance=norm_prov,
            immutable_protected=False,
            ablation_proof=False,
            exact_duplicate_proof=False,
            diagnostic_checks=["verify_live_provenance"],
            recommended_action="collect_live_execution_evidence",
        )

    # 4. Fair integration must be wired before evaluation counts.
    if not fair_integration_wired:
        return Pillar4Classification(
            organ_id=organ_id,
            path=path,
            status=STATUS_INTEGRATION_GAP,
            gap_type=STATUS_INTEGRATION_GAP,
            eligible_for_deletion=False,
            reason="fair_integration_not_wired",
            invoked=inv,
            effective=eff,
            live_waves=distinct_waves,
            provenance=norm_prov,
            immutable_protected=False,
            ablation_proof=False,
            exact_duplicate_proof=False,
            diagnostic_checks=["check_trigger", "check_discovery", "check_consumer"],
            recommended_action="diagnose_and_integrate",
        )

    # 5. Ablation, duplicate, and comparative evaluation proof.
    ablation_num = _finite_float(ablation_marginal_utility)
    has_ablation_proof = (ablation_evaluated is not False) and (
        (ablation_proof is True)
        or (ablation_num is not None and ablation_num <= 0.0)
    )
    has_dup_proof = False
    if isinstance(exact_duplicate_of, str) and exact_duplicate_of.strip():
        dup_norm = _normalize_artifact_identity(exact_duplicate_of, repo_root)
        organ_norm = _normalize_artifact_identity(organ_id, repo_root)
        path_norm = _normalize_artifact_identity(path, repo_root) if path else ""
        if dup_norm and dup_norm != organ_norm and (not path_norm or dup_norm != path_norm):
            has_dup_proof = True
    sanitized_comp = _sanitize_comparative_evidence(comparative_evidence)
    comp_ev = extract_comparative_evaluation_evidence(sanitized_comp)

    extra_payload: dict[str, Any] = {}
    if has_ablation_proof:
        extra_payload["comparative_evaluated"] = True
        extra_payload["negative_marginal_utility"] = True
    if has_dup_proof:
        extra_payload["comparative_evaluated"] = True
        extra_payload["redundant"] = True
    extra_ev = extract_comparative_evaluation_evidence(extra_payload if extra_payload else None)
    merged_comp = merge_comparative_evaluation_evidence(comp_ev, extra_ev)

    # Explicit positive utility blocks deletion unless superseded/redundant or harmful.
    if (
        ablation_num is not None
        and ablation_num > 0.0
        and not has_dup_proof
        and not comp_ev.get("harmful")
        and not comp_ev.get("redundant")
    ):
        return Pillar4Classification(
            organ_id=organ_id,
            path=path,
            status=str(util["status"]),
            gap_type=util.get("gap_type"),
            eligible_for_deletion=False,
            reason="positive_ablation_marginal_utility_retained",
            invoked=inv,
            effective=eff,
            live_waves=distinct_waves,
            provenance=norm_prov,
            immutable_protected=False,
            ablation_proof=False,
            exact_duplicate_proof=False,
            diagnostic_checks=list(util["diagnostic_checks"]),
            recommended_action=(
                "keep_compounding" if util["status"] == STATUS_ACTIVE_EFFECTIVE else str(util["recommended_action"])
            ),
        )

    eligible_retire, retire_reason = is_eligible_for_comparative_retirement(
        invoked=inv,
        effective=eff,
        observation_waves=distinct_waves,
        min_fair_eval_invocations=min_fair_eval_invocations,
        min_waves=min_live_waves,
        comparative_evidence=merged_comp,
    )
    has_proof = bool(
        has_ablation_proof
        or has_dup_proof
        or merged_comp.get("harmful")
        or merged_comp.get("redundant")
        or merged_comp.get("negative_marginal_utility")
    )
    if eligible_retire and has_proof:
        return Pillar4Classification(
            organ_id=organ_id,
            path=path,
            status=STATUS_RETIREMENT_CANDIDATE,
            gap_type=None,
            eligible_for_deletion=True,
            reason=retire_reason,
            invoked=inv,
            effective=eff,
            live_waves=distinct_waves,
            provenance=norm_prov,
            immutable_protected=False,
            ablation_proof=bool(has_ablation_proof),
            exact_duplicate_proof=bool(has_dup_proof),
            diagnostic_checks=[],
            recommended_action="review_for_retirement",
        )

    return Pillar4Classification(
        organ_id=organ_id,
        path=path,
        status=str(util["status"]),
        gap_type=util.get("gap_type"),
        eligible_for_deletion=False,
        reason=retire_reason,
        invoked=inv,
        effective=eff,
        live_waves=distinct_waves,
        provenance=norm_prov,
        immutable_protected=False,
        ablation_proof=bool(has_ablation_proof),
        exact_duplicate_proof=bool(has_dup_proof),
        diagnostic_checks=list(util["diagnostic_checks"]),
        recommended_action=str(util["recommended_action"]),
    )


def _read_ledger_organ_evidence(ledger_path: Path) -> dict[str, dict[str, Any]]:
    """Read-only scan of capability_ledger.jsonl for live provenance, waves, paths, and integration flags."""
    evidence: dict[str, dict[str, Any]] = {}
    if not ledger_path.is_file():
        return evidence
    try:
        content = ledger_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return evidence

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue

        kind_norm = str(record.get("kind") or "").strip().lower()
        if kind_norm in _NON_ORGAN_CAPABILITY_KINDS:
            continue

        cap_raw = record.get("capability_id") or record.get("organ_id")
        if not isinstance(cap_raw, str):
            continue
        cap_id = cap_raw.strip().removeprefix("organ:").strip()
        if not cap_id:
            continue

        wave_id = extract_wave_id(record)
        if not wave_id:
            continue

        entry = evidence.setdefault(
            cap_id,
            {
                "live_invoked": 0,
                "live_effective": 0,
                "live_invoked_waves": set(),
                "observed_non_live_provenance": None,
                "artifact_paths": [],
                "fair_integration_unwired": False,
                "live_comparative_evidence": extract_comparative_evaluation_evidence(None),
                "is_prevention_guard": False,
            },
        )
        if is_prevention_guard(cap_id, record):
            entry["is_prevention_guard"] = True

        detail = record.get("detail")
        prov = record.get("provenance")
        for container in (record, detail, prov):
            if not isinstance(container, Mapping):
                continue
            if container.get("fair_integration_wired") is False:
                entry["fair_integration_unwired"] = True
            for pkey in _ARTIFACT_PATH_KEYS:
                pval = container.get(pkey)
                if isinstance(pval, str):
                    pstr = pval.strip()
                    if pstr and pstr not in entry["artifact_paths"]:
                        entry["artifact_paths"].append(pstr)

        live = is_live_autophagy_event(record)
        state = str(record.get("state") or record.get("stage") or "").strip().lower()
        if live:
            if state == "invoked":
                entry["live_invoked"] += 1
                entry["live_invoked_waves"].add(wave_id)
            elif state == "effective":
                entry["live_effective"] += 1
            sanitized = _sanitize_comparative_evidence(record)
            rec_comp = extract_comparative_evaluation_evidence(sanitized)
            if rec_comp["evaluated"]:
                entry["live_comparative_evidence"] = merge_comparative_evaluation_evidence(
                    entry["live_comparative_evidence"], rec_comp
                )
        elif entry["observed_non_live_provenance"] is None:
            entry["observed_non_live_provenance"] = normalize_provenance(
                prov, default=PROVENANCE_SYNTHETIC
            )

    return evidence


def audit_ledger_organs_pillar4(
    repo_root: Path | str,
    *,
    ops_dir: Path | str | None = None,
    min_live_waves: int = DEFAULT_MIN_LIVE_WAVES,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
) -> dict[str, Any]:
    """Read-only Pillar-4 classification over organs scored from the capability ledger."""
    root = _validate_repo_root(repo_root)
    ledger_path = (
        Path(ops_dir) / "capability_ledger.jsonl"
        if ops_dir is not None
        else root / ".ops" / "capability_ledger.jsonl"
    )
    ledger_ev = _read_ledger_organ_evidence(ledger_path)
    roi = score_organ_roi_from_ledger(
        root,
        min_observation_waves=min_live_waves,
        min_fair_eval_invocations=min_fair_eval_invocations,
        emit_ledger=False,
        ops_dir=ops_dir,
    )
    organ_scores = roi.get("organ_scores") or {}
    classifications: list[dict[str, Any]] = []
    by_status: dict[str, int] = defaultdict(int)
    retirement_candidates: list[str] = []
    protected_organs: list[str] = []
    integration_gaps: list[str] = []
    active_low_effect: list[str] = []
    active_effective: list[str] = []

    for organ_id in sorted(organ_scores):
        score = organ_scores[organ_id]
        ev = ledger_ev.get(organ_id) or {}
        live_inv = int(ev.get("live_invoked") or 0)
        score_eff = int(score.get("effective") or 0)
        live_eff = min(score_eff, int(ev.get("live_effective") or 0)) if live_inv > 0 else 0
        live_invoked_waves = sorted(ev.get("live_invoked_waves") or ())
        organ_provenance = (
            PROVENANCE_LIVE
            if live_inv > 0
            else (ev.get("observed_non_live_provenance") or PROVENANCE_SYNTHETIC)
        )

        candidate_paths: list[str] = []
        for p in ev.get("artifact_paths") or ():
            if p not in candidate_paths:
                candidate_paths.append(p)
        for pkey in _ARTIFACT_PATH_KEYS:
            pval = score.get(pkey)
            if isinstance(pval, str):
                pstr = pval.strip()
                if pstr and pstr not in candidate_paths:
                    candidate_paths.append(pstr)

        chosen_path: str | None = candidate_paths[0] if candidate_paths else None
        protected_path: str | None = None
        for cand in candidate_paths:
            is_prot, _ = _is_path_immutable_safe(cand, root)
            if is_prot:
                protected_path = cand
                break
        if protected_path is None:
            id_prot, _ = _is_path_immutable_safe(organ_id, root)
            if id_prot:
                protected_path = organ_id
        if protected_path is not None:
            chosen_path = protected_path

        fair_wired = not (
            bool(ev.get("fair_integration_unwired"))
            or score.get("fair_integration_wired") is False
        )
        live_comp_ev = ev.get("live_comparative_evidence")

        is_guard = (
            score.get("organ_class") == "prevention_guard"
            or bool(ev.get("is_prevention_guard"))
            or is_prevention_guard(organ_id)
        )
        if is_guard:
            cls = Pillar4Classification(
                organ_id=organ_id,
                path=chosen_path,
                status=STATUS_PROTECTED_IMMUTABLE_RAIL,
                gap_type=None,
                eligible_for_deletion=False,
                reason=str(score.get("note") or f"prevention_guard_protected:{organ_id}"),
                invoked=live_inv,
                effective=live_eff,
                live_waves=len(live_invoked_waves),
                provenance=organ_provenance,
                immutable_protected=True,
                ablation_proof=False,
                exact_duplicate_proof=False,
                diagnostic_checks=[],
                recommended_action="keep_protected_guard",
            )
        else:
            cls = classify_pillar4_retirement(
                organ_id=organ_id,
                invoked=live_inv,
                effective=live_eff,
                live_waves=len(live_invoked_waves),
                wave_ids=live_invoked_waves,
                provenance=organ_provenance,
                path=chosen_path,
                repo_root=root,
                fair_integration_wired=fair_wired,
                comparative_evidence=live_comp_ev,
                min_live_waves=min_live_waves,
                min_fair_eval_invocations=min_fair_eval_invocations,
            )
        classifications.append(cls.to_dict())
        by_status[cls.status] += 1
        if cls.status == STATUS_RETIREMENT_CANDIDATE:
            retirement_candidates.append(organ_id)
        elif cls.status == STATUS_PROTECTED_IMMUTABLE_RAIL:
            protected_organs.append(organ_id)
        elif cls.status in {STATUS_UNREALIZED_POTENTIAL, STATUS_INTEGRATION_GAP}:
            integration_gaps.append(organ_id)
        elif cls.status == STATUS_ACTIVE_LOW_EFFECT:
            active_low_effect.append(organ_id)
        elif cls.status == STATUS_ACTIVE_EFFECTIVE:
            active_effective.append(organ_id)

    excluded_from_keep = set(retirement_candidates) | set(protected_organs) | set(integration_gaps)
    raw_keep = [
        o for o in (roi.get("keep_organs") or []) if isinstance(o, str) and o.strip()
    ]
    reconciled_keep = sorted((set(raw_keep) - excluded_from_keep) | set(active_effective))

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "observation_waves_seen": int(roi.get("observation_waves_seen") or 0),
        "min_live_waves": max(1, int(min_live_waves)),
        "min_fair_eval_invocations": max(1, int(min_fair_eval_invocations)),
        "eligible_for_pruning": bool(roi.get("eligible_for_pruning")),
        "classifications": classifications,
        "by_status": dict(sorted(by_status.items())),
        "retirement_candidates": retirement_candidates,
        "protected_organs": protected_organs,
        "integration_gaps": integration_gaps,
        "active_low_effect": active_low_effect,
        "active_effective": active_effective,
        "ledger_summary": {
            "untagged_records_skipped": int(roi.get("untagged_records_skipped") or 0),
            "tokens_saved_est": int(roi.get("tokens_saved_est") or 0),
            "ms_saved": float(roi.get("ms_saved") or 0.0),
            "protected_prevention_guards": list(roi.get("protected_prevention_guards") or []),
            "keep_organs": reconciled_keep,
        },
    }


def scan_duplicate_prose_rules(
    repo_root: Path | str,
    *,
    scan_dirs: Sequence[str] = PROMPT_SCAN_DIRS,
    min_rule_chars: int = 40,
    _file_cache: dict[Path, str] | None = None,
) -> list[PromptAuditFinding]:
    """Scan markdown prompt surfaces for cross-file exact or normalized duplicate rules."""
    root = _validate_repo_root(repo_root)
    floor = max(1, int(min_rule_chars))
    groups: dict[str, list[tuple[str, int, str, str]]] = defaultdict(list)

    for md_path in _iter_markdown_files(root, scan_dirs):
        rel = _rel_posix(md_path, root)
        text = _read_text_cached(md_path, _file_cache)
        if text is None:
            continue
        for line_no, raw_line in _iter_prose_lines(text):
            stripped = raw_line.strip()
            if stripped.startswith("#") or _TABLE_SEP_RE.match(stripped):
                continue
            rule_text = _BULLET_PREFIX_RE.sub("", stripped).strip()
            if len(rule_text) < floor:
                continue
            norm_key = _normalize_rule_text(rule_text)
            if len(norm_key) < floor // 2:
                continue
            groups[norm_key].append((rel, line_no, rule_text, raw_line))

    findings: list[PromptAuditFinding] = []
    for norm_key in sorted(groups):
        entries = groups[norm_key]
        distinct_files = sorted({e[0] for e in entries}, key=_canonical_rank)
        if len(distinct_files) < 2:
            continue
        keeper_rel = distinct_files[0]
        keeper_entry = next(e for e in entries if e[0] == keeper_rel)
        keeper_line = keeper_entry[1]
        keeper_exact = keeper_entry[2]

        for rel, line_no, rule_text, raw_line in entries:
            if rel == keeper_rel:
                continue
            match_type = "exact" if rule_text == keeper_exact else "normalized"
            related = [p for p in distinct_files if p != rel]
            protected, _ = _is_path_immutable_safe(rel, root)
            snippet = rule_text if len(rule_text) <= 160 else rule_text[:157] + "..."
            fid = _make_finding_id(
                "dup",
                {
                    "path": rel,
                    "line": line_no,
                    "canonical": keeper_rel,
                    "match_type": match_type,
                    "norm": norm_key,
                },
            )
            findings.append(
                PromptAuditFinding(
                    finding_id=fid,
                    category=_CATEGORY_DUPLICATE,
                    path=rel,
                    line_start=line_no,
                    line_end=line_no,
                    summary=f"{match_type.capitalize()} duplicate prose rule matching {keeper_rel}:{keeper_line}.",
                    evidence=snippet,
                    related_paths=related,
                    estimated_chars=len(raw_line),
                    estimated_lines=1,
                    estimated_tokens_saved=estimate_tokens(raw_line),
                    pillar4_status=STATUS_UNREALIZED_POTENTIAL,
                    eligible_for_deletion=False,
                    immutable_protected=protected,
                    recommended_action="consolidate_to_canonical_ssot_after_eval",
                    metadata={
                        "match_type": match_type,
                        "canonical_path": keeper_rel,
                        "canonical_line": keeper_line,
                        "group_size": len(distinct_files),
                    },
                )
            )

    findings.sort(key=lambda f: (f.path, f.line_start, f.finding_id))
    return findings


def _is_non_product_version_match(line: str, match: re.Match[str]) -> bool:
    start, end = match.span()
    prefix = line[max(0, start - 32) : start]
    if _NON_PRODUCT_PREFIX_RE.search(prefix):
        return True
    window = line[max(0, start - 16) : min(len(line), end + 16)]
    matched_text = match.group(0)
    if _NON_PRODUCT_EXACT_RE.search(window):
        for exc_m in _NON_PRODUCT_EXACT_RE.finditer(window):
            w_start = max(0, start - 16)
            if w_start + exc_m.start() <= start < w_start + exc_m.end():
                return True
    # Skip standalone "v1.0" / "v2.0" immediately following "schema" or "spec"
    if re.search(r"\b(?:schema|spec|draft|api|format|contract)\b[^\n]{0,12}$", prefix, re.IGNORECASE):
        return True
    return bool(
        matched_text.lower() in {"v1.1", "v1.2", "v1.3"}
        and re.search(r"\b(?:http|tls|ssl)\b", prefix, re.IGNORECASE)
    )


def scan_stale_version_references(
    repo_root: Path | str,
    *,
    canonical_version: str | None = None,
    scan_dirs: Sequence[str] = PROMPT_SCAN_DIRS,
    _file_cache: dict[Path, str] | None = None,
) -> list[PromptAuditFinding]:
    """Scan prompt surfaces for stale version references older than canonical major."""
    root = _validate_repo_root(repo_root)
    canon = (canonical_version or detect_canonical_version(root)).strip().lstrip("vV")
    canon_tuple = _parse_semver(canon)
    if canon_tuple is None:
        return []
    canon_major = canon_tuple[0]

    findings: list[PromptAuditFinding] = []
    for md_path in _iter_markdown_files(root, scan_dirs):
        rel = _rel_posix(md_path, root)
        text = _read_text_cached(md_path, _file_cache)
        if text is None:
            continue
        protected, _ = _is_path_immutable_safe(rel, root)
        for line_no, raw_line in _iter_prose_lines(text):
            # Exclude unrelated non-product versions BEFORE checking whether a current
            # product version exempts this line.
            product_matches = [
                m
                for m in _VERSION_TOKEN_RE.finditer(raw_line)
                if not _is_non_product_version_match(raw_line, m)
            ]
            if not product_matches:
                continue
            has_current_product_version = any(
                (v := _parse_semver(m.group(1))) is not None and v[0] >= canon_major
                for m in product_matches
            )
            has_current_bare_canon = False
            if canon and canon in raw_line:
                for bm in re.finditer(re.escape(canon), raw_line):
                    prefix = raw_line[max(0, bm.start() - 32) : bm.start()]
                    prefix_no_v = re.sub(r"[vV]$", "", prefix)
                    if not _NON_PRODUCT_PREFIX_RE.search(
                        prefix
                    ) and not _NON_PRODUCT_PREFIX_RE.search(prefix_no_v):
                        has_current_bare_canon = True
                        break
            if has_current_product_version or has_current_bare_canon:
                continue
            for m in product_matches:
                det_str = m.group(1)
                det_tuple = _parse_semver(det_str)
                if det_tuple is None or det_tuple[0] >= canon_major:
                    continue
                if det_tuple[0] == 0 and "fractalpus" not in raw_line.lower():
                    continue
                start, end = m.span()
                ctx_start = max(0, start - 32)
                ctx_end = min(len(raw_line), end + 32)
                context_hint = _MULTI_WS_RE.sub(" ", raw_line[ctx_start:ctx_end]).strip()
                fid = _make_finding_id(
                    "ver",
                    {
                        "path": rel,
                        "line": line_no,
                        "col": start,
                        "detected": f"v{det_str}",
                        "canonical": canon,
                    },
                )
                findings.append(
                    PromptAuditFinding(
                        finding_id=fid,
                        category=_CATEGORY_STALE_VERSION,
                        path=rel,
                        line_start=line_no,
                        line_end=line_no,
                        summary=f"Stale version reference v{det_str} (canonical is v{canon}).",
                        evidence=context_hint,
                        related_paths=["pyproject.toml"],
                        estimated_chars=len(raw_line),
                        estimated_lines=1,
                        estimated_tokens_saved=estimate_tokens(raw_line),
                        pillar4_status=STATUS_UNREALIZED_POTENTIAL,
                        eligible_for_deletion=False,
                        immutable_protected=protected,
                        recommended_action="update_or_remove_stale_version_reference",
                        metadata={
                            "detected_version": f"v{det_str}",
                            "canonical_version": canon,
                            "context_hint": context_hint,
                        },
                    )
                )

    findings.sort(key=lambda f: (f.path, f.line_start, f.finding_id))
    return findings


def _collect_assign_target_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_assign_target_names(elt, out)


def _analyze_guard_ast(tree: ast.AST) -> dict[str, set[str]]:
    assigned_names: set[str] = set()
    loaded_names: set[str] = set()
    func_defs: set[str] = set()
    lookup_keys: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                _collect_assign_target_names(tgt, assigned_names)
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                _collect_assign_target_names(node.target, assigned_names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loaded_names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func_defs.add(node.name)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            lookup_keys.add(node.args[0].value)
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            lookup_keys.add(node.slice.value)

    return {
        "assigned_names": assigned_names,
        "loaded_names": loaded_names,
        "func_defs": func_defs,
        "lookup_keys": lookup_keys,
    }


def _index_active_guards(root: Path) -> dict[str, tuple[str, str]]:
    """Map ``rule_id -> (guard_relpath, matched_marker)`` via AST verification of real guards."""
    active: dict[str, tuple[str, str]] = {}
    guard_files: list[tuple[str, dict[str, set[str]]]] = []
    seen: set[str] = set()
    for subdir in _GUARD_SCAN_DIRS:
        base = root / subdir
        if not base.is_dir():
            continue
        for py_file in sorted(base.glob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            rel = _rel_posix(py_file, root)
            if rel in seen:
                continue
            seen.add(rel)
            try:
                content = py_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            try:
                tree = ast.parse(content, filename=rel)
            except SyntaxError:
                continue
            guard_files.append((rel, _analyze_guard_ast(tree)))

    for spec in _GATE_RULE_SPECS:
        found: tuple[str, str] | None = None
        for rel, info in guard_files:
            for marker in spec.guard_markers:
                if marker in _CONFIG_KEY_MARKERS:
                    matched = marker in info["lookup_keys"]
                elif marker in _FUNCTION_MARKERS:
                    matched = marker in info["func_defs"]
                else:
                    matched = (
                        marker in info["assigned_names"]
                        and marker in info["loaded_names"]
                    )
                if matched:
                    found = (rel, marker)
                    break
            if found is not None:
                break
        if found is not None:
            active[spec.rule_id] = found
    return active


def scan_gate_backed_prose_reminders(
    repo_root: Path | str,
    *,
    scan_dirs: Sequence[str] = PROMPT_SCAN_DIRS,
    _file_cache: dict[Path, str] | None = None,
) -> list[PromptAuditFinding]:
    """Identify prose reminders backed by an actually present deterministic hook/guard."""
    root = _validate_repo_root(repo_root)
    active_guards = _index_active_guards(root)
    if not active_guards:
        return []

    findings: list[PromptAuditFinding] = []
    for md_path in _iter_markdown_files(root, scan_dirs):
        rel = _rel_posix(md_path, root)
        text = _read_text_cached(md_path, _file_cache)
        if text is None:
            continue
        protected, _ = _is_path_immutable_safe(rel, root)
        for line_no, raw_line in _iter_prose_lines(text):
            stripped = raw_line.strip()
            if stripped.startswith("#"):
                continue
            for spec in _GATE_RULE_SPECS:
                guard_info = active_guards.get(spec.rule_id)
                if guard_info is None:
                    continue
                if not spec.prose_pattern.search(stripped):
                    continue
                guard_rel, marker = guard_info
                snippet = stripped if len(stripped) <= 160 else stripped[:157] + "..."
                fid = _make_finding_id(
                    "gate",
                    {
                        "path": rel,
                        "line": line_no,
                        "rule_id": spec.rule_id,
                        "guard_path": guard_rel,
                    },
                )
                findings.append(
                    PromptAuditFinding(
                        finding_id=fid,
                        category=_CATEGORY_GATE_BACKED,
                        path=rel,
                        line_start=line_no,
                        line_end=line_no,
                        summary=spec.summary,
                        evidence=snippet,
                        related_paths=[guard_rel],
                        estimated_chars=len(raw_line),
                        estimated_lines=1,
                        estimated_tokens_saved=estimate_tokens(raw_line),
                        pillar4_status=STATUS_UNREALIZED_POTENTIAL,
                        eligible_for_deletion=False,
                        immutable_protected=protected,
                        recommended_action=spec.recommended_action,
                        metadata={
                            "rule_id": spec.rule_id,
                            "guard_path": guard_rel,
                            "guard_marker": marker,
                        },
                    )
                )

    findings.sort(key=lambda f: (f.path, f.line_start, f.finding_id))
    return findings


def _strip_yaml_scalar(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if (val[0] in {"'", '"'}) and len(val) >= 2 and val[-1] == val[0]:
        return val[1:-1].strip()
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    return val.strip("\"' ")


def _parse_expiry_datetime(raw: str) -> datetime | None:
    """Parse an ISO-8601 date or timestamp into a UTC datetime, or return None."""
    cleaned = raw.strip().strip("\"'`()[]<>,;.")
    if not cleaned:
        return None
    if cleaned.lower() in _PERMANENT_EXPIRY_MARKERS:
        return None
    m_date = _ISO_DATE_ONLY_RE.match(cleaned)
    if m_date:
        try:
            return datetime(
                int(m_date.group(1)),
                int(m_date.group(2)),
                int(m_date.group(3)),
                0,
                0,
                0,
                tzinfo=timezone.utc,
            )
        except ValueError:
            return None
    m_dt = _ISO_DATETIME_RE.match(cleaned)
    if m_dt:
        iso_str = m_dt.group(1)
        if iso_str.endswith(("Z", "z")):
            iso_str = iso_str[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(iso_str)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _extract_inline_reason(line: str) -> str:
    m_re = _INLINE_REASON_PLUS_EXPIRY_RE.search(line)
    if m_re:
        return m_re.group(1).strip(" \t\"'`()[]")
    m_r = _INLINE_REASON_RE.search(line)
    if m_r:
        return m_r.group(1).strip(" \t\"'`()[]")
    return ""


def scan_expired_reason_expiry_rules(
    repo_root: Path | str,
    *,
    scan_dirs: Sequence[str] = PROMPT_SCAN_DIRS,
    now_utc: datetime | None = None,
    _file_cache: dict[Path, str] | None = None,
) -> list[PromptAuditFinding]:
    """Scan markdown prompt/rule surfaces for expired Reason+Expiry annotations."""
    root = _validate_repo_root(repo_root)
    if now_utc is None:
        now_dt = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_dt = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_dt = now_utc.astimezone(timezone.utc)

    findings: list[PromptAuditFinding] = []
    for md_path in _iter_markdown_files(root, scan_dirs):
        rel = _rel_posix(md_path, root)
        text = _read_text_cached(md_path, _file_cache)
        if text is None:
            continue
        protected, _ = _is_path_immutable_safe(rel, root)
        lines = text.splitlines()
        body_start_idx = 0

        # (a) Parse YAML frontmatter if present.
        if lines and lines[0].strip() == "---":
            end_fm = -1
            for j in range(1, len(lines)):
                if lines[j].strip() == "---":
                    end_fm = j
                    break
            if end_fm != -1:
                body_start_idx = end_fm + 1
                fm_expiry_raw = ""
                fm_expiry_line = 0
                fm_reason = ""
                for j in range(1, end_fm):
                    fm_line = lines[j]
                    m_exp = _FM_EXPIRY_KEY_RE.match(fm_line)
                    if m_exp and not fm_expiry_raw:
                        fm_expiry_raw = _strip_yaml_scalar(m_exp.group(1))
                        fm_expiry_line = j + 1
                    m_rsn = _FM_REASON_KEY_RE.match(fm_line)
                    if m_rsn and not fm_reason:
                        fm_reason = _strip_yaml_scalar(m_rsn.group(1))
                if fm_expiry_raw:
                    expiry_dt = _parse_expiry_datetime(fm_expiry_raw)
                    if expiry_dt is not None and expiry_dt < now_dt:
                        expiry_iso = (
                            expiry_dt.replace(microsecond=0)
                            .isoformat()
                            .replace("+00:00", "Z")
                        )
                        expired_days = max(0, (now_dt - expiry_dt).days)
                        raw_line = lines[fm_expiry_line - 1]
                        snippet = (
                            raw_line.strip()
                            if len(raw_line.strip()) <= 160
                            else raw_line.strip()[:157] + "..."
                        )
                        fid = _make_finding_id(
                            "exp",
                            {
                                "path": rel,
                                "line": fm_expiry_line,
                                "expiry_utc": expiry_iso,
                                "source_kind": "frontmatter",
                            },
                        )
                        findings.append(
                            PromptAuditFinding(
                                finding_id=fid,
                                category=_CATEGORY_EXPIRED_REASON_EXPIRY,
                                path=rel,
                                line_start=fm_expiry_line,
                                line_end=fm_expiry_line,
                                summary=(
                                    f"Expired Reason+Expiry rule in frontmatter "
                                    f"(expired {expiry_iso}, {expired_days}d ago)."
                                ),
                                evidence=snippet,
                                related_paths=[],
                                estimated_chars=len(raw_line),
                                estimated_lines=1,
                                estimated_tokens_saved=estimate_tokens(raw_line),
                                pillar4_status=(
                                    STATUS_PROTECTED_IMMUTABLE_RAIL
                                    if protected
                                    else STATUS_RETIREMENT_CANDIDATE
                                ),
                                eligible_for_deletion=not protected,
                                immutable_protected=protected,
                                recommended_action=(
                                    "keep_immutable_rail"
                                    if protected
                                    else "archive_and_retire_expired_rule"
                                ),
                                metadata={
                                    "reason": fm_reason,
                                    "expiry_utc": expiry_iso,
                                    "expired_days": expired_days,
                                    "is_expired": True,
                                    "source_kind": "frontmatter",
                                },
                            )
                        )

        # (b) Parse body lines & HTML comments (excluding fenced code blocks).
        in_fence = False
        fence_char = ""
        for idx in range(body_start_idx, len(lines)):
            raw_line = lines[idx]
            stripped = raw_line.strip()
            if not in_fence and stripped.startswith(("```", "~~~")):
                in_fence = True
                fence_char = stripped[:3]
                continue
            if in_fence:
                if stripped.startswith(fence_char):
                    in_fence = False
                    fence_char = ""
                continue
            if not stripped:
                continue
            expiry_dt: datetime | None = None
            for m_exp in _INLINE_EXPIRY_RE.finditer(raw_line):
                parsed = _parse_expiry_datetime(m_exp.group(1))
                if parsed is not None:
                    expiry_dt = parsed
                    break
            if expiry_dt is None or expiry_dt >= now_dt:
                continue

            line_no = idx + 1
            expiry_iso = (
                expiry_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            )
            expired_days = max(0, (now_dt - expiry_dt).days)
            reason_text = _extract_inline_reason(raw_line)
            source_kind = "html_comment" if _HTML_COMMENT_RE.search(raw_line) else "body"
            snippet = stripped if len(stripped) <= 160 else stripped[:157] + "..."
            fid = _make_finding_id(
                "exp",
                {
                    "path": rel,
                    "line": line_no,
                    "expiry_utc": expiry_iso,
                    "source_kind": source_kind,
                },
            )
            findings.append(
                PromptAuditFinding(
                    finding_id=fid,
                    category=_CATEGORY_EXPIRED_REASON_EXPIRY,
                    path=rel,
                    line_start=line_no,
                    line_end=line_no,
                    summary=(
                        f"Expired Reason+Expiry rule ({source_kind}, "
                        f"expired {expiry_iso}, {expired_days}d ago)."
                    ),
                    evidence=snippet,
                    related_paths=[],
                    estimated_chars=len(raw_line),
                    estimated_lines=1,
                    estimated_tokens_saved=estimate_tokens(raw_line),
                    pillar4_status=(
                        STATUS_PROTECTED_IMMUTABLE_RAIL
                        if protected
                        else STATUS_RETIREMENT_CANDIDATE
                    ),
                    eligible_for_deletion=not protected,
                    immutable_protected=protected,
                    recommended_action=(
                        "keep_immutable_rail"
                        if protected
                        else "archive_and_retire_expired_rule"
                    ),
                    metadata={
                        "reason": reason_text,
                        "expiry_utc": expiry_iso,
                        "expired_days": expired_days,
                        "is_expired": True,
                        "source_kind": source_kind,
                    },
                )
            )

    findings.sort(key=lambda f: (f.path, f.line_start, f.finding_id))
    return findings


def _build_contract_and_effect(
    *,
    activation_mechanism: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    changed: bool,
    consumer_id: str = DEFAULT_CONSUMER_ID,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": PRODUCER_ID,
        "identified_consumer": consumer_id,
        "consumer_id": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
        "provenance": PROVENANCE_LIVE,
    }
    effect: dict[str, Any] = {
        **contract,
        "schema_version": DECISION_EFFECT_SCHEMA,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "invoked": 1,
        "crashed": False,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": dict(before),
            "after": dict(after),
        },
    }
    evaluation = evaluate_decision_effect_gates(
        effect,
        contract=contract,
        effect=effect,
    )
    return contract, effect, evaluation


def _compute_deduped_savings(
    findings: Sequence[PromptAuditFinding],
) -> tuple[int, int, int]:
    """Compute (lines, chars, tokens) saved without double-counting overlapping source lines."""
    line_chars: dict[tuple[str, int], float] = {}
    line_tokens: dict[tuple[str, int], float] = {}
    for f in findings:
        start = min(f.line_start, f.line_end)
        end = max(f.line_start, f.line_end)
        span = max(1, end - start + 1)
        per_chars = f.estimated_chars / span
        per_tokens = f.estimated_tokens_saved / span
        for ln in range(start, end + 1):
            key = (f.path, ln)
            if per_chars > line_chars.get(key, 0.0):
                line_chars[key] = per_chars
            if per_tokens > line_tokens.get(key, 0.0):
                line_tokens[key] = per_tokens
    return (
        len(line_chars),
        round(sum(line_chars.values())),
        round(sum(line_tokens.values())),
    )


def _resolve_consumer_decision_delta(
    consumer_decision_delta: Mapping[str, Any] | None,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None, str]:
    """Validate an explicit downstream consumer decision delta receipt.

    Returns ``(is_valid_live_delta, before, after, consumer_id)``.
    Self-certified, synthetic, dry-run, fixture, or no-op deltas return ``False``.
    """
    if not isinstance(consumer_decision_delta, Mapping):
        return (False, None, None, DEFAULT_CONSUMER_ID)
    if any(consumer_decision_delta.get(k) for k in _SELF_CERT_FLAGS):
        return (False, None, None, DEFAULT_CONSUMER_ID)
    if any(consumer_decision_delta.get(k) for k in _NON_LIVE_FLAGS):
        return (False, None, None, DEFAULT_CONSUMER_ID)
    if (
        "provenance" in consumer_decision_delta
        and consumer_decision_delta.get("provenance") is not None
        and normalize_provenance(
            consumer_decision_delta.get("provenance"), default=PROVENANCE_SYNTHETIC
        )
        != PROVENANCE_LIVE
    ):
        return (False, None, None, DEFAULT_CONSUMER_ID)

    raw_consumer = (
        consumer_decision_delta.get("consumer_id")
        or consumer_decision_delta.get("identified_consumer")
        or DEFAULT_CONSUMER_ID
    )
    consumer_id = str(raw_consumer).strip() or DEFAULT_CONSUMER_ID
    if consumer_id == PRODUCER_ID:
        return (False, None, None, DEFAULT_CONSUMER_ID)

    has_before = "before" in consumer_decision_delta
    has_after = "after" in consumer_decision_delta
    if has_before and has_after:
        b_raw = consumer_decision_delta["before"]
        a_raw = consumer_decision_delta["after"]
        if b_raw == a_raw:
            return (False, None, None, DEFAULT_CONSUMER_ID)
        b_dict = dict(b_raw) if isinstance(b_raw, Mapping) else {"value": b_raw}
        a_dict = dict(a_raw) if isinstance(a_raw, Mapping) else {"value": a_raw}
        return (True, b_dict, a_dict, consumer_id)

    if consumer_decision_delta.get("changed") is True:
        return (
            True,
            {"decision_changed": False},
            {"decision_changed": True},
            consumer_id,
        )

    return (False, None, None, DEFAULT_CONSUMER_ID)


def audit_prompt_retirement(
    repo_root: Path | str,
    *,
    scan_dirs: Sequence[str] = PROMPT_SCAN_DIRS,
    canonical_version: str | None = None,
    emit_telemetry: bool = False,
    ops_dir: Path | str | None = None,
    execution_id: str = "",
    consumer_decision_delta: Mapping[str, Any] | None = None,
) -> PromptAuditReport:
    """Run all read-only prompt-retirement scanners and produce a receipted report."""
    root = _validate_repo_root(repo_root)
    canon = (canonical_version or detect_canonical_version(root)).strip().lstrip("vV")
    files_scanned = len(_iter_markdown_files(root, scan_dirs))

    file_cache: dict[Path, str] = {}
    dup_findings = scan_duplicate_prose_rules(
        root,
        scan_dirs=scan_dirs,
        _file_cache=file_cache,
    )
    ver_findings = scan_stale_version_references(
        root,
        canonical_version=canon,
        scan_dirs=scan_dirs,
        _file_cache=file_cache,
    )
    gate_findings = scan_gate_backed_prose_reminders(
        root,
        scan_dirs=scan_dirs,
        _file_cache=file_cache,
    )

    findings = sorted(
        [*dup_findings, *ver_findings, *gate_findings],
        key=lambda f: (f.path, f.line_start, f.category, f.finding_id),
    )
    total_lines, total_chars, total_tokens = _compute_deduped_savings(findings)

    diag_state = {
        "findings_count": len(findings),
        "duplicate_count": len(dup_findings),
        "stale_version_count": len(ver_findings),
        "gate_backed_prose_count": len(gate_findings),
        "estimated_tokens_saved": total_tokens,
    }
    valid_delta, delta_before, delta_after, delta_consumer_id = (
        _resolve_consumer_decision_delta(consumer_decision_delta)
    )
    if valid_delta and delta_before is not None and delta_after is not None:
        effect_before = delta_before
        effect_after = delta_after
        effect_changed = True
        effect_consumer = delta_consumer_id
    else:
        effect_before = diag_state
        effect_after = dict(diag_state)
        effect_changed = False
        effect_consumer = DEFAULT_CONSUMER_ID

    contract, effect, gate_eval = _build_contract_and_effect(
        activation_mechanism="prompt_retirement_audit",
        before=effect_before,
        after=effect_after,
        changed=effect_changed,
        consumer_id=effect_consumer,
    )

    hash_payload = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "canonical_version": canon,
        "files_scanned": files_scanned,
        "findings": [f.to_dict() for f in findings],
        "duplicate_count": len(dup_findings),
        "stale_version_count": len(ver_findings),
        "gate_backed_prose_count": len(gate_findings),
        "total_estimated_tokens_saved": total_tokens,
        "total_estimated_lines_saved": total_lines,
        "total_estimated_chars_saved": total_chars,
        "decision_contract": contract,
        "decision_effect": effect,
        "effect_gate_evaluation": gate_eval,
    }
    receipt_sha = sha256_canonical(hash_payload)

    if emit_telemetry:
        target_ops = Path(ops_dir) if ops_dir is not None else root / ".ops"
        record_consumer_decision(
            target_ops,
            producer=PRODUCER_ID,
            consumer=effect_consumer,
            phase="prompt_audit",
            event="prompt_retirement_audit_completed",
            before=effect_before,
            after=effect_after,
            execution_id=execution_id,
            provenance=PROVENANCE_LIVE,
        )

    return PromptAuditReport(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        generated_utc=_utc_now_iso(),
        canonical_version=canon,
        files_scanned=files_scanned,
        findings=findings,
        duplicate_count=len(dup_findings),
        stale_version_count=len(ver_findings),
        gate_backed_prose_count=len(gate_findings),
        total_estimated_tokens_saved=total_tokens,
        total_estimated_lines_saved=total_lines,
        total_estimated_chars_saved=total_chars,
        decision_contract=contract,
        decision_effect=effect,
        effect_gate_evaluation=gate_eval,
        receipt_sha256=receipt_sha,
    )


def _expand_session_start_surfaces(root: Path, surfaces: Sequence[str]) -> list[tuple[str, Path]]:
    expanded: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for raw_surface in surfaces:
        norm = str(raw_surface).replace("\\", "/").strip()
        if not norm:
            continue
        target = root / norm
        if target.is_dir():
            children = sorted(
                p
                for p in target.rglob("*")
                if p.is_file()
                and p.suffix.lower() in {".py", ".md"}
                and "__pycache__" not in p.parts
            )
            if not children:
                if norm not in seen:
                    seen.add(norm)
                    expanded.append((norm, target))
                continue
            for child in children:
                rel = _rel_posix(child, root)
                if rel not in seen:
                    seen.add(rel)
                    expanded.append((rel, child))
        else:
            if norm not in seen:
                seen.add(norm)
                expanded.append((norm, target))
    return expanded


def audit_session_start_budget(
    repo_root: Path | str,
    *,
    surfaces: Sequence[str] = SESSION_START_SURFACES,
    emit_telemetry: bool = False,
    ops_dir: Path | str | None = None,
    execution_id: str = "",
    consumer_decision_delta: Mapping[str, Any] | None = None,
) -> SessionStartBudgetReport:
    """Measure read-only session-start prompt/hook token budgets and dedup opportunities."""
    root = _validate_repo_root(repo_root)
    expanded = _expand_session_start_surfaces(root, surfaces)

    surface_texts: dict[str, str] = {}
    surface_exists: dict[str, bool] = {}
    line_to_surfaces: dict[str, set[str]] = defaultdict(set)
    surface_lines_cache: dict[str, list[str]] = {}

    for rel, path in expanded:
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                surface_exists[rel] = False
                continue
            surface_exists[rel] = True
            surface_texts[rel] = text
            raw_lines = text.splitlines()
            surface_lines_cache[rel] = raw_lines
            for ln in raw_lines:
                stripped = ln.strip()
                if len(stripped) >= 40:
                    line_to_surfaces[stripped].add(rel)
        else:
            surface_exists[rel] = False

    duplicate_lines: dict[str, list[str]] = {
        line: sorted(rels)
        for line, rels in sorted(line_to_surfaces.items())
        if len(rels) >= 2
    }

    dup_hits_by_surface: dict[str, int] = defaultdict(int)
    dup_opps_by_surface: dict[str, list[str]] = defaultdict(list)
    opportunities: list[dict[str, Any]] = []
    dedup_tokens_saved = 0

    for line, rels in duplicate_lines.items():
        tok = estimate_tokens(line)
        saved = tok * (len(rels) - 1)
        dedup_tokens_saved += saved
        preview = line if len(line) <= 100 else line[:97] + "..."
        opportunities.append(
            {
                "kind": "cross_surface_duplicate_line",
                "line_preview": preview,
                "surface_paths": rels,
                "estimated_tokens_saved": saved,
                "recommended_action": "deduplicate_to_single_session_start_surface",
            }
        )
        for rel in rels:
            dup_hits_by_surface[rel] += 1
            if len(dup_opps_by_surface[rel]) < 5:
                dup_opps_by_surface[rel].append(
                    f"Duplicate line across {len(rels)} surfaces (~{tok} tokens): {preview}"
                )

    metrics: list[SessionStartSurfaceMetric] = []
    total_chars = 0
    total_lines = 0
    total_tokens = 0
    for rel, _path in expanded:
        exists = surface_exists.get(rel, False)
        text = surface_texts.get(rel, "")
        chars = len(text) if exists else 0
        lines_count = len(surface_lines_cache.get(rel, ())) if exists else 0
        est_tok = estimate_tokens(text) if exists else 0
        total_chars += chars
        total_lines += lines_count
        total_tokens += est_tok
        trims = list(dup_opps_by_surface.get(rel, ()))
        if exists and est_tok >= 1500:
            msg = f"Large surface (~{est_tok} tokens, {lines_count} lines): evaluate modular trim."
            trims.append(msg)
            opportunities.append(
                {
                    "kind": "large_session_start_surface",
                    "surface_paths": [rel],
                    "estimated_tokens": est_tok,
                    "estimated_tokens_saved": 0,
                    "recommended_action": "evaluate_lazy_loading_or_trim_after_ablation",
                }
            )
        metrics.append(
            SessionStartSurfaceMetric(
                path=rel,
                exists=exists,
                chars=chars,
                lines=lines_count,
                estimated_tokens=est_tok,
                duplicate_line_hits=dup_hits_by_surface.get(rel, 0),
                trim_opportunities=trims,
            )
        )

    diag_state = {
        "total_estimated_tokens": total_tokens,
        "estimated_dedup_tokens_saved": dedup_tokens_saved,
        "duplicate_lines": len(duplicate_lines),
        "opportunities_count": len(opportunities),
    }
    valid_delta, delta_before, delta_after, delta_consumer_id = (
        _resolve_consumer_decision_delta(consumer_decision_delta)
    )
    if valid_delta and delta_before is not None and delta_after is not None:
        effect_before = delta_before
        effect_after = delta_after
        effect_changed = True
        effect_consumer = delta_consumer_id
    else:
        effect_before = diag_state
        effect_after = dict(diag_state)
        effect_changed = False
        effect_consumer = DEFAULT_CONSUMER_ID

    contract, effect, _gate_eval = _build_contract_and_effect(
        activation_mechanism="session_start_budget_audit",
        before=effect_before,
        after=effect_after,
        changed=effect_changed,
        consumer_id=effect_consumer,
    )

    hash_payload = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "surfaces": [m.to_dict() for m in metrics],
        "total_chars": total_chars,
        "total_lines": total_lines,
        "total_estimated_tokens": total_tokens,
        "estimated_dedup_tokens_saved": dedup_tokens_saved,
        "opportunities": opportunities,
        "decision_contract": contract,
        "decision_effect": effect,
    }
    receipt_sha = sha256_canonical(hash_payload)

    if emit_telemetry:
        target_ops = Path(ops_dir) if ops_dir is not None else root / ".ops"
        record_consumer_decision(
            target_ops,
            producer=PRODUCER_ID,
            consumer=effect_consumer,
            phase="session_start_budget",
            event="session_start_budget_audit_completed",
            before=effect_before,
            after=effect_after,
            execution_id=execution_id,
            provenance=PROVENANCE_LIVE,
        )

    return SessionStartBudgetReport(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        generated_utc=_utc_now_iso(),
        surfaces=metrics,
        total_chars=total_chars,
        total_lines=total_lines,
        total_estimated_tokens=total_tokens,
        estimated_dedup_tokens_saved=dedup_tokens_saved,
        opportunities=opportunities,
        decision_contract=contract,
        decision_effect=effect,
        receipt_sha256=receipt_sha,
    )


@dataclass(frozen=True)
class RoleAutophagyReapResult:
    """Result of Reason+Expiry TTL and zero-hit autophagy reaping."""

    retired: list[dict[str, Any]]
    kept: list[dict[str, Any]]
    protected_immutable: list[dict[str, Any]]
    dry_run: bool
    reaped_utc: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "retired": list(self.retired),
            "kept": list(self.kept),
            "protected_immutable": list(self.protected_immutable),
            "dry_run": bool(self.dry_run),
            "reaped_utc": self.reaped_utc,
            "receipt_sha256": self.receipt_sha256,
        }


def _parse_iso_datetime_utc(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def reap_expired_or_zero_hit_roles(
    roles: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    default_ttl_days: int = 30,
    repo_root: Path | str | None = None,
    dry_run: bool = False,
) -> RoleAutophagyReapResult:
    """Transition expired or zero-hit roles/squads to ``RETIRED`` with Reason+Expiry receipts.

    Never reaps immutable rails (``check_path_immutable`` / ``PROTECTED_IMMUTABLE_RAIL``).
    Respects ``dry_run=True`` for read-only audits (returns planned transitions without
    mutating input mappings).
    """
    current_now = (
        now.astimezone(timezone.utc)
        if now is not None
        else datetime.now(timezone.utc)
    )
    now_iso = current_now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    _ = default_ttl_days  # reserved for callers passing TTL policy

    retired: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    protected: list[dict[str, Any]] = []

    for item in roles:
        if not isinstance(item, Mapping):
            continue
        entity_id = str(item.get("role_id") or item.get("squad_id") or item.get("id") or "unknown")
        path_val = item.get("path") or item.get("role_path")
        state = str(item.get("lifecycle_state") or item.get("state") or "ACTIVE").strip().upper()
        hit_count = int(item.get("hit_count", item.get("invocations", 0)) or 0)
        ttl_reason = str(item.get("reason") or item.get("ttl_reason") or "").strip()

        is_immutable = bool(
            item.get("immutable_protected")
            or str(item.get("pillar4_status") or "").upper() == STATUS_PROTECTED_IMMUTABLE_RAIL
        )
        if not is_immutable and path_val:
            is_immutable, _ = _is_path_immutable_safe(str(path_val), repo_root)
        if is_immutable:
            protected.append(
                {
                    "entity_id": entity_id,
                    "lifecycle_state": state,
                    "reason": STATUS_PROTECTED_IMMUTABLE_RAIL,
                }
            )
            continue

        if state == "RETIRED":
            kept.append({"entity_id": entity_id, "lifecycle_state": state, "reason": "already_retired"})
            continue

        expires_raw = item.get("expires_at") or item.get("expiry_utc") or item.get("expires_utc")
        expires_dt = _parse_iso_datetime_utc(expires_raw)
        is_expired = expires_dt is not None and expires_dt <= current_now

        retire_reason = ""
        if is_expired and hit_count == 0:
            retire_reason = "expired_ttl_zero_hit"
        elif is_expired:
            retire_reason = "expired_ttl"
        elif item.get("zero_hit_unused") and hit_count == 0:
            retire_reason = "zero_hit_unused"

        if not retire_reason:
            kept.append(
                {
                    "entity_id": entity_id,
                    "lifecycle_state": state,
                    "hit_count": hit_count,
                    "reason": "active_or_unexpired",
                }
            )
            continue

        receipt = {
            "entity_id": entity_id,
            "from_state": state,
            "to_state": "RETIRED",
            "reason": retire_reason,
            "ttl_reason": ttl_reason,
            "hit_count": hit_count,
            "retired_at": now_iso,
            "dry_run": bool(dry_run),
        }
        retired.append(receipt)

    receipt_sha = sha256_canonical(
        {
            "retired": retired,
            "kept_count": len(kept),
            "protected_count": len(protected),
            "dry_run": bool(dry_run),
            "reaped_utc": now_iso,
        }
    )
    return RoleAutophagyReapResult(
        retired=retired,
        kept=kept,
        protected_immutable=protected,
        dry_run=bool(dry_run),
        reaped_utc=now_iso,
        receipt_sha256=receipt_sha,
    )
