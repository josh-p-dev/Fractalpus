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
    "CommandSegment",
    "CommandFacts",
    "ThreeGearRouteReceipt",
    "clear_health_cache",
    "get_smartscript_health",
    "strip_quoted_message_args",
    "extract_command_facts",
    "load_adhoc_intent_router_dag",
    "route_command_3gear",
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

# ---------------------------------------------------------------------------
# 2b. S0 Pure-Python Quote-Aware Lexical Parser (Zero Semantic Intent Regex)
# ---------------------------------------------------------------------------

_CANONICAL_SINGLE_SUBCMDS: frozenset[str] = frozenset({"status", "architect", "board", "memory"})
_SIMPLE_EVERYDAY_CMDS: frozenset[str] = frozenset(
    {"git", "pytest", "cargo", "blood", "godot", "ls", "dir", "cat", "rg", "mkdir", "cp", "mv", "rm", "echo", "pwd"}
)
_SIMPLE_PS_READ_CMDS: frozenset[str] = frozenset({"get-childitem", "get-content"})
_LOOP_TOKENS: frozenset[str] = frozenset({"for", "foreach", "foreach-object", "while", "until"})
_SLEEP_TOKENS: frozenset[str] = frozenset({"sleep", "start-sleep", "time.sleep"})
_SENSITIVE_OPS_MARKERS: tuple[str, ...] = (
    ".ops/shifts",
    ".ops/graveyard",
    ".ops/memory",
    "done.json",
    "current.md",
    "mission.json",
    "pcp_card",
    "harvested_scars",
)
_MEMORY_PATH_MARKERS: tuple[str, ...] = (
    ".ops/graveyard",
    ".ops/memory",
    "harvested_scars",
)
_STATUS_ARTIFACT_MARKERS: tuple[str, ...] = (
    ".ops/shifts",
    "current.md",
    "mission.json",
    "done.json",
    "pcp_card",
)
_SHIFT_MUTATE_MARKERS: tuple[str, ...] = (
    ".ops/shifts",
    "shift_handoff",
    "pcp_card.json",
)
_SHIFT_WRITE_TOKENS: tuple[str, ...] = (
    "json.dump",
    "write_text",
    "set-content",
    "out-file",
    "convertto-json",
)
_CODE_GLOB_EXTS: tuple[str, ...] = (
    "*.py",
    "*.ts",
    "*.tsx",
    "*.js",
    "*.jsx",
    "*.rs",
    "*.go",
    "*.blood",
)
_ARCH_INTENT_WORDS: frozenset[str] = frozenset(
    {"monolith", "godfile", "loc", "lines", "imports", "symbol", "symbols", "coupling"}
)
_READONLY_SEARCH_CMDS: frozenset[str] = frozenset({"rg", "grep", "select-string", "findstr"})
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


@dataclass(frozen=True)
class CommandSegment:
    raw: str
    tokens: tuple[str, ...]
    executable: str
    subcommand: str
    args: tuple[str, ...]
    is_piped_from_prev: bool = False


@dataclass(frozen=True)
class CommandFacts:
    raw: str
    stripped: str
    segments: tuple[CommandSegment, ...]
    has_chain_sep: bool
    has_pipe: bool
    has_newline: bool
    has_loop: bool
    has_sleep: bool
    has_inline_interpreter: bool
    has_python_inline: bool
    is_canonical_fractalpus: bool
    is_readonly_search: bool
    is_simple_everyday: bool
    is_simple_python_script: bool
    is_simple_ps_read: bool
    touches_memory_path: bool
    touches_sensitive_ops_path: bool
    inline_bodies: tuple[str, ...]
    words: tuple[str, ...] = ()
    norm_stripped: str = ""


def _norm_exe(token: str) -> str:
    exe = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if exe.endswith(".exe"):
        exe = exe[:-4]
    return exe


def _norm_slashes(text: str) -> str:
    return text.replace("\\", "/").lower()


def _iter_word_tokens(text: str) -> list[str]:
    """Pure-Python identifier/word tokenizer (zero regex)."""
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch.isalnum() or ch in "_-":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in "_-"):
                j += 1
            out.append(text[i:j].lower())
            i = j
        else:
            i += 1
    return out


def _iter_code_tokens(text: str) -> list[str]:
    """Pure-Python token stream yielding words or single punctuation chars."""
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch.isalnum() or ch == "_":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            out.append(text[i:j].lower())
            i = j
        else:
            out.append(ch)
            i += 1
    return out


def _tokenize_segment(seg: str) -> list[str]:
    """Quote-aware tokenizer preserving literal arguments cleanly."""
    tokens: list[str] = []
    n = len(seg)
    j = 0
    while j < n:
        while j < n and seg[j].isspace():
            j += 1
        if j >= n:
            break
        buf: list[str] = []
        tok_quote: str | None = None
        while j < n:
            ch = seg[j]
            if tok_quote is not None:
                if tok_quote == '"' and ch == "\\" and j + 1 < n:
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
    return tokens


def _split_lexical_segments(command: str) -> tuple[list[tuple[str, bool]], bool, bool, bool, bool]:
    """Quote-aware split on unquoted ``;``, ``&&``, ``||``, ``|``, ``&``, newlines.

    Returns ``(segments_with_pipe_flag, has_chain_sep, has_pipe, has_newline, unclosed_quote)``.
    """
    segments: list[tuple[str, bool]] = []
    has_chain_sep = False
    has_pipe = False
    has_newline = False
    quote: str | None = None
    start = 0
    next_piped = False
    n = len(command)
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
        if ch in ("\r", "\n"):
            has_chain_sep = True
            has_newline = True
            part = command[start:i].strip()
            if part:
                segments.append((part, next_piped))
            i += 1
            start = i
            next_piped = False
            continue
        if ch == ";":
            has_chain_sep = True
            part = command[start:i].strip()
            if part:
                segments.append((part, next_piped))
            i += 1
            start = i
            next_piped = False
            continue
        if ch == "&":
            has_chain_sep = True
            part = command[start:i].strip()
            if part:
                segments.append((part, next_piped))
            i += 2 if (i + 1 < n and command[i + 1] == "&") else 1
            start = i
            next_piped = False
            continue
        if ch == "|":
            has_chain_sep = True
            is_or = i + 1 < n and command[i + 1] == "|"
            if not is_or:
                has_pipe = True
            part = command[start:i].strip()
            if part:
                segments.append((part, next_piped))
            i += 2 if is_or else 1
            start = i
            next_piped = not is_or
            continue
        i += 1

    tail = command[start:].strip()
    if tail:
        segments.append((tail, next_piped))
    return segments, has_chain_sep, has_pipe, has_newline, (quote is not None)


def _strip_env_prefix(tokens: Sequence[str]) -> int:
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    return idx


def _extract_git_subcommand(tokens: Sequence[str], start_idx: int) -> str:
    k = start_idx + 1
    while k < len(tokens):
        tok = tokens[k]
        if tok in _GIT_VALUE_FLAGS:
            k += 2
            continue
        if tok.startswith("-"):
            k += 1
            continue
        return tok.lower()
    return ""


def _is_canonical_fractalpus_segment(seg: CommandSegment) -> bool:
    idx = _strip_env_prefix(seg.tokens)
    if idx >= len(seg.tokens):
        return False
    exe = _norm_exe(seg.tokens[idx])
    if exe in ("python", "python3", "py") and idx + 2 < len(seg.tokens) and seg.tokens[idx + 1] == "-m":
        idx += 2
        exe = _norm_exe(seg.tokens[idx])
    if exe != "fractalpus":
        return False
    rest = [t.lower() for t in seg.tokens[idx + 1 :]]
    if not rest:
        return False
    if rest[0] in _CANONICAL_SINGLE_SUBCMDS:
        return True
    if rest[0] == "bus" and len(rest) >= 2 and rest[1] in ("directory", "inbox"):
        return True
    if rest[0] == "smartscripts" and len(rest) >= 2 and rest[1] == "run":
        return True
    if rest[0] == "evolve" and len(rest) >= 3 and rest[1] == "smartscripts" and rest[2] == "run":
        return True
    return False


def _is_readonly_search_command(
    raw_segments: Sequence[tuple[str, bool]],
    parsed_segments: Sequence[CommandSegment],
    has_non_pipe_chain: bool,
    unclosed_quote: bool,
    touches_memory_path: bool,
) -> bool:
    """Return True for standalone read-only search/inspect commands (non-memory).

    Prevents quoted search literals like ``git grep "rotate-shift"`` from
    triggering semantic operational rules such as ``shift-rotate``.
    """
    if touches_memory_path or has_non_pipe_chain or unclosed_quote or not parsed_segments:
        return False
    lead = parsed_segments[0]
    if not lead.tokens:
        return False
    if lead.executable in _READONLY_SEARCH_CMDS:
        return True
    if lead.executable == "git" and lead.subcommand in _READONLY_GIT_SUBCMDS:
        return True
    return False


def extract_command_facts(command: str) -> CommandFacts:
    """Parse ``command`` into structured S0 lexical facts (zero semantic regexes)."""
    stripped = strip_quoted_message_args(command) if command else ""
    raw_segs, has_chain_sep, has_pipe, has_newline, unclosed_quote = _split_lexical_segments(stripped)

    parsed_segs: list[CommandSegment] = []
    inline_bodies: list[str] = []
    has_python_inline = False
    has_inline_interpreter = False
    has_loop = False
    has_sleep = False

    norm_full = _norm_slashes(stripped)
    touches_memory_path = any(m in norm_full for m in _MEMORY_PATH_MARKERS)
    touches_sensitive_ops_path = any(m in norm_full for m in _SENSITIVE_OPS_MARKERS)

    for seg_raw, is_piped in raw_segs:
        toks = _tokenize_segment(seg_raw)
        idx = _strip_env_prefix(toks)
        exe = _norm_exe(toks[idx]) if idx < len(toks) else ""
        if exe == "git":
            subcmd = _extract_git_subcommand(toks, idx)
        elif idx + 1 < len(toks):
            subcmd = toks[idx + 1].lower()
        else:
            subcmd = ""
        seg = CommandSegment(
            raw=seg_raw,
            tokens=tuple(toks),
            executable=exe,
            subcommand=subcmd,
            args=tuple(toks[idx + 1 :]),
            is_piped_from_prev=is_piped,
        )
        parsed_segs.append(seg)

        # Detect inline interpreter invocations & collect body text
        low_toks = [t.lower() for t in toks[idx:]]
        if exe in ("python", "python3", "py") and len(low_toks) >= 2 and low_toks[1] == "-c":
            has_python_inline = True
            has_inline_interpreter = True
            if len(toks[idx:]) >= 3:
                inline_bodies.append(toks[idx + 2])
        elif exe in ("powershell", "pwsh") and any(t in ("-c", "-command") for t in low_toks[1:4]):
            has_inline_interpreter = True
            for k in range(1, len(toks[idx:])):
                if low_toks[k] in ("-c", "-command") and k + 1 < len(toks[idx:]):
                    inline_bodies.append(toks[idx + k + 1])
                    break
        elif any(t == "foreach-object" for t in low_toks):
            has_inline_interpreter = True

        # Detect loop / sleep tokens at command/word level
        if exe in _LOOP_TOKENS or any(t in _LOOP_TOKENS for t in low_toks):
            has_loop = True
        if exe in _SLEEP_TOKENS or any(t in _SLEEP_TOKENS for t in low_toks):
            has_sleep = True

    if not has_loop:
        seg_words = _iter_word_tokens(" ".join(inline_bodies)) if inline_bodies else []
        if any(w in _LOOP_TOKENS for w in seg_words):
            has_loop = True
    if not has_sleep:
        low_s = stripped.lower()
        if "start-sleep" in low_s or "time.sleep" in low_s:
            has_sleep = True
        elif any(w == "sleep" for w in (_iter_word_tokens(" ".join(inline_bodies)) if inline_bodies else [])):
            has_sleep = True
    if not has_inline_interpreter and "subprocess" in stripped.lower():
        has_inline_interpreter = True

    # Identify non-pipe chaining (``;``, ``&&``, ``||``, ``&``, newline)
    has_non_pipe_chain = has_newline
    if not has_non_pipe_chain and has_chain_sep:
        has_non_pipe_chain = any(not is_piped for _, is_piped in raw_segs[1:])

    lead_seg = parsed_segs[0] if parsed_segs else None
    is_canonical = bool(lead_seg and _is_canonical_fractalpus_segment(lead_seg))
    is_readonly = _is_readonly_search_command(
        raw_segs, parsed_segs, has_non_pipe_chain, unclosed_quote, touches_memory_path
    )
    is_single_no_loop = (not has_chain_sep) and (not has_loop) and (not has_inline_interpreter)
    is_simple_everyday = bool(
        is_single_no_loop and lead_seg is not None and lead_seg.executable in _SIMPLE_EVERYDAY_CMDS
    )
    is_simple_ps_read = bool(
        is_single_no_loop and lead_seg is not None and lead_seg.executable in _SIMPLE_PS_READ_CMDS
    )
    is_simple_py_script = False
    if is_single_no_loop and lead_seg is not None and lead_seg.executable in ("python", "python3", "py"):
        if lead_seg.args and lead_seg.args[0].lower() != "-c" and lead_seg.args[0].lower().endswith(".py"):
            is_simple_py_script = True

    # Lazy: only compute full word list when needed by matchers (keeps fast-allow ultra-cheap)
    return CommandFacts(
        raw=command,
        stripped=stripped,
        segments=tuple(parsed_segs),
        has_chain_sep=has_chain_sep,
        has_pipe=has_pipe,
        has_newline=has_newline,
        has_loop=has_loop,
        has_sleep=has_sleep,
        has_inline_interpreter=has_inline_interpreter,
        has_python_inline=has_python_inline,
        is_canonical_fractalpus=is_canonical,
        is_readonly_search=is_readonly,
        is_simple_everyday=is_simple_everyday,
        is_simple_python_script=is_simple_py_script,
        is_simple_ps_read=is_simple_ps_read,
        touches_memory_path=touches_memory_path,
        touches_sensitive_ops_path=touches_sensitive_ops_path,
        inline_bodies=tuple(inline_bodies),
        words=(),
        norm_stripped=norm_full,
    )


def _has_phrase(tokens: Sequence[str], phrase: tuple[str, ...]) -> bool:
    """Return True if consecutive ``phrase`` words appear in ``tokens``."""
    plen = len(phrase)
    if plen == 0 or len(tokens) < plen:
        return False
    first = phrase[0]
    for i in range(len(tokens) - plen + 1):
        if tokens[i] == first and tuple(tokens[i : i + plen]) == phrase:
            return True
    return False


def _count_phrase(tokens: Sequence[str], phrase: tuple[str, ...]) -> int:
    plen = len(phrase)
    if plen == 0 or len(tokens) < plen:
        return 0
    first = phrase[0]
    count = 0
    i = 0
    limit = len(tokens) - plen
    while i <= limit:
        if tokens[i] == first and tuple(tokens[i : i + plen]) == phrase:
            count += 1
            i += plen
        else:
            i += 1
    return count


def _counts_python_lines(command: str) -> bool:
    """Recognize line sources inside their own counter in a single linear pass."""
    low = command.lower()
    if ".count('\\n')" in low or '.count("\\n")' in low:
        return True
    if ".count( '\\n' )" in low or '.count( "\\n" )' in low:
        return True

    stack: list[str] = []
    previous = ""
    line_source = False
    for token in _iter_code_tokens(command):
        if line_source and token in (")", "for", "if"):
            return True
        line_source = False
        context = stack[-1] if stack else ""
        if token in ("(", "[", "{"):
            stack.append(previous if token == "(" else "")
        elif token in (")", "]", "}") and stack:
            call = stack.pop()
            parent = stack[-1] if stack else ""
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


def _facts_for(stripped: str, raw: str, facts: CommandFacts | None = None) -> CommandFacts:
    return facts if facts is not None else extract_command_facts(raw or stripped)


def _all_words(facts: CommandFacts) -> Sequence[str]:
    return facts.words if facts.words else _iter_word_tokens(facts.stripped)


def _has_open_write_mode(text: str) -> bool:
    low = text.lower()
    idx = 0
    while True:
        pos = low.find("open(", idx)
        if pos == -1:
            pos = low.find("open (", idx)
        if pos == -1:
            return False
        end = low.find(")", pos)
        if end == -1:
            end = len(low)
        snippet = low[pos:end]
        if any(tok in snippet for tok in ("'w", '"w', "'a", '"a')):
            return True
        idx = pos + 5


def _match_merge_closeout(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    words = _all_words(f)
    has_gh_pr_merge = _has_phrase(words, ("gh", "pr", "merge"))
    if has_gh_pr_merge and f.has_chain_sep:
        if (
            _has_phrase(words, ("git", "worktree", "remove"))
            or _has_phrase(words, ("git", "worktree", "prune"))
            or _has_phrase(words, ("git", "pull"))
            or _has_phrase(words, ("gh", "issue", "close"))
            or _has_phrase(words, ("git", "branch", "-d"))
            or _has_phrase(words, ("bus", "retire"))
        ):
            return True
    if f.has_inline_interpreter and (has_gh_pr_merge or _has_phrase(words, ("pr", "merge"))):
        if (
            "worktree" in words
            or _has_phrase(words, ("issue", "close"))
            or _has_phrase(words, ("branch", "-d"))
            or _has_phrase(words, ("bus", "retire"))
        ):
            return True
    return False


def _match_retire_and_prune(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    words = _all_words(f)
    has_wt_prune = _has_phrase(words, ("worktree", "remove")) or _has_phrase(words, ("worktree", "prune"))
    if _has_phrase(words, ("bus", "retire")) and has_wt_prune:
        return True
    if (f.has_inline_interpreter or f.has_loop) and "retire" in words:
        if has_wt_prune or _has_phrase(words, ("branch", "-d")):
            return True
    return False


def _match_seed_epic_tree(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    words = _all_words(f)
    count = _count_phrase(words, ("gh", "issue", "create"))
    if count >= 2:
        return True
    if count >= 1:
        if f.has_loop:
            return True
        if f.has_inline_interpreter and any(
            w in words for w in ("sub_issues", "addsubissue", "sub-issue", "epic")
        ):
            return True
    return False


def _match_pre_pr_verify(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    words = _all_words(f)
    word_set = set(words)
    has_theater = ("anti_theater" in word_set) or ("anti_theater_guard" in word_set)
    has_hygiene = ("public_hygiene" in word_set) or ("check_public_hygiene" in word_set)
    has_pytest = "pytest" in word_set
    has_lint = any(w in word_set for w in ("ruff", "mypy", "flake8", "pre-pr", "pre_pr"))

    if (has_theater and has_hygiene) or (has_theater and has_pytest) or (has_hygiene and has_pytest):
        return True
    if f.has_inline_interpreter:
        score = int(has_theater) + int(has_hygiene) + int(has_pytest) + int(has_lint)
        if score >= 2:
            return True
    return False


def _match_ci_unblock(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    words = _all_words(f)
    has_ci_view = (
        _has_phrase(words, ("gh", "run", "view"))
        or _has_phrase(words, ("gh", "pr", "checks"))
        or _has_phrase(words, ("gh", "run", "list"))
    )
    if has_ci_view and _has_phrase(words, ("gh", "run", "rerun")):
        return True
    if f.has_loop and f.has_sleep and has_ci_view:
        return True
    return False


def _match_shift_rotate(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    norm = _norm_slashes(f.stripped)
    if not any(m in norm for m in _SHIFT_MUTATE_MARKERS):
        return False
    words = _all_words(f)
    if not (_has_phrase(words, ("bus", "launch")) or _has_phrase(words, ("bus", "retire"))):
        return False
    if f.has_inline_interpreter:
        return True
    return any(tok in norm for tok in _SHIFT_WRITE_TOKENS) or _has_open_write_mode(f.stripped)


def _match_fractalpus_status(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    norm = _norm_slashes(f.stripped)
    has_status_artifact = (
        any(m in norm for m in _STATUS_ARTIFACT_MARKERS)
        or "shifts" in _iter_word_tokens(f.stripped)
    )
    if f.has_python_inline and has_status_artifact:
        if any(tok in norm for tok in ("json.load", "json.loads", "read_text", "open(")):
            return True
    # PowerShell status inspection: Get-Content/gc/cat + status artifact + ConvertFrom-Json
    if has_status_artifact and "convertfrom-json" in norm:
        words = _all_words(f)
        if any(w in words for w in ("get-content", "gc", "cat")):
            return True
    if f.has_loop and f.has_sleep and ("done.json" in norm or ".ops/shifts" in norm):
        return True
    return False


def _match_fractalpus_architect_scan(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    if f.touches_memory_path:
        return False
    norm = _norm_slashes(f.stripped)
    words = _all_words(f)
    has_line_count = _has_phrase(words, ("measure-object", "-line")) or _has_phrase(words, ("wc", "-l"))
    has_code_glob = any(ext in norm for ext in _CODE_GLOB_EXTS)
    has_arch_intent = (
        any(w in _ARCH_INTENT_WORDS for w in words)
        or "god-file" in norm
        or "god_file" in norm
        or "god file" in norm
        or "import ast" in norm
        or "ast.parse" in norm
    )
    if has_line_count:
        return has_arch_intent or has_code_glob
    if f.has_inline_interpreter and any(tok in norm for tok in ("ast.parse", "os.walk", "rglob(")):
        if has_arch_intent or _counts_python_lines(f.stripped):
            return True
    return False


def _match_fractalpus_memory_query(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    if not f.touches_memory_path:
        return False
    if f.has_inline_interpreter:
        return True
    words = _all_words(f)
    return any(w in words for w in ("get-content", "select-string", "get-childitem"))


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


_FACT_AWARE_MATCHERS: frozenset[Any] = frozenset({
    _match_merge_closeout,
    _match_retire_and_prune,
    _match_seed_epic_tree,
    _match_pre_pr_verify,
    _match_ci_unblock,
    _match_shift_rotate,
    _match_fractalpus_status,
    _match_fractalpus_architect_scan,
    _match_fractalpus_memory_query,
})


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


def _is_readonly_search_or_inspect_command(command: str) -> bool:
    """Return True for standalone read-only search/inspect commands (non-memory)."""
    return extract_command_facts(command).is_readonly_search


def _is_fast_allowed(command: str, facts: CommandFacts | None = None) -> bool:
    f = facts if facts is not None else extract_command_facts(command)
    if f.is_canonical_fractalpus:
        return not f.has_chain_sep
    if f.is_readonly_search:
        return True
    if f.is_simple_everyday or f.is_simple_python_script:
        return True
    if f.is_simple_ps_read and not f.touches_sensitive_ops_path:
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
            if "--input repo_root=." in cmd:
                cmd = cmd.replace("--input repo_root=.", formatted_repo, 1)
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
    enable_live_s1: bool = False,
    enable_live_s2: bool = False,
) -> InterceptionDecision:
    """Evaluate a shell command against SmartScript & CLI organ interception rules.

    Hot path uses S0 pure-Python lexical parsing (<2ms median). Set
    ``enable_live_s1=True`` / ``enable_live_s2=True`` to invoke the 3-Gear
    SmartScript v2 DAG for ambiguous commands. Strictly fail-open.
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

        # S0 lexical parse once per command (zero semantic intent regexes)
        facts = extract_command_facts(command)

        # Fast pre-filter before any heavy matching or disk I/O
        if _is_fast_allowed(command, facts=facts):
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

        stripped = facts.stripped
        # Populate words once for all rule matchers instead of re-parsing 9x.
        eval_facts = CommandFacts(
            raw=facts.raw,
            stripped=facts.stripped,
            segments=facts.segments,
            has_chain_sep=facts.has_chain_sep,
            has_pipe=facts.has_pipe,
            has_newline=facts.has_newline,
            has_loop=facts.has_loop,
            has_sleep=facts.has_sleep,
            has_inline_interpreter=facts.has_inline_interpreter,
            has_python_inline=facts.has_python_inline,
            is_canonical_fractalpus=facts.is_canonical_fractalpus,
            is_readonly_search=facts.is_readonly_search,
            is_simple_everyday=facts.is_simple_everyday,
            is_simple_python_script=facts.is_simple_python_script,
            is_simple_ps_read=facts.is_simple_ps_read,
            touches_memory_path=facts.touches_memory_path,
            touches_sensitive_ops_path=facts.touches_sensitive_ops_path,
            inline_bodies=facts.inline_bodies,
            words=tuple(_iter_word_tokens(stripped)),
            norm_stripped=facts.norm_stripped,
        )

        matched_rule: InterceptionRule | None = None
        for rule in INTERCEPTION_RULES:
            matcher_fn = rule.matcher
            if matcher_fn in _FACT_AWARE_MATCHERS:
                if matcher_fn(stripped, command, eval_facts):  # type: ignore[call-arg]
                    matched_rule = rule
                    break
            elif matcher_fn(stripped, command):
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
            if enable_live_s1 and not facts.is_readonly_search:
                route = route_command_3gear(
                    command,
                    ws_root=ws_root,
                    ops_dir=ops_dir,
                    mode=eff_mode,
                    env=active_env,
                    enable_s1=True,
                    enable_s2=enable_live_s2,
                    _skip_s0=True,
                    _facts=facts,
                )
                if route.matched and route.target_id:
                    return InterceptionDecision(
                        action=route.action,
                        matched=True,
                        rule_id=route.rule_id or route.target_id,
                        target_id=route.target_id,
                        replacement_command=route.replacement_command,
                        mcp_tool=None,
                        reason=route.reason,
                        mode=eff_mode,
                        bypass_reason=None,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                    )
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


# ---------------------------------------------------------------------------
# 4. 3-Gear SmartScript v2 Router (S0 Lexical -> S1 Jev -> S2 OpenRouter)
# ---------------------------------------------------------------------------

_ROUTER_DAG_REL_PATH = Path("smartscripts") / "adhoc_intent_router.smartscript.json"
_REPO_ROOT_FALLBACK = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class ThreeGearRouteReceipt:
    engine: str
    dag_id: str
    action: str  # "allow" | "deny" | "advisory"
    matched: bool
    rule_id: str | None
    target_id: str | None
    replacement_command: str | None
    reason: str
    gear_used: str  # "s0_lexical" | "s0_exact" | "s1_jev" | "s2_openrouter" | "none"
    latency_ms: float
    jev_call_id: str | None = None
    jev_model: str | None = None
    jev_latency_ms: float | None = None
    jev_choice: str | None = None
    jev_confidence: float | None = None
    openrouter_model: str | None = None
    cache_hit: bool = False
    s2_explanation: str | None = None
    s2_suggestion: str | None = None
    tool_calls: tuple[dict[str, Any], ...] = ()
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "dag_id": self.dag_id,
            "action": self.action,
            "matched": self.matched,
            "rule_id": self.rule_id,
            "target_id": self.target_id,
            "replacement_command": self.replacement_command,
            "reason": self.reason,
            "gear_used": self.gear_used,
            "latency_ms": self.latency_ms,
            "jev_call_id": self.jev_call_id,
            "jev_model": self.jev_model,
            "jev_latency_ms": self.jev_latency_ms,
            "jev_choice": self.jev_choice,
            "jev_confidence": self.jev_confidence,
            "openrouter_model": self.openrouter_model,
            "cache_hit": self.cache_hit,
            "s2_explanation": self.s2_explanation,
            "s2_suggestion": self.s2_suggestion,
            "tool_calls": list(self.tool_calls),
            "fallback_reason": self.fallback_reason,
        }


def load_adhoc_intent_router_dag(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Load the ``smartscripts/adhoc_intent_router.smartscript.json`` DAG definition."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root) / _ROUTER_DAG_REL_PATH)
    candidates.append(_REPO_ROOT_FALLBACK / _ROUTER_DAG_REL_PATH)
    for path in candidates:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    raise FileNotFoundError(f"SmartScript DAG not found: {_ROUTER_DAG_REL_PATH}")


def _resolve_jev_model() -> str:
    """Resolve hosted Jev model slug from SSOT (zero hardcoded model literals)."""
    try:
        from scripts import config_loader as _cfg_loader

        slug = getattr(_cfg_loader, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
        load_cfg = getattr(_cfg_loader, "load_config", None)
        if callable(load_cfg):
            cfg = load_cfg()
            if isinstance(cfg, Mapping):
                jev_cfg = cfg.get("jev")
                if isinstance(jev_cfg, Mapping):
                    cfg_model = jev_cfg.get("model")
                    if isinstance(cfg_model, str) and cfg_model.strip():
                        return cfg_model.strip()
    except Exception:
        pass
    try:
        from fractalpus import jev_adapter as _ja

        return str(getattr(_ja, "DEFAULT_MODEL", "")).strip()
    except Exception:
        return ""


def _resolve_openrouter_floor_model() -> str:
    """Resolve OpenRouter floor model slug from SSOT (zero hardcoded model literals)."""
    from fractalpus.intel.openrouter_client import OPENROUTER_DEEPSEEK_V41_1214_MODEL

    base = str(OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()
    return base if base.endswith(":floor") else f"{base}:floor"


def _run_s1_jev_gate(
    command: str,
    facts: CommandFacts,
    healthy_ids: list[str],
    ops_dir: Path | None,
) -> dict[str, Any]:
    """Invoke hosted Jev S1 ``noul`` + ``choice`` gate for ambiguous shell commands."""
    t0 = time.perf_counter()
    model = _resolve_jev_model()
    if not healthy_ids:
        return {
            "ok": False,
            "jev_model": model or None,
            "fallback_reason": "no_healthy_smartscripts",
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }
    try:
        from fractalpus import jev_adapter as _ja
    except Exception as exc:
        return {
            "ok": False,
            "jev_model": model or None,
            "fallback_reason": f"jev_adapter_unavailable:{type(exc).__name__}",
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    criteria: dict[str, str] = {
        "none_benign": "Read-only search, inspection, build, or ordinary single dev command that should NOT be redirected."
    }
    for sid in healthy_ids:
        criteria[sid] = f"Operational workflow matching the '{sid}' SmartScript."

    state = {
        "task": "adhoc_intent_router_s1",
        "command": _redact_text(command)[:2000],
        "executable": facts.segments[0].executable if facts.segments else "",
        "subcommand": facts.segments[0].subcommand if facts.segments else "",
        "has_chain_sep": facts.has_chain_sep,
        "has_loop": facts.has_loop,
        "has_inline_interpreter": facts.has_inline_interpreter,
        "is_readonly_search": facts.is_readonly_search,
    }
    questions = [
        {
            "id": "is_operational_workflow",
            "type": "noul",
            "instructions": (
                "Is this shell command performing a multi-step operational workflow "
                "that should be routed to a compiled SmartScript rather than a benign command?"
            ),
        },
        {
            "id": "target_smartscript",
            "type": "choice",
            "instructions": "Select the best matching healthy SmartScript or none_benign.",
            "criteria": criteria,
        },
    ]
    ledger_path = (ops_dir / "jev_receipts.jsonl") if ops_dir is not None else None
    try:
        decision = _ja.ask_pack(
            state,
            questions,
            model=model or None,
            caller_scope="fractalpus.smartscripts.adhoc_intent_router.s1",
            receipt_ledger_path=ledger_path,
            emit_receipt=ledger_path is not None,
        )
    except Exception as exc:
        return {
            "ok": False,
            "jev_model": model or None,
            "fallback_reason": f"jev_call_failed:{type(exc).__name__}",
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    elapsed = (time.perf_counter() - t0) * 1000.0
    if getattr(decision, "status", None) != "ok":
        return {
            "ok": False,
            "jev_model": getattr(decision, "model", None) or model or None,
            "jev_call_id": getattr(decision, "call_id", None),
            "fallback_reason": (
                getattr(decision, "fallback_reason", None)
                or getattr(decision, "error_code", None)
                or f"jev_status_{getattr(decision, 'status', 'unknown')}"
            ),
            "latency_ms": elapsed,
        }

    raw_answer = getattr(decision, "answer", None)
    if isinstance(raw_answer, Mapping) and isinstance(raw_answer.get("answers"), Mapping):
        answers: Mapping[str, Any] = raw_answer["answers"]
    elif isinstance(raw_answer, Mapping):
        answers = raw_answer
    else:
        fallback_answers = getattr(decision, "answers", None)
        answers = fallback_answers if isinstance(fallback_answers, Mapping) else {}
    op_ans = answers.get("is_operational_workflow")
    ch_ans = answers.get("target_smartscript")

    choice_val: str | None = None
    choice_conf: float | None = None
    raw_top_conf = getattr(decision, "confidence", None)
    if isinstance(raw_top_conf, (int, float)) and not isinstance(raw_top_conf, bool):
        choice_conf = float(raw_top_conf)

    if isinstance(ch_ans, str) and ch_ans.strip():
        choice_val = ch_ans.strip()
    elif isinstance(ch_ans, Mapping):
        raw_c = ch_ans.get("choice") or ch_ans.get("value") or ch_ans.get("label")
        if isinstance(raw_c, str):
            choice_val = raw_c.strip()
        raw_conf = ch_ans.get("confidence") or ch_ans.get("probability")
        if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
            choice_conf = float(raw_conf)
    elif hasattr(ch_ans, "choice"):
        choice_val = str(getattr(ch_ans, "choice") or "").strip() or None
        raw_conf = getattr(ch_ans, "probability", None) or getattr(ch_ans, "confidence", None)
        if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
            choice_conf = float(raw_conf)

    is_op = False
    if isinstance(op_ans, bool):
        is_op = op_ans
    elif isinstance(op_ans, (int, float)) and not isinstance(op_ans, bool):
        is_op = float(op_ans) >= 0.5
    elif isinstance(op_ans, str):
        s_op = op_ans.strip().lower()
        try:
            is_op = float(s_op) >= 0.5
        except ValueError:
            is_op = s_op in {"yes", "true", "1"}
    elif isinstance(op_ans, Mapping):
        noul_val = op_ans.get("noul")
        prob = noul_val if isinstance(noul_val, (int, float)) and not isinstance(noul_val, bool) else op_ans.get("probability")
        val = op_ans.get("value")
        is_op = bool(val is True or (isinstance(prob, (int, float)) and not isinstance(prob, bool) and float(prob) >= 0.5))
    elif hasattr(op_ans, "noul"):
        noul_val = getattr(op_ans, "noul", None)
        is_op = bool(isinstance(noul_val, (int, float)) and not isinstance(noul_val, bool) and float(noul_val) >= 0.5)
    elif hasattr(op_ans, "probability"):
        prob = getattr(op_ans, "probability", None)
        is_op = bool(isinstance(prob, (int, float)) and not isinstance(prob, bool) and float(prob) >= 0.5)

    escalate_s2 = bool(
        is_op and (choice_val is None or choice_val == "none_benign" or (choice_conf is not None and choice_conf < 0.75))
    )
    resolved_model = (
        getattr(decision, "answered_model", None)
        or getattr(decision, "requested_model", None)
        or getattr(decision, "model", None)
        or model
        or None
    )
    return {
        "ok": True,
        "jev_call_id": getattr(decision, "call_id", None),
        "jev_model": resolved_model,
        "jev_latency_ms": float(getattr(decision, "latency_ms", None) or elapsed),
        "jev_choice": choice_val,
        "jev_confidence": choice_conf,
        "is_operational": is_op,
        "escalate_s2": escalate_s2,
        "latency_ms": elapsed,
    }


def _collect_architectural_context(
    ws_root: Path | None,
    ops_dir: Path | None,
    healthy_ids: list[str],
) -> dict[str, Any]:
    """Assemble cross-file neighborhood context for curious S2 reasoning."""
    ctx: dict[str, Any] = {
        "healthy_smartscripts": list(healthy_ids),
        "dag_loaded": False,
        "recent_git_log": [],
    }
    try:
        dag = load_adhoc_intent_router_dag(ws_root)
        ctx["dag_loaded"] = True
        ctx["dag_id"] = dag.get("id")
        ctx["dag_nodes"] = [n.get("id") for n in dag.get("nodes", []) if isinstance(n, Mapping)]
    except Exception:
        pass
    if ops_dir is not None:
        idx_path = ops_dir / "smartscripts" / "capability_index.json"
        if idx_path.is_file():
            try:
                ctx["capability_index"] = json.loads(idx_path.read_text(encoding="utf-8"))
            except Exception:
                pass
    if ws_root is not None and (ws_root / ".git").exists():
        import subprocess

        from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

        try:
            proc = subprocess.run(
                ["git", "-C", str(ws_root), "log", "-n", "10", "--oneline"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                ctx["recent_git_log"] = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        except Exception:
            pass
    return ctx


def _build_curiosity_tools(ws_root: Path | None) -> dict[str, Callable[..., Any]]:
    """Build repo-scoped read-only exploration tools for curious S2."""
    root = ws_root.resolve() if ws_root is not None else _REPO_ROOT_FALLBACK.resolve()

    def _safe_path(rel: str) -> Path | None:
        try:
            cand = (root / rel).resolve()
            if cand == root or root in cand.parents:
                return cand
        except Exception:
            pass
        return None

    def read_file(path: str, max_chars: int = 8000) -> str:
        p = _safe_path(path)
        if p is None or not p.is_file():
            return f"error: unreadable path {path}"
        return p.read_text(encoding="utf-8", errors="replace")[:max_chars]

    def list_files(subdir: str = ".") -> list[str]:
        p = _safe_path(subdir)
        if p is None or not p.is_dir():
            return []
        return sorted(child.name for child in p.iterdir())[:200]

    def search_code(query: str, subdir: str = ".") -> list[str]:
        p = _safe_path(subdir)
        if p is None or not query:
            return []
        hits: list[str] = []
        q_low = query.lower()
        for f in p.rglob("*.py"):
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for idx, line in enumerate(text.splitlines(), 1):
                if q_low in line.lower():
                    hits.append(f"{f.relative_to(root)}:{idx}: {line.strip()[:160]}")
                    if len(hits) >= 40:
                        return hits
        return hits

    def git_log(limit: int = 10) -> list[str]:
        import subprocess

        from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "log", "-n", str(max(1, min(limit, 50))), "--oneline"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            return proc.stdout.splitlines() if proc.returncode == 0 else []
        except Exception:
            return []

    return {
        "read_file": read_file,
        "list_files": list_files,
        "search_code": search_code,
        "git_log": git_log,
    }


def _run_s2_openrouter_explain(
    command: str,
    facts: CommandFacts,
    healthy_ids: list[str],
    ws_root: Path | None,
    ops_dir: Path | None,
    s1_verdict: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Delegate to SmartScriptAgenticEngine if available; else thin OpenRouterClient shim."""
    t0 = time.perf_counter()
    # 1. DRY Composability: delegate to shared engine when landed on main.
    try:
        from fractalpus.smartscripts.agentic_engine import (  # type: ignore[import-not-found]
            SmartScriptAgenticEngine,
        )

        engine = SmartScriptAgenticEngine(repo_root=ws_root or _REPO_ROOT_FALLBACK)
        dag = load_adhoc_intent_router_dag(ws_root)
        res = engine.run(
            dag,
            inputs={
                "command": _redact_text(command),
                "healthy_smartscripts": healthy_ids,
                "s1_verdict": dict(s1_verdict or {}),
            },
        )
        if isinstance(res, Mapping):
            return {
                "ok": True,
                "openrouter_model": res.get("openrouter_model"),
                "cache_hit": bool(res.get("cache_hit", False)),
                "s2_explanation": res.get("explanation") or res.get("s2_explanation"),
                "s2_suggestion": res.get("suggestion") or res.get("s2_suggestion"),
                "tool_calls": list(res.get("tool_calls") or []),
                "latency_ms": (time.perf_counter() - t0) * 1000.0,
            }
    except ImportError:
        pass
    except Exception:
        pass

    # 2. Thin adapter shim over OpenRouterClient with SHA-256 disk cache + curiosity tools.
    try:
        from fractalpus.intel.openrouter_client import OpenRouterClient
    except Exception as exc:
        return {
            "ok": False,
            "fallback_reason": f"openrouter_unavailable:{type(exc).__name__}",
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    model = _resolve_openrouter_floor_model()
    cache_dir = (ops_dir / "cache") if ops_dir is not None else (_REPO_ROOT_FALLBACK / ".ops" / "cache")
    client = OpenRouterClient(
        default_model=model,
        cache_path=cache_dir / "adhoc_intent_router_s2.sqlite",
    )
    if not client.has_api_key():
        return {
            "ok": False,
            "openrouter_model": model,
            "fallback_reason": "openrouter_api_key_missing",
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    arch_ctx = _collect_architectural_context(ws_root, ops_dir, healthy_ids)
    tools = _build_curiosity_tools(ws_root)
    tool_calls_log: list[dict[str, Any]] = []
    if facts.is_readonly_search is False and ws_root is not None:
        # Ground context with one deterministic read-only peek so S2 sees live repo state.
        recent = tools["git_log"](5)
        tool_calls_log.append({"tool": "git_log", "args": {"limit": 5}, "count": len(recent)})

    prompt = json.dumps(
        {
            "task": "Classify whether this shell command should route to a healthy SmartScript.",
            "command": _redact_text(command)[:2000],
            "s0_executable": facts.segments[0].executable if facts.segments else "",
            "s0_subcommand": facts.segments[0].subcommand if facts.segments else "",
            "s1_verdict": dict(s1_verdict or {}),
            "healthy_smartscripts": healthy_ids,
            "architectural_context": arch_ctx,
            "response_schema": {
                "target_id": "string or null",
                "explanation": "string",
                "suggestion": "string",
            },
        },
        ensure_ascii=False,
    )
    try:
        resp = client.chat_json(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are the Fractalpus 3-Gear Ad-Hoc Intent Router S2 explainer. "
                        "Distinguish read-only searches and quoted literals from real operational workflows. "
                        "Return strict JSON matching response_schema."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            model=model,
        )
    except Exception as exc:
        return {
            "ok": False,
            "openrouter_model": model,
            "fallback_reason": f"openrouter_call_failed:{type(exc).__name__}",
            "tool_calls": tool_calls_log,
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    parsed = getattr(resp, "parsed", None) if not isinstance(resp, Mapping) else resp.get("parsed")
    if not isinstance(parsed, Mapping):
        parsed = resp if isinstance(resp, Mapping) else {}
    raw_cache_hit = (
        getattr(resp, "cache_hit", False)
        if not isinstance(resp, Mapping)
        else bool(resp.get("cache_hit", False))
    )
    return {
        "ok": True,
        "openrouter_model": getattr(resp, "model", None) or model,
        "cache_hit": bool(raw_cache_hit),
        "s2_explanation": parsed.get("explanation"),
        "s2_suggestion": parsed.get("suggestion"),
        "target_id": parsed.get("target_id"),
        "tool_calls": tool_calls_log,
        "latency_ms": (time.perf_counter() - t0) * 1000.0,
    }


def route_command_3gear(
    command: str,
    *,
    ws_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    mode: str | None = None,
    env: Mapping[str, str] | None = None,
    enable_s1: bool = True,
    enable_s2: bool = False,
    s1_runner: Callable[[str, CommandFacts, list[str], Path | None], Mapping[str, Any]] | None = None,
    s2_runner: Callable[..., Mapping[str, Any]] | None = None,
    _skip_s0: bool = False,
    _facts: CommandFacts | None = None,
) -> ThreeGearRouteReceipt:
    """Execute the 3-Gear ``adhoc-intent-router`` SmartScript DAG (S0 -> S1 -> S2)."""
    t0 = time.perf_counter()
    active_env: Mapping[str, str] = os.environ if env is None else env
    root_path, ops_path = _resolve_paths(ws_root, ops_dir)
    facts = _facts if _facts is not None else extract_command_facts(command)

    if not _skip_s0:
        s0 = evaluate_shell_command(
            command,
            ws_root=ws_root,
            ops_dir=ops_dir,
            mode=mode,
            env=active_env,
            write_ledger=False,
        )
        if s0.matched or s0.bypass_reason is not None:
            return ThreeGearRouteReceipt(
                engine="3gear_smartscript_v2",
                dag_id="adhoc-intent-router",
                action=s0.action,
                matched=s0.matched,
                rule_id=s0.rule_id,
                target_id=s0.target_id,
                replacement_command=s0.replacement_command,
                reason=s0.reason,
                gear_used="s0_exact",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

    if facts.is_readonly_search:
        return ThreeGearRouteReceipt(
            engine="3gear_smartscript_v2",
            dag_id="adhoc-intent-router",
            action="allow",
            matched=False,
            rule_id=None,
            target_id=None,
            replacement_command=None,
            reason="readonly search/inspect isolated by S0 lexical parser",
            gear_used="s0_lexical",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    eff_mode = _resolve_mode(mode, active_env, ops_path)
    if eff_mode == "off" or not enable_s1:
        return ThreeGearRouteReceipt(
            engine="3gear_smartscript_v2",
            dag_id="adhoc-intent-router",
            action="allow",
            matched=False,
            rule_id=None,
            target_id=None,
            replacement_command=None,
            reason="no S0 rule matched",
            gear_used="s0_lexical",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    healthy_ids = _list_healthy_smartscript_ids(ops_path)
    runner_s1 = s1_runner or _run_s1_jev_gate
    s1_res = dict(runner_s1(command, facts, healthy_ids, ops_path) or {})

    s1_ok = bool(s1_res.get("ok"))
    jev_choice = s1_res.get("jev_choice")
    jev_call_id = s1_res.get("jev_call_id")
    jev_model = s1_res.get("jev_model")
    jev_latency_ms = s1_res.get("jev_latency_ms")
    jev_confidence = s1_res.get("jev_confidence")
    fallback_reason = s1_res.get("fallback_reason")

    if s1_ok and isinstance(jev_choice, str) and jev_choice in healthy_ids and s1_res.get("is_operational"):
        repl = f"fractalpus smartscripts run {jev_choice} --input repo_root=."
        act = "advisory" if eff_mode == "advisory" else "deny"
        return ThreeGearRouteReceipt(
            engine="3gear_smartscript_v2",
            dag_id="adhoc-intent-router",
            action=act,
            matched=True,
            rule_id=jev_choice,
            target_id=jev_choice,
            replacement_command=repl,
            reason=f"S1 Jev routed command to healthy SmartScript '{jev_choice}': `{repl}`",
            gear_used="s1_jev",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            jev_call_id=jev_call_id,
            jev_model=jev_model,
            jev_latency_ms=jev_latency_ms,
            jev_choice=jev_choice,
            jev_confidence=jev_confidence,
        )

    if enable_s2 and (s1_res.get("escalate_s2") or not s1_ok):
        runner_s2 = s2_runner or _run_s2_openrouter_explain
        s2_res = dict(runner_s2(command, facts, healthy_ids, root_path, ops_path, s1_res) or {})
        if s2_res.get("ok"):
            s2_target = s2_res.get("target_id")
            matched_s2 = isinstance(s2_target, str) and s2_target in healthy_ids
            repl = f"fractalpus smartscripts run {s2_target} --input repo_root=." if matched_s2 else None
            return ThreeGearRouteReceipt(
                engine="3gear_smartscript_v2",
                dag_id="adhoc-intent-router",
                action=("advisory" if matched_s2 else "allow"),
                matched=matched_s2,
                rule_id=s2_target if matched_s2 else None,
                target_id=s2_target if matched_s2 else None,
                replacement_command=repl,
                reason=str(s2_res.get("s2_explanation") or "S2 explained command"),
                gear_used="s2_openrouter",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                jev_call_id=jev_call_id,
                jev_model=jev_model,
                jev_latency_ms=jev_latency_ms,
                jev_choice=jev_choice,
                jev_confidence=jev_confidence,
                openrouter_model=s2_res.get("openrouter_model"),
                cache_hit=bool(s2_res.get("cache_hit", False)),
                s2_explanation=s2_res.get("s2_explanation"),
                s2_suggestion=s2_res.get("s2_suggestion"),
                tool_calls=tuple(s2_res.get("tool_calls") or ()),
                fallback_reason=fallback_reason,
            )
        fallback_reason = s2_res.get("fallback_reason") or fallback_reason

    return ThreeGearRouteReceipt(
        engine="3gear_smartscript_v2",
        dag_id="adhoc-intent-router",
        action="allow",
        matched=False,
        rule_id=None,
        target_id=None,
        replacement_command=None,
        reason="S1 Jev classified command as benign" if s1_ok else f"fail-open ({fallback_reason})",
        gear_used="s1_jev" if s1_ok else "s0_lexical",
        latency_ms=(time.perf_counter() - t0) * 1000.0,
        jev_call_id=jev_call_id,
        jev_model=jev_model,
        jev_latency_ms=jev_latency_ms,
        jev_choice=jev_choice,
        jev_confidence=jev_confidence,
        fallback_reason=fallback_reason,
    )


def suggest_smartscript_for_command(
    command: str,
    *,
    ws_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    semantic_matcher: Callable[[str, list[str]], Mapping[str, Any] | None] | None = None,
    env: Mapping[str, str] | None = None,
    use_s1_jev: bool = False,
    use_s2_openrouter: bool = False,
) -> dict[str, Any]:
    """Suggest a healthy SmartScript for ``command``: S0 exact (<1ms), optional S1 Jev/S2, or semantic hook."""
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

    if use_s1_jev and isinstance(command, str) and command.strip():
        route = route_command_3gear(
            command,
            ws_root=ws_root,
            ops_dir=ops_dir,
            mode="advisory",
            env=env,
            enable_s1=True,
            enable_s2=use_s2_openrouter,
            _skip_s0=True,
        )
        return {
            "matched": route.matched,
            "match_tier": route.gear_used,
            "rule_id": route.rule_id,
            "target_id": route.target_id,
            "replacement_command": route.replacement_command,
            "confidence": route.jev_confidence,
            "jev_call_id": route.jev_call_id,
            "jev_model": route.jev_model,
            "openrouter_model": route.openrouter_model,
            "s2_explanation": route.s2_explanation,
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
