"""Anti-AdHoc SmartScript & CLI Organ Interceptor Engine.

Pure Python 3.10+ stdlib ``<2ms`` shell command interceptor that redirects
brittle ad-hoc shell/Python/PowerShell quote-soup to healthy compiled
SmartScripts or canonical Fractalpus CLI/MCP organs. Optional delegation to
``smartscript-depot`` is guarded by ``HAS_SMARTSCRIPT_DEPOT`` with pure-stdlib
fallbacks so isolated wheels never crash.

Design invariants:
- Pure Python 3.10+ stdlib hot path (zero subprocesses, zero heavy imports).
- Stat-mtime cached SmartScript health index and ``.ops/fractalpus.json`` mode.
- Strictly fail-open on missing/disabled/degraded SmartScripts, bypasses, or errors.
- Zero disk writes on normal non-matching allowed commands.
- Atomic single-line JSONL accounting to ``.ops/capability_ledger.jsonl`` with
  built-in secret redaction.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import time
import uuid

if os.name == "nt":
    import msvcrt as _msvcrt
    _fcntl: Any = None
else:
    _msvcrt: Any = None
    import fcntl as _fcntl
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# auto_composer_packs was retired in v5.5.0; keep lightweight empty-catalog compat shims.
CURATED_PORTAL_PACK_IDS: tuple[str, ...] = ()


def get_curated_portal_pack(_pack_id: str) -> Any:
    return None


def match_curated_portal_for_command(_command: str) -> Any:
    return None


def validate_curated_portal_packs(repo_root: Path | str | None = None) -> dict[str, Any]:
    return {"valid": False, "reason": "auto_composer_packs_unavailable", "packs": {}}

try:
    import smartscript_depot as _ssd
    from smartscript_depot.core.registry import (
        load_manifest_from_file as _depot_load_manifest_from_file,
    )
    from smartscript_depot.core.verdicts import (
        AlignmentVerdict as _DepotAlignmentVerdict,
    )
    from smartscript_depot.core.verdicts import (
        ConstitutionalVerdictV1 as _DepotConstitutionalVerdictV1,
    )
    from smartscript_depot.core.verdicts import (
        canonical_json_dumps as _depot_canonical_json_dumps,
    )

    HAS_SMARTSCRIPT_DEPOT: bool = True
    SMARTSCRIPT_DEPOT_VERSION: str | None = getattr(_ssd, "__version__", None)
except ImportError:  # pragma: no cover - optional dependency fallback
    _ssd = None  # type: ignore[assignment]
    _depot_load_manifest_from_file = None  # type: ignore[assignment]
    _DepotAlignmentVerdict = _DepotConstitutionalVerdictV1 = None  # type: ignore[assignment,misc]
    _depot_canonical_json_dumps = None  # type: ignore[assignment]
    HAS_SMARTSCRIPT_DEPOT = False
    SMARTSCRIPT_DEPOT_VERSION = None

if HAS_SMARTSCRIPT_DEPOT:
    try:
        from smartscript_depot.frontier.distill import (
            TraceEventV1 as _DepotTraceEventV1,
        )
        from smartscript_depot.frontier.distill import (
            check_airlock as _depot_check_airlock,
        )
        from smartscript_depot.frontier.distill import (
            compile_motif_to_manifest as _depot_compile_motif_to_manifest,
        )
        from smartscript_depot.frontier.distill import (
            mine_repeated_motifs as _depot_mine_repeated_motifs,
        )
    except ImportError:  # pragma: no cover - pruned/optional frontier module
        _DepotTraceEventV1 = None  # type: ignore[assignment,misc]
        _depot_check_airlock = _depot_compile_motif_to_manifest = _depot_mine_repeated_motifs = None  # type: ignore[assignment]
else:
    _DepotTraceEventV1 = None  # type: ignore[assignment,misc]
    _depot_check_airlock = _depot_compile_motif_to_manifest = _depot_mine_repeated_motifs = None  # type: ignore[assignment]

__all__ = [
    "HAS_SMARTSCRIPT_DEPOT", "SMARTSCRIPT_DEPOT_VERSION", "VALID_MODES",
    "AUTO_HEAL_FALLBACK_THRESHOLD",
    "SmartScriptHealth", "SmartScriptHealthCache", "InterceptionRule", "InterceptionDecision",
    "CommandSegment", "CommandFacts", "ThreeGearRouteReceipt",
    "clear_health_cache", "get_smartscript_health", "get_smartscript_input_schema",
    "get_auto_activate_state",
    "format_smartscript_invocation", "resolve_primary_repo_root",
    "strip_quoted_message_args",
    "extract_command_facts", "load_adhoc_intent_router_dag", "route_command_3gear",
    "build_interception_decision_receipt", "evaluate_shell_command",
    "match_command_blood_s0",
    "suggest_smartscript_for_command", "distill_intercepted_trajectories",
    "INTERCEPTION_RULES", "CURATED_PORTAL_PACK_IDS", "get_curated_portal_pack",
    "match_curated_portal_for_command", "validate_curated_portal_packs",
]

VALID_MODES: frozenset[str] = frozenset({"enforce", "advisory", "off"})
AUTO_HEAL_FALLBACK_THRESHOLD: int = 3
_FALLBACK_COUNTS: dict[tuple[str, str], int] = {}
_AUTONOMY_PROFILE_ADHOC_MODES: dict[str, str] = {
    "careful": "advisory",
    "balanced": "advisory",
    "high": "enforce",
    "ultra-aggro": "enforce",
}
_HEALTHY_STATES: frozenset[str] = frozenset({"healthy", "ok"})
_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"), "REDACTED"),
    (re.compile(r"\b(?:AIza[0-9A-Za-z_-]{16,}|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{8,})"), "REDACTED"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(AWS_SECRET(?:_ACCESS_KEY)?\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b((?:[A-Z0-9_]*_)?(?:TOKEN|KEY|SECRET|PASS(?:WORD)?|API_?KEY)\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:token|key|secret|password|passwd|auth|authorization|api_key|apikey|access_key|aws_secret)$"
)
_NON_LIVE_RECEIPT_FLAGS: tuple[str, ...] = (
    "dry_run", "fixture", "synthetic_test", "estimated", "self_certified",
    "certified_by_producer", "producer_self_certified", "producer_only",
)
_PLACEHOLDER_CERTIFIERS: frozenset[str] = frozenset({"none", "n/a", "na", "null", "unknown", "self", "producer", "tbd"})


_SECRET_HINT_RE = re.compile(
    r"(?i)(?:sk-|aiza|ghp_|github_pat_|xox[baprs]-|bearer\s|aws_secret|token|key|secret|pass)"
)


def _redact_text(text: str) -> str:
    if not text or not _SECRET_HINT_RE.search(text):
        return text
    for pat, repl in _SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj)
    if isinstance(obj, dict):
        return {k: ("REDACTED" if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) and isinstance(v, str) and v else _redact_obj(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(_redact_obj(item) for item in obj)
    return obj


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _canonical_dumps(payload: Any) -> str:
    if HAS_SMARTSCRIPT_DEPOT and _depot_canonical_json_dumps is not None:
        return _depot_canonical_json_dumps(payload)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _atomic_append_jsonl(path: Path, payload: dict[str, Any]) -> bool:
    """Try the lock once. A busy ledger must never stall command evaluation."""
    line_bytes = (
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str) + "\n"
    ).encode("utf-8")
    try:
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, flags | os.O_CREAT, 0o600)
        try:
            if _msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
            else:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            try:
                return os.write(fd, line_bytes) == len(line_bytes)
            finally:
                if _msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
                else:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
        finally:
            os.close(fd)
    except OSError:
        return False


def _emit_self_heal_ticket(
    ops_dir: Path, rule: InterceptionRule, command: str, reason: str, replacement_command: str | None = None
) -> bool:
    """Append a redacted self-heal ticket when ``--raw-adhoc-reason`` bypasses a redirect."""
    ticket = {
        "schema_version": "1.0", "ticket_id": uuid.uuid4().hex, "created_utc": _utc_now_iso(),
        "status": "open", "source": "adhoc_interceptor", "rule_id": rule.rule_id,
        "target_id": rule.target_id, "target_kind": rule.kind,
        "replacement_command": replacement_command or rule.replacement_command,
        "reason": _redact_text(reason.strip())[:500], "command_sha256": _sha256_text(command),
    }
    return _atomic_append_jsonl(ops_dir / "smartscripts" / "self_heal_tickets.jsonl", _redact_obj(ticket))


def _emit_auto_heal_trigger(
    ops_dir: Path, *, rule_id: str, target_id: str, bypass_reason: str,
    fallback_count: int, command: str, replacement_command: str | None = None,
    raw_reason: str | None = None,
) -> bool:
    """Append a redacted auto-heal trigger record when repeated fallbacks hit threshold."""
    ticket_reason = (
        _redact_text(raw_reason.strip())[:500]
        if isinstance(raw_reason, str) and raw_reason.strip()
        else _redact_text(f"repeated_fallbacks:{fallback_count}:{bypass_reason}")[:500]
    )
    record = {
        "schema_version": "1.0", "ticket_id": uuid.uuid4().hex, "created_utc": _utc_now_iso(),
        "source": "adhoc_interceptor", "event": "auto_heal_trigger",
        "auto_heal_requested": True, "fallback_count": fallback_count,
        "rule_id": rule_id, "target_id": target_id,
        "bypass_reason": _redact_text(bypass_reason), "status": "open",
        "reason": ticket_reason,
        "replacement_command": replacement_command, "command_sha256": _sha256_text(command),
    }
    return _atomic_append_jsonl(ops_dir / "smartscripts" / "self_heal_tickets.jsonl", _redact_obj(record))


def _emit_ledger_event(
    ops_dir: Path, detail: dict[str, Any], *, event_id: str | None = None,
    timestamp_utc: str | None = None, provenance: str | None = None, pre_redacted: bool = False,
) -> None:
    """Persist an interception ledger row aligned with its decision receipt."""
    de = detail.get("decision_effect")
    de_prov = de.get("provenance") if isinstance(de, Mapping) else None
    eff_prov = (
        provenance.strip()
        if isinstance(provenance, str) and provenance.strip()
        else (de_prov.strip() if isinstance(de_prov, str) and de_prov.strip() else "dry_run")
    )
    record = {
        "schema_version": "1.0", "timestamp_utc": timestamp_utc or _utc_now_iso(),
        "event_id": event_id or uuid.uuid4().hex, "execution_id": "", "parent_event_id": None,
        "capability_id": "smartscript_adhoc_interceptor", "kind": "guard", "state": "invoked",
        "provenance": eff_prov, "detail": detail if pre_redacted else _redact_obj(detail),
    }
    _atomic_append_jsonl(ops_dir / "capability_ledger.jsonl", record)


def _depot_verdict_dict(
    *, action: str, bypass_reason: str | None, provenance: str, target_id: str | None, rule_id: str | None
) -> dict[str, Any] | None:
    if not (HAS_SMARTSCRIPT_DEPOT and _DepotConstitutionalVerdictV1 is not None and _DepotAlignmentVerdict is not None):
        return None
    is_block = action == "deny" and bypass_reason is None
    verdict_enum = _DepotAlignmentVerdict.VIOLATION if is_block else _DepotAlignmentVerdict.ALIGNED
    return _DepotConstitutionalVerdictV1(
        verdict=verdict_enum,
        g8_action="deny" if is_block else "proceed",
        target_sha256=_sha256_text(str(target_id or rule_id or "")),
        provenance=provenance,
    ).to_dict()


def build_interception_decision_receipt(
    *, action: str, rule_id: str | None = None, target_id: str | None = None,
    replacement_command: str | None = None, bypass_reason: str | None = None,
    latency_ms: float = 0.0, event_id: str | None = None, mode: str = "enforce",
    estimated_usd_saved: float = 0.0, estimated_tokens_saved: int = 0, estimated_ms_saved: int = 0,
    measured_saved_ms: float | None = None, producer_id: str = "smartscript_adhoc_interceptor",
    identified_consumer: str = "hooks.guards.smartscript_adhoc_guard",
    activation_mechanism: str = "hooks/guards/smartscript_adhoc_guard.py",
    consumer_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build honest ``DecisionContractV1`` + ``DecisionEffectV1`` receipts for an interception."""
    if not isinstance(action, str) or not action.strip():
        raise ValueError("action must be a non-empty string")
    if isinstance(latency_ms, bool) or not isinstance(latency_ms, (int, float)) or not math.isfinite(latency_ms):
        raise ValueError("latency_ms must be a finite number")
    if measured_saved_ms is not None and (
        isinstance(measured_saved_ms, bool)
        or not isinstance(measured_saved_ms, (int, float))
        or not math.isfinite(measured_saved_ms)
    ):
        raise ValueError("measured_saved_ms must be a finite number or None")
    if (
        isinstance(estimated_usd_saved, bool)
        or not isinstance(estimated_usd_saved, (int, float))
        or not math.isfinite(estimated_usd_saved)
    ):
        raise ValueError("estimated_usd_saved must be a finite number")
    if isinstance(estimated_tokens_saved, bool) or not isinstance(estimated_tokens_saved, int):
        raise ValueError("estimated_tokens_saved must be an int")
    if isinstance(estimated_ms_saved, bool) or not isinstance(estimated_ms_saved, int):
        raise ValueError("estimated_ms_saved must be an int")
    eid = event_id or uuid.uuid4().hex
    certifier = ""
    valid_consumer = False
    if isinstance(consumer_receipt, Mapping):
        certifier = str(consumer_receipt.get("certified_by") or consumer_receipt.get("consumer_id") or "").strip()
        valid_consumer = (
            consumer_receipt.get("changed") is True
            and str(consumer_receipt.get("provenance") or "").strip() == "live_execution"
            and not any(consumer_receipt.get(flag) for flag in _NON_LIVE_RECEIPT_FLAGS)
            and bool(certifier)
            and certifier.lower() not in _PLACEHOLDER_CERTIFIERS
            and certifier != producer_id
        )

    confirmed = action in ("deny", "advisory") and bypass_reason is None and valid_consumer
    if confirmed and isinstance(consumer_receipt, Mapping):
        provenance = "live_execution"
        claimed_state = "EFFECTIVE" if action == "deny" else "CONSUMED"
        behavioral_delta: dict[str, Any] = {
            "changed": True,
            "before": _redact_text(str(consumer_receipt.get("before") or "ad_hoc_shell")),
            "after": _redact_text(str(consumer_receipt.get("after") or replacement_command or target_id or "redirected")),
            "rule_id": rule_id,
            "receipt_id": str(consumer_receipt.get("receipt_id") or eid),
            "certified_by": certifier,
            "provenance": "live_execution",
        }
    else:
        provenance = "dry_run"
        claimed_state = "INVOKED"
        behavioral_delta = {
            "changed": False,
            "before": "ad_hoc_shell",
            "rule_id": rule_id,
            "receipt_id": eid,
        }
        if action in ("deny", "advisory") and bypass_reason is None:
            behavioral_delta["proposed_after"] = _redact_text(replacement_command or target_id or "redirected")
            behavioral_delta["awaiting_consumer_confirmation"] = True
        else:
            behavioral_delta["after"] = "ad_hoc_shell"

    measured_benefit: dict[str, float] = {"latency_ms": float(latency_ms)}
    if measured_saved_ms is not None:
        measured_benefit["saved_ms"] = float(measured_saved_ms)

    common = {
        "producer_id": producer_id, "identified_consumer": identified_consumer,
        "activation_mechanism": activation_mechanism, "activation_mode": "default_on",
        "default_on": True, "provenance": provenance,
    }
    decision_contract: dict[str, Any] = {"schema_version": "DecisionContractV1", **common, "mode": mode, "rule_id": rule_id, "target_id": target_id}
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1", **common, "invoked": True, "claimed_state": claimed_state,
        "behavioral_delta": behavioral_delta, "measured_benefit": measured_benefit,
        "estimated_savings": {"estimated": True, "estimated_usd_saved": float(estimated_usd_saved), "estimated_tokens_saved": int(estimated_tokens_saved), "estimated_ms_saved": int(estimated_ms_saved)},
        "timestamp_utc": _utc_now_iso(), "event_id": eid,
    }
    depot_verdict = _depot_verdict_dict(
        action=action, bypass_reason=bypass_reason, provenance=provenance, target_id=target_id, rule_id=rule_id
    )
    if depot_verdict is not None:
        decision_effect["depot_verdict"] = depot_verdict
    return {"decision_contract": decision_contract, "decision_effect": decision_effect}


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


def _unhealthy(
    skill_id: str, health_state: str, reason: str, *, active_version: int | None = None,
    enabled: bool = False, degraded: bool = True, rollback_disabled: bool = False,
) -> SmartScriptHealth:
    return SmartScriptHealth(skill_id, active_version, enabled, degraded, rollback_disabled, health_state, False, reason)


_VERSION_NUM_RE = re.compile(r"^v?([1-9]\d*)$")


def _parse_version_num(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw >= 1 else None
    if isinstance(raw, str) and (m := _VERSION_NUM_RE.match(raw.strip())):
        return int(m.group(1))
    return None


class SmartScriptHealthCache:
    """Stat-mtime cached reader for SmartScript health and interceptor config."""

    def __init__(self) -> None:
        self._json_cache: dict[str, tuple[tuple[int, int], Any]] = {}
        self._git_root_cache: dict[str, tuple[tuple[int, int] | None, Path | None]] = {}
        self._candidate_ops_cache: dict[str, tuple[tuple[int, int] | None, tuple[Path, ...]]] = {}

    def clear(self) -> None:
        self._json_cache.clear()
        self._git_root_cache.clear()
        self._candidate_ops_cache.clear()

    def resolve_primary_repo_root(self, start_path: Path | str | None) -> Path | None:
        """Pure-stdlib stat-cached ``.git`` walk to locate primary repo root (zero subprocesses)."""
        if start_path is None:
            return None
        key = start_path if isinstance(start_path, str) else str(start_path)
        try:
            current = Path(key)
            dot_git_probe = current / ".git"
            try:
                st = os.stat(dot_git_probe)
                sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
            except OSError:
                sig = None
        except OSError:
            return None

        cached = self._git_root_cache.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]

        primary: Path | None = None
        try:
            cur_resolved = current.resolve()
            if cur_resolved.is_file():
                cur_resolved = cur_resolved.parent
            for directory in (cur_resolved, *cur_resolved.parents):
                dot_git = directory / ".git"
                if dot_git.is_dir():
                    primary = directory
                    break
                if dot_git.is_file():
                    try:
                        text = dot_git.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        primary = directory
                        break
                    gitdir_raw = ""
                    for line in text.splitlines():
                        stripped = line.strip()
                        if stripped.lower().startswith("gitdir:"):
                            gitdir_raw = stripped.split(":", 1)[1].strip()
                            break
                    if not gitdir_raw:
                        primary = directory
                        break
                    gitdir_path = Path(gitdir_raw)
                    gitdir_path = (
                        gitdir_path.resolve()
                        if gitdir_path.is_absolute()
                        else (directory / gitdir_path).resolve()
                    )
                    commondir_file = gitdir_path / "commondir"
                    if commondir_file.is_file():
                        try:
                            common_raw = commondir_file.read_text(
                                encoding="utf-8", errors="replace"
                            ).strip()
                        except OSError:
                            common_raw = ""
                        if common_raw:
                            common_path = Path(common_raw)
                            common_path = (
                                common_path.resolve()
                                if common_path.is_absolute()
                                else (gitdir_path / common_path).resolve()
                            )
                            primary = (
                                common_path.parent
                                if common_path.name == ".git"
                                else common_path
                            )
                            break
                    if gitdir_path.name == ".git":
                        primary = gitdir_path.parent
                    else:
                        found = next(
                            (p.parent for p in gitdir_path.parents if p.name == ".git"),
                            None,
                        )
                        primary = found if found is not None else gitdir_path.parent
                    break
        except OSError:
            primary = None

        self._git_root_cache[key] = (sig, primary)
        return primary

    def _candidate_ops_dirs(self, ops_dir: Path | str) -> tuple[Path, ...]:
        ops_s = ops_dir if isinstance(ops_dir, str) else str(ops_dir)
        parent_s = os.path.dirname(ops_s)
        try:
            st = os.stat(os.path.join(parent_s, ".git"))
            sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        cached = self._candidate_ops_cache.get(ops_s)
        if cached is not None and cached[0] == sig:
            return cached[1]
        ops_p = ops_dir if isinstance(ops_dir, Path) else Path(ops_s)
        candidates: list[Path] = [ops_p]
        primary_root = self.resolve_primary_repo_root(parent_s)
        if primary_root is not None:
            primary_ops = primary_root / ".ops"
            same = os.path.normcase(os.path.abspath(str(primary_ops))) == os.path.normcase(
                os.path.abspath(ops_s)
            )
            if not same:
                candidates.append(primary_ops)
        result = tuple(candidates)
        self._candidate_ops_cache[ops_s] = (sig, result)
        return result

    def _read_json_cached(self, path: str | Path) -> tuple[bool, Any]:
        """Return ``(exists_and_valid, parsed_data)`` keyed by ``(mtime_ns, size)``."""
        key = path if isinstance(path, str) else str(path)
        try:
            st = os.stat(key)
        except OSError:
            self._json_cache.pop(key, None)
            return False, None
        sig = (st.st_mtime_ns, st.st_size)
        cached = self._json_cache.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1] is not None, cached[1]
        try:
            with open(key, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            self._json_cache[key] = (sig, None)
            return False, None
        self._json_cache[key] = (sig, data)
        return True, data

    def get_auto_activate_from_config(self, ops_dir: Path | str) -> bool | None:
        """Read ``smartscripts.auto_activate`` from local or primary ``<ops_dir>/fractalpus.json``."""
        for cand_ops in self._candidate_ops_dirs(ops_dir):
            ok, data = self._read_json_cached(f"{cand_ops}{os.sep}fractalpus.json")
            if ok and isinstance(data, dict):
                ss = data.get("smartscripts")
                if isinstance(ss, dict) and isinstance(ss.get("auto_activate"), bool):
                    return bool(ss["auto_activate"])
        return None

    def get_mode_from_config(self, ops_dir: Path | str) -> str | None:
        """Read interceptor mode from local or primary ``<ops_dir>/fractalpus.json``.

        Precedence:
          1. ``smartscripts.adhoc_interceptor.mode`` (local, then primary root)
          2. top-level ``adhoc_interceptor.mode`` (local, then primary root)
          3. ``smartscripts.auto_activate is False`` -> ``"off"``
          4. ``autonomy_profile`` mapping (careful/balanced -> advisory, high/ultra-aggro -> enforce)
          5. ``"advisory"`` if a valid ``fractalpus.json`` exists without a mode
          6. ``None`` if no ``fractalpus.json`` exists
        """
        loaded_configs: list[dict[str, Any]] = []
        for cand_ops in self._candidate_ops_dirs(ops_dir):
            ok, data = self._read_json_cached(f"{cand_ops}{os.sep}fractalpus.json")
            if ok and isinstance(data, dict):
                loaded_configs.append(data)

        if not loaded_configs:
            return None

        for data in loaded_configs:
            ss = data.get("smartscripts")
            if isinstance(ss, dict) and isinstance(ss.get("adhoc_interceptor"), dict):
                mode = ss["adhoc_interceptor"].get("mode")
                if isinstance(mode, str) and (norm := mode.strip().lower()) in VALID_MODES:
                    return norm
            top = data.get("adhoc_interceptor")
            if isinstance(top, dict):
                mode = top.get("mode")
                if isinstance(mode, str) and (norm := mode.strip().lower()) in VALID_MODES:
                    return norm

        for data in loaded_configs:
            ss = data.get("smartscripts")
            if isinstance(ss, dict) and ss.get("auto_activate") is False:
                return "off"

        for data in loaded_configs:
            profile = data.get("autonomy_profile")
            if isinstance(profile, str):
                mapped = _AUTONOMY_PROFILE_ADHOC_MODES.get(profile.strip().lower())
                if mapped is not None:
                    return mapped

        return "advisory"

    def _get_health_single(self, skill_id: str, ops_dir: Path | str) -> SmartScriptHealth:
        """Verify SmartScript health against a single ``ops_dir``."""
        sep = os.sep
        ops_s = ops_dir if isinstance(ops_dir, str) else str(ops_dir)
        sm_s = f"{ops_s}{sep}smartscripts"
        ok_idx, idx_data = self._read_json_cached(f"{sm_s}{sep}capability_index.json")
        if not ok_idx or not isinstance(idx_data, dict):
            return _unhealthy(skill_id, "missing", "capability_index.json missing or invalid")
        skills = idx_data.get("skills")
        if not isinstance(skills, list):
            skills = idx_data.get("scripts")
        if not isinstance(skills, list):
            return _unhealthy(skill_id, "missing", "capability_index.json skills list missing or invalid")

        idx_entry = next((x for x in skills if isinstance(x, dict) and x.get("skill_id") == skill_id), None)
        if idx_entry is None:
            return _unhealthy(skill_id, "missing", f"skill '{skill_id}' not found in capability_index.json")

        idx_health = str(idx_entry.get("health_state") or idx_entry.get("health") or "unknown").strip().lower()
        idx_version = _parse_version_num(idx_entry.get("active_version"))

        skill_s = f"{sm_s}{sep}{skill_id}"
        ok_active, active_data = self._read_json_cached(f"{skill_s}{sep}active.json")
        if not ok_active or not isinstance(active_data, dict):
            return _unhealthy(skill_id, "missing_active", "active.json missing or invalid", active_version=idx_version)
        active_ver = _parse_version_num(active_data.get("active_version", active_data.get("version")))
        if active_ver is None:
            return _unhealthy(skill_id, "invalid_active", "active.json missing valid active_version")
        if idx_version is not None and idx_version != active_ver:
            return _unhealthy(
                skill_id, "version_mismatch", f"active_version mismatch (index={idx_version}, active.json={active_ver})",
                active_version=active_ver,
            )

        ok_manifest, manifest = self._read_json_cached(f"{skill_s}{sep}v{active_ver}.manifest.json")
        if not ok_manifest or not isinstance(manifest, dict):
            return _unhealthy(
                skill_id, "missing_manifest", f"v{active_ver}.manifest.json missing or invalid", active_version=active_ver
            )

        enabled = manifest.get("enabled") is True
        degraded = manifest.get("degraded") is True
        rollback_disabled = manifest.get("rollback_disabled") is True
        raw_mh = manifest.get("health_state") if manifest.get("health_state") is not None else manifest.get("health")
        m_health = raw_mh.strip().lower() if isinstance(raw_mh, str) and raw_mh.strip() else None
        eff_state = m_health or idx_health

        flags = dict(active_version=active_ver, enabled=enabled, degraded=degraded, rollback_disabled=rollback_disabled)
        if not enabled:
            return _unhealthy(skill_id, eff_state, "manifest enabled is not True", **flags)
        if degraded:
            return _unhealthy(skill_id, "degraded", "manifest degraded is True", **flags)
        if rollback_disabled:
            return _unhealthy(skill_id, "rollback_disabled", "manifest rollback_disabled is True", **flags)
        if idx_health not in _HEALTHY_STATES:
            return _unhealthy(skill_id, idx_health, f"capability_index health_state is '{idx_health}'", **flags)
        if m_health is not None and m_health not in _HEALTHY_STATES:
            return _unhealthy(skill_id, m_health, f"manifest health_state is '{m_health}'", **flags)
        return SmartScriptHealth(skill_id, active_ver, True, False, False, eff_state, True, "healthy")

    def get_health(self, skill_id: str, ops_dir: Path | str) -> SmartScriptHealth:
        """Verify SmartScript health across local worktree ``ops_dir`` and primary repo root."""
        first_missing: SmartScriptHealth | None = None
        for cand_ops in self._candidate_ops_dirs(ops_dir):
            result = self._get_health_single(skill_id, cand_ops)
            if result.health_state != "missing":
                return result
            if first_missing is None:
                first_missing = result
        return first_missing or _unhealthy(skill_id, "missing", "capability_index.json missing or invalid")

    def get_input_schema(self, skill_id: str, ops_dir: Path | str) -> list[dict[str, Any]]:
        """Return stat-mtime cached manifest ``input_schema`` entries for ``skill_id``."""
        sep = os.sep
        for cand_ops in self._candidate_ops_dirs(ops_dir):
            ops_s = cand_ops if isinstance(cand_ops, str) else str(cand_ops)
            skill_s = f"{ops_s}{sep}smartscripts{sep}{skill_id}"
            ok_active, active_data = self._read_json_cached(f"{skill_s}{sep}active.json")
            if not ok_active or not isinstance(active_data, dict):
                continue
            active_ver = _parse_version_num(active_data.get("active_version", active_data.get("version")))
            if active_ver is None:
                continue
            ok_manifest, manifest = self._read_json_cached(f"{skill_s}{sep}v{active_ver}.manifest.json")
            if not ok_manifest or not isinstance(manifest, dict):
                continue
            raw_schema = manifest.get("input_schema")
            if isinstance(raw_schema, list):
                return [
                    {
                        "name": entry["name"].strip(),
                        "required": bool(entry.get("required", False)),
                        "default": entry.get("default"),
                        "param_type": str(entry.get("param_type") or entry.get("type") or "str"),
                    }
                    for entry in raw_schema
                    if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"].strip()
                ]
        return []


_DEFAULT_HEALTH_CACHE = SmartScriptHealthCache()


def clear_health_cache() -> None:
    """Clear the module-level SmartScript health, config stat cache, and fallback counts."""
    _DEFAULT_HEALTH_CACHE.clear()
    _FALLBACK_COUNTS.clear()


def resolve_primary_repo_root(start_path: Path | str | None = None) -> Path | None:
    """Return the primary git repo root using the stat-cached pure-stdlib walker."""
    return _DEFAULT_HEALTH_CACHE.resolve_primary_repo_root(start_path)


def get_auto_activate_state(ops_dir: Path | str) -> bool | None:
    """Return cached ``smartscripts.auto_activate`` boolean under ``ops_dir`` (or primary root)."""
    return _DEFAULT_HEALTH_CACHE.get_auto_activate_from_config(ops_dir)


def get_smartscript_health(skill_id: str, ops_dir: Path | str) -> SmartScriptHealth:
    """Return cached ``SmartScriptHealth`` for ``skill_id`` under ``ops_dir`` (or primary root)."""
    return _DEFAULT_HEALTH_CACHE.get_health(skill_id, ops_dir)


def get_smartscript_input_schema(skill_id: str, ops_dir: Path | str) -> list[dict[str, Any]]:
    """Return cached manifest ``input_schema`` list for ``skill_id`` under ``ops_dir`` (or primary root)."""
    return _DEFAULT_HEALTH_CACHE.get_input_schema(skill_id, ops_dir)


# ---------------------------------------------------------------------------
# 2. Fast Pre-Filter, S0 Lexical Parser & Rule Table
# ---------------------------------------------------------------------------

_QUOTED_MSG_FLAG_RE = re.compile(
    r"""(?x)(?P<flag>(?:^|[\s;|&])(?:--message|--body|--title|--notes|--description|-m|-b|-t|-F))(?P<sep>\s*=\s*|\s+)(?P<val>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
)
_BYPASS_CMD_RE = re.compile(r"(?:--allow-adhoc\b|#\s*allow-adhoc\b|#\s*fractalpus:allow-adhoc\b)", re.IGNORECASE)
_RAW_ADHOC_REASON_RE = re.compile(r"""(?:^|[\s;|&])(?:#\s*)?--raw-adhoc-reason(?:\s*=\s*|\s+)(?:"((?:\\.|[^"\\])*)"|'([^']*)'|([^\s;|&]+))""", re.IGNORECASE)
_MERGE_PR_NUM_RE = re.compile(r"(?i)\bgh\s+pr\s+merge\s+(\d+)\b")
_WORKTREE_REMOVE_PATH_RE = re.compile(r"""(?i)\bgit\s+worktree\s+remove\s+(?:"([^"]+)"|'([^']+)'|([^\s;|&]+))""")
_INPUT_KV_PRESENT_RE = re.compile(r"--input\s+([A-Za-z_][A-Za-z0-9_]*)\s*=")
_INPUT_PR_RE = re.compile(r"(?:(?:^|[\s;|&])--pr(?:[-_]number)?(?:\s*=\s*|\s+)(\d+)\b|\bgh\s+pr\s+(?:merge|view|edit|diff|close|ready)\s+(\d+)\b)", re.IGNORECASE)
_INPUT_ISSUE_RE = re.compile(r"(?:(?:^|[\s;|&])--issue(?:[-_]number)?(?:\s*=\s*|\s+)(\d+)\b|\bgh\s+issue\s+(?:close|view|edit|comment)\s+(\d+)\b)", re.IGNORECASE)
_INPUT_WORKTREE_RE = re.compile(r"""(?:^|[\s;|&])--worktree(?:[-_]path)?(?:\s*=\s*|\s+)(?:"([^"]+)"|'([^']+)'|([^\s;|&]+))""", re.IGNORECASE)
_INPUT_REPO_ROOT_RE = re.compile(r"""(?:(?:^|[\s;|&])--repo(?:[-_]root)?(?:\s*=\s*|\s+)(?:"([^"]+)"|'([^']+)'|([^\s;|&]+))|\bgit\s+-C\s+(?:"([^"]+)"|'([^']+)'|([^\s;|&]+)))""", re.IGNORECASE)
_INPUT_DIFF_BASE_RE = re.compile(r"(?:(?:^|[\s;|&])--(?:diff[-_])?base(?:\s*=\s*|\s+)([A-Za-z0-9._:/-]+)|\bgit\s+diff\s+([A-Za-z0-9._:/-]+)\.\.\.)", re.IGNORECASE)
_INPUT_TARGET_PATH_RE = re.compile(r"""(?:^|[\s;|&])--target(?:[-_]path)?(?:\s*=\s*|\s+)(?:"([^"]+)"|'([^']+)'|([^\s;|&]+))""", re.IGNORECASE)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def strip_quoted_message_args(command: str) -> str:
    """Replace quoted commit/PR/issue message argument values with empty quotes."""
    if ('"' not in command and "'" not in command) or ("-" not in command):
        return command
    return _QUOTED_MSG_FLAG_RE.sub(r'\g<flag>\g<sep>""', command)


_CANONICAL_SINGLE_SUBCMDS: frozenset[str] = frozenset({"status", "architect", "board", "memory"})
_SIMPLE_EVERYDAY_CMDS: frozenset[str] = frozenset(
    {"git", "pytest", "cargo", "blood", "godot", "ls", "dir", "cat", "rg", "mkdir", "cp", "mv", "rm", "echo", "pwd"}
)
_SIMPLE_PS_READ_CMDS: frozenset[str] = frozenset({"get-childitem", "get-content"})
_LOOP_TOKENS: frozenset[str] = frozenset({"for", "foreach", "foreach-object", "while", "until"})
_SLEEP_TOKENS: frozenset[str] = frozenset({"sleep", "start-sleep", "time.sleep"})
_SENSITIVE_OPS_MARKERS = (
    ".ops/shifts", ".ops/graveyard", ".ops/memory", "done.json", "current.md", "mission.json", "pcp_card", "harvested_scars"
)
_MEMORY_PATH_MARKERS = (".ops/graveyard", ".ops/memory", "harvested_scars")
_STATUS_ARTIFACT_MARKERS = (".ops/shifts", "current.md", "mission.json", "done.json", "pcp_card")
_SHIFT_MUTATE_MARKERS = (".ops/shifts", "shift_handoff", "pcp_card.json")
_SHIFT_WRITE_TOKENS = ("json.dump", "write_text", "set-content", "out-file", "convertto-json")
_CODE_GLOB_EXTS = ("*.py", "*.ts", "*.tsx", "*.js", "*.jsx", "*.rs", "*.go", "*.blood")
_ARCH_INTENT_WORDS: frozenset[str] = frozenset({"monolith", "godfile", "loc", "lines", "imports", "symbol", "symbols", "coupling"})
_READONLY_SEARCH_CMDS: frozenset[str] = frozenset({"rg", "grep", "select-string", "findstr"})
_READONLY_GIT_SUBCMDS: frozenset[str] = frozenset({"grep", "log", "diff", "show"})
_GIT_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--attr-source"}
)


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
    return exe[:-4] if exe.endswith(".exe") else exe


def _norm_slashes(text: str) -> str:
    return text.replace("\\", "/").lower()


def _iter_word_tokens(text: str) -> list[str]:
    return [t.lower() for t in _tokenize_chars(text, lambda c: c.isalnum() or c in "_-", keep_punct=False)]


def _iter_code_tokens(text: str) -> list[str]:
    return _tokenize_chars(text, lambda c: c.isalnum() or c == "_", keep_punct=True)


def _tokenize_chars(text: str, is_word: Callable[[str], bool], *, keep_punct: bool) -> list[str]:
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if is_word(ch):
            j = i + 1
            while j < n and is_word(text[j]):
                j += 1
            out.append(text[i:j].lower())
            i = j
        else:
            if keep_punct and not ch.isspace():
                out.append(ch)
            i += 1
    return out


def _tokenize_segment(seg: str) -> list[str]:
    tokens: list[str] = []
    j, n = 0, len(seg)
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
    """Quote-aware split on unquoted ``;``, ``&&``, ``||``, ``|``, ``&``, newlines."""
    segments: list[tuple[str, bool]] = []
    has_chain_sep = has_pipe = has_newline = False
    quote: str | None = None
    start = 0
    next_piped = False
    i, n = 0, len(command)

    def _flush(end: int, new_piped: bool) -> None:
        nonlocal start, next_piped
        part = command[start:end].strip()
        if part:
            segments.append((part, next_piped))
        next_piped = new_piped

    while i < n:
        ch = command[i]
        if quote is not None:
            if quote == '"' and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
        elif ch in ("'", '"'):
            quote = ch
            i += 1
        elif ch in ("\r", "\n", ";", "&", "|"):
            has_chain_sep = True
            has_newline = has_newline or ch in ("\r", "\n")
            is_pipe = ch == "|" and not (i + 1 < n and command[i + 1] == "|")
            has_pipe = has_pipe or is_pipe
            _flush(i, is_pipe)
            i += 2 if ((ch == "&" and i + 1 < n and command[i + 1] == "&") or (ch == "|" and not is_pipe)) else 1
            start = i
        else:
            i += 1
    _flush(n, False)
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
        elif tok.startswith("-"):
            k += 1
        else:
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
    return (
        rest[0] in _CANONICAL_SINGLE_SUBCMDS
        or (rest[0] == "bus" and len(rest) >= 2 and rest[1] in ("directory", "inbox"))
        or (rest[0] == "smartscripts" and len(rest) >= 2 and rest[1] == "run")
        or (rest[0] == "evolve" and len(rest) >= 3 and rest[1] == "smartscripts" and rest[2] == "run")
    )


def extract_command_facts(command: str) -> CommandFacts:
    """Parse ``command`` into structured S0 lexical facts (zero semantic regexes)."""
    stripped = strip_quoted_message_args(command) if command else ""
    raw_segs, has_chain_sep, has_pipe, has_newline, unclosed_quote = _split_lexical_segments(stripped)
    norm_full = _norm_slashes(stripped)
    touches_memory = any(m in norm_full for m in _MEMORY_PATH_MARKERS)
    touches_sensitive = any(m in norm_full for m in _SENSITIVE_OPS_MARKERS)

    parsed_segs: list[CommandSegment] = []
    inline_bodies: list[str] = []
    has_python_inline = has_inline = has_loop = has_sleep = False

    for seg_raw, is_piped in raw_segs:
        toks = _tokenize_segment(seg_raw)
        idx = _strip_env_prefix(toks)
        exe = _norm_exe(toks[idx]) if idx < len(toks) else ""
        subcmd = _extract_git_subcommand(toks, idx) if exe == "git" else (toks[idx + 1].lower() if idx + 1 < len(toks) else "")
        parsed_segs.append(CommandSegment(seg_raw, tuple(toks), exe, subcmd, tuple(toks[idx + 1 :]), is_piped))

        low_toks = [t.lower() for t in toks[idx:]]
        if exe in ("python", "python3", "py") and len(low_toks) >= 2 and low_toks[1] == "-c":
            has_python_inline = has_inline = True
            if len(toks[idx:]) >= 3:
                inline_bodies.append(toks[idx + 2])
        elif exe in ("powershell", "pwsh") and any(t in ("-c", "-command") for t in low_toks[1:4]):
            has_inline = True
            for k in range(1, len(toks[idx:])):
                if low_toks[k] in ("-c", "-command") and k + 1 < len(toks[idx:]):
                    inline_bodies.append(toks[idx + k + 1])
                    break
        elif "foreach-object" in low_toks:
            has_inline = True

        has_loop = has_loop or exe in _LOOP_TOKENS or any(t in _LOOP_TOKENS for t in low_toks)
        has_sleep = has_sleep or exe in _SLEEP_TOKENS or any(t in _SLEEP_TOKENS for t in low_toks)

    if inline_bodies and (not has_loop or not has_sleep):
        body_words = _iter_word_tokens(" ".join(inline_bodies))
        has_loop = has_loop or any(w in _LOOP_TOKENS for w in body_words)
        has_sleep = has_sleep or any(w == "sleep" for w in body_words)
    low_s = stripped.lower()
    has_sleep = has_sleep or ("start-sleep" in low_s) or ("time.sleep" in low_s)
    has_inline = has_inline or ("subprocess" in low_s)

    has_non_pipe_chain = has_newline or (has_chain_sep and any(not is_piped for _, is_piped in raw_segs[1:]))
    lead = parsed_segs[0] if parsed_segs else None
    is_readonly = bool(
        not touches_memory
        and not has_non_pipe_chain
        and not unclosed_quote
        and lead is not None
        and lead.tokens
        and (lead.executable in _READONLY_SEARCH_CMDS or (lead.executable == "git" and lead.subcommand in _READONLY_GIT_SUBCMDS))
    )
    single_clean = (not has_chain_sep) and (not has_loop) and (not has_inline)
    is_simple_py = bool(
        single_clean and lead and lead.executable in ("python", "python3", "py")
        and lead.args and lead.args[0].lower() != "-c" and lead.args[0].lower().endswith(".py")
    )
    return CommandFacts(
        raw=command, stripped=stripped, segments=tuple(parsed_segs),
        has_chain_sep=has_chain_sep, has_pipe=has_pipe, has_newline=has_newline,
        has_loop=has_loop, has_sleep=has_sleep, has_inline_interpreter=has_inline,
        has_python_inline=has_python_inline,
        is_canonical_fractalpus=bool(lead and _is_canonical_fractalpus_segment(lead)),
        is_readonly_search=is_readonly,
        is_simple_everyday=bool(single_clean and lead and lead.executable in _SIMPLE_EVERYDAY_CMDS),
        is_simple_python_script=is_simple_py,
        is_simple_ps_read=bool(single_clean and lead and lead.executable in _SIMPLE_PS_READ_CMDS),
        touches_memory_path=touches_memory, touches_sensitive_ops_path=touches_sensitive,
        inline_bodies=tuple(inline_bodies), words=(), norm_stripped=norm_full,
    )


def _has_phrase(tokens: Sequence[str], phrase: tuple[str, ...]) -> bool:
    plen = len(phrase)
    if plen == 0 or len(tokens) < plen:
        return False
    first = phrase[0]
    return any(tokens[i] == first and tuple(tokens[i : i + plen]) == phrase for i in range(len(tokens) - plen + 1))


def _count_phrase(tokens: Sequence[str], phrase: tuple[str, ...]) -> int:
    plen = len(phrase)
    if plen == 0 or len(tokens) < plen:
        return 0
    first, count, i, limit = phrase[0], 0, 0, len(tokens) - plen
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
    if any(needle in low for needle in (".count('\\n')", '.count("\\n")', ".count( '\\n' )", '.count( "\\n" )')):
        return True
    stack: list[str] = []
    previous = ""
    line_source = False
    for token in _iter_code_tokens(command):
        if line_source and token in (")", "for", "if"):
            return True
        line_source = False
        ctx = stack[-1] if stack else ""
        if token in ("(", "[", "{"):
            stack.append(previous if token == "(" else "")
        elif token in (")", "]", "}") and stack:
            call = stack.pop()
            parent = stack[-1] if stack else ""
            if call in ("splitlines", "readlines"):
                line_source = parent in ("len", "sum:for")
            elif call == "open":
                line_source = parent == "sum:for" or (parent in ("list", "tuple") and len(stack) >= 2 and stack[-2] == "len")
        elif ctx == "sum" and previous == "(" and token == "1":
            stack[-1] = "sum:1"
        elif ctx in ("sum:1", "sum:for"):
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
    low, idx = text.lower(), 0
    while True:
        pos = low.find("open(", idx)
        if pos == -1:
            pos = low.find("open (", idx)
        if pos == -1:
            return False
        end = low.find(")", pos)
        if any(tok in low[pos : (len(low) if end == -1 else end)] for tok in ("'w", '"w', "'a", '"a')):
            return True
        idx = pos + 5


def _match_merge_closeout(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    w = _all_words(f)
    has_merge = _has_phrase(w, ("gh", "pr", "merge"))
    if has_merge and f.has_chain_sep and any(
        _has_phrase(w, p)
        for p in (("git", "worktree", "remove"), ("git", "worktree", "prune"), ("git", "pull"), ("gh", "issue", "close"), ("git", "branch", "-d"), ("bus", "retire"))
    ):
        return True
    return bool(
        f.has_inline_interpreter
        and (has_merge or _has_phrase(w, ("pr", "merge")))
        and ("worktree" in w or _has_phrase(w, ("issue", "close")) or _has_phrase(w, ("branch", "-d")) or _has_phrase(w, ("bus", "retire")))
    )


def _match_retire_and_prune(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    w = _all_words(f)
    has_wt = _has_phrase(w, ("worktree", "remove")) or _has_phrase(w, ("worktree", "prune"))
    return (_has_phrase(w, ("bus", "retire")) and has_wt) or bool(
        (f.has_inline_interpreter or f.has_loop) and "retire" in w and (has_wt or _has_phrase(w, ("branch", "-d")))
    )


def _match_seed_epic_tree(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    w = _all_words(f)
    count = _count_phrase(w, ("gh", "issue", "create"))
    return count >= 2 or (
        count >= 1 and (f.has_loop or (f.has_inline_interpreter and any(k in w for k in ("sub_issues", "addsubissue", "sub-issue", "epic"))))
    )


def _match_pre_pr_verify(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    ws = set(_all_words(f))
    has_theater = ("anti_theater" in ws) or ("anti_theater_guard" in ws)
    has_hygiene = ("public_hygiene" in ws) or ("check_public_hygiene" in ws)
    has_pytest = "pytest" in ws
    has_lint = any(k in ws for k in ("ruff", "mypy", "flake8", "pre-pr", "pre_pr"))
    return (has_theater and has_hygiene) or (has_theater and has_pytest) or (has_hygiene and has_pytest) or (
        f.has_inline_interpreter and (int(has_theater) + int(has_hygiene) + int(has_pytest) + int(has_lint)) >= 2
    )


def _match_ci_unblock(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    w = _all_words(f)
    has_view = any(_has_phrase(w, p) for p in (("gh", "run", "view"), ("gh", "pr", "checks"), ("gh", "run", "list")))
    return has_view and (_has_phrase(w, ("gh", "run", "rerun")) or (f.has_loop and f.has_sleep))


def _match_shift_rotate(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    norm = _norm_slashes(f.stripped)
    w = _all_words(f)
    return (
        any(m in norm for m in _SHIFT_MUTATE_MARKERS)
        and (_has_phrase(w, ("bus", "launch")) or _has_phrase(w, ("bus", "retire")))
        and (f.has_inline_interpreter or any(t in norm for t in _SHIFT_WRITE_TOKENS) or _has_open_write_mode(f.stripped))
    )


def _match_fractalpus_status(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    norm = _norm_slashes(f.stripped)
    has_art = any(m in norm for m in _STATUS_ARTIFACT_MARKERS) or "shifts" in _iter_word_tokens(f.stripped)
    if f.has_python_inline and has_art and any(t in norm for t in ("json.load", "json.loads", "read_text", "open(")):
        return True
    if has_art and "convertfrom-json" in norm and any(k in _all_words(f) for k in ("get-content", "gc", "cat")):
        return True
    return bool(f.has_loop and f.has_sleep and ("done.json" in norm or ".ops/shifts" in norm))


def _is_benign_diag_source_segment(seg: CommandSegment) -> bool:
    """Return True if ``seg`` is a benign read-only diagnostic command (not an arch LOC scan)."""
    if seg.executable == "git":
        if seg.subcommand in ("status", "log", "diff", "show"):
            return True
        if seg.subcommand == "worktree":
            k = 0
            while k < len(seg.args):
                tok = seg.args[k]
                if tok in _GIT_VALUE_FLAGS:
                    k += 2
                elif tok.startswith("-"):
                    k += 1
                else:
                    if tok.lower() == "worktree" and k + 1 < len(seg.args):
                        return seg.args[k + 1].lower() == "list"
                    return False
            return False
    if (
        seg.executable == "gh"
        and len(seg.args) >= 2
        and seg.args[0].lower() == "pr"
        and seg.args[1].lower() in ("list", "view", "status", "checks")
    ):
        return True
    return False


def _iter_segment_pipelines(segments: Sequence[CommandSegment]) -> list[list[CommandSegment]]:
    """Group lexical segments into contiguous pipelines separated by non-pipe boundaries."""
    pipelines: list[list[CommandSegment]] = []
    for seg in segments:
        if seg.is_piped_from_prev and pipelines:
            pipelines[-1].append(seg)
        else:
            pipelines.append([seg])
    return pipelines


def _match_fractalpus_architect_scan(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    if f.touches_memory_path:
        return False
    norm = _norm_slashes(f.stripped)
    w = _all_words(f)
    has_lc = _has_phrase(w, ("measure-object", "-line")) or _has_phrase(w, ("wc", "-l"))
    has_arch = any(k in _ARCH_INTENT_WORDS for k in w) or any(k in norm for k in ("god-file", "god_file", "god file", "import ast", "ast.parse"))
    if has_lc:
        pipelines = _iter_segment_pipelines(f.segments)
        for pipe in pipelines:
            if not pipe or _is_benign_diag_source_segment(pipe[0]):
                continue
            pipe_raw = " | ".join(s.raw for s in pipe)
            pipe_w = _iter_word_tokens(pipe_raw)
            if not (_has_phrase(pipe_w, ("measure-object", "-line")) or _has_phrase(pipe_w, ("wc", "-l"))):
                continue
            pipe_norm = _norm_slashes(pipe_raw)
            pipe_arch = any(k in _ARCH_INTENT_WORDS for k in pipe_w) or any(
                k in pipe_norm for k in ("god-file", "god_file", "god file", "import ast", "ast.parse")
            )
            if pipe_arch or any(ext in pipe_norm for ext in _CODE_GLOB_EXTS):
                return True
        return False
    return bool(f.has_inline_interpreter and any(t in norm for t in ("ast.parse", "os.walk", "rglob(")) and (has_arch or _counts_python_lines(f.stripped)))


def _match_fractalpus_memory_query(stripped: str, raw: str, facts: CommandFacts | None = None) -> bool:
    f = _facts_for(stripped, raw, facts)
    return bool(f.touches_memory_path and (f.has_inline_interpreter or any(k in _all_words(f) for k in ("get-content", "select-string", "get-childitem"))))


@dataclass(frozen=True)
class InterceptionRule:
    rule_id: str
    target_id: str
    kind: str
    replacement_command: str
    matcher: Callable[[str, str], bool]
    mcp_tool: str | None = None
    estimated_usd_saved: float = 0.0
    estimated_tokens_saved: int = 0
    estimated_ms_saved: int = 0
    advisory_only: bool = False


_FACT_AWARE_MATCHERS: frozenset[Any] = frozenset({
    _match_merge_closeout, _match_retire_and_prune, _match_seed_epic_tree,
    _match_pre_pr_verify, _match_ci_unblock, _match_shift_rotate,
    _match_fractalpus_status, _match_fractalpus_architect_scan, _match_fractalpus_memory_query,
})

_RULE_SPECS: tuple[tuple[Any, ...], ...] = (
    ("merge-closeout", "merge-closeout", "smartscript", "fractalpus smartscripts run merge-closeout --input repo_root=.", _match_merge_closeout, None, 0.04, 1800, 4500),
    ("retire-and-prune", "retire-and-prune", "smartscript", "fractalpus smartscripts run retire-and-prune --input repo_root=.", _match_retire_and_prune, None, 0.03, 1400, 3500),
    ("seed-epic-tree", "seed-epic-tree", "smartscript", "fractalpus smartscripts run seed-epic-tree --input repo_root=.", _match_seed_epic_tree, None, 0.05, 2200, 6000),
    ("pre-pr-verify", "pre-pr-verify", "smartscript", "fractalpus smartscripts run pre-pr-verify --input repo_root=.", _match_pre_pr_verify, None, 0.04, 1600, 4000),
    ("ci-unblock", "ci-unblock", "smartscript", "fractalpus smartscripts run ci-unblock --input repo_root=.", _match_ci_unblock, None, 0.03, 1500, 5000),
    ("shift-rotate", "shift-rotate", "smartscript", "fractalpus smartscripts run shift-rotate --input repo_root=.", _match_shift_rotate, None, 0.04, 1800, 4000),
    ("fractalpus-status", "fractalpus status", "cli_organ", "fractalpus status --json", _match_fractalpus_status, "fractalpus_status", 0.02, 900, 1500),
    ("fractalpus-architect-scan", "fractalpus architect scan", "cli_organ", "fractalpus architect scan", _match_fractalpus_architect_scan, "fractalpus_architect_scan", 0.03, 1200, 2500),
    ("fractalpus-memory-query", "fractalpus memory query", "cli_organ", 'fractalpus memory query "<topic>"', _match_fractalpus_memory_query, "fractalpus_memory_query", 0.02, 800, 1200),
)
INTERCEPTION_RULES: tuple[InterceptionRule, ...] = tuple(InterceptionRule(*spec) for spec in _RULE_SPECS)


@dataclass(frozen=True)
class InterceptionDecision:
    action: str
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


def _allow(reason: str, mode: str, t0: float, *, bypass_reason: str | None = None) -> InterceptionDecision:
    return InterceptionDecision("allow", False, None, None, None, None, reason, mode, bypass_reason, (time.perf_counter() - t0) * 1000.0)


def _coerce_curated_portal_rule(match: Any) -> InterceptionRule | None:
    if match is None:
        return None
    getter = match.get if isinstance(match, Mapping) else (lambda k, d=None: getattr(match, k, d))
    raw_target = getter("target_id") or getter("pack_id") or getter("skill_id")
    raw_rule = getter("rule_id") or raw_target
    target_id = raw_target.strip() if isinstance(raw_target, str) else ""
    rule_id = raw_rule.strip() if isinstance(raw_rule, str) else ""
    if not target_id or not rule_id:
        return None
    raw_repl = getter("replacement_command")
    repl = raw_repl.strip() if isinstance(raw_repl, str) and raw_repl.strip() else f"fractalpus smartscripts run {target_id} --input repo_root=."
    raw_mcp = getter("mcp_tool")
    mcp = raw_mcp.strip() if isinstance(raw_mcp, str) and raw_mcp.strip() else None

    def _num(val: Any, cast: type[int] | type[float]) -> Any:
        try:
            return cast(val) if val is not None and not isinstance(val, bool) else cast(0)
        except (TypeError, ValueError):
            return cast(0)

    raw_adv = getter("advisory_only", None)
    advisory_only = repl.lstrip().startswith("fractalpus compose verify") if raw_adv is None else bool(raw_adv)
    return InterceptionRule(
        rule_id, target_id, "curated_portal", repl, lambda _s, _r: True, mcp,
        _num(getter("estimated_usd_saved"), float), _num(getter("estimated_tokens_saved"), int),
        _num(getter("estimated_ms_saved"), int), advisory_only,
    )


# ---------------------------------------------------------------------------
# 3. Mode Resolution, Bypass Checks & Evaluation Engine
# ---------------------------------------------------------------------------


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in _TRUTHY_VALUES
    return isinstance(val, (int, float)) and val != 0


def _resolve_paths(ws_root: Path | str | None, ops_dir: Path | str | None) -> tuple[Path | None, Path | None]:
    root = Path(ws_root) if ws_root is not None else None
    ops = Path(ops_dir) if ops_dir is not None else (root / ".ops" if root is not None else None)
    return root, ops


def _has_fractalpus_workspace(ws_root: Path | None, ops_dir: Path | None) -> bool:
    if (ops_dir is not None and ops_dir.is_dir()) or (
        ws_root is not None
        and ((ws_root / ".ops").is_dir() or (ws_root / "fractalpus.config.json").is_file())
    ):
        return True
    search_root = ws_root if ws_root is not None else (ops_dir.parent if ops_dir is not None else None)
    primary_root = _DEFAULT_HEALTH_CACHE.resolve_primary_repo_root(search_root)
    if primary_root is not None:
        return (primary_root / ".ops").is_dir() or (primary_root / "fractalpus.config.json").is_file()
    return False


def _resolve_mode(explicit_mode: str | None, env: Mapping[str, str], ops_dir: Path | None) -> str:
    for candidate in (explicit_mode, env.get("FRACTALPUS_ADHOC_INTERCEPTOR_MODE")):
        if isinstance(candidate, str) and (norm := candidate.strip().lower()) in VALID_MODES:
            return norm
    if ops_dir is not None and (cfg_mode := _DEFAULT_HEALTH_CACHE.get_mode_from_config(ops_dir)) is not None:
        return cfg_mode
    return "enforce"


def _extract_raw_adhoc_reason(stripped_command: str, payload: Mapping[str, Any] | None) -> str | None:
    if "raw-adhoc-reason" in stripped_command.lower():
        for match in _RAW_ADHOC_REASON_RE.finditer(stripped_command):
            cleaned = next((g for g in match.groups() if g is not None), "").strip()
            if cleaned:
                return cleaned
    if isinstance(payload, Mapping):
        pv = payload.get("raw_adhoc_reason")
        if isinstance(pv, str) and pv.strip():
            return pv.strip()
    return None


def _check_explicit_bypass(command: str, env: Mapping[str, str], payload: Mapping[str, Any] | None) -> str | None:
    if "allow-adhoc" in command.lower() and _BYPASS_CMD_RE.search(command):
        return "command_bypass_flag"
    for key in ("FRACTALPUS_ALLOW_ADHOC", "FRACTALPUS_EMERGENCY_DEBUG"):
        if _is_truthy(env.get(key)):
            return f"env_{key}"
    if isinstance(payload, Mapping):
        for key in ("allow_adhoc", "emergency_debug"):
            if _is_truthy(payload.get(key)):
                return f"payload_{key}"
    return None


def _is_readonly_search_or_inspect_command(command: str) -> bool:
    """Return True for standalone read-only search/inspect commands (non-memory)."""
    return extract_command_facts(command).is_readonly_search


def _is_fast_allowed(command: str, facts: CommandFacts | None = None) -> bool:
    f = facts if facts is not None else extract_command_facts(command)
    return bool(
        (f.is_canonical_fractalpus and not f.has_chain_sep)
        or f.is_readonly_search
        or f.is_simple_everyday
        or f.is_simple_python_script
        or (f.is_simple_ps_read and not f.touches_sensitive_ops_path)
    )


def _first_match_value(pattern: re.Pattern[str], text: str) -> str:
    m = pattern.search(text)
    if not m:
        return ""
    val = next((g for g in m.groups() if g is not None), "").strip()
    return "" if (not val or val.startswith("-")) else val


def _format_input_arg(key: str, val: str) -> str:
    if any(ch.isspace() for ch in val):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'--input {key}="{escaped}"'
    return f"--input {key}={val}"


def _resolve_auto_heal_threshold(env: Mapping[str, str]) -> int:
    raw = env.get("FRACTALPUS_SMARTSCRIPT_AUTO_HEAL_THRESHOLD")
    if isinstance(raw, str) and raw.strip():
        try:
            val = int(raw.strip())
            if val >= 1:
                return val
        except ValueError:
            pass
    return AUTO_HEAL_FALLBACK_THRESHOLD


def format_smartscript_invocation(
    skill_id: str, ops_dir: Path | str | None, *, base_command: str | None = None
) -> str:
    """Format a runnable SmartScript invocation with required ``--input K=V`` hints."""
    cmd = (
        base_command.strip()
        if isinstance(base_command, str) and base_command.strip()
        else f"fractalpus smartscripts run {skill_id}"
    )
    if ops_dir is None:
        return cmd
    schema = get_smartscript_input_schema(skill_id, ops_dir)
    if not schema:
        return cmd
    existing: set[str] = {m.group(1) for m in _INPUT_KV_PRESENT_RE.finditer(cmd)}
    extras: list[str] = []
    for entry in schema:
        if not entry.get("required"):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name or name in existing:
            continue
        existing.add(name)
        if name == "repo_root":
            extras.append("--input repo_root=.")
        else:
            extras.append(f"--input {name}=<{name.upper()}>")
    return f"{cmd} {' '.join(extras)}" if extras else cmd


def _build_replacement_command(
    rule: InterceptionRule, command: str, ops_dir: Path | str | None = None
) -> str:
    """Render rule replacement command, forwarding extracted ``--input K=V`` args and required schema hints."""
    cmd = rule.replacement_command
    if rule.kind != "smartscript" or "smartscripts run" not in cmd:
        return cmd
    existing: set[str] = {m.group(1) for m in _INPUT_KV_PRESENT_RE.finditer(cmd)}
    extras: list[str] = []
    low = command.lower()

    def _add(key: str, value: str) -> None:
        if key not in existing and value and not value.startswith("-"):
            existing.add(key)
            extras.append(_format_input_arg(key, value))

    if "--pr" in low or "gh " in low:
        pr = (_first_match_value(_MERGE_PR_NUM_RE, command) or _first_match_value(_INPUT_PR_RE, command)) if rule.rule_id == "merge-closeout" else _first_match_value(_INPUT_PR_RE, command)
        _add("pr_number", pr)
    if "--issue" in low or "gh " in low:
        _add("issue_number", _first_match_value(_INPUT_ISSUE_RE, command))
    if rule.rule_id == "merge-closeout" and "worktree" in low:
        wt = _first_match_value(_WORKTREE_REMOVE_PATH_RE, command) or (_first_match_value(_INPUT_WORKTREE_RE, command) if "--worktree" in low else "")
        _add("worktree_path", wt)
    elif "--worktree" in low:
        _add("worktree_path", _first_match_value(_INPUT_WORKTREE_RE, command))
    if "--repo" in low or "-c " in low:
        if repo_val := _first_match_value(_INPUT_REPO_ROOT_RE, command):
            if "--input repo_root=." in cmd:
                cmd = cmd.replace("--input repo_root=.", _format_input_arg("repo_root", repo_val), 1)
                existing.add("repo_root")
            else:
                _add("repo_root", repo_val)
    if "base" in low or "..." in low:
        _add("diff_base", _first_match_value(_INPUT_DIFF_BASE_RE, command))
    if "--target" in low:
        _add("target_path", _first_match_value(_INPUT_TARGET_PATH_RE, command))
    rendered = f"{cmd} {' '.join(extras)}" if extras else cmd
    if ops_dir is not None:
        return format_smartscript_invocation(rule.target_id, ops_dir, base_command=rendered)
    return rendered


def match_command_blood_s0(
    command: str,
    entries: Sequence[Mapping[str, Any]],
    *,
    binary_path: Path | str | None = None,
) -> dict[str, Any]:
    """Match a shell command against capability entries via Blood S0 with pure-Python fallback."""
    import subprocess
    from fractalpus.smartscripts.capability_index import resolve_smartscript_match_s0_binary
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    t0 = time.perf_counter()
    norm_entries: list[dict[str, Any]] = []
    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        norm_entries.append(
            {
                "capability_id": str(raw.get("capability_id") or ""),
                "name": str(raw.get("name") or raw.get("capability_id") or ""),
                "intent": str(raw.get("intent") or ""),
                "tags": [str(t) for t in (raw.get("tags") or ()) if str(t).strip()],
                "motifs": [str(m) for m in (raw.get("motifs") or ()) if str(m).strip()],
                "replacement_command": str(raw.get("replacement_command") or ""),
            }
        )

    fallback_reason: str | None = None
    resolved_bin = resolve_smartscript_match_s0_binary(binary_path)
    if resolved_bin is None:
        fallback_reason = "binary_not_found"
    else:
        req_payload = {
            "op": "match_command",
            "command": command,
            "entries": norm_entries,
        }
        try:
            proc = subprocess.run(
                [str(resolved_bin)],
                input=json.dumps(req_payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode != 0:
                fallback_reason = f"binary_exit_{proc.returncode}"
            else:
                data = json.loads(proc.stdout)
                if isinstance(data, Mapping) and data.get("ok") is True:
                    return {
                        "ok": True,
                        "matched": bool(data.get("matched", False)),
                        "bypassed": bool(data.get("bypassed", False)),
                        "bypass_reason": str(data.get("bypass_reason") or ""),
                        "capability_id": str(data.get("capability_id") or ""),
                        "rule_id": str(data.get("rule_id") or ""),
                        "replacement_command": str(data.get("replacement_command") or ""),
                        "score": float(data.get("score", 0.0)),
                        "engine": "blood_s0",
                        "latency_ms": float(data.get("latency_ms", (time.perf_counter() - t0) * 1000.0)),
                        "tokens_saved": int(data.get("tokens_saved", 0)),
                        "usd_cost": 0.0,
                        "fallback_used": False,
                        "fallback_reason": None,
                    }
                fallback_reason = "invalid_response"
        except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
            fallback_reason = f"binary_error:{type(exc).__name__}"

    # Pure-Python fallback with exact parity.
    cmd_str = command if isinstance(command, str) else ""
    if _BYPASS_CMD_RE.search(cmd_str):
        return {
            "ok": True,
            "matched": False,
            "bypassed": True,
            "bypass_reason": "allow_adhoc_bypass",
            "capability_id": "",
            "rule_id": "",
            "replacement_command": "",
            "score": 0.0,
            "engine": "python_fallback",
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
            "tokens_saved": 0,
            "usd_cost": 0.0,
            "fallback_used": True,
            "fallback_reason": fallback_reason,
        }

    cmd_norm = strip_quoted_message_args(cmd_str).strip().lower()
    if not cmd_norm:
        return {
            "ok": True,
            "matched": False,
            "bypassed": False,
            "bypass_reason": "",
            "capability_id": "",
            "rule_id": "",
            "replacement_command": "",
            "score": 0.0,
            "engine": "python_fallback",
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
            "tokens_saved": 0,
            "usd_cost": 0.0,
            "fallback_used": True,
            "fallback_reason": fallback_reason,
        }

    best: tuple[float, dict[str, Any]] | None = None
    for entry in norm_entries:
        score = 0.0
        for motif in entry["motifs"]:
            m_norm = motif.strip().lower()
            if m_norm and m_norm in cmd_norm:
                score = max(score, 10.0)
        if score > 0.0 and (
            best is None
            or score > best[0]
            or (score == best[0] and entry["capability_id"] < best[1]["capability_id"])
        ):
            best = (score, entry)

    if best is not None:
        b_score, b_entry = best
        cid = b_entry["capability_id"]
        repl = b_entry["replacement_command"] or f"fractalpus smartscripts run {cid} --input repo_root=."
        return {
            "ok": True,
            "matched": True,
            "bypassed": False,
            "bypass_reason": "",
            "capability_id": cid,
            "rule_id": cid,
            "replacement_command": repl,
            "score": float(b_score),
            "engine": "python_fallback",
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
            "tokens_saved": 0,
            "usd_cost": 0.0,
            "fallback_used": True,
            "fallback_reason": fallback_reason,
        }

    return {
        "ok": True,
        "matched": False,
        "bypassed": False,
        "bypass_reason": "",
        "capability_id": "",
        "rule_id": "",
        "replacement_command": "",
        "score": 0.0,
        "engine": "python_fallback",
        "latency_ms": (time.perf_counter() - t0) * 1000.0,
        "tokens_saved": 0,
        "usd_cost": 0.0,
        "fallback_used": True,
        "fallback_reason": fallback_reason,
    }


def evaluate_shell_command(
    command: str, *, ws_root: Path | str | None = None, ops_dir: Path | str | None = None,
    mode: str | None = None, payload: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None, write_ledger: bool = True,
    enable_live_s1: bool = False, enable_live_s2: bool = False,
    binary_path: Path | str | None = None,
    capability_entries: Sequence[Mapping[str, Any]] | None = None,
    use_blood_s0: bool = True,
) -> InterceptionDecision:
    """Evaluate a shell command against SmartScript & CLI organ interception rules.

    Hot path uses S0 pure-Python lexical parsing (<2ms median). Strictly fail-open.
    """
    t0 = time.perf_counter()
    try:
        active_env: Mapping[str, str] = os.environ if env is None else env
        root_path, ops_path = _resolve_paths(ws_root, ops_dir)
        if not isinstance(command, str) or not command.strip():
            return _allow("empty command", _resolve_mode(mode, active_env, ops_path), t0)

        facts = extract_command_facts(command)
        if _is_fast_allowed(command, facts=facts):
            return _allow("fast-path allowed", _resolve_mode(mode, active_env, ops_path), t0)

        eff_mode = _resolve_mode(mode, active_env, ops_path)
        if eff_mode == "off":
            return _allow("interceptor mode is off", "off", t0)

        stripped = facts.stripped
        eval_facts = CommandFacts(
            facts.raw, stripped, facts.segments, facts.has_chain_sep, facts.has_pipe,
            facts.has_newline, facts.has_loop, facts.has_sleep, facts.has_inline_interpreter,
            facts.has_python_inline, facts.is_canonical_fractalpus, facts.is_readonly_search,
            facts.is_simple_everyday, facts.is_simple_python_script, facts.is_simple_ps_read,
            facts.touches_memory_path, facts.touches_sensitive_ops_path, facts.inline_bodies,
            tuple(_iter_word_tokens(stripped)), facts.norm_stripped,
        )
        matched_rule: InterceptionRule | None = None
        for rule in INTERCEPTION_RULES:
            fn = rule.matcher
            if (fn(stripped, command, eval_facts) if fn in _FACT_AWARE_MATCHERS else fn(stripped, command)):  # type: ignore[call-arg]
                matched_rule = rule
                break

        if matched_rule is None and CURATED_PORTAL_PACK_IDS:
            try:
                portal_match = match_curated_portal_for_command(stripped)
            except Exception:
                portal_match = None
            matched_rule = _coerce_curated_portal_rule(portal_match)

        if matched_rule is None:
            if use_blood_s0 and capability_entries:
                s0_match = match_command_blood_s0(
                    command, capability_entries, binary_path=binary_path
                )
                if s0_match.get("matched") and not s0_match.get("bypassed"):
                    cid = str(s0_match.get("capability_id") or "")
                    rule_id = str(s0_match.get("rule_id") or cid)
                    repl = str(
                        s0_match.get("replacement_command")
                        or f"fractalpus smartscripts run {cid} --input repo_root=."
                    )
                    action = "deny" if eff_mode == "enforce" else "advisory"
                    eid = uuid.uuid4().hex
                    receipt = build_interception_decision_receipt(
                        action=action,
                        rule_id=rule_id,
                        target_id=cid,
                        replacement_command=repl,
                        latency_ms=float(s0_match.get("latency_ms", (time.perf_counter() - t0) * 1000.0)),
                        event_id=eid,
                        mode=eff_mode,
                        estimated_tokens_saved=int(s0_match.get("tokens_saved", 0)),
                    )
                    effect = receipt["decision_effect"]
                    effect["engine"] = s0_match.get("engine")
                    effect["latency_ms"] = s0_match.get("latency_ms")
                    effect["tokens_saved"] = s0_match.get("tokens_saved", 0)
                    effect["usd_cost"] = 0.0
                    effect["fallback_used"] = bool(s0_match.get("fallback_used", False))
                    return InterceptionDecision(
                        action, True, rule_id, cid, repl, None,
                        f"Blood S0 motif matched '{cid}'; run `{repl}`.",
                        eff_mode, None, (time.perf_counter() - t0) * 1000.0,
                        effect, receipt["decision_contract"],
                    )
            if enable_live_s1 and not facts.is_readonly_search:
                route = route_command_3gear(
                    command, ws_root=ws_root, ops_dir=ops_dir, mode=eff_mode,
                    env=active_env, enable_s1=True, enable_s2=enable_live_s2, _skip_s0=True, _facts=facts,
                )
                if route.matched and route.target_id:
                    return InterceptionDecision(
                        route.action, True, route.rule_id or route.target_id, route.target_id,
                        route.replacement_command, None, route.reason, eff_mode, None,
                        (time.perf_counter() - t0) * 1000.0,
                    )
            return _allow("no rule matched", eff_mode, t0)

        replacement_cmd = _build_replacement_command(matched_rule, stripped, ops_dir=ops_path)
        raw_reason = _extract_raw_adhoc_reason(stripped, payload)
        ticket_logged = False
        if raw_reason is not None:
            bypass_reason: str | None = "raw_adhoc_reason"
            if write_ledger and ops_path is not None:
                ticket_logged = _emit_self_heal_ticket(ops_path, matched_rule, command, raw_reason, replacement_cmd)
        else:
            bypass_reason = _check_explicit_bypass(command, active_env, payload)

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

        safe_bypass = _redact_text(bypass_reason) if bypass_reason is not None else None
        safe_rule = matched_rule.rule_id
        safe_target = matched_rule.target_id
        safe_mcp = matched_rule.mcp_tool
        safe_repl = _redact_text(replacement_cmd)

        auto_heal_triggered = False
        fallback_count = 0
        if safe_bypass is not None and matched_rule.kind == "smartscript":
            norm_ops = os.path.normcase(os.path.abspath(str(ops_path))) if ops_path is not None else ""
            fb_key = (norm_ops, safe_target)
            fallback_count = _FALLBACK_COUNTS.get(fb_key, 0) + 1
            _FALLBACK_COUNTS[fb_key] = fallback_count
            if fallback_count >= _resolve_auto_heal_threshold(active_env):
                auto_heal_triggered = True
                if write_ledger and ops_path is not None:
                    _emit_auto_heal_trigger(
                        ops_path,
                        rule_id=safe_rule,
                        target_id=safe_target,
                        bypass_reason=safe_bypass,
                        fallback_count=fallback_count,
                        command=command,
                        replacement_command=safe_repl,
                        raw_reason=raw_reason,
                    )

        if safe_bypass is not None:
            action, reason = "allow", f"fail-open bypass ({safe_bypass})"
            if auto_heal_triggered:
                reason = (
                    f"{reason} [AUTO-HEAL TRIGGERED: repeated fallbacks ({fallback_count}) "
                    f"for '{safe_target}'; queued recompilation ticket]"
                )
        else:
            action = "advisory" if matched_rule.advisory_only else ("deny" if eff_mode == "enforce" else "advisory")
            verb = "blocked" if action == "deny" else "matched (advisory)"
            mcp_part = f" (MCP: {safe_mcp})" if safe_mcp else ""
            reason = (
                f"Ad-hoc '{safe_rule}' {verb}; run `{safe_repl}`{mcp_part}. "
                'Escape hatch (shell-safe comment, logs self-heal ticket): append `# --raw-adhoc-reason "<reason>"` '
                "(or `# allow-adhoc` / `FRACTALPUS_ALLOW_ADHOC=1`)."
            )

        eid = uuid.uuid4().hex
        receipt = build_interception_decision_receipt(
            action=action, rule_id=safe_rule, target_id=safe_target, replacement_command=safe_repl,
            bypass_reason=safe_bypass, latency_ms=(time.perf_counter() - t0) * 1000.0, event_id=eid,
            mode=eff_mode, estimated_usd_saved=matched_rule.estimated_usd_saved,
            estimated_tokens_saved=matched_rule.estimated_tokens_saved,
            estimated_ms_saved=matched_rule.estimated_ms_saved,
        )
        contract, effect = receipt["decision_contract"], receipt["decision_effect"]
        if auto_heal_triggered:
            effect["auto_heal_triggered"] = True
            effect["fallback_count"] = fallback_count

        if write_ledger and ops_path is not None:
            detail: dict[str, Any] = {
                "action": "bypassed_fail_open" if safe_bypass else "intercepted_redirect",
                "decision": action, "bypass_reason": safe_bypass, "rule_id": safe_rule,
                "mode": eff_mode, "target_id": safe_target, "target_kind": matched_rule.kind,
                "replacement_command": safe_repl, "mcp_tool": safe_mcp,
                "command_sha256": _sha256_text(command),
                "decision_contract": contract, "decision_effect": effect,
            }
            if raw_reason is not None:
                detail["raw_adhoc_reason"] = _redact_text(raw_reason)[:500]
                detail["self_heal_ticket_logged"] = ticket_logged
            if auto_heal_triggered:
                detail["auto_heal_triggered"] = True
                detail["fallback_count"] = fallback_count
            _emit_ledger_event(
                ops_path, detail=detail, event_id=eid,
                timestamp_utc=effect["timestamp_utc"], provenance=effect["provenance"], pre_redacted=True,
            )

        latency_ms = (time.perf_counter() - t0) * 1000.0
        effect["measured_benefit"]["latency_ms"] = latency_ms
        return InterceptionDecision(action, True, safe_rule, safe_target, safe_repl, safe_mcp, reason, eff_mode, safe_bypass, latency_ms, effect, contract)
    except Exception as exc:  # pragma: no cover - strict fail-open guard
        return _allow(f"fail-open internal error: {type(exc).__name__}", "enforce", t0, bypass_reason=f"internal_error:{type(exc).__name__}")


def _list_healthy_smartscript_ids(ops_dir: Path | None) -> list[str]:
    if ops_dir is None:
        return []
    seen: set[str] = set()
    healthy: list[str] = []
    for cand_ops in _DEFAULT_HEALTH_CACHE._candidate_ops_dirs(ops_dir):
        ok, data = _DEFAULT_HEALTH_CACHE._read_json_cached(cand_ops / "smartscripts" / "capability_index.json")
        skills = data.get("skills") if ok and isinstance(data, dict) else None
        if not isinstance(skills, list) and ok and isinstance(data, dict):
            skills = data.get("scripts")
        if not isinstance(skills, list):
            continue
        for item in skills:
            if not isinstance(item, dict):
                continue
            sid = item.get("skill_id")
            if not isinstance(sid, str) or sid in seen:
                continue
            seen.add(sid)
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
    action: str
    matched: bool
    rule_id: str | None
    target_id: str | None
    replacement_command: str | None
    reason: str
    gear_used: str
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
        d = asdict(self)
        d["tool_calls"] = list(self.tool_calls)
        return d


def _route_receipt(
    action: str, matched: bool, reason: str, gear_used: str, t0: float, **kw: Any
) -> ThreeGearRouteReceipt:
    return ThreeGearRouteReceipt(
        engine="3gear_smartscript_v2", dag_id="adhoc-intent-router", action=action, matched=matched,
        rule_id=kw.pop("rule_id", None), target_id=kw.pop("target_id", None),
        replacement_command=kw.pop("replacement_command", None), reason=reason,
        gear_used=gear_used, latency_ms=(time.perf_counter() - t0) * 1000.0, **kw,
    )


def load_adhoc_intent_router_dag(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Load the ``smartscripts/adhoc_intent_router.smartscript.json`` DAG definition."""
    candidates = ([Path(repo_root) / _ROUTER_DAG_REL_PATH] if repo_root is not None else []) + [_REPO_ROOT_FALLBACK / _ROUTER_DAG_REL_PATH]
    for path in candidates:
        if not path.is_file():
            continue
        raw_data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw_data, dict):
            continue
        if HAS_SMARTSCRIPT_DEPOT and _depot_load_manifest_from_file is not None:
            try:
                manifest = _depot_load_manifest_from_file(path)
                merged = dict(manifest.to_dict())
                merged.update(raw_data)
                return merged
            except Exception:
                pass
        return raw_data
    raise FileNotFoundError(f"SmartScript DAG not found: {_ROUTER_DAG_REL_PATH}")


def _resolve_jev_model() -> str:
    """Resolve hosted Jev model slug from SSOT (zero hardcoded model literals)."""
    try:
        from scripts import config_loader as _cfg_loader

        slug = getattr(_cfg_loader, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
        load_cfg = getattr(_cfg_loader, "load_config", None)
        cfg = load_cfg() if callable(load_cfg) else None
        cfg_model = cfg.get("jev", {}).get("model") if isinstance(cfg, Mapping) and isinstance(cfg.get("jev"), Mapping) else None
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


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _run_s1_jev_gate(command: str, facts: CommandFacts, healthy_ids: list[str], ops_dir: Path | None) -> dict[str, Any]:
    """Invoke hosted Jev S1 ``noul`` + ``choice`` gate for ambiguous shell commands."""
    t0 = time.perf_counter()
    model = _resolve_jev_model()

    def _fail(reason: str, **extra: Any) -> dict[str, Any]:
        return {"ok": False, "jev_model": model or None, "fallback_reason": reason, "latency_ms": (time.perf_counter() - t0) * 1000.0, **extra}

    if not healthy_ids:
        return _fail("no_healthy_smartscripts")
    try:
        from fractalpus import jev_adapter as _ja
    except Exception as exc:
        return _fail(f"jev_adapter_unavailable:{type(exc).__name__}")

    criteria = {"none_benign": "Read-only search, inspection, build, or ordinary single dev command that should NOT be redirected."}
    criteria.update({sid: f"Operational workflow matching the '{sid}' SmartScript." for sid in healthy_ids})
    state = {
        "task": "adhoc_intent_router_s1", "command": _redact_text(command)[:2000],
        "executable": facts.segments[0].executable if facts.segments else "",
        "subcommand": facts.segments[0].subcommand if facts.segments else "",
        "has_chain_sep": facts.has_chain_sep, "has_loop": facts.has_loop,
        "has_inline_interpreter": facts.has_inline_interpreter, "is_readonly_search": facts.is_readonly_search,
    }
    questions = [
        {"id": "is_operational_workflow", "type": "noul", "instructions": "Is this shell command performing a multi-step operational workflow that should be routed to a compiled SmartScript rather than a benign command?"},
        {"id": "target_smartscript", "type": "choice", "instructions": "Select the best matching healthy SmartScript or none_benign.", "criteria": criteria},
    ]
    ledger_path = (ops_dir / "jev_receipts.jsonl") if ops_dir is not None else None
    try:
        decision = _ja.ask_pack(
            state, questions, model=model or None, caller_scope="fractalpus.smartscripts.adhoc_intent_router.s1",
            receipt_ledger_path=ledger_path, emit_receipt=ledger_path is not None,
        )
    except Exception as exc:
        return _fail(f"jev_call_failed:{type(exc).__name__}")

    elapsed = (time.perf_counter() - t0) * 1000.0
    if getattr(decision, "status", None) != "ok":
        return {
            "ok": False, "jev_model": getattr(decision, "model", None) or model or None,
            "jev_call_id": getattr(decision, "call_id", None),
            "fallback_reason": getattr(decision, "fallback_reason", None) or getattr(decision, "error_code", None) or f"jev_status_{getattr(decision, 'status', 'unknown')}",
            "latency_ms": elapsed,
        }

    raw_ans = getattr(decision, "answer", None)
    answers: Mapping[str, Any] = (
        raw_ans["answers"] if isinstance(raw_ans, Mapping) and isinstance(raw_ans.get("answers"), Mapping)
        else (raw_ans if isinstance(raw_ans, Mapping) else (getattr(decision, "answers", None) if isinstance(getattr(decision, "answers", None), Mapping) else {}))
    )
    op_ans, ch_ans = answers.get("is_operational_workflow"), answers.get("target_smartscript")
    raw_top_conf = getattr(decision, "confidence", None)
    choice_conf: float | None = float(raw_top_conf) if _is_num(raw_top_conf) else None
    choice_val: str | None = None

    if isinstance(ch_ans, str) and ch_ans.strip():
        choice_val = ch_ans.strip()
    elif isinstance(ch_ans, Mapping):
        raw_c = ch_ans.get("choice") or ch_ans.get("value") or ch_ans.get("label")
        choice_val = raw_c.strip() if isinstance(raw_c, str) else None
        raw_conf = ch_ans.get("confidence") or ch_ans.get("probability")
        choice_conf = float(raw_conf) if _is_num(raw_conf) else choice_conf
    elif hasattr(ch_ans, "choice"):
        choice_val = str(getattr(ch_ans, "choice") or "").strip() or None
        raw_conf = getattr(ch_ans, "probability", None) or getattr(ch_ans, "confidence", None)
        choice_conf = float(raw_conf) if _is_num(raw_conf) else choice_conf

    is_op = False
    if isinstance(op_ans, bool):
        is_op = op_ans
    elif _is_num(op_ans):
        is_op = float(op_ans) >= 0.5
    elif isinstance(op_ans, str):
        s_op = op_ans.strip().lower()
        try:
            is_op = float(s_op) >= 0.5
        except ValueError:
            is_op = s_op in {"yes", "true", "1"}
    elif isinstance(op_ans, Mapping):
        nv = op_ans.get("noul")
        prob = nv if _is_num(nv) else op_ans.get("probability")
        is_op = bool(op_ans.get("value") is True or (_is_num(prob) and float(prob) >= 0.5))
    elif hasattr(op_ans, "noul") and _is_num(getattr(op_ans, "noul", None)):
        is_op = float(getattr(op_ans, "noul")) >= 0.5
    elif hasattr(op_ans, "probability") and _is_num(getattr(op_ans, "probability", None)):
        is_op = float(getattr(op_ans, "probability")) >= 0.5

    resolved_model = getattr(decision, "answered_model", None) or getattr(decision, "requested_model", None) or getattr(decision, "model", None) or model or None
    return {
        "ok": True, "jev_call_id": getattr(decision, "call_id", None), "jev_model": resolved_model,
        "jev_latency_ms": float(getattr(decision, "latency_ms", None) or elapsed),
        "jev_choice": choice_val, "jev_confidence": choice_conf, "is_operational": is_op,
        "escalate_s2": bool(is_op and (choice_val is None or choice_val == "none_benign" or (choice_conf is not None and choice_conf < 0.75))),
        "latency_ms": elapsed,
    }


def _git_log_oneline(root: Path, limit: int = 10) -> list[str]:
    import subprocess
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "log", "-n", str(max(1, min(limit, 50))), "--oneline"],
            capture_output=True, text=True, timeout=3, check=False, **windows_silent_subprocess_kwargs(),
        )
        return [ln for ln in proc.stdout.splitlines() if ln.strip()] if proc.returncode == 0 else []
    except Exception:
        return []


def _collect_architectural_context(ws_root: Path | None, ops_dir: Path | None, healthy_ids: list[str]) -> dict[str, Any]:
    ctx: dict[str, Any] = {"healthy_smartscripts": list(healthy_ids), "dag_loaded": False, "recent_git_log": []}
    try:
        dag = load_adhoc_intent_router_dag(ws_root)
        ctx.update(dag_loaded=True, dag_id=dag.get("id"), dag_nodes=[n.get("id") for n in dag.get("nodes", []) if isinstance(n, Mapping)])
    except Exception:
        pass
    if ops_dir is not None and (idx_path := ops_dir / "smartscripts" / "capability_index.json").is_file():
        try:
            ctx["capability_index"] = json.loads(idx_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    if ws_root is not None and (ws_root / ".git").exists():
        ctx["recent_git_log"] = _git_log_oneline(ws_root, 10)
    return ctx


def _build_curiosity_tools(ws_root: Path | None) -> dict[str, Callable[..., Any]]:
    root = (ws_root or _REPO_ROOT_FALLBACK).resolve()

    def _safe(rel: str) -> Path | None:
        try:
            cand = (root / rel).resolve()
            return cand if (cand == root or root in cand.parents) else None
        except Exception:
            return None

    def read_file(path: str, max_chars: int = 8000) -> str:
        p = _safe(path)
        return p.read_text(encoding="utf-8", errors="replace")[:max_chars] if (p and p.is_file()) else f"error: unreadable path {path}"

    def list_files(subdir: str = ".") -> list[str]:
        p = _safe(subdir)
        return sorted(child.name for child in p.iterdir())[:200] if (p and p.is_dir()) else []

    def search_code(query: str, subdir: str = ".") -> list[str]:
        p = _safe(subdir)
        if not (p and query):
            return []
        hits: list[str] = []
        q_low = query.lower()
        for f in p.rglob("*.py"):
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for idx, line in enumerate(lines, 1):
                if q_low in line.lower():
                    hits.append(f"{f.relative_to(root)}:{idx}: {line.strip()[:160]}")
                    if len(hits) >= 40:
                        return hits
        return hits

    return {"read_file": read_file, "list_files": list_files, "search_code": search_code, "git_log": lambda limit=10: _git_log_oneline(root, limit)}


def _run_s2_openrouter_explain(
    command: str, facts: CommandFacts, healthy_ids: list[str],
    ws_root: Path | None, ops_dir: Path | None, s1_verdict: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Delegate to SmartScriptAgenticEngine if available; else thin OpenRouterClient shim."""
    t0 = time.perf_counter()
    try:
        from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine  # type: ignore[import-not-found]
        res = SmartScriptAgenticEngine(repo_root=ws_root or _REPO_ROOT_FALLBACK).run(
            load_adhoc_intent_router_dag(ws_root),
            inputs={"command": _redact_text(command), "healthy_smartscripts": healthy_ids, "s1_verdict": dict(s1_verdict or {})},
        )
        if isinstance(res, Mapping):
            return {
                "ok": True, "openrouter_model": res.get("openrouter_model"), "cache_hit": bool(res.get("cache_hit", False)),
                "s2_explanation": res.get("explanation") or res.get("s2_explanation"),
                "s2_suggestion": res.get("suggestion") or res.get("s2_suggestion"),
                "tool_calls": list(res.get("tool_calls") or []), "latency_ms": (time.perf_counter() - t0) * 1000.0,
            }
    except Exception:
        pass

    try:
        from fractalpus.intel.openrouter_client import OpenRouterClient
    except Exception as exc:
        return {"ok": False, "fallback_reason": f"openrouter_unavailable:{type(exc).__name__}", "latency_ms": (time.perf_counter() - t0) * 1000.0}

    model = _resolve_openrouter_floor_model()
    cache_dir = (ops_dir / "cache") if ops_dir is not None else (_REPO_ROOT_FALLBACK / ".ops" / "cache")
    client = OpenRouterClient(default_model=model, cache_path=cache_dir / "adhoc_intent_router_s2.sqlite")
    if not client.has_api_key():
        return {"ok": False, "openrouter_model": model, "fallback_reason": "openrouter_api_key_missing", "latency_ms": (time.perf_counter() - t0) * 1000.0}

    tool_calls_log: list[dict[str, Any]] = []
    if not facts.is_readonly_search and ws_root is not None:
        recent = _build_curiosity_tools(ws_root)["git_log"](5)
        tool_calls_log.append({"tool": "git_log", "args": {"limit": 5}, "count": len(recent)})

    prompt = json.dumps(
        {
            "task": "Classify whether this shell command should route to a healthy SmartScript.",
            "command": _redact_text(command)[:2000],
            "s0_executable": facts.segments[0].executable if facts.segments else "",
            "s0_subcommand": facts.segments[0].subcommand if facts.segments else "",
            "s1_verdict": dict(s1_verdict or {}),
            "healthy_smartscripts": healthy_ids,
            "architectural_context": _collect_architectural_context(ws_root, ops_dir, healthy_ids),
            "response_schema": {"target_id": "string or null", "explanation": "string", "suggestion": "string"},
        },
        ensure_ascii=False,
    )
    try:
        resp = client.chat_json(
            messages=[
                {"role": "system", "content": "You are the Fractalpus 3-Gear Ad-Hoc Intent Router S2 explainer. Distinguish read-only searches and quoted literals from real operational workflows. Return strict JSON matching response_schema."},
                {"role": "user", "content": prompt},
            ],
            model=model,
        )
    except Exception as exc:
        return {"ok": False, "openrouter_model": model, "fallback_reason": f"openrouter_call_failed:{type(exc).__name__}", "tool_calls": tool_calls_log, "latency_ms": (time.perf_counter() - t0) * 1000.0}

    parsed = resp.get("parsed") if isinstance(resp, Mapping) else getattr(resp, "parsed", None)
    if not isinstance(parsed, Mapping):
        parsed = resp if isinstance(resp, Mapping) else {}
    return {
        "ok": True, "openrouter_model": getattr(resp, "model", None) or model,
        "cache_hit": bool(resp.get("cache_hit", False) if isinstance(resp, Mapping) else getattr(resp, "cache_hit", False)),
        "s2_explanation": parsed.get("explanation"), "s2_suggestion": parsed.get("suggestion"),
        "target_id": parsed.get("target_id"), "tool_calls": tool_calls_log, "latency_ms": (time.perf_counter() - t0) * 1000.0,
    }


def route_command_3gear(
    command: str, *, ws_root: Path | str | None = None, ops_dir: Path | str | None = None,
    mode: str | None = None, env: Mapping[str, str] | None = None,
    enable_s1: bool = True, enable_s2: bool = False,
    s1_runner: Callable[[str, CommandFacts, list[str], Path | None], Mapping[str, Any]] | None = None,
    s2_runner: Callable[..., Mapping[str, Any]] | None = None,
    _skip_s0: bool = False, _facts: CommandFacts | None = None,
) -> ThreeGearRouteReceipt:
    """Execute the 3-Gear ``adhoc-intent-router`` SmartScript DAG (S0 -> S1 -> S2)."""
    t0 = time.perf_counter()
    active_env: Mapping[str, str] = os.environ if env is None else env
    root_path, ops_path = _resolve_paths(ws_root, ops_dir)
    facts = _facts if _facts is not None else extract_command_facts(command)

    if not _skip_s0:
        s0 = evaluate_shell_command(command, ws_root=ws_root, ops_dir=ops_dir, mode=mode, env=active_env, write_ledger=False)
        if s0.matched or s0.bypass_reason is not None:
            return _route_receipt(s0.action, s0.matched, s0.reason, "s0_exact", t0, rule_id=s0.rule_id, target_id=s0.target_id, replacement_command=s0.replacement_command)
    if facts.is_readonly_search:
        return _route_receipt("allow", False, "readonly search/inspect isolated by S0 lexical parser", "s0_lexical", t0)

    eff_mode = _resolve_mode(mode, active_env, ops_path)
    if eff_mode == "off" or not enable_s1:
        return _route_receipt("allow", False, "no S0 rule matched", "s0_lexical", t0)

    healthy_ids = _list_healthy_smartscript_ids(ops_path)
    s1_res = dict((s1_runner or _run_s1_jev_gate)(command, facts, healthy_ids, ops_path) or {})
    s1_ok = bool(s1_res.get("ok"))
    jev_fields = {k: s1_res.get(k) for k in ("jev_call_id", "jev_model", "jev_latency_ms", "jev_choice", "jev_confidence")}
    jev_choice = jev_fields["jev_choice"]
    fallback = s1_res.get("fallback_reason")

    if s1_ok and isinstance(jev_choice, str) and jev_choice in healthy_ids and s1_res.get("is_operational"):
        repl = f"fractalpus smartscripts run {jev_choice} --input repo_root=."
        return _route_receipt(
            "advisory" if eff_mode == "advisory" else "deny", True,
            f"S1 Jev routed command to healthy SmartScript '{jev_choice}': `{repl}`", "s1_jev", t0,
            rule_id=jev_choice, target_id=jev_choice, replacement_command=repl, **jev_fields,
        )

    if enable_s2 and (s1_res.get("escalate_s2") or not s1_ok):
        s2_res = dict((s2_runner or _run_s2_openrouter_explain)(command, facts, healthy_ids, root_path, ops_path, s1_res) or {})
        if s2_res.get("ok"):
            s2_target = s2_res.get("target_id")
            matched_s2 = isinstance(s2_target, str) and s2_target in healthy_ids
            return _route_receipt(
                "advisory" if matched_s2 else "allow", matched_s2,
                str(s2_res.get("s2_explanation") or "S2 explained command"), "s2_openrouter", t0,
                rule_id=s2_target if matched_s2 else None, target_id=s2_target if matched_s2 else None,
                replacement_command=f"fractalpus smartscripts run {s2_target} --input repo_root=." if matched_s2 else None,
                openrouter_model=s2_res.get("openrouter_model"), cache_hit=bool(s2_res.get("cache_hit", False)),
                s2_explanation=s2_res.get("s2_explanation"), s2_suggestion=s2_res.get("s2_suggestion"),
                tool_calls=tuple(s2_res.get("tool_calls") or ()), fallback_reason=fallback, **jev_fields,
            )
        fallback = s2_res.get("fallback_reason") or fallback

    return _route_receipt(
        "allow", False, "S1 Jev classified command as benign" if s1_ok else f"fail-open ({fallback})",
        "s1_jev" if s1_ok else "s0_lexical", t0, fallback_reason=fallback, **jev_fields,
    )


def suggest_smartscript_for_command(
    command: str, *, ws_root: Path | str | None = None, ops_dir: Path | str | None = None,
    semantic_matcher: Callable[[str, list[str]], Mapping[str, Any] | None] | None = None,
    env: Mapping[str, str] | None = None, use_s1_jev: bool = False, use_s2_openrouter: bool = False,
    binary_path: Path | str | None = None,
    capability_entries: Sequence[Mapping[str, Any]] | None = None,
    use_blood_s0: bool = True,
) -> dict[str, Any]:
    """Suggest a healthy SmartScript for ``command``: S0 exact (<1ms), Blood S0 motif, optional S1 Jev/S2, or semantic hook."""
    t0 = time.perf_counter()
    dec = evaluate_shell_command(command, ws_root=ws_root, ops_dir=ops_dir, mode="advisory", env=env, write_ledger=False)
    if dec.matched and dec.bypass_reason is None and dec.target_id:
        return {
            "matched": True, "match_tier": "s0_exact", "rule_id": dec.rule_id,
            "target_id": dec.target_id, "replacement_command": dec.replacement_command,
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
            "engine": "s0_exact", "tokens_saved": 0, "usd_cost": 0.0, "fallback_used": False,
        }
    if use_blood_s0 and capability_entries and isinstance(command, str) and command.strip():
        s0_match = match_command_blood_s0(command, capability_entries, binary_path=binary_path)
        if s0_match.get("matched") and not s0_match.get("bypassed"):
            return {
                "matched": True, "match_tier": "blood_s0",
                "rule_id": s0_match.get("rule_id"),
                "target_id": s0_match.get("capability_id"),
                "replacement_command": s0_match.get("replacement_command"),
                "confidence": s0_match.get("score"),
                "latency_ms": float(s0_match.get("latency_ms", (time.perf_counter() - t0) * 1000.0)),
                "engine": s0_match.get("engine"),
                "tokens_saved": int(s0_match.get("tokens_saved", 0)),
                "usd_cost": 0.0,
                "fallback_used": bool(s0_match.get("fallback_used", False)),
            }
    if use_s1_jev and isinstance(command, str) and command.strip():
        route = route_command_3gear(command, ws_root=ws_root, ops_dir=ops_dir, mode="advisory", env=env, enable_s1=True, enable_s2=use_s2_openrouter, _skip_s0=True)
        return {
            "matched": route.matched, "match_tier": route.gear_used, "rule_id": route.rule_id,
            "target_id": route.target_id, "replacement_command": route.replacement_command,
            "confidence": route.jev_confidence, "jev_call_id": route.jev_call_id, "jev_model": route.jev_model,
            "openrouter_model": route.openrouter_model, "s2_explanation": route.s2_explanation,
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
            if isinstance(sem, Mapping) and isinstance((sid := sem.get("skill_id") or sem.get("target_id")), str) and sid in healthy_ids:
                repl = sem["replacement_command"] if isinstance(sem.get("replacement_command"), str) and sem["replacement_command"].strip() else f"fractalpus smartscripts run {sid} --input repo_root=."
                return {"matched": True, "match_tier": "s2_semantic", "rule_id": None, "target_id": sid, "replacement_command": repl, "confidence": sem.get("confidence"), "latency_ms": (time.perf_counter() - t0) * 1000.0}
    return {"matched": False, "match_tier": "none", "rule_id": None, "target_id": None, "replacement_command": None, "latency_ms": (time.perf_counter() - t0) * 1000.0}


# ---------------------------------------------------------------------------
# 5. Trajectory Distillation (delegates motif mining to smartscript-depot)
# ---------------------------------------------------------------------------

_STEP_ARG_PARAM_RE = re.compile(r"^step(\d+)_arg(\d+)(?:_\d+)?$")
_STEP_ARGV_PARAM_RE = re.compile(r"^step(\d+)_argv(?:_\d+)?$")
_STEP_NAMED_PARAM_RE = re.compile(r"^step(\d+)_([a-z0-9_]+)$")
_ZERO_VALUES: dict[str, Any] = {"int": 0, "float": 0.0, "bool": False, "list": [], "dict": {}}


def _build_replay_inputs(primary_dag: Any, sample_traj: Any | None) -> dict[str, Any]:
    replay_inputs: dict[str, Any] = {}
    steps = list(getattr(sample_traj, "steps", ()) or ()) if sample_traj is not None else []
    traj_inputs = getattr(sample_traj, "inputs", {}) if sample_traj is not None else {}
    for spec in getattr(primary_dag, "input_schema", ()) or ():
        name = str(spec.name)
        if name in traj_inputs:
            replay_inputs[name] = traj_inputs[name]
        elif (m := _STEP_ARG_PARAM_RE.match(name)) and (si := int(m.group(1))) < len(steps) and steps[si].cli_anchor is not None and (ai := int(m.group(2))) < len(steps[si].cli_anchor.argv):
            replay_inputs[name] = steps[si].cli_anchor.argv[ai]
        elif (m := _STEP_ARGV_PARAM_RE.match(name)) and (si := int(m.group(1))) < len(steps):
            s = steps[si]
            if "argv" in s.params:
                replay_inputs[name] = list(s.params["argv"])
            elif s.cli_anchor is not None:
                replay_inputs[name] = list(s.cli_anchor.argv)
        elif (m := _STEP_NAMED_PARAM_RE.match(name)) and (si := int(m.group(1))) < len(steps) and m.group(2) in steps[si].params:
            replay_inputs[name] = steps[si].params[m.group(2)]
        elif spec.default is not None:
            replay_inputs[name] = spec.default
        elif spec.required:
            val = _ZERO_VALUES.get((getattr(spec, "param_type", "str") or "").strip().lower(), "")
            replay_inputs[name] = list(val) if isinstance(val, list) else (dict(val) if isinstance(val, dict) else val)
    return replay_inputs


def _split_compound_command_segments(command: str, *, posix_mode: bool) -> tuple[list[str] | None, str | None]:
    """Split ``command`` on unquoted ``&&`` / ``;`` and reject unsafe shell operators."""
    segments: list[str] = []
    in_single = in_double = False
    start = i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if posix_mode and not in_single and ch == "\\":
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and ch == "$" and i + 1 < n and command[i + 1] == "(":
            return None, "unsupported_shell_operator:$()"
        elif not in_single and ch == "`":
            return None, "unsupported_shell_operator:backtick"
        elif not in_single and not in_double:
            if ch == "|":
                return None, "unsupported_shell_operator:||" if (i + 1 < n and command[i + 1] == "|") else "unsupported_shell_operator:|"
            if ch in (">", "<"):
                return None, f"unsupported_shell_operator:{ch}"
            if ch in ("&", ";"):
                step = 2 if ch == "&" else 1
                if ch == "&" and not (i + 1 < n and command[i + 1] == "&"):
                    return None, "unsupported_shell_operator:&"
                if not (seg := command[start:i].strip()):
                    return None, "empty_compound_segment"
                segments.append(seg)
                i += step
                start = i
                continue
        i += 1
    if tail := command[start:].strip():
        segments.append(tail)
    return segments, None


def _run_depot_distill(
    norm_trajs: Sequence[Any], workflow_name: str, min_support: int
) -> tuple[int, list[dict[str, Any]]]:
    if not (HAS_SMARTSCRIPT_DEPOT and _DepotTraceEventV1 and _depot_mine_repeated_motifs and _depot_compile_motif_to_manifest):
        return 0, []
    try:
        ts = _utc_now_iso()
        events = []
        for traj in norm_trajs:
            for step in traj.steps:
                argv = list(step.cli_anchor.argv if step.cli_anchor else step.params.get("argv", ()))
                if _depot_check_airlock is not None:
                    try:
                        _depot_check_airlock(" ".join(str(a) for a in argv))
                    except Exception:
                        continue
                events.append(
                    _DepotTraceEventV1(
                        session_id=traj.trajectory_id,
                        step_op=(step.cli_anchor.argv[0] if step.cli_anchor and step.cli_anchor.argv else step.action),
                        args_template={"argv": argv},
                        effect_row=("cli.exec",), latency_ms=0.0, cost_usd=0.0,
                        ok=bool(step.succeeded and traj.verified), timestamp_utc=ts,
                    )
                )
        motifs = _depot_mine_repeated_motifs(events, min_occurrences=max(1, min_support), min_sessions=1)
        manifests = [res.manifest for m in motifs if (res := _depot_compile_motif_to_manifest(m, pack_id=f"{workflow_name}/{m.motif_id}")).manifest is not None]
        return len(motifs), manifests
    except Exception:
        return 0, []


def distill_intercepted_trajectories(
    commands: Sequence[str], *, workflow_name: str = "intercepted_cli_workflow",
    store_dir: Path | str | None = None, min_support: int = 2,
    step_executor: Callable[..., Mapping[str, Any]] | None = None,
    observed_outcomes: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Distill repeated intercepted CLI commands into a verified ``CompiledCerebellumDag``."""
    t0 = time.perf_counter()
    from fractalpus.smartscripts.cerebellum_cells.compiler import CerebellumAutoCompiler, replay_compiled_cerebellum
    from fractalpus.smartscripts.cerebellum_cells.trajectory import (
        ActionTrajectory, CliAnchor, TrajectoryStep, cluster_trajectories, normalize_trajectory,
    )

    posix_mode = os.name != "nt"
    outcomes_aligned = observed_outcomes is not None and len(observed_outcomes) == len(commands)
    norm_trajs: list[ActionTrajectory] = []
    rejected_shell: list[dict[str, Any]] = []
    cmd_count = 0

    for idx, raw_cmd in enumerate(commands):
        if not isinstance(raw_cmd, str) or not (cmd_str := raw_cmd.strip()):
            continue
        cmd_count += 1
        redacted = _redact_text(cmd_str)
        segments, reject_reason = _split_compound_command_segments(redacted, posix_mode=posix_mode)
        if reject_reason is not None:
            rejected_shell.append({"command_index": idx, "reason": reject_reason, "command_sha256": _sha256_text(cmd_str)})
            continue
        if not segments:
            continue

        cand = observed_outcomes[idx] if (outcomes_aligned and observed_outcomes is not None) else None
        outcome = cand if isinstance(cand, Mapping) else None
        if outcome is not None:
            ec = outcome.get("exit_code")
            raw_prov = str(outcome.get("provenance") or "").strip()
            out_ok = isinstance(ec, int) and not isinstance(ec, bool) and ec == 0 and outcome.get("ok") is not False and outcome.get("succeeded") is not False and raw_prov == "live_execution"
            traj_verified, traj_prov = (True, "live_execution") if out_ok else (False, raw_prov if raw_prov in {"dry_run", "synthetic_test"} else "dry_run")
            raw_so = outcome.get("step_outcomes") if isinstance(outcome.get("step_outcomes"), Sequence) and not isinstance(outcome.get("step_outcomes"), (str, bytes)) else outcome.get("steps")
            step_outcomes = raw_so if isinstance(raw_so, Sequence) and not isinstance(raw_so, (str, bytes)) else None
        else:
            out_ok, traj_verified, traj_prov, step_outcomes = False, False, "dry_run", None

        steps: list[TrajectoryStep] = []
        for seg in segments:
            try:
                raw_tokens = shlex.split(seg, posix=posix_mode)
            except ValueError:
                raw_tokens = seg.split()
            argv = [(t[1:-1] if (not posix_mode and len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"')) else t) for t in raw_tokens]
            if not argv:
                continue
            si = len(steps)
            step_ok = out_ok
            if step_outcomes is not None and si < len(step_outcomes) and isinstance((se := step_outcomes[si]), Mapping):
                if se.get("succeeded") is False or se.get("ok") is False:
                    step_ok = False
                elif "exit_code" in se:
                    s_ec = se.get("exit_code")
                    step_ok = isinstance(s_ec, int) and not isinstance(s_ec, bool) and s_ec == 0
            steps.append(TrajectoryStep(step_index=si, modality="cli", action="exec", params={"argv": list(argv)}, cli_anchor=CliAnchor(argv=list(argv), expected_exit_code=0), succeeded=step_ok))
        if steps:
            norm_trajs.append(normalize_trajectory(ActionTrajectory(
                trajectory_id=f"intercepted-{idx}-{_sha256_text(cmd_str)[:10]}",
                workflow_name=workflow_name, steps=steps, verified=traj_verified,
                provenance=traj_prov, source_tier="cli_interceptor",
            )))

    depot_motifs_count, depot_manifests = _run_depot_distill(norm_trajs, workflow_name, min_support)
    has_live = bool(norm_trajs) and observed_outcomes is not None and all(t.verified and t.provenance == "live_execution" for t in norm_trajs)
    can_certify = has_live and step_executor is not None
    clusters = cluster_trajectories(norm_trajs, min_support=min_support, require_verified=True, require_live_provenance=True)
    cluster_by_fp = {c.fingerprint: c for c in clusters}

    c_kwargs: dict[str, Any] = {"min_support": min_support, "require_verified": True, "require_live_provenance": True}
    if store_dir is not None:
        c_kwargs["store_dir"] = Path(store_dir)
    report = CerebellumAutoCompiler(**c_kwargs).compile(trajectories=norm_trajs, persist=(store_dir is not None and can_certify))

    primary_dag = report.compiled_dags[0] if report.compiled_dags else None
    replay_receipt = None
    replay_verified = False
    if primary_dag is not None and can_certify:
        mc = cluster_by_fp.get(primary_dag.fingerprint)
        sample_traj = mc.trajectories[0] if (mc and mc.trajectories) else (norm_trajs[0] if norm_trajs else None)
        replay_receipt = replay_compiled_cerebellum(primary_dag, step_executor=step_executor, inputs=_build_replay_inputs(primary_dag, sample_traj))
        replay_verified = replay_receipt.status in {"ok", "healed"} and replay_receipt.steps_passed == replay_receipt.steps_total

    consumer_receipt: dict[str, Any] | None = None
    if primary_dag is not None and can_certify and replay_verified:
        receipt_action, receipt_bypass = "deny", None
        consumer_receipt = {
            "changed": True, "provenance": "live_execution",
            "certified_by": "fractalpus.smartscripts.cerebellum_cells.compiler",
            "before": "ad_hoc_shell",
            "after": f"fractalpus smartscripts run {primary_dag.dag_id} --input repo_root=.",
            "receipt_id": primary_dag.dag_sha256,
        }
    elif primary_dag is None:
        receipt_action, receipt_bypass = "allow", "no_dag_compiled"
    elif not has_live:
        receipt_action, receipt_bypass = "allow", "unverified_observations"
    elif step_executor is None:
        receipt_action, receipt_bypass = "allow", "missing_step_executor"
    else:
        receipt_action, receipt_bypass = "allow", "replay_not_verified"

    receipt = build_interception_decision_receipt(
        action=receipt_action, rule_id=workflow_name,
        target_id=primary_dag.dag_id if primary_dag is not None else workflow_name,
        replacement_command=(f"fractalpus smartscripts run {primary_dag.dag_id} --input repo_root=." if primary_dag is not None else None),
        bypass_reason=receipt_bypass, latency_ms=(time.perf_counter() - t0) * 1000.0,
        identified_consumer="fractalpus.smartscripts.cerebellum_cells.compiler",
        activation_mechanism="fractalpus/smartscripts/adhoc_interceptor.py",
        consumer_receipt=consumer_receipt,
    )
    return {
        "workflow_name": workflow_name, "commands_count": cmd_count, "trajectories_count": len(norm_trajs),
        "clusters_count": len(clusters), "compiled_dags": list(report.compiled_dags), "compiled_dag": primary_dag,
        "dag_sha256": primary_dag.dag_sha256 if primary_dag is not None else None,
        "replay_verified": replay_verified, "replay_receipt": replay_receipt,
        "persisted_paths": list(report.persisted_paths), "rejected_unverified": list(report.rejected_unverified),
        "rejected_unsupported_shell": rejected_shell, "blocked_tier_b": list(report.blocked_tier_b),
        "decision_contract": receipt["decision_contract"], "decision_effect": receipt["decision_effect"],
        "depot_motifs_count": depot_motifs_count, "depot_manifests": depot_manifests,
    }
