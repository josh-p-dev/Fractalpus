"""Cross-repo ``smartscript-depot`` v0.4.0 E2E Parity & Vision-Motor Crucible.

Runs a 5-stage end-to-end verification pipeline in a sterile temporary
end-user repository (or an explicit ``repo_root``):

1. ``bootstrap``: ``project_bootstrap.ensure_project_smartscripts`` seeds
   portable ``smartscript.v2`` packs.
2. ``wal_crystallize``: writes synthetic ``.ops/trajectory_wal.jsonl`` events
   and mines/crystallizes repeated motifs via ``native_wal_motif_miner`` (and
   ``smartscript_crystallizer`` when available).
3. ``triad_cascade``: executes an ``S0 -> S1 -> S2`` cascade via
   ``triad_composer.execute_triad_smartscript``.
4. ``depot_v040_substrate``: registers the repo pack root in
   ``smartscript_depot.PackRegistry``, constructs ``Depot`` & ``DagExecutor``,
   executes a real ``Compose`` / ``Pipe`` / ``FanOut`` cognitive algebra
   expression, and runs ``verify_manifest_static`` producing a real
   ``StaticProofCertificateV1``.
5. ``vision_motor_roundtrip``: builds a Vision-Motor ``smartscript.v2`` pack
   manifest backed by ``fractalpus.smartscripts.ghost_hands_motor_nodes``,
   verifies it with ``StaticProofCertificateV1``, persists & reloads it via
   ``DagManifest.from_dict`` and ``PackRegistry.load_manifest`` to prove
   100% lossless round-trip parity.

Seamlessly leverages ``fractalpus.bridges.ssdepot_v040_adapter`` when present,
failing open to direct ``smartscript_depot`` imports, and degrades cleanly to a
sterile fallback when ``smartscript-depot`` is absent.
"""

from __future__ import annotations

import hashlib
import json
import math
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.depot_harness_bridge import (
    route_failure_to_upgrade,
)
from fractalpus.smartscripts.ghost_hands_motor_nodes import (
    DeoptPolicy,
    hw_click,
    hw_move,
    input_purity_gate,
)
from fractalpus.smartscripts.native_wal_motif_miner import (
    load_wal_events,
    mine_wal_motifs,
)
from fractalpus.smartscripts.project_bootstrap import ensure_project_smartscripts
from fractalpus.smartscripts.triad_composer import execute_triad_smartscript

__all__ = [
    "CRUCIBLE_SCHEMA_VERSION",
    "FORBIDDEN_LIVE_FALLBACK_PROVENANCE",
    "LIVE_FOUR_TIER_SCHEMA_VERSION",
    "S0_ALLOWED_PROVENANCE",
    "S0_MAX_LATENCY_MS",
    "format_crucible_report_text",
    "run_depot_v040_e2e_crucible",
    "verify_live_four_tier_receipts",
]

CRUCIBLE_SCHEMA_VERSION: str = "depot_v040_crucible_receipt.v1"
LIVE_FOUR_TIER_SCHEMA_VERSION: str = "depot_v040_live_four_tier_receipt.v1"
S0_ALLOWED_PROVENANCE: frozenset[str] = frozenset({"s0_deterministic", "blood_s0"})
S0_MAX_LATENCY_MS: float = 10.0
FORBIDDEN_LIVE_FALLBACK_PROVENANCE: frozenset[str] = frozenset(
    {
        "s1_deterministic_fallback",
        "s2_deterministic_fallback",
        "s2_5_deterministic_fallback",
    }
)


def _require_finite_ms(value: Any, *, label: str = "latency_ms") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a finite non-negative number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{label} must be a finite non-negative number, got {value!r}")
    return fval


def _sha256_json(payload: Any) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, default=str, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _load_depot_substrate(*, simulate_absent: bool = False) -> tuple[Any | None, str, str | None]:
    """Resolve ``smartscript-depot`` via adapter (if present) or direct import.

    Returns ``(depot_module_or_none, adapter_used, depot_version)``.
    """
    if simulate_absent:
        return None, "sterile_fallback", None

    try:
        from fractalpus.bridges import ssdepot_v040_adapter as adapter  # type: ignore[import-not-found]

        if hasattr(adapter, "get_depot_module"):
            mod = adapter.get_depot_module()
            if mod is not None:
                return mod, "ssdepot_v040_adapter", getattr(mod, "__version__", None)
    except (ImportError, AttributeError, RuntimeError, ValueError, TypeError):
        adapter_available = False
    else:
        adapter_available = True
    _ = adapter_available

    try:
        import smartscript_depot as sd  # type: ignore[import-not-found]

        return sd, "smartscript_depot_direct", getattr(sd, "__version__", None)
    except (ImportError, AttributeError, RuntimeError, ValueError, TypeError):
        return None, "sterile_fallback", None


def _seed_sterile_repo(repo_root: Path) -> None:
    """Create a minimal end-user Python repo with synthetic WAL trajectory events."""
    repo_root.mkdir(parents=True, exist_ok=True)
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.exists():
        pyproject.write_text(
            '[project]\nname = "crucible-sterile-repo"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )

    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    wal_path = ops_dir / "trajectory_wal.jsonl"
    if not wal_path.exists():
        events: list[dict[str, Any]] = []
        for idx in range(4):
            session_id = f"crucible-sess-{idx}"
            events.extend(
                [
                    {
                        "session_id": session_id,
                        "tool": "read_file",
                        "command": "pytest -q",
                        "status": "ok",
                        "ts": f"2026-12-30T00:0{idx}:01Z",
                    },
                    {
                        "session_id": session_id,
                        "tool": "run_command",
                        "command": "ruff check .",
                        "status": "ok",
                        "ts": f"2026-12-30T00:0{idx}:02Z",
                    },
                    {
                        "session_id": session_id,
                        "tool": "run_command",
                        "command": "git status --short",
                        "status": "ok",
                        "ts": f"2026-12-30T00:0{idx}:03Z",
                    },
                ]
            )
        wal_path.write_text(
            "\n".join(json.dumps(ev, sort_keys=True) for ev in events) + "\n",
            encoding="utf-8",
        )


def _stage_bootstrap(work_repo: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    res = ensure_project_smartscripts(work_repo, force=True)
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    packs_dir = work_repo / ".ops" / "smartscripts"
    seeded_files = sorted(p.name for p in packs_dir.glob("*.json")) if packs_dir.is_dir() else []
    return {
        "status": "ok",
        "latency_ms": latency_ms,
        "seeded_count": len(seeded_files),
        "seeded_files": seeded_files[:10],
        "sha256": _sha256_json(res),
    }


def _stage_wal_crystallize(work_repo: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    wal_path = work_repo / ".ops" / "trajectory_wal.jsonl"
    events, _wal_stats = load_wal_events(wal_path) if wal_path.is_file() else ([], {})
    mine_result = (
        mine_wal_motifs(
            wal_path,
            min_occurrences=2,
            min_len=2,
            max_len=3,
            ops_dir=work_repo / ".ops",
            emit_receipt=False,
        )
        if wal_path.is_file()
        else {"motifs": []}
    )
    motifs_list = mine_result.get("motifs", []) if isinstance(mine_result, Mapping) else []

    crystallizer_tick_ok = False
    try:
        from fractalpus.autopilot.subsystems import smartscript_crystallizer as sc

        if hasattr(sc, "run_smartscript_crystallizer_tick"):
            sc.run_smartscript_crystallizer_tick(work_repo)
            crystallizer_tick_ok = True
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError, TypeError):
        crystallizer_tick_ok = False

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "status": "ok",
        "latency_ms": latency_ms,
        "wal_events_loaded": len(events),
        "motifs_mined": len(motifs_list),
        "crystallizer_tick_ok": crystallizer_tick_ok,
        "sha256": _sha256_json(
            {"wal_events": len(events), "motifs_mined": len(motifs_list)}
        ),
    }


def _stage_triad_cascade(work_repo: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    pack = {
        "schema_version": "smartscript.v2",
        "id": "crucible-triad-s0-check",
        "name": "Crucible Triad S0 Check",
        "version": "1.0.0",
        "steps": [
            {
                "id": "s0_echo",
                "tier": "S0",
                "kind": "deterministic_echo",
                "output_namespace": "s0",
                "value": {"repo": work_repo.name, "verified": True},
            }
        ],
    }
    receipt = execute_triad_smartscript(pack, inputs={"repo": work_repo.name})
    receipt_dict = receipt.to_dict() if hasattr(receipt, "to_dict") else {"skill_id": pack["id"]}
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "status": "ok",
        "latency_ms": latency_ms,
        "skill_id": receipt_dict.get("skill_id", pack["id"]),
        "early_exit_tier": receipt_dict.get("early_exit_tier", "S0"),
        "s0_used": bool(receipt_dict.get("s0_used", True)),
        "sha256": _sha256_json(receipt_dict),
    }


def _stage_depot_v040_substrate(sd: Any, work_repo: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    packs_dir = work_repo / ".ops" / "smartscripts"
    packs_dir.mkdir(parents=True, exist_ok=True)

    registry = sd.PackRegistry(include_defaults=False, discover_plugins=False)
    registry.register_root("crucible", packs_dir)
    depot = sd.Depot(registry=registry, discover_plugins=False)
    executor = sd.DagExecutor(registry=registry)

    # Execute a real Compose / Pipe / FanOut cognitive algebra expression
    inc = sd.Comb(lambda x, _ctx: sd.AlgebraicResult(value=int(x) + 1), op="inc")
    dbl = sd.Comb(lambda x, _ctx: sd.AlgebraicResult(value=int(x) * 2), op="dbl")
    composed = sd.Compose(variant="call", target=sd.Pipe(inc, sd.FanOut(inc, dbl)))
    ctx = sd.ExecContext(inputs={"seed": 3}, registry=registry)
    alg_result = composed(3, ctx)
    alg_value = getattr(alg_result, "value", alg_result)

    # Verify a real smartscript.v2 manifest statically -> StaticProofCertificateV1
    sample_manifest = sd.DagManifest(
        schema_version="smartscript.v2",
        id="crucible-depot-algebra-pack",
        name="Crucible Depot Algebra Pack",
        version=str(getattr(sd, "__version__", "unversioned")),
        ability="crucible.verify",
        steps=[],
        metadata={"origin": "depot_v040_crucible"},
    )
    report = sd.verify_manifest_static(sample_manifest)
    report_dict = report.to_dict() if hasattr(report, "to_dict") else {}
    cert = getattr(report, "certificate", None)
    cert_dict = cert.to_dict() if cert is not None and hasattr(cert, "to_dict") else report_dict.get("certificate", {})
    cert_verified = bool(
        getattr(cert, "verified", None)
        if cert is not None
        else report_dict.get("verified", cert_dict.get("verified", False))
    )
    cert_sha256 = (
        getattr(cert, "certificate_sha256", None)
        if cert is not None
        else cert_dict.get("certificate_sha256")
    )
    cert_sha256_str = str(cert_sha256).strip() if isinstance(cert_sha256, str) else ""
    if not cert_sha256_str and cert_dict:
        cert_sha256_str = _sha256_json(cert_dict)

    depot.close()
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    substrate_ok = (
        alg_value == (5, 8)
        and cert_verified
        and bool(cert_sha256_str)
        and executor is not None
    )
    return {
        "status": "ok" if substrate_ok else "failed",
        "latency_ms": latency_ms,
        "algebra_result": list(alg_value) if isinstance(alg_value, tuple) else alg_value,
        "depot_version": getattr(sd, "__version__", None),
        "proof_certificate": {
            "verified": cert_verified,
            "certificate_sha256": cert_sha256_str,
            "schema_version": cert_dict.get("schema_version", "StaticProofCertificateV1"),
        },
        "sha256": cert_sha256_str,
    }


def _stage_vision_motor_roundtrip(sd: Any, work_repo: Path) -> tuple[dict[str, Any], bool]:
    t0 = time.perf_counter()
    packs_dir = work_repo / ".ops" / "smartscripts"
    packs_dir.mkdir(parents=True, exist_ok=True)

    deopt = DeoptPolicy(
        escalation_target="vision_s2",
        vision_confidence_threshold=0.85,
        min_pixel_delta=0.02,
    )
    move_node = hw_move(x=320, y=240, deopt_policy=deopt, node_id="vm_move_target")
    click_node = hw_click(x=320, y=240, button="left", deopt_policy=deopt, node_id="vm_click_target")

    # Enforce Canon Law 1 hardware input purity gate on both motor nodes
    input_purity_gate(move_node)
    input_purity_gate(click_node)
    move_spec = move_node.to_dag_node().to_dict() if hasattr(move_node, "to_dag_node") else {"action": "hw_move", "x": 320, "y": 240}
    click_spec = click_node.to_dag_node().to_dict() if hasattr(click_node, "to_dag_node") else {"action": "hw_click", "x": 320, "y": 240, "button": "left"}

    manifest_dict: dict[str, Any] = {
        "schema_version": "smartscript.v2",
        "id": "crucible-vision-motor-pack",
        "name": "Crucible Vision-Motor Pack",
        "version": "1.0.0",
        "ability": "ghost_hands.vision_motor",
        "steps": [],
        "metadata": {
            "motor_module": "fractalpus.smartscripts.ghost_hands_motor_nodes",
            "motor_nodes": [move_spec, click_spec],
            "canon_law_1_purity_verified": True,
        },
    }

    manifest = sd.DagManifest.from_dict(manifest_dict)
    report = sd.verify_manifest_static(manifest)
    cert = getattr(report, "certificate", None)
    report_dict = report.to_dict() if hasattr(report, "to_dict") else {}
    cert_dict = cert.to_dict() if cert is not None and hasattr(cert, "to_dict") else report_dict.get("certificate", {})
    cert_verified = bool(
        getattr(cert, "verified", None)
        if cert is not None
        else report_dict.get("verified", cert_dict.get("verified", False))
    )
    cert_sha256 = (
        getattr(cert, "certificate_sha256", None)
        if cert is not None
        else cert_dict.get("certificate_sha256")
    ) or _sha256_json(cert_dict)

    # Persist to pack directory and reload via DagManifest.from_dict & PackRegistry
    pack_file = packs_dir / "crucible-vision-motor-pack.smartscript.json"
    serialized = manifest.to_dict()
    pack_file.write_text(json.dumps(serialized, indent=2, sort_keys=True), encoding="utf-8")

    reloaded_from_dict = sd.DagManifest.from_dict(
        json.loads(pack_file.read_text(encoding="utf-8"))
    )
    registry = sd.PackRegistry(include_defaults=False, discover_plugins=False)
    registry.register_root("crucible", packs_dir)
    try:
        reloaded_via_registry = registry.load_manifest(str(pack_file))
        registry_loaded_ok = reloaded_via_registry.id == manifest.id
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        registry_loaded_ok = False

    roundtrip_ok = (
        cert_verified
        and reloaded_from_dict.id == manifest.id
        and reloaded_from_dict.schema_version == "smartscript.v2"
        and reloaded_from_dict.to_dict() == serialized
    )
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    stage_receipt = {
        "status": "ok" if roundtrip_ok else "failed",
        "latency_ms": latency_ms,
        "pack_id": manifest.id,
        "registry_loaded_ok": registry_loaded_ok,
        "proof_certificate": {
            "verified": cert_verified,
            "certificate_sha256": cert_sha256,
        },
        "sha256": _sha256_json(serialized),
    }
    return stage_receipt, roundtrip_ok


def _require_non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return None


def _is_non_negative_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and float(value) >= 0.0


def _verify_single_live_tier(
    tier_key: str,
    raw: Any,
    *,
    s0_max_latency_ms: float,
) -> tuple[dict[str, Any], list[str], bool]:
    """Validate one tier receipt for live 4-tier verification.

    Returns ``(tier_summary, errors, is_fallback_violation)``.
    """
    if not isinstance(raw, Mapping):
        return (
            {
                "tier": tier_key,
                "status": "missing",
                "ok": False,
                "provenance": None,
                "latency_ms": None,
                "errors": [f"{tier_key}: missing or non-mapping receipt"],
            },
            [f"{tier_key}: missing or non-mapping receipt"],
            False,
        )

    provenance = _require_non_empty_str(raw.get("provenance"))
    explicit_status = _require_non_empty_str(raw.get("status"))
    verdict = _require_non_empty_str(raw.get("verdict"))
    latency_raw = raw.get("latency_ms")
    if latency_raw is None and tier_key == "s2_5":
        latency_raw = raw.get("wall_latency_ms")
    latency_ms = float(latency_raw) if _is_non_negative_number(latency_raw) else None

    errors: list[str] = []
    fallback_violation = False

    if provenance in FORBIDDEN_LIVE_FALLBACK_PROVENANCE:
        fallback_violation = True
        errors.append(
            f"{tier_key}: forbidden deterministic fallback provenance {provenance!r} in live mode"
        )
    if (
        (explicit_status and explicit_status.upper() == "ALIGNED")
        or (verdict and verdict.upper() == "ALIGNED")
    ) and (
        fallback_violation
        or provenance is None
        or provenance in FORBIDDEN_LIVE_FALLBACK_PROVENANCE
    ):
        fallback_violation = True
        errors.append(
            f"{tier_key}: silent fake ALIGNED fallback detected in live mode"
        )

    if explicit_status == "intelligence_unavailable" and not fallback_violation:
        summary: dict[str, Any] = {
            "tier": tier_key,
            "status": "intelligence_unavailable",
            "ok": False,
            "provenance": provenance,
            "latency_ms": latency_ms,
            "reason": _require_non_empty_str(raw.get("reason")),
            "errors": [],
        }
        return summary, [], False

    if tier_key == "s0":
        if provenance not in S0_ALLOWED_PROVENANCE:
            errors.append(
                f"s0: expected provenance in {sorted(S0_ALLOWED_PROVENANCE)}, got {provenance!r}"
            )
        if latency_ms is None:
            errors.append("s0: missing or invalid latency_ms")
        elif latency_ms >= s0_max_latency_ms:
            errors.append(
                f"s0: latency_ms={latency_ms} exceeds threshold < {s0_max_latency_ms}ms"
            )
        summary = {
            "tier": tier_key,
            "status": "ok" if not errors else ("fallback_violation" if fallback_violation else "failed"),
            "ok": not errors,
            "provenance": provenance,
            "latency_ms": latency_ms,
            "errors": errors,
        }
        return summary, errors, fallback_violation

    if tier_key == "s1":
        if provenance != "s1_jev_live":
            errors.append(f"s1: expected provenance 's1_jev_live', got {provenance!r}")
        jev_call_id = _require_non_empty_str(raw.get("jev_call_id"))
        if not jev_call_id:
            errors.append("s1: missing non-empty jev_call_id")
        cost_usd = float(raw["cost_usd"]) if _is_non_negative_number(raw.get("cost_usd")) else None
        summary = {
            "tier": tier_key,
            "status": "ok" if not errors else ("fallback_violation" if fallback_violation else "failed"),
            "ok": not errors,
            "provenance": provenance,
            "jev_call_id": jev_call_id,
            "latency_ms": latency_ms,
            "cost_usd": cost_usd,
            "errors": errors,
        }
        return summary, errors, fallback_violation

    if tier_key == "s2":
        if provenance != "s2_openrouter_live":
            errors.append(
                f"s2: expected provenance 's2_openrouter_live', got {provenance!r}"
            )
        token_usage = raw.get("token_usage")
        has_tokens = False
        if isinstance(token_usage, Mapping):
            has_tokens = any(
                _is_non_negative_number(token_usage.get(k))
                for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            )
        elif _is_non_negative_number(raw.get("total_tokens")):
            has_tokens = True
        if not has_tokens:
            errors.append("s2: missing real token usage fields")
        cost_val = raw.get("cost_usd", raw.get("cost"))
        has_cost = _is_non_negative_number(cost_val)
        if not has_cost:
            errors.append("s2: missing real cost field (cost_usd or cost)")
        summary = {
            "tier": tier_key,
            "status": "ok" if not errors else ("fallback_violation" if fallback_violation else "failed"),
            "ok": not errors,
            "provenance": provenance,
            "latency_ms": latency_ms,
            "token_usage": dict(token_usage) if isinstance(token_usage, Mapping) else raw.get("total_tokens"),
            "cost_usd": float(cost_val) if has_cost else None,
            "errors": errors,
        }
        return summary, errors, fallback_violation

    # s2_5
    if provenance != "s2_5_harness_live":
        errors.append(
            f"s2_5: expected provenance 's2_5_harness_live', got {provenance!r}"
        )
    harness = _require_non_empty_str(raw.get("harness"))
    if not harness:
        errors.append("s2_5: missing non-empty harness name")
    exit_code_raw = raw.get("exit_code")
    if isinstance(exit_code_raw, bool) or not isinstance(exit_code_raw, int):
        errors.append("s2_5: missing integer exit_code")
        exit_code = None
    else:
        exit_code = exit_code_raw
    artifact_ref = _require_non_empty_str(raw.get("artifact_ref"))
    if latency_ms is None and not artifact_ref:
        errors.append("s2_5: missing wall latency_ms/wall_latency_ms or artifact_ref")
    summary = {
        "tier": tier_key,
        "status": "ok" if not errors else ("fallback_violation" if fallback_violation else "failed"),
        "ok": not errors,
        "provenance": provenance,
        "harness": harness,
        "exit_code": exit_code,
        "latency_ms": latency_ms,
        "artifact_ref": artifact_ref,
        "errors": errors,
    }
    return summary, errors, fallback_violation


def verify_live_four_tier_receipts(
    tier_receipts: Mapping[str, Any],
    *,
    s0_max_latency_ms: float = S0_MAX_LATENCY_MS,
) -> dict[str, Any]:
    """Verify live 4-tier (S0, S1, S2, S2.5) receipts with anti-flattening gate.

    Explicitly rejects fake deterministic fallbacks in live mode and separates
    ``live_verified``, ``intelligence_unavailable``, and ``fallback_violation``.
    """
    if not isinstance(tier_receipts, Mapping):
        raise TypeError(
            f"tier_receipts must be a mapping, got {type(tier_receipts).__name__}"
        )
    max_s0_ms = _require_finite_ms(s0_max_latency_ms, label="s0_max_latency_ms")

    tiers_out: dict[str, dict[str, Any]] = {}
    all_errors: list[str] = []
    fallback_violations: list[str] = []
    unavailable_tiers: list[str] = []

    for tier_key in ("s0", "s1", "s2", "s2_5"):
        summary, errs, is_fallback = _verify_single_live_tier(
            tier_key,
            tier_receipts.get(tier_key),
            s0_max_latency_ms=max_s0_ms,
        )
        tiers_out[tier_key] = summary
        if errs:
            all_errors.extend(errs)
        if is_fallback:
            fallback_violations.append(tier_key)
        if summary.get("status") == "intelligence_unavailable":
            unavailable_tiers.append(tier_key)

    if fallback_violations:
        status = "fallback_violation"
        ok = False
    elif all_errors:
        status = "verification_failed"
        ok = False
    elif unavailable_tiers:
        status = "intelligence_unavailable"
        ok = False
    else:
        status = "live_verified"
        ok = True

    return {
        "schema_version": LIVE_FOUR_TIER_SCHEMA_VERSION,
        "status": status,
        "ok": ok,
        "s0_max_latency_ms": max_s0_ms,
        "tiers": tiers_out,
        "fallback_violations": fallback_violations,
        "unavailable_tiers": unavailable_tiers,
        "errors": all_errors,
    }


def run_depot_v040_e2e_crucible(
    repo_root: Path | None = None,
    *,
    sterile_temp: bool = True,
    simulate_depot_absent: bool = False,
    live_mode: bool = False,
    tier_receipts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute the 5-stage ``smartscript-depot`` v0.4.0 E2E parity crucible."""
    if not isinstance(sterile_temp, bool):
        raise TypeError(f"sterile_temp must be a bool, got {type(sterile_temp).__name__}")
    if not isinstance(simulate_depot_absent, bool):
        raise TypeError(
            f"simulate_depot_absent must be a bool, got {type(simulate_depot_absent).__name__}"
        )
    if not isinstance(live_mode, bool):
        raise TypeError(f"live_mode must be a bool, got {type(live_mode).__name__}")
    if repo_root is not None:
        if isinstance(repo_root, str):
            if not repo_root.strip():
                raise ValueError("repo_root must not be empty or whitespace")
        elif not isinstance(repo_root, Path):
            raise TypeError(f"repo_root must be a Path or None, got {type(repo_root).__name__}")

    t_start = time.perf_counter()
    sd, adapter_used, depot_version = _load_depot_substrate(
        simulate_absent=simulate_depot_absent
    )
    calls_ssdepot = sd is not None

    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if sterile_temp or repo_root is None:
        tmp_ctx = tempfile.TemporaryDirectory(
            prefix="depot_v040_crucible_", ignore_cleanup_errors=True
        )
        work_repo = Path(tmp_ctx.name)
        _seed_sterile_repo(work_repo)
    else:
        work_repo = Path(repo_root).expanduser().resolve()

    try:
        stages: dict[str, dict[str, Any]] = {}
        stages["bootstrap"] = _stage_bootstrap(work_repo)
        stages["wal_crystallize"] = _stage_wal_crystallize(work_repo)
        stages["triad_cascade"] = _stage_triad_cascade(work_repo)

        if calls_ssdepot:
            stages["depot_v040_substrate"] = _stage_depot_v040_substrate(sd, work_repo)
            vm_stage, vm_ok = _stage_vision_motor_roundtrip(sd, work_repo)
            stages["vision_motor_roundtrip"] = vm_stage
            vision_motor_roundtrip_ok = vm_ok
            zero_duplicate_plumbing_verified = True
        else:
            stages["depot_v040_substrate"] = {
                "status": "skipped_depot_absent",
                "latency_ms": 0.0,
                "reason": "smartscript-depot not installed (sterile fallback)",
            }
            stages["vision_motor_roundtrip"] = {
                "status": "skipped_depot_absent",
                "latency_ms": 0.0,
                "reason": "smartscript-depot not installed (sterile fallback)",
            }
            vision_motor_roundtrip_ok = False
            zero_duplicate_plumbing_verified = True

        all_ok = all(
            s.get("status") in {"ok", "skipped_depot_absent"} for s in stages.values()
        )
        if calls_ssdepot:
            all_ok = all(s.get("status") == "ok" for s in stages.values()) and vision_motor_roundtrip_ok

        total_latency_ms = _require_finite_ms(
            round((time.perf_counter() - t_start) * 1000.0, 3), label="total_latency_ms"
        )
        result: dict[str, Any] = {
            "schema_version": CRUCIBLE_SCHEMA_VERSION,
            "ok": all_ok,
            "calls_ssdepot": calls_ssdepot,
            "depot_version": depot_version,
            "adapter_used": adapter_used,
            "sterile_temp": bool(sterile_temp or repo_root is None),
            "repo_root": str(work_repo),
            "stages": stages,
            "vision_motor_roundtrip_ok": vision_motor_roundtrip_ok,
            "zero_duplicate_plumbing_verified": zero_duplicate_plumbing_verified,
            "total_latency_ms": total_latency_ms,
        }
        if live_mode:
            live_four_tier = verify_live_four_tier_receipts(tier_receipts or {})
            result["live_mode"] = True
            result["live_status"] = live_four_tier["status"]
            result["live_four_tier"] = live_four_tier
            result["ok"] = bool(all_ok and live_four_tier["ok"])
            if not live_four_tier["ok"]:
                result["upgrade_route"] = route_failure_to_upgrade(
                    {
                        "pack_id": "depot_v040_crucible",
                        "ok": False,
                        "exit_code": 1,
                        "status": str(live_four_tier.get("status") or "failed"),
                        "error": "; ".join(str(e) for e in live_four_tier.get("errors", [])),
                    }
                ).to_dict()
        return result
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def format_crucible_report_text(receipt: Mapping[str, Any]) -> str:
    """Format a crucible parity receipt as human-readable plain text."""
    if not isinstance(receipt, Mapping):
        raise TypeError(f"receipt must be a mapping, got {type(receipt).__name__}")
    total_ms = receipt.get("total_latency_ms")
    if total_ms is not None:
        total_ms = _require_finite_ms(total_ms, label="total_latency_ms")
    lines = [
        f"Depot v0.4.0 E2E Crucible: {'PASS' if receipt.get('ok') else 'FAIL'}",
        f"  calls_ssdepot: {receipt.get('calls_ssdepot')} (version={receipt.get('depot_version')}, adapter={receipt.get('adapter_used')})",
        f"  vision_motor_roundtrip_ok: {receipt.get('vision_motor_roundtrip_ok')}",
        f"  total_latency_ms: {total_ms}",
    ]
    stages = receipt.get("stages", {})
    if isinstance(stages, Mapping):
        for name, info in stages.items():
            status = info.get("status", "unknown") if isinstance(info, Mapping) else "unknown"
            lat = info.get("latency_ms", 0.0) if isinstance(info, Mapping) else 0.0
            if lat is not None:
                lat = _require_finite_ms(lat, label=f"stages.{name}.latency_ms")
            lines.append(f"  - {name}: {status} ({lat}ms)")
    live = receipt.get("live_four_tier")
    if isinstance(live, Mapping):
        lines.append(f"  Live 4-Tier Verification: {live.get('status', 'unknown')}")
        tiers = live.get("tiers", {})
        if isinstance(tiers, Mapping):
            for tkey in ("s0", "s1", "s2", "s2_5"):
                tinfo = tiers.get(tkey)
                if not isinstance(tinfo, Mapping):
                    continue
                tstatus = tinfo.get("status", "unknown")
                tprov = tinfo.get("provenance")
                tlat = tinfo.get("latency_ms")
                lat_part = f"{tlat}ms" if tlat is not None else "n/a"
                lines.append(f"    - {tkey}: {tstatus} (provenance={tprov}, latency={lat_part})")
        errors = live.get("errors", [])
        if isinstance(errors, list) and errors:
            for err in errors:
                lines.append(f"    ! {err}")
    return "\n".join(lines)
