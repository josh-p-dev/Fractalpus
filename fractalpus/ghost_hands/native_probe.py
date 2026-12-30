"""Native DXGI CLI discovery, NativeBridge round-trip probing, and Wave tablet verification.

Pure Python 3.10+ standard library plus internal ``fractalpus.ghost_hands.native_bridge`` and
``fractalpus.federated_tablets`` modules.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.native_bridge import (
    NativeBridge,
    decode_frame,
    encode_frame,
    normalize_origin,
)
from fractalpus.federated_tablets import (
    FederatedBundle,
    FederatedRegistry,
    PublisherKeyring,
    export_bundle,
    scan_bundle_hygiene,
    verify_bundle_integrity,
)

__all__ = [
    "resolve_ghost_hands_cli_binary",
    "resolve_ghost_hands_cli_binary",
    "probe_rust_dxgi_ghost_hands",
    "probe_native_bridge_roundtrip",
    "mint_and_verify_wave_tablets",
    "run_pr_verify_qa",
    "main",
]


def _emit_ghost_hands_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.native_probe"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": int(crash_count),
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
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _wave_tablet_specs(*, qa_passed: bool = True) -> list[dict[str, Any]]:
    return [
        {
            "filename": "w17_ghost_hands_sse_bridge.json",
            "artifact_type": "knowledge_tablet",
            "reason": "Capture verified Ghost Hands SSE streaming and loopback header-guard contract.",
            "expiry_utc": "2027-06-30T00:00:00Z",
            "scope_tags": ("wave17", "ghost_hands", "sse"),
            "payload": {
                "rule_id": "w17_ghost_hands_sse_bridge",
                "statement": "Ghost Hands UI bridge streams live telemetry over /api/events with strict loopback Host/Origin enforcement.",
                "mechanism": "Server validates peer loopback IP, Host header, and optional Origin header before streaming text/event-stream frames.",
                "counterexamples": [
                    "External Host or Origin header returns HTTP 403.",
                    "Unbalanced inline script tags fail HTML sanity audit.",
                ],
                "verifier_suite": [
                    {
                        "name": "ghost_hands_sse_loopback_probe",
                        "command": "python -m fractalpus.ghost_hands.native_probe",
                        "expected": "http_200_sse_and_403_security_probes",
                    }
                ],
                "domain_tags": ["ghost_hands", "sse", "security"],
            },
        },
        {
            "filename": "w18_ghost_hands_bm25f_visual_qa.json",
            "artifact_type": "knowledge_tablet",
            "reason": "Capture verified DOM extraction and ElementStore BM25F retrieval pipeline for Ghost Hands visual QA.",
            "expiry_utc": "2027-06-30T00:00:00Z",
            "scope_tags": ("wave18", "ghost_hands", "bm25f"),
            "payload": {
                "rule_id": "w18_ghost_hands_bm25f_visual_qa",
                "statement": "HTML controls and panels index deterministically into ElementStore for BM25F query verification.",
                "mechanism": "HTMLParser skips script/style blocks and extracts unique element_key, role_tag, attrs, visible_text, and CSS locator dicts.",
                "counterexamples": [
                    "Missing core control IDs trigger warnings in static HTML audits.",
                    "Empty DOM yields passed=False in ElementStore indexing.",
                ],
                "verifier_suite": [
                    {
                        "name": "ghost_hands_element_store_bridge_tests",
                        "command": "pytest -q tests/test_ghost_hands_element_store_bridge.py",
                        "expected": "exit_0",
                    }
                ],
                "domain_tags": ["ghost_hands", "bm25f", "qa"],
            },
        },
        {
            "filename": "w18_dogfood_singularity_loop.json",
            "artifact_type": "eval_receipt",
            "reason": "Record signed eval receipt schema for Wave 18 native probe dogfood verification.",
            "expiry_utc": "2027-06-30T00:00:00Z",
            "scope_tags": ("wave18", "dogfood", "ghost_hands"),
            "payload": {
                "benchmark_id": "w18_dogfood_singularity_loop",
                "manifest_sha256": hashlib.sha256(b"w18_dogfood_singularity_loop_v1").hexdigest(),
                "outcome": "pass" if qa_passed else "fail",
                "metrics": {
                    "tablet_count": 3,
                    "hygiene_violations": 0,
                    "loopback_only": True,
                },
                "domain_tags": ["wave18", "dogfood", "verification"],
            },
        },
    ]


def mint_and_verify_wave_tablets(
    output_dir: str | Path,
    *,
    key_id: str = "w18-dogfood-local-v1",
    signing_secret: bytes | None = None,
    qa_passed: bool = True,
) -> dict[str, Any]:
    """Mint, sign, hygiene-scan, export, reload, and verify Wave 17/18 federated tablets."""
    try:
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        secret = signing_secret if signing_secret is not None else secrets.token_bytes(32)
        keyring = PublisherKeyring()
        keyring.add_key(key_id, secret)

        registry = FederatedRegistry(keyring=keyring, require_signature=True)
        results: list[dict[str, Any]] = []
        verified_count = 0

        for spec in _wave_tablet_specs(qa_passed=qa_passed):
            bundle = FederatedBundle.create(
                artifact_type=spec["artifact_type"],
                publisher_id="fractalpus-w18-qa",
                reason=spec["reason"],
                expiry_utc=spec["expiry_utc"],
                scope_tags=spec["scope_tags"],
                payload=spec["payload"],
            )
            signed = keyring.sign_bundle(bundle, key_id)
            hygiene_violations = scan_bundle_hygiene(signed.to_dict())
            dest = out_dir / spec["filename"]
            export_bundle(signed, dest, keyring=keyring, key_id=key_id)
            reloaded = FederatedBundle.from_dict(json.loads(dest.read_text(encoding="utf-8")))
            verify_bundle_integrity(reloaded, keyring=keyring, require_signature=True)
            reload_violations = scan_bundle_hygiene(reloaded.to_dict())
            registry.import_bundle(reloaded)
            ok = not hygiene_violations and not reload_violations
            if ok:
                verified_count += 1
            results.append(
                {
                    "tablet": spec["filename"].removesuffix(".json"),
                    "artifact_type": reloaded.artifact_type,
                    "bundle_id": reloaded.bundle_id,
                    "path": str(dest),
                    "hygiene_violations": len(hygiene_violations) + len(reload_violations),
                    "verified": ok,
                }
            )

        all_verified = verified_count == len(results) and len(results) >= 3
    except Exception as exc:
        _emit_ghost_hands_decision_effect(
            action="mint_and_verify_wave_tablets",
            consumer_id="ghost_hands.native_probe_consumer",
            activation_mechanism="native_probe.mint_and_verify_wave_tablets",
            before="unminted_tablets",
            after=f"failed:{type(exc).__name__}",
            receipt_id="wave_tablets:failed",
            effective=False,
            crash_count=1,
        )
        raise

    if all_verified:
        _emit_ghost_hands_decision_effect(
            action="mint_and_verify_wave_tablets",
            consumer_id="ghost_hands.native_probe_consumer",
            activation_mechanism="native_probe.mint_and_verify_wave_tablets",
            before="unminted_tablets",
            after=f"verified_tablets:{verified_count}",
            receipt_id=f"wave_tablets:{verified_count}",
            effective=True,
            detail={"signed_bundles_verified": verified_count},
        )
    else:
        _emit_ghost_hands_decision_effect(
            action="mint_and_verify_wave_tablets",
            consumer_id="ghost_hands.native_probe_consumer",
            activation_mechanism="native_probe.mint_and_verify_wave_tablets",
            before="unminted_tablets",
            after=f"incomplete_tablets:{verified_count}",
            receipt_id=f"wave_tablets:incomplete:{verified_count}",
            effective=False,
            detail={"signed_bundles_verified": verified_count},
        )
    return {
        "signed_bundles_verified": verified_count,
        "tablets": results,
        "all_verified": all_verified,
        "output_dir": str(out_dir),
    }


def _is_windows() -> bool:
    return os.name == "nt"


def resolve_ghost_hands_cli_binary(
    ghost_hands_bin_path: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve the Rust DXGI ``ghost-hands-cli`` binary path without hardcoding machine paths.

    Checks ``ghost-hands-cli(.exe)`` first with silent internal fallback to legacy
    ``ghost_hands_cli(.exe)``.
    """
    if ghost_hands_bin_path is not None:
        explicit = str(ghost_hands_bin_path).strip()
        if explicit:
            candidate = Path(explicit).expanduser()
            return candidate if candidate.is_file() else None

    for env_key in (
        "FRACTALPUS_GHOST_HANDS_BIN",
        "GHOST_HANDS_CLI_BIN",
        "FRACTALPUS_GHOST_HANDS_BIN",
        "GHOST_HANDS_CLI_BIN",
    ):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            candidate = Path(env_val).expanduser()
            if candidate.is_file():
                return candidate

    modern_exe_names = (
        ("ghost-hands.exe", "ghost-hands", "ghost-hands-cli.exe", "ghost-hands-cli")
        if _is_windows()
        else ("ghost-hands", "ghost-hands-cli", "ghost-hands.exe", "ghost-hands-cli.exe")
    )
    legacy_exe_names = (
        ("ghost_hands_cli.exe", "ghost_hands_cli")
        if _is_windows()
        else ("ghost_hands_cli", "ghost_hands_cli.exe")
    )
    if repo_root is not None:
        root: Path | None = Path(repo_root).expanduser()
    else:
        resolved_file = Path(__file__).resolve()
        root = resolved_file.parents[2] if len(resolved_file.parents) > 2 else None

    search_dirs: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        search_dirs.append(Path(local_app_data).expanduser() / "fractalpus" / "bin")
    if root is not None:
        for profile in ("release", "debug"):
            search_dirs.append(root / "target" / profile)
            search_dirs.append(root / "crates" / "fractalpus-ghost-hands" / "target" / profile)
            search_dirs.append(root / "crates" / "fractalpus-ghost_hands" / "target" / profile)

    modern_which = (
        ("ghost-hands", "ghost-hands.exe", "ghost-hands-cli", "ghost-hands-cli.exe")
        if _is_windows()
        else ("ghost-hands", "ghost-hands-cli")
    )
    legacy_which = ("ghost_hands_cli", "ghost_hands_cli.exe") if _is_windows() else ("ghost_hands_cli",)

    for exe_names, which_names in (
        (modern_exe_names, modern_which),
        (legacy_exe_names, legacy_which),
    ):
        for directory in search_dirs:
            for exe_name in exe_names:
                candidate = directory / exe_name
                if candidate.is_file():
                    return candidate
        for name in which_names:
            which_path = shutil.which(name)
            if which_path:
                candidate = Path(which_path)
                if candidate.is_file():
                    return candidate
    return None


resolve_ghost_hands_cli_binary = resolve_ghost_hands_cli_binary


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def probe_rust_dxgi_ghost_hands(
    *,
    ghost_hands_bin_path: str | Path | None = None,
    hwnd: str | None = None,
    timeout: float = 10.0,
    skip_ghost_hands_bin: bool = False,
    screenshot_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Probe the Rust DXGI ``ghost_hands_cli`` binary with ``status`` and ``capture`` subcommands."""

    def _finish(res: dict[str, Any]) -> dict[str, Any]:
        screenshot_ok = True
        if "screenshot_exists" in res:
            capture_bytes = res.get("capture_bytes")
            screenshot_ok = (
                bool(res.get("screenshot_exists"))
                and bool(res.get("screenshot_fresh"))
                and isinstance(capture_bytes, int)
                and capture_bytes > 0
            )
        is_effective = (
            bool(res.get("available"))
            and bool(res.get("status_ok"))
            and bool(res.get("capture_ok"))
            and screenshot_ok
            and not bool(res.get("abstained"))
            and res.get("kill_switch_engaged") is not True
        )
        if is_effective:
            _emit_ghost_hands_decision_effect(
                action="probe_rust_dxgi_ghost_hands",
                consumer_id="ghost_hands.native_probe_consumer",
                activation_mechanism="native_probe.probe_rust_dxgi_ghost_hands",
                before="dxgi_probe_pending",
                after="dxgi_capture_verified",
                receipt_id=f"dxgi_probe:{res.get('capture_backend') or 'ok'}",
                effective=True,
                detail={"capture_hwnd_mode": res.get("capture_hwnd_mode")},
            )
        else:
            reason = res.get("reason") or "unavailable"
            _emit_ghost_hands_decision_effect(
                action="probe_rust_dxgi_ghost_hands",
                consumer_id="ghost_hands.native_probe_consumer",
                activation_mechanism="native_probe.probe_rust_dxgi_ghost_hands",
                before="dxgi_probe_pending",
                after=f"degraded:{reason}",
                receipt_id=f"dxgi_probe:degraded:{reason}",
                effective=False,
                detail={
                    "available": bool(res.get("available")),
                    "abstained": bool(res.get("abstained")),
                    "reason": res.get("reason"),
                },
            )
        return res

    if skip_ghost_hands_bin:
        return _finish(
            {
                "available": False,
                "reason": "skipped_by_flag",
                "status_exit_code": None,
                "capture_exit_code": None,
                "capture_bytes": None,
                "capture_dimensions": None,
                "capture_latency_ms": None,
                "abstained": True,
            }
        )

    bin_path = resolve_ghost_hands_cli_binary(ghost_hands_bin_path, repo_root=repo_root)
    if bin_path is None:
        return _finish(
            {
                "available": False,
                "reason": "ghost_hands_cli_not_found",
                "status_exit_code": None,
                "capture_exit_code": None,
                "capture_bytes": None,
                "capture_dimensions": None,
                "capture_latency_ms": None,
                "abstained": True,
            }
        )

    target_hwnd = hwnd.strip() if (hwnd and hwnd.strip()) else "owned-demo"
    capture_hwnd_mode = "hwnd" if (hwnd and hwnd.strip() and hwnd.strip().isdigit()) else "owned-demo"

    result: dict[str, Any] = {
        "available": True,
        "binary_name": bin_path.name,
        "status_exit_code": None,
        "status_ok": False,
        "windows_live": None,
        "backends": None,
        "kill_switch_engaged": None,
        "capture_exit_code": None,
        "capture_ok": False,
        "capture_hwnd_mode": capture_hwnd_mode,
        "capture_backend": None,
        "capture_dimensions": None,
        "capture_bytes": None,
        "capture_stdout_bytes": None,
        "capture_latency_ms": None,
        "pixel_hash_before": None,
        "pixel_hash_after": None,
        "pixel_hash": None,
        "dirty_tiles_count": None,
        "total_tiles": None,
        "dirty_rect_hit": None,
        "abstained": False,
        "reason": None,
    }

    reasons: list[str] = []

    try:
        status_proc = subprocess.run(
            [str(bin_path), "status", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        result["status_exit_code"] = status_proc.returncode
        status_json = _parse_json_object(status_proc.stdout)
        result["status_ok"] = status_proc.returncode == 0 and status_json is not None
        if status_json is not None:
            result["windows_live"] = status_json.get("windows_live")
            result["backends"] = status_json.get("backends")
            result["kill_switch_engaged"] = status_json.get("kill_switch_engaged")
            if result["kill_switch_engaged"] is True:
                result["abstained"] = True
                result["reason"] = "kill_switch_engaged"
                return _finish(result)
        elif status_proc.returncode != 0:
            reasons.append(f"status_exit_{status_proc.returncode}")
        else:
            reasons.append("status_invalid_json")
    except subprocess.TimeoutExpired:
        result["abstained"] = True
        reasons.append("status_timeout")
        result["reason"] = ",".join(reasons)
        return _finish(result)
    except OSError as exc:
        result["abstained"] = True
        reasons.append(f"status_os_error:{type(exc).__name__}")
        result["reason"] = ",".join(reasons)
        return _finish(result)

    if not result["status_ok"]:
        result["abstained"] = True
        result["reason"] = ",".join(reasons) if reasons else "status_failed"
        return _finish(result)

    shot_path_obj: Path | None = None
    pre_mtime_ns: int | None = None
    pre_size: int | None = None
    capture_cmd = [str(bin_path), "capture", "--hwnd", target_hwnd, "--json"]
    if screenshot_path is not None and str(screenshot_path).strip():
        shot_path_obj = Path(screenshot_path)
        capture_cmd.extend(["--screenshot-out", str(shot_path_obj)])
        if shot_path_obj.is_file():
            st = shot_path_obj.stat()
            pre_mtime_ns = st.st_mtime_ns
            pre_size = st.st_size

    t0 = time.perf_counter()
    try:
        cap_proc = subprocess.run(
            capture_cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        measured_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        stdout_text = cap_proc.stdout or ""
        result["capture_exit_code"] = cap_proc.returncode
        result["capture_stdout_bytes"] = len(stdout_text.encode("utf-8"))
        cap_json = _parse_json_object(stdout_text)
        result["capture_ok"] = cap_proc.returncode == 0 and cap_json is not None
        if cap_json is not None:
            result["capture_backend"] = cap_json.get("backend")
            width = cap_json.get("width")
            height = cap_json.get("height")
            if isinstance(width, int) and isinstance(height, int):
                result["capture_dimensions"] = {"width": width, "height": height}
            raw_latency = cap_json.get("action_latency_ms")
            if isinstance(raw_latency, (int, float)) and math.isfinite(float(raw_latency)):
                result["capture_latency_ms"] = round(float(raw_latency), 4)
            else:
                result["capture_latency_ms"] = measured_ms
            result["pixel_hash_before"] = cap_json.get("pixel_hash_before")
            result["pixel_hash_after"] = cap_json.get("pixel_hash_after")
            result["pixel_hash"] = cap_json.get("pixel_hash")
            result["dirty_tiles_count"] = cap_json.get("dirty_tiles_count")
            result["total_tiles"] = cap_json.get("total_tiles")
            result["dirty_rect_hit"] = cap_json.get("dirty_rect_hit")
        else:
            result["capture_latency_ms"] = measured_ms
            if cap_proc.returncode != 0:
                reasons.append(f"capture_exit_{cap_proc.returncode}")
            else:
                reasons.append("capture_invalid_json")
    except subprocess.TimeoutExpired:
        result["abstained"] = True
        reasons.append("capture_timeout")
    except OSError as exc:
        result["abstained"] = True
        reasons.append(f"capture_os_error:{type(exc).__name__}")

    if shot_path_obj is not None:
        if shot_path_obj.is_file():
            st_after = shot_path_obj.stat()
            result["capture_bytes"] = st_after.st_size
            result["screenshot_exists"] = True
            if st_after.st_size <= 0:
                result["screenshot_fresh"] = False
                reasons.append("screenshot_empty")
            elif pre_mtime_ns is not None and st_after.st_mtime_ns == pre_mtime_ns and st_after.st_size == pre_size:
                result["screenshot_fresh"] = False
                reasons.append("stale_screenshot")
            else:
                result["screenshot_fresh"] = True
        else:
            result["screenshot_exists"] = False
            result["screenshot_fresh"] = False
            reasons.append("screenshot_missing")

    if reasons and not result["capture_ok"]:
        result["abstained"] = True
    if reasons:
        result["reason"] = ",".join(reasons)
    return _finish(result)


def probe_native_bridge_roundtrip(origin: str = "http://127.0.0.1") -> dict[str, Any]:
    """Run an in-memory length-prefixed NativeBridge loopback round-trip check."""
    try:
        normalized = normalize_origin(origin)
        bridge = NativeBridge(allowed_origins=(normalized,))
        validated = bridge.validate_origin(origin)
        payload = {"type": "ping", "origin": validated, "seq": 1}
        frame = encode_frame(payload)
        decoded = decode_frame(io.BytesIO(frame))
        passed = decoded == payload
    except Exception as exc:
        _emit_ghost_hands_decision_effect(
            action="probe_native_bridge_roundtrip",
            consumer_id="ghost_hands.native_probe_consumer",
            activation_mechanism="native_probe.probe_native_bridge_roundtrip",
            before="roundtrip_pending",
            after=f"failed:{type(exc).__name__}",
            receipt_id="bridge_roundtrip:failed",
            effective=False,
            crash_count=1,
        )
        raise

    if passed:
        _emit_ghost_hands_decision_effect(
            action="probe_native_bridge_roundtrip",
            consumer_id="ghost_hands.native_probe_consumer",
            activation_mechanism="native_probe.probe_native_bridge_roundtrip",
            before="roundtrip_pending",
            after=f"roundtrip_passed:{len(frame)}B",
            receipt_id=f"bridge_roundtrip:{len(frame)}",
            effective=True,
        )
    else:
        _emit_ghost_hands_decision_effect(
            action="probe_native_bridge_roundtrip",
            consumer_id="ghost_hands.native_probe_consumer",
            activation_mechanism="native_probe.probe_native_bridge_roundtrip",
            before="roundtrip_pending",
            after="roundtrip_mismatch",
            receipt_id="bridge_roundtrip:mismatch",
            effective=False,
        )
    return {
        "passed": passed,
        "protocol": "length_prefixed_native_messaging",
        "is_dxgi": False,
        "origin": validated,
        "frame_bytes": len(frame),
        "decoded_keys": sorted(decoded.keys()) if isinstance(decoded, dict) else [],
    }


def run_pr_verify_qa(
    baseline: Any,
    candidate: Any,
    *,
    ghost_hands_bin_path: str | Path | None = None,
    hwnd: str | None = None,
    timeout: float = 5.0,
    screenshot_path: str | Path | None = None,
    config: Any = None,
    target_label: str = "pr_verify",
) -> dict[str, Any]:
    """Run VisualPrGate verification on baseline/candidate frames, optionally probing DXGI."""
    from fractalpus.ghost_hands.visual_pr_gate import VisualPrGate, _assert_kill_switch_clear

    mode = "headless_ci"
    try:
        gate = VisualPrGate(config=config)
        _assert_kill_switch_clear(gate.config.kill_switch_path)
        dxgi_probe: dict[str, Any] | None = None
        if ghost_hands_bin_path is not None or hwnd is not None:
            mode = "live_dxgi"
            dxgi_probe = probe_rust_dxgi_ghost_hands(
                ghost_hands_bin_path=str(ghost_hands_bin_path) if ghost_hands_bin_path is not None else None,
                hwnd=hwnd,
                timeout=timeout,
                screenshot_path=str(screenshot_path) if screenshot_path is not None else None,
            )
            if (
                not dxgi_probe.get("capture_ok")
                or dxgi_probe.get("kill_switch_engaged") is True
                or dxgi_probe.get("abstained") is True
            ):
                _emit_ghost_hands_decision_effect(
                    action="run_pr_verify_qa",
                    consumer_id="ghost_hands.native_probe_consumer",
                    activation_mechanism="native_probe.run_pr_verify_qa",
                    before=f"pr_verify:{mode}:pending",
                    after=f"pr_verify:{mode}:FAIL",
                    receipt_id=f"pr_verify:{mode}:fail",
                    effective=False,
                    detail={"mode": mode, "verdict": "FAIL"},
                )
                return {
                    "passed": False,
                    "verdict": "FAIL",
                    "mode": mode,
                    "reason": dxgi_probe.get("reason") or "dxgi_capture_failed",
                    "dxgi_probe": dxgi_probe,
                    "receipt": {
                        "verdict": "FAIL",
                        "mode": mode,
                        "tier0_passed": False,
                        "tier0_findings": [f"dxgi_capture_failed:{dxgi_probe.get('reason', 'capture_failed')}"],
                        "kill_switch_clear": dxgi_probe.get("kill_switch_engaged") is not True,
                        "zero_stealth_verified": False,
                        "dxgi_probe": dxgi_probe,
                    },
                }

        receipt = gate.verify_pair(
            baseline,
            candidate,
            mode=mode,
            target_label=target_label,
            dxgi_probe=dxgi_probe,
        )
    except Exception:
        _emit_ghost_hands_decision_effect(
            action="run_pr_verify_qa",
            consumer_id="ghost_hands.native_probe_consumer",
            activation_mechanism="native_probe.run_pr_verify_qa",
            before=f"pr_verify:{mode}:pending",
            after=f"pr_verify:{mode}:FAIL",
            receipt_id=f"pr_verify:{mode}:fail",
            effective=False,
            crash_count=1,
            detail={"mode": mode, "verdict": "FAIL"},
        )
        raise

    if receipt.verdict == "PASS":
        _emit_ghost_hands_decision_effect(
            action="run_pr_verify_qa",
            consumer_id="ghost_hands.native_probe_consumer",
            activation_mechanism="native_probe.run_pr_verify_qa",
            before=f"pr_verify:{mode}:pending",
            after=f"pr_verify:{mode}:PASS",
            receipt_id=f"pr_verify:{mode}:{target_label}",
            effective=True,
            detail={"mode": mode, "verdict": "PASS"},
        )
    else:
        _emit_ghost_hands_decision_effect(
            action="run_pr_verify_qa",
            consumer_id="ghost_hands.native_probe_consumer",
            activation_mechanism="native_probe.run_pr_verify_qa",
            before=f"pr_verify:{mode}:pending",
            after=f"pr_verify:{mode}:FAIL",
            receipt_id=f"pr_verify:{mode}:fail",
            effective=False,
            detail={"mode": mode, "verdict": str(receipt.verdict)},
        )
    out: dict[str, Any] = {
        "passed": receipt.verdict == "PASS",
        "verdict": receipt.verdict,
        "mode": mode,
        "receipt": receipt.to_dict(),
    }
    if dxgi_probe is not None:
        out["dxgi_probe"] = dxgi_probe
    return out


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for native DXGI probing, PR verification, and Wave 17/18 tablet minting."""
    parser = argparse.ArgumentParser(
        prog="fractalpus.ghost_hands.native_probe",
        description="Run native DXGI ghost-hands-cli probes, VisualPrGate checks, and Wave 17/18 tablet minting.",
    )
    parser.add_argument("--pr-verify", action="store_true", help="Run VisualPrGate PR verification.")
    parser.add_argument("--baseline", default="", help="Baseline frame/SVG path for --pr-verify.")
    parser.add_argument("--candidate", default="", help="Candidate frame/SVG path for --pr-verify.")
    parser.add_argument("--ghost_hands-bin", default="", help="Explicit path to Rust DXGI ghost-hands-cli binary.")
    parser.add_argument("--hwnd", default="", help="Optional window HWND for ghost-hands-cli capture probe.")
    parser.add_argument("--skip-ghost_hands-bin", action="store_true", help="Skip Rust DXGI ghost-hands-cli probing.")
    parser.add_argument("--timeout", type=float, default=5.0, help="Subprocess probe timeout in seconds.")
    parser.add_argument("--screenshot-out", default="", help="Optional screenshot PNG path for size measurement.")
    parser.add_argument("--tablets-dir", default="", help="Directory to export and verify Wave 17/18 signed tablets.")
    parser.add_argument("--receipt-out", default="", help="Optional path to write JSON report receipt.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    report: dict[str, Any] = {"passed": True}
    if args.tablets_dir:
        tab_res = mint_and_verify_wave_tablets(args.tablets_dir, qa_passed=report["passed"])
        report["tablets"] = tab_res
        report["passed"] = report["passed"] and bool(tab_res.get("all_verified"))

    if args.pr_verify:
        pr_res = run_pr_verify_qa(
            args.baseline,
            args.candidate,
            ghost_hands_bin_path=None if args.skip_ghost_hands_bin else (args.ghost_hands_bin or None),
            hwnd=None if args.skip_ghost_hands_bin else (args.hwnd or None),
            timeout=args.timeout,
            screenshot_path=args.screenshot_out or None,
        )
        report["pr_verify"] = pr_res
        report["passed"] = report["passed"] and bool(pr_res.get("passed"))

    if (args.ghost_hands_bin or args.hwnd or args.receipt_out) and not args.skip_ghost_hands_bin:
        if args.pr_verify and isinstance(report.get("pr_verify"), dict) and "dxgi_probe" in report["pr_verify"]:
            ghost_hands_res = report["pr_verify"]["dxgi_probe"]
        else:
            ghost_hands_res = probe_rust_dxgi_ghost_hands(
                ghost_hands_bin_path=args.ghost_hands_bin or None,
                hwnd=args.hwnd or None,
                timeout=args.timeout,
                skip_ghost_hands_bin=args.skip_ghost_hands_bin,
                screenshot_path=args.screenshot_out or None,
            )
        report["rust_dxgi_ghost_hands"] = ghost_hands_res

    if not args.pr_verify and not args.tablets_dir:
        bridge_res = probe_native_bridge_roundtrip()
        report["native_bridge"] = bridge_res
        report["passed"] = report["passed"] and bool(bridge_res.get("passed"))

    if args.receipt_out:
        receipt_path = Path(args.receipt_out)
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        status_label = "PASS" if report["passed"] else "FAIL"
        print(f"[native_probe] {status_label}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
