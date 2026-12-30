"""Live Hardware-Input Purity Auditor & Anti-Hollowing CI/Runtime Inspector.

Canon Law 1 enforcement for local `.ops/captures/` directories and receipt
bundles (JSON / JSONL receipts + optional pre/post frame captures).

Verifies five invariants (fail-closed with ``INPUT_PURITY_EXIT_CODE == 3``):
1. Genuine OS hardware input events (SendInput, uinput, XTest, CGEvent, evdev)
   — rejecting mock/synthetic/CDP/WM_SETTEXT/OSC/RPC/bpy/CLI backends.
2. Continuous cursor trajectories (non-teleporting multi-point trajectories
   with plausible monotonic timestamps and kinematics).
3. Non-zero pre/post visual pixel deltas (plus on-disk frame SHA-256 / byte
   diff verification when pre/post capture files are referenced).
4. SHA-256 receipt chain integrity (each entry hashes its canonical payload +
   ``prev_hash``, detecting tampering, reordering, or truncation).
5. ``shortcut_bypass_detected == False`` (reusing and extending
   ``fractalpus.ghost_hands.input_purity_gate`` patterns).

Hard Privacy Rail: strictly read-only inspection; never copies or writes
capture files outside git-ignored ``.ops/captures/`` or ``.ops/receipts/``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.input_purity_gate import (
    BANNED_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
    _extract_hardware_events,
    _iter_strings,
    _scan_banned_shortcuts,
    _validate_visual_delta,
)
from fractalpus.ghost_hands.multimodal_critic import (
    run_adversarial_anti_hollowing_critic,
)

GENESIS_PREV_HASH = "0" * 64
DEFAULT_MAX_STEP_PX = 350.0
DEFAULT_MAX_VELOCITY_PX_PER_MS = 25.0

EXTENDED_VALID_HARDWARE_BACKENDS: frozenset[str] = VALID_HARDWARE_BACKENDS | frozenset(
    {
        "xtest",
        "x11_xtest",
        "send_input",
        "win32_sendinput",
        "linux_uinput",
        "linux_evdev",
        "macos_cgevent",
    }
)

POINTER_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_down",
        "mouse_up",
        "mouse_drag",
        "mouse_scroll",
    }
)

_EXTENDED_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_OSC_RPC", re.compile(r"\bpythonosc\b", re.IGNORECASE), "pythonosc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bxmlrpc\b", re.IGNORECASE), "xmlrpc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bjsonrpc\b", re.IGNORECASE), "jsonrpc"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bcdp_evaluate\b", re.IGNORECASE), "cdp_evaluate"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bpage\.evaluate\b", re.IGNORECASE), "page.evaluate"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bSendMessageW\b", re.IGNORECASE), "SendMessageW"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bPostMessageW\b", re.IGNORECASE), "PostMessageW"),
)

_CHAIN_HASH_KEYS = ("chain_hash", "entry_sha256", "receipt_sha256")


@dataclass(frozen=True)
class PurityAuditReport:
    """Immutable audit verdict for a capture directory or receipt bundle."""

    ok: bool
    exit_code: int
    target_path: str
    entries_audited: int
    hardware_event_count: int
    trajectory_points_checked: int
    chain_verified: bool
    shortcut_bypass_detected: bool
    violations: tuple[str, ...]
    reasons: tuple[str, ...]
    multimodal_critic_verdicts: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "target_path": self.target_path,
            "entries_audited": self.entries_audited,
            "hardware_event_count": self.hardware_event_count,
            "trajectory_points_checked": self.trajectory_points_checked,
            "chain_verified": self.chain_verified,
            "shortcut_bypass_detected": self.shortcut_bypass_detected,
            "violations": list(self.violations),
            "reasons": list(self.reasons),
            "multimodal_critic_verdicts": list(self.multimodal_critic_verdicts),
        }


def compute_receipt_chain_hash(entry: Mapping[str, Any], prev_hash: str = GENESIS_PREV_HASH) -> str:
    """Compute deterministic SHA-256 hash over canonical entry payload + ``prev_hash``."""
    payload = {k: v for k, v in entry.items() if k not in _CHAIN_HASH_KEYS}
    payload["prev_hash"] = prev_hash
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def seal_receipt_chain(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of ``entries`` sealed with linked ``prev_hash`` and ``chain_hash``."""
    sealed: list[dict[str, Any]] = []
    prev_hash = GENESIS_PREV_HASH
    for entry in entries:
        item = {k: v for k, v in entry.items() if k not in _CHAIN_HASH_KEYS}
        item["prev_hash"] = prev_hash
        digest = compute_receipt_chain_hash(item, prev_hash)
        item["chain_hash"] = digest
        sealed.append(item)
        prev_hash = digest
    return sealed


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _load_bundle_entries(target: Path) -> tuple[list[dict[str, Any]], Path, list[tuple[str, str]]]:
    """Load JSON or JSONL receipt entries from a file or bundle directory."""
    if not target.exists():
        return [], target, [("MISSING_TARGET", f"MISSING_TARGET: path does not exist: '{target}'")]

    base_dir = target if target.is_dir() else target.parent
    receipt_files: list[Path] = []
    if target.is_file():
        receipt_files = [target]
    else:
        candidates = sorted(
            p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in {".json", ".jsonl"}
        )
        receipt_files = candidates

    if not receipt_files:
        return [], base_dir, [("EMPTY_BUNDLE", f"EMPTY_BUNDLE: no JSON/JSONL receipt files found in '{target}'")]

    entries: list[dict[str, Any]] = []
    errors: list[tuple[str, str]] = []

    for rfile in receipt_files:
        try:
            raw = rfile.read_text(encoding="utf-8").lstrip("\ufeff").strip()
        except OSError as exc:
            errors.append(("UNREADABLE_RECEIPT", f"UNREADABLE_RECEIPT: cannot read '{rfile}': {exc}"))
            continue
        if not raw:
            errors.append(("MALFORMED_RECEIPT", f"MALFORMED_RECEIPT: receipt file '{rfile}' is empty"))
            continue

        if rfile.suffix.lower() == ".jsonl":
            for lineno, line in enumerate(raw.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    errors.append(
                        (
                            "MALFORMED_RECEIPT",
                            f"MALFORMED_RECEIPT: invalid JSON in '{rfile}:{lineno}' ({exc.msg})",
                        )
                    )
                    continue
                if not isinstance(parsed, Mapping) or not parsed:
                    errors.append(
                        (
                            "MALFORMED_RECEIPT",
                            f"MALFORMED_RECEIPT: entry '{rfile}:{lineno}' must be a non-empty JSON object",
                        )
                    )
                    continue
                entries.append(dict(parsed))
        else:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                errors.append(("MALFORMED_RECEIPT", f"MALFORMED_RECEIPT: invalid JSON in '{rfile}' ({exc.msg})"))
                continue
            if isinstance(parsed, list):
                if not parsed:
                    errors.append(("MALFORMED_RECEIPT", f"MALFORMED_RECEIPT: receipt list in '{rfile}' is empty"))
                    continue
                for idx, item in enumerate(parsed):
                    if not isinstance(item, Mapping) or not item:
                        errors.append(
                            (
                                "MALFORMED_RECEIPT",
                                f"MALFORMED_RECEIPT: item[{idx}] in '{rfile}' must be a non-empty JSON object",
                            )
                        )
                        continue
                    entries.append(dict(item))
            elif isinstance(parsed, Mapping) and parsed:
                if isinstance(parsed.get("receipts"), list):
                    for idx, item in enumerate(parsed["receipts"]):
                        if not isinstance(item, Mapping) or not item:
                            errors.append(
                                (
                                    "MALFORMED_RECEIPT",
                                    f"MALFORMED_RECEIPT: receipts[{idx}] in '{rfile}' must be a non-empty object",
                                )
                            )
                            continue
                        entries.append(dict(item))
                else:
                    entries.append(dict(parsed))
            else:
                errors.append(
                    ("MALFORMED_RECEIPT", f"MALFORMED_RECEIPT: '{rfile}' must contain a non-empty JSON object or list")
                )

    return entries, base_dir, errors


def _scan_all_shortcuts(entry: Mapping[str, Any]) -> list[tuple[str, str]]:
    hits = _scan_banned_shortcuts(entry)
    seen = {msg for _, msg in hits}
    if entry.get("shortcut_bypass_detected") is True:
        msg = "shortcut_bypass_detected flag is explicitly True"
        if msg not in seen:
            hits.append(("SHORTCUT_BYPASS_FLAG", msg))
            seen.add(msg)
    for text in _iter_strings(entry):
        for code, pattern, label in _EXTENDED_SHORTCUT_PATTERNS:
            msg = f"banned hollowing shortcut detected: '{label}'"
            if msg in seen:
                continue
            if pattern.search(text):
                seen.add(msg)
                hits.append((code, msg))
    return hits


def _validate_entry_hardware_events(entry: Mapping[str, Any], entry_idx: int) -> tuple[int, list[tuple[str, str]]]:
    events = _extract_hardware_events(entry)
    if events is None:
        return 0, [
            (
                "MISSING_HARDWARE_TELEMETRY",
                f"entry[{entry_idx}] missing hardware_input_events/input_events/hardware_telemetry.events",
            )
        ]
    if len(events) == 0:
        return 0, [("EMPTY_HARDWARE_TELEMETRY", f"entry[{entry_idx}] hardware input event list is empty")]

    issues: list[tuple[str, str]] = []
    valid_count = 0
    for idx, event in enumerate(events):
        if not isinstance(event, Mapping):
            issues.append(("INVALID_HARDWARE_EVENT", f"entry[{entry_idx}].event[{idx}] is not a mapping"))
            continue
        raw_action = (
            event.get("kind") or event.get("action") or event.get("type") or event.get("event_type")
        )
        raw_backend = (
            event.get("backend") or event.get("source") or event.get("driver") or event.get("method")
        )
        action = str(raw_action).strip().lower() if raw_action is not None else ""
        backend = str(raw_backend).strip().lower() if raw_backend is not None else ""

        action_ok = action in VALID_HARDWARE_ACTIONS
        if not action_ok:
            issues.append(
                (
                    "INVALID_HARDWARE_ACTION",
                    f"entry[{entry_idx}].event[{idx}] action '{action or '<missing>'}' is not a genuine OS hardware action",
                )
            )
        if not backend:
            backend_ok = False
            issues.append(
                (
                    "MISSING_HARDWARE_BACKEND",
                    f"entry[{entry_idx}].event[{idx}] is missing backend/source/driver/method",
                )
            )
        elif backend in BANNED_BACKENDS or backend not in EXTENDED_VALID_HARDWARE_BACKENDS:
            backend_ok = False
            issues.append(
                (
                    "INVALID_HARDWARE_BACKEND",
                    f"entry[{entry_idx}].event[{idx}] backend '{backend}' is not a genuine OS hardware backend",
                )
            )
        else:
            backend_ok = True

        if action_ok and backend_ok:
            valid_count += 1

    return valid_count, issues


def _parse_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    return fval if math.isfinite(fval) else None


def _extract_trajectory_points(entry: Mapping[str, Any]) -> list[tuple[float, float, float | None]]:
    raw_points: Any = None
    for key in ("cursor_trajectory", "pointer_trajectory", "trajectory"):
        if isinstance(entry.get(key), list):
            raw_points = entry[key]
            break

    points: list[tuple[float, float, float | None]] = []
    if isinstance(raw_points, list):
        for pt in raw_points:
            if not isinstance(pt, Mapping):
                continue
            x = _parse_float(pt.get("x"))
            y = _parse_float(pt.get("y"))
            t = _parse_float(pt.get("t_ms") if "t_ms" in pt else pt.get("ts_ms", pt.get("t")))
            if x is not None and y is not None:
                points.append((x, y, t))
        return points

    events = _extract_hardware_events(entry) or []
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        action = str(ev.get("kind") or ev.get("action") or ev.get("type") or "").strip().lower()
        if action not in POINTER_ACTIONS:
            continue
        x = _parse_float(ev.get("x"))
        y = _parse_float(ev.get("y"))
        t = _parse_float(ev.get("t_ms") if "t_ms" in ev else ev.get("ts_ms", ev.get("t")))
        if x is not None and y is not None:
            points.append((x, y, t))
    return points


def _has_pointer_actions(entry: Mapping[str, Any]) -> bool:
    events = _extract_hardware_events(entry) or []
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        action = str(ev.get("kind") or ev.get("action") or ev.get("type") or "").strip().lower()
        if action in POINTER_ACTIONS:
            return True
    return False


def _validate_trajectory(
    entry: Mapping[str, Any],
    entry_idx: int,
    *,
    strict: bool,
    max_step_px: float = DEFAULT_MAX_STEP_PX,
    max_velocity_px_per_ms: float = DEFAULT_MAX_VELOCITY_PX_PER_MS,
) -> tuple[int, list[tuple[str, str]]]:
    points = _extract_trajectory_points(entry)
    issues: list[tuple[str, str]] = []
    has_pointer = _has_pointer_actions(entry)

    if has_pointer and len(points) < 2 and strict:
        issues.append(
            (
                "MISSING_CURSOR_TRAJECTORY",
                f"entry[{entry_idx}] has pointer actions but fewer than 2 trajectory points in strict mode",
            )
        )
        return len(points), issues

    for idx in range(1, len(points)):
        x0, y0, t0 = points[idx - 1]
        x1, y1, t1 = points[idx]
        dist = math.hypot(x1 - x0, y1 - y0)

        if dist > max_step_px:
            issues.append(
                (
                    "DISCONTINUOUS_TRAJECTORY",
                    f"entry[{entry_idx}] trajectory jump of {dist:.1f}px between point[{idx - 1}] and point[{idx}] exceeds {max_step_px:.1f}px",
                )
            )

        if t0 is not None and t1 is not None:
            dt = t1 - t0
            if dt <= 0 and dist > 0:
                issues.append(
                    (
                        "NON_MONOTONIC_TRAJECTORY_TIME",
                        f"entry[{entry_idx}] non-monotonic timestamp delta ({dt}ms) across {dist:.1f}px move",
                    )
                )
            elif dt > 0:
                velocity = dist / dt
                if velocity > max_velocity_px_per_ms:
                    issues.append(
                        (
                            "IMPLAUSIBLE_TRAJECTORY_VELOCITY",
                            f"entry[{entry_idx}] cursor velocity {velocity:.2f}px/ms exceeds {max_velocity_px_per_ms:.2f}px/ms",
                        )
                    )

    return len(points), issues


def _validate_capture_files(entry: Mapping[str, Any], entry_idx: int, base_dir: Path) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    pre_rel = entry.get("pre_capture_path") or entry.get("pre_frame")
    post_rel = entry.get("post_capture_path") or entry.get("post_frame")
    if not pre_rel and not post_rel:
        return issues

    if not isinstance(pre_rel, str) or not isinstance(post_rel, str):
        issues.append(
            (
                "MISSING_CAPTURE_PAIR",
                f"entry[{entry_idx}] must specify both pre_capture_path and post_capture_path when referencing frames",
            )
        )
        return issues

    pre_path = Path(pre_rel) if Path(pre_rel).is_absolute() else (base_dir / pre_rel)
    post_path = Path(post_rel) if Path(post_rel).is_absolute() else (base_dir / post_rel)

    if not pre_path.is_file() or not post_path.is_file():
        issues.append(
            (
                "MISSING_CAPTURE_FILE",
                f"entry[{entry_idx}] referenced capture frame not found (pre='{pre_path}', post='{post_path}')",
            )
        )
        return issues

    pre_digest = _sha256_file(pre_path)
    post_digest = _sha256_file(post_path)

    if pre_digest == post_digest:
        issues.append(
            (
                "IDENTICAL_CAPTURE_FRAMES",
                f"entry[{entry_idx}] pre and post capture frames on disk are byte-identical ({pre_digest[:12]})",
            )
        )

    declared_pre = entry.get("pre_capture_sha256")
    if isinstance(declared_pre, str) and declared_pre.strip() and declared_pre.strip() != pre_digest:
        issues.append(
            (
                "CAPTURE_SHA256_MISMATCH",
                f"entry[{entry_idx}] pre_capture_sha256 does not match on-disk frame '{pre_path.name}'",
            )
        )

    declared_post = entry.get("post_capture_sha256")
    if isinstance(declared_post, str) and declared_post.strip() and declared_post.strip() != post_digest:
        issues.append(
            (
                "CAPTURE_SHA256_MISMATCH",
                f"entry[{entry_idx}] post_capture_sha256 does not match on-disk frame '{post_path.name}'",
            )
        )

    return issues


def _validate_receipt_chain(entries: Sequence[Mapping[str, Any]]) -> tuple[bool, list[tuple[str, str]]]:
    if not entries:
        return False, [("EMPTY_CHAIN", "no receipt entries to verify SHA-256 chain")]

    issues: list[tuple[str, str]] = []
    expected_prev = GENESIS_PREV_HASH

    for idx, entry in enumerate(entries):
        declared_hash: str | None = None
        for key in _CHAIN_HASH_KEYS:
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                declared_hash = val.strip()
                break

        declared_prev = entry.get("prev_hash")
        if not isinstance(declared_prev, str) or not declared_prev.strip():
            issues.append(("MISSING_PREV_HASH", f"entry[{idx}] missing prev_hash in receipt chain"))
            continue

        if declared_prev.strip() != expected_prev:
            issues.append(
                (
                    "BROKEN_HASH_CHAIN",
                    f"entry[{idx}] prev_hash '{declared_prev.strip()[:12]}' != expected '{expected_prev[:12]}'",
                )
            )

        if declared_hash is None:
            issues.append(("MISSING_CHAIN_HASH", f"entry[{idx}] missing chain_hash/entry_sha256/receipt_sha256"))
            continue

        computed = compute_receipt_chain_hash(entry, declared_prev.strip())
        if declared_hash != computed:
            issues.append(
                (
                    "TAMPERED_RECEIPT_HASH",
                    f"entry[{idx}] chain_hash '{declared_hash[:12]}' != computed '{computed[:12]}'",
                )
            )

        expected_prev = declared_hash

    return len(issues) == 0, issues


def audit_capture_bundle(
    target: Path | str,
    *,
    strict: bool = False,
    max_step_px: float = DEFAULT_MAX_STEP_PX,
    max_velocity_px_per_ms: float = DEFAULT_MAX_VELOCITY_PX_PER_MS,
) -> PurityAuditReport:
    """Audit a local `.ops/captures/` directory or receipt bundle (fail-closed exit 3)."""
    target_path = Path(target)
    entries, base_dir, load_errors = _load_bundle_entries(target_path)

    violations: list[str] = [code for code, _ in load_errors]
    reasons: list[str] = [msg for _, msg in load_errors]

    if not entries:
        return PurityAuditReport(
            ok=False,
            exit_code=INPUT_PURITY_EXIT_CODE,
            target_path=str(target_path),
            entries_audited=0,
            hardware_event_count=0,
            trajectory_points_checked=0,
            chain_verified=False,
            shortcut_bypass_detected=False,
            violations=tuple(dict.fromkeys(violations or ["EMPTY_BUNDLE"])),
            reasons=tuple(reasons or ["no receipt entries found"]),
        )

    total_hw_events = 0
    total_traj_points = 0
    shortcut_bypass_detected = False
    critic_verdicts: list[dict[str, Any]] = []

    for idx, entry in enumerate(entries):
        shortcut_hits = _scan_all_shortcuts(entry)
        if shortcut_hits:
            shortcut_bypass_detected = True
            for code, msg in shortcut_hits:
                violations.append(code)
                reasons.append(f"entry[{idx}]: {msg}")

        hw_count, hw_issues = _validate_entry_hardware_events(entry, idx)
        total_hw_events += hw_count
        for code, msg in hw_issues:
            violations.append(code)
            reasons.append(msg)

        traj_count, traj_issues = _validate_trajectory(
            entry,
            idx,
            strict=strict,
            max_step_px=max_step_px,
            max_velocity_px_per_ms=max_velocity_px_per_ms,
        )
        total_traj_points += traj_count
        for code, msg in traj_issues:
            violations.append(code)
            reasons.append(msg)

        _, _, _, delta_violations = _validate_visual_delta(entry)
        for msg in delta_violations:
            violations.append(msg.split(":", 1)[0])
            reasons.append(f"entry[{idx}]: {msg}")

        for code, msg in _validate_capture_files(entry, idx, base_dir):
            violations.append(code)
            reasons.append(msg)

        before_frame: Path | None = None
        after_frame: Path | None = None
        pre_rel = (
            entry.get("before_frame")
            or entry.get("pre_capture_path")
            or entry.get("pre_frame")
        )
        post_rel = (
            entry.get("after_frame")
            or entry.get("post_capture_path")
            or entry.get("post_frame")
        )
        if isinstance(pre_rel, str) and pre_rel.strip() and isinstance(post_rel, str) and post_rel.strip():
            pre_path = Path(pre_rel) if Path(pre_rel).is_absolute() else (base_dir / pre_rel)
            post_path = Path(post_rel) if Path(post_rel).is_absolute() else (base_dir / post_rel)
            if (
                pre_path.is_file()
                and post_path.is_file()
                and pre_path.suffix.lower() == ".png"
                and post_path.suffix.lower() == ".png"
            ):
                try:
                    with pre_path.open("rb") as fh_pre, post_path.open("rb") as fh_post:
                        is_real_png = (
                            fh_pre.read(8) == b"\x89PNG\r\n\x1a\n"
                            and fh_post.read(8) == b"\x89PNG\r\n\x1a\n"
                        )
                except OSError:
                    is_real_png = False
                if is_real_png:
                    before_frame = pre_path
                    after_frame = post_path

        frame_seq: list[Path] | None = None
        raw_frames = entry.get("frames") if "frames" in entry else entry.get("anim_frames")
        if isinstance(raw_frames, list):
            resolved_frames: list[Path] = []
            for f_item in raw_frames:
                if not isinstance(f_item, str) or not f_item.strip():
                    continue
                f_path = Path(f_item) if Path(f_item).is_absolute() else (base_dir / f_item)
                if not f_path.is_file():
                    violations.append("MISSING_CAPTURE_FILE")
                    reasons.append(f"entry[{idx}] referenced sequence frame not found: '{f_path}'")
                elif f_path.suffix.lower() == ".png":
                    resolved_frames.append(f_path)
            frame_seq = resolved_frames

        mp4_path: Path | None = None
        raw_mp4 = entry.get("mp4_path")
        if isinstance(raw_mp4, str) and raw_mp4.strip():
            candidate_mp4 = Path(raw_mp4) if Path(raw_mp4).is_absolute() else (base_dir / raw_mp4)
            mp4_path = candidate_mp4

        audio_clip: Path | None = None
        audio_rel = entry.get("audio_clip_path") or entry.get("audio_path") or entry.get("audio_clip")
        if isinstance(audio_rel, str) and audio_rel.strip():
            audio_path = Path(audio_rel) if Path(audio_rel).is_absolute() else (base_dir / audio_rel)
            if not audio_path.is_file():
                violations.append("MISSING_AUDIO_FILE")
                reasons.append(f"entry[{idx}] referenced audio clip not found: '{audio_path}'")
            elif audio_path.suffix.lower() == ".wav":
                audio_clip = audio_path

        has_visual_inputs = (
            before_frame is not None
            or after_frame is not None
            or frame_seq is not None
            or mp4_path is not None
        )
        require_audio_richness = bool(
            strict
            or entry.get("require_audio_richness")
            or entry.get("require_orchestral_richness")
        )

        critic_verdict = run_adversarial_anti_hollowing_critic(
            before_frame=before_frame,
            after_frame=after_frame,
            frames=frame_seq,
            mp4_path=mp4_path,
            audio_clip=audio_clip,
            window_meta=entry.get("window_meta") or entry.get("target_window") or entry,
            payload=entry,
            enforce_privacy_rail=False,
            require_visual_mutation=has_visual_inputs,
            require_audio=(audio_clip is not None),
            require_audio_richness=require_audio_richness,
            reject_clipping=True,
        )
        critic_verdicts.append(critic_verdict.to_dict())
        if not critic_verdict.ok:
            violations.extend(critic_verdict.defects)
            reasons.extend(f"entry[{idx}]: {reason}" for reason in critic_verdict.reasons)
        if critic_verdict.shortcut_bypass_detected:
            shortcut_bypass_detected = True

    chain_ok, chain_issues = _validate_receipt_chain(entries)
    for code, msg in chain_issues:
        violations.append(code)
        reasons.append(msg)

    ok = len(violations) == 0 and chain_ok and not shortcut_bypass_detected
    return PurityAuditReport(
        ok=ok,
        exit_code=0 if ok else INPUT_PURITY_EXIT_CODE,
        target_path=str(target_path),
        entries_audited=len(entries),
        hardware_event_count=total_hw_events,
        trajectory_points_checked=total_traj_points,
        chain_verified=chain_ok,
        shortcut_bypass_detected=shortcut_bypass_detected,
        violations=tuple(dict.fromkeys(violations)),
        reasons=tuple(reasons),
        multimodal_critic_verdicts=tuple(critic_verdicts),
    )
