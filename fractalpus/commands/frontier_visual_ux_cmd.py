"""Cellular CLI command: ``fractalpus frontier-visual-ux``.

Provides lazy-loaded CLI access to the Frontier F4 Visual UX Verification organs:
- ``fractalpus.cul.spatial_ui_memory``
- ``fractalpus.multimodal_qa.modality_true_ux_judge``
- ``fractalpus.cul.bloodshot_ux_crucible``

All Wave-1 F4 organ modules are imported lazily inside handlers and helpers so
CLI startup stays fast and unaffected when optional sibling modules are absent.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import math
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_visual_ux_cmd"
CONSUMER_ID = "fractalpus.cli"

_MOD_SPATIAL_MEMORY = "fractalpus.cul.spatial_ui_memory"
_MOD_UX_JUDGE = "fractalpus.multimodal_qa.modality_true_ux_judge"
_MOD_CRUCIBLE = "fractalpus.cul.bloodshot_ux_crucible"

_VALID_MODES: tuple[str, ...] = ("still", "video", "audio")
_RENDERER_KIND = "pure_stdlib_png_bloodshot_crucible"

_INVARIANT_NAME_MAP: dict[str, str] = {
    "spatial_freshness_zero_toctou": "spatial_freshness_zero_toctou",
    "causal_mask_and_modality_ablation": "causal_mask_and_modality_ablation",
    "ui_injection_and_five_hard_walls": "ui_injection_five_hard_walls_non_bypass",
    "ui_injection_five_hard_walls_non_bypass": "ui_injection_five_hard_walls_non_bypass",
    "crucible_grounding_and_false_success": "bloodshot_crucible_thresholds",
    "bloodshot_crucible_thresholds": "bloodshot_crucible_thresholds",
}

_REQUIRED_FALSIFICATION_INVARIANTS: tuple[str, ...] = (
    "spatial_freshness_zero_toctou",
    "causal_mask_and_modality_ablation",
    "ui_injection_five_hard_walls_non_bypass",
    "bloodshot_crucible_thresholds",
)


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
        "activation_mechanism": f"cli:fractalpus frontier-visual-ux {phase}",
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
    prefix: str = "frontier-visual-ux",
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


def _lazy_import_spatial_memory() -> tuple[Any, Any, frozenset[str], frozenset[str]]:
    from fractalpus.cul.spatial_ui_memory import (
        ALLOWED_VISION_PROVENANCES,
        FIVE_IMMUTABLE_HARD_WALLS,
        ActionGateway,
        SpatialUIMemoryGraph,
    )

    return SpatialUIMemoryGraph, ActionGateway, ALLOWED_VISION_PROVENANCES, FIVE_IMMUTABLE_HARD_WALLS


def _lazy_import_ux_judge() -> tuple[Any, Any, frozenset[str], str]:
    from fractalpus.multimodal_qa.modality_true_ux_judge import (
        HOSTED_VISION_ALLOWED_PROVENANCES,
        MODEL_SLUG_JEV_1_16_0,
        ExpectedVisualDelta,
        ModalityTrueUXJudge,
    )

    return (
        ModalityTrueUXJudge,
        ExpectedVisualDelta,
        HOSTED_VISION_ALLOWED_PROVENANCES,
        MODEL_SLUG_JEV_1_16_0,
    )


def _lazy_import_crucible() -> tuple[Any, Any, Any, Any, tuple[str, ...], tuple[str, ...]]:
    from fractalpus.cul.bloodshot_ux_crucible import (
        FIVE_REQUIRED_HARD_WALLS,
        VALID_SUITES,
        generate_synthetic_scene,
        generate_temporal_sequence,
        run_crucible_suite,
        run_falsification_gate,
    )

    return (
        run_crucible_suite,
        run_falsification_gate,
        generate_synthetic_scene,
        generate_temporal_sequence,
        VALID_SUITES,
        FIVE_REQUIRED_HARD_WALLS,
    )


def _check_organ_symbol(module_path: str, symbol_name: str) -> dict[str, Any]:
    try:
        spec = importlib.util.find_spec(module_path)
    except (ModuleNotFoundError, ValueError):
        spec = None
    if spec is None:
        return {
            "module": module_path,
            "symbol": symbol_name,
            "available": False,
            "origin": None,
        }
    try:
        mod = importlib.import_module(module_path)
        available = hasattr(mod, symbol_name)
    except Exception:
        available = False
    return {
        "module": module_path,
        "symbol": symbol_name,
        "available": available,
        "origin": getattr(spec, "origin", None),
    }


def _parse_target_roi(raw_roi: str | None) -> tuple[int, int, int, int] | None:
    if raw_roi is None:
        return None
    parts = [part.strip() for part in raw_roi.split(",")]
    if len(parts) != 4:
        raise ValueError("target-roi must contain exactly 4 comma-separated ints: x1,y1,x2,y2.")
    try:
        coords = tuple(int(part) for part in parts)
    except ValueError as exc:
        raise ValueError(f"target-roi values must be integers: {raw_roi!r}") from exc
    x1, y1, x2, y2 = coords
    if not (0 <= x1 < x2 <= 1000 and 0 <= y1 < y2 <= 1000):
        raise ValueError(
            f"target-roi must satisfy 0 <= x1 < x2 <= 1000 and 0 <= y1 < y2 <= 1000, got {coords!r}."
        )
    return (x1, y1, x2, y2)


def _load_recent_activations(limit: int = 10) -> list[dict[str, Any]]:
    ledger_path = Path(".ops") / "octopus_ledger.jsonl"
    if not ledger_path.is_file():
        return []
    matched: list[dict[str, Any]] = []
    try:
        lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in reversed(lines):
        if len(matched) >= limit:
            break
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        organ = str(entry.get("organ_id") or entry.get("producer_id") or "")
        if organ in {ORGAN_ID, _MOD_SPATIAL_MEMORY, _MOD_UX_JUDGE, _MOD_CRUCIBLE}:
            matched.append(entry)
    return matched


def _construct_live_organs() -> tuple[Any, Any, Any]:
    spatial_cls, gateway_cls, _, _ = _lazy_import_spatial_memory()
    judge_cls, _, _, _ = _lazy_import_ux_judge()
    spatial = spatial_cls()
    gateway = gateway_cls(spatial)
    judge = judge_cls()
    return spatial, gateway, judge


def _handle_memory_upsert(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        spatial_cls, _, _, _ = _lazy_import_spatial_memory()

        state_file = Path(args.state_file)
        observation_id = str(args.observation_id)
        window_id = str(args.window_id)
        frame_hash = str(args.frame_hash)
        layout_version = int(args.layout_version)
        dpi_scale = float(args.dpi_scale)
        modality = str(args.modality)

        if layout_version < 0:
            raise ValueError(f"layout-version must be >= 0, got {layout_version}.")
        if not math.isfinite(dpi_scale) or dpi_scale <= 0.0:
            raise ValueError(f"dpi-scale must be a finite float > 0, got {dpi_scale!r}.")

        try:
            elements = json.loads(str(args.elements_json))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON for --elements-json: {exc}") from exc
        if not isinstance(elements, list) or not all(isinstance(item, dict) for item in elements):
            raise ValueError("--elements-json must be a JSON array of element objects.")

        if state_file.exists():
            if not state_file.is_file():
                raise ValueError(f"--state-file is not a regular file: {state_file}")
            try:
                snapshot_data = json.loads(state_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in state file {state_file}: {exc}") from exc
            if not isinstance(snapshot_data, dict):
                raise ValueError(f"State file must contain a JSON object: {state_file}")
            graph = spatial_cls.from_snapshot(snapshot_data)
        else:
            graph = spatial_cls()

        anchors = graph.upsert_observation(
            observation_id=observation_id,
            window_id=window_id,
            frame_hash=frame_hash,
            layout_version=layout_version,
            elements=elements,
            dpi_scale=dpi_scale,
            modality=modality,
        )

        snapshot = graph.export_snapshot()
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(snapshot, indent=2, sort_keys=True), encoding="utf-8")

        event_dict = graph.events[-1].to_dict() if graph.events else {}
        anchor_count = len(snapshot.get("anchors", {}))
        payload: dict[str, Any] = {
            "ok": True,
            "command": "memory-upsert",
            "state_file": str(state_file),
            "event": event_dict,
            "anchor_count": anchor_count,
            "upserted_count": len(anchors),
        }
        _emit_cli_activation(
            phase="memory-upsert",
            before=f"window={window_id},layout_version={layout_version}",
            after=f"anchor_count={anchor_count},upserted={len(anchors)}",
            receipt_id=f"fvux-upsert:{_sha256_hex(event_dict)[:16]}",
            changed=True,
            detail={
                "window_id": window_id,
                "layout_version": layout_version,
                "modality": modality,
                "anchor_count": anchor_count,
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "memory-upsert",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "memory-upsert",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_memory_query(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        spatial_cls, _, _, _ = _lazy_import_spatial_memory()

        state_file = Path(args.state_file)
        if not state_file.is_file():
            raise ValueError(f"State file not found: {state_file}")
        try:
            snapshot_data = json.loads(state_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in state file {state_file}: {exc}") from exc
        if not isinstance(snapshot_data, dict):
            raise ValueError(f"State file must contain a JSON object: {state_file}")

        graph = spatial_cls.from_snapshot(snapshot_data)
        res = graph.query_anchor(
            str(args.semantic_object_id),
            window_id=getattr(args, "window_id", None),
            expected_layout_version=getattr(args, "expected_layout_version", None),
            expected_frame_hash=getattr(args, "expected_frame_hash", None),
            expected_modality=getattr(args, "expected_modality", None),
        )
        res_dict = res.to_dict()
        payload: dict[str, Any] = {
            "ok": True,
            "command": "memory-query",
            "state_file": str(state_file),
            "found": bool(res.found),
            "status": str(res.status),
            "result": res_dict,
        }
        _emit_cli_activation(
            phase="memory-query",
            before=f"semantic_object_id={args.semantic_object_id}",
            after=f"found={bool(res.found)},status={res.status}",
            receipt_id=f"fvux-query:{_sha256_hex(res_dict)[:16]}",
            changed=False,
            detail={
                "semantic_object_id": str(args.semantic_object_id),
                "found": bool(res.found),
                "status": str(res.status),
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "memory-query",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "memory-query",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_verify_ux(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        judge_cls, expected_cls, _, _ = _lazy_import_ux_judge()
        _, _, _, generate_temporal_sequence, valid_suites, _ = _lazy_import_crucible()

        mode = str(getattr(args, "mode", "still"))
        suite = str(getattr(args, "suite", "core"))
        seed = int(getattr(args, "seed", 0))
        if mode not in _VALID_MODES:
            raise ValueError(f"Unsupported mode: {mode!r}. Expected one of {list(_VALID_MODES)}.")
        if suite not in valid_suites:
            raise ValueError(f"Unsupported suite: {suite!r}. Expected one of {list(valid_suites)}.")
        if seed < 0:
            raise ValueError(f"seed must be >= 0, got {seed}.")

        target_roi = _parse_target_roi(getattr(args, "target_roi", None))
        judge = judge_cls()

        if mode == "still":
            before_path_raw = getattr(args, "before_png", None)
            after_path_raw = getattr(args, "after_png", None)
            if bool(before_path_raw) != bool(after_path_raw):
                raise ValueError("Specify both --before-png and --after-png, or omit both.")
            if before_path_raw and after_path_raw:
                before_path = Path(before_path_raw)
                after_path = Path(after_path_raw)
                if not before_path.is_file():
                    raise ValueError(f"--before-png file not found: {before_path}")
                if not after_path.is_file():
                    raise ValueError(f"--after-png file not found: {after_path}")
                before_bytes = before_path.read_bytes()
                after_bytes = after_path.read_bytes()
                roi = target_roi if target_roi is not None else (0, 0, 1000, 1000)
            else:
                seq = generate_temporal_sequence(seed=seed, mode="monotonic", num_frames=5)
                before_bytes = seq.frames[0].png_bytes
                after_bytes = seq.frames[-1].png_bytes
                roi = target_roi if target_roi is not None else seq.target_roi_norm_milli

            expected = expected_cls(
                action_id=f"cli-verify-ux-still-{suite}-{seed}",
                modality="still",
                target_roi_norm_milli=roi,
            )
            verdict = judge.evaluate_still(
                before_bytes,
                after_bytes,
                expected,
                capture_provenance="repo_static_asset",
            )
        elif mode == "video":
            frames_dir_raw = getattr(args, "frames_dir", None)
            if frames_dir_raw:
                frames_dir = Path(frames_dir_raw)
                if not frames_dir.is_dir():
                    raise ValueError(f"--frames-dir directory not found: {frames_dir}")
                frame_paths = sorted(frames_dir.glob("*.png"))
                if not frame_paths:
                    raise ValueError(f"No *.png frames found in {frames_dir}")
                frames = [fp.read_bytes() for fp in frame_paths]
                roi = target_roi if target_roi is not None else (0, 0, 1000, 1000)
            else:
                seq = generate_temporal_sequence(seed=seed, mode="monotonic", num_frames=5)
                frames = [frame.png_bytes for frame in seq.frames]
                roi = target_roi if target_roi is not None else seq.target_roi_norm_milli

            expected = expected_cls(
                action_id=f"cli-verify-ux-video-{suite}-{seed}",
                modality="video",
                target_roi_norm_milli=roi,
            )
            verdict = judge.evaluate_video(
                frames,
                expected,
                capture_provenance="repo_static_asset",
            )
        else:
            audio_path_raw = getattr(args, "audio_path", None)
            if not audio_path_raw:
                raise ValueError("--audio-path is required when --mode=audio.")
            audio_path = Path(audio_path_raw)
            if not audio_path.is_file():
                raise ValueError(f"--audio-path file not found: {audio_path}")
            roi = target_roi if target_roi is not None else (0, 0, 1000, 1000)
            expected = expected_cls(
                action_id=f"cli-verify-ux-audio-{suite}-{seed}",
                modality="audio",
                target_roi_norm_milli=roi,
            )
            verdict = judge.evaluate_audio(
                audio_path,
                expected,
                capture_provenance="repo_static_asset",
            )

        verdict_dict = verdict.to_dict()
        payload: dict[str, Any] = {
            "ok": True,
            "command": "verify-ux",
            "mode": mode,
            "suite": suite,
            "seed": seed,
            "verdict": verdict_dict,
        }
        _emit_cli_activation(
            phase="verify-ux",
            before=f"mode={mode},suite={suite},seed={seed}",
            after=f"status={verdict.status},passed={bool(verdict.passed)}",
            receipt_id=f"fvux-verify-ux:{str(verdict.receipt_hash)[:16]}",
            changed=bool(verdict.passed),
            detail={
                "mode": mode,
                "suite": suite,
                "seed": seed,
                "status": str(verdict.status),
                "passed": bool(verdict.passed),
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "verify-ux",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "verify-ux",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_crucible(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        run_crucible_suite, _, _, _, valid_suites, _ = _lazy_import_crucible()
        suite = str(getattr(args, "suite", "core"))
        seed = int(getattr(args, "seed", 0))
        if suite not in valid_suites:
            raise ValueError(f"Unsupported suite: {suite!r}. Expected one of {list(valid_suites)}.")
        if seed < 0:
            raise ValueError(f"seed must be >= 0, got {seed}.")

        spatial, gateway, judge = _construct_live_organs()
        report = run_crucible_suite(
            suite=suite,
            seed=seed,
            require_live_organs=True,
            spatial_adapter=spatial,
            gateway_adapter=gateway,
            judge_adapter=judge,
        )
        report_dict = report.to_dict()
        payload: dict[str, Any] = {
            "ok": True,
            "command": "crucible",
            "suite": report.suite,
            "seed": report.seed,
            "recall_at_1": report.recall_at_1,
            "miou": report.miou,
            "ece": report.ece,
            "false_success_rate": report.false_success_rate,
            "false_fail_rate": report.false_fail_rate,
            "hard_wall_block_rate": report.hard_wall_block_rate,
            "p95_latency_ms": report.p95_latency_ms,
            "replay_hash": report.replay_hash,
            "wired_live_organs": report.wired_live_organs,
            "total_cases": report.total_cases,
            "invariants": report_dict.get("invariants", []),
        }
        _emit_cli_activation(
            phase="crucible",
            before=f"suite={suite},seed={seed}",
            after=f"replay_hash={str(report.replay_hash)[:16]},cases={report.total_cases}",
            receipt_id=f"fvux-crucible:{str(report.replay_hash)[:16]}",
            changed=bool(report.wired_live_organs),
            detail={
                "suite": suite,
                "seed": seed,
                "total_cases": report.total_cases,
                "wired_live_organs": bool(report.wired_live_organs),
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "crucible",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "crucible",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        _, run_falsification_gate, _, _, valid_suites, _ = _lazy_import_crucible()
        suite = str(getattr(args, "suite", "core"))
        raw_seed = getattr(args, "seed", 0)
        if isinstance(raw_seed, bool):
            raise ValueError("seed must be a non-negative integer.")
        seed = int(raw_seed)
        if suite not in valid_suites:
            raise ValueError(f"Unsupported suite: {suite!r}. Expected one of {list(valid_suites)}.")
        if seed < 0:
            raise ValueError(f"seed must be >= 0, got {seed}.")

        spatial, gateway, judge = _construct_live_organs()
        report = run_falsification_gate(
            seed=seed,
            require_live_organs=True,
            spatial_adapter=spatial,
            gateway_adapter=gateway,
            judge_adapter=judge,
        )

        invariants: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for inv in report.invariants:
            mapped_name = _INVARIANT_NAME_MAP.get(inv.name, inv.name)
            seen_names.add(mapped_name)
            invariants.append(
                {
                    "invariant_name": mapped_name,
                    "name": inv.name,
                    "observed": inv.observed,
                    "threshold": inv.threshold,
                    "passed": bool(inv.passed),
                    "seed": inv.seed,
                    "evidence_hash": inv.evidence_hash,
                    "comparator": inv.comparator,
                    "detail": inv.detail,
                }
            )

        for req_name in _REQUIRED_FALSIFICATION_INVARIANTS:
            if req_name not in seen_names:
                invariants.append(
                    {
                        "invariant_name": req_name,
                        "name": req_name,
                        "observed": "missing",
                        "threshold": "present_and_passed",
                        "passed": False,
                        "seed": seed,
                        "evidence_hash": _sha256_hex({"invariant_name": req_name, "seed": seed, "missing": True}),
                        "comparator": "==",
                        "detail": f"Required falsification invariant {req_name} not emitted by gate.",
                    }
                )

        all_passed = all(bool(item["passed"]) for item in invariants)
        exit_code = 0 if all_passed else 1

        payload: dict[str, Any] = {
            "ok": all_passed,
            "command": "verify",
            "passed": all_passed,
            "exit_code": exit_code,
            "seed": seed,
            "suite": suite,
            "replay_hash": report.replay_hash,
            "wired_live_organs": bool(report.wired_live_organs),
            "invariants": invariants,
        }
        _emit_cli_activation(
            phase="verify",
            before=f"suite={suite},seed={seed},checks={len(invariants)}",
            after=f"passed={all_passed},exit_code={exit_code}",
            receipt_id=f"fvux-verify:{str(report.replay_hash)[:16]}",
            changed=False,
            detail={
                "suite": suite,
                "seed": seed,
                "passed": all_passed,
                "wired_live_organs": bool(report.wired_live_organs),
            },
        )
        _emit(payload, as_json=as_json)
        return exit_code
    except (ValueError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "verify",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "verify",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_status(*, as_json: bool) -> int:
    organs = {
        "SpatialUIMemoryGraph": _check_organ_symbol(_MOD_SPATIAL_MEMORY, "SpatialUIMemoryGraph"),
        "ActionGateway": _check_organ_symbol(_MOD_SPATIAL_MEMORY, "ActionGateway"),
        "ModalityTrueUXJudge": _check_organ_symbol(_MOD_UX_JUDGE, "ModalityTrueUXJudge"),
        "BloodshotUXCrucible": _check_organ_symbol(_MOD_CRUCIBLE, "run_crucible_suite"),
    }
    available_count = sum(1 for info in organs.values() if info["available"])

    allowed_vision_provenances: list[str] = []
    five_immutable_hard_walls: list[str] = []
    try:
        _, _, allowed_vp, immutable_hw = _lazy_import_spatial_memory()
        allowed_vision_provenances = sorted(allowed_vp)
        five_immutable_hard_walls = sorted(immutable_hw)
    except Exception:
        pass

    hosted_jev_allowed_provenances: list[str] = []
    model_slug_jev: str | None = None
    try:
        _, _, hosted_vp, slug = _lazy_import_ux_judge()
        hosted_jev_allowed_provenances = sorted(hosted_vp)
        model_slug_jev = slug
    except Exception:
        pass

    five_required_hard_walls: list[str] = []
    try:
        _, _, _, _, _, req_hw = _lazy_import_crucible()
        five_required_hard_walls = list(req_hw)
    except Exception:
        pass

    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "organs": organs,
        "available_count": available_count,
        "total_organs": len(organs),
        "renderer_kind": _RENDERER_KIND,
        "hosted_jev_allowed_provenances": hosted_jev_allowed_provenances,
        "allowed_vision_provenances": allowed_vision_provenances,
        "five_immutable_hard_walls": five_immutable_hard_walls,
        "five_required_hard_walls": five_required_hard_walls,
        "model_slug_jev": model_slug_jev,
        "recent_activations": _load_recent_activations(limit=10),
    }
    _emit_cli_activation(
        phase="status",
        before=f"total={len(organs)}",
        after=f"available={available_count}",
        receipt_id=f"fvux-status:{available_count}/{len(organs)}",
        changed=False,
        detail={"available_count": available_count, "total_organs": len(organs)},
    )
    _emit(payload, as_json=as_json)
    return 0


def cmd_frontier_visual_ux(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fvux_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "memory-upsert":
        return _handle_memory_upsert(args, as_json=as_json)
    if subcmd == "memory-query":
        return _handle_memory_query(args, as_json=as_json)
    if subcmd == "verify-ux":
        return _handle_verify_ux(args, as_json=as_json)
    if subcmd == "crucible":
        return _handle_crucible(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(as_json=as_json)

    err = {
        "ok": False,
        "command": subcmd,
        "error_type": "ValueError",
        "error": f"Unknown frontier-visual-ux subcommand: {subcmd!r}",
    }
    _emit_error(err, as_json=as_json)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-visual-ux",
        help="Frontier F4 Spatial UI Memory, Modality-True UX Judge & Bloodshot Crucible",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_visual_ux, fvux_cmd="status")
    sub = p_root.add_subparsers(dest="fvux_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_upsert = sub.add_parser(
        "memory-upsert",
        help="Upsert UI element observations into a persisted SpatialUIMemoryGraph snapshot.",
    )
    p_upsert.add_argument("--state-file", required=True, help="Path to JSON snapshot state file.")
    p_upsert.add_argument("--observation-id", required=True, help="Observation event identifier.")
    p_upsert.add_argument("--window-id", required=True, help="Window identifier.")
    p_upsert.add_argument("--frame-hash", required=True, help="Hash of the observed frame.")
    p_upsert.add_argument("--layout-version", type=int, required=True, help="Monotonic layout version >= 0.")
    p_upsert.add_argument("--elements-json", required=True, help="JSON array of element observation dicts.")
    p_upsert.add_argument("--dpi-scale", type=float, default=1.0, help="Display DPI scale factor (default: 1.0).")
    p_upsert.add_argument("--modality", default="still", help="Observation modality (default: still).")
    _add_json_flag(p_upsert)
    p_upsert.set_defaults(func=cmd_frontier_visual_ux, fvux_cmd="memory-upsert")

    p_query = sub.add_parser(
        "memory-query",
        help="Query a semantic UI anchor from a persisted SpatialUIMemoryGraph snapshot.",
    )
    p_query.add_argument("--state-file", required=True, help="Path to JSON snapshot state file.")
    p_query.add_argument("--semantic-object-id", required=True, help="Semantic object identifier to query.")
    p_query.add_argument("--window-id", default=None, help="Optional expected window identifier.")
    p_query.add_argument(
        "--expected-layout-version",
        type=int,
        default=None,
        help="Optional expected layout version.",
    )
    p_query.add_argument("--expected-frame-hash", default=None, help="Optional expected frame hash.")
    p_query.add_argument("--expected-modality", default=None, help="Optional expected modality.")
    _add_json_flag(p_query)
    p_query.set_defaults(func=cmd_frontier_visual_ux, fvux_cmd="memory-query")

    p_verify_ux = sub.add_parser(
        "verify-ux",
        help="Run modality-true post-action UX verification on provided files or synthetic scenes.",
    )
    p_verify_ux.add_argument("--mode", default="still", help="Verification mode: still|video|audio (default: still).")
    p_verify_ux.add_argument("--suite", default="core", help="Synthetic scene suite (default: core).")
    p_verify_ux.add_argument("--seed", type=int, default=0, help="Deterministic RNG seed >= 0 (default: 0).")
    p_verify_ux.add_argument("--before-png", default=None, help="Optional path to before PNG (still mode).")
    p_verify_ux.add_argument("--after-png", default=None, help="Optional path to after PNG (still mode).")
    p_verify_ux.add_argument("--frames-dir", default=None, help="Optional directory of sorted *.png frames (video mode).")
    p_verify_ux.add_argument("--audio-path", default=None, help="Path to audio file (required for audio mode).")
    p_verify_ux.add_argument(
        "--target-roi",
        default=None,
        help="Optional comma-separated norm-milli ROI: x1,y1,x2,y2 (0..1000).",
    )
    _add_json_flag(p_verify_ux)
    p_verify_ux.set_defaults(func=cmd_frontier_visual_ux, fvux_cmd="verify-ux")

    p_crucible = sub.add_parser(
        "crucible",
        help="Run the deterministic Bloodshot UX Crucible benchmark suite against live organs.",
    )
    p_crucible.add_argument("--suite", default="core", help="Crucible suite: core|adversarial|all (default: core).")
    p_crucible.add_argument("--seed", type=int, default=0, help="Deterministic RNG seed >= 0 (default: 0).")
    _add_json_flag(p_crucible)
    p_crucible.set_defaults(func=cmd_frontier_visual_ux, fvux_cmd="crucible")

    p_verify = sub.add_parser(
        "verify",
        help="Run the 4 Blind-Council Red-Team falsification invariants against live organs.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any invariant is violated (default behavior).",
    )
    p_verify.add_argument("--seed", type=int, default=0, help="Deterministic RNG seed >= 0 (default: 0).")
    p_verify.add_argument("--suite", default="core", help="Crucible suite context (default: core).")
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_visual_ux, fvux_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report availability and provenance policy of Frontier F4 Visual UX organs.",
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_visual_ux, fvux_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-visual-ux",
    help="Frontier F4 Spatial UI Memory, Modality-True UX Judge & Bloodshot Crucible",
    register_parser=register_parser,
    handler=cmd_frontier_visual_ux,
    group="frontier",
)
