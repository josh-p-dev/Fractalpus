"""Anti-AdHoc SmartScript & CLI Organ Interceptor Engine.

Pure Python 3.10+ stdlib ``<2ms`` shell command interceptor that redirects
brittle ad-hoc shell/Python/PowerShell quote-soup to healthy compiled
SmartScripts or canonical Fractalpus CLI/MCP organs.

Design invariants:
- Pure Python 3.10+ stdlib ONLY (zero subprocesses, zero heavy imports).
- Stat-mtime cached SmartScript health index and ``.ops/fractalpus.json`` mode
  resolution.
- Strictly fail-open: missing/disabled/degraded SmartScripts, explicit bypass
  flags/env/payload, or any internal exception always allow execution.
- Zero disk writes on normal non-matching allowed commands.
- Atomic single-line JSONL accounting to ``.ops/capability_ledger.jsonl`` with
  built-in secret redaction.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

try:
    from fractalpus.smartscripts.auto_composer_packs import (
        CURATED_PORTAL_PACK_IDS,
        get_curated_portal_pack,
        match_curated_portal_for_command,
        validate_curated_portal_packs,
    )
except ImportError:  # pragma: no cover - sibling module may land concurrently
    CURATED_PORTAL_PACK_IDS: tuple[str, ...] = ()

    def get_curated_portal_pack(_pack_id: str) -> Any:
        return None

    def match_curated_portal_for_command(_command: str) -> Any:
        return None

    def validate_curated_portal_packs(
        repo_root: Path | str | None = None,
    ) -> dict[str, Any]:
        return {"valid": False, "reason": "auto_composer_packs_unavailable", "packs": {}}

__all__ = [
    "VALID_MODES",
    "SmartScriptHealth",
    "SmartScriptHealthCache",
    "InterceptionRule",
    "InterceptionDecision",
    "clear_health_cache",
    "get_smartscript_health",
    "strip_quoted_message_args",
    "build_interception_decision_receipt",
    "evaluate_shell_command",
    "suggest_smartscript_for_command",
    "distill_intercepted_trajectories",
    "INTERCEPTION_RULES",
    "CURATED_PORTAL_PACK_IDS",
    "get_curated_portal_pack",
    "match_curated_portal_for_command",
    "validate_curated_portal_packs",
]

VALID_MODES: frozenset[str] = frozenset({"enforce", "advisory", "off"})
_HEALTHY_STATES: frozenset[str] = frozenset({"healthy", "ok"})
_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"), "REDACTED"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"), "REDACTED"),
    (re.compile(r"\bghp_[A-Za-z0-9]{16,}"), "REDACTED"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "REDACTED"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"), "REDACTED"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(AWS_SECRET(?:_ACCESS_KEY)?\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b((?:[A-Z0-9_]*_)?(?:TOKEN|KEY|SECRET|PASS(?:WORD)?|API_?KEY)\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:token|key|secret|password|passwd|auth|authorization|api_key|apikey|access_key|aws_secret)$"
)


def _redact_text(text: str) -> str:
    if not text:
        return text
    result = text
    for pat, repl in _SECRET_PATTERNS:
        result = pat.sub(repl, result)
    return result


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) and isinstance(v, str) and v:
                out[k] = "REDACTED"
            else:
                out[k] = _redact_obj(v)
        return out
    if isinstance(obj, list):
        return [_redact_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_obj(item) for item in obj)
    return obj


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _atomic_append_jsonl(path: Path, payload: dict[str, Any]) -> bool:
    """Try the lock once. A busy ledger must never stall command evaluation."""
    line_bytes = (
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str) + "\n"
    ).encode("utf-8")
    try:
        # Read access and creation checks are expensive on Windows. Only
        # request creation on first use, and append the row in one write.
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, flags | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                return os.write(fd, line_bytes) == len(line_bytes)
            finally:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    except OSError:
        return False


def _emit_self_heal_ticket(
    ops_dir: Path,
    rule: InterceptionRule,
    command: str,
    reason: str,
    replacement_command: str | None = None,
) -> bool:
    """Append a redacted self-heal ticket when `--raw-adhoc-reason` bypasses a redirect."""
    ticket: dict[str, Any] = {
        "schema_version": "1.0",
        "ticket_id": uuid.uuid4().hex,
        "created_utc": _utc_now_iso(),
        "status": "open",
        "source": "adhoc_interceptor",
        "rule_id": rule.rule_id,
        "target_id": rule.target_id,
        "target_kind": rule.kind,
        "replacement_command": replacement_command or rule.replacement_command,
        "reason": _redact_text(reason.strip())[:500],
        "command_sha256": _sha256_text(command),
    }
    return _atomic_append_jsonl(
        ops_dir / "smartscripts" / "self_heal_tickets.jsonl",
        _redact_obj(ticket),
    )


def _emit_ledger_event(
    ops_dir: Path,
    detail: dict[str, Any],
    *,
    event_id: str | None = None,
    timestamp_utc: str | None = None,
    provenance: str | None = None,
    pre_redacted: bool = False,
) -> None:
    """Persist an interception ledger row aligned with its decision receipt."""
    if isinstance(provenance, str) and provenance.strip():
        eff_provenance = provenance.strip()
    else:
        de = detail.get("decision_effect")
        de_prov = de.get("provenance") if isinstance(de, Mapping) else None
        eff_provenance = de_prov.strip() if isinstance(de_prov, str) and de_prov.strip() else "dry_run"
    record: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": timestamp_utc or _utc_now_iso(),
        "event_id": event_id or uuid.uuid4().hex,
        "execution_id": "",
        "parent_event_id": None,
        "capability_id": "smartscript_adhoc_interceptor",
        "kind": "guard",
        "state": "invoked",
        "provenance": eff_provenance,
        "detail": detail if pre_redacted else _redact_obj(detail),
    }
    _atomic_append_jsonl(ops_dir / "capability_ledger.jsonl", record)


_NON_LIVE_RECEIPT_FLAGS: tuple[str, ...] = (
    "dry_run",
    "fixture",
    "synthetic_test",
    "estimated",
    "self_certified",
    "certified_by_producer",
    "producer_self_certified",
    "producer_only",
)
_PLACEHOLDER_CERTIFIERS: frozenset[str] = frozenset(
    {"none", "n/a", "na", "null", "unknown", "self", "producer", "tbd"}
)


def build_interception_decision_receipt(
    *,
    action: str,
    rule_id: str | None = None,
    target_id: str | None = None,
    replacement_command: str | None = None,
    bypass_reason: str | None = None,
    latency_ms: float = 0.0,
    event_id: str | None = None,
    mode: str = "enforce",
    estimated_usd_saved: float = 0.0,
    estimated_tokens_saved: int = 0,
    estimated_ms_saved: int = 0,
    measured_saved_ms: float | None = None,
    producer_id: str = "smartscript_adhoc_interceptor",
    identified_consumer: str = "hooks.guards.smartscript_adhoc_guard",
    activation_mechanism: str = "hooks/guards/smartscript_adhoc_guard.py",
    consumer_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build honest ``DecisionContractV1`` + ``DecisionEffectV1`` receipts for an interception."""
    eid = event_id or uuid.uuid4().hex
    valid_consumer_receipt = False
    certifier = ""
    if isinstance(consumer_receipt, Mapping):
        certifier = str(
            consumer_receipt.get("certified_by")
            or consumer_receipt.get("consumer_id")
            or ""
        ).strip()
        valid_consumer_receipt = (
            consumer_receipt.get("changed") is True
            and str(consumer_receipt.get("provenance") or "").strip() == "live_execution"
            and not any(consumer_receipt.get(flag) for flag in _NON_LIVE_RECEIPT_FLAGS)
            and bool(certifier)
            and certifier.lower() not in _PLACEHOLDER_CERTIFIERS
            and certifier != producer_id
        )

    confirmed = (
        action in ("deny", "advisory")
        and bypass_reason is None
        and valid_consumer_receipt
    )
    if confirmed and isinstance(consumer_receipt, Mapping):
        provenance = "live_execution"
        claimed_state = "EFFECTIVE" if action == "deny" else "CONSUMED"
        behavioral_delta: dict[str, Any] = {
            "changed": True,
            "before": _redact_text(str(consumer_receipt.get("before") or "ad_hoc_shell")),
            "after": _redact_text(
                str(consumer_receipt.get("after") or replacement_command or target_id or "redirected")
            ),
            "rule_id": rule_id,
            "receipt_id": str(consumer_receipt.get("receipt_id") or eid),
            "certified_by": certifier,
            "provenance": "live_execution",
        }
    else:
        provenance = "dry_run"
        claimed_state = "INVOKED"
        if action in ("deny", "advisory") and bypass_reason is None:
            behavioral_delta = {
                "changed": False,
                "before": "ad_hoc_shell",
                "proposed_after": _redact_text(replacement_command or target_id or "redirected"),
                "awaiting_consumer_confirmation": True,
                "rule_id": rule_id,
                "receipt_id": eid,
            }
        else:
            behavioral_delta = {
                "changed": False,
                "before": "ad_hoc_shell",
                "after": "ad_hoc_shell",
                "rule_id": rule_id,
                "receipt_id": eid,
            }

    measured_benefit: dict[str, float] = {"latency_ms": float(latency_ms)}
    if measured_saved_ms is not None:
        measured_benefit["saved_ms"] = float(measured_saved_ms)

    estimated_savings: dict[str, Any] = {
        "estimated": True,
        "estimated_usd_saved": float(estimated_usd_saved),
        "estimated_tokens_saved": int(estimated_tokens_saved),
        "estimated_ms_saved": int(estimated_ms_saved),
    }

    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": producer_id,
        "identified_consumer": identified_consumer,
        "activation_mechanism": activation_mechanism,
        "activation_mode": "default_on",
        "default_on": True,
        "provenance": provenance,
        "mode": mode,
        "rule_id": rule_id,
        "target_id": target_id,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": producer_id,
        "identified_consumer": identified_consumer,
        "activation_mechanism": activation_mechanism,
        "activation_mode": "default_on",
        "default_on": True,
        "provenance": provenance,
        "invoked": True,
        "claimed_state": claimed_state,
        "behavioral_delta": behavioral_delta,
        "measured_benefit": measured_benefit,
        "estimated_savings": estimated_savings,
        "timestamp_utc": _utc_now_iso(),
        "event_id": eid,
    }
    return {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


# ---------------------------------------------------------------------------
# 1. SmartScript Health Index with Stat-Mtime Cache
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SmartScriptHealth:
    skill_id: str
    active_version: int | None
    enabled: bool
    degraded: bool
    rollback_disabled: bool
    health_state: str
    is_healthy: bool
    reason: str


_VERSION_NUM_RE = re.compile(r"^v?([1-9]\d*)$")


def _parse_version_num(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        m = _VERSION_NUM_RE.match(raw.strip())
        if m:
            return int(m.group(1))
    return None


class SmartScriptHealthCache:
    """Stat-mtime cached reader for SmartScript health and interceptor config."""

    def __init__(self) -> None:
        # Maps resolved path str -> ((mtime_ns, size), parsed_json_or_None)
        self._json_cache: dict[str, tuple[tuple[int, int], Any]] = {}

    def clear(self) -> None:
        self._json_cache.clear()

    def _read_json_cached(self, path: Path) -> tuple[bool, Any]:
        """Return ``(exists_and_valid, parsed_data)`` using ``(path, mtime_ns, size)``."""
        try:
            st = os.stat(path)
        except OSError:
            self._json_cache.pop(str(path), None)
            return False, None

        key = str(path)
        sig = (st.st_mtime_ns, st.st_size)
        cached = self._json_cache.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1] is not None, cached[1]

        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            self._json_cache[key] = (sig, None)
            return False, None

        self._json_cache[key] = (sig, data)
        return True, data

    def get_mode_from_config(self, ops_dir: Path | str) -> str | None:
        """Read ``smartscripts.adhoc_interceptor.mode`` from ``<ops_dir>/fractalpus.json``."""
        cfg_path = Path(ops_dir) / "fractalpus.json"
        ok, data = self._read_json_cached(cfg_path)
        if not ok or not isinstance(data, dict):
            return None
        sm = data.get("smartscripts")
        if not isinstance(sm, dict):
            return None
        cfg = sm.get("adhoc_interceptor")
        if not isinstance(cfg, dict):
            return None
        mode = cfg.get("mode")
        if isinstance(mode, str):
            norm = mode.strip().lower()
            if norm in VALID_MODES:
                return norm
        return None

    def get_health(self, skill_id: str, ops_dir: Path | str) -> SmartScriptHealth:
        """Verify SmartScript health against capability_index.json, active.json, and manifest."""
        sm_dir = Path(ops_dir) / "smartscripts"
        index_path = sm_dir / "capability_index.json"
        ok_idx, idx_data = self._read_json_cached(index_path)
        if not ok_idx or not isinstance(idx_data, dict):
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=None,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing",
                is_healthy=False,
                reason="capability_index.json missing or invalid",
            )

        skills = idx_data.get("skills")
        if not isinstance(skills, list):
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=None,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing",
                is_healthy=False,
                reason="capability_index.json skills list missing or invalid",
            )

        idx_entry: dict[str, Any] | None = None
        for item in skills:
            if isinstance(item, dict) and item.get("skill_id") == skill_id:
                idx_entry = item
                break

        if idx_entry is None:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=None,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing",
                is_healthy=False,
                reason=f"skill '{skill_id}' not found in capability_index.json",
            )

        idx_health_state = str(
            idx_entry.get("health_state") or idx_entry.get("health") or "unknown"
        ).strip().lower()
        idx_version_raw = idx_entry.get("active_version")
        idx_version = _parse_version_num(idx_version_raw)

        skill_dir = sm_dir / skill_id
        active_path = skill_dir / "active.json"
        ok_active, active_data = self._read_json_cached(active_path)
        if not ok_active or not isinstance(active_data, dict):
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=idx_version,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing_active",
                is_healthy=False,
                reason="active.json missing or invalid",
            )

        ver_raw = active_data.get("active_version", active_data.get("version"))
        active_version = _parse_version_num(ver_raw)
        if active_version is None:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=None,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="invalid_active",
                is_healthy=False,
                reason="active.json missing valid active_version",
            )

        if idx_version is not None and idx_version != active_version:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="version_mismatch",
                is_healthy=False,
                reason=f"active_version mismatch (index={idx_version}, active.json={active_version})",
            )

        manifest_path = skill_dir / f"v{active_version}.manifest.json"
        ok_manifest, manifest_data = self._read_json_cached(manifest_path)
        if not ok_manifest or not isinstance(manifest_data, dict):
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing_manifest",
                is_healthy=False,
                reason=f"v{active_version}.manifest.json missing or invalid",
            )

        enabled = manifest_data.get("enabled") is True
        degraded = manifest_data.get("degraded") is True
        rollback_disabled = manifest_data.get("rollback_disabled") is True
        manifest_health_raw = (
            manifest_data.get("health_state")
            if manifest_data.get("health_state") is not None
            else manifest_data.get("health")
        )
        manifest_health = (
            str(manifest_health_raw).strip().lower()
            if isinstance(manifest_health_raw, str) and manifest_health_raw.strip()
            else None
        )

        effective_health_state = manifest_health or idx_health_state

        if not enabled:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state=effective_health_state,
                is_healthy=False,
                reason="manifest enabled is not True",
            )
        if degraded:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state="degraded",
                is_healthy=False,
                reason="manifest degraded is True",
            )
        if rollback_disabled:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state="rollback_disabled",
                is_healthy=False,
                reason="manifest rollback_disabled is True",
            )
        if idx_health_state not in _HEALTHY_STATES:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state=idx_health_state,
                is_healthy=False,
                reason=f"capability_index health_state is '{idx_health_state}'",
            )
        if manifest_health is not None and manifest_health not in _HEALTHY_STATES:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state=manifest_health,
                is_healthy=False,
                reason=f"manifest health_state is '{manifest_health}'",
            )

        return SmartScriptHealth(
            skill_id=skill_id,
            active_version=active_version,
            enabled=True,
            degraded=False,
            rollback_disabled=False,
            health_state=effective_health_state,
            is_healthy=True,
            reason="healthy",
        )


_DEFAULT_HEALTH_CACHE = SmartScriptHealthCache()


def clear_health_cache() -> None:
    """Clear the module-level SmartScript health & config stat cache."""
    _DEFAULT_HEALTH_CACHE.clear()


def get_smartscript_health(skill_id: str, ops_dir: Path | str) -> SmartScriptHealth:
    """Return cached ``SmartScriptHealth`` for ``skill_id`` under ``ops_dir``."""
    return _DEFAULT_HEALTH_CACHE.get_health(skill_id, ops_dir)


# ---------------------------------------------------------------------------
# 2. Fast Pre-Filter & Pattern Helpers
# ---------------------------------------------------------------------------

# Strip quoted values for commit/PR/issue message flags so message text never
# triggers false positives.
_QUOTED_MSG_FLAG_RE = re.compile(
    r"""(?x)
    (?P<flag>(?:^|[\s;|&])(?:--message|--body|--title|--notes|--description|-m|-b|-t|-F))
    (?P<sep>\s*=\s*|\s+)
    (?P<val>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
    """
)


def strip_quoted_message_args(command: str) -> str:
    """Replace quoted commit/PR/issue message argument values with empty quotes."""
    return _QUOTED_MSG_FLAG_RE.sub(r'\g<flag>\g<sep>""', command)


# Bypass markers & self-healing escape hatch in command text.
_BYPASS_CMD_RE = re.compile(
    r"(?:--allow-adhoc\b|#\s*allow-adhoc\b|#\s*fractalpus:allow-adhoc\b)",
    re.IGNORECASE,
)
_RAW_ADHOC_REASON_RE = re.compile(
    r"""(?:^|[\s;|&])(?:#\s*)?--raw-adhoc-reason(?:\s*=\s*|\s+)(?:"((?:\\.|[^"\\])*)"|'([^']*)'|([^\s;|&]+))""",
    re.IGNORECASE,
)
_MERGE_PR_NUM_RE = re.compile(r"(?i)\bgh\s+pr\s+merge\s+(\d+)\b")
_WORKTREE_REMOVE_PATH_RE = re.compile(r"""(?i)\bgit\s+worktree\s+remove\s+(?:"([^"]+)"|'([^']+)'|([^\s;|&]+))""")
_INPUT_KV_PRESENT_RE = re.compile(r"--input\s+([A-Za-z_][A-Za-z0-9_]*)\s*=")
_INPUT_PR_RE = re.compile(
    r"(?:(?:^|[\s;|&])--pr(?:[-_]number)?(?:\s*=\s*|\s+)(\d+)\b|\bgh\s+pr\s+(?:merge|view|edit|diff|close|ready)\s+(\d+)\b)",
    re.IGNORECASE,
)
_INPUT_ISSUE_RE = re.compile(
    r"(?:(?:^|[\s;|&])--issue(?:[-_]number)?(?:\s*=\s*|\s+)(\d+)\b|\bgh\s+issue\s+(?:close|view|edit|comment)\s+(\d+)\b)",
    re.IGNORECASE,
)
_INPUT_WORKTREE_RE = re.compile(
    r"""(?:^|[\s;|&])--worktree(?:[-_]path)?(?:\s*=\s*|\s+)(?:"([^"]+)"|'([^']+)'|([^\s;|&]+))""",
    re.IGNORECASE,
)
_INPUT_REPO_ROOT_RE = re.compile(
    r"""(?:(?:^|[\s;|&])--repo(?:[-_]root)?(?:\s*=\s*|\s+)(?:"([^"]+)"|'([^']+)'|([^\s;|&]+))|\bgit\s+-C\s+(?:"([^"]+)"|'([^']+)'|([^\s;|&]+)))""",
    re.IGNORECASE,
)
_INPUT_DIFF_BASE_RE = re.compile(
    r"(?:(?:^|[\s;|&])--(?:diff[-_])?base(?:\s*=\s*|\s+)([A-Za-z0-9._:/-]+)|\bgit\s+diff\s+([A-Za-z0-9._:/-]+)\.\.\.)",
    re.IGNORECASE,
)
_INPUT_TARGET_PATH_RE = re.compile(
    r"""(?:^|[\s;|&])--target(?:[-_]path)?(?:\s*=\s*|\s+)(?:"([^"]+)"|'([^']+)'|([^\s;|&]+))""",
    re.IGNORECASE,
)

# Already-canonical Fractalpus invocations.
_CANONICAL_FRACTALPUS_RE = re.compile(
    r"""(?ix)
    ^\s*
    (?:(?:[A-Z_][A-Z0-9_]*=[^\s]+\s+)*)?
    (?:(?:python3?|py)\s+-m\s+)?
    fractalpus\s+
    (?:
        (?:evolve\s+)?smartscripts\s+run\b
        | status\b
        | architect\b
        | board\b
        | memory\b
        | bus\s+(?:directory|inbox)\b
    )
    """
)

# Simple everyday single-command allowlist (no chaining, no inline -c, no loops).
_CHAIN_OR_LOOP_RE = re.compile(
    r"(?:[&;|\r\n]|\b(?:for|foreach|while|until|ForEach-Object)\b|-(?:c|Command)\b)",
    re.IGNORECASE,
)
_SIMPLE_EVERYDAY_CMD_RE = re.compile(
    r"""(?ix)
    ^\s*
    (?:
        git|pytest|cargo|blood|godot|ls|dir|cat|rg|mkdir|cp|mv|rm|echo|pwd
    )
    (?:\s|$)
    """
)
_SIMPLE_PS_READ_RE = re.compile(
    r"^\s*(?:Get-ChildItem|Get-Content)\b",
    re.IGNORECASE,
)
_SENSITIVE_OPS_PATHS_RE = re.compile(
    r"(?:\.ops[/\\](?:shifts|graveyard|memory)|DONE\.json|CURRENT\.md|MISSION\.json|pcp_card|harvested_scars)",
    re.IGNORECASE,
)
_SIMPLE_PYTHON_SCRIPT_RE = re.compile(
    r"^\s*(?:python3?|py)\s+(?!-c\b)[^\s;&|]+\.py(?:\s|$)",
    re.IGNORECASE,
)

# Common building-block regexes for rules
_INLINE_INTERPRETER_RE = re.compile(
    r"(?i)\b(?:python3?|py)\s+-c\b|\b(?:powershell|pwsh)\s+(?:-c|-Command)\b|\bForEach-Object\b|\bsubprocess\b"
)
_LOOP_RE = re.compile(r"(?i)\b(?:for|foreach|ForEach-Object|while|until)\b")
_SLEEP_RE = re.compile(r"(?i)\b(?:sleep|Start-Sleep|time\.sleep)\b")
_CHAIN_SEP_RE = re.compile(r"[&;|\r\n]")

# Rule 1: merge-closeout
_GH_PR_MERGE_RE = re.compile(r"(?i)\bgh\s+pr\s+merge\b")
_PR_MERGE_INLINE_RE = re.compile(
    r"""(?i)\b(?:gh(?:\s+|['"]\s*,\s*['"])pr(?:\s+|['"]\s*,\s*['"])merge|pr(?:\s+|['"]\s*,\s*['"])merge)\b"""
)
_MERGE_CLOSEOUT_COMPANION_RE = re.compile(
    r"(?i)(?:\bgit\s+worktree\s+(?:remove|prune)\b|\bgit\s+pull\b|\bgh\s+issue\s+close\b|\bgit\s+branch\s+-[dD]\b|\bbus\s+retire\b)"
)
_MERGE_CLOSEOUT_INLINE_COMPANION_RE = re.compile(
    r"(?i)(?:\bworktree\b|\bissue\s+close\b|\bbranch\s+-[dD]\b|\bbus\s+retire\b)"
)

# Rule 2: retire-and-prune
_BUS_RETIRE_RE = re.compile(r"(?i)\bbus\s+retire\b")
_WORKTREE_PRUNE_RE = re.compile(r"(?i)\b(?:git\s+)?worktree\s+(?:remove|prune)\b")
_RETIRE_WORD_RE = re.compile(r"(?i)\bretire\b")
_PRUNE_OR_BRANCH_RE = re.compile(
    r"(?i)(?:\bworktree\s+(?:remove|prune)\b|\bbranch\s+-[dD]\b)"
)

# Rule 3: seed-epic-tree
_GH_ISSUE_CREATE_RE = re.compile(r"(?i)\bgh\s+issue\s+create\b")
_SUB_ISSUE_HINT_RE = re.compile(r"(?i)\b(?:sub_issues|addSubIssue|sub-issue|epic)\b")

# Rule 4: pre-pr-verify
_ANTI_THEATER_RE = re.compile(r"(?i)\banti_theater(?:_guard)?\b")
_PUBLIC_HYGIENE_RE = re.compile(r"(?i)\b(?:check_)?public_hygiene\b")
_PYTEST_RE = re.compile(r"(?i)\bpytest\b")
_LINT_VERIFY_RE = re.compile(r"(?i)\b(?:ruff|mypy|flake8|pre[-_]pr)\b")

# Rule 5: ci-unblock
_GH_CI_VIEW_RE = re.compile(r"(?i)\bgh\s+(?:run\s+view|pr\s+checks|run\s+list)\b")
_GH_RUN_RERUN_RE = re.compile(r"(?i)\bgh\s+run\s+rerun\b")

# Rule 6: shift-rotate
_SHIFT_MUTATE_RE = re.compile(
    r"(?i)(?:\.ops[/\\]shifts|SHIFT_HANDOFF|pcp_card\.json)"
)
_SHIFT_WRITE_OP_RE = re.compile(
    r"(?i)(?:\bjson\.dump\b|\bwrite_text\b|\bSet-Content\b|\bOut-File\b|\bConvertTo-Json\b|open\s*\([^)]*['\"][wa])"
)
_BUS_LAUNCH_OR_RETIRE_RE = re.compile(r"(?i)\bbus\s+(?:launch|retire)\b")

# Rule 7: fractalpus-status
_PYTHON_INLINE_RE = re.compile(r"(?i)\b(?:python3?|py)\s+-c\b")
_PY_READ_STATUS_RE = re.compile(
    r"(?i)(?:\bjson\.loads?\b|\bread_text\b|\bopen\s*\()"
)
_STATUS_ARTIFACT_RE = re.compile(
    r"(?i)(?:\.ops[/\\]shifts|\bshifts\b|CURRENT\.md|MISSION\.json|DONE\.json|pcp_card)"
)
_PS_STATUS_INSPECT_RE = re.compile(
    r"(?i)(?:\b(?:Get-Content|gc|cat)\b.*(?:shifts|DONE\.json|CURRENT\.md|MISSION\.json|pcp_card).*ConvertFrom-Json|(?:shifts|DONE\.json|CURRENT\.md|MISSION\.json|pcp_card).*\b(?:Get-Content|gc|cat)\b.*ConvertFrom-Json)"
)
_POLL_STATUS_TARGET_RE = re.compile(r"(?i)(?:DONE\.json|\.ops[/\\]shifts)")

# Rule 8: fractalpus-architect-scan
_LINE_COUNT_RE = re.compile(r"(?i)\b(?:Measure-Object\s+-Line|wc\s+-l)\b")
_ARCH_SCAN_TOOL_RE = re.compile(r"(?i)\b(?:ast\.parse\b|os\.walk\b|rglob\s*\()")
_ARCH_SCAN_INTENT_RE = re.compile(
    r"(?i)(?:\bmonolith|\bgod[-_ ]?file|\bloc\b|\blines\b|\bimports\b|\bimport\s+ast\b|\bast\.parse\b|\bsymbol|\bcoupling)"
)
_PY_NEWLINE_COUNT_RE = re.compile(r"""(?i)\.\s*count\s*\(\s*['"]\\n['"]\s*\)""")
_PY_LOC_TOKEN_RE = re.compile(r"\w+|\S")
_CODE_GLOB_RE = re.compile(r"(?i)\*\.(?:py|ts|tsx|js|jsx|rs|go|blood)\b")


def _counts_python_lines(command: str) -> bool:
    """Recognize line sources inside their own counter in a single linear pass."""
    if _PY_NEWLINE_COUNT_RE.search(command):
        return True

    # Only inspect the current nesting level. In particular, a file counter
    # like sum(1 for p in ... if ... in p.read_text()) counts paths, not lines.
    stack: list[str] = []
    previous = ""
    line_source = False
    for match in _PY_LOC_TOKEN_RE.finditer(command):
        token = match.group().lower()
        if line_source and token in (")", "for", "if"):
            return True
        line_source = False
        context = stack[-1] if stack else ""
        if token in ("(", "[", "{"):
            stack.append(previous if token == "(" else "")
        elif token in (")", "]", "}") and stack:
            call = stack.pop()
            parent = stack[-1] if stack else ""
            # Check the next token before accepting: p.open().read() yields
            # characters when iterated, whereas p.open() yields lines.
            if call in ("splitlines", "readlines"):
                line_source = parent in ("len", "sum:for")
            elif call == "open":
                line_source = parent == "sum:for" or (
                    parent in ("list", "tuple") and len(stack) >= 2 and stack[-2] == "len"
                )
        elif context == "sum" and previous == "(" and token == "1":
            stack[-1] = "sum:1"
        elif context in ("sum:1", "sum:for"):
            if token == "for":
                stack[-1] = "sum:for"
            elif token == "if":
                stack[-1] = "sum:1"
        previous = token
    return False


# Rule 9: fractalpus-memory-query
_MEMORY_PATH_RE = re.compile(
    r"(?i)(?:\.ops[/\\](?:graveyard|memory)|harvested_scars)"
)
_MEMORY_SCAN_CMD_RE = re.compile(
    r"(?i)(?:\b(?:python3?|py)\s+-c\b|\b(?:powershell|pwsh)\s+(?:-c|-Command)\b|\bGet-Content\b|\bSelect-String\b|\bGet-ChildItem\b)"
)


def _match_merge_closeout(stripped: str, _raw: str) -> bool:
    if _GH_PR_MERGE_RE.search(stripped) and _CHAIN_SEP_RE.search(stripped):
        if _MERGE_CLOSEOUT_COMPANION_RE.search(stripped):
            return True
    if _INLINE_INTERPRETER_RE.search(stripped) and _PR_MERGE_INLINE_RE.search(stripped):
        if _MERGE_CLOSEOUT_INLINE_COMPANION_RE.search(stripped):
            return True
    return False


def _match_retire_and_prune(stripped: str, _raw: str) -> bool:
    if _BUS_RETIRE_RE.search(stripped) and _WORKTREE_PRUNE_RE.search(stripped):
        return True
    if (_INLINE_INTERPRETER_RE.search(stripped) or _LOOP_RE.search(stripped)) and _RETIRE_WORD_RE.search(stripped):
        if _PRUNE_OR_BRANCH_RE.search(stripped):
            return True
    return False


def _match_seed_epic_tree(stripped: str, _raw: str) -> bool:
    matches = _GH_ISSUE_CREATE_RE.findall(stripped)
    if len(matches) >= 2:
        return True
    if matches:
        if _LOOP_RE.search(stripped):
            return True
        if _INLINE_INTERPRETER_RE.search(stripped) and _SUB_ISSUE_HINT_RE.search(stripped):
            return True
    return False


def _match_pre_pr_verify(stripped: str, _raw: str) -> bool:
    has_theater = bool(_ANTI_THEATER_RE.search(stripped))
    has_hygiene = bool(_PUBLIC_HYGIENE_RE.search(stripped))
    has_pytest = bool(_PYTEST_RE.search(stripped))
    has_lint = bool(_LINT_VERIFY_RE.search(stripped))

    # Multi-step chain combining 2+ verification tools (never plain pytest alone)
    if (has_theater and has_hygiene) or (has_theater and has_pytest) or (has_hygiene and has_pytest):
        return True
    if _INLINE_INTERPRETER_RE.search(stripped):
        score = int(has_theater) + int(has_hygiene) + int(has_pytest) + int(has_lint)
        if score >= 2:
            return True
    return False


def _match_ci_unblock(stripped: str, _raw: str) -> bool:
    if _GH_CI_VIEW_RE.search(stripped) and _GH_RUN_RERUN_RE.search(stripped):
        return True
    if _LOOP_RE.search(stripped) and _SLEEP_RE.search(stripped) and _GH_CI_VIEW_RE.search(stripped):
        return True
    return False


def _match_shift_rotate(stripped: str, _raw: str) -> bool:
    if not _SHIFT_MUTATE_RE.search(stripped):
        return False
    if not _BUS_LAUNCH_OR_RETIRE_RE.search(stripped):
        return False
    return bool(_INLINE_INTERPRETER_RE.search(stripped) or _SHIFT_WRITE_OP_RE.search(stripped))


def _match_fractalpus_status(stripped: str, _raw: str) -> bool:
    if _PYTHON_INLINE_RE.search(stripped) and _PY_READ_STATUS_RE.search(stripped) and _STATUS_ARTIFACT_RE.search(stripped):
        return True
    if _PS_STATUS_INSPECT_RE.search(stripped):
        return True
    if _LOOP_RE.search(stripped) and _SLEEP_RE.search(stripped) and _POLL_STATUS_TARGET_RE.search(stripped):
        return True
    return False


def _match_fractalpus_architect_scan(stripped: str, _raw: str) -> bool:
    if _MEMORY_PATH_RE.search(stripped):
        return False
    if _LINE_COUNT_RE.search(stripped):
        return bool(_ARCH_SCAN_INTENT_RE.search(stripped) or _CODE_GLOB_RE.search(stripped))
    if _INLINE_INTERPRETER_RE.search(stripped) and _ARCH_SCAN_TOOL_RE.search(stripped):
        if _ARCH_SCAN_INTENT_RE.search(stripped) or _counts_python_lines(stripped):
            return True
    return False


def _match_fractalpus_memory_query(stripped: str, _raw: str) -> bool:
    if not _MEMORY_PATH_RE.search(stripped):
        return False
    return bool(_MEMORY_SCAN_CMD_RE.search(stripped))


@dataclass(frozen=True)
class InterceptionRule:
    rule_id: str
    target_id: str
    kind: str  # "smartscript" | "cli_organ" | "curated_portal"
    replacement_command: str
    matcher: Callable[[str, str], bool]
    mcp_tool: str | None = None
    estimated_usd_saved: float = 0.0
    estimated_tokens_saved: int = 0
    estimated_ms_saved: int = 0
    advisory_only: bool = False


INTERCEPTION_RULES: tuple[InterceptionRule, ...] = (
    # SmartScript-backed rules (repeated --input K=V matches `fractalpus smartscripts run`)
    InterceptionRule(
        rule_id="merge-closeout",
        target_id="merge-closeout",
        kind="smartscript",
        replacement_command="fractalpus smartscripts run merge-closeout --input repo_root=.",
        matcher=_match_merge_closeout,
        estimated_usd_saved=0.04,
        estimated_tokens_saved=1800,
        estimated_ms_saved=4500,
    ),
    InterceptionRule(
        rule_id="retire-and-prune",
        target_id="retire-and-prune",
        kind="smartscript",
        replacement_command="fractalpus smartscripts run retire-and-prune --input repo_root=.",
        matcher=_match_retire_and_prune,
        estimated_usd_saved=0.03,
        estimated_tokens_saved=1400,
        estimated_ms_saved=3500,
    ),
    InterceptionRule(
        rule_id="seed-epic-tree",
        target_id="seed-epic-tree",
        kind="smartscript",
        replacement_command="fractalpus smartscripts run seed-epic-tree --input repo_root=.",
        matcher=_match_seed_epic_tree,
        estimated_usd_saved=0.05,
        estimated_tokens_saved=2200,
        estimated_ms_saved=6000,
    ),
    InterceptionRule(
        rule_id="pre-pr-verify",
        target_id="pre-pr-verify",
        kind="smartscript",
        replacement_command="fractalpus smartscripts run pre-pr-verify --input repo_root=.",
        matcher=_match_pre_pr_verify,
        estimated_usd_saved=0.04,
        estimated_tokens_saved=1600,
        estimated_ms_saved=4000,
    ),
    InterceptionRule(
        rule_id="ci-unblock",
        target_id="ci-unblock",
        kind="smartscript",
        replacement_command="fractalpus smartscripts run ci-unblock --input repo_root=.",
        matcher=_match_ci_unblock,
        estimated_usd_saved=0.03,
        estimated_tokens_saved=1500,
        estimated_ms_saved=5000,
    ),
    InterceptionRule(
        rule_id="shift-rotate",
        target_id="shift-rotate",
        kind="smartscript",
        replacement_command="fractalpus smartscripts run shift-rotate --input repo_root=.",
        matcher=_match_shift_rotate,
        estimated_usd_saved=0.04,
        estimated_tokens_saved=1800,
        estimated_ms_saved=4000,
    ),
    # Canonical CLI/MCP organ rules
    InterceptionRule(
        rule_id="fractalpus-status",
        target_id="fractalpus status",
        kind="cli_organ",
        replacement_command="fractalpus status --json",
        mcp_tool="fractalpus_status",
        matcher=_match_fractalpus_status,
        estimated_usd_saved=0.02,
        estimated_tokens_saved=900,
        estimated_ms_saved=1500,
    ),
    InterceptionRule(
        rule_id="fractalpus-architect-scan",
        target_id="fractalpus architect scan",
        kind="cli_organ",
        replacement_command="fractalpus architect scan",
        mcp_tool="fractalpus_architect_scan",
        matcher=_match_fractalpus_architect_scan,
        estimated_usd_saved=0.03,
        estimated_tokens_saved=1200,
        estimated_ms_saved=2500,
    ),
    InterceptionRule(
        rule_id="fractalpus-memory-query",
        target_id="fractalpus memory query",
        kind="cli_organ",
        replacement_command='fractalpus memory query "<topic>"',
        mcp_tool="fractalpus_memory_query",
        matcher=_match_fractalpus_memory_query,
        estimated_usd_saved=0.02,
        estimated_tokens_saved=800,
        estimated_ms_saved=1200,
    ),
)


@dataclass(frozen=True)
class InterceptionDecision:
    action: str  # "allow" | "deny" | "advisory"
    matched: bool
    rule_id: str | None
    target_id: str | None
    replacement_command: str | None
    mcp_tool: str | None
    reason: str
    mode: str
    bypass_reason: str | None
    latency_ms: float
    decision_effect: dict[str, Any] | None = None
    decision_contract: dict[str, Any] | None = None


def _coerce_curated_portal_rule(match: Any) -> InterceptionRule | None:
    """Coerce a curated portal pack match mapping/object into an ``InterceptionRule``."""
    if match is None:
        return None
    if isinstance(match, Mapping):
        getter = match.get
    else:
        def getter(key: str, default: Any = None) -> Any:
            return getattr(match, key, default)

    raw_target = getter("target_id") or getter("pack_id") or getter("skill_id")
    raw_rule = getter("rule_id") or raw_target
    target_id = str(raw_target).strip() if isinstance(raw_target, str) else ""
    rule_id = str(raw_rule).strip() if isinstance(raw_rule, str) else ""
    if not target_id or not rule_id:
        return None

    raw_repl = getter("replacement_command")
    replacement_command = (
        raw_repl.strip()
        if isinstance(raw_repl, str) and raw_repl.strip()
        else f"fractalpus smartscripts run {target_id} --input repo_root=."
    )
    raw_mcp = getter("mcp_tool")
    mcp_tool = raw_mcp.strip() if isinstance(raw_mcp, str) and raw_mcp.strip() else None

    def _safe_float(val: Any) -> float:
        try:
            return float(val) if val is not None and not isinstance(val, bool) else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _safe_int(val: Any) -> int:
        try:
            return int(val) if val is not None and not isinstance(val, bool) else 0
        except (TypeError, ValueError):
            return 0

    raw_advisory_only = getter("advisory_only", None)
    if raw_advisory_only is None:
        advisory_only = replacement_command.lstrip().startswith("fractalpus compose verify")
    else:
        advisory_only = bool(raw_advisory_only)

    return InterceptionRule(
        rule_id=rule_id,
        target_id=target_id,
        kind="curated_portal",
        replacement_command=replacement_command,
        matcher=lambda _s, _r: True,
        mcp_tool=mcp_tool,
        estimated_usd_saved=_safe_float(getter("estimated_usd_saved")),
        estimated_tokens_saved=_safe_int(getter("estimated_tokens_saved")),
        estimated_ms_saved=_safe_int(getter("estimated_ms_saved")),
        advisory_only=advisory_only,
    )


# ---------------------------------------------------------------------------
# 3. Mode Resolution, Bypass Checks & Evaluation Engine
# ---------------------------------------------------------------------------


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in _TRUTHY_VALUES
    if isinstance(val, (int, float)):
        return val != 0
    return False


def _resolve_paths(
    ws_root: Path | str | None,
    ops_dir: Path | str | None,
) -> tuple[Path | None, Path | None]:
    root = Path(ws_root) if ws_root is not None else None
    ops = Path(ops_dir) if ops_dir is not None else (root / ".ops" if root is not None else None)
    return root, ops


def _has_fractalpus_workspace(ws_root: Path | None, ops_dir: Path | None) -> bool:
    if ops_dir is not None and ops_dir.is_dir():
        return True
    if ws_root is not None:
        if (ws_root / ".ops").is_dir() or (ws_root / "fractalpus.config.json").is_file():
            return True
    return False


def _resolve_mode(
    explicit_mode: str | None,
    env: Mapping[str, str],
    ops_dir: Path | None,
) -> str:
    if isinstance(explicit_mode, str):
        norm = explicit_mode.strip().lower()
        if norm in VALID_MODES:
            return norm
    env_mode = env.get("FRACTALPUS_ADHOC_INTERCEPTOR_MODE")
    if isinstance(env_mode, str):
        norm = env_mode.strip().lower()
        if norm in VALID_MODES:
            return norm
    if ops_dir is not None:
        cfg_mode = _DEFAULT_HEALTH_CACHE.get_mode_from_config(ops_dir)
        if cfg_mode is not None:
            return cfg_mode
    return "enforce"


def _extract_raw_adhoc_reason(
    stripped_command: str,
    payload: Mapping[str, Any] | None,
) -> str | None:
    """Return non-empty reason from `--raw-adhoc-reason` flag or payload field."""
    for match in _RAW_ADHOC_REASON_RE.finditer(stripped_command):
        raw_val = next((g for g in match.groups() if g is not None), "")
        cleaned = raw_val.strip()
        if cleaned:
            return cleaned
    if isinstance(payload, Mapping):
        pv = payload.get("raw_adhoc_reason")
        if isinstance(pv, str) and pv.strip():
            return pv.strip()
    return None


def _check_explicit_bypass(
    command: str,
    env: Mapping[str, str],
    payload: Mapping[str, Any] | None,
) -> str | None:
    if _BYPASS_CMD_RE.search(command):
        return "command_bypass_flag"
    if _is_truthy(env.get("FRACTALPUS_ALLOW_ADHOC")):
        return "env_FRACTALPUS_ALLOW_ADHOC"
    if _is_truthy(env.get("FRACTALPUS_EMERGENCY_DEBUG")):
        return "env_FRACTALPUS_EMERGENCY_DEBUG"
    if isinstance(payload, Mapping):
        if _is_truthy(payload.get("allow_adhoc")):
            return "payload_allow_adhoc"
        if _is_truthy(payload.get("emergency_debug")):
            return "payload_emergency_debug"
    return None


_READONLY_SEARCH_CMDS: frozenset[str] = frozenset(
    {"rg", "grep", "select-string", "findstr"}
)
_READONLY_GIT_SUBCMDS: frozenset[str] = frozenset({"grep", "log", "diff", "show"})
_GIT_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--config-env",
        "--attr-source",
    }
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_readonly_search_or_inspect_command(command: str) -> bool:
    """Return True for standalone read-only search/inspect commands (non-memory).

    Quote-aware scanning rejects unquoted chaining separators (``;``, ``&&``,
    ``||``, ``\\r``, ``\\n``) while permitting ``|`` inside quotes (regex
    alternation) and single-pipe inspection chains. Memory/graveyard paths are
    excluded so ``fractalpus-memory-query`` rules continue to evaluate.
    """
    if not command or _MEMORY_PATH_RE.search(command):
        return False

    n = len(command)
    quote: str | None = None
    first_seg_end = n
    i = 0
    while i < n:
        ch = command[i]
        if quote is not None:
            if quote == '"' and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch in (";", "\r", "\n"):
            return False
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            return False
        if ch == "|":
            if i + 1 < n and command[i + 1] == "|":
                return False
            if first_seg_end == n:
                first_seg_end = i
        i += 1

    if quote is not None:
        return False

    # Tokenize the leading command segment before any unquoted pipe.
    tokens: list[str] = []
    seg = command[:first_seg_end]
    m = len(seg)
    j = 0
    while j < m:
        while j < m and seg[j].isspace():
            j += 1
        if j >= m:
            break
        buf: list[str] = []
        tok_quote: str | None = None
        while j < m:
            ch = seg[j]
            if tok_quote is not None:
                if tok_quote == '"' and ch == "\\" and j + 1 < m:
                    buf.append(seg[j + 1])
                    j += 2
                    continue
                if ch == tok_quote:
                    tok_quote = None
                else:
                    buf.append(ch)
                j += 1
                continue
            if ch.isspace():
                break
            if ch in ("'", '"'):
                tok_quote = ch
                j += 1
                continue
            buf.append(ch)
            j += 1
        tokens.append("".join(buf))

    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return False

    exe = tokens[idx].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if exe.endswith(".exe"):
        exe = exe[:-4]

    if exe in _READONLY_SEARCH_CMDS:
        return True

    if exe == "git":
        k = idx + 1
        while k < len(tokens):
            tok = tokens[k]
            if tok in _GIT_VALUE_FLAGS:
                k += 2
                continue
            if tok.startswith("-"):
                k += 1
                continue
            return tok.lower() in _READONLY_GIT_SUBCMDS
    return False


def _is_fast_allowed(command: str) -> bool:
    if _CANONICAL_FRACTALPUS_RE.match(command):
        return not _CHAIN_SEP_RE.search(command)
    if _is_readonly_search_or_inspect_command(command):
        return True
    if not _CHAIN_OR_LOOP_RE.search(command):
        if _SIMPLE_EVERYDAY_CMD_RE.match(command):
            return True
        if _SIMPLE_PYTHON_SCRIPT_RE.match(command):
            return True
        if _SIMPLE_PS_READ_RE.match(command) and not _SENSITIVE_OPS_PATHS_RE.search(command):
            return True
    return False


def _first_match_value(pattern: re.Pattern[str], text: str) -> str:
    m = pattern.search(text)
    if not m:
        return ""
    val = next((g for g in m.groups() if g is not None), "").strip()
    if not val or val.startswith("-"):
        return ""
    return val


def _format_input_arg(key: str, val: str) -> str:
    if any(ch.isspace() for ch in val):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'--input {key}="{escaped}"'
    return f"--input {key}={val}"


def _build_replacement_command(rule: InterceptionRule, command: str) -> str:
    """Render rule replacement command, forwarding extracted ``--input K=V`` args."""
    cmd = rule.replacement_command
    if rule.kind != "smartscript" or "smartscripts run" not in cmd:
        return cmd

    existing_keys: set[str] = {m.group(1) for m in _INPUT_KV_PRESENT_RE.finditer(cmd)}
    extras: list[str] = []
    cmd_low = command.lower()

    def _add(key: str, value: str) -> None:
        if key in existing_keys or not value or value.startswith("-"):
            return
        existing_keys.add(key)
        extras.append(_format_input_arg(key, value))

    # pr_number
    if "--pr" in cmd_low or "gh " in cmd_low:
        if rule.rule_id == "merge-closeout":
            pr_val = _first_match_value(_MERGE_PR_NUM_RE, command) or _first_match_value(_INPUT_PR_RE, command)
        else:
            pr_val = _first_match_value(_INPUT_PR_RE, command)
        _add("pr_number", pr_val)

    # issue_number
    if "--issue" in cmd_low or "gh " in cmd_low:
        _add("issue_number", _first_match_value(_INPUT_ISSUE_RE, command))

    # worktree_path
    if rule.rule_id == "merge-closeout" and "worktree" in cmd_low:
        wt_val = _first_match_value(_WORKTREE_REMOVE_PATH_RE, command) or (
            _first_match_value(_INPUT_WORKTREE_RE, command) if "--worktree" in cmd_low else ""
        )
        _add("worktree_path", wt_val)
    elif "--worktree" in cmd_low:
        _add("worktree_path", _first_match_value(_INPUT_WORKTREE_RE, command))

    # repo_root
    if "--repo" in cmd_low or "-c " in cmd_low:
        repo_val = _first_match_value(_INPUT_REPO_ROOT_RE, command)
        if repo_val:
            formatted_repo = _format_input_arg("repo_root", repo_val)
            if re.search(r"--input\s+repo_root=\.(?=\s|$)", cmd):
                cmd = re.sub(
                    r"--input\s+repo_root=\.(?=\s|$)",
                    lambda _m: formatted_repo,
                    cmd,
                    count=1,
                )
                existing_keys.add("repo_root")
            else:
                _add("repo_root", repo_val)

    # diff_base
    if "base" in cmd_low or "..." in cmd_low:
        _add("diff_base", _first_match_value(_INPUT_DIFF_BASE_RE, command))

    # target_path
    if "--target" in cmd_low:
        _add("target_path", _first_match_value(_INPUT_TARGET_PATH_RE, command))

    if extras:
        return f"{cmd} {' '.join(extras)}"
    return cmd


def _format_redirect_reason(rule: InterceptionRule, replacement_command: str | None = None) -> str:
    target_cmd = replacement_command or rule.replacement_command
    mcp_part = f" (MCP: {rule.mcp_tool})" if rule.mcp_tool else ""
    return (
        f"Ad-hoc '{rule.rule_id}' blocked; run `{target_cmd}`{mcp_part}. "
        f'Escape hatch (shell-safe comment, logs self-heal ticket): append `# --raw-adhoc-reason "<reason>"` '
        f"(or `# allow-adhoc` / `FRACTALPUS_ALLOW_ADHOC=1`)."
    )


def evaluate_shell_command(
    command: str,
    *,
    ws_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    mode: str | None = None,
    payload: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    write_ledger: bool = True,
) -> InterceptionDecision:
    """Evaluate a shell command against SmartScript & CLI organ interception rules.

    Strictly fail-open: any internal error returns ``action="allow"``.
    Zero disk writes occur on normal non-matching allowed commands.
    """
    t0 = time.perf_counter()
    try:
        active_env: Mapping[str, str] = os.environ if env is None else env
        root_path, ops_path = _resolve_paths(ws_root, ops_dir)

        if not isinstance(command, str) or not command.strip():
            eff_mode = _resolve_mode(mode, active_env, ops_path)
            return InterceptionDecision(
                action="allow",
                matched=False,
                rule_id=None,
                target_id=None,
                replacement_command=None,
                mcp_tool=None,
                reason="empty command",
                mode=eff_mode,
                bypass_reason=None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # Fast pre-filter before any heavy matching or disk I/O
        if _is_fast_allowed(command):
            eff_mode = _resolve_mode(mode, active_env, ops_path)
            return InterceptionDecision(
                action="allow",
                matched=False,
                rule_id=None,
                target_id=None,
                replacement_command=None,
                mcp_tool=None,
                reason="fast-path allowed",
                mode=eff_mode,
                bypass_reason=None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        eff_mode = _resolve_mode(mode, active_env, ops_path)
        if eff_mode == "off":
            return InterceptionDecision(
                action="allow",
                matched=False,
                rule_id=None,
                target_id=None,
                replacement_command=None,
                mcp_tool=None,
                reason="interceptor mode is off",
                mode="off",
                bypass_reason=None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        stripped = strip_quoted_message_args(command)

        matched_rule: InterceptionRule | None = None
        for rule in INTERCEPTION_RULES:
            if rule.matcher(stripped, command):
                matched_rule = rule
                break

        if matched_rule is None and CURATED_PORTAL_PACK_IDS:
            try:
                portal_match = match_curated_portal_for_command(stripped)
            except Exception:
                portal_match = None
            if portal_match is not None:
                matched_rule = _coerce_curated_portal_rule(portal_match)

        if matched_rule is None:
            return InterceptionDecision(
                action="allow",
                matched=False,
                rule_id=None,
                target_id=None,
                replacement_command=None,
                mcp_tool=None,
                reason="no rule matched",
                mode=eff_mode,
                bypass_reason=None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # Compute concrete replacement command preserving extracted inputs (e.g. PR#, worktree)
        replacement_cmd = _build_replacement_command(matched_rule, stripped)

        # Rule matched: check self-healing escape hatch & explicit bypasses first
        raw_adhoc_reason = _extract_raw_adhoc_reason(stripped, payload)
        self_heal_ticket_logged = False
        if raw_adhoc_reason is not None:
            bypass_reason = "raw_adhoc_reason"
            if write_ledger and ops_path is not None:
                self_heal_ticket_logged = _emit_self_heal_ticket(
                    ops_path, matched_rule, command, raw_adhoc_reason, replacement_cmd
                )
        else:
            bypass_reason = _check_explicit_bypass(command, active_env, payload)

        # Check target availability / health (fail-open!)
        if bypass_reason is None:
            if matched_rule.kind == "smartscript":
                if ops_path is None:
                    bypass_reason = "smartscript_unhealthy: ops_dir not provided"
                else:
                    health = _DEFAULT_HEALTH_CACHE.get_health(matched_rule.target_id, ops_path)
                    if not health.is_healthy:
                        bypass_reason = f"smartscript_unhealthy: {health.reason}"
            elif matched_rule.kind == "cli_organ":
                if not _has_fractalpus_workspace(root_path, ops_path):
                    bypass_reason = "workspace_not_fractalpus"
            elif matched_rule.kind == "curated_portal":
                try:
                    pack = get_curated_portal_pack(matched_rule.target_id)
                except Exception:
                    pack = None
                if pack is None:
                    bypass_reason = f"curated_portal_unavailable: {matched_rule.target_id}"

        safe_bypass_reason = _redact_text(bypass_reason) if bypass_reason is not None else None
        safe_rule_id = _redact_text(matched_rule.rule_id)
        safe_target_id = _redact_text(matched_rule.target_id)
        safe_mcp_tool = _redact_text(matched_rule.mcp_tool) if matched_rule.mcp_tool is not None else None
        safe_replacement_cmd = _redact_text(replacement_cmd)

        if safe_bypass_reason is not None:
            action = "allow"
            reason = f"fail-open bypass ({safe_bypass_reason})"
        else:
            if matched_rule.advisory_only:
                action = "advisory"
            else:
                action = "deny" if eff_mode == "enforce" else "advisory"
            verb = "blocked" if action == "deny" else "matched (advisory)"
            mcp_part = f" (MCP: {safe_mcp_tool})" if safe_mcp_tool else ""
            reason = (
                f"Ad-hoc '{safe_rule_id}' {verb}; run `{safe_replacement_cmd}`{mcp_part}. "
                f'Escape hatch (shell-safe comment, logs self-heal ticket): append `# --raw-adhoc-reason "<reason>"` '
                f"(or `# allow-adhoc` / `FRACTALPUS_ALLOW_ADHOC=1`)."
            )

        event_id = uuid.uuid4().hex
        receipt = build_interception_decision_receipt(
            action=action,
            rule_id=safe_rule_id,
            target_id=safe_target_id,
            replacement_command=safe_replacement_cmd,
            bypass_reason=safe_bypass_reason,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            event_id=event_id,
            mode=eff_mode,
            estimated_usd_saved=matched_rule.estimated_usd_saved,
            estimated_tokens_saved=matched_rule.estimated_tokens_saved,
            estimated_ms_saved=matched_rule.estimated_ms_saved,
        )
        decision_contract = receipt["decision_contract"]
        decision_effect = receipt["decision_effect"]

        if write_ledger and ops_path is not None:
            ledger_detail: dict[str, Any] = {
                "action": "bypassed_fail_open" if safe_bypass_reason else "intercepted_redirect",
                "decision": action,
                "bypass_reason": safe_bypass_reason,
                "rule_id": safe_rule_id,
                "mode": eff_mode,
                "target_id": safe_target_id,
                "target_kind": matched_rule.kind,
                "replacement_command": safe_replacement_cmd,
                "mcp_tool": safe_mcp_tool,
                "command_sha256": _sha256_text(command),
                "decision_contract": decision_contract,
                "decision_effect": decision_effect,
            }
            if raw_adhoc_reason is not None:
                ledger_detail["raw_adhoc_reason"] = _redact_text(raw_adhoc_reason)[:500]
                ledger_detail["self_heal_ticket_logged"] = self_heal_ticket_logged
            _emit_ledger_event(
                ops_path,
                detail=ledger_detail,
                event_id=event_id,
                timestamp_utc=decision_effect["timestamp_utc"],
                provenance=decision_effect["provenance"],
                pre_redacted=True,
            )

        total_latency_ms = (time.perf_counter() - t0) * 1000.0
        decision_effect["measured_benefit"]["latency_ms"] = total_latency_ms

        return InterceptionDecision(
            action=action,
            matched=True,
            rule_id=safe_rule_id,
            target_id=safe_target_id,
            replacement_command=safe_replacement_cmd,
            mcp_tool=safe_mcp_tool,
            reason=reason,
            mode=eff_mode,
            bypass_reason=safe_bypass_reason,
            latency_ms=total_latency_ms,
            decision_effect=decision_effect,
            decision_contract=decision_contract,
        )
    except Exception as exc:  # pragma: no cover - strict fail-open guard
        return InterceptionDecision(
            action="allow",
            matched=False,
            rule_id=None,
            target_id=None,
            replacement_command=None,
            mcp_tool=None,
            reason=f"fail-open internal error: {type(exc).__name__}",
            mode="enforce",
            bypass_reason=f"internal_error:{type(exc).__name__}",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )


def _list_healthy_smartscript_ids(ops_dir: Path | None) -> list[str]:
    if ops_dir is None:
        return []
    index_path = ops_dir / "smartscripts" / "capability_index.json"
    ok_idx, idx_data = _DEFAULT_HEALTH_CACHE._read_json_cached(index_path)
    if not ok_idx or not isinstance(idx_data, dict):
        return []
    skills = idx_data.get("skills")
    if not isinstance(skills, list):
        return []
    healthy: list[str] = []
    for item in skills:
        if isinstance(item, dict) and isinstance(item.get("skill_id"), str):
            sid = item["skill_id"]
            if _DEFAULT_HEALTH_CACHE.get_health(sid, ops_dir).is_healthy:
                healthy.append(sid)
    return healthy


def suggest_smartscript_for_command(
    command: str,
    *,
    ws_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    semantic_matcher: Callable[[str, list[str]], Mapping[str, Any] | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Suggest a healthy SmartScript for ``command``: S0 exact (<1ms) first, then optional semantic hook."""
    t0 = time.perf_counter()
    decision = evaluate_shell_command(
        command,
        ws_root=ws_root,
        ops_dir=ops_dir,
        mode="advisory",
        env=env,
        write_ledger=False,
    )
    if decision.matched and decision.bypass_reason is None and decision.target_id:
        return {
            "matched": True,
            "match_tier": "s0_exact",
            "rule_id": decision.rule_id,
            "target_id": decision.target_id,
            "replacement_command": decision.replacement_command,
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    if semantic_matcher is not None and isinstance(command, str) and command.strip():
        _, ops_path = _resolve_paths(ws_root, ops_dir)
        healthy_ids = _list_healthy_smartscript_ids(ops_path)
        if healthy_ids:
            try:
                sem = semantic_matcher(command, healthy_ids)
            except Exception:
                sem = None
            if isinstance(sem, Mapping):
                skill_id = sem.get("skill_id") or sem.get("target_id")
                if isinstance(skill_id, str) and skill_id in healthy_ids:
                    replacement = (
                        str(sem["replacement_command"])
                        if isinstance(sem.get("replacement_command"), str)
                        and sem["replacement_command"].strip()
                        else f"fractalpus smartscripts run {skill_id} --input repo_root=."
                    )
                    return {
                        "matched": True,
                        "match_tier": "s2_semantic",
                        "rule_id": None,
                        "target_id": skill_id,
                        "replacement_command": replacement,
                        "confidence": sem.get("confidence"),
                        "latency_ms": (time.perf_counter() - t0) * 1000.0,
                    }

    return {
        "matched": False,
        "match_tier": "none",
        "rule_id": None,
        "target_id": None,
        "replacement_command": None,
        "latency_ms": (time.perf_counter() - t0) * 1000.0,
    }


_STEP_ARG_PARAM_RE = re.compile(r"^step(\d+)_arg(\d+)(?:_\d+)?$")
_STEP_ARGV_PARAM_RE = re.compile(r"^step(\d+)_argv(?:_\d+)?$")
_STEP_NAMED_PARAM_RE = re.compile(r"^step(\d+)_([a-z0-9_]+)$")


def _zero_value_for_param_type(param_type: str) -> Any:
    norm = (param_type or "").strip().lower()
    if norm == "int":
        return 0
    if norm == "float":
        return 0.0
    if norm == "bool":
        return False
    if norm == "list":
        return []
    if norm == "dict":
        return {}
    return ""


def _build_replay_inputs(primary_dag: Any, sample_traj: Any | None) -> dict[str, Any]:
    """Populate safe replay inputs for every required param in ``primary_dag.input_schema``."""
    replay_inputs: dict[str, Any] = {}
    steps = list(getattr(sample_traj, "steps", ()) or ()) if sample_traj is not None else []
    traj_inputs = getattr(sample_traj, "inputs", {}) if sample_traj is not None else {}

    for spec in getattr(primary_dag, "input_schema", ()) or ():
        name = str(spec.name)
        if name in traj_inputs:
            replay_inputs[name] = traj_inputs[name]
            continue

        m_arg = _STEP_ARG_PARAM_RE.match(name)
        if m_arg:
            step_idx, arg_idx = int(m_arg.group(1)), int(m_arg.group(2))
            if step_idx < len(steps) and steps[step_idx].cli_anchor is not None:
                argv = steps[step_idx].cli_anchor.argv
                if arg_idx < len(argv):
                    replay_inputs[name] = argv[arg_idx]
                    continue

        m_argv = _STEP_ARGV_PARAM_RE.match(name)
        if m_argv:
            step_idx = int(m_argv.group(1))
            if step_idx < len(steps):
                step_obj = steps[step_idx]
                if "argv" in step_obj.params:
                    replay_inputs[name] = list(step_obj.params["argv"])
                    continue
                if step_obj.cli_anchor is not None:
                    replay_inputs[name] = list(step_obj.cli_anchor.argv)
                    continue

        m_named = _STEP_NAMED_PARAM_RE.match(name)
        if m_named:
            step_idx, field_key = int(m_named.group(1)), m_named.group(2)
            if step_idx < len(steps) and field_key in steps[step_idx].params:
                replay_inputs[name] = steps[step_idx].params[field_key]
                continue

        if spec.default is not None:
            replay_inputs[name] = spec.default
        elif spec.required:
            replay_inputs[name] = _zero_value_for_param_type(getattr(spec, "param_type", "str"))
    return replay_inputs


def _split_compound_command_segments(
    command: str,
    *,
    posix_mode: bool,
) -> tuple[list[str] | None, str | None]:
    """Split ``command`` on unquoted ``&&`` / ``;`` and reject unsafe shell operators."""
    segments: list[str] = []
    in_single = False
    in_double = False
    start = 0
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]
        if posix_mode and not in_single and ch == "\\":
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue

        if not in_single:
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                return None, "unsupported_shell_operator:$()"
            if ch == "`":
                return None, "unsupported_shell_operator:backtick"

        if not in_single and not in_double:
            if ch == "|":
                if i + 1 < n and command[i + 1] == "|":
                    return None, "unsupported_shell_operator:||"
                return None, "unsupported_shell_operator:|"
            if ch == ">":
                return None, "unsupported_shell_operator:>"
            if ch == "<":
                return None, "unsupported_shell_operator:<"
            if ch == "&":
                if i + 1 < n and command[i + 1] == "&":
                    seg = command[start:i].strip()
                    if not seg:
                        return None, "empty_compound_segment"
                    segments.append(seg)
                    i += 2
                    start = i
                    continue
                return None, "unsupported_shell_operator:&"
            if ch == ";":
                seg = command[start:i].strip()
                if not seg:
                    return None, "empty_compound_segment"
                segments.append(seg)
                i += 1
                start = i
                continue

        i += 1

    tail = command[start:].strip()
    if tail:
        segments.append(tail)
    if not segments:
        return [], None
    return segments, None


def distill_intercepted_trajectories(
    commands: Sequence[str],
    *,
    workflow_name: str = "intercepted_cli_workflow",
    store_dir: Path | str | None = None,
    min_support: int = 2,
    step_executor: Callable[..., Mapping[str, Any]] | None = None,
    observed_outcomes: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Distill repeated intercepted CLI commands into a verified ``CompiledCerebellumDag``."""
    t0 = time.perf_counter()
    from fractalpus.smartscripts.cerebellum_cells.trajectory import (
        ActionTrajectory,
        CliAnchor,
        TrajectoryStep,
        cluster_trajectories,
        normalize_trajectory,
    )
    from fractalpus.smartscripts.cerebellum_cells.compiler import (
        CerebellumAutoCompiler,
        replay_compiled_cerebellum,
    )

    posix_mode = os.name != "nt"
    outcomes_aligned = (
        observed_outcomes is not None
        and len(observed_outcomes) == len(commands)
    )
    norm_trajs: list[ActionTrajectory] = []
    rejected_unsupported_shell: list[dict[str, Any]] = []
    cmd_count = 0
    for idx, raw_cmd in enumerate(commands):
        if not isinstance(raw_cmd, str):
            continue
        cmd_str = raw_cmd.strip()
        if not cmd_str:
            continue
        cmd_count += 1
        redacted_cmd = _redact_text(cmd_str)
        segments, reject_reason = _split_compound_command_segments(
            redacted_cmd, posix_mode=posix_mode
        )
        if reject_reason is not None:
            rejected_unsupported_shell.append(
                {
                    "command_index": idx,
                    "reason": reject_reason,
                    "command_sha256": _sha256_text(cmd_str),
                }
            )
            continue
        if not segments:
            continue

        outcome: Mapping[str, Any] | None = None
        if outcomes_aligned and observed_outcomes is not None:
            candidate = observed_outcomes[idx]
            if isinstance(candidate, Mapping):
                outcome = candidate

        if outcome is not None:
            ec = outcome.get("exit_code")
            raw_prov = str(outcome.get("provenance") or "").strip()
            out_ok = (
                isinstance(ec, int)
                and not isinstance(ec, bool)
                and ec == 0
                and outcome.get("ok") is not False
                and outcome.get("succeeded") is not False
                and raw_prov == "live_execution"
            )
            if out_ok:
                traj_verified = True
                traj_provenance = "live_execution"
            else:
                traj_verified = False
                traj_provenance = (
                    raw_prov if raw_prov in {"dry_run", "synthetic_test"} else "dry_run"
                )
            step_outcomes_raw = outcome.get("step_outcomes")
            if not isinstance(step_outcomes_raw, Sequence) or isinstance(step_outcomes_raw, (str, bytes)):
                step_outcomes_raw = outcome.get("steps")
            step_outcomes = (
                step_outcomes_raw
                if isinstance(step_outcomes_raw, Sequence) and not isinstance(step_outcomes_raw, (str, bytes))
                else None
            )
        else:
            out_ok = False
            traj_verified = False
            traj_provenance = "dry_run"
            step_outcomes = None

        steps: list[TrajectoryStep] = []
        for seg in segments:
            try:
                raw_tokens = shlex.split(seg, posix=posix_mode)
            except ValueError:
                raw_tokens = seg.split()
            argv: list[str] = []
            for tok in raw_tokens:
                cleaned = tok
                if not posix_mode and len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
                    cleaned = cleaned[1:-1]
                argv.append(cleaned)
            if not argv:
                continue
            step_idx = len(steps)
            step_succeeded = out_ok
            if step_outcomes is not None and step_idx < len(step_outcomes):
                s_entry = step_outcomes[step_idx]
                if isinstance(s_entry, Mapping):
                    if s_entry.get("succeeded") is False or s_entry.get("ok") is False:
                        step_succeeded = False
                    elif "exit_code" in s_entry:
                        s_ec = s_entry.get("exit_code")
                        step_succeeded = (
                            isinstance(s_ec, int)
                            and not isinstance(s_ec, bool)
                            and s_ec == 0
                        )
            steps.append(
                TrajectoryStep(
                    step_index=step_idx,
                    modality="cli",
                    action="exec",
                    params={"argv": list(argv)},
                    cli_anchor=CliAnchor(argv=list(argv), expected_exit_code=0),
                    succeeded=step_succeeded,
                )
            )
        if not steps:
            continue
        traj = ActionTrajectory(
            trajectory_id=f"intercepted-{idx}-{_sha256_text(cmd_str)[:10]}",
            workflow_name=workflow_name,
            steps=steps,
            verified=traj_verified,
            provenance=traj_provenance,
            source_tier="cli_interceptor",
        )
        norm_trajs.append(normalize_trajectory(traj))

    has_live_evidence = (
        bool(norm_trajs)
        and observed_outcomes is not None
        and all(t.verified and t.provenance == "live_execution" for t in norm_trajs)
    )
    can_certify = has_live_evidence and step_executor is not None

    clusters = cluster_trajectories(
        norm_trajs,
        min_support=min_support,
        require_verified=True,
        require_live_provenance=True,
    )
    cluster_by_fp = {cluster.fingerprint: cluster for cluster in clusters}

    compiler_kwargs: dict[str, Any] = {
        "min_support": min_support,
        "require_verified": True,
        "require_live_provenance": True,
    }
    if store_dir is not None:
        compiler_kwargs["store_dir"] = Path(store_dir)
    compiler = CerebellumAutoCompiler(**compiler_kwargs)
    report = compiler.compile(
        trajectories=norm_trajs,
        persist=(store_dir is not None and can_certify),
    )

    primary_dag = report.compiled_dags[0] if report.compiled_dags else None
    replay_receipt = None
    replay_verified = False
    if primary_dag is not None and can_certify:
        matched_cluster = cluster_by_fp.get(primary_dag.fingerprint)
        sample_traj = (
            matched_cluster.trajectories[0]
            if matched_cluster is not None and matched_cluster.trajectories
            else (norm_trajs[0] if norm_trajs else None)
        )
        replay_inputs = _build_replay_inputs(primary_dag, sample_traj)
        replay_receipt = replay_compiled_cerebellum(
            primary_dag,
            step_executor=step_executor,
            inputs=replay_inputs,
        )
        replay_verified = (
            replay_receipt.status in {"ok", "healed"}
            and replay_receipt.steps_passed == replay_receipt.steps_total
        )

    consumer_receipt: dict[str, Any] | None = None
    if primary_dag is not None and can_certify and replay_verified:
        receipt_action = "deny"
        receipt_bypass: str | None = None
        consumer_receipt = {
            "changed": True,
            "provenance": "live_execution",
            "certified_by": "fractalpus.smartscripts.cerebellum_cells.compiler",
            "before": "ad_hoc_shell",
            "after": f"fractalpus smartscripts run {primary_dag.dag_id} --input repo_root=.",
            "receipt_id": primary_dag.dag_sha256,
        }
    elif primary_dag is None:
        receipt_action = "allow"
        receipt_bypass = "no_dag_compiled"
    elif not has_live_evidence:
        receipt_action = "allow"
        receipt_bypass = "unverified_observations"
    elif step_executor is None:
        receipt_action = "allow"
        receipt_bypass = "missing_step_executor"
    else:
        receipt_action = "allow"
        receipt_bypass = "replay_not_verified"

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    receipt = build_interception_decision_receipt(
        action=receipt_action,
        rule_id=workflow_name,
        target_id=primary_dag.dag_id if primary_dag is not None else workflow_name,
        replacement_command=(
            f"fractalpus smartscripts run {primary_dag.dag_id} --input repo_root=."
            if primary_dag is not None
            else None
        ),
        bypass_reason=receipt_bypass,
        latency_ms=elapsed_ms,
        identified_consumer="fractalpus.smartscripts.cerebellum_cells.compiler",
        activation_mechanism="fractalpus/smartscripts/adhoc_interceptor.py",
        consumer_receipt=consumer_receipt,
    )

    return {
        "workflow_name": workflow_name,
        "commands_count": cmd_count,
        "trajectories_count": len(norm_trajs),
        "clusters_count": len(clusters),
        "compiled_dags": list(report.compiled_dags),
        "compiled_dag": primary_dag,
        "dag_sha256": primary_dag.dag_sha256 if primary_dag is not None else None,
        "replay_verified": replay_verified,
        "replay_receipt": replay_receipt,
        "persisted_paths": list(report.persisted_paths),
        "rejected_unverified": list(report.rejected_unverified),
        "rejected_unsupported_shell": rejected_unsupported_shell,
        "blocked_tier_b": list(report.blocked_tier_b),
        "decision_contract": receipt["decision_contract"],
        "decision_effect": receipt["decision_effect"],
    }
