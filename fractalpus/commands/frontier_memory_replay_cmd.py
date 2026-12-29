"""Cellular CLI command: ``fractalpus frontier-replay``.

Provides lazy-loaded CLI access to the Frontier F11 organs:
- ``fractalpus.stigmergic_board.hippocampal_replay_index``
- ``fractalpus.consolidation.auto_retraction_engine``

CRITICAL: Both F11 organ modules are imported lazily inside handlers and
helpers via ``importlib.import_module`` so CLI startup stays fast and
unaffected when optional sibling modules are absent.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_memory_replay_cmd"
CONSUMER_ID = "fractalpus.cli"

_MOD_REPLAY_INDEX = "fractalpus.stigmergic_board.hippocampal_replay_index"
_MOD_AUTO_RETRACTION = "fractalpus.consolidation.auto_retraction_engine"

_ORGAN_MODULES: dict[str, str] = {
    "hippocampal_replay_index": _MOD_REPLAY_INDEX,
    "auto_retraction_engine": _MOD_AUTO_RETRACTION,
}


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = False,
    detail: dict[str, Any] | None = None,
) -> None:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus frontier-replay {phase}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=changed,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        pass


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _emit_error(
    payload: dict[str, Any],
    *,
    as_json: bool,
    prefix: str = "frontier-replay",
) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        err_type = payload.get("error_type", "Error")
        err_msg = payload.get("error", str(payload))
        print(f"{prefix} error ({err_type}): {err_msg}", file=sys.stderr)


def _sha256_hex(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _check_organ_spec(module_path: str) -> dict[str, Any]:
    try:
        spec = importlib.util.find_spec(module_path)
    except (ModuleNotFoundError, ValueError):
        spec = None
    return {
        "module": module_path,
        "available": spec is not None,
        "origin": getattr(spec, "origin", None) if spec is not None else None,
    }


def _lazy_import_module(module_path: str) -> Any | None:
    try:
        return importlib.import_module(module_path)
    except (ModuleNotFoundError, ImportError):
        return None


def _unavailable_response(
    *,
    command: str,
    module_path: str,
    as_json: bool,
) -> int:
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "available": False,
        "module": module_path,
        "error_type": "ModuleUnavailable",
        "error": f"Optional F11 organ module not installed: {module_path}",
    }
    _emit_cli_activation(
        phase=command,
        before=f"module={module_path}",
        after="available=false",
        receipt_id=f"fmr-{command}-unavailable",
        changed=False,
        detail={"module": module_path, "available": False},
    )
    _emit_error(payload, as_json=as_json)
    return 1


def _resolve_state_file(state_path: str | None, default_filename: str) -> Path | None:
    if not state_path:
        return None
    path = Path(state_path)
    if path.is_dir():
        return path / default_filename
    return path


def _seed_demo_episodes(mod: Any, index: Any) -> None:
    base_ts = 1_700_000_000.0
    demo_episodes = [
        mod.ReplayEpisode(
            episode_id="demo-routine-1",
            motif_key="cache_hit_routine",
            summary="Routine cache lookup succeeded as expected",
            outcome="routine",
            expected_prob=0.5,
            observed_outcome=0.5,
            timestamp_epoch=base_ts - 60.0,
            wave_id="wave-demo",
            source="stigmergic_board",
            tags=("demo", "routine"),
        ),
        mod.ReplayEpisode(
            episode_id="demo-routine-2",
            motif_key="lint_check_pass",
            summary="Routine lint check completed without warnings",
            outcome="routine",
            expected_prob=0.6,
            observed_outcome=0.6,
            timestamp_epoch=base_ts - 30.0,
            wave_id="wave-demo",
            source="stigmergic_board",
            tags=("demo", "routine"),
        ),
        mod.ReplayEpisode(
            episode_id="demo-high-surprise-failure",
            motif_key="unexpected_migration_rollback",
            summary="High-surprise migration rollback after passing preflight",
            outcome="failure",
            expected_prob=0.95,
            observed_outcome=0.0,
            timestamp_epoch=base_ts,
            wave_id="wave-demo",
            source="stigmergic_board",
            tags=("demo", "failure", "high-surprise"),
        ),
    ]
    for episode in demo_episodes:
        index.ingest_episode(episode)


def _handle_replay(args: argparse.Namespace, *, as_json: bool) -> int:
    top_k = int(getattr(args, "top_k", 20))
    min_support = int(getattr(args, "min_support", 1))
    half_life_hours = float(getattr(args, "half_life_hours", 24.0))
    demo = bool(getattr(args, "demo", False))
    state_path = getattr(args, "state_path", None)

    if top_k < 1:
        _emit_error(
            {
                "ok": False,
                "command": "replay",
                "error_type": "ValueError",
                "error": "top_k must be >= 1",
            },
            as_json=as_json,
        )
        return 2
    if min_support < 1:
        _emit_error(
            {
                "ok": False,
                "command": "replay",
                "error_type": "ValueError",
                "error": "min_support must be >= 1",
            },
            as_json=as_json,
        )
        return 2
    if half_life_hours <= 0.0:
        _emit_error(
            {
                "ok": False,
                "command": "replay",
                "error_type": "ValueError",
                "error": "half_life_hours must be > 0",
            },
            as_json=as_json,
        )
        return 2

    mod = _lazy_import_module(_MOD_REPLAY_INDEX)
    if mod is None:
        return _unavailable_response(
            command="replay",
            module_path=_MOD_REPLAY_INDEX,
            as_json=as_json,
        )

    resolved_path = _resolve_state_file(state_path, "replay_index.json")
    try:
        if resolved_path is not None and resolved_path.is_file():
            index = mod.HippocampalReplayIndex.load(resolved_path)
            source_mode = "state_file"
        elif resolved_path is not None and not demo:
            _emit_error(
                {
                    "ok": False,
                    "command": "replay",
                    "available": True,
                    "error_type": "FileNotFoundError",
                    "error": f"Replay index state file not found: {resolved_path}",
                },
                as_json=as_json,
            )
            return 1
        else:
            index = mod.HippocampalReplayIndex(half_life_hours=half_life_hours)
            _seed_demo_episodes(mod, index)
            source_mode = "demo"

        replay_result = index.run_sleep_replay(top_k=top_k, min_support=min_support)
        result_dict = replay_result.to_dict() if hasattr(replay_result, "to_dict") else replay_result
        payload: dict[str, Any] = {
            "ok": True,
            "command": "replay",
            "available": True,
            "source_mode": source_mode,
            "state_path": str(resolved_path) if resolved_path is not None else None,
            "top_k": top_k,
            "min_support": min_support,
            "half_life_hours": half_life_hours,
            "result": result_dict,
        }
        _emit_cli_activation(
            phase="replay",
            before=f"source={source_mode},top_k={top_k},min_support={min_support}",
            after="completed",
            receipt_id=f"fmr-replay:{_sha256_hex(payload)[:16]}",
            changed=False,
            detail={
                "source_mode": source_mode,
                "top_k": top_k,
                "min_support": min_support,
                "half_life_hours": half_life_hours,
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except Exception as exc:
        _emit_error(
            {
                "ok": False,
                "command": "replay",
                "available": True,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            as_json=as_json,
        )
        return 1


def _handle_retract(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_AUTO_RETRACTION)
    if mod is None:
        return _unavailable_response(
            command="retract",
            module_path=_MOD_AUTO_RETRACTION,
            as_json=as_json,
        )

    state_path = getattr(args, "state_path", None)
    resolved_path = _resolve_state_file(state_path, "retraction_graph.json")
    if resolved_path is None or not resolved_path.is_file():
        _emit_error(
            {
                "ok": False,
                "command": "retract",
                "available": True,
                "error_type": "FileNotFoundError",
                "error": (
                    "Retraction graph state file missing or not found: "
                    f"{resolved_path if resolved_path is not None else state_path!r}"
                ),
            },
            as_json=as_json,
        )
        return 1

    claim_id = str(getattr(args, "claim_id"))
    reason = str(getattr(args, "reason"))
    expiry_utc = str(getattr(args, "expiry_utc"))
    evidence_digest = str(getattr(args, "evidence_digest", "") or "")
    contradicted_by = getattr(args, "contradicted_by", None)

    err_types: tuple[type[BaseException], ...] = (KeyError, ValueError)
    poisoned_cls = getattr(mod, "PoisonedBeliefError", None)
    if isinstance(poisoned_cls, type) and issubclass(poisoned_cls, BaseException):
        err_types = err_types + (poisoned_cls,)

    try:
        engine = mod.TransitiveAutoRetractionEngine.load(resolved_path)
        receipt = engine.retract_claim(
            claim_id,
            reason=reason,
            expiry_utc=expiry_utc,
            refutation_evidence_digest=evidence_digest,
            contradicted_by_claim_id=contradicted_by,
        )
        engine.save(resolved_path)
        receipt_dict = receipt.to_dict() if hasattr(receipt, "to_dict") else receipt
        signature_valid = bool(receipt.verify_signature()) if hasattr(receipt, "verify_signature") else False
        payload: dict[str, Any] = {
            "ok": True,
            "command": "retract",
            "available": True,
            "state_path": str(resolved_path),
            "claim_id": claim_id,
            "receipt": receipt_dict,
            "signature_valid": signature_valid,
        }
        _emit_cli_activation(
            phase="retract",
            before=f"claim_id={claim_id},state={resolved_path.name}",
            after=f"retracted,signature_valid={signature_valid}",
            receipt_id=f"fmr-retract:{_sha256_hex(receipt_dict)[:16]}",
            changed=True,
            detail={"claim_id": claim_id, "signature_valid": signature_valid},
        )
        _emit(payload, as_json=as_json)
        return 0
    except err_types as exc:
        _emit_error(
            {
                "ok": False,
                "command": "retract",
                "available": True,
                "claim_id": claim_id,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            as_json=as_json,
        )
        return 1
    except Exception as exc:
        _emit_error(
            {
                "ok": False,
                "command": "retract",
                "available": True,
                "claim_id": claim_id,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            as_json=as_json,
        )
        return 1


def _handle_blast_radius(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_AUTO_RETRACTION)
    if mod is None:
        return _unavailable_response(
            command="blast-radius",
            module_path=_MOD_AUTO_RETRACTION,
            as_json=as_json,
        )

    state_path = getattr(args, "state_path", None)
    resolved_path = _resolve_state_file(state_path, "retraction_graph.json")
    if resolved_path is None or not resolved_path.is_file():
        _emit_error(
            {
                "ok": False,
                "command": "blast-radius",
                "available": True,
                "error_type": "FileNotFoundError",
                "error": (
                    "Retraction graph state file missing or not found: "
                    f"{resolved_path if resolved_path is not None else state_path!r}"
                ),
            },
            as_json=as_json,
        )
        return 1

    claim_id = str(getattr(args, "claim_id"))
    try:
        engine = mod.TransitiveAutoRetractionEngine.load(resolved_path)
        preview = engine.preview_blast_radius(claim_id)
        preview_dict = preview.to_dict() if hasattr(preview, "to_dict") else preview
        payload: dict[str, Any] = {
            "ok": True,
            "command": "blast-radius",
            "available": True,
            "state_path": str(resolved_path),
            "claim_id": claim_id,
            "blast_radius": preview_dict,
        }
        _emit_cli_activation(
            phase="blast-radius",
            before=f"claim_id={claim_id},state={resolved_path.name}",
            after="previewed",
            receipt_id=f"fmr-blast-radius:{_sha256_hex(payload)[:16]}",
            changed=False,
            detail={"claim_id": claim_id},
        )
        _emit(payload, as_json=as_json)
        return 0
    except Exception as exc:
        _emit_error(
            {
                "ok": False,
                "command": "blast-radius",
                "available": True,
                "claim_id": claim_id,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            as_json=as_json,
        )
        return 1


def _build_retraction_verify_fixture(mod: Any) -> tuple[Any, Any]:
    engine = mod.TransitiveAutoRetractionEngine()
    engine.register_claim("A", "Root premise A")
    engine.register_claim("B", "Derived B", premise_ids=("A",))
    engine.register_claim("C", "Derived C", premise_ids=("B",))
    engine.register_claim("D", "Derived D", premise_ids=("A",))
    engine.register_claim("E", "Independent E")
    receipt = engine.retract_claim(
        "A",
        reason="synthetic verification refutation",
        expiry_utc="2099-01-01T00:00:00Z",
        refutation_evidence_digest="sha256:verify-f11",
    )
    return engine, receipt


def _verify_exact_transitive_blast_radius() -> dict[str, Any]:
    mod = _lazy_import_module(_MOD_AUTO_RETRACTION)
    if mod is None:
        return {
            "name": "exact_transitive_blast_radius",
            "available": False,
            "status": "module_not_installed",
            "passed": False,
            "observed": "module_not_installed",
        }

    try:
        engine, receipt = _build_retraction_verify_fixture(mod)
        retracted_set = set(receipt.retracted_claim_ids)
        expected_set = {"A", "B", "C", "D"}
        sig_valid = bool(receipt.verify_signature())
        e_status = engine.query_belief("E")
        e_active = e_status.get("status") == "active" and e_status.get("usable") is True
        passed = (
            retracted_set == expected_set
            and int(receipt.retracted_count) == 4
            and int(receipt.untouched_active_count) == 1
            and e_active
            and sig_valid
        )
        return {
            "name": "exact_transitive_blast_radius",
            "available": True,
            "status": "passed" if passed else "violated",
            "passed": passed,
            "observed": {
                "retracted_claim_ids": sorted(retracted_set),
                "retracted_count": int(receipt.retracted_count),
                "untouched_active_count": int(receipt.untouched_active_count),
                "e_status": e_status,
                "signature_valid": sig_valid,
            },
        }
    except Exception as exc:
        return {
            "name": "exact_transitive_blast_radius",
            "available": True,
            "status": "error",
            "passed": False,
            "observed": f"{type(exc).__name__}: {exc}",
        }


def _verify_poisoned_memory_reuse_fail_closed() -> dict[str, Any]:
    mod = _lazy_import_module(_MOD_AUTO_RETRACTION)
    if mod is None:
        return {
            "name": "poisoned_memory_reuse_fail_closed",
            "available": False,
            "status": "module_not_installed",
            "passed": False,
            "observed": "module_not_installed",
        }

    try:
        engine, _receipt = _build_retraction_verify_fixture(mod)
        c_status = engine.query_belief("C")
        raised_poisoned = False
        try:
            engine.assert_active("C")
        except mod.PoisonedBeliefError:
            raised_poisoned = True

        passed = (
            c_status.get("status") == "retracted"
            and c_status.get("usable") is False
            and raised_poisoned
        )
        return {
            "name": "poisoned_memory_reuse_fail_closed",
            "available": True,
            "status": "passed" if passed else "violated",
            "passed": passed,
            "observed": {
                "c_status": c_status,
                "assert_active_raised_poisoned_belief_error": raised_poisoned,
            },
        }
    except Exception as exc:
        return {
            "name": "poisoned_memory_reuse_fail_closed",
            "available": True,
            "status": "error",
            "passed": False,
            "observed": f"{type(exc).__name__}: {exc}",
        }


def _verify_surprise_replay_and_privacy_airlock() -> dict[str, Any]:
    mod = _lazy_import_module(_MOD_REPLAY_INDEX)
    if mod is None:
        return {
            "name": "surprise_replay_and_privacy_airlock",
            "available": False,
            "status": "module_not_installed",
            "passed": False,
            "observed": "module_not_installed",
        }

    try:
        fixed_now = 1_700_000_000.0
        index = mod.HippocampalReplayIndex(
            half_life_hours=24.0,
            now_fn=lambda: fixed_now,
        )
        routine_ep = mod.ReplayEpisode(
            episode_id="ep-routine",
            motif_key="routine_noise",
            summary="Routine low-surprise event",
            outcome="routine",
            expected_prob=0.5,
            observed_outcome=0.5,
            timestamp_epoch=fixed_now,
        )
        failure_ep = mod.ReplayEpisode(
            episode_id="ep-failure",
            motif_key="high_surprise_failure",
            summary="High-surprise failure event",
            outcome="failure",
            expected_prob=0.95,
            observed_outcome=0.0,
            timestamp_epoch=fixed_now,
        )
        index.ingest_episode(routine_ep)
        index.ingest_episode(failure_ep)

        ranked = index.ranked_episodes()
        first_ranked = ranked[0] if ranked else None
        ranked_top_id = (
            first_ranked.get("episode_id")
            if isinstance(first_ranked, dict)
            else getattr(first_ranked, "episode_id", None)
        )
        replay_result = index.run_sleep_replay(top_k=10, min_support=1)
        if isinstance(replay_result, dict):
            motifs = replay_result.get("motifs") or replay_result.get("consolidated_motifs") or []
        else:
            motifs = getattr(replay_result, "motifs", None) or getattr(
                replay_result, "consolidated_motifs", None
            ) or []
        first_motif = motifs[0] if motifs else None
        replay_top_motif = (
            first_motif.get("motif_key")
            if isinstance(first_motif, dict)
            else getattr(first_motif, "motif_key", None)
        )

        # Dynamically construct synthetic secret-like and local-path-like strings.
        synthetic_secret = "sk-" + "live-" + "a1b2c3d4e5f6g7h8i9j0k1l2"
        synthetic_posix_path = "/" + "home" + "/" + "alice" + "/.ssh/id_rsa"
        synthetic_win_path = "C:" + "\\Users\\" + "alice" + "\\private\\creds.json"

        status_before = index.status() if hasattr(index, "status") else {}
        count_before = int(
            status_before.get("episode_count", len(ranked))
            if isinstance(status_before, dict)
            else len(ranked)
        )
        blocked: dict[str, bool] = {}
        for label, bad_text in (
            ("secret", synthetic_secret),
            ("posix_path", synthetic_posix_path),
            ("win_path", synthetic_win_path),
        ):
            bad_ep = mod.ReplayEpisode(
                episode_id=f"ep-bad-{label}",
                motif_key=f"bad_{label}",
                summary=f"Contains prohibited value: {bad_text}",
                outcome="failure",
                expected_prob=0.9,
                observed_outcome=0.0,
                timestamp_epoch=fixed_now,
            )
            try:
                index.ingest_episode(bad_ep)
                blocked[label] = False
            except mod.PrivacyAirlockError:
                blocked[label] = True

        status_after = index.status() if hasattr(index, "status") else {}
        ranked_after = index.ranked_episodes()
        count_after = int(
            status_after.get("episode_count", len(ranked_after))
            if isinstance(status_after, dict)
            else len(ranked_after)
        )
        airlock_ok = all(blocked.values()) and count_after == count_before
        ranking_ok = (
            ranked_top_id == "ep-failure"
            and replay_top_motif == "high_surprise_failure"
        )
        passed = ranking_ok and airlock_ok
        return {
            "name": "surprise_replay_and_privacy_airlock",
            "available": True,
            "status": "passed" if passed else "violated",
            "passed": passed,
            "observed": {
                "ranked_top_episode_id": ranked_top_id,
                "replay_top_motif_key": replay_top_motif,
                "privacy_airlock_blocked": blocked,
                "episode_count_before_bad": count_before,
                "episode_count_after_bad": count_after,
            },
        }
    except Exception as exc:
        return {
            "name": "surprise_replay_and_privacy_airlock",
            "available": True,
            "status": "error",
            "passed": False,
            "observed": f"{type(exc).__name__}: {exc}",
        }


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    fail_on_violation = bool(getattr(args, "fail_on_violation", False))
    invariants = [
        _verify_exact_transitive_blast_radius(),
        _verify_poisoned_memory_reuse_fail_closed(),
        _verify_surprise_replay_and_privacy_airlock(),
    ]
    violated_count = sum(1 for inv in invariants if not inv["passed"])
    all_passed = violated_count == 0

    payload: dict[str, Any] = {
        "ok": all_passed,
        "command": "verify",
        "invariants": invariants,
        "all_passed": all_passed,
        "violated_count": violated_count,
    }
    _emit_cli_activation(
        phase="verify",
        before=f"checks={len(invariants)}",
        after=f"all_passed={all_passed},violated={violated_count}",
        receipt_id=f"fmr-verify:{_sha256_hex(payload)[:16]}",
        changed=False,
        detail={"all_passed": all_passed, "violated_count": violated_count},
    )
    _emit(payload, as_json=as_json)
    if not all_passed and fail_on_violation:
        return 1
    return 0


def _inspect_state_path(state_path: str | None) -> dict[str, Any] | None:
    if not state_path:
        return None
    path = Path(state_path)
    info: dict[str, Any] = {"path": str(path), "exists": path.exists()}
    if not path.exists():
        return info

    replay_file: Path | None = None
    retraction_file: Path | None = None
    if path.is_dir():
        cand_replay = path / "replay_index.json"
        cand_retract = path / "retraction_graph.json"
        if cand_replay.is_file():
            replay_file = cand_replay
        if cand_retract.is_file():
            retraction_file = cand_retract
    else:
        replay_file = path
        retraction_file = path

    if replay_file is not None:
        mod = _lazy_import_module(_MOD_REPLAY_INDEX)
        if mod is not None:
            try:
                idx = mod.HippocampalReplayIndex.load(replay_file)
                info["replay_index"] = idx.status()
            except Exception:
                pass

    if retraction_file is not None:
        mod = _lazy_import_module(_MOD_AUTO_RETRACTION)
        if mod is not None:
            try:
                eng = mod.TransitiveAutoRetractionEngine.load(retraction_file)
                info["retraction_graph"] = eng.status()
            except Exception:
                pass

    return info


def _handle_status(args: argparse.Namespace, *, as_json: bool) -> int:
    organs = {key: _check_organ_spec(mod_path) for key, mod_path in _ORGAN_MODULES.items()}
    available_count = sum(1 for info in organs.values() if info["available"])
    state_info = _inspect_state_path(getattr(args, "state_path", None))
    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "organs": organs,
        "available_count": available_count,
        "total_organs": len(organs),
    }
    if state_info is not None:
        payload["state"] = state_info

    _emit_cli_activation(
        phase="status",
        before=f"total={len(organs)}",
        after=f"available={available_count}",
        receipt_id=f"fmr-status:{available_count}/{len(organs)}",
        changed=False,
        detail={"available_count": available_count, "total_organs": len(organs)},
    )
    _emit(payload, as_json=as_json)
    return 0


def cmd_frontier_memory_replay(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fmr_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "replay":
        return _handle_replay(args, as_json=as_json)
    if subcmd == "retract":
        return _handle_retract(args, as_json=as_json)
    if subcmd == "blast-radius":
        return _handle_blast_radius(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(args, as_json=as_json)

    err = {
        "ok": False,
        "command": subcmd,
        "error_type": "ValueError",
        "error": f"Unknown frontier-replay subcommand: {subcmd!r}",
    }
    _emit_error(err, as_json=as_json)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-replay",
        help="Frontier F11 Hippocampal Replay Index & Transitive Auto-Retraction Engine",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_memory_replay, fmr_cmd="status")
    sub = p_root.add_subparsers(dest="fmr_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_replay = sub.add_parser(
        "replay",
        help="Run hippocampal sleep replay over recorded or demo episodes.",
    )
    p_replay.add_argument("--state-path", default=None, help="Path to replay index file or directory.")
    p_replay.add_argument("--top-k", type=int, default=20, help="Maximum motifs to return (default: 20).")
    p_replay.add_argument("--min-support", type=int, default=1, help="Minimum episode support count (default: 1).")
    p_replay.add_argument(
        "--half-life-hours",
        type=float,
        default=24.0,
        help="Recency decay half-life in hours (default: 24.0).",
    )
    p_replay.add_argument("--demo", action="store_true", help="Seed deterministic demo episodes in memory.")
    _add_json_flag(p_replay)
    p_replay.set_defaults(func=cmd_frontier_memory_replay, fmr_cmd="replay")

    p_retract = sub.add_parser(
        "retract",
        help="Retract a claim and transitively invalidate dependent beliefs.",
    )
    p_retract.add_argument("--claim-id", required=True, help="Claim identifier to retract.")
    p_retract.add_argument("--reason", required=True, help="Human-readable retraction reason.")
    p_retract.add_argument("--expiry-utc", required=True, help="Expiry timestamp in UTC ISO format.")
    p_retract.add_argument("--evidence-digest", default="", help="Optional refutation evidence digest.")
    p_retract.add_argument("--contradicted-by", default=None, help="Optional contradicting claim ID.")
    p_retract.add_argument("--state-path", default=None, help="Path to retraction graph file or directory.")
    _add_json_flag(p_retract)
    p_retract.set_defaults(func=cmd_frontier_memory_replay, fmr_cmd="retract")

    p_blast = sub.add_parser(
        "blast-radius",
        help="Preview transitive blast radius of retracting a claim without mutating state.",
    )
    p_blast.add_argument("--claim-id", required=True, help="Claim identifier to preview.")
    p_blast.add_argument("--state-path", default=None, help="Path to retraction graph file or directory.")
    _add_json_flag(p_blast)
    p_blast.set_defaults(func=cmd_frontier_memory_replay, fmr_cmd="blast-radius")

    p_verify = sub.add_parser(
        "verify",
        help="Run Frontier F11 end-to-end invariant verification checks.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any invariant check fails or is unavailable.",
    )
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_memory_replay, fmr_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report availability of all Frontier F11 organs and optional state counts.",
    )
    p_status.add_argument("--state-path", default=None, help="Optional state file or directory to inspect.")
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_memory_replay, fmr_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-replay",
    help="Frontier F11 Hippocampal Replay Index & Transitive Auto-Retraction Engine",
    register_parser=register_parser,
    handler=cmd_frontier_memory_replay,
    group="frontier",
)
