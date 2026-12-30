"""Canon Law 1: Hardware-Input Trajectory Recorder -> SmartScript v2 Auto-Crystallizer.

Records genuine OS hardware-input + hosted Vision landmark trajectories into
``.ops/trajectory_wal.jsonl`` (fail-closed via ``verify_input_purity``), and
auto-graduates repeated verified trajectories into SHA-256-sealed
``smartscript.v2`` Vision-Motor skills with mandatory ``deopt_policy``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityVerdict,
    InputPurityViolation,
    verify_input_purity,
)

SMARTSCRIPT_SCHEMA_VERSION: str = "smartscript.v2"
DEFAULT_WAL_PATH: Path = Path(".ops/trajectory_wal.jsonl")
DEFAULT_OUT_DIR: Path = Path(".ops/smartscripts")
DEFAULT_MIN_OCCURRENCES: int = 2

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sanitize_skill_filename(skill_id: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", skill_id.strip()).strip("._-")
    return cleaned or "unnamed_skill"


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize a mapping deterministically for SHA-256 sealing."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def compute_skill_sha256(skill_payload: Mapping[str, Any]) -> str:
    """Compute the canonical SHA-256 hex digest of a SmartScript v2 payload."""
    body = {k: v for k, v in skill_payload.items() if k != "content_sha256"}
    return hashlib.sha256(canonical_json_bytes(body)).hexdigest()


def verify_skill_seal(skill_dict: Mapping[str, Any]) -> bool:
    """Return True iff ``skill_dict['content_sha256']`` matches its canonical SHA-256 digest."""
    if not isinstance(skill_dict, Mapping):
        return False
    expected = skill_dict.get("content_sha256")
    if not isinstance(expected, str) or not _HEX64_RE.fullmatch(expected):
        return False
    return compute_skill_sha256(skill_dict) == expected


def _build_default_deopt_policy() -> dict[str, Any]:
    return {
        "on_landmark_miss": "deopt_to_vision_loop",
        "max_consecutive_misses": 1,
        "require_pixel_delta": True,
        "vision_model": MODEL_SLUG_JEV_1_16_0,
    }


def _extract_steps(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_steps = entry.get("steps")
    if isinstance(raw_steps, list) and raw_steps:
        return [dict(s) if isinstance(s, Mapping) else {"value": s} for s in raw_steps]

    hw_events = entry.get("hardware_input_events")
    if not isinstance(hw_events, list):
        hw_events = entry.get("input_events")
    if not isinstance(hw_events, list):
        hw_tel = entry.get("hardware_telemetry")
        if isinstance(hw_tel, Mapping) and isinstance(hw_tel.get("events"), list):
            hw_events = hw_tel["events"]
        else:
            hw_events = []

    landmarks = entry.get("landmarks") if isinstance(entry.get("landmarks"), list) else []
    steps: list[dict[str, Any]] = []
    for idx, ev in enumerate(hw_events):
        step: dict[str, Any] = {
            "step_index": idx,
            "hardware_event": dict(ev) if isinstance(ev, Mapping) else {"event": ev},
        }
        if idx < len(landmarks):
            step["vision_landmark"] = landmarks[idx]
        steps.append(step)
    return steps


def _resolve_skill_id(entry: Mapping[str, Any]) -> str:
    val = entry.get("skill_id")
    if isinstance(val, str) and val.strip():
        return val.strip()
    sig = _resolve_task_signature(entry)
    return f"skill_{hashlib.sha256(sig.encode('utf-8')).hexdigest()[:12]}"


def _resolve_task_signature(entry: Mapping[str, Any]) -> str:
    val = entry.get("task_signature")
    if isinstance(val, str) and val.strip():
        return val.strip()
    steps = _extract_steps(entry)
    return f"sig_{hashlib.sha256(canonical_json_bytes({'steps': steps})).hexdigest()[:16]}"


@dataclass(frozen=True)
class CrystallizationResult:
    """Result summary emitted by ``MotorCrystallizer.crystallize``."""

    graduated_skills: tuple[dict[str, Any], ...]
    skill_paths: tuple[Path, ...]
    skipped_signatures: tuple[str, ...]
    total_trajectories: int
    verified_trajectories: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "schema_version": SMARTSCRIPT_SCHEMA_VERSION,
            "vision_model": MODEL_SLUG_JEV_1_16_0,
            "total_trajectories": self.total_trajectories,
            "verified_trajectories": self.verified_trajectories,
            "graduated_count": len(self.graduated_skills),
            "graduated_skills": list(self.graduated_skills),
            "skill_paths": [str(p) for p in self.skill_paths],
            "skipped_signatures": list(self.skipped_signatures),
        }


class TrajectoryRecorder:
    """Fail-closed JSONL WAL recorder for Canon Law 1 verified trajectories."""

    def __init__(self, wal_path: Path | str = DEFAULT_WAL_PATH) -> None:
        self.wal_path = Path(wal_path)

    def record(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        """Validate ``entry`` against Canon Law 1 purity and append it to the WAL."""
        verdict: InputPurityVerdict = verify_input_purity(entry)
        if not verdict.ok:
            raise InputPurityViolation(verdict)

        stored: dict[str, Any] = dict(entry)
        stored.setdefault("recorded_utc", _utc_now_iso())
        stored.setdefault("vision_model", MODEL_SLUG_JEV_1_16_0)
        stored["purity_verdict"] = verdict.to_dict()

        self.wal_path.parent.mkdir(parents=True, exist_ok=True)
        with self.wal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(stored, sort_keys=True, separators=(",", ":")) + "\n")
        return stored

    def read_all(self) -> list[dict[str, Any]]:
        """Read all trajectory JSON objects from the WAL."""
        if not self.wal_path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for line_no, raw in enumerate(self.wal_path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise InputPurityViolation(
                    InputPurityVerdict(
                        ok=False,
                        exit_code=INPUT_PURITY_EXIT_CODE,
                        violations=("MALFORMED_WAL_LINE",),
                        reason=f"MALFORMED_WAL_LINE: invalid JSON at {self.wal_path}:{line_no} ({exc.msg})",
                        hardware_event_count=0,
                        pixel_delta=0.0,
                        pre_capture_sha256=None,
                        post_capture_sha256=None,
                    )
                ) from exc
            if not isinstance(parsed, dict):
                raise InputPurityViolation(
                    InputPurityVerdict(
                        ok=False,
                        exit_code=INPUT_PURITY_EXIT_CODE,
                        violations=("MALFORMED_WAL_LINE",),
                        reason=f"MALFORMED_WAL_LINE: expected JSON object at {self.wal_path}:{line_no}",
                        hardware_event_count=0,
                        pixel_delta=0.0,
                        pre_capture_sha256=None,
                        post_capture_sha256=None,
                    )
                )
            entries.append(parsed)
        return entries


def record_trajectory_entry(
    entry: Mapping[str, Any],
    wal_path: Path | str = DEFAULT_WAL_PATH,
) -> dict[str, Any]:
    """Convenience helper to record a single verified trajectory to ``wal_path``."""
    return TrajectoryRecorder(wal_path=wal_path).record(entry)


class MotorCrystallizer:
    """Auto-graduates repeated verified WAL trajectories into SmartScript v2 skills."""

    def __init__(
        self,
        wal_path: Path | str = DEFAULT_WAL_PATH,
        out_dir: Path | str = DEFAULT_OUT_DIR,
        min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
    ) -> None:
        if min_occurrences < 1:
            raise ValueError(f"min_occurrences must be >= 1, got {min_occurrences}")
        self.wal_path = Path(wal_path)
        self.out_dir = Path(out_dir)
        self.min_occurrences = min_occurrences

    def crystallize(
        self,
        *,
        skill_id: str | None = None,
        write: bool = True,
    ) -> CrystallizationResult:
        """Re-verify every WAL trajectory fail-closed and graduate qualifying skills."""
        entries = TrajectoryRecorder(self.wal_path).read_all()
        verified: list[tuple[dict[str, Any], InputPurityVerdict]] = []

        for entry in entries:
            verdict = verify_input_purity(entry)
            if not verdict.ok:
                raise InputPurityViolation(verdict)
            if skill_id is not None and _resolve_skill_id(entry) != skill_id:
                continue
            verified.append((entry, verdict))

        grouped: dict[tuple[str, str], list[tuple[dict[str, Any], InputPurityVerdict]]] = defaultdict(list)
        for entry, verdict in verified:
            key = (_resolve_skill_id(entry), _resolve_task_signature(entry))
            grouped[key].append((entry, verdict))

        graduated_skills: list[dict[str, Any]] = []
        skill_paths: list[Path] = []
        skipped_signatures: list[str] = []

        for (grp_skill_id, grp_sig), items in grouped.items():
            if len(items) < self.min_occurrences:
                skipped_signatures.append(grp_sig)
                continue

            canonical_entry = items[0][0]
            verdicts = [v for _, v in items]
            pre_hashes: list[str] = [v.pre_capture_sha256 for v in verdicts if v.pre_capture_sha256]
            post_hashes: list[str] = [v.post_capture_sha256 for v in verdicts if v.post_capture_sha256]

            skill_payload: dict[str, Any] = {
                "schema_version": SMARTSCRIPT_SCHEMA_VERSION,
                "skill_id": grp_skill_id,
                "task_signature": grp_sig,
                "created_utc": _utc_now_iso(),
                "source_trajectory_count": len(items),
                "vision_model": MODEL_SLUG_JEV_1_16_0,
                "steps": _extract_steps(canonical_entry),
                "deopt_policy": _build_default_deopt_policy(),
                "purity_receipt": {
                    "canon_law_1_verified": True,
                    "verified_trajectory_count": len(items),
                    "total_hardware_events": sum(v.hardware_event_count for v in verdicts),
                    "pre_capture_sha256s": pre_hashes,
                    "post_capture_sha256s": post_hashes,
                },
            }
            skill_payload["content_sha256"] = compute_skill_sha256(skill_payload)
            graduated_skills.append(skill_payload)

            if write:
                self.out_dir.mkdir(parents=True, exist_ok=True)
                out_path = self.out_dir / f"{_sanitize_skill_filename(grp_skill_id)}.smartscript.v2.json"
                out_path.write_text(json.dumps(skill_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                skill_paths.append(out_path)

        return CrystallizationResult(
            graduated_skills=tuple(graduated_skills),
            skill_paths=tuple(skill_paths),
            skipped_signatures=tuple(skipped_signatures),
            total_trajectories=len(entries),
            verified_trajectories=len(verified),
        )


def crystallize_trajectories(
    wal_path: Path | str = DEFAULT_WAL_PATH,
    out_dir: Path | str = DEFAULT_OUT_DIR,
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
    *,
    skill_id: str | None = None,
    write: bool = True,
) -> CrystallizationResult:
    """Convenience helper to crystallize trajectories from ``wal_path`` into ``out_dir``."""
    return MotorCrystallizer(
        wal_path=wal_path,
        out_dir=out_dir,
        min_occurrences=min_occurrences,
    ).crystallize(skill_id=skill_id, write=write)


__all__: Sequence[str] = (
    "DEFAULT_MIN_OCCURRENCES",
    "DEFAULT_OUT_DIR",
    "DEFAULT_WAL_PATH",
    "SMARTSCRIPT_SCHEMA_VERSION",
    "CrystallizationResult",
    "MotorCrystallizer",
    "TrajectoryRecorder",
    "canonical_json_bytes",
    "compute_skill_sha256",
    "crystallize_trajectories",
    "record_trajectory_entry",
    "verify_skill_seal",
)
