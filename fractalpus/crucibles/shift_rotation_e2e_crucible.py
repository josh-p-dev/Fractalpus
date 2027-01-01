"""ZS-2 End-to-End Shift Rotation Crucible (pure Python 3.10+ stdlib).

Verifies the full 4-stage shift-rotation lifecycle with zero silent fallbacks:
  1. ``handoff_prewarm`` — runs ``handoff_prewarm.run_prewarm_sync`` and checks
     the prewarm cache index (plus explicit ``transcript_dir`` validity when given).
  2. ``s0_harvest_and_synthesis`` — runs ``harvest_session_s0`` and
     ``synthesize_lossless_shift_handoff`` and asserts non-empty harvest/markdown.
  3. ``shift_rotation_artifacts`` — verifies ``SHIFT_HANDOFF.md``,
     ``SHIFT_HANDOFF.json``, and ``SHIFT_HANDOFF_INDEX.json`` exist, are non-empty,
     parse as JSON dicts, match ``outgoing_cid`` and ``anchor_digest``, and
     contain all mandatory sections.
  4. ``successor_hydration`` — hydrates successor state from the written artifacts,
     runs ``HandoffFidelityVerifier().verify(...)``, checks anchor digest equality,
     verbatim user turns preservation, mandatory sections, and rejects silent S2
     fallback when ``live_s2=True``.
"""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.consolidation.full_session_handoff_organ import (
    _MANDATORY_SECTIONS,
    harvest_session_s0,
    synthesize_lossless_shift_handoff,
)
from fractalpus.consolidation.handoff_prewarm import (
    handoff_cache_dir,
    run_prewarm_sync,
)
from fractalpus.epistemic.handoff_fidelity_verifier import HandoffFidelityVerifier

SCHEMA_VERSION = "ShiftRotationE2ECrucibleV1"
ORGAN_ID = "fractalpus.crucibles.shift_rotation_e2e_crucible"

__all__ = [
    "ORGAN_ID",
    "SCHEMA_VERSION",
    "ShiftRotationCrucibleReceipt",
    "run_shift_rotation_e2e_crucible",
    "verify_hydrated_handoff_dir",
]


@dataclass
class ShiftRotationCrucibleReceipt:
    """Structured receipt emitted by the shift-rotation E2E crucible."""

    ok: bool
    schema_version: str = SCHEMA_VERSION
    organ_id: str = ORGAN_ID
    stage_timings_ms: dict[str, float] = field(default_factory=dict)
    stages: dict[str, dict[str, Any]] = field(default_factory=dict)
    anchor_digest: str = ""
    fidelity_check: dict[str, Any] = field(default_factory=dict)
    zero_fallback_verified: bool = False
    errors: list[str] = field(default_factory=list)
    outgoing_cid: str = ""
    successor_cid: str = ""
    artifact_paths: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "schema_version": self.schema_version,
            "organ_id": self.organ_id,
            "stage_timings_ms": dict(self.stage_timings_ms),
            "stages": dict(self.stages),
            "anchor_digest": self.anchor_digest,
            "fidelity_check": dict(self.fidelity_check),
            "zero_fallback_verified": bool(self.zero_fallback_verified),
            "errors": list(self.errors),
            "outgoing_cid": self.outgoing_cid,
            "successor_cid": self.successor_cid,
            "artifact_paths": dict(self.artifact_paths),
        }


def _load_json_dict(path: Path, label: str) -> tuple[dict[str, Any] | None, str | None]:
    """Read and parse a JSON file, ensuring it is a non-empty dict."""
    if not path.is_file():
        return None, f"{label} missing: {path}"
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return None, f"{label} unreadable ({path}): {type(exc).__name__}: {exc}"
    if not raw_text.strip():
        return None, f"{label} is empty: {path}"
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, f"{label} invalid JSON ({path}): {exc}"
    if not isinstance(parsed, dict):
        return None, f"{label} expected JSON object, got {type(parsed).__name__}"
    return parsed, None


def verify_hydrated_handoff_dir(
    handoff_dir: Path | str,
    *,
    expected_anchor_digest: str | None = None,
    expected_outgoing_cid: str | None = None,
) -> dict[str, Any]:
    """Verify a hydrated shift-handoff artifact directory for integrity and fidelity.

    Checks:
      - ``SHIFT_HANDOFF.md``, ``SHIFT_HANDOFF.json``, and ``SHIFT_HANDOFF_INDEX.json``
        exist and are non-empty.
      - JSON files parse as dicts.
      - All mandatory sections from ``full_session_handoff_organ._MANDATORY_SECTIONS``
        are present in ``SHIFT_HANDOFF.md``.
      - ``outgoing_cid`` and ``s0.anchor_digest`` match expectations when supplied.
      - ``HandoffFidelityVerifier().verify(s0=s0, handoff_markdown=md_text)`` passes.
    """
    hdir = Path(handoff_dir)
    md_path = hdir / "SHIFT_HANDOFF.md"
    json_path = hdir / "SHIFT_HANDOFF.json"
    index_path = hdir / "SHIFT_HANDOFF_INDEX.json"

    errors: list[str] = []
    md_text = ""

    if not md_path.is_file():
        errors.append(f"SHIFT_HANDOFF.md missing: {md_path}")
    else:
        try:
            md_text = md_path.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"SHIFT_HANDOFF.md unreadable: {type(exc).__name__}: {exc}")
        if not md_text.strip():
            errors.append(f"SHIFT_HANDOFF.md is empty: {md_path}")

    handoff_payload, json_err = _load_json_dict(json_path, "SHIFT_HANDOFF.json")
    if json_err:
        errors.append(json_err)

    index_payload, index_err = _load_json_dict(index_path, "SHIFT_HANDOFF_INDEX.json")
    if index_err:
        errors.append(index_err)

    missing_sections: list[str] = []
    if md_text:
        missing_sections = [sec for sec in _MANDATORY_SECTIONS if sec not in md_text]
        if missing_sections:
            errors.append(
                "SHIFT_HANDOFF.md missing mandatory section(s): "
                + ", ".join(missing_sections)
            )

    actual_outgoing_cid = ""
    actual_anchor_digest = ""
    fidelity_dict: dict[str, Any] = {}

    if handoff_payload is not None:
        actual_outgoing_cid = str(handoff_payload.get("outgoing_cid") or "")
        s0_raw = handoff_payload.get("s0")
        s0: Mapping[str, Any] = s0_raw if isinstance(s0_raw, Mapping) else {}
        actual_anchor_digest = str(s0.get("anchor_digest") or "")

        if expected_outgoing_cid is not None and actual_outgoing_cid != expected_outgoing_cid:
            errors.append(
                f"outgoing_cid mismatch: expected {expected_outgoing_cid!r}, "
                f"got {actual_outgoing_cid!r}"
            )

        if expected_anchor_digest is not None and actual_anchor_digest != expected_anchor_digest:
            errors.append(
                f"anchor_digest mismatch: expected {expected_anchor_digest!r}, "
                f"got {actual_anchor_digest!r}"
            )

        if md_text:
            try:
                verifier = HandoffFidelityVerifier()
                report = verifier.verify(s0=s0, handoff_markdown=md_text)
                fidelity_dict = report.to_dict()
                if not report.passed:
                    errors.append(f"fidelity verification failed: {report.summary}")
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    f"HandoffFidelityVerifier raised {type(exc).__name__}: {exc}"
                )

    ok = len(errors) == 0
    return {
        "ok": ok,
        "handoff_dir": str(hdir),
        "outgoing_cid": actual_outgoing_cid,
        "anchor_digest": actual_anchor_digest,
        "missing_sections": missing_sections,
        "fidelity_check": fidelity_dict,
        "index_loaded": index_payload is not None,
        "errors": errors,
        "artifact_paths": {
            "md": str(md_path),
            "json": str(json_path),
            "index": str(index_path),
        },
    }


def _is_s2_silent_fallback(s2_status: str) -> bool:
    low = (s2_status or "").strip().lower()
    if not low:
        return True
    fallback_markers = ("fallback", "error", "failed", "skipped", "disabled")
    return any(marker in low for marker in fallback_markers)


def run_shift_rotation_e2e_crucible(
    *,
    ws_root: Path | str | None = None,
    transcript_dir: Path | str | None = None,
    outgoing_cid: str = "zs2-outgoing-crucible",
    successor_cid: str = "zs2-successor-crucible",
    output_dir: Path | str | None = None,
    live_s2: bool = False,
    live_s1: bool = False,
    extra_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute the 4-stage ZS-2 shift-rotation E2E crucible.

    Never swallows exceptions into a green pass. Any stage failure sets
    ``ok=False``, ``zero_fallback_verified=False``, and records explicit error
    messages in ``errors``.
    """
    ws = Path(ws_root).resolve() if ws_root is not None else Path.cwd().resolve()
    t_dir_explicit = transcript_dir is not None
    t_dir = Path(transcript_dir) if transcript_dir is not None else None

    if output_dir is not None:
        out_dir = Path(output_dir)
    else:
        out_dir = Path(tempfile.mkdtemp(prefix="zs2_shift_rotation_crucible_"))

    errors: list[str] = []
    stages: dict[str, dict[str, Any]] = {}
    stage_timings_ms: dict[str, float] = {}
    anchor_digest = ""
    fidelity_check: dict[str, Any] = {}
    artifact_paths: dict[str, str] = {}
    s0_data: dict[str, Any] = {}
    synth_receipt: dict[str, Any] = {}
    zero_fallback_verified = True

    # ------------------------------------------------------------------
    # Stage 1: handoff_prewarm
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    stage1_errors: list[str] = []
    stage1_info: dict[str, Any] = {}
    try:
        if t_dir_explicit:
            assert t_dir is not None
            if not t_dir.is_dir():
                stage1_errors.append(f"explicit transcript_dir does not exist: {t_dir}")
            else:
                compact_file = t_dir / "transcript.jsonl"
                if not compact_file.is_file() or compact_file.stat().st_size == 0:
                    stage1_errors.append(
                        f"explicit transcript_dir missing or empty transcript.jsonl: {compact_file}"
                    )

        prewarm_res = run_prewarm_sync(
            ws,
            outgoing_cid,
            context_pct=75.0,
            step_index=1,
            force=True,
        )
        expected_cache = handoff_cache_dir(ws, outgoing_cid)
        index_path_str = str(prewarm_res.get("index_path") or "")
        index_exists = bool(index_path_str and Path(index_path_str).is_file())
        if not prewarm_res.get("ok"):
            stage1_errors.append(
                f"handoff_prewarm returned ok=False: {prewarm_res.get('error') or prewarm_res.get('status')}"
            )
        if not index_exists:
            stage1_errors.append(f"prewarm index_path missing: {index_path_str!r}")

        stage1_info = {
            "ok": len(stage1_errors) == 0,
            "status": prewarm_res.get("status"),
            "source": prewarm_res.get("source"),
            "cache_dir": str(expected_cache),
            "index_path": index_path_str,
            "index_exists": index_exists,
        }
        if stage1_errors:
            stage1_info["error"] = "; ".join(stage1_errors)
            errors.extend(f"[handoff_prewarm] {e}" for e in stage1_errors)
            zero_fallback_verified = False
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"
        stage1_info = {"ok": False, "error": msg}
        errors.append(f"[handoff_prewarm] {msg}")
        zero_fallback_verified = False

    stage_timings_ms["handoff_prewarm"] = round((time.perf_counter() - t0) * 1000.0, 3)
    stages["handoff_prewarm"] = stage1_info

    # ------------------------------------------------------------------
    # Stage 2: s0_harvest_and_synthesis
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    stage2_errors: list[str] = []
    stage2_info: dict[str, Any] = {}
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        s0_data = harvest_session_s0(
            outgoing_cid,
            transcript_dir=t_dir,
            extra_context=extra_context,
        )
        synth_res = synthesize_lossless_shift_handoff(
            outgoing_cid,
            out_dir,
            transcript_dir=t_dir,
            extra_context=extra_context,
            live_s2=live_s2,
            live_s1=live_s1,
        )
        synth_receipt = (
            dict(synth_res.get("receipt") or {})
            if isinstance(synth_res, Mapping)
            else {}
        )
        anchor_digest = str(
            synth_receipt.get("anchor_digest") or s0_data.get("anchor_digest") or ""
        )
        total_records = int(s0_data.get("total_records_harvested") or 0)
        verbatim_total = int(s0_data.get("verbatim_user_turns_total") or 0)
        s2_status = str(synth_receipt.get("s2_status") or "")
        s1_status = str(synth_receipt.get("s1_status") or "")
        handoff_md = str(synth_res.get("handoff_markdown") or "")

        if t_dir_explicit and total_records == 0:
            stage2_errors.append(
                f"total_records_harvested == 0 with explicit transcript_dir={t_dir}"
            )
        if not handoff_md.strip():
            stage2_errors.append("synthesize_lossless_shift_handoff produced empty handoff_markdown")
        if not anchor_digest:
            stage2_errors.append("anchor_digest is empty")

        stage2_info = {
            "ok": len(stage2_errors) == 0,
            "anchor_digest": anchor_digest,
            "total_records_harvested": total_records,
            "verbatim_user_turns_total": verbatim_total,
            "s2_status": s2_status,
            "s1_status": s1_status,
        }
        if stage2_errors:
            stage2_info["error"] = "; ".join(stage2_errors)
            errors.extend(f"[s0_harvest_and_synthesis] {e}" for e in stage2_errors)
            zero_fallback_verified = False
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"
        stage2_info = {"ok": False, "error": msg}
        errors.append(f"[s0_harvest_and_synthesis] {msg}")
        zero_fallback_verified = False

    stage_timings_ms["s0_harvest_and_synthesis"] = round((time.perf_counter() - t0) * 1000.0, 3)
    stages["s0_harvest_and_synthesis"] = stage2_info

    # ------------------------------------------------------------------
    # Stage 3: shift_rotation_artifacts
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    stage3_errors: list[str] = []
    stage3_info: dict[str, Any] = {}
    md_path = out_dir / "SHIFT_HANDOFF.md"
    json_path = out_dir / "SHIFT_HANDOFF.json"
    index_path = out_dir / "SHIFT_HANDOFF_INDEX.json"
    artifact_paths = {
        "md": str(md_path),
        "json": str(json_path),
        "index": str(index_path),
        "output_dir": str(out_dir),
    }

    try:
        md_text = ""
        if not md_path.is_file():
            stage3_errors.append(f"SHIFT_HANDOFF.md missing: {md_path}")
        else:
            md_text = md_path.read_text(encoding="utf-8")
            if not md_text.strip():
                stage3_errors.append(f"SHIFT_HANDOFF.md is empty: {md_path}")

        handoff_payload, j_err = _load_json_dict(json_path, "SHIFT_HANDOFF.json")
        if j_err:
            stage3_errors.append(j_err)

        index_payload, idx_err = _load_json_dict(index_path, "SHIFT_HANDOFF_INDEX.json")
        if idx_err:
            stage3_errors.append(idx_err)

        if handoff_payload is not None:
            file_cid = str(handoff_payload.get("outgoing_cid") or "")
            if file_cid != outgoing_cid:
                stage3_errors.append(
                    f"SHIFT_HANDOFF.json outgoing_cid mismatch: expected {outgoing_cid!r}, got {file_cid!r}"
                )
            file_s0 = handoff_payload.get("s0")
            file_digest = (
                str(file_s0.get("anchor_digest") or "")
                if isinstance(file_s0, Mapping)
                else ""
            )
            if anchor_digest and file_digest != anchor_digest:
                stage3_errors.append(
                    f"SHIFT_HANDOFF.json s0.anchor_digest mismatch: "
                    f"expected {anchor_digest!r}, got {file_digest!r}"
                )

        missing_sections = [sec for sec in _MANDATORY_SECTIONS if sec not in md_text] if md_text else list(_MANDATORY_SECTIONS)
        if missing_sections:
            stage3_errors.append(
                "SHIFT_HANDOFF.md missing mandatory section(s): " + ", ".join(missing_sections)
            )

        stage3_info = {
            "ok": len(stage3_errors) == 0,
            "md_exists": md_path.is_file(),
            "json_exists": json_path.is_file(),
            "index_exists": index_path.is_file(),
            "index_loaded": index_payload is not None,
            "missing_sections": missing_sections,
        }
        if stage3_errors:
            stage3_info["error"] = "; ".join(stage3_errors)
            errors.extend(f"[shift_rotation_artifacts] {e}" for e in stage3_errors)
            zero_fallback_verified = False
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"
        stage3_info = {"ok": False, "error": msg}
        errors.append(f"[shift_rotation_artifacts] {msg}")
        zero_fallback_verified = False

    stage_timings_ms["shift_rotation_artifacts"] = round((time.perf_counter() - t0) * 1000.0, 3)
    stages["shift_rotation_artifacts"] = stage3_info

    # ------------------------------------------------------------------
    # Stage 4: successor_hydration
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    stage4_errors: list[str] = []
    stage4_info: dict[str, Any] = {}
    try:
        hydration = verify_hydrated_handoff_dir(
            out_dir,
            expected_anchor_digest=anchor_digest or None,
            expected_outgoing_cid=outgoing_cid,
        )
        fidelity_check = dict(hydration.get("fidelity_check") or {})
        if not hydration.get("ok"):
            stage4_errors.extend(hydration.get("errors") or ["hydration verification failed"])

        if live_s2:
            s2_status = str(synth_receipt.get("s2_status") or "")
            if _is_s2_silent_fallback(s2_status):
                stage4_errors.append(
                    f"live_s2=True but s2_status indicates silent fallback/failure: {s2_status!r}"
                )

        stage4_info = {
            "ok": len(stage4_errors) == 0,
            "successor_cid": successor_cid,
            "anchor_digest": hydration.get("anchor_digest", ""),
            "missing_sections": hydration.get("missing_sections", []),
            "fidelity_passed": bool(fidelity_check.get("passed", False)),
        }
        if stage4_errors:
            stage4_info["error"] = "; ".join(stage4_errors)
            errors.extend(f"[successor_hydration] {e}" for e in stage4_errors)
            zero_fallback_verified = False
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"
        stage4_info = {"ok": False, "error": msg}
        errors.append(f"[successor_hydration] {msg}")
        zero_fallback_verified = False

    stage_timings_ms["successor_hydration"] = round((time.perf_counter() - t0) * 1000.0, 3)
    stages["successor_hydration"] = stage4_info

    overall_ok = (
        len(errors) == 0
        and all(bool(s.get("ok")) for s in stages.values())
    )
    if not overall_ok:
        zero_fallback_verified = False

    receipt = ShiftRotationCrucibleReceipt(
        ok=overall_ok,
        schema_version=SCHEMA_VERSION,
        organ_id=ORGAN_ID,
        stage_timings_ms=stage_timings_ms,
        stages=stages,
        anchor_digest=anchor_digest,
        fidelity_check=fidelity_check,
        zero_fallback_verified=zero_fallback_verified,
        errors=errors,
        outgoing_cid=outgoing_cid,
        successor_cid=successor_cid,
        artifact_paths=artifact_paths,
    )
    return receipt.to_dict()
