"""Ghost Hands dogfood fixture registry and MSIX/reparse-stub safety guards."""

from __future__ import annotations

import copy
import ctypes
import hashlib
import os
from pathlib import Path
import sys
from typing import Any

from fractalpus.ghost_hands.dogfood_fixtures.tk_form_grid import build_default_state
from fractalpus.ghost_hands.dogfood_fixtures.win32_modal_bleed import build_modal_bleed_spec
from fractalpus.ghost_hands.dogfood_fixtures.zero_uia_canvas import (
    DEFAULT_TARGETS,
    hit_test_target,
)

BANNED_MSIX_STUBS: frozenset[str] = frozenset({"mspaint.exe", "notepad.exe", "calc.exe"})
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF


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
    organ_id = "fractalpus.ghost_hands.dogfood_fixtures"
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


def _default_charmap_exe() -> str:
    if sys.platform == "win32":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        candidate = os.path.join(system_root, "System32", "charmap.exe")
        if os.path.exists(candidate):
            return candidate
    return "charmap.exe"


def _exe_path_digest(exe_path: str) -> str:
    return hashlib.sha256(str(exe_path).encode("utf-8", errors="replace")).hexdigest()[:12]


def _classify_msix_or_reparse_stub(exe_path: str) -> tuple[bool, str, str]:
    """Return (is_blocked, reason_code, message) for an executable path."""
    if not exe_path:
        return True, "empty_path", "Empty executable path"

    normalized = str(exe_path).strip()
    posix_normalized = normalized.replace("\\", "/")
    basename = posix_normalized.rsplit("/", 1)[-1].lower()
    if basename in BANNED_MSIX_STUBS:
        return True, "banned_msix_stub", f"Banned MSIX stub executable: {basename}"

    lower_path = posix_normalized.lower()
    if "/windowsapps/" in lower_path:
        return (
            True,
            "windowsapps_dir",
            f"Executable resides in WindowsApps MSIX directory (sha256:{_exe_path_digest(normalized)})",
        )

    if sys.platform == "win32" and os.path.exists(normalized):
        try:
            attrs = ctypes.windll.kernel32.GetFileAttributesW(normalized)
            if attrs != _INVALID_FILE_ATTRIBUTES and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
                return (
                    True,
                    "reparse_point",
                    f"Executable is a reparse point / app execution alias (sha256:{_exe_path_digest(normalized)})",
                )
        except (OSError, AttributeError, ValueError):
            pass

    return False, "", ""


def is_msix_or_reparse_stub(exe_path: str) -> tuple[bool, str]:
    """Return (is_blocked, reason) if exe_path is a banned MSIX stub or reparse point."""
    blocked, _reason_code, reason = _classify_msix_or_reparse_stub(exe_path)
    return blocked, reason


def assert_safe_non_msix(exe_path: str) -> None:
    """Raise ValueError if exe_path is a banned MSIX stub or reparse point."""
    blocked, reason_code, reason = _classify_msix_or_reparse_stub(exe_path)
    if blocked:
        _emit_ghost_hands_decision_effect(
            action="assert_safe_non_msix",
            consumer_id="ghost_hands.dogfood_native_gui_consumer",
            activation_mechanism="dogfood_fixtures.assert_safe_non_msix",
            before="exe_unverified",
            after="blocked:msix_or_reparse",
            receipt_id="assert_safe_non_msix:blocked",
            effective=False,
            detail={
                "reason_code": reason_code,
                "exe_sha256": _exe_path_digest(exe_path),
            },
        )
        raise ValueError(reason)
    _emit_ghost_hands_decision_effect(
        action="assert_safe_non_msix",
        consumer_id="ghost_hands.dogfood_native_gui_consumer",
        activation_mechanism="dogfood_fixtures.assert_safe_non_msix",
        before="exe_unverified",
        after="allowed:non_msix",
        receipt_id="assert_safe_non_msix:allowed",
        effective=True,
        detail={"exe_basename": str(exe_path).replace("\\", "/").rsplit("/", 1)[-1]},
    )


FIXTURE_SPECS: dict[str, dict[str, Any]] = {
    "charmap": {
        "executable": _default_charmap_exe(),
        "module": None,
        "args": [],
        "description": "Classic Win32 Character Map utility (non-MSIX System32 binary).",
        "uia_profile": "win32_classic",
    },
    "tk_form_grid": {
        "executable": sys.executable,
        "module": "fractalpus.ghost_hands.dogfood_fixtures.tk_form_grid",
        "args": ["-m", "fractalpus.ghost_hands.dogfood_fixtures.tk_form_grid"],
        "description": "Classic tkinter multi-field form with context menu and event recording.",
        "uia_profile": "tk_form",
    },
    "zero_uia_canvas": {
        "executable": sys.executable,
        "module": "fractalpus.ghost_hands.dogfood_fixtures.zero_uia_canvas",
        "args": ["-m", "fractalpus.ghost_hands.dogfood_fixtures.zero_uia_canvas"],
        "description": "Zero-UIA single tkinter.Canvas with colored targets and ground-truth oracle.",
        "uia_profile": "zero_uia",
    },
    "win32_modal_bleed": {
        "executable": sys.executable,
        "module": "fractalpus.ghost_hands.dogfood_fixtures.win32_modal_bleed",
        "args": ["-m", "fractalpus.ghost_hands.dogfood_fixtures.win32_modal_bleed"],
        "description": "Dual concurrent tkinter windows and optional Win32 modal dialog bleed canary.",
        "uia_profile": "dual_modal",
    },
}


def resolve_fixture_contract(name: str, *, mode: str = "dual") -> dict[str, Any]:
    """Resolve and enrich the named dogfood fixture contract using sibling builders."""
    if name not in FIXTURE_SPECS:
        _emit_ghost_hands_decision_effect(
            action="resolve_fixture_contract",
            consumer_id="ghost_hands.dogfood_native_gui_consumer",
            activation_mechanism="dogfood_fixtures.resolve_fixture_contract",
            before=f"fixture_name:{name}:unresolved",
            after="rejected:unknown_fixture",
            receipt_id="resolve_fixture_contract:unknown",
            effective=False,
            detail={"fixture_name": str(name)},
        )
        raise KeyError(f"Unknown dogfood fixture: {name!r}")

    contract = copy.deepcopy(FIXTURE_SPECS[name])
    contract["name"] = name

    if name == "win32_modal_bleed":
        try:
            contract["modal_bleed_spec"] = build_modal_bleed_spec(mode=mode)
        except ValueError:
            _emit_ghost_hands_decision_effect(
                action="resolve_fixture_contract",
                consumer_id="ghost_hands.dogfood_native_gui_consumer",
                activation_mechanism="dogfood_fixtures.resolve_fixture_contract",
                before=f"fixture_name:{name}:unresolved",
                after="rejected:invalid_mode",
                receipt_id="resolve_fixture_contract:invalid_mode",
                effective=False,
                detail={"fixture_name": name, "mode": str(mode)},
            )
            raise
    elif name == "tk_form_grid":
        contract["initial_state"] = build_default_state("Ghost Hands Tk Form Grid")
    elif name == "zero_uia_canvas":
        first = DEFAULT_TARGETS[0]
        cx = (first["x1"] + first["x2"]) / 2.0
        cy = (first["y1"] + first["y2"]) / 2.0
        contract["oracle_probe_hit"] = hit_test_target(DEFAULT_TARGETS, cx, cy)
        contract["canvas_targets"] = copy.deepcopy(DEFAULT_TARGETS)

    _emit_ghost_hands_decision_effect(
        action="resolve_fixture_contract",
        consumer_id="ghost_hands.dogfood_native_gui_consumer",
        activation_mechanism="dogfood_fixtures.resolve_fixture_contract",
        before=f"fixture_name:{name}:unresolved",
        after=f"fixture_contract:{name}:resolved",
        receipt_id=f"resolve_fixture_contract:{name}",
        effective=True,
        detail={
            "fixture_name": name,
            "uia_profile": str(contract.get("uia_profile", "")),
        },
    )
    return contract


def _extract_mode_arg(extra_args: list[str] | None) -> str:
    mode = "dual"
    if not extra_args:
        return mode
    tokens = [str(a) for a in extra_args]
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--mode" and idx + 1 < len(tokens):
            mode = tokens[idx + 1]
            idx += 2
            continue
        if tok.startswith("--mode="):
            mode = tok.split("=", 1)[1]
        idx += 1
    return mode


def launch_fixture_command(name: str, extra_args: list[str] | None = None) -> list[str]:
    """Validate and return the argv list to launch the named dogfood fixture."""
    if name not in FIXTURE_SPECS:
        _emit_ghost_hands_decision_effect(
            action="launch_fixture_command",
            consumer_id="ghost_hands.dogfood_native_gui_consumer",
            activation_mechanism="dogfood_fixtures.launch_fixture_command",
            before=f"fixture_name:{name}:unlaunched",
            after="rejected:unknown_fixture",
            receipt_id="launch_fixture_command:unknown",
            effective=False,
            detail={"fixture_name": str(name)},
        )
        raise KeyError(f"Unknown dogfood fixture: {name!r}")

    spec = copy.deepcopy(FIXTURE_SPECS[name])
    exe = str(spec["executable"])
    try:
        assert_safe_non_msix(exe)
    except ValueError:
        _blocked, reason_code, _msg = _classify_msix_or_reparse_stub(exe)
        _emit_ghost_hands_decision_effect(
            action="launch_fixture_command",
            consumer_id="ghost_hands.dogfood_native_gui_consumer",
            activation_mechanism="dogfood_fixtures.launch_fixture_command",
            before=f"fixture_name:{name}:unlaunched",
            after="rejected:unsafe_exe",
            receipt_id="launch_fixture_command:unsafe_exe",
            effective=False,
            detail={
                "fixture_name": name,
                "reason_code": reason_code or "unsafe_exe",
                "exe_sha256": _exe_path_digest(exe),
            },
        )
        raise

    bleed_mode: str | None = None
    if name == "win32_modal_bleed":
        mode = _extract_mode_arg(extra_args)
        try:
            bleed_spec = build_modal_bleed_spec(mode=mode)
        except ValueError:
            _emit_ghost_hands_decision_effect(
                action="launch_fixture_command",
                consumer_id="ghost_hands.dogfood_native_gui_consumer",
                activation_mechanism="dogfood_fixtures.launch_fixture_command",
                before=f"fixture_name:{name}:unlaunched",
                after="rejected:invalid_mode",
                receipt_id="launch_fixture_command:invalid_mode",
                effective=False,
                detail={"fixture_name": name, "mode": str(mode)},
            )
            raise
        bleed_mode = str(bleed_spec["mode"])

    base_args = [str(a) for a in spec.get("args", [])]
    cmd = [exe, *base_args, *(str(a) for a in (extra_args or []))]
    launch_detail: dict[str, Any] = {"fixture_name": name, "argc": len(cmd)}
    if bleed_mode is not None:
        launch_detail["mode"] = bleed_mode
    _emit_ghost_hands_decision_effect(
        action="launch_fixture_command",
        consumer_id="ghost_hands.dogfood_native_gui_consumer",
        activation_mechanism="dogfood_fixtures.launch_fixture_command",
        before=f"fixture_name:{name}:unlaunched",
        after=f"argv:{len(cmd)}_tokens",
        receipt_id=f"launch_fixture_command:{name}",
        effective=True,
        detail=launch_detail,
    )
    return cmd


__all__ = [
    "BANNED_MSIX_STUBS",
    "FIXTURE_SPECS",
    "assert_safe_non_msix",
    "build_modal_bleed_spec",
    "is_msix_or_reparse_stub",
    "launch_fixture_command",
    "resolve_fixture_contract",
]
