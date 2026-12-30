"""Founder Showcase Orchestrator for Ghost Hands (Canon Law 1).

Unites three concurrent domains under ONE cryptographically chained
``PurityReceiptChain`` with fail-closed Canon Law 1 enforcement:
1. ``chrome_research_assets`` — Chrome GUI research & asset retrieval.
2. ``creative_gui_execution`` — Creative desktop GUI execution (Blender/REAPER).
3. ``engineering_verification`` — Engineering verification & A/V delta checks.

Exit codes:
- ``0`` (``EXIT_OK``): All stages, purity chain, and A/V verification passed.
- ``2`` (``EXIT_FAILURE``): Non-purity failure, manifest integrity error, or
  A/V regression (reuses ``AV_DELTA_REGRESSION_EXIT_CODE``).
- ``3`` (``EXIT_PURITY_VIOLATION``): Canon Law 1 hardware-input purity
  violation or tampered ``PurityReceiptChain`` (highest priority; reuses
  ``INPUT_PURITY_EXIT_CODE``).
"""

from __future__ import annotations

import concurrent.futures
import datetime as _dt
import hashlib
import hmac
import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.canon_law_runtime_auditor import (
    CanonLawViolationError,
    audit_action_envelope,
    audit_command_line,
    redact_secrets,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
    PurityReceiptChain,
    PurityReceiptEntry,
    input_purity_gate,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.input_purity_gate import (
    BANNED_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
)
from fractalpus.ghost_hands.live_av_delta_verifier import (
    AV_DELTA_REGRESSION_EXIT_CODE,
    verify_multimodal_av_delta,
)
from fractalpus.ghost_hands.pool_scheduler import (
    compute_headroom_slots,
    probe_live_host_headroom,
)
from fractalpus.ghost_hands.privacy_rail import (
    validate_private_output_dir,
)
from fractalpus.ghost_hands.real_3seat_studio_choreographer import (
    ThreeSeatStudioManifest,
    run_real_3seat_studio_choreography,
    verify_3seat_studio_manifest,
)

__all__ = [
    "EXIT_FAILURE",
    "EXIT_OK",
    "EXIT_PURITY_VIOLATION",
    "SCHEMA_VERSION",
    "SHOWCASE_STAGES",
    "STAGE_CHROME_RESEARCH",
    "STAGE_CREATIVE_GUI",
    "STAGE_ENGINEERING_VERIFICATION",
    "FounderShowcaseManifest",
    "ShowcaseAction",
    "StageResult",
    "compute_showcase_concurrency",
    "run_founder_showcase",
    "run_founder_showcase_3seat_studio",
    "sanitize_local_paths",
    "verify_founder_showcase_3seat_manifest",
    "verify_founder_showcase_manifest",
]

SCHEMA_VERSION = "fractalpus.founder_showcase_manifest.v1"

STAGE_CHROME_RESEARCH = "chrome_research_assets"
STAGE_CREATIVE_GUI = "creative_gui_execution"
STAGE_ENGINEERING_VERIFICATION = "engineering_verification"

SHOWCASE_STAGES: tuple[str, ...] = (
    STAGE_CHROME_RESEARCH,
    STAGE_CREATIVE_GUI,
    STAGE_ENGINEERING_VERIFICATION,
)

_GUI_STAGES: frozenset[str] = frozenset({STAGE_CHROME_RESEARCH, STAGE_CREATIVE_GUI})

EXIT_OK = 0
EXIT_FAILURE = AV_DELTA_REGRESSION_EXIT_CODE  # 2
EXIT_PURITY_VIOLATION = INPUT_PURITY_EXIT_CODE  # 3

_MANIFEST_FILENAME = "founder_showcase_manifest.json"
_DEFAULT_PER_SLOT_RAM_MB = 256.0

# Extra Canon Law 1 banned patterns checked on top of canon_law_runtime_auditor
# and input_purity_gate.
_EXTRA_BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("tkinter_standin", re.compile(r"\btkinter\b|\bTk\s*\(", re.IGNORECASE)),
    ("blender_background_python", re.compile(r"\bblender\b.*(?:--background|-b).*(?:--python|-p)\b", re.IGNORECASE)),
    ("bpy_bypass", re.compile(r"\bimport\s+bpy\b|\bbpy\.", re.IGNORECASE)),
    ("fluidsynth", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("reaper_renderproject", re.compile(r"\breaper\b.*-renderproject\b|-renderproject\b", re.IGNORECASE)),
    ("urllib_shortcut", re.compile(r"\burllib(?:\.request)?\b", re.IGNORECASE)),
    ("curl_shortcut", re.compile(r"\bcurl(?:\.exe)?\b", re.IGNORECASE)),
    ("httpx_shortcut", re.compile(r"\bhttpx\b", re.IGNORECASE)),
    ("invoke_webrequest", re.compile(r"\bInvoke-WebRequest\b", re.IGNORECASE)),
    ("cdp_runtime_evaluate", re.compile(r"\bRuntime\.evaluate\b", re.IGNORECASE)),
    ("page_evaluate", re.compile(r"\bpage\.evaluate\b", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE)),
    ("send_message_w", re.compile(r"\bSendMessageW\b", re.IGNORECASE)),
    ("post_message_w", re.compile(r"\bPostMessageW\b", re.IGNORECASE)),
    ("osc_rpc_bypass", re.compile(r"\b(?:python-osc|pythonosc|send_osc|osc_client|osc_bypass|rpc_bypass|xmlrpc|jsonrpc)\b|osc://", re.IGNORECASE)),
)

# Regexes matching raw local absolute user paths for privacy sanitization.
_WINDOWS_USER_PATH_RE = re.compile(
    r"[A-Za-z]:\\Users\\[^\\/:*?\"<>|\r\n]+(?:\\[^\\/:*?\"<>|\r\n]+)*",
    re.IGNORECASE,
)
_WINDOWS_DRIVE_PATH_RE = re.compile(
    r"[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n]+\\)+[^\\/:*?\"<>|\r\n]*",
)
_POSIX_USER_PATH_RE = re.compile(
    r"(?:/Users|/home)/[^/\s\"',;)]+(?:/[^/\s\"',;)]+)*",
)


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _compute_manifest_sha256(manifest_dict: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in manifest_dict.items() if k != "manifest_sha256"}
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _replace_path_with_token(match: re.Match[str]) -> str:
    raw = match.group(0)
    normalized = raw.replace("\\", "/")
    basename = normalized.rstrip("/").split("/")[-1]
    if not basename or basename.endswith(":"):
        return "<local_path>"
    return f"<local_path>/{basename}"


def sanitize_local_paths(obj: Any) -> Any:
    """Recursively redact secrets and replace raw local absolute paths with sanitized tokens."""
    if isinstance(obj, Path):
        return sanitize_local_paths(str(obj))
    if isinstance(obj, str):
        redacted = redact_secrets(obj)
        redacted = _WINDOWS_USER_PATH_RE.sub(_replace_path_with_token, redacted)
        redacted = _POSIX_USER_PATH_RE.sub(_replace_path_with_token, redacted)
        redacted = _WINDOWS_DRIVE_PATH_RE.sub(_replace_path_with_token, redacted)
        return redacted
    if isinstance(obj, Mapping):
        return {sanitize_local_paths(k): sanitize_local_paths(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_local_paths(item) for item in obj]
    if isinstance(obj, tuple):
        return [sanitize_local_paths(item) for item in obj]
    return obj


def _iter_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            out.extend(_iter_strings(k))
            out.extend(_iter_strings(v))
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            out.extend(_iter_strings(item))
    return out


def _detect_extra_banned_patterns(
    command: str | Sequence[str] | None = None,
    payload: Mapping[str, Any] | None = None,
) -> list[str]:
    texts: list[str] = []
    if isinstance(command, str):
        texts.append(command)
    elif isinstance(command, Sequence):
        texts.append(" ".join(str(x) for x in command))
        texts.extend(str(x) for x in command)
    if payload is not None:
        texts.extend(_iter_strings(payload))

    hits: list[str] = []
    for text in texts:
        for name, pattern in _EXTRA_BANNED_PATTERNS:
            if pattern.search(text) and name not in hits:
                hits.append(name)
    return hits


@dataclass(frozen=True)
class ShowcaseAction:
    """Single action executed within a Founder Showcase stage."""

    stage: str
    app_id: str
    action_kind: str
    input_backend: str
    command: str | Sequence[str] | None = None
    payload: Mapping[str, Any] | None = None
    before_png: bytes | None = None
    after_png: bytes | None = None
    preemption_state: Mapping[str, Any] | None = None
    hud_frame_path: str | None = None


@dataclass(frozen=True)
class StageResult:
    """Structured result for a single Founder Showcase stage."""

    stage: str
    passed: bool
    duration_ms: float
    concurrency_used: int
    actions_executed: int
    purity_passed: bool
    violations: tuple[str, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "passed": bool(self.passed),
            "duration_ms": round(float(self.duration_ms), 3),
            "concurrency_used": int(self.concurrency_used),
            "actions_executed": int(self.actions_executed),
            "purity_passed": bool(self.purity_passed),
            "violations": list(self.violations),
            "metrics": sanitize_local_paths(dict(self.metrics)),
            "error": sanitize_local_paths(self.error) if self.error is not None else None,
        }


@dataclass(frozen=True)
class FounderShowcaseManifest:
    """Deterministic, SHA-256-digested manifest uniting all showcase domains."""

    schema_version: str
    run_id: str
    created_utc: str
    verification_level: str
    passed: bool
    exit_code: int
    headroom_concurrency: int
    stages: tuple[StageResult, ...]
    purity_chain: dict[str, Any]
    av_verification: dict[str, Any] | None
    behavioral_deltas: dict[str, Any]
    violations: tuple[str, ...]
    manifest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "created_utc": self.created_utc,
            "verification_level": self.verification_level,
            "passed": bool(self.passed),
            "exit_code": int(self.exit_code),
            "headroom_concurrency": int(self.headroom_concurrency),
            "stages": [s.to_dict() for s in self.stages],
            "purity_chain": sanitize_local_paths(self.purity_chain),
            "av_verification": sanitize_local_paths(self.av_verification)
            if self.av_verification is not None
            else None,
            "behavioral_deltas": sanitize_local_paths(self.behavioral_deltas),
            "violations": [sanitize_local_paths(v) for v in self.violations],
            "manifest_sha256": self.manifest_sha256,
        }


def compute_showcase_concurrency(
    task_count: int,
    *,
    headroom_probe: Callable[[], Mapping[str, Any]] | None = None,
    per_slot_ram_mb: float = _DEFAULT_PER_SLOT_RAM_MB,
) -> int:
    """Compute dynamic stage concurrency from live host headroom with no static caps."""
    if isinstance(task_count, bool) or not isinstance(task_count, int) or task_count < 1:
        raise ValueError(f"task_count must be an int >= 1, got {task_count!r}")
    headroom = headroom_probe() if headroom_probe is not None else probe_live_host_headroom()
    slots = compute_headroom_slots(headroom, per_slot_ram_mb=per_slot_ram_mb, min_slots=1)
    return max(1, min(task_count, slots))


def _read_png_bytes(value: bytes | str | Path | None) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, (str, Path)):
        path = Path(value)
        if path.is_file():
            return path.read_bytes()
    return None


def _coerce_action(raw: ShowcaseAction | Mapping[str, Any], default_stage: str) -> ShowcaseAction:
    if isinstance(raw, ShowcaseAction):
        return ShowcaseAction(
            stage=raw.stage,
            app_id=raw.app_id,
            action_kind=raw.action_kind,
            input_backend=raw.input_backend,
            command=raw.command,
            payload=raw.payload,
            before_png=_read_png_bytes(raw.before_png),
            after_png=_read_png_bytes(raw.after_png),
            preemption_state=raw.preemption_state,
            hud_frame_path=raw.hud_frame_path,
        )
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected ShowcaseAction or Mapping, got {type(raw).__name__}")
    return ShowcaseAction(
        stage=str(raw.get("stage", default_stage)),
        app_id=str(raw.get("app_id", default_stage)),
        action_kind=str(raw.get("action_kind", "")),
        input_backend=str(raw.get("input_backend", "")),
        command=raw.get("command"),
        payload=raw.get("payload"),
        before_png=_read_png_bytes(raw.get("before_png")),
        after_png=_read_png_bytes(raw.get("after_png")),
        preemption_state=raw.get("preemption_state"),
        hud_frame_path=raw.get("hud_frame_path"),
    )


def _audit_and_record_action(
    action: ShowcaseAction,
    chain: PurityReceiptChain,
    chain_lock: threading.Lock,
) -> tuple[bool, list[str], PurityReceiptEntry | None]:
    """Fail-closed Canon Law 1 audit + hardware-input purity gate + chain append."""
    violations: list[str] = []

    backend_lower = action.input_backend.strip().lower()
    if backend_lower in BANNED_BACKENDS:
        violations.append(f"BANNED_BACKEND:{action.app_id}:{action.input_backend}")
        return False, violations, None

    extra_hits = _detect_extra_banned_patterns(command=action.command, payload=action.payload)
    if extra_hits:
        violations.append(f"BANNED_SHORTCUT:{action.app_id}:{','.join(extra_hits)}")
        return False, violations, None

    if action.command is not None:
        cmd_receipt = audit_command_line(action.command)
        if not cmd_receipt.ok:
            codes = ",".join(v.code for v in cmd_receipt.violations) or "COMMAND_VIOLATION"
            violations.append(f"CANON_LAW_COMMAND:{action.app_id}:{codes}")
            return False, violations, None

    envelope: dict[str, Any] = {
        "app_id": action.app_id,
        "action": action.action_kind,
        "action_kind": action.action_kind,
        "input_backend": action.input_backend,
        "backend": action.input_backend,
    }
    if action.command is not None:
        envelope["command"] = action.command
    if action.payload is not None:
        envelope["payload"] = dict(action.payload)
    env_receipt = audit_action_envelope(envelope)
    if not env_receipt.ok:
        codes = ",".join(v.code for v in env_receipt.violations) or "ENVELOPE_VIOLATION"
        violations.append(f"CANON_LAW_ENVELOPE:{action.app_id}:{codes}")
        return False, violations, None

    try:
        purity_result = input_purity_gate(
            input_backend=action.input_backend,
            action_kind=action.action_kind,
            before_png=action.before_png,
            after_png=action.after_png,
            command=action.command,
            payload=action.payload,
        )
    except (InputPurityViolationError, CanonLawViolationError) as exc:
        code = getattr(exc, "violation_code", "INPUT_PURITY_VIOLATION")
        violations.append(f"{code}:{action.app_id}:{sanitize_local_paths(str(exc))}")
        return False, violations, None

    hud_path = action.hud_frame_path
    if hud_path is not None:
        hud_path = sanitize_local_paths(hud_path)

    with chain_lock:
        entry = chain.append(
            app_id=action.app_id,
            purity_result=purity_result,
            preemption_state=action.preemption_state,
            hud_frame_path=hud_path,
        )
    return True, violations, entry


def _run_single_stage(
    *,
    stage: str,
    concurrency_used: int,
    executor: Callable[..., Any] | None,
    actions: Sequence[ShowcaseAction | Mapping[str, Any]],
    chain: PurityReceiptChain,
    chain_lock: threading.Lock,
    live: bool = False,
) -> StageResult:
    started = time.perf_counter()
    violations: list[str] = []
    metrics: dict[str, Any] = {}
    error: str | None = None
    purity_passed = True
    passed = True
    collected_actions: list[ShowcaseAction] = [_coerce_action(a, stage) for a in actions]

    if executor is not None:
        try:
            raw_result = executor(stage)
            if isinstance(raw_result, Mapping):
                metrics.update(dict(raw_result.get("metrics", {})))
                if raw_result.get("passed") is False:
                    passed = False
                if raw_result.get("error"):
                    error = str(raw_result["error"])
                    passed = False
                for extra_v in raw_result.get("violations", ()):
                    violations.append(str(extra_v))
                    passed = False
                extra_actions = raw_result.get("actions", ())
                for raw_a in extra_actions:
                    collected_actions.append(_coerce_action(raw_a, stage))
            elif isinstance(raw_result, Sequence) and not isinstance(raw_result, (str, bytes)):
                for raw_a in raw_result:
                    collected_actions.append(_coerce_action(raw_a, stage))
        except (InputPurityViolationError, CanonLawViolationError) as exc:
            purity_passed = False
            passed = False
            error = sanitize_local_paths(str(exc))
            violations.append(f"PURITY_ERROR:{stage}:{error}")
        except (RuntimeError, ValueError, TypeError, OSError, KeyError, AttributeError) as exc:
            passed = False
            error = sanitize_local_paths(f"{type(exc).__name__}: {exc}")
            violations.append(f"STAGE_ERROR:{stage}:{error}")

    actions_executed = 0
    for action in collected_actions:
        ok, action_violations, _entry = _audit_and_record_action(action, chain, chain_lock)
        if not ok:
            purity_passed = False
            passed = False
            violations.extend(action_violations)
        else:
            actions_executed += 1

    # Fail-closed: in live mode, GUI stages with no executor and no actions cannot claim success.
    if live and stage in _GUI_STAGES and executor is None and not collected_actions:
        passed = False
        error = error or f"No live actions or executor provided for GUI stage '{stage}'"
        violations.append(f"MISSING_STAGE_EVIDENCE:{stage}")

    duration_ms = (time.perf_counter() - started) * 1000.0
    return StageResult(
        stage=stage,
        passed=passed and purity_passed,
        duration_ms=duration_ms,
        concurrency_used=concurrency_used,
        actions_executed=actions_executed,
        purity_passed=purity_passed,
        violations=tuple(violations),
        metrics=metrics,
        error=error,
    )


def _extract_av_dict(report: Any) -> dict[str, Any]:
    if hasattr(report, "to_dict") and callable(report.to_dict):
        return sanitize_local_paths(report.to_dict())
    if isinstance(report, Mapping):
        return sanitize_local_paths(dict(report))
    return {"raw": sanitize_local_paths(str(report))}


def run_founder_showcase(
    *,
    output_dir: str | Path,
    stages: Sequence[str] = SHOWCASE_STAGES,
    stage_executors: Mapping[str, Callable[..., Any]] | None = None,
    stage_actions: Mapping[str, Sequence[ShowcaseAction | Mapping[str, Any]]] | None = None,
    candidate_bundle: str | Path | None = None,
    baseline_bundle: str | Path | None = None,
    live: bool = False,
    requested_verification_level: str = "unit_verified",
    headroom_probe: Callable[[], Mapping[str, Any]] | None = None,
    repo_root: str | Path | None = None,
    run_id: str | None = None,
) -> tuple[FounderShowcaseManifest, Path]:
    """Execute the Founder Showcase across concurrent stages under one PurityReceiptChain."""
    # Hard Privacy Rail — raises PrivatePathViolationError on any repo/worktree path.
    safe_output_dir = validate_private_output_dir(output_dir, repo_root=repo_root, create=True)

    stage_list = tuple(SHOWCASE_STAGES if stages is None else stages)
    if not stage_list:
        raise ValueError("stages must be a non-empty sequence")

    resolved_run_id = run_id or f"founder-showcase-{uuid.uuid4().hex[:12]}"
    created_utc = _utc_now_iso()
    headroom_concurrency = compute_showcase_concurrency(
        len(stage_list),
        headroom_probe=headroom_probe,
    )

    chain = PurityReceiptChain(run_id=resolved_run_id)
    chain_lock = threading.Lock()

    stage_results_by_name: dict[str, StageResult] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=headroom_concurrency) as pool:
        future_map = {
            pool.submit(
                _run_single_stage,
                stage=stage,
                concurrency_used=headroom_concurrency,
                executor=stage_executors.get(stage) if stage_executors else None,
                actions=stage_actions.get(stage, ()) if stage_actions else (),
                chain=chain,
                chain_lock=chain_lock,
                live=live,
            ): stage
            for stage in stage_list
        }
        for future in concurrent.futures.as_completed(future_map):
            stage_name = future_map[future]
            stage_results_by_name[stage_name] = future.result()

    ordered_results = tuple(stage_results_by_name[s] for s in stage_list)

    # Verify the unified PurityReceiptChain fail-closed.
    purity_chain_dict = chain.to_dict()
    chain_ok, chain_reason = verify_purity_receipt_chain(purity_chain_dict)
    entry_count = len(purity_chain_dict.get("entries", []))
    purity_chain_dict["entry_count"] = entry_count
    purity_chain_dict["chain_verified"] = bool(chain_ok)
    purity_chain_dict["verification_reason"] = chain_reason

    all_violations: list[str] = []
    any_purity_violation = False
    for res in ordered_results:
        all_violations.extend(res.violations)
        if not res.purity_passed:
            any_purity_violation = True

    if not chain_ok:
        any_purity_violation = True
        all_violations.append(f"PURITY_CHAIN_INVALID:{chain_reason}")

    all_stages_passed = all(r.passed for r in ordered_results)

    # Honesty Ladder: never claim live_verified unless truly live and verified.
    can_claim_live = (
        bool(live)
        and requested_verification_level == "live_verified"
        and stage_executors is None
        and all_stages_passed
        and bool(chain_ok)
        and entry_count > 0
    )
    resolved_level = "live_verified" if can_claim_live else "unit_verified"

    av_verification: dict[str, Any] | None = None
    behavioral_deltas: dict[str, Any] = {}
    av_passed = True
    av_purity_failed = False

    if candidate_bundle is not None:
        av_report = verify_multimodal_av_delta(
            Path(candidate_bundle),
            baseline_dir=Path(baseline_bundle) if baseline_bundle is not None else None,
            strict_purity=True,
            verification_level=resolved_level,
        )
        av_verification = _extract_av_dict(av_report)
        av_exit = int(av_verification.get("exit_code", EXIT_OK))
        av_passed = bool(av_verification.get("ok", av_exit == EXIT_OK)) and av_exit == EXIT_OK
        if av_exit == EXIT_PURITY_VIOLATION:
            av_purity_failed = True
            any_purity_violation = True
            all_violations.append("AV_DELTA_PURITY_VIOLATION")
        elif not av_passed:
            all_violations.append(f"AV_DELTA_FAILED:exit_code={av_exit}")
        if isinstance(av_verification.get("deltas"), Mapping):
            behavioral_deltas = dict(av_verification["deltas"])
        elif isinstance(av_verification.get("behavioral_deltas"), Mapping):
            behavioral_deltas = dict(av_verification["behavioral_deltas"])

    overall_passed = all_stages_passed and bool(chain_ok) and av_passed and not any_purity_violation
    if any_purity_violation or av_purity_failed:
        exit_code = EXIT_PURITY_VIOLATION
    elif not overall_passed:
        exit_code = EXIT_FAILURE
    else:
        exit_code = EXIT_OK

    manifest_body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": resolved_run_id,
        "created_utc": created_utc,
        "verification_level": resolved_level,
        "passed": overall_passed,
        "exit_code": exit_code,
        "headroom_concurrency": headroom_concurrency,
        "stages": [r.to_dict() for r in ordered_results],
        "purity_chain": sanitize_local_paths(purity_chain_dict),
        "av_verification": av_verification,
        "behavioral_deltas": sanitize_local_paths(behavioral_deltas),
        "violations": [sanitize_local_paths(v) for v in all_violations],
    }
    manifest_sha256 = _compute_manifest_sha256(manifest_body)

    manifest = FounderShowcaseManifest(
        schema_version=SCHEMA_VERSION,
        run_id=resolved_run_id,
        created_utc=created_utc,
        verification_level=resolved_level,
        passed=overall_passed,
        exit_code=exit_code,
        headroom_concurrency=headroom_concurrency,
        stages=ordered_results,
        purity_chain=manifest_body["purity_chain"],
        av_verification=av_verification,
        behavioral_deltas=manifest_body["behavioral_deltas"],
        violations=tuple(manifest_body["violations"]),
        manifest_sha256=manifest_sha256,
    )

    manifest_path = safe_output_dir / _MANIFEST_FILENAME
    manifest_path.write_text(
        json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest, manifest_path


def verify_founder_showcase_manifest(
    manifest_path: str | Path,
) -> tuple[bool, int, list[str], dict[str, Any]]:
    """Fail-closed verification of a serialized Founder Showcase manifest."""
    path = Path(manifest_path)
    errors: list[str] = []
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return False, EXIT_FAILURE, [f"UNREADABLE_MANIFEST:{exc}"], {}

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return False, EXIT_FAILURE, [f"MALFORMED_MANIFEST_JSON:{exc.msg}"], {}

    if not isinstance(data, Mapping):
        return False, EXIT_FAILURE, ["MANIFEST_NOT_A_MAPPING"], {}

    data_dict = dict(data)
    if data_dict.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"INVALID_SCHEMA_VERSION:{data_dict.get('schema_version')!r}"
        )

    recorded_sha = data_dict.get("manifest_sha256")
    recomputed_sha = _compute_manifest_sha256(data_dict)
    sha_ok = isinstance(recorded_sha, str) and hmac.compare_digest(recorded_sha, recomputed_sha)
    if not sha_ok:
        errors.append("MANIFEST_SHA256_MISMATCH")

    purity_chain = data_dict.get("purity_chain")
    chain_ok, chain_reason = verify_purity_receipt_chain(purity_chain)
    if not chain_ok:
        errors.append(f"PURITY_CHAIN_INVALID:{chain_reason}")
        return False, EXIT_PURITY_VIOLATION, errors, data_dict

    if errors:
        return False, EXIT_FAILURE, errors, data_dict

    return True, EXIT_OK, [], data_dict


def run_founder_showcase_3seat_studio(
    *,
    output_dir: str | Path,
    live: bool = False,
    seat_runners: Mapping[str, Callable[..., Any]] | None = None,
    fabric: Any | None = None,
    headroom_probe: Callable[[], Mapping[str, Any]] | None = None,
    cursor_probe: Callable[[], tuple[int, int] | None] | None = None,
    mux_fn: Callable[..., Any] | None = None,
    audit_fn: Callable[..., Any] | None = None,
    repo_root: str | Path | None = None,
    run_id: str | None = None,
) -> tuple[ThreeSeatStudioManifest, Path]:
    """Run the real 3-seat studio choreography through the Founder Showcase orchestrator."""
    return run_real_3seat_studio_choreography(
        output_dir=output_dir,
        live=live,
        seat_runners=seat_runners,
        fabric=fabric,
        headroom_probe=headroom_probe,
        cursor_probe=cursor_probe,
        mux_fn=mux_fn,
        audit_fn=audit_fn,
        repo_root=repo_root,
        run_id=run_id,
    )


def verify_founder_showcase_3seat_manifest(
    manifest_path: str | Path,
) -> Any:
    """Verify a serialized 3-seat studio choreography manifest."""
    return verify_3seat_studio_manifest(manifest_path)
