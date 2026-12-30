"""Canon Law 1: Fail-closed Hardware-Input Purity Gate (exit code 3).

Verifies that Ghost Hands execution receipts prove genuine OS hardware-input
telemetry and non-zero pre/post pixel delta, and contain no banned hollowing
shortcuts (headless Blender/bpy, fluidsynth, reaper -renderproject, direct HTTP
downloads replacing browser UI, CDP JS injection, WM_SETTEXT/SendMessage/
PostMessage, or private OSC/RPC bypasses).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

INPUT_PURITY_EXIT_CODE = 3

VALID_HARDWARE_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_down",
        "mouse_up",
        "mouse_drag",
        "mouse_scroll",
        "key_down",
        "key_up",
        "key_press",
        "key_chord",
        "scancode",
        "send_input",
        "cgevent",
        "uinput",
    }
)

VALID_HARDWARE_BACKENDS: frozenset[str] = frozenset(
    {
        "sendinput",
        "win32_sendinput",
        "cgevent",
        "evdev",
        "uinput",
        "xdotool_xtest",
        "hardware_hid",
        "os_hardware",
    }
)

BANNED_BACKENDS: frozenset[str] = frozenset(
    {
        "mock",
        "synthetic",
        "cdp",
        "wm_settext",
        "osc",
        "rpc",
        "bpy",
        "cli",
        "api",
        "script",
    }
)

# (code, compiled regex, human-readable label)
_BANNED_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_BLENDER_BG", re.compile(r"\bblender\s+--background\b", re.IGNORECASE), "blender --background"),
    ("SHORTCUT_BLENDER_BG", re.compile(r"\bblender\s+-b\b", re.IGNORECASE), "blender -b"),
    ("SHORTCUT_BLENDER_PY", re.compile(r"\bblender\b[^\n]*--python\b", re.IGNORECASE), "blender --python"),
    ("SHORTCUT_BPY_IMPORT", re.compile(r"\bimport\s+bpy\b", re.IGNORECASE), "import bpy"),
    ("SHORTCUT_BPY_OPS", re.compile(r"\bbpy\.ops\b", re.IGNORECASE), "bpy.ops"),
    ("SHORTCUT_BPY_DRIVER", re.compile(r"\bblender_bpy_driver\b", re.IGNORECASE), "blender_bpy_driver"),
    ("SHORTCUT_BPY_DRIVER", re.compile(r"\bbpy\b", re.IGNORECASE), "bpy driver/module"),
    ("SHORTCUT_FLUIDSYNTH", re.compile(r"\bfluidsynth\b", re.IGNORECASE), "fluidsynth"),
    ("SHORTCUT_REAPER_RENDER", re.compile(r"\breaper\s+-renderproject\b", re.IGNORECASE), "reaper -renderproject"),
    ("SHORTCUT_REAPER_RENDER", re.compile(r"-renderproject\b", re.IGNORECASE), "-renderproject"),
    ("SHORTCUT_HTTP_API", re.compile(r"\burllib\b", re.IGNORECASE), "urllib"),
    ("SHORTCUT_HTTP_API", re.compile(r"\bcurl\b", re.IGNORECASE), "curl"),
    ("SHORTCUT_HTTP_API", re.compile(r"\bwget\b", re.IGNORECASE), "wget"),
    ("SHORTCUT_HTTP_API", re.compile(r"\brequests\.get\b", re.IGNORECASE), "requests.get"),
    ("SHORTCUT_HTTP_API", re.compile(r"\brequests\.post\b", re.IGNORECASE), "requests.post"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bRuntime\.evaluate\b"), "Runtime.evaluate"),
    (
        "SHORTCUT_CDP_INJECT",
        re.compile(r"\bPage\.addScriptToEvaluateOnNewDocument\b"),
        "Page.addScriptToEvaluateOnNewDocument",
    ),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE), "WM_SETTEXT"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bSendMessage\b", re.IGNORECASE), "SendMessage"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bPostMessage\b", re.IGNORECASE), "PostMessage"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bdaw_osc_midi_driver\b", re.IGNORECASE), "daw_osc_midi_driver"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bosc_bypass\b", re.IGNORECASE), "osc_bypass"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\brpc_bypass\b", re.IGNORECASE), "rpc_bypass"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bprivate_osc\b", re.IGNORECASE), "private_osc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bprivate_rpc\b", re.IGNORECASE), "private_rpc"),
)


@dataclass(frozen=True)
class InputPurityVerdict:
    """Immutable verdict returned by Canon Law 1 input purity verification."""

    ok: bool
    exit_code: int
    violations: tuple[str, ...]
    reason: str
    hardware_event_count: int
    pixel_delta: float
    pre_capture_sha256: str | None
    post_capture_sha256: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "violations": list(self.violations),
            "reason": self.reason,
            "hardware_event_count": self.hardware_event_count,
            "pixel_delta": self.pixel_delta,
            "pre_capture_sha256": self.pre_capture_sha256,
            "post_capture_sha256": self.post_capture_sha256,
        }


class InputPurityViolation(RuntimeError):
    """Raised when a Ghost Hands receipt fails Canon Law 1 hardware-input purity."""

    exit_code = INPUT_PURITY_EXIT_CODE

    def __init__(self, verdict: InputPurityVerdict) -> None:
        self.verdict = verdict
        self.exit_code = INPUT_PURITY_EXIT_CODE
        super().__init__(verdict.reason)


def _fail_verdict(
    violations: Sequence[str],
    reason: str,
    *,
    hardware_event_count: int = 0,
    pixel_delta: float = 0.0,
    pre_capture_sha256: str | None = None,
    post_capture_sha256: str | None = None,
) -> InputPurityVerdict:
    return InputPurityVerdict(
        ok=False,
        exit_code=INPUT_PURITY_EXIT_CODE,
        violations=tuple(dict.fromkeys(violations)),
        reason=reason,
        hardware_event_count=hardware_event_count,
        pixel_delta=pixel_delta,
        pre_capture_sha256=pre_capture_sha256,
        post_capture_sha256=post_capture_sha256,
    )


def _load_receipt_object(receipt: Mapping[str, Any] | str | Path) -> tuple[Mapping[str, Any] | None, str | None]:
    if isinstance(receipt, Mapping):
        if not receipt:
            return None, "MALFORMED_RECEIPT: receipt mapping is empty"
        return receipt, None
    if isinstance(receipt, Path):
        return _load_json_file(receipt)
    if isinstance(receipt, str):
        stripped = receipt.lstrip("\ufeff").strip()
        if not stripped:
            return None, "MALFORMED_RECEIPT: receipt string is empty"
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                return None, f"MALFORMED_RECEIPT: invalid JSON string ({exc.msg})"
            if not isinstance(parsed, Mapping) or not parsed:
                return None, "MALFORMED_RECEIPT: JSON receipt must be a non-empty object"
            return parsed, None
        return _load_json_file(Path(receipt))
    return None, f"MALFORMED_RECEIPT: expected mapping, path, or JSON string, got {type(receipt).__name__}"


def _load_json_file(path: Path) -> tuple[Mapping[str, Any] | None, str | None]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"UNREADABLE_RECEIPT: cannot read '{path}': {exc}"
    if not raw.strip():
        return None, f"MALFORMED_RECEIPT: receipt file '{path}' is empty"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"MALFORMED_RECEIPT: invalid JSON in '{path}' ({exc.msg})"
    if not isinstance(parsed, Mapping) or not parsed:
        return None, f"MALFORMED_RECEIPT: receipt file '{path}' must contain a non-empty JSON object"
    return parsed, None


def _iter_strings(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                found.append(k)
            found.extend(_iter_strings(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found.extend(_iter_strings(item))
    return found


def _scan_banned_shortcuts(receipt: Mapping[str, Any]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    seen: set[str] = set()
    for text in _iter_strings(receipt):
        for code, pattern, label in _BANNED_SHORTCUT_PATTERNS:
            if label in seen:
                continue
            if pattern.search(text):
                seen.add(label)
                hits.append((code, f"banned hollowing shortcut detected: '{label}'"))
    return hits


def _extract_hardware_events(receipt: Mapping[str, Any]) -> list[Any] | None:
    if "hardware_input_events" in receipt:
        val = receipt["hardware_input_events"]
        return val if isinstance(val, list) else None
    if "input_events" in receipt:
        val = receipt["input_events"]
        return val if isinstance(val, list) else None
    hw_tel = receipt.get("hardware_telemetry")
    if isinstance(hw_tel, Mapping) and "events" in hw_tel:
        val = hw_tel["events"]
        return val if isinstance(val, list) else None
    return None


def _validate_hardware_events(receipt: Mapping[str, Any]) -> tuple[int, list[str]]:
    events = _extract_hardware_events(receipt)
    if events is None:
        return 0, ["MISSING_HARDWARE_TELEMETRY: no hardware_input_events/input_events/hardware_telemetry.events list"]
    if len(events) == 0:
        return 0, ["EMPTY_HARDWARE_TELEMETRY: hardware input event list is empty"]

    violations: list[str] = []
    valid_count = 0
    for idx, event in enumerate(events):
        if not isinstance(event, Mapping):
            violations.append(f"INVALID_HARDWARE_EVENT: event[{idx}] is not a mapping")
            continue
        raw_action = (
            event.get("kind")
            or event.get("action")
            or event.get("type")
            or event.get("event_type")
        )
        raw_backend = (
            event.get("backend")
            or event.get("source")
            or event.get("driver")
            or event.get("method")
        )
        action = str(raw_action).strip().lower() if raw_action is not None else ""
        backend = str(raw_backend).strip().lower() if raw_backend is not None else ""

        action_ok = action in VALID_HARDWARE_ACTIONS
        if not action_ok:
            violations.append(
                f"INVALID_HARDWARE_ACTION: event[{idx}] action '{action or '<missing>'}' is not a genuine OS hardware action"
            )

        if not backend:
            backend_ok = False
            violations.append(f"MISSING_HARDWARE_BACKEND: event[{idx}] is missing backend/source/driver/method")
        elif backend in BANNED_BACKENDS or backend not in VALID_HARDWARE_BACKENDS:
            backend_ok = False
            violations.append(
                f"INVALID_HARDWARE_BACKEND: event[{idx}] backend '{backend}' is not a genuine OS hardware backend"
            )
        else:
            backend_ok = True

        if action_ok and backend_ok:
            valid_count += 1

    return valid_count, violations


def _is_nonempty_str(val: Any) -> str | None:
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _parse_positive_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    if not math.isfinite(fval):
        return None
    return fval


def _validate_visual_delta(
    receipt: Mapping[str, Any],
) -> tuple[float, str | None, str | None, list[str]]:
    delta_obj: Mapping[str, Any] | None = None
    if isinstance(receipt.get("visual_delta"), Mapping):
        delta_obj = receipt["visual_delta"]
    elif isinstance(receipt.get("pixel_delta"), Mapping):
        delta_obj = receipt["pixel_delta"]

    pre_sha = _is_nonempty_str(receipt.get("pre_capture_sha256"))
    post_sha = _is_nonempty_str(receipt.get("post_capture_sha256"))
    if delta_obj is not None:
        if pre_sha is None:
            pre_sha = _is_nonempty_str(delta_obj.get("pre_sha256")) or _is_nonempty_str(
                delta_obj.get("pre_capture_sha256")
            )
        if post_sha is None:
            post_sha = _is_nonempty_str(delta_obj.get("post_sha256")) or _is_nonempty_str(
                delta_obj.get("post_capture_sha256")
            )

    raw_delta: Any = None
    for key in ("pixel_delta", "changed_pixel_ratio", "changed_pixels"):
        if key in receipt and not isinstance(receipt[key], Mapping):
            raw_delta = receipt[key]
            break
    if raw_delta is None and delta_obj is not None:
        for key in ("pixel_delta", "changed_pixel_ratio", "changed_pixels"):
            if key in delta_obj and not isinstance(delta_obj[key], Mapping):
                raw_delta = delta_obj[key]
                break

    parsed_delta = _parse_positive_number(raw_delta)
    delta_val = parsed_delta if parsed_delta is not None else 0.0

    # Explicit read-only receipt with zero mutations may omit visual delta.
    read_only = receipt.get("read_only") is True
    mutations = receipt.get("mutations")
    zero_mutations = (
        mutations is None
        or mutations == 0
        or (isinstance(mutations, (list, tuple, dict)) and len(mutations) == 0)
    )
    if read_only and zero_mutations:
        return delta_val, pre_sha, post_sha, []

    violations: list[str] = []
    if pre_sha is None or post_sha is None:
        violations.append("MISSING_CAPTURE_SHA256: both pre_capture_sha256 and post_capture_sha256 are required")
    elif pre_sha == post_sha:
        violations.append("IDENTICAL_CAPTURE_SHA256: pre_capture_sha256 and post_capture_sha256 are identical")

    if parsed_delta is None:
        violations.append("MISSING_PIXEL_DELTA: numeric pixel_delta/changed_pixel_ratio/changed_pixels is required")
    elif parsed_delta <= 0.0:
        violations.append(f"ZERO_PIXEL_DELTA: pixel delta must be > 0, got {parsed_delta}")

    return delta_val, pre_sha, post_sha, violations


def _claims_ok(receipt: Mapping[str, Any]) -> bool:
    if receipt.get("ok") is True:
        return True
    status = receipt.get("status")
    return isinstance(status, str) and status.strip().lower() in {"ok", "success"}


def verify_input_purity(receipt: Mapping[str, Any] | str | Path) -> InputPurityVerdict:
    """Verify a Ghost Hands receipt against Canon Law 1 (fail-closed, exit 3 on violation)."""
    data, load_err = _load_receipt_object(receipt)
    if data is None:
        code = "MALFORMED_RECEIPT"
        if load_err and ":" in load_err:
            code = load_err.split(":", 1)[0]
        return _fail_verdict([code], load_err or "MALFORMED_RECEIPT: invalid receipt")

    violations: list[str] = []
    reasons: list[str] = []

    shortcut_hits = _scan_banned_shortcuts(data)
    for code, msg in shortcut_hits:
        violations.append(code)
        reasons.append(msg)

    hw_count, hw_violations = _validate_hardware_events(data)
    for msg in hw_violations:
        violations.append(msg.split(":", 1)[0])
        reasons.append(msg)

    pixel_delta, pre_sha, post_sha, delta_violations = _validate_visual_delta(data)
    for msg in delta_violations:
        violations.append(msg.split(":", 1)[0])
        reasons.append(msg)

    if _claims_ok(data) and (hw_count < 1 or delta_violations):
        violations.append("UNVERIFIED_OK_CLAIM")
        reasons.append("UNVERIFIED_OK_CLAIM: receipt claims ok/success without verified hardware telemetry and visual delta")

    if violations:
        return _fail_verdict(
            violations,
            "; ".join(reasons),
            hardware_event_count=hw_count,
            pixel_delta=pixel_delta,
            pre_capture_sha256=pre_sha,
            post_capture_sha256=post_sha,
        )

    return InputPurityVerdict(
        ok=True,
        exit_code=0,
        violations=(),
        reason="verified genuine OS hardware-input telemetry and visual delta",
        hardware_event_count=hw_count,
        pixel_delta=pixel_delta,
        pre_capture_sha256=pre_sha,
        post_capture_sha256=post_sha,
    )


def assert_input_purity(receipt: Mapping[str, Any] | str | Path) -> InputPurityVerdict:
    """Verify ``receipt`` and raise ``InputPurityViolation`` (exit 3) on failure."""
    verdict = verify_input_purity(receipt)
    if not verdict.ok:
        raise InputPurityViolation(verdict)
    return verdict


def verify_receipt_file(path: Path | str) -> InputPurityVerdict:
    """Verify a JSON receipt file on disk against Canon Law 1."""
    return verify_input_purity(Path(path))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Canon Law 1 fail-closed hardware-input purity gate (exit 3 on violation)."
    )
    parser.add_argument("receipt", nargs="?", default=None, help="Path to JSON receipt file.")
    parser.add_argument("--stdin", action="store_true", help="Read JSON receipt from stdin.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON verdict output.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.stdin:
        raw = sys.stdin.read().lstrip("\ufeff").strip()
        if not raw:
            verdict = _fail_verdict(["MALFORMED_RECEIPT"], "MALFORMED_RECEIPT: stdin receipt is empty")
        else:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                verdict = _fail_verdict(
                    ["MALFORMED_RECEIPT"],
                    f"MALFORMED_RECEIPT: invalid JSON on stdin ({exc.msg})",
                )
            else:
                verdict = verify_input_purity(parsed)
    elif args.receipt is not None:
        verdict = verify_receipt_file(args.receipt)
    else:
        verdict = _fail_verdict(
            ["MALFORMED_RECEIPT"],
            "MALFORMED_RECEIPT: provide a receipt file path or --stdin",
        )

    if args.as_json:
        print(json.dumps(verdict.to_dict(), indent=2, sort_keys=True))
    elif verdict.ok:
        print(f"OK (events={verdict.hardware_event_count}, pixel_delta={verdict.pixel_delta})")
    else:
        print(f"FAIL (exit {verdict.exit_code}): {verdict.reason}", file=sys.stderr)
    return verdict.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
