"""Tier-1 Local Auto-Activation & Tier-2 Autonomous PR + Auto-Merge Gate.

Pure Python 3.10+ stdlib, fail-closed enforcement against immutable safety rails.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..holdout_gate import HoldoutGateReceipt, verify_holdout_receipt
from ._io import atomic_write_json, file_lock, sha256_canonical_json, utc_now_iso
from .events import emit_event
from .immutable_rails import (
    IMMUTABLE_RAIL_EXIT_CODE,
    IMMUTABLE_SURFACE_NAMES,
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_config_mutation,
    check_diff_immutable,
    check_path_immutable,
    normalize_repo_relpath,
)
from .lineage import record_lineage_entry

__all__ = [
    "TIER2_ALLOWLISTED_EXACT_PATHS",
    "TIER2_ALLOWLISTED_PREFIXES",
    "IMMUTABLE_SURFACE_NAMES",
    "is_tier2_allowlisted",
    "activate_tier1_overlay",
    "rollback_tier1_overlay",
    "evaluate_tier2_autopr_gate",
    "prepare_tier2_autopr_packet",
    "execute_tier2_autopr",
]

TIER2_ALLOWLISTED_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "scripts/graveyard_graph.py",
        "scripts/ci_failure_triage.py",
        "scripts/scar_harvester.py",
        "hooks/dogfood_telemetry_hook.py",
    }
)

TIER2_ALLOWLISTED_PREFIXES: tuple[str, ...] = (
    "tests/regressions/",
    "fractalpus/smartscripts/",
    "fractalpus/rsi/",
    "pcp/roles/",
)

_EXCLUDED_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "fractalpus/rsi/autopr.py",
        "fractalpus/rsi/cli.py",
        "fractalpus/rsi/loop.py",
        "fractalpus/rsi/daemon.py",
        "fractalpus/rsi/reflective_mutator.py",
        "fractalpus/rsi/ephemeral_promoter.py",
        "fractalpus/rsi/immutable_rails.py",
        "fractalpus/rsi/policy_mutator.py",
    }
)

_EXCLUDED_TEST_TOKENS: tuple[str, ...] = (
    "guard",
    "safety",
    "topology",
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DRIVE_LETTER_RE = re.compile(r"^[A-Za-z]:")
_SYNTHETIC_MARKERS: tuple[str, ...] = (
    "provenance_synthetic",
    "synthetic",
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _emit_rsi_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    surface: str,
    event: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed
        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.autopr"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"{surface}:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "action": action,
                "surface": surface,
                "event": event,
                **(detail or {}),
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _validate_safe_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value or ".." in value or not _SAFE_ID_RE.match(value):
        raise ValueError(
            f"Invalid {field_name!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$ without '..'"
        )
    return value


_IMMUTABLE_FRAGMENT_TOKENS: tuple[str, ...] = (
    "safety_rails",
    "banned_models",
    "forbidden_path_patterns",
    "enforce_topology_hook",
    "forbid_direct_code_edits_at",
    "immutable_rails",
    "secret",
    "token",
    "auth",
    "cred",
)


def _extract_fragment_violation(path: Path | str) -> tuple[str, ImmutableRailViolation | None]:
    """Split ``path#fragment`` and return ``(base_path, violation_or_none)``."""
    raw = str(path)
    if "#" not in raw:
        return (raw, None)
    base_path, fragment = raw.split("#", 1)
    frag_lower = fragment.strip().lower()
    for token in _IMMUTABLE_FRAGMENT_TOKENS:
        if token in frag_lower:
            return (
                base_path,
                ImmutableRailViolation(
                    "NC-RAIL-04",
                    raw,
                    f"Target fragment '#{fragment}' references immutable rail '{token}'",
                    details={
                        "base_path": base_path,
                        "fragment": fragment,
                        "matched_token": token,
                    },
                ),
            )
    return (base_path, None)


def _emit_immutable_rejection(
    ops_dir: Path | str | None,
    source: str,
    exc: ImmutableRailViolation,
) -> None:
    if ops_dir is None:
        return
    try:
        emit_event(
            ops_dir,
            "rsi.mutation_rejected_immutable",
            source=source,
            payload={
                "violation_code": exc.violation_code,
                "target": exc.target,
                "reason": exc.reason,
                "details": exc.details,
                "exit_code": IMMUTABLE_RAIL_EXIT_CODE,
            },
        )
    except Exception:
        pass


def _check_surface_immutable(surface: str, *, ops_dir: Path | str | None = None) -> None:
    lowered = surface.strip().lower()
    tokens = set(re.split(r"[^a-z0-9]+", lowered))
    for tok in sorted(IMMUTABLE_SURFACE_NAMES):
        matched = (
            lowered == tok
            or ("_" in tok and tok in lowered)
            or ("_" not in tok and (tok in tokens or (tok.endswith("s") and tok[:-1] in tokens)))
        )
        if matched:
            exc = ImmutableRailViolation(
                "NC-RAIL-04",
                surface,
                f"Tier-1 overlay surface '{surface}' references immutable rail '{tok}'",
                details={"matched_surface_token": tok},
            )
            _emit_immutable_rejection(ops_dir, "autopr.tier1", exc)
            raise exc


def _has_synthetic_marker(mapping: Mapping[str, Any]) -> bool:
    for key in ("provenance", "source", "origin", "mode"):
        if key not in mapping:
            continue
        val = mapping[key]
        if isinstance(val, str):
            low = val.strip().lower()
            if any(marker in low for marker in _SYNTHETIC_MARKERS):
                return True
        elif isinstance(val, (list, tuple, set, frozenset)):
            for item in val:
                if isinstance(item, str) and any(
                    marker in item.strip().lower() for marker in _SYNTHETIC_MARKERS
                ):
                    return True
    if mapping.get("synthetic") is True or mapping.get("is_synthetic") is True:
        return True
    return False


def _normalize_strict_relpath(path: str) -> str | None:
    """Normalize a relative POSIX path, returning ``None`` on absolute, drive, ``#``, or ``..`` paths."""
    if not isinstance(path, str):
        return None
    raw = path.strip()
    if not raw or "\x00" in raw or "#" in raw:
        return None
    if raw.startswith(("/", "\\")) or _DRIVE_LETTER_RE.match(raw):
        return None
    posix_raw = raw.replace("\\", "/")
    if any(segment == ".." for segment in posix_raw.split("/")):
        return None
    norm = normalize_repo_relpath(posix_raw)
    if not norm or norm.startswith("/") or _DRIVE_LETTER_RE.match(norm):
        return None
    if any(segment == ".." for segment in norm.split("/")):
        return None
    return norm


def is_tier2_allowlisted(path: str) -> bool:
    """Return ``True`` only if ``path`` is a valid relative path inside the Tier-2 allowlist."""
    norm = _normalize_strict_relpath(path)
    if norm is None:
        return False
    norm_lower = norm.lower()

    if norm_lower in _EXCLUDED_EXACT_PATHS:
        return False

    if norm_lower in TIER2_ALLOWLISTED_EXACT_PATHS:
        return True

    # Guard/safety/topology tests are excluded even under tests/regressions/**.
    if norm_lower.startswith("tests/") and any(token in norm_lower for token in _EXCLUDED_TEST_TOKENS):
        return False

    for prefix in TIER2_ALLOWLISTED_PREFIXES:
        if norm_lower.startswith(prefix):
            return True

    # Non-guard tests under tests/**
    if norm_lower.startswith("tests/") and norm_lower.endswith(".py"):
        base = posixpath.basename(norm_lower)
        if base.startswith("test_") or base.endswith("_test.py"):
            return True

    return False


def _overlays_dir(ops_dir: Path | str) -> Path:
    return Path(ops_dir) / "rsi" / "overlays"


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def activate_tier1_overlay(
    ops_dir: Path | str,
    mutation_id: str,
    surface: str,
    payload: Mapping[str, Any],
    *,
    repo_root: Path | str | None = None,
    target_paths: Sequence[str] = (),
    config_before: Mapping[str, Any] | None = None,
    config_after: Mapping[str, Any] | None = None,
    diff_text: str = "",
    parent_mutation_id: str | None = None,
    parent_git_sha: str | None = None,
) -> dict[str, Any]:
    """Atomically activate a Tier-1 local overlay under a per-surface file lock."""
    _validate_safe_identifier(mutation_id, "mutation_id")
    _validate_safe_identifier(surface, "surface")
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a mapping")

    # Immutable surface and rail checks run BEFORE any filesystem mutation.
    _check_surface_immutable(surface, ops_dir=ops_dir)
    expanded_paths: list[str] = []
    for raw_target in target_paths:
        base_path, frag_exc = _extract_fragment_violation(raw_target)
        if frag_exc is not None:
            _emit_immutable_rejection(ops_dir, "autopr.tier1", frag_exc)
            raise frag_exc
        expanded_paths.append(base_path if base_path else str(raw_target))
    assert_mutation_allowed(
        expanded_paths,
        diff_text=diff_text,
        config_before=config_before,
        config_after=config_after,
        repo_root=repo_root,
        ops_dir=ops_dir,
    )
    if not target_paths and diff_text:
        check_diff_immutable(
            f".ops/rsi/overlays/{surface}.json",
            diff_text,
            repo_root=repo_root,
            ops_dir=ops_dir,
        )

    overlays_dir = _overlays_dir(ops_dir)
    overlay_path = overlays_dir / f"{mutation_id}.json"
    active_pointer_path = overlays_dir / f"active_{surface}.json"
    lock_target = overlays_dir / f"active_{surface}.lock"

    payload_dict = dict(payload)
    payload_sha256 = sha256_canonical_json(payload_dict)
    activated_utc = utc_now_iso()

    with file_lock(lock_target):
        previous_pointer = _read_json_dict(active_pointer_path)
        rollback_handle: dict[str, Any] = {
            "overlay_path": overlay_path.as_posix(),
            "active_pointer_path": active_pointer_path.as_posix(),
            "previous_pointer": previous_pointer,
            "mutation_id": mutation_id,
            "surface": surface,
        }
        overlay_record: dict[str, Any] = {
            "mutation_id": mutation_id,
            "surface": surface,
            "payload": payload_dict,
            "payload_sha256": payload_sha256,
            "previous_pointer": previous_pointer,
            "rollback_handle": rollback_handle,
            "activated_utc": activated_utc,
            "status": "active",
        }
        atomic_write_json(overlay_path, overlay_record)

        active_pointer: dict[str, Any] = {
            "mutation_id": mutation_id,
            "surface": surface,
            "overlay_path": overlay_path.as_posix(),
            "payload_sha256": payload_sha256,
            "rollback_handle": rollback_handle,
            "activated_utc": activated_utc,
        }
        atomic_write_json(active_pointer_path, active_pointer)

    record_lineage_entry(
        ops_dir,
        {
            "mutation_id": mutation_id,
            "tier": 1,
            "surface": surface,
            "status": "active",
            "payload_sha256": payload_sha256,
            "overlay_path": overlay_path.as_posix(),
            "active_pointer_path": active_pointer_path.as_posix(),
            "parent_mutation_id": parent_mutation_id,
            "parent_git_sha": parent_git_sha,
            "activated_utc": activated_utc,
        },
    )
    emit_event(
        ops_dir,
        "rsi.mutation_promoted",
        source="autopr.tier1",
        payload={
            "mutation_id": mutation_id,
            "tier": 1,
            "surface": surface,
            "payload_sha256": payload_sha256,
            "overlay_path": overlay_path.as_posix(),
            "active_pointer_path": active_pointer_path.as_posix(),
            "status": "active",
        },
    )

    _emit_rsi_decision_effect(
        action="activate_tier1_overlay",
        consumer_id="fractalpus.evolution.gepa_dgm_daemon_consumer",
        activation_mechanism="fractalpus/rsi/autopr.py:activate_tier1_overlay",
        surface="pre_tool_use",
        event="rsi.autopr.tier1_overlay_activated",
        before=f"overlay:{surface}:previous",
        after=f"overlay:{surface}:active:{mutation_id}",
        receipt_id=f"tier1:{mutation_id}:{payload_sha256[:12]}",
        effective=True,
        ops_dir=ops_dir,
    )

    return {
        "mutation_id": mutation_id,
        "surface": surface,
        "overlay_path": overlay_path.as_posix(),
        "active_pointer_path": active_pointer_path.as_posix(),
        "payload_sha256": payload_sha256,
        "previous_pointer": previous_pointer,
        "rollback_handle": rollback_handle,
        "activated_utc": activated_utc,
        "status": "active",
        "exit_code": 0,
    }


def rollback_tier1_overlay(ops_dir: Path | str, mutation_id: str) -> dict[str, Any]:
    """Roll back a previously activated Tier-1 overlay to its exact ``previous_pointer``."""
    _validate_safe_identifier(mutation_id, "mutation_id")
    overlays_dir = _overlays_dir(ops_dir)
    overlay_path = overlays_dir / f"{mutation_id}.json"
    if not overlay_path.is_file():
        raise FileNotFoundError(f"Tier-1 overlay not found: {overlay_path}")

    overlay_data = _read_json_dict(overlay_path)
    if overlay_data is None:
        raise ValueError(f"Tier-1 overlay is corrupted or not a JSON object: {overlay_path}")

    surface = overlay_data.get("surface")
    if not isinstance(surface, str):
        raise ValueError(f"Tier-1 overlay missing valid 'surface': {overlay_path}")
    _validate_safe_identifier(surface, "surface")

    active_pointer_path = overlays_dir / f"active_{surface}.json"
    lock_target = overlays_dir / f"active_{surface}.lock"
    previous_pointer = overlay_data.get("previous_pointer")
    rolled_back_utc = utc_now_iso()

    with file_lock(lock_target):
        if previous_pointer is None:
            restored_previous = False
            if active_pointer_path.exists():
                active_pointer_path.unlink()
                active_pointer_removed = True
            else:
                active_pointer_removed = False
        else:
            atomic_write_json(active_pointer_path, previous_pointer)
            restored_previous = True
            active_pointer_removed = False

        updated_overlay = dict(overlay_data)
        updated_overlay["status"] = "rolled_back"
        updated_overlay["rolled_back_utc"] = rolled_back_utc
        atomic_write_json(overlay_path, updated_overlay)

    record_lineage_entry(
        ops_dir,
        {
            "mutation_id": f"{mutation_id}.rollback",
            "parent_mutation_id": mutation_id,
            "tier": 1,
            "surface": surface,
            "status": "rolled_back",
            "restored_previous": restored_previous,
            "active_pointer_removed": active_pointer_removed,
            "rolled_back_utc": rolled_back_utc,
        },
    )
    emit_event(
        ops_dir,
        "rsi.mutation_rolled_back",
        source="autopr.tier1",
        payload={
            "mutation_id": mutation_id,
            "tier": 1,
            "surface": surface,
            "restored_previous": restored_previous,
            "active_pointer_removed": active_pointer_removed,
            "status": "rolled_back",
        },
    )

    return {
        "mutation_id": mutation_id,
        "surface": surface,
        "restored_previous": restored_previous,
        "active_pointer_removed": active_pointer_removed,
        "rolled_back_utc": rolled_back_utc,
        "status": "rolled_back",
        "exit_code": 0,
    }


def _collect_immutable_violations(
    target_paths: Sequence[str],
    *,
    diff_text: str,
    config_before: Mapping[str, Any] | None,
    config_after: Mapping[str, Any] | None,
    repo_root: Path | str | None,
) -> list[ImmutableRailViolation]:
    """Run all immutable rail checks without emitting events so the caller emits once."""
    violations: list[ImmutableRailViolation] = []
    seen_keys: set[tuple[str, str, str]] = set()

    def _record(exc: ImmutableRailViolation) -> None:
        key = (exc.violation_code, exc.target, exc.reason)
        if key not in seen_keys:
            seen_keys.add(key)
            violations.append(exc)

    expanded_paths: list[str] = []
    for target in target_paths:
        base_path, frag_exc = _extract_fragment_violation(target)
        if frag_exc is not None:
            _record(frag_exc)
        if base_path:
            expanded_paths.append(base_path)
            if base_path != str(target):
                try:
                    check_path_immutable(base_path, repo_root=repo_root, ops_dir=None)
                except ImmutableRailViolation as exc:
                    _record(exc)
        else:
            expanded_paths.append(str(target))

    try:
        assert_mutation_allowed(
            expanded_paths,
            diff_text=diff_text,
            config_before=config_before,
            config_after=config_after,
            repo_root=repo_root,
            ops_dir=None,
        )
    except ImmutableRailViolation as exc:
        _record(exc)

    for target in expanded_paths:
        try:
            check_path_immutable(target, repo_root=repo_root, ops_dir=None)
        except ImmutableRailViolation as exc:
            _record(exc)

    if config_before is not None or config_after is not None:
        config_target = ".ops/fractalpus.json"
        for candidate in target_paths:
            norm = normalize_repo_relpath(candidate, repo_root=repo_root)
            if norm in {"fractalpus.config.json", ".ops/fractalpus.json"}:
                config_target = norm
                break
        try:
            check_config_mutation(config_target, config_before, config_after, ops_dir=None)
        except ImmutableRailViolation as exc:
            _record(exc)

    if diff_text:
        diff_targets = list(target_paths) if target_paths else ["fractalpus/rsi/autopr_diff.py"]
        for target in diff_targets:
            try:
                check_diff_immutable(target, diff_text, repo_root=repo_root, ops_dir=None)
            except ImmutableRailViolation as exc:
                _record(exc)

    return violations


def evaluate_tier2_autopr_gate(
    target_paths: Sequence[str],
    *,
    diff_text: str = "",
    ci_passed: bool = False,
    holdout_receipt: HoldoutGateReceipt | Mapping[str, Any] | None = None,
    eval_firewall_passed: bool = False,
    colmad_receipt: Mapping[str, Any] | None = None,
    rollback_diff: str = "",
    mutation_id: str = "",
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    config_before: Mapping[str, Any] | None = None,
    config_after: Mapping[str, Any] | None = None,
    author_id: str | None = None,
    require_holdout_binding: bool = False,
    holdout_pack_path: Path | str | None = None,
) -> dict[str, Any]:
    """Fail-closed Tier-2 Autonomous PR + Auto-Merge Gate."""
    paths_list = list(target_paths)

    # 1. Immutable rails FIRST (exit code 3 on any violation).
    violations = _collect_immutable_violations(
        paths_list,
        diff_text=diff_text,
        config_before=config_before,
        config_after=config_after,
        repo_root=repo_root,
    )
    if violations:
        touched: list[str] = []
        v_reasons: list[str] = []
        for exc in violations:
            if exc.target not in touched:
                touched.append(exc.target)
            v_reasons.append(str(exc))
        if ops_dir is not None:
            try:
                emit_event(
                    ops_dir,
                    "rsi.mutation_rejected_immutable",
                    source="autopr.tier2",
                    payload={
                        "mutation_id": mutation_id,
                        "immutable_rails_touched": touched,
                        "reasons": v_reasons,
                        "exit_code": IMMUTABLE_RAIL_EXIT_CODE,
                    },
                )
            except Exception:
                pass
        result = {
            "allowed": False,
            "auto_merge_eligible": False,
            "exit_code": IMMUTABLE_RAIL_EXIT_CODE,
            "immutable_rails_touched": touched,
            "reasons": v_reasons,
            "gate_results": {
                "ci": False,
                "holdout_and_firewall": False,
                "colmad": False,
                "rollback_and_id": False,
                "allowlist": False,
            },
            "receipt_sha256s": {},
        }
        _emit_rsi_decision_effect(
            action="evaluate_tier2_autopr_gate",
            consumer_id="fractalpus.evolution.gepa_dgm_daemon_consumer",
            activation_mechanism="fractalpus/rsi/autopr.py:evaluate_tier2_autopr_gate",
            surface="pre_tool_use",
            event="rsi.autopr.tier2_gate_evaluated",
            before="tier2_gate_unevaluated",
            after=f"tier2_gate:{'allowed' if result['allowed'] else 'blocked'}:rc={result['exit_code']}",
            receipt_id=f"autopr-gate:{mutation_id or 'anon'}:{len(paths_list)}",
            effective=True,
            ops_dir=ops_dir,
            detail={
                "allowed": result["allowed"],
                "auto_merge_eligible": result["auto_merge_eligible"],
                "gate_exit_code": result["exit_code"],
                "target_count": len(paths_list),
            },
        )
        return result

    reasons: list[str] = []
    receipt_sha256s: dict[str, str] = {}

    # 2. Tier-2 allowlist check.
    if not paths_list:
        allowlist_ok = False
        reasons.append("empty_target_paths")
    else:
        disallowed = [p for p in paths_list if not is_tier2_allowlisted(p)]
        allowlist_ok = len(disallowed) == 0
        for bad_path in disallowed:
            reasons.append(f"path_not_in_tier2_allowlist:{bad_path}")

    # Gate 1: Deterministic CI (strict bool check).
    ci_ok = ci_passed is True
    if not ci_ok:
        reasons.append("ci_not_passed")

    # Gate 2: Holdout + Eval Firewall.
    holdout_ok = True
    if eval_firewall_passed is not True:
        holdout_ok = False
        reasons.append("eval_firewall_not_passed")
    if isinstance(holdout_receipt, Mapping) and _has_synthetic_marker(holdout_receipt):
        holdout_ok = False
        reasons.append("holdout_receipt_synthetic_provenance")
    else:
        try:
            verified_holdout = verify_holdout_receipt(
                holdout_receipt,
                proposal_id=(mutation_id if (require_holdout_binding and mutation_id) else None),
                holdout_pack_path=holdout_pack_path,
                require_binding=require_holdout_binding,
            )
            receipt_sha256s["holdout"] = verified_holdout.receipt_sha256
        except Exception as exc:
            holdout_ok = False
            reasons.append(f"holdout_receipt_invalid:{exc}")

    # Gate 3: Independent ColMAD Verifier.
    colmad_ok = True
    if not isinstance(colmad_receipt, Mapping):
        colmad_ok = False
        reasons.append("missing_colmad_receipt")
    else:
        if _has_synthetic_marker(colmad_receipt):
            colmad_ok = False
            reasons.append("colmad_receipt_synthetic_provenance")
        verdict = str(colmad_receipt.get("verdict", "")).strip().upper()
        if verdict != "PASS":
            colmad_ok = False
            reasons.append(f"colmad_verdict_not_pass:{verdict or 'MISSING'}")
        colmad_sha = colmad_receipt.get("receipt_sha256")
        if not isinstance(colmad_sha, str) or not colmad_sha.strip():
            colmad_ok = False
            reasons.append("colmad_receipt_missing_sha256")
        else:
            receipt_sha256s["colmad"] = colmad_sha.strip()

        verifier_id_raw = colmad_receipt.get("verifier_id")
        verifier_id = verifier_id_raw.strip() if isinstance(verifier_id_raw, str) else ""
        receipt_author_raw = colmad_receipt.get("author_id")
        receipt_author = receipt_author_raw.strip() if isinstance(receipt_author_raw, str) else ""
        effective_author = (
            author_id.strip() if isinstance(author_id, str) and author_id.strip() else receipt_author
        )
        if isinstance(author_id, str) and author_id.strip() and not verifier_id:
            colmad_ok = False
            reasons.append("colmad_receipt_missing_verifier_id")
        elif verifier_id and effective_author and verifier_id.strip().lower() == effective_author.strip().lower():
            colmad_ok = False
            reasons.append("colmad_verifier_matches_author")

    # Gate 4: Reversible Rollback + Mutation ID.
    has_rollback = isinstance(rollback_diff, str) and bool(rollback_diff.strip())
    has_mutation_id = isinstance(mutation_id, str) and bool(mutation_id.strip())
    valid_mutation_id = (
        has_mutation_id and ".." not in mutation_id and bool(_SAFE_ID_RE.match(mutation_id))
    )
    rollback_ok = has_rollback and valid_mutation_id
    if not has_rollback:
        reasons.append("missing_rollback_diff")
    if not has_mutation_id:
        reasons.append("missing_mutation_id")
    elif not valid_mutation_id:
        reasons.append("invalid_mutation_id")

    all_ok = allowlist_ok and ci_ok and holdout_ok and colmad_ok and rollback_ok
    result = {
        "allowed": all_ok,
        "auto_merge_eligible": all_ok,
        "exit_code": 0 if all_ok else 1,
        "immutable_rails_touched": [],
        "reasons": reasons,
        "gate_results": {
            "ci": ci_ok,
            "holdout_and_firewall": holdout_ok,
            "colmad": colmad_ok,
            "rollback_and_id": rollback_ok,
            "allowlist": allowlist_ok,
        },
        "receipt_sha256s": receipt_sha256s,
    }
    _emit_rsi_decision_effect(
        action="evaluate_tier2_autopr_gate",
        consumer_id="fractalpus.evolution.gepa_dgm_daemon_consumer",
        activation_mechanism="fractalpus/rsi/autopr.py:evaluate_tier2_autopr_gate",
        surface="pre_tool_use",
        event="rsi.autopr.tier2_gate_evaluated",
        before="tier2_gate_unevaluated",
        after=f"tier2_gate:{'allowed' if result['allowed'] else 'blocked'}:rc={result['exit_code']}",
        receipt_id=f"autopr-gate:{mutation_id or 'anon'}:{len(paths_list)}",
        effective=True,
        ops_dir=ops_dir,
        detail={
            "allowed": result["allowed"],
            "auto_merge_eligible": result["auto_merge_eligible"],
            "gate_exit_code": result["exit_code"],
            "target_count": len(paths_list),
        },
    )
    return result


def _extract_receipt_sha(receipt: HoldoutGateReceipt | Mapping[str, Any] | None) -> str:
    if isinstance(receipt, HoldoutGateReceipt):
        return receipt.receipt_sha256
    if isinstance(receipt, Mapping):
        val = receipt.get("receipt_sha256")
        if isinstance(val, str):
            return val.strip()
    return ""


def prepare_tier2_autopr_packet(
    mutation_id: str,
    target_paths: Sequence[str],
    *,
    diff_text: str = "",
    rollback_diff: str = "",
    gate_result: Mapping[str, Any],
    holdout_receipt: HoldoutGateReceipt | Mapping[str, Any] | None = None,
    colmad_receipt: Mapping[str, Any] | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Pure function: assemble a Tier-2 PR packet without touching git."""
    _validate_safe_identifier(mutation_id, "mutation_id")
    norm_paths = [str(p) for p in target_paths]
    diff_sha256 = _sha256_text(diff_text)
    rollback_diff_sha256 = _sha256_text(rollback_diff)

    gate_shas = gate_result.get("receipt_sha256s")
    receipt_sha256s: dict[str, str] = (
        {str(k): str(v) for k, v in gate_shas.items()} if isinstance(gate_shas, Mapping) else {}
    )
    holdout_sha = _extract_receipt_sha(holdout_receipt)
    if holdout_sha and "holdout" not in receipt_sha256s:
        receipt_sha256s["holdout"] = holdout_sha
    colmad_sha = _extract_receipt_sha(colmad_receipt)
    if colmad_sha and "colmad" not in receipt_sha256s:
        receipt_sha256s["colmad"] = colmad_sha

    gate_verdict = "PASS" if gate_result.get("allowed") is True else "BLOCKED"
    pr_title = title if (isinstance(title, str) and title.strip()) else f"rsi({mutation_id}): autonomous tier-2 mutation"
    branch = f"rsi/{mutation_id}"

    lines = [
        f"## Tier-2 Autonomous RSI PR — `{mutation_id}`",
        "",
        f"- **Gate Verdict:** `{gate_verdict}`",
        f"- **Branch:** `{branch}`",
        f"- **Diff SHA-256:** `{diff_sha256}`",
        f"- **Rollback Diff SHA-256:** `{rollback_diff_sha256}`",
        f"- **Holdout Receipt SHA-256:** `{receipt_sha256s.get('holdout', 'missing')}`",
        f"- **ColMAD Receipt SHA-256:** `{receipt_sha256s.get('colmad', 'missing')}`",
        "",
        "### Target Paths",
        *[f"- `{p}`" for p in norm_paths],
        "",
        "### Reversible Rollback Handle",
        "```diff",
        rollback_diff.rstrip() if rollback_diff else "(missing)",
        "```",
    ]
    body = "\n".join(lines) + "\n"

    _emit_rsi_decision_effect(
        action="prepare_tier2_autopr_packet",
        consumer_id="fractalpus.evolution.gepa_dgm_daemon_consumer",
        activation_mechanism="fractalpus/rsi/autopr.py:prepare_tier2_autopr_packet",
        surface="pre_tool_use",
        event="rsi.autopr.tier2_packet_prepared",
        before=f"packet:{mutation_id}:unprepared",
        after=f"packet:{mutation_id}:{gate_verdict}",
        receipt_id=f"packet:{mutation_id}:{diff_sha256[:12]}",
        effective=True,
    )

    return {
        "mutation_id": mutation_id,
        "branch": branch,
        "title": pr_title,
        "target_paths": norm_paths,
        "body": body,
        "diff_sha256": diff_sha256,
        "rollback_diff_sha256": rollback_diff_sha256,
        "receipt_sha256s": receipt_sha256s,
        "gate_verdict": gate_verdict,
    }


def execute_tier2_autopr(
    target_paths: Sequence[str],
    *,
    mutation_id: str,
    diff_text: str = "",
    rollback_diff: str = "",
    ci_passed: bool = False,
    holdout_receipt: HoldoutGateReceipt | Mapping[str, Any] | None = None,
    eval_firewall_passed: bool = False,
    colmad_receipt: Mapping[str, Any] | None = None,
    ops_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    config_before: Mapping[str, Any] | None = None,
    config_after: Mapping[str, Any] | None = None,
    author_id: str | None = None,
    require_holdout_binding: bool = False,
    holdout_pack_path: Path | str | None = None,
    create_branch_pr_fn: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    merge_pr_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    verify_live_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Gate and execute a Tier-2 autonomous PR workflow via injectable callbacks."""
    gate_result = evaluate_tier2_autopr_gate(
        target_paths,
        diff_text=diff_text,
        ci_passed=ci_passed,
        holdout_receipt=holdout_receipt,
        eval_firewall_passed=eval_firewall_passed,
        colmad_receipt=colmad_receipt,
        rollback_diff=rollback_diff,
        mutation_id=mutation_id,
        repo_root=repo_root,
        ops_dir=ops_dir,
        config_before=config_before,
        config_after=config_after,
        author_id=author_id,
        require_holdout_binding=require_holdout_binding,
        holdout_pack_path=holdout_pack_path,
    )
    if not gate_result["allowed"]:
        _emit_rsi_decision_effect(
            action="execute_tier2_autopr",
            consumer_id="fractalpus.evolution.gepa_dgm_daemon_consumer",
            activation_mechanism="fractalpus/rsi/autopr.py:execute_tier2_autopr",
            surface="pre_tool_use",
            event="rsi.autopr.tier2_executed",
            before=f"tier2_exec:{mutation_id}:pending",
            after=f"tier2_exec:{mutation_id}:blocked",
            receipt_id=f"exec-blocked:{mutation_id}",
            effective=True,
            ops_dir=ops_dir,
        )
        return gate_result

    packet = prepare_tier2_autopr_packet(
        mutation_id,
        target_paths,
        diff_text=diff_text,
        rollback_diff=rollback_diff,
        gate_result=gate_result,
        holdout_receipt=holdout_receipt,
        colmad_receipt=colmad_receipt,
    )

    pr_result: dict[str, Any] | None = None
    merge_result: dict[str, Any] | None = None
    live_verify_result: dict[str, Any] | None = None
    status = "packet_prepared"

    if create_branch_pr_fn is not None:
        raw_pr = create_branch_pr_fn(packet)
        pr_result = dict(raw_pr) if isinstance(raw_pr, Mapping) else {"result": raw_pr}
        status = "pr_created"

    if merge_pr_fn is not None:
        merge_input: Mapping[str, Any] = pr_result if pr_result is not None else packet
        raw_merge = merge_pr_fn(merge_input)
        merge_result = dict(raw_merge) if isinstance(raw_merge, Mapping) else {"result": raw_merge}
        status = "merged"

    if verify_live_fn is not None:
        verify_input: Mapping[str, Any] = (
            merge_result
            if merge_result is not None
            else (pr_result if pr_result is not None else packet)
        )
        raw_verify = verify_live_fn(verify_input)
        live_verify_result = (
            dict(raw_verify) if isinstance(raw_verify, Mapping) else {"result": raw_verify}
        )
        status = "verified_live"

    if ops_dir is not None:
        record_lineage_entry(
            ops_dir,
            {
                "mutation_id": mutation_id,
                "tier": 2,
                "status": status,
                "branch": packet["branch"],
                "target_paths": packet["target_paths"],
                "diff_sha256": packet["diff_sha256"],
                "rollback_diff_sha256": packet["rollback_diff_sha256"],
                "receipt_sha256s": packet["receipt_sha256s"],
                "promoted_utc": utc_now_iso(),
            },
        )
        emit_event(
            ops_dir,
            "rsi.mutation_promoted",
            source="autopr.tier2",
            payload={
                "mutation_id": mutation_id,
                "tier": 2,
                "status": status,
                "branch": packet["branch"],
                "target_paths": packet["target_paths"],
                "receipt_sha256s": packet["receipt_sha256s"],
            },
        )

    _emit_rsi_decision_effect(
        action="execute_tier2_autopr",
        consumer_id="fractalpus.evolution.gepa_dgm_daemon_consumer",
        activation_mechanism="fractalpus/rsi/autopr.py:execute_tier2_autopr",
        surface="pre_tool_use",
        event="rsi.autopr.tier2_executed",
        before=f"tier2_exec:{mutation_id}:pending",
        after=f"tier2_exec:{mutation_id}:{status}",
        receipt_id=f"exec:{mutation_id}:{packet['diff_sha256'][:12]}",
        effective=True,
        ops_dir=ops_dir,
    )

    return {
        "allowed": True,
        "auto_merge_eligible": True,
        "status": status,
        "exit_code": 0,
        "mutation_id": mutation_id,
        "packet": packet,
        "gate_result": gate_result,
        "pr_result": pr_result,
        "merge_result": merge_result,
        "live_verify_result": live_verify_result,
    }
