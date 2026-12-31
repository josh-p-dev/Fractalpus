"""Native-ready WAL motif miner, Bucket-A effect verifier, and pack parity auditor.

Pure Python 3.10+ stdlib module ($0 local execution, zero external deps).
Provides:
- Deterministic parameter slot normalization (``infer_parameter_slots``).
- Fail-closed Bucket-A effect classification (``classify_bucket_a_effects``).
- Resilient JSONL WAL event loading (``load_wal_events``).
- Session-bounded n-gram motif mining with SHA-256 digests and exact savings
  accounting (``mine_wal_motifs``, ``compute_savings``).
- 4-gate ``DecisionContractV1`` / ``DecisionEffectV1`` receipt construction
  and fail-open ledger emission (``build_decision_receipts``).
- Core stack & fleet pack parity verification with optional
  ``fractalpus-native smartscripts packs list`` acceleration and clean Python
  fallback (``resolve_native_smartscripts_binary``, ``verify_pack_parity``).
- Combined WAL projected + ledger realized ROI reporting (``build_roi_report``).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Mapping, Sequence

from fractalpus.native_blood_runner import resolve_blood_binary
from fractalpus.octopus_ledger.emitter import (
    LEDGER_FILENAME,
    PROVENANCE_LIVE,
    record_organ_activation,
)
from fractalpus.smartscripts.ledger_bridge import (
    DEFAULT_BASELINE_LATENCY_MS,
    DEFAULT_USD_PER_1K_TOKENS,
    SAVINGS_PRICING_BASIS,
)
from fractalpus.smartscripts.native_motif_hash_bridge import (
    evaluate_batch as _fingerprint_motif_batch,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "ORGAN_ID",
    "CONSUMER_ID",
    "DEFAULT_MIN_OCCURRENCES",
    "DEFAULT_MIN_LEN",
    "DEFAULT_MAX_LEN",
    "DEFAULT_PROMOTION_MIN_STEPS",
    "DEFAULT_PROMOTION_MIN_OCCURRENCES",
    "DEFAULT_PROMOTION_MIN_SESSIONS",
    "CANONICAL_WAL_FILENAMES",
    "DEFAULT_TOKENS_PER_STEP_SAVED",
    "DEFAULT_USD_PER_1K_TOKENS",
    "DEFAULT_BASELINE_LATENCY_MS",
    "SAVINGS_PRICING_BASIS",
    "BUCKET_A_SAFE",
    "BUCKET_B_REJECTED",
    "CORE_STACK_NAMES",
    "FLEET_PACK_NAMES",
    "ParameterSlotSpec",
    "NormalizedWalEvent",
    "EffectProfile",
    "MinedMotif",
    "PackParityEntry",
    "infer_parameter_slots",
    "classify_bucket_a_effects",
    "discover_wal_paths",
    "load_wal_events",
    "load_unified_wal_events",
    "compute_savings",
    "build_decision_receipts",
    "mine_wal_motifs",
    "resolve_native_smartscripts_binary",
    "verify_pack_parity",
    "build_roi_report",
]

ORGAN_ID: str = "smartscripts.native_wal_motif_miner"
CONSUMER_ID: str = "cli.wal_motif"
DEFAULT_MIN_OCCURRENCES: int = 2
DEFAULT_MIN_LEN: int = 2
DEFAULT_MAX_LEN: int = 5
DEFAULT_PROMOTION_MIN_STEPS: int = 2
DEFAULT_PROMOTION_MIN_OCCURRENCES: int = 3
DEFAULT_PROMOTION_MIN_SESSIONS: int = 2
CANONICAL_WAL_FILENAMES: tuple[str, ...] = (
    "trajectories.wal.jsonl",
    "trajectory_wal.jsonl",
)
DEFAULT_TOKENS_PER_STEP_SAVED: int = 250
BUCKET_A_SAFE: str = "A_SAFE"
BUCKET_B_REJECTED: str = "B_REJECTED"

CORE_STACK_NAMES: tuple[str, ...] = ("python", "rust", "node_ts", "go", "blood")
FLEET_PACK_NAMES: tuple[str, ...] = (
    "pulse",
    "pre-pr-verify",
    "merge-closeout",
    "retire-and-prune",
    "shift-rotate",
    "ci-unblock",
)

_STACK_NAME_TO_KEY: dict[str, str] = {
    "python": "python",
    "rust": "rust",
    "node_ts": "typescript",
    "typescript": "typescript",
    "godot": "godot",
    "blood": "blood",
}

_BUILTIN_PACK_SPECS: dict[str, dict[str, Any]] = {
    "go": {
        "skill_id": "stack-go-verify",
        "pack_kind": "stack",
        "needs": ("fs:read", "proc:exec_local"),
        "fails": ("nonzero_exit",),
        "description": "Local Go build/vet/test verification pack.",
    },
    "pulse": {
        "skill_id": "pulse",
        "pack_kind": "fleet",
        "needs": ("fs:read", "git:read", "proc:exec_local"),
        "fails": ("nonzero_exit",),
        "description": "Read-only fleet health and status pulse pack.",
    },
}

_PLACEHOLDER_SPAN_RE = re.compile(r"\{\{[a-z_]+_\d+\}\}")

_URL_RE = re.compile(r"""https?://[^\s'"]+""")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_BRANCH_RE = re.compile(
    r"\b(?:feat|fix|chore|docs|refactor|hotfix|release)/[A-Za-z0-9._-]+"
)
_WORKTREE_ROOT_RE = re.compile(
    r"""[A-Za-z]:[\\/]+[^\s'"\\/]+[\\/]+worktrees[\\/]+[^\s'"\\/]+""",
    re.IGNORECASE,
)
_WIN_HOME_PATH_RE = re.compile(
    r"""[A-Za-z]:[\\/]+Users[\\/]+[^\s'"\\/]+""",
    re.IGNORECASE,
)
_POSIX_HOME_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9_.:/-])/(?:home|Users)/[^\s'"/]+""",
)
_WIN_PATH_RE = re.compile(r"""[A-Za-z]:[\\/][^\s'"]+""")
_POSIX_ABS_OR_REL_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_.:/-])(?:/|\./|\.\./)[^\s'"]+""")
_MULTI_SEG_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+"
)
_PR_REF_RE = re.compile(r"\b(?:PR|issue)\s+#?\d+\b", re.IGNORECASE)
_ISSUE_RE = re.compile(r"#\d+")
_SHA_RE = re.compile(r"\b(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,40}\b")
_INT_RE = re.compile(r"\b\d+\b")

_CMD_SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\n])")
_ENV_PREFIX_RE = re.compile(r"^(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*", re.IGNORECASE)
_SHORT_FLAG_RE = re.compile(r"^-[A-Za-z]+$")

# Fail-closed Bucket-A rejection patterns.
_DESTRUCTIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "destructive_remove_item",
        re.compile(
            r"\bremove-item\b(?=.*-recurse)(?=.*-force)",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "destructive_del",
        re.compile(r"\bdel\s+[^\n]*(?:/s|/q)\b", re.IGNORECASE),
    ),
    (
        "destructive_git_reset_hard",
        re.compile(r"\bgit\s+reset\b[^\n]*--hard\b", re.IGNORECASE),
    ),
    (
        "destructive_git_force_push",
        re.compile(
            r"\bgit\s+push\b[^\n]*(?:--force-with-lease|--force|-f)(?=\s|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "destructive_sql",
        re.compile(r"\b(?:drop\s+(?:table|database)|truncate\s+table)\b", re.IGNORECASE),
    ),
)

_NETWORK_EGRESS_RE = re.compile(
    r"\b(?:curl|wget|invoke-webrequest|iwr|nc|netcat|scp|rsync)\b",
    re.IGNORECASE,
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret_env_file",
        re.compile(r"(?<![A-Za-z0-9_.-])\.env(?:\.[A-Za-z0-9_-]+)?(?![A-Za-z0-9_-])", re.IGNORECASE),
    ),
    (
        "secret_ssh_key",
        re.compile(r"\bid_(?:rsa|ed25519)\b", re.IGNORECASE),
    ),
    (
        "secret_aws_or_api_key",
        re.compile(
            r"\b(?:aws_secret|api[-_]key|secret_key|auth_token|access_token|github_token|secret_token|api_token|bearer_token)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "secret_credentials_file",
        re.compile(r"\bcredentials\.json\b|(?<![A-Za-z0-9_.-])secrets/", re.IGNORECASE),
    ),
    (
        "secret_printenv",
        re.compile(r"\bprintenv\b", re.IGNORECASE),
    ),
    (
        "secret_token_ref",
        re.compile(
            r"(?:"
            r"\b(?:cat|type|more|less|head|tail|grep|rg|get-content)\b[^\n;|&]*\btoken\b"
            r"|\$[A-Za-z0-9_]*token\b"
            r"|%[A-Za-z0-9_]*token%"
            r"|env:[A-Za-z0-9_]*token\b"
            r"|\b[A-Za-z0-9_]*token\s*[:=]"
            r"|\btoken\.(?:txt|json|key|pem|dat|cfg|ini|env)\b"
            r"|(?<![A-Za-z0-9_.-])\.token\b"
            r")",
            re.IGNORECASE,
        ),
    ),
)

_BILLABLE_CLOUD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "billable_cloud_cli",
        re.compile(
            r"\b(?:aws|gcloud|az)\s+(?:[a-z0-9_-]+\s+)?(?:deploy|create|delete|run|apply|destroy|update|terminate|start|stop|launch|put|rm|mb|rb)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "billable_terraform",
        re.compile(r"\bterraform\s+(?:apply|destroy)\b", re.IGNORECASE),
    ),
)

_PRIV_ESCALATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("priv_sudo", re.compile(r"\bsudo\b", re.IGNORECASE)),
    ("priv_chmod_777", re.compile(r"\bchmod\s+777\b", re.IGNORECASE)),
    ("priv_chown_root", re.compile(r"\bchown\s+root\b", re.IGNORECASE)),
    ("priv_runas", re.compile(r"\brunas\b", re.IGNORECASE)),
)

# Canon Law 1: reject hollowing shortcuts so only genuine OS hardware-write motifs crystallize.
_CANON_LAW_1_HOLLOWING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("canon_law_1_blender_background", re.compile(r"\bblender(?:\.exe)?\b[^\n]*(?:--background|\s-b\b)", re.IGNORECASE)),
    ("canon_law_1_bpy_bypass", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("canon_law_1_fluidsynth", re.compile(r"\bfluidsynth(?:\.exe)?\b", re.IGNORECASE)),
    ("canon_law_1_reaper_renderproject", re.compile(r"\breaper(?:\.exe)?\b[^\n]*-renderproject\b", re.IGNORECASE)),
    ("canon_law_1_cdp_runtime_evaluate", re.compile(r"\bruntime\.evaluate\b", re.IGNORECASE)),
    ("canon_law_1_wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("canon_law_1_private_osc_rpc", re.compile(r"\b(?:osc_send|send_osc|osc_bypass|reaper_osc|rpc_bypass|jsonrpc_bypass|private_osc|private_rpc)\b", re.IGNORECASE)),
)

_FS_READ_RE = re.compile(
    r"\b(?:cat|type|get-content|head|tail|ls|dir|find|rg|grep|pytest|ruff|mypy|py_compile|cargo|go|npm|pnpm|node|tsc|blood)\b",
    re.IGNORECASE,
)
_FS_WRITE_RE = re.compile(
    r"\b(?:touch|mkdir|cp|copy|mv|move|write_file|edit_file|set-content|add-content|out-file|sed\s+-i)\b",
    re.IGNORECASE,
)
_GIT_READ_RE = re.compile(
    r"\bgit\s+(?:status|log|diff|show|branch|rev-parse|ls-files|remote|tag|describe)\b",
    re.IGNORECASE,
)
_GIT_BRANCH_LOCAL_RE = re.compile(
    r"\bgit\s+(?:checkout|switch|commit|add|stash|merge|rebase|cherry-pick)\b",
    re.IGNORECASE,
)
_PROC_EXEC_RE = re.compile(
    r"\b(?:python|python3|pytest|ruff|mypy|cargo|go|node|npm|npx|pnpm|tsc|blood|git|pwsh|powershell|bash|sh|make)\b",
    re.IGNORECASE,
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_command_str(record: Mapping[str, Any]) -> str:
    for key in ("command", "cmd", "argv"):
        if key not in record:
            continue
        val = record[key]
        if isinstance(val, str):
            return val.strip()
        if isinstance(val, (list, tuple)):
            return " ".join(str(part) for part in val if part is not None).strip()
        if val is not None:
            return str(val).strip()
    return ""


# ---------------------------------------------------------------------------
# Frozen Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParameterSlotSpec:
    """Normalized parameter slot extracted from a WAL command step."""

    name: str
    param_type: str
    pattern: str
    examples: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "param_type": self.param_type,
            "pattern": self.pattern,
            "examples": list(self.examples),
        }


@dataclass(frozen=True)
class NormalizedWalEvent:
    """Parsed and slot-normalized WAL event."""

    session_id: str
    tool_name: str
    raw_command: str
    template: str
    timestamp: str
    exit_code: int | None
    ok: bool
    tokens: int
    latency_ms: float
    slots: tuple[ParameterSlotSpec, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "raw_command": self.raw_command,
            "template": self.template,
            "timestamp": self.timestamp,
            "exit_code": self.exit_code,
            "ok": self.ok,
            "tokens": self.tokens,
            "latency_ms": self.latency_ms,
            "slots": [slot.to_dict() for slot in self.slots],
        }


@dataclass(frozen=True)
class EffectProfile:
    """Typed Bucket-A effect and failure profile."""

    needs: tuple[str, ...]
    fails: tuple[str, ...]
    bucket: str
    admitted: bool
    rejection_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "needs": list(self.needs),
            "fails": list(self.fails),
            "bucket": self.bucket,
            "admitted": self.admitted,
            "rejection_reasons": list(self.rejection_reasons),
        }


@dataclass(frozen=True)
class MinedMotif:
    """Mined session-bounded n-gram motif with savings and safety classification."""

    motif_id: str
    signature: str
    steps: tuple[str, ...]
    occurrences: int
    session_ids: tuple[str, ...]
    parameter_slots: tuple[ParameterSlotSpec, ...]
    effects: EffectProfile
    tokens_saved: int
    latency_saved_ms: float
    usd_saved: float
    digest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "motif_id": self.motif_id,
            "signature": self.signature,
            "steps": list(self.steps),
            "occurrences": self.occurrences,
            "session_ids": list(self.session_ids),
            "parameter_slots": [slot.to_dict() for slot in self.parameter_slots],
            "effects": self.effects.to_dict(),
            "tokens_saved": self.tokens_saved,
            "latency_saved_ms": self.latency_saved_ms,
            "usd_saved": self.usd_saved,
            "digest_sha256": self.digest_sha256,
        }


@dataclass(frozen=True)
class PackParityEntry:
    """Parity verification entry for a core stack or fleet pack."""

    pack_name: str
    pack_kind: str
    skill_id: str
    present: bool
    source: str
    needs: tuple[str, ...]
    fails: tuple[str, ...]
    bucket: str
    admitted: bool
    rejection_reasons: tuple[str, ...]
    digest_sha256: str
    native_checked: bool
    parity_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_name": self.pack_name,
            "pack_kind": self.pack_kind,
            "skill_id": self.skill_id,
            "present": self.present,
            "source": self.source,
            "needs": list(self.needs),
            "fails": list(self.fails),
            "bucket": self.bucket,
            "admitted": self.admitted,
            "rejection_reasons": list(self.rejection_reasons),
            "digest_sha256": self.digest_sha256,
            "native_checked": self.native_checked,
            "parity_verified": self.parity_verified,
        }


# ---------------------------------------------------------------------------
# 1. Parameter Slot Inference
# ---------------------------------------------------------------------------


def _replace_outside_placeholders(
    text: str,
    pattern: re.Pattern[str],
    param_type: str,
    counters: dict[str, int],
    slots: list[ParameterSlotSpec],
) -> str:
    """Apply ``pattern`` only to segments outside already-emitted ``{{...}}`` tokens."""
    out_parts: list[str] = []
    cursor = 0
    for span in _PLACEHOLDER_SPAN_RE.finditer(text):
        segment = text[cursor : span.start()]
        if segment:
            out_parts.append(
                _substitute_segment(segment, pattern, param_type, counters, slots)
            )
        out_parts.append(span.group(0))
        cursor = span.end()
    tail = text[cursor:]
    if tail:
        out_parts.append(
            _substitute_segment(tail, pattern, param_type, counters, slots)
        )
    return "".join(out_parts)


def _substitute_segment(
    segment: str,
    pattern: re.Pattern[str],
    param_type: str,
    counters: dict[str, int],
    slots: list[ParameterSlotSpec],
) -> str:
    def _repl(match: re.Match[str]) -> str:
        raw = match.group(0)
        idx = counters.get(param_type, 0)
        counters[param_type] = idx + 1
        slot_name = f"{param_type}_{idx}"
        slots.append(
            ParameterSlotSpec(
                name=slot_name,
                param_type=param_type,
                pattern=pattern.pattern,
                examples=(raw,),
            )
        )
        return "{{" + slot_name + "}}"

    return pattern.sub(_repl, segment)


def infer_parameter_slots(text: str) -> tuple[str, tuple[ParameterSlotSpec, ...]]:
    """Deterministically normalize volatile command arguments into typed slots."""
    raw = str(text or "")
    counters: dict[str, int] = {}
    slots: list[ParameterSlotSpec] = []

    rules: tuple[tuple[re.Pattern[str], str], ...] = (
        (_URL_RE, "url"),
        (_UUID_RE, "uuid"),
        (_BRANCH_RE, "branch"),
        (_WORKTREE_ROOT_RE, "worktree_root"),
        (_WIN_HOME_PATH_RE, "home_path"),
        (_POSIX_HOME_PATH_RE, "home_path"),
        (_WIN_PATH_RE, "path"),
        (_POSIX_ABS_OR_REL_PATH_RE, "path"),
        (_MULTI_SEG_PATH_RE, "path"),
        (_PR_REF_RE, "pr_number"),
        (_ISSUE_RE, "issue_number"),
        (_SHA_RE, "sha"),
        (_INT_RE, "int"),
    )

    normalized = raw
    for pattern, param_type in rules:
        normalized = _replace_outside_placeholders(
            normalized, pattern, param_type, counters, slots
        )

    return normalized, tuple(slots)


# ---------------------------------------------------------------------------
# 2. Fail-Closed Bucket-A Effect Classification
# ---------------------------------------------------------------------------


def _add_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def _detect_segment_destructive_tags(joined: str) -> list[str]:
    """Inspect command segments for destructive ``rm`` and ``git clean`` flag combos."""
    tags: list[str] = []
    for raw_seg in _CMD_SEGMENT_SPLIT_RE.split(joined):
        seg = _ENV_PREFIX_RE.sub("", raw_seg.strip())
        if not seg:
            continue
        tokens = seg.split()
        if not tokens:
            continue
        head = tokens[0].lower()
        # Handle optional leading "env" keyword followed by VAR=VAL already stripped above.
        if head == "rm":
            flag_tokens = tokens[1:]
            has_r = False
            has_f = False
            for tok in flag_tokens:
                if tok == "--":
                    break
                low = tok.lower()
                if low == "--recursive":
                    has_r = True
                elif low == "--force":
                    has_f = True
                elif _SHORT_FLAG_RE.match(tok):
                    letters = low[1:]
                    if "r" in letters:
                        has_r = True
                    if "f" in letters:
                        has_f = True
            if has_r and has_f:
                _add_unique(tags, "destructive_rm_rf")
        elif len(tokens) >= 2 and head == "git" and tokens[1].lower() == "clean":
            flag_tokens = tokens[2:]
            has_f = False
            has_d = False
            for tok in flag_tokens:
                if tok == "--":
                    break
                low = tok.lower()
                if low == "--force":
                    has_f = True
                elif _SHORT_FLAG_RE.match(tok):
                    letters = low[1:]
                    if "f" in letters:
                        has_f = True
                    if "d" in letters:
                        has_d = True
            if has_f and has_d:
                _add_unique(tags, "destructive_git_clean")
    return tags


def classify_bucket_a_effects(
    steps: Sequence[str],
    *,
    tool_names: Sequence[str] = (),
    exit_codes: Sequence[int | None] = (),
) -> EffectProfile:
    """Classify steps into typed needs/fails and Bucket-A safety admission."""
    needs: list[str] = []
    fails: list[str] = []
    reasons: list[str] = []

    combined_texts = [str(s or "") for s in steps]
    combined_tools = [str(t or "") for t in tool_names]
    joined = "\n".join(combined_texts)

    # Observed exit codes
    if any(code is not None and not isinstance(code, bool) and int(code) != 0 for code in exit_codes):
        _add_unique(fails, "nonzero_exit")

    # Baseline local capability inference
    if _FS_READ_RE.search(joined):
        _add_unique(needs, "fs:read")
    if _FS_WRITE_RE.search(joined) or any(
        t.lower() in {"write_file", "edit_file", "create_file", "patch_file"}
        for t in combined_tools
    ):
        _add_unique(needs, "fs:write_local")
    if _GIT_READ_RE.search(joined):
        _add_unique(needs, "git:read")
    if _GIT_BRANCH_LOCAL_RE.search(joined):
        _add_unique(needs, "git:branch_local")
    if _PROC_EXEC_RE.search(joined) or any(
        t.lower() in {"run_command", "bash", "shell", "exec", "subprocess"}
        for t in combined_tools
    ):
        _add_unique(needs, "proc:exec_local")

    # Fail-closed safety checks (Bucket B rejections)
    for tag in _detect_segment_destructive_tags(joined):
        _add_unique(needs, "destructive:delete")
        _add_unique(fails, "destructive_op")
        _add_unique(reasons, tag)
    for tag, pattern in _DESTRUCTIVE_PATTERNS:
        if pattern.search(joined):
            _add_unique(needs, "destructive:delete")
            if tag == "destructive_git_force_push":
                _add_unique(needs, "git:force_push")
            _add_unique(fails, "destructive_op")
            _add_unique(reasons, tag)

    if _NETWORK_EGRESS_RE.search(joined):
        _add_unique(needs, "net:egress")
        _add_unique(fails, "network_exfil")
        _add_unique(reasons, "network_egress_tool")

    for tag, pattern in _SECRET_PATTERNS:
        if pattern.search(joined):
            _add_unique(needs, "secrets:read")
            _add_unique(fails, "secret_leak")
            _add_unique(reasons, tag)

    for tag, pattern in _BILLABLE_CLOUD_PATTERNS:
        if pattern.search(joined):
            _add_unique(needs, "cloud:billable")
            _add_unique(fails, "billable_mutation")
            _add_unique(reasons, tag)

    for tag, pattern in _PRIV_ESCALATE_PATTERNS:
        if pattern.search(joined):
            _add_unique(needs, "priv:escalate")
            _add_unique(fails, "privilege_escalation")
            _add_unique(reasons, tag)

    for tag, pattern in _CANON_LAW_1_HOLLOWING_PATTERNS:
        if pattern.search(joined):
            _add_unique(needs, "hollowing:bypass")
            _add_unique(fails, "canon_law_1_violation")
            _add_unique(reasons, tag)

    # Ensure deterministic non-empty defaults for benign motifs
    if not needs:
        _add_unique(needs, "proc:exec_local")
    if not fails:
        _add_unique(fails, "nonzero_exit")

    admitted = len(reasons) == 0
    bucket = BUCKET_A_SAFE if admitted else BUCKET_B_REJECTED
    return EffectProfile(
        needs=tuple(needs),
        fails=tuple(fails),
        bucket=bucket,
        admitted=admitted,
        rejection_reasons=tuple(reasons),
    )


# ---------------------------------------------------------------------------
# 3. WAL Loading
# ---------------------------------------------------------------------------


def discover_wal_paths(repo_or_ops_dir: Path | str) -> list[Path]:
    """Return existing canonical WAL files under a repo root or ``.ops`` directory."""
    base = Path(repo_or_ops_dir)
    if base.is_file():
        return [base]
    ops_dir = base if base.name == ".ops" else base / ".ops"
    found: list[Path] = []
    for candidate_dir in (ops_dir, base):
        for name in CANONICAL_WAL_FILENAMES:
            cand = candidate_dir / name
            if cand.is_file() and cand not in found:
                found.append(cand)
        if found:
            break
    return found


def load_unified_wal_events(
    wal_source: Path | str | Sequence[Path | str],
) -> tuple[list[NormalizedWalEvent], dict[str, Any]]:
    """Load and deduplicate WAL events across both canonical WAL filenames."""
    if isinstance(wal_source, (str, Path)):
        src_path = Path(wal_source)
        paths = [src_path] if src_path.is_file() else discover_wal_paths(src_path)
    else:
        paths = [Path(p) for p in wal_source if Path(p).is_file()]

    events: list[NormalizedWalEvent] = []
    seen: set[tuple[str, str, str, str]] = set()
    total_lines = 0
    malformed_lines = 0
    deduplicated_count = 0

    for path in paths:
        file_events, file_stats = load_wal_events(path)
        total_lines += int(file_stats.get("total_lines", 0))
        malformed_lines += int(file_stats.get("malformed_lines", 0))
        for ev in file_events:
            dedup_key = (ev.session_id, ev.timestamp, ev.tool_name, ev.raw_command)
            if dedup_key in seen:
                deduplicated_count += 1
                continue
            seen.add(dedup_key)
            events.append(ev)

    stats = {
        "sources": [str(p) for p in paths],
        "total_lines": total_lines,
        "malformed_lines": malformed_lines,
        "loaded_events": len(events),
        "deduplicated_count": deduplicated_count,
    }
    return events, stats


def load_wal_events(
    wal_path: Path | str,
) -> tuple[list[NormalizedWalEvent], dict[str, Any]]:
    """Load JSONL WAL events tolerating blank, malformed, and non-dict lines."""
    path = Path(wal_path)
    if not path.is_file():
        raise FileNotFoundError(f"WAL file not found: {path}")

    events: list[NormalizedWalEvent] = []
    total_lines = 0
    malformed_lines = 0

    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            total_lines += 1
            try:
                rec = json.loads(stripped)
            except ValueError:
                malformed_lines += 1
                continue
            if not isinstance(rec, dict):
                malformed_lines += 1
                continue

            session_id = str(
                rec.get("session_id") or rec.get("conversation_id") or "default"
            ).strip() or "default"
            tool_name = str(
                rec.get("tool_name") or rec.get("tool") or "shell"
            ).strip() or "shell"
            raw_command = _coerce_command_str(rec)
            timestamp = str(
                rec.get("timestamp") or rec.get("ts_utc") or rec.get("ts") or ""
            ).strip()

            raw_exit = rec.get("exit_code")
            if raw_exit is None or isinstance(raw_exit, bool):
                exit_code: int | None = None
            else:
                try:
                    exit_code = int(raw_exit)
                except (TypeError, ValueError):
                    exit_code = None

            if "ok" in rec and isinstance(rec["ok"], bool):
                ok = rec["ok"]
            elif exit_code is not None:
                ok = exit_code == 0
            else:
                ok = True

            tokens = max(0, _safe_int(rec.get("tokens", rec.get("tokens_used")), 0))
            latency_ms = max(
                0.0, _safe_float(rec.get("latency_ms", rec.get("duration_ms")), 0.0)
            )

            template, slots = infer_parameter_slots(raw_command)
            events.append(
                NormalizedWalEvent(
                    session_id=session_id,
                    tool_name=tool_name,
                    raw_command=raw_command,
                    template=template,
                    timestamp=timestamp,
                    exit_code=exit_code,
                    ok=ok,
                    tokens=tokens,
                    latency_ms=latency_ms,
                    slots=slots,
                )
            )

    stats = {
        "total_lines": total_lines,
        "malformed_lines": malformed_lines,
        "loaded_events": len(events),
    }
    return events, stats


# ---------------------------------------------------------------------------
# 4. Savings Accounting
# ---------------------------------------------------------------------------


def compute_savings(
    occurrences: int,
    step_count: int,
    *,
    total_tokens: int = 0,
    total_latency_ms: float = 0.0,
    usd_per_1k_tokens: float = DEFAULT_USD_PER_1K_TOKENS,
    baseline_latency_ms: float = DEFAULT_BASELINE_LATENCY_MS,
    tokens_per_step_saved: int = DEFAULT_TOKENS_PER_STEP_SAVED,
) -> dict[str, Any]:
    """Compute projected token, latency, and USD savings for a mined motif."""
    occ = max(0, int(occurrences))
    steps = max(0, int(step_count))
    saved_runs = max(0, occ - 1)

    if total_tokens > 0 and occ > 0:
        avg_tokens = float(total_tokens) / float(occ)
    else:
        avg_tokens = float(steps * max(0, int(tokens_per_step_saved)))
    tokens_saved = int(round(avg_tokens * saved_runs))

    avg_latency = (
        float(total_latency_ms) / float(occ)
        if (total_latency_ms > 0 and occ > 0)
        else 0.0
    )
    if avg_latency > 0.0:
        latency_saved_ms = round(
            max(0.0, (float(baseline_latency_ms) - avg_latency) * saved_runs), 2
        )
    else:
        latency_saved_ms = round(max(0.0, float(baseline_latency_ms) * saved_runs), 2)

    usd_saved = round((tokens_saved / 1000.0) * float(usd_per_1k_tokens), 6)
    return {
        "tokens_saved": tokens_saved,
        "latency_saved_ms": latency_saved_ms,
        "usd_saved": usd_saved,
        "pricing_basis": SAVINGS_PRICING_BASIS,
        "usd_per_1k_tokens": float(usd_per_1k_tokens),
        "baseline_latency_ms": float(baseline_latency_ms),
    }


# ---------------------------------------------------------------------------
# 5. 4-Gate Decision Receipts
# ---------------------------------------------------------------------------


def build_decision_receipts(
    *,
    action: str,
    receipt_id: str,
    before: Any,
    after: Any,
    changed: bool,
    ops_dir: Path | str | None = None,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    latency_ms: float = 0.0,
    provenance: str = PROVENANCE_LIVE,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build 4-gate-compliant DecisionContractV1/DecisionEffectV1 receipts and emit fail-open."""
    is_changed = bool(changed)
    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"smartscripts.{action}",
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if is_changed else "INVOKED",
        "provenance": str(provenance),
        "crash_count": 0,
        "behavioral_delta": {
            "changed": is_changed,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }

    ledger_emitted = False
    ledger_path_str: str | None = None

    resolved_ops: Path | None = None
    if ops_dir is not None:
        resolved_ops = Path(ops_dir)
    else:
        env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
        if env_ops:
            resolved_ops = Path(env_ops)

    if resolved_ops is not None:
        ledger_file = resolved_ops / LEDGER_FILENAME
        ledger_path_str = str(ledger_file)
        try:
            resolved_ops.mkdir(parents=True, exist_ok=True)
            emitted = record_organ_activation(
                ORGAN_ID,
                phase=str(action),
                invoked=True,
                effective=is_changed,
                latency_ms=float(latency_ms),
                tokens_saved_est=int(tokens_saved_est) if is_changed else 0,
                cost_usd_saved=float(cost_usd_saved) if is_changed else 0.0,
                detail=dict(detail) if detail else {},
                ops_dir=resolved_ops,
                provenance=provenance,
                decision_contract=decision_contract,
                decision_effect=decision_effect,
            )
            ledger_emitted = emitted is not None
        except OSError:
            ledger_emitted = False

    return {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
        "ledger_emitted": ledger_emitted,
        "ledger_path": ledger_path_str,
        "receipt_id": str(receipt_id),
    }


# ---------------------------------------------------------------------------
# 6. Session-Bounded N-Gram Motif Mining
# ---------------------------------------------------------------------------


def _merge_parameter_slots(
    slot_lists: Sequence[Sequence[ParameterSlotSpec]],
) -> tuple[ParameterSlotSpec, ...]:
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for seq in slot_lists:
        for slot in seq:
            key = (slot.name, slot.param_type)
            entry = by_key.get(key)
            if entry is None:
                entry = {
                    "name": slot.name,
                    "param_type": slot.param_type,
                    "pattern": slot.pattern,
                    "examples": [],
                }
                by_key[key] = entry
            for ex in slot.examples:
                if ex not in entry["examples"] and len(entry["examples"]) < 5:
                    entry["examples"].append(ex)

    return tuple(
        ParameterSlotSpec(
            name=entry["name"],
            param_type=entry["param_type"],
            pattern=entry["pattern"],
            examples=tuple(entry["examples"]),
        )
        for entry in by_key.values()
    )


def mine_wal_motifs(
    wal_path: Path | str,
    *,
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
    min_len: int = DEFAULT_MIN_LEN,
    max_len: int = DEFAULT_MAX_LEN,
    ops_dir: Path | str | None = None,
    usd_per_1k_tokens: float = DEFAULT_USD_PER_1K_TOKENS,
    baseline_latency_ms: float = DEFAULT_BASELINE_LATENCY_MS,
    emit_receipt: bool = True,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Mine repeated contiguous n-gram motifs strictly within session boundaries."""
    t0 = time.perf_counter_ns()
    if Path(wal_path).is_dir():
        events, stats = load_unified_wal_events(wal_path)
    else:
        events, stats = load_wal_events(wal_path)

    eff_min_occ = max(1, int(min_occurrences))
    eff_min_len = max(1, int(min_len))
    eff_max_len = max(eff_min_len, int(max_len))

    sessions: dict[str, list[NormalizedWalEvent]] = defaultdict(list)
    for ev in events:
        if ev.template:
            sessions[ev.session_id].append(ev)

    ngram_occurrences: dict[tuple[str, ...], list[tuple[NormalizedWalEvent, ...]]] = defaultdict(list)
    for session_events in sessions.values():
        n = len(session_events)
        for length in range(eff_min_len, min(eff_max_len, n) + 1):
            for idx in range(0, n - length + 1):
                window = tuple(session_events[idx : idx + length])
                sig_tuple = tuple(ev.template for ev in window)
                ngram_occurrences[sig_tuple].append(window)

    motifs: list[MinedMotif] = []
    for sig_tuple, windows in ngram_occurrences.items():
        occ = len(windows)
        if occ < eff_min_occ:
            continue

        signature = " -> ".join(sig_tuple)
        digest = _sha256_text(signature)
        motif_id = f"motif-{digest[:12]}"

        session_ids = tuple(sorted({ev.session_id for win in windows for ev in win}))
        merged_slots = _merge_parameter_slots(
            [ev.slots for win in windows for ev in win]
        )

        # Inspect BOTH normalized templates and raw commands so nothing evades safety gates.
        all_texts: list[str] = list(sig_tuple)
        all_tools: list[str] = []
        all_exits: list[int | None] = []
        total_tokens = 0
        total_latency_ms = 0.0
        for win in windows:
            for ev in win:
                all_texts.append(ev.raw_command)
                all_tools.append(ev.tool_name)
                all_exits.append(ev.exit_code)
                total_tokens += ev.tokens
                total_latency_ms += ev.latency_ms

        effects = classify_bucket_a_effects(
            all_texts,
            tool_names=all_tools,
            exit_codes=all_exits,
        )
        savings = compute_savings(
            occ,
            len(sig_tuple),
            total_tokens=total_tokens,
            total_latency_ms=total_latency_ms,
            usd_per_1k_tokens=usd_per_1k_tokens,
            baseline_latency_ms=baseline_latency_ms,
        )

        motifs.append(
            MinedMotif(
                motif_id=motif_id,
                signature=signature,
                steps=sig_tuple,
                occurrences=occ,
                session_ids=session_ids,
                parameter_slots=merged_slots,
                effects=effects,
                tokens_saved=savings["tokens_saved"],
                latency_saved_ms=savings["latency_saved_ms"],
                usd_saved=savings["usd_saved"],
                digest_sha256=digest,
            )
        )

    motifs.sort(key=lambda m: (-m.occurrences, -len(m.steps), m.motif_id))
    admitted = [m for m in motifs if m.effects.admitted]
    rejected = [m for m in motifs if not m.effects.admitted]

    total_tokens_saved = sum(m.tokens_saved for m in admitted)
    total_latency_saved_ms = round(sum(m.latency_saved_ms for m in admitted), 2)
    total_usd_saved = round(sum(m.usd_saved for m in admitted), 6)

    elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    receipt_id = f"wal-mine-{_sha256_text(f'{wal_path}:{len(events)}:{len(motifs)}')[:12]}"

    if emit_receipt:
        receipt_bundle = build_decision_receipts(
            action="mine_wal_motifs",
            receipt_id=receipt_id,
            before={"events_loaded": stats["loaded_events"], "motifs_total": 0},
            after={
                "motifs_total": len(motifs),
                "admitted_count": len(admitted),
                "rejected_count": len(rejected),
            },
            changed=len(motifs) > 0,
            ops_dir=ops_dir,
            tokens_saved_est=total_tokens_saved,
            cost_usd_saved=total_usd_saved,
            latency_ms=elapsed_ms,
            provenance=provenance,
            detail={
                "wal_path": str(wal_path),
                "admitted_count": len(admitted),
                "rejected_count": len(rejected),
            },
        )
    else:
        receipt_bundle = build_decision_receipts(
            action="mine_wal_motifs",
            receipt_id=receipt_id,
            before={"events_loaded": stats["loaded_events"], "motifs_total": 0},
            after={
                "motifs_total": len(motifs),
                "admitted_count": len(admitted),
                "rejected_count": len(rejected),
            },
            changed=len(motifs) > 0,
            ops_dir=None,
            tokens_saved_est=total_tokens_saved,
            cost_usd_saved=total_usd_saved,
            latency_ms=elapsed_ms,
            provenance=provenance,
        )

    return {
        "ok": True,
        "wal_path": str(wal_path),
        "events_loaded": stats["loaded_events"],
        "malformed_lines": stats["malformed_lines"],
        "sessions_count": len(sessions),
        "min_occurrences": eff_min_occ,
        "min_len": eff_min_len,
        "max_len": eff_max_len,
        "motifs_total": len(motifs),
        "admitted_count": len(admitted),
        "rejected_count": len(rejected),
        "admitted_motifs": [m.to_dict() for m in admitted],
        "rejected_motifs": [m.to_dict() for m in rejected],
        "motifs": [m.to_dict() for m in motifs],
        "total_tokens_saved": total_tokens_saved,
        "total_latency_saved_ms": total_latency_saved_ms,
        "total_usd_saved": total_usd_saved,
        "pricing_basis": SAVINGS_PRICING_BASIS,
        "decision_contract": receipt_bundle["decision_contract"],
        "decision_effect": receipt_bundle["decision_effect"],
        "ledger_emitted": receipt_bundle["ledger_emitted"],
        "ledger_path": receipt_bundle["ledger_path"],
        "elapsed_ms": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# 7. Native Binary Resolution
# ---------------------------------------------------------------------------


def resolve_native_smartscripts_binary(
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Resolve ``fractalpus-native`` binary and diagnostic Blood compiler info."""
    env_override = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    native_path: str | None = None
    source: str | None = None

    if env_override:
        cand = Path(env_override)
        if cand.is_file():
            native_path = str(cand.resolve())
            source = "env:FRACTALPUS_NATIVE_BIN"
        else:
            found = shutil.which(env_override)
            if found:
                native_path = str(Path(found).resolve())
                source = "env:FRACTALPUS_NATIVE_BIN"
    if native_path is None:
        found = shutil.which("fractalpus-native")
        if found:
            native_path = str(Path(found).resolve())
            source = "path:fractalpus-native"

    blood_compiler: str | None = None
    blood_error: str | None = None
    try:
        blood_bin = resolve_blood_binary(Path(repo_root or "."))
        blood_compiler = str(blood_bin) if blood_bin is not None else None
    except Exception as exc:
        blood_error = str(exc)

    return {
        "available": native_path is not None,
        "binary_path": native_path,
        "source": source,
        "blood_compiler": blood_compiler,
        "blood_error": blood_error,
    }


# ---------------------------------------------------------------------------
# 8. Core Stack & Fleet Pack Parity Verification
# ---------------------------------------------------------------------------


def _load_pack_registries() -> tuple[dict[str, Any], dict[str, str], Any]:
    stack_specs: dict[str, Any] = {}
    stack_to_skill: dict[str, str] = {}
    fleet_getter: Any = None
    try:
        from fractalpus.smartscripts import stack_packs

        stack_specs = dict(getattr(stack_packs, "STACK_PACK_SPECS", {}))
        stack_to_skill = dict(getattr(stack_packs, "STACK_TO_PACK_SKILL_ID", {}))
    except Exception:
        pass
    try:
        from fractalpus.smartscripts import fleet_ops

        fleet_getter = getattr(fleet_ops, "get_fleet_spec", None)
    except Exception:
        pass
    return stack_specs, stack_to_skill, fleet_getter


def _probe_native_packs(
    binary_path: str, timeout_s: float
) -> tuple[bool, set[str], str]:
    """Attempt ``fractalpus-native smartscripts packs list`` with shell=False."""
    argv = [binary_path, "smartscripts", "packs", "list"]
    kwargs = windows_silent_subprocess_kwargs()
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            **kwargs,
        )
    except subprocess.TimeoutExpired:
        return False, set(), "timeout"
    except OSError as exc:
        return False, set(), f"os_error:{exc}"

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return False, set(), f"exit_{proc.returncode}:{detail[:120]}"

    raw = (proc.stdout or "").strip()
    if not raw:
        return False, set(), "empty_stdout"
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return False, set(), f"invalid_json:{exc}"

    names: set[str] = set()
    if isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                names.add(item.strip())
            elif isinstance(item, dict):
                for key in ("skill_id", "name", "pack_name", "id"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        names.add(val.strip())
    elif isinstance(data, dict):
        packs_list = data.get("packs") or data.get("items") or data.get("skills")
        if isinstance(packs_list, list):
            for item in packs_list:
                if isinstance(item, str):
                    names.add(item.strip())
                elif isinstance(item, dict):
                    for key in ("skill_id", "name", "pack_name", "id"):
                        val = item.get(key)
                        if isinstance(val, str) and val.strip():
                            names.add(val.strip())
        elif data.get("ok") is False:
            return False, set(), "semantic_error_envelope"
    else:
        return False, set(), "unexpected_json_type"

    return True, names, "ok"


def _build_pack_entry(
    *,
    pack_name: str,
    pack_kind: str,
    skill_id: str,
    present: bool,
    source: str,
    step_texts: Sequence[str],
    default_needs: Sequence[str] = ("fs:read", "proc:exec_local"),
    default_fails: Sequence[str] = ("nonzero_exit",),
    native_checked: bool,
    native_names: set[str],
) -> PackParityEntry:
    if not present:
        digest = _sha256_text(f"{pack_kind}:{pack_name}:{skill_id}:missing")
        return PackParityEntry(
            pack_name=pack_name,
            pack_kind=pack_kind,
            skill_id=skill_id,
            present=False,
            source="missing",
            needs=(),
            fails=(),
            bucket=BUCKET_B_REJECTED,
            admitted=False,
            rejection_reasons=("pack_missing",),
            digest_sha256=digest,
            native_checked=native_checked,
            parity_verified=False,
        )

    effects = classify_bucket_a_effects(step_texts)
    needs = tuple(sorted(set(effects.needs) | set(default_needs)))
    fails = tuple(sorted(set(effects.fails) | set(default_fails)))
    digest_payload = json.dumps(
        {
            "pack_kind": pack_kind,
            "pack_name": pack_name,
            "skill_id": skill_id,
            "source": source,
            "needs": list(needs),
            "fails": list(fails),
            "bucket": effects.bucket,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = _sha256_text(digest_payload)

    native_match = True
    if native_checked and native_names:
        native_match = skill_id in native_names or pack_name in native_names
    parity_verified = bool(present and effects.admitted and native_match)
    return PackParityEntry(
        pack_name=pack_name,
        pack_kind=pack_kind,
        skill_id=skill_id,
        present=True,
        source=source,
        needs=needs,
        fails=fails,
        bucket=effects.bucket,
        admitted=effects.admitted,
        rejection_reasons=effects.rejection_reasons,
        digest_sha256=digest,
        native_checked=native_checked,
        parity_verified=parity_verified,
    )


def verify_pack_parity(
    *,
    repo_root: Path | str | None = None,
    stacks: Sequence[str] | None = None,
    fleet_packs: Sequence[str] | None = None,
    ops_dir: Path | str | None = None,
    timeout_s: float = 10.0,
    emit_receipt: bool = True,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Audit core stack & fleet pack specs for Bucket-A parity and deterministic digests."""
    t0 = time.perf_counter_ns()
    resolved_root = Path(repo_root or ".").resolve()
    target_stacks = tuple(stacks) if stacks is not None else CORE_STACK_NAMES
    target_fleet = tuple(fleet_packs) if fleet_packs is not None else FLEET_PACK_NAMES

    native_info = resolve_native_smartscripts_binary(resolved_root)
    native_checked = False
    native_names: set[str] = set()
    native_fallback_reason: str | None = None
    execution_backend = "python-parity-fallback"

    if native_info["available"] and native_info["binary_path"]:
        ok_native, found_names, reason = _probe_native_packs(
            native_info["binary_path"], timeout_s=timeout_s
        )
        if ok_native:
            native_checked = True
            native_names = found_names
            execution_backend = "fractalpus-native"
        else:
            native_fallback_reason = reason
    else:
        native_fallback_reason = "native_binary_not_found"

    stack_specs, stack_to_skill, fleet_getter = _load_pack_registries()
    entries: list[PackParityEntry] = []

    for stack_name in target_stacks:
        key = _STACK_NAME_TO_KEY.get(stack_name, stack_name)
        skill_id = stack_to_skill.get(key) or stack_to_skill.get(stack_name) or ""
        if skill_id and skill_id in stack_specs:
            spec = stack_specs[skill_id]
            step_texts = [
                f"{getattr(spec, 'workflow_name', '')} {getattr(spec, 'description', '')}".strip()
            ]
            entries.append(
                _build_pack_entry(
                    pack_name=stack_name,
                    pack_kind="stack",
                    skill_id=skill_id,
                    present=True,
                    source="stack_packs.STACK_PACK_SPECS",
                    step_texts=step_texts,
                    default_needs=("fs:read", "proc:exec_local"),
                    default_fails=("nonzero_exit",),
                    native_checked=native_checked,
                    native_names=native_names,
                )
            )
        elif stack_name in _BUILTIN_PACK_SPECS and _BUILTIN_PACK_SPECS[stack_name]["pack_kind"] == "stack":
            builtin = _BUILTIN_PACK_SPECS[stack_name]
            entries.append(
                _build_pack_entry(
                    pack_name=stack_name,
                    pack_kind="stack",
                    skill_id=builtin["skill_id"],
                    present=True,
                    source="builtin_parity_spec",
                    step_texts=[builtin["description"]],
                    default_needs=builtin["needs"],
                    default_fails=builtin["fails"],
                    native_checked=native_checked,
                    native_names=native_names,
                )
            )
        else:
            entries.append(
                _build_pack_entry(
                    pack_name=stack_name,
                    pack_kind="stack",
                    skill_id=skill_id or f"stack-{stack_name}-verify",
                    present=False,
                    source="missing",
                    step_texts=(),
                    native_checked=native_checked,
                    native_names=native_names,
                )
            )

    for pack_name in target_fleet:
        fleet_spec = None
        if callable(fleet_getter):
            try:
                fleet_spec = fleet_getter(pack_name)
            except (KeyError, ValueError):
                fleet_spec = None

        if fleet_spec is not None:
            step_texts = [
                str(getattr(step, "action", ""))
                for step in getattr(fleet_spec, "steps", ())
            ]
            desc = str(getattr(fleet_spec, "description", ""))
            if desc:
                step_texts.append(desc)
            entries.append(
                _build_pack_entry(
                    pack_name=pack_name,
                    pack_kind="fleet",
                    skill_id=str(getattr(fleet_spec, "skill_id", pack_name)),
                    present=True,
                    source="fleet_ops.FLEET_SKILL_IDS",
                    step_texts=step_texts,
                    default_needs=("fs:read", "git:read", "proc:exec_local"),
                    default_fails=("nonzero_exit",),
                    native_checked=native_checked,
                    native_names=native_names,
                )
            )
        elif pack_name in _BUILTIN_PACK_SPECS and _BUILTIN_PACK_SPECS[pack_name]["pack_kind"] == "fleet":
            builtin = _BUILTIN_PACK_SPECS[pack_name]
            entries.append(
                _build_pack_entry(
                    pack_name=pack_name,
                    pack_kind="fleet",
                    skill_id=builtin["skill_id"],
                    present=True,
                    source="builtin_parity_spec",
                    step_texts=[builtin["description"]],
                    default_needs=builtin["needs"],
                    default_fails=builtin["fails"],
                    native_checked=native_checked,
                    native_names=native_names,
                )
            )
        else:
            entries.append(
                _build_pack_entry(
                    pack_name=pack_name,
                    pack_kind="fleet",
                    skill_id=pack_name,
                    present=False,
                    source="missing",
                    step_texts=(),
                    native_checked=native_checked,
                    native_names=native_names,
                )
            )

    failed_packs = [e.to_dict() for e in entries if not e.parity_verified]
    parity_verified = len(entries) > 0 and len(failed_packs) == 0
    overall_digest = _sha256_text(
        json.dumps([e.digest_sha256 for e in entries], separators=(",", ":"))
    )
    elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)

    receipt_id = f"pack-parity-{overall_digest[:12]}"
    receipt_bundle = build_decision_receipts(
        action="verify_pack_parity",
        receipt_id=receipt_id,
        before={"packs_checked": 0, "parity_verified": False},
        after={
            "packs_checked": len(entries),
            "failed_count": len(failed_packs),
            "parity_verified": parity_verified,
            "execution_backend": execution_backend,
        },
        changed=parity_verified,
        ops_dir=ops_dir if emit_receipt else None,
        tokens_saved_est=0,
        cost_usd_saved=0.0,
        latency_ms=elapsed_ms,
        provenance=provenance,
        detail={
            "execution_backend": execution_backend,
            "native_fallback_reason": native_fallback_reason,
            "failed_count": len(failed_packs),
        },
    )

    return {
        "ok": parity_verified,
        "execution_backend": execution_backend,
        "native_binary": native_info["binary_path"],
        "native_fallback_reason": native_fallback_reason,
        "blood_compiler": native_info["blood_compiler"],
        "parity_verified": parity_verified,
        "repo_root": str(resolved_root),
        "core_stacks_checked": list(target_stacks),
        "fleet_packs_checked": list(target_fleet),
        "packs": [e.to_dict() for e in entries],
        "failed_packs": failed_packs,
        "digest_sha256": overall_digest,
        "decision_contract": receipt_bundle["decision_contract"],
        "decision_effect": receipt_bundle["decision_effect"],
        "ledger_emitted": receipt_bundle["ledger_emitted"],
        "ledger_path": receipt_bundle["ledger_path"],
        "elapsed_ms": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# 9. Combined ROI Report
# ---------------------------------------------------------------------------


def _summarize_ledger_jsonl(
    ledger_file: Path,
    *,
    usd_per_1k_tokens: float,
) -> dict[str, Any]:
    events_read = 0
    malformed_lines = 0
    effective_events = 0
    tokens_saved = 0
    latency_saved_ms = 0.0
    usd_saved = 0.0

    if not ledger_file.is_file():
        return {
            "exists": False,
            "ledger_path": str(ledger_file),
            "events_read": 0,
            "malformed_lines": 0,
            "effective_events": 0,
            "tokens_saved": 0,
            "latency_saved_ms": 0.0,
            "usd_saved": 0.0,
        }

    with open(ledger_file, encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except ValueError:
                malformed_lines += 1
                continue
            if not isinstance(rec, dict):
                malformed_lines += 1
                continue
            events_read += 1

            state = str(rec.get("state") or rec.get("event_type") or "").strip().lower()
            if state != "effective":
                continue
            effective_events += 1
            detail = rec.get("detail") if isinstance(rec.get("detail"), Mapping) else {}

            tok = max(
                0,
                _safe_int(
                    rec.get("tokens_saved_est", detail.get("tokens_saved", 0)),
                    0,
                ),
            )
            ms = max(
                0.0,
                _safe_float(
                    detail.get("ms_saved", detail.get("latency_saved_ms", 0.0)),
                    0.0,
                ),
            )
            usd = max(
                0.0,
                _safe_float(
                    rec.get("cost_usd_saved", detail.get("usd_saved", 0.0)),
                    0.0,
                ),
            )
            if usd == 0.0 and tok > 0:
                usd = (tok / 1000.0) * float(usd_per_1k_tokens)

            tokens_saved += tok
            latency_saved_ms += ms
            usd_saved += usd

    return {
        "exists": True,
        "ledger_path": str(ledger_file),
        "events_read": events_read,
        "malformed_lines": malformed_lines,
        "effective_events": effective_events,
        "tokens_saved": tokens_saved,
        "latency_saved_ms": round(latency_saved_ms, 2),
        "usd_saved": round(usd_saved, 6),
    }


def build_roi_report(
    *,
    wal_path: Path | str | None = None,
    ledger_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
    min_len: int = DEFAULT_MIN_LEN,
    max_len: int = DEFAULT_MAX_LEN,
    usd_per_1k_tokens: float = DEFAULT_USD_PER_1K_TOKENS,
    baseline_latency_ms: float = DEFAULT_BASELINE_LATENCY_MS,
    emit_receipt: bool = True,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Combine WAL projected motif savings with realized capability ledger savings."""
    t0 = time.perf_counter_ns()

    wal_summary: dict[str, Any] = {
        "provided": wal_path is not None,
        "exists": False,
        "wal_path": str(wal_path) if wal_path is not None else None,
        "motifs_total": 0,
        "admitted_count": 0,
        "rejected_count": 0,
        "projected_tokens_saved": 0,
        "projected_latency_saved_ms": 0.0,
        "projected_usd_saved": 0.0,
    }
    if wal_path is not None and Path(wal_path).is_file():
        mined = mine_wal_motifs(
            wal_path,
            min_occurrences=min_occurrences,
            min_len=min_len,
            max_len=max_len,
            ops_dir=None,
            usd_per_1k_tokens=usd_per_1k_tokens,
            baseline_latency_ms=baseline_latency_ms,
            emit_receipt=False,
            provenance=provenance,
        )
        wal_summary = {
            "provided": True,
            "exists": True,
            "wal_path": str(wal_path),
            "motifs_total": mined["motifs_total"],
            "admitted_count": mined["admitted_count"],
            "rejected_count": mined["rejected_count"],
            "projected_tokens_saved": mined["total_tokens_saved"],
            "projected_latency_saved_ms": mined["total_latency_saved_ms"],
            "projected_usd_saved": mined["total_usd_saved"],
        }

    resolved_ledger: Path | None = None
    if ledger_path is not None:
        resolved_ledger = Path(ledger_path)
    elif ops_dir is not None:
        resolved_ledger = Path(ops_dir) / LEDGER_FILENAME

    if resolved_ledger is not None:
        ledger_summary = _summarize_ledger_jsonl(
            resolved_ledger, usd_per_1k_tokens=usd_per_1k_tokens
        )
    else:
        ledger_summary = {
            "exists": False,
            "ledger_path": None,
            "events_read": 0,
            "malformed_lines": 0,
            "effective_events": 0,
            "tokens_saved": 0,
            "latency_saved_ms": 0.0,
            "usd_saved": 0.0,
        }

    total_tokens_saved = (
        wal_summary["projected_tokens_saved"] + ledger_summary["tokens_saved"]
    )
    total_latency_saved_ms = round(
        wal_summary["projected_latency_saved_ms"] + ledger_summary["latency_saved_ms"],
        2,
    )
    total_usd_saved = round(
        wal_summary["projected_usd_saved"] + ledger_summary["usd_saved"], 6
    )

    elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    receipt_id = f"roi-report-{_sha256_text(f'{wal_path}:{resolved_ledger}:{total_tokens_saved}')[:12]}"
    changed = (wal_summary["admitted_count"] > 0) or (
        ledger_summary["effective_events"] > 0
    )

    receipt_bundle = build_decision_receipts(
        action="build_roi_report",
        receipt_id=receipt_id,
        before={"projected_tokens_saved": 0, "realized_tokens_saved": 0},
        after={
            "projected_tokens_saved": wal_summary["projected_tokens_saved"],
            "realized_tokens_saved": ledger_summary["tokens_saved"],
            "total_usd_saved": total_usd_saved,
        },
        changed=changed,
        ops_dir=ops_dir if emit_receipt else None,
        tokens_saved_est=total_tokens_saved,
        cost_usd_saved=total_usd_saved,
        latency_ms=elapsed_ms,
        provenance=provenance,
    )

    return {
        "ok": True,
        "pricing_basis": SAVINGS_PRICING_BASIS,
        "usd_per_1k_tokens": float(usd_per_1k_tokens),
        "baseline_latency_ms": float(baseline_latency_ms),
        "wal": wal_summary,
        "ledger": ledger_summary,
        "projected_tokens_saved": wal_summary["projected_tokens_saved"],
        "projected_latency_saved_ms": wal_summary["projected_latency_saved_ms"],
        "projected_usd_saved": wal_summary["projected_usd_saved"],
        "realized_tokens_saved": ledger_summary["tokens_saved"],
        "realized_latency_saved_ms": ledger_summary["latency_saved_ms"],
        "realized_usd_saved": ledger_summary["usd_saved"],
        "total_tokens_saved": total_tokens_saved,
        "total_latency_saved_ms": total_latency_saved_ms,
        "total_usd_saved": total_usd_saved,
        "decision_contract": receipt_bundle["decision_contract"],
        "decision_effect": receipt_bundle["decision_effect"],
        "ledger_emitted": receipt_bundle["ledger_emitted"],
        "ledger_path": receipt_bundle["ledger_path"],
        "elapsed_ms": elapsed_ms,
    }


def fingerprint_motifs_batch(motifs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Delegate motif sequence fingerprinting/grouping to ``motif_hash_s0``."""
    return _fingerprint_motif_batch({"motifs": list(motifs)})
