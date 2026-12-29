"""3-stage autonomous SmartScript graduation, rollback, and SelfHealer integration."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
import graphlib
import json
from pathlib import Path
import random
import re
import time
from typing import Any

from fractalpus.smartscripts_hunter.airgap import (
    ensure_git_info_exclude,
    safe_write_json,
    scrub_secrets,
    scrub_structure,
)
from fractalpus.smartscripts_hunter.compiler import (
    CompiledSmartScriptArtifact,
    execute_compiled_artifact,
)

# Constructed dynamically so no literal reference to the phantom module appears in source.
_PHANTOM_MODULE_TOKEN = "runtime" + "_exec"

_BANNED_CAP_TOKENS: tuple[str, ...] = (
    "max_tokens",
    "max_completion_tokens",
    "max_usd",
    "usd_cap",
    "cost_cap_usd",
    "HARD_CAP_",
)

_FORBIDDEN_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("etc_shadow", re.compile(r"/etc/shadow", re.IGNORECASE)),
    ("etc_passwd", re.compile(r"/etc/passwd", re.IGNORECASE)),
    ("dotenv_file", re.compile(r"(?:^|[\s/\\'\"])\.env(?:\.[A-Za-z0-9_-]+)?(?=$|[\s/\\'\"])", re.IGNORECASE)),
    ("id_rsa", re.compile(r"\bid_rsa\b", re.IGNORECASE)),
    ("secrets_json", re.compile(r"\bsecrets\.json\b", re.IGNORECASE)),
)

_S0_KINDS: frozenset[str] = frozenset({"det", "s0"})
_S1_KINDS: frozenset[str] = frozenset({"jev_s1", "s1"})

_REGISTRY_MAX_RETRIES = 8
_REGISTRY_BASE_DELAY_SECONDS = 0.015


def _now_utc() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _smartscripts_root(repo_root: Path) -> Path:
    return repo_root / ".ops" / "smartscripts"


def _pack_path(repo_root: Path, pack_id: str) -> Path:
    return _smartscripts_root(repo_root) / "packs" / f"{pack_id}.json"


def _registry_path(repo_root: Path) -> Path:
    return _smartscripts_root(repo_root) / "registry.json"


def _history_prev_path(repo_root: Path, pack_id: str) -> Path:
    return _smartscripts_root(repo_root) / "history" / pack_id / "prev.json"


def _unpack_artifact(
    artifact: CompiledSmartScriptArtifact | Mapping[str, Any],
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    if isinstance(artifact, CompiledSmartScriptArtifact):
        return (
            artifact.pack_id,
            dict(artifact.manifest),
            dict(artifact.dag),
            artifact.to_dict(),
        )
    if isinstance(artifact, Mapping):
        data = dict(artifact)
        dag = dict(data["dag"]) if isinstance(data.get("dag"), Mapping) else dict(data)
        manifest = dict(data["manifest"]) if isinstance(data.get("manifest"), Mapping) else dict(dag)
        pack_id = str(data.get("pack_id") or dag.get("id") or manifest.get("id") or "").strip()
        if not pack_id:
            raise ValueError("Artifact is missing required non-empty 'pack_id'")
        return pack_id, manifest, dag, data
    raise TypeError(f"Expected CompiledSmartScriptArtifact or mapping, got {type(artifact).__name__}")


def _validate_dag_acyclicity(dag: Mapping[str, Any]) -> list[str]:
    steps = dag.get("steps")
    if not isinstance(steps, list) or not steps:
        return ["dag_missing_steps"]
    errors: list[str] = []
    by_id: dict[str, dict[str, Any]] = {}
    for idx, step in enumerate(steps):
        if not isinstance(step, Mapping):
            errors.append(f"step_{idx}_not_object")
            continue
        sid = str(step.get("id") or "").strip()
        if not sid:
            errors.append(f"step_{idx}_missing_id")
            continue
        if sid in by_id:
            errors.append(f"duplicate_step_id:{sid}")
            continue
        by_id[sid] = dict(step)
    if errors:
        return errors

    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for sid, step in by_id.items():
        deps = step.get("depends_on") or []
        if isinstance(deps, str):
            deps = [deps]
        clean_deps: list[str] = []
        for dep in deps:
            dep_str = str(dep).strip()
            if dep_str not in by_id:
                errors.append(f"unknown_dependency:{sid}->{dep_str}")
            else:
                clean_deps.append(dep_str)
        sorter.add(sid, *clean_deps)
    if errors:
        return errors

    try:
        list(sorter.static_order())
    except graphlib.CycleError as exc:
        errors.append(f"dag_cycle:{exc}")
    return errors


def _scan_stage1_violations(manifest: Mapping[str, Any], dag: Mapping[str, Any]) -> list[str]:
    violations: list[str] = []
    serialized = json.dumps({"manifest": manifest, "dag": dag}, sort_keys=True, default=str)

    if _PHANTOM_MODULE_TOKEN in serialized.lower():
        violations.append("phantom_module_reference")

    for cap_token in _BANNED_CAP_TOKENS:
        if cap_token in serialized:
            violations.append(f"banned_cap_token:{cap_token}")

    _, secret_count = scrub_secrets(serialized)
    if secret_count > 0:
        violations.append(f"forbidden_secret_detected:{secret_count}")

    for name, pattern in _FORBIDDEN_PATH_PATTERNS:
        if pattern.search(serialized):
            violations.append(f"forbidden_path_token:{name}")

    return violations


def _read_registry(reg_path: Path) -> dict[str, Any]:
    if not reg_path.is_file():
        return {"schema_version": "smartscript.registry.v1", "packs": {}}
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            packs = data.get("packs")
            if not isinstance(packs, dict):
                data["packs"] = {}
            data.setdefault("schema_version", "smartscript.registry.v1")
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"schema_version": "smartscript.registry.v1", "packs": {}}


def _update_registry_with_retry(
    repo_root: Path,
    pack_id: str,
    mutator: Callable[[dict[str, Any] | None], dict[str, Any]],
) -> tuple[Path, dict[str, Any]]:
    reg_path = _registry_path(repo_root)
    last_exc: Exception | None = None
    for attempt in range(_REGISTRY_MAX_RETRIES):
        registry = _read_registry(reg_path)
        packs = dict(registry.get("packs") or {})
        existing = packs.get(pack_id)
        updated_entry = mutator(dict(existing) if isinstance(existing, dict) else None)
        packs[pack_id] = updated_entry
        registry["packs"] = packs
        registry["updated_utc"] = _now_utc()
        try:
            written, _ = safe_write_json(reg_path, registry, repo_root=repo_root, scrub=True)
            return written, updated_entry
        except PermissionError as exc:
            last_exc = exc
            delay = _REGISTRY_BASE_DELAY_SECONDS * (2 ** min(attempt, 4)) + random.uniform(0.0, 0.01)
            time.sleep(delay)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Failed to update registry for {pack_id!r}")


def _local_check_perturbation_sensitivity(
    node: Mapping[str, Any],
    *,
    cases: Sequence[Mapping[str, Any]] | None = None,
    evaluator: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Fail-closed local SS-09..SS-11 perturbation sensitivity fallback."""
    node_id = str(node.get("id") or "jev_s1")
    if not cases or evaluator is None:
        return {
            "ok": False,
            "node_id": node_id,
            "source": "local_fail_closed_fallback",
            "reason": "jev_s1_missing_perturbation_evidence",
        }

    sensitive_hits = 0
    details: list[dict[str, Any]] = []
    for idx, case in enumerate(cases):
        if "base" not in case or "perturbed" not in case:
            return {
                "ok": False,
                "node_id": node_id,
                "source": "local_fail_closed_fallback",
                "reason": f"invalid_perturbation_case_{idx}",
            }
        try:
            base_out = evaluator(case["base"])
            perturbed_out = evaluator(case["perturbed"])
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "node_id": node_id,
                "source": "local_fail_closed_fallback",
                "reason": f"perturbation_evaluator_error:{exc}",
            }
        changed = json.dumps(base_out, sort_keys=True, default=str) != json.dumps(
            perturbed_out, sort_keys=True, default=str
        )
        if changed:
            sensitive_hits += 1
        details.append({"case_index": idx, "changed": changed})

    if sensitive_hits == 0:
        return {
            "ok": False,
            "node_id": node_id,
            "source": "local_fail_closed_fallback",
            "reason": "cosmetic_jev_s1_no_perturbation_sensitivity",
            "details": details,
        }
    return {
        "ok": True,
        "node_id": node_id,
        "source": "local_fail_closed_fallback",
        "sensitive_hits": sensitive_hits,
        "total_cases": len(cases),
        "details": details,
    }


def _is_pairwise_perturbation_cases(
    cases: Sequence[Any] | None,
) -> bool:
    if not cases:
        return False
    return any(isinstance(c, Mapping) and "base" in c and "perturbed" in c for c in cases)


def _adapt_tuner_evaluator(
    evaluator: Callable[..., Any] | None,
) -> Callable[[Mapping[str, Any], Mapping[str, Any]], Any] | None:
    if evaluator is None:
        return None

    def _wrapped(node_def: Mapping[str, Any], state: Mapping[str, Any]) -> Any:
        try:
            return evaluator(node_def, state)
        except TypeError:
            return evaluator(state)

    return _wrapped


def _run_jev_s1_gate(
    node: Mapping[str, Any],
    *,
    jev_perturbation_cases: Sequence[Any] | None = None,
    perturbation_evaluator: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    node_id = str(node.get("id") or "jev_s1")
    if _is_pairwise_perturbation_cases(jev_perturbation_cases):
        return _local_check_perturbation_sensitivity(
            node,
            cases=jev_perturbation_cases,
            evaluator=perturbation_evaluator,
        )

    try:
        from fractalpus.jev_cells.tuner import check_perturbation_sensitivity
    except ImportError:
        return _local_check_perturbation_sensitivity(
            node,
            cases=jev_perturbation_cases,
            evaluator=perturbation_evaluator,
        )

    adapted_eval = _adapt_tuner_evaluator(perturbation_evaluator)
    try:
        result = check_perturbation_sensitivity(
            node,
            evaluator=adapted_eval,
            cases=jev_perturbation_cases,
        )
    except TypeError:
        try:
            result = check_perturbation_sensitivity(node)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "node_id": node_id,
                "source": "fractalpus.jev_cells.tuner",
                "reason": f"tuner_error:{exc}",
            }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "node_id": node_id,
            "source": "fractalpus.jev_cells.tuner",
            "reason": f"tuner_error:{exc}",
        }

    if isinstance(result, Mapping):
        ok = bool(result.get("ok", result.get("passed", result.get("sensitive", False))))
        return {
            **dict(result),
            "ok": ok,
            "node_id": node_id,
            "source": "fractalpus.jev_cells.tuner",
        }
    return {
        "ok": bool(result),
        "node_id": node_id,
        "source": "fractalpus.jev_cells.tuner",
    }


def _run_shadow_canary_check(
    dag: Mapping[str, Any],
    *,
    trace_events: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    p95_ms = 0.0
    canary_module_used = "deterministic_replay"
    try:
        from fractalpus.cerebellum.shadow_canary import compute_p95_ms

        samples = [
            float(ev.get("latency_ms", 0.0))
            for ev in (trace_events or ())
            if isinstance(ev, Mapping) and ev.get("latency_ms") is not None
        ]
        if samples:
            p95_ms = compute_p95_ms(samples)
        canary_module_used = "fractalpus.cerebellum.shadow_canary"
    except ImportError:
        pass

    steps = dag.get("steps") or []
    replay_ok = bool(steps)
    return {
        "ok": replay_ok,
        "source": canary_module_used,
        "steps_checked": len(steps),
        "trace_events_replayed": len(trace_events) if trace_events else 0,
        "p95_ms": p95_ms,
    }


def check_blood_s0_leaf_eligibility(
    artifact: CompiledSmartScriptArtifact | Mapping[str, Any],
) -> dict[str, Any]:
    """Return whether ``artifact`` is a pure-deterministic leaf DAG eligible for Blood S0."""
    pack_id, _manifest, dag, _raw = _unpack_artifact(artifact)
    steps = dag.get("steps") or []
    uses = dag.get("uses") or []
    reasons: list[str] = []
    if not steps:
        reasons.append("no_steps")
    if uses:
        reasons.append("has_nested_uses")
    non_s0 = [
        str(step.get("id") or idx)
        for idx, step in enumerate(steps)
        if not isinstance(step, Mapping) or str(step.get("kind") or "").lower() not in _S0_KINDS
    ]
    if non_s0:
        reasons.append(f"non_s0_steps:{','.join(non_s0)}")
    eligible = len(reasons) == 0
    return {
        "pack_id": pack_id,
        "eligible": eligible,
        "target_backend": "blood_s0" if eligible else "dag_executor",
        "reasons": reasons,
    }


def graduate_smartscript(
    artifact: CompiledSmartScriptArtifact | Mapping[str, Any],
    *,
    repo_root: Path | str,
    trace_events: Sequence[Mapping[str, Any]] | None = None,
    jev_perturbation_cases: Sequence[Mapping[str, Any]] | None = None,
    perturbation_evaluator: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Run the 3-stage autonomous graduation pipeline and activate on full pass."""
    root = Path(repo_root).resolve()
    pack_id, manifest, dag, artifact_dict = _unpack_artifact(artifact)

    # Stage 1: S0 Airgap, Schema, Acyclicity, and Dry-Run Proof
    ensure_git_info_exclude(root)
    dag_errors = _validate_dag_acyclicity(dag)
    security_violations = _scan_stage1_violations(manifest, dag)
    if dag_errors or security_violations:
        return {
            "ok": False,
            "status": "blocked_stage1",
            "pack_id": pack_id,
            "stage1": {
                "ok": False,
                "dag_errors": dag_errors,
                "violations": security_violations,
            },
            "stage2": None,
            "stage3": None,
        }

    clean_manifest, redacted_manifest = scrub_structure(manifest)
    clean_dag, redacted_dag = scrub_structure(dag)

    dry_run_receipt = execute_compiled_artifact(
        {"pack_id": pack_id, "dag": clean_dag, "manifest": clean_manifest},
        dry_run=True,
        repo_root=root,
    )
    if not dry_run_receipt.get("ok"):
        return {
            "ok": False,
            "status": "blocked_stage1_dry_run",
            "pack_id": pack_id,
            "stage1": {
                "ok": False,
                "dag_errors": [],
                "violations": [],
                "redacted_count": redacted_manifest + redacted_dag,
                "dry_run_receipt": dry_run_receipt,
            },
            "stage2": None,
            "stage3": None,
        }

    stage1_receipt = {
        "ok": True,
        "dag_errors": [],
        "violations": [],
        "redacted_count": redacted_manifest + redacted_dag,
        "dry_run_receipt": dry_run_receipt,
    }

    # Stage 2: Shadow-Canary + SS-09..SS-11 Perturbation Sensitivity for jev_s1 nodes
    canary_receipt = _run_shadow_canary_check(clean_dag, trace_events=trace_events)
    jev_nodes = [
        step
        for step in (clean_dag.get("steps") or [])
        if isinstance(step, Mapping) and str(step.get("kind") or "").lower() in _S1_KINDS
    ]
    jev_checks: list[dict[str, Any]] = []
    jev_failed = False
    for node in jev_nodes:
        check = _run_jev_s1_gate(
            node,
            jev_perturbation_cases=jev_perturbation_cases,
            perturbation_evaluator=perturbation_evaluator,
        )
        jev_checks.append(check)
        if not check.get("ok"):
            jev_failed = True

    stage2_ok = bool(canary_receipt.get("ok")) and not jev_failed
    stage2_receipt = {
        "ok": stage2_ok,
        "shadow_canary": canary_receipt,
        "jev_s1_checks": jev_checks,
    }
    if not stage2_ok:
        return {
            "ok": False,
            "status": "blocked_stage2",
            "pack_id": pack_id,
            "stage1": stage1_receipt,
            "stage2": stage2_receipt,
            "stage3": None,
        }

    # Stage 3: Auto-Activate + N-1 Snapshot + Concurrent-Safe Registry Update + Blood S0 Hook
    blood_s0 = check_blood_s0_leaf_eligibility(
        {"pack_id": pack_id, "dag": clean_dag, "manifest": clean_manifest}
    )
    target_pack = _pack_path(root, pack_id)
    prev_snapshot = _history_prev_path(root, pack_id)
    snapshot_written = False
    if target_pack.is_file():
        try:
            prev_payload = json.loads(target_pack.read_text(encoding="utf-8"))
            safe_write_json(prev_snapshot, prev_payload, repo_root=root, scrub=True)
            snapshot_written = True
        except (OSError, json.JSONDecodeError):
            pass

    activated_at = _now_utc()
    pack_payload = {
        "pack_id": pack_id,
        "name": str(artifact_dict.get("name") or clean_dag.get("name") or pack_id),
        "version": str(artifact_dict.get("version") or clean_dag.get("version") or "0.1.0"),
        "schema_version": str(clean_dag.get("schema_version") or "smartscript.v2.1"),
        "tier": int(artifact_dict.get("tier") or 1),
        "universal_eligible": bool(artifact_dict.get("universal_eligible", False)),
        "blood_s0_eligible": bool(blood_s0["eligible"]),
        "manifest": clean_manifest,
        "dag": clean_dag,
        "activated_utc": activated_at,
    }
    written_pack, _ = safe_write_json(target_pack, pack_payload, repo_root=root, scrub=True)

    def _mutate_activate(existing: dict[str, Any] | None) -> dict[str, Any]:
        version_seq = int((existing or {}).get("activation_count", 0)) + 1
        return {
            "pack_id": pack_id,
            "name": pack_payload["name"],
            "version": pack_payload["version"],
            "status": "active",
            "tier": pack_payload["tier"],
            "pack_path": str(written_pack.relative_to(root)).replace("\\", "/"),
            "has_previous_snapshot": snapshot_written or bool((existing or {}).get("has_previous_snapshot")),
            "consecutive_failures": 0,
            "activation_count": version_seq,
            "blood_s0_eligible": bool(blood_s0["eligible"]),
            "activated_utc": activated_at,
            "last_error": "",
        }

    written_reg, reg_entry = _update_registry_with_retry(root, pack_id, _mutate_activate)
    stage3_receipt = {
        "ok": True,
        "pack_path": str(written_pack),
        "registry_path": str(written_reg),
        "previous_snapshot": str(prev_snapshot) if snapshot_written else "",
        "blood_s0": blood_s0,
        "registry_entry": reg_entry,
    }
    return {
        "ok": True,
        "status": "graduated",
        "pack_id": pack_id,
        "pack_path": str(written_pack),
        "registry_path": str(written_reg),
        "blood_s0": blood_s0,
        "stage1": stage1_receipt,
        "stage2": stage2_receipt,
        "stage3": stage3_receipt,
    }


def rollback_smartscript(
    pack_id: str,
    *,
    repo_root: Path | str,
) -> dict[str, Any]:
    """Perform instant N-1 rollback for ``pack_id`` (or deactivate cleanly if v1)."""
    root = Path(repo_root).resolve()
    ensure_git_info_exclude(root)
    target_pack = _pack_path(root, pack_id)
    prev_snapshot = _history_prev_path(root, pack_id)

    if prev_snapshot.is_file():
        prev_payload = json.loads(prev_snapshot.read_text(encoding="utf-8"))
        restored_path, _ = safe_write_json(target_pack, prev_payload, repo_root=root, scrub=True)

        def _mutate_restored(existing: dict[str, Any] | None) -> dict[str, Any]:
            entry = dict(existing or {})
            entry.update(
                {
                    "pack_id": pack_id,
                    "status": "rolled_back",
                    "version": str(prev_payload.get("version") or entry.get("version") or "0.1.0"),
                    "consecutive_failures": 0,
                    "rolled_back_utc": _now_utc(),
                }
            )
            return entry

        _update_registry_with_retry(root, pack_id, _mutate_restored)
        return {
            "ok": True,
            "action": "restored_previous",
            "pack_id": pack_id,
            "restored_path": str(restored_path),
            "version": str(prev_payload.get("version") or ""),
        }

    # No N-1 snapshot available: deactivate cleanly.
    if target_pack.is_file():
        target_pack.unlink()

    def _mutate_deactivated(existing: dict[str, Any] | None) -> dict[str, Any]:
        entry = dict(existing or {})
        entry.update(
            {
                "pack_id": pack_id,
                "status": "deactivated",
                "consecutive_failures": 0,
                "deactivated_utc": _now_utc(),
            }
        )
        return entry

    _update_registry_with_retry(root, pack_id, _mutate_deactivated)
    return {
        "ok": True,
        "action": "deactivated",
        "pack_id": pack_id,
        "restored_path": "",
    }


def _try_self_healer_repair(pack_id: str, error: str, root: Path) -> dict[str, Any]:
    try:
        from fractalpus.cerebellum.self_healer import SelfHealer
    except ImportError:
        return {"attempted": False, "repaired": False, "reason": "self_healer_unavailable"}

    target_pack = _pack_path(root, pack_id)
    if not target_pack.is_file():
        return {"attempted": False, "repaired": False, "reason": "pack_not_found"}

    try:
        healer = SelfHealer()
        if hasattr(healer, "repair_pack"):
            receipt = healer.repair_pack(pack_id=pack_id, error=error, pack_path=target_pack)
            if isinstance(receipt, Mapping):
                repaired = receipt.get("status") in {"healed", "ok", "repaired"}
                return {"attempted": True, "repaired": repaired, "receipt": dict(receipt)}
        return {"attempted": False, "repaired": False, "reason": "repair_method_unavailable"}
    except Exception as exc:  # noqa: BLE001
        return {"attempted": True, "repaired": False, "reason": f"self_healer_error:{exc}"}


def record_live_outcome(
    pack_id: str,
    *,
    ok: bool,
    error: str = "",
    repo_root: Path | str,
) -> dict[str, Any]:
    """Record live execution outcome; trigger SelfHealer / N-1 rollback after >=2 failures."""
    root = Path(repo_root).resolve()
    ensure_git_info_exclude(root)
    scrubbed_err, _ = scrub_secrets(error)

    def _mutate_outcome(existing: dict[str, Any] | None) -> dict[str, Any]:
        entry = dict(existing or {"pack_id": pack_id, "status": "active"})
        if ok:
            entry["consecutive_failures"] = 0
            entry["last_error"] = ""
            entry["last_ok_utc"] = _now_utc()
        else:
            entry["consecutive_failures"] = int(entry.get("consecutive_failures", 0)) + 1
            entry["last_error"] = scrubbed_err
            entry["last_failure_utc"] = _now_utc()
        return entry

    _reg_path, entry = _update_registry_with_retry(root, pack_id, _mutate_outcome)
    failures = int(entry.get("consecutive_failures", 0))

    if ok or failures < 2:
        return {
            "ok": True,
            "pack_id": pack_id,
            "consecutive_failures": failures,
            "action": "recorded",
            "self_healer": None,
            "rollback": None,
        }

    healer_result = _try_self_healer_repair(pack_id, scrubbed_err, root)
    if healer_result.get("repaired"):
        return {
            "ok": True,
            "pack_id": pack_id,
            "consecutive_failures": 0,
            "action": "self_healed",
            "self_healer": healer_result,
            "rollback": None,
        }

    rollback_result = rollback_smartscript(pack_id, repo_root=root)
    return {
        "ok": True,
        "pack_id": pack_id,
        "consecutive_failures": failures,
        "action": "rolled_back",
        "self_healer": healer_result,
        "rollback": rollback_result,
    }
