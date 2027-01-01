"""End-to-end Canon Law 1 verification pipeline.

Composes cryptographic render provenance verification, studio hardware input
and focus-isolation verification, and read-only UIA + pixel-hash fusion
matching into a single fail-closed receipt suitable for CI and CLI execution.

Pure Python stdlib only. Zero app-name hardcoding. Zero concurrency caps.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.crucibles.render_provenance_verifier import (
    ProvenanceVerificationResult,
    RenderProvenanceBundle,
    verify_render_provenance,
)
from fractalpus.crucibles.studio_hardware_verifier import (
    DEFAULT_ALLOWED_CAPTURE_PREFIXES,
    DEFAULT_DESKTOP_1_IDS,
    DeliverableArtifact,
    FocusTelemetryEvent,
    HardwareInputReceipt,
    HollowingRule,
    StudioRunEvidence,
    StudioVerificationReceipt,
    verify_studio_run,
)
from fractalpus.world_fabric.uia_pixel_fusion_matcher import (
    FusionMatchPolicy,
    FusionMatchVerdict,
    match_element_observation,
    match_snapshot_elements,
)

SCHEMA_VERSION: str = "1.0"
_STAGE_NAMES: tuple[str, ...] = ("provenance", "hardware", "uia_pixel_fusion")
_POLICY_FIELDS: frozenset[str] = frozenset(
    {
        "max_position_drift_px",
        "max_size_drift_px",
        "max_hamming_distance",
        "max_age_ms",
        "min_iou",
        "min_confidence",
        "hash_bit_width",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _elapsed_ms(started_at: float) -> float:
    return round((time.perf_counter() - started_at) * 1000.0, 3)


def _is_sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _is_non_bool_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class CanonLaw1StageVerdict:
    """Structured verdict for one stage of the Canon Law 1 pipeline."""

    stage: str
    passed: bool
    reasons: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "stage": self.stage,
            "passed": self.passed,
            "reasons": list(self.reasons),
            "details": dict(self.details),
            "latency_ms": self.latency_ms,
        }


@dataclass(frozen=True)
class CanonLaw1PipelineReceipt:
    """Structured end-to-end receipt across all Canon Law 1 stages."""

    schema_version: str
    run_id: str
    passed: bool
    verdict: str
    honesty_tier: str
    stages: tuple[CanonLaw1StageVerdict, ...]
    violation_reasons: tuple[str, ...]
    latency_ms: float
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "passed": self.passed,
            "verdict": self.verdict,
            "honesty_tier": self.honesty_tier,
            "stages": [stage.to_dict() for stage in self.stages],
            "violation_reasons": list(self.violation_reasons),
            "latency_ms": self.latency_ms,
            "timestamp_utc": self.timestamp_utc,
        }

    def to_json(self, indent: int = 2) -> str:
        """Serialize the pipeline receipt to formatted JSON."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)


def load_canon_law1_bundle(path: str | Path) -> dict[str, Any]:
    """Load a Canon Law 1 JSON bundle file and require a top-level object."""
    bundle_path = Path(path)
    raw_text = bundle_path.read_text(encoding="utf-8")
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in Canon Law 1 bundle: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(  # noqa: TRY004
            "Canon Law 1 bundle top-level JSON value must be an object."
        )
    return payload


def _parse_hardware_input(item: Any, index: int) -> HardwareInputReceipt:
    if isinstance(item, HardwareInputReceipt):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"hardware_inputs[{index}] must be a mapping")
    source = item.get("source")
    event_type = item.get("event_type")
    if not isinstance(source, str) or not isinstance(event_type, str):
        raise TypeError(f"hardware_inputs[{index}] requires string source and event_type")
    target_desktop = item.get("target_desktop", "")
    timestamp_utc = item.get("timestamp_utc", "")
    if not isinstance(target_desktop, str) or not isinstance(timestamp_utc, str):
        raise TypeError(f"hardware_inputs[{index}] target_desktop and timestamp_utc must be str")
    metadata_raw = item.get("metadata", {})
    if not isinstance(metadata_raw, Mapping):
        raise TypeError(f"hardware_inputs[{index}].metadata must be a mapping")
    return HardwareInputReceipt(
        source=source,
        event_type=event_type,
        target_desktop=target_desktop,
        timestamp_utc=timestamp_utc,
        metadata=dict(metadata_raw),
    )


def _parse_artifact(item: Any, index: int) -> DeliverableArtifact:
    if isinstance(item, DeliverableArtifact):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"artifacts[{index}] must be a mapping")
    path = item.get("path")
    if not isinstance(path, str):
        raise TypeError(f"artifacts[{index}] requires string path")
    kind = item.get("kind", "generic")
    exists = item.get("exists", False)
    size_bytes = item.get("size_bytes", 0)
    is_tracked = item.get("is_tracked", False)
    sha256 = item.get("sha256", "")
    if not isinstance(kind, str) or not isinstance(sha256, str):
        raise TypeError(f"artifacts[{index}] kind and sha256 must be str")
    if not isinstance(exists, bool) or not isinstance(is_tracked, bool):
        raise TypeError(f"artifacts[{index}] exists and is_tracked must be bool")
    if not _is_non_bool_int(size_bytes):
        raise TypeError(f"artifacts[{index}] size_bytes must be an int")
    return DeliverableArtifact(
        path=path,
        kind=kind,
        exists=exists,
        size_bytes=size_bytes,
        is_tracked=is_tracked,
        sha256=sha256,
    )


def _parse_focus_event(item: Any, index: int) -> FocusTelemetryEvent:
    if isinstance(item, FocusTelemetryEvent):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"focus_events[{index}] must be a mapping")
    event_type = item.get("event_type")
    if not isinstance(event_type, str):
        raise TypeError(f"focus_events[{index}] requires string event_type")
    desktop_id = item.get("desktop_id", "")
    authorized = item.get("authorized", False)
    window_title = item.get("window_title", "")
    timestamp_utc = item.get("timestamp_utc", "")
    if not all(isinstance(v, str) for v in (desktop_id, window_title, timestamp_utc)):
        raise ValueError(f"focus_events[{index}] string fields must be str")
    if not isinstance(authorized, bool):
        raise TypeError(f"focus_events[{index}] authorized must be bool")
    return FocusTelemetryEvent(
        event_type=event_type,
        desktop_id=desktop_id,
        authorized=authorized,
        window_title=window_title,
        timestamp_utc=timestamp_utc,
    )


def _parse_studio_evidence(
    raw: Any,
    *,
    default_run_id: str,
) -> StudioRunEvidence:
    if isinstance(raw, StudioRunEvidence):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError("hardware section must be a mapping or StudioRunEvidence")

    run_id = raw.get("run_id", default_run_id)
    if not isinstance(run_id, str):
        raise TypeError("hardware.run_id must be a str")

    action_traces_raw = raw.get("action_traces", ())
    if not _is_sequence(action_traces_raw):
        raise TypeError("hardware.action_traces must be a sequence")
    if not all(isinstance(item, str) for item in action_traces_raw):
        raise ValueError("hardware.action_traces entries must be str")

    hw_inputs_raw = raw.get("hardware_inputs", ())
    if not _is_sequence(hw_inputs_raw):
        raise TypeError("hardware.hardware_inputs must be a sequence")
    hardware_inputs = tuple(
        _parse_hardware_input(item, idx) for idx, item in enumerate(hw_inputs_raw)
    )

    artifacts_raw = raw.get("artifacts", ())
    if not _is_sequence(artifacts_raw):
        raise TypeError("hardware.artifacts must be a sequence")
    artifacts = tuple(_parse_artifact(item, idx) for idx, item in enumerate(artifacts_raw))

    focus_events_raw = raw.get("focus_events", ())
    if not _is_sequence(focus_events_raw):
        raise TypeError("hardware.focus_events must be a sequence")
    focus_events = tuple(
        _parse_focus_event(item, idx) for idx, item in enumerate(focus_events_raw)
    )

    focus_theft_count = raw.get("focus_theft_count", 0)
    if not _is_non_bool_int(focus_theft_count):
        raise ValueError("hardware.focus_theft_count must be an int")

    tracked_paths_raw = raw.get("tracked_paths", ())
    if not _is_sequence(tracked_paths_raw):
        raise TypeError("hardware.tracked_paths must be a sequence")
    if not all(isinstance(item, str) for item in tracked_paths_raw):
        raise ValueError("hardware.tracked_paths entries must be str")

    evidence_tier = raw.get("evidence_tier", "simulated")
    timestamp_utc = raw.get("timestamp_utc", "")
    if not isinstance(evidence_tier, str) or not isinstance(timestamp_utc, str):
        raise TypeError("hardware.evidence_tier and timestamp_utc must be str")

    return StudioRunEvidence(
        run_id=run_id,
        action_traces=tuple(action_traces_raw),
        hardware_inputs=hardware_inputs,
        artifacts=artifacts,
        focus_events=focus_events,
        focus_theft_count=focus_theft_count,
        tracked_paths=tuple(tracked_paths_raw),
        evidence_tier=evidence_tier,
        timestamp_utc=timestamp_utc,
    )


def _parse_fusion_policy(raw_policy: Any) -> FusionMatchPolicy:
    if isinstance(raw_policy, FusionMatchPolicy):
        return raw_policy
    if not isinstance(raw_policy, Mapping):
        raise TypeError("uia_pixel_fusion.policy must be a mapping")
    unknown = sorted(k for k in raw_policy if k not in _POLICY_FIELDS)
    if unknown:
        raise ValueError(f"Unknown FusionMatchPolicy field(s): {', '.join(unknown)}")
    return FusionMatchPolicy(**dict(raw_policy))


def _resolve_artifact_path(
    bundle: Mapping[str, Any],
    *,
    artifact_path: str | Path | None,
    repo_root: str | Path | None,
) -> tuple[str | Path | None, str | None]:
    if artifact_path is not None:
        return artifact_path, None
    raw_path = bundle.get("artifact_path")
    if raw_path is None:
        return None, None
    if isinstance(raw_path, Path):
        candidate = raw_path
    elif isinstance(raw_path, str):
        if not raw_path.strip():
            return None, None
        candidate = Path(raw_path)
    else:
        return None, "bundle.artifact_path must be a string or Path"
    if not candidate.is_absolute() and repo_root is not None:
        return Path(repo_root) / candidate, None
    return candidate, None


def _run_provenance_stage(
    bundle: Mapping[str, Any],
    *,
    repo_root: str | Path | None,
    artifact_bytes: bytes | None,
    artifact_path: str | Path | None,
    expected_session_id: str,
    expected_seat_id: str,
    extra_banned_shortcuts: Sequence[str],
) -> CanonLaw1StageVerdict:
    started = time.perf_counter()
    raw_provenance = bundle.get("provenance")
    if not isinstance(raw_provenance, (RenderProvenanceBundle, Mapping)):
        return CanonLaw1StageVerdict(
            stage="provenance",
            passed=False,
            reasons=("missing or invalid provenance section",),
            details={"evidence_kind": "unit_verified"},
            latency_ms=_elapsed_ms(started),
        )

    resolved_path, path_error = _resolve_artifact_path(
        bundle,
        artifact_path=artifact_path,
        repo_root=repo_root,
    )
    if path_error is not None:
        return CanonLaw1StageVerdict(
            stage="provenance",
            passed=False,
            reasons=(path_error,),
            details={"evidence_kind": "unit_verified"},
            latency_ms=_elapsed_ms(started),
        )

    result: ProvenanceVerificationResult = verify_render_provenance(
        raw_provenance,
        artifact_bytes=artifact_bytes,
        artifact_path=resolved_path,
        expected_session_id=expected_session_id,
        expected_seat_id=expected_seat_id,
        extra_banned_shortcuts=extra_banned_shortcuts,
    )
    reasons = () if result.ok else (result.reasons or ("provenance verification failed",))
    return CanonLaw1StageVerdict(
        stage="provenance",
        passed=result.ok,
        reasons=reasons,
        details=result.to_dict(),
        latency_ms=_elapsed_ms(started),
    )


def _run_hardware_stage(
    bundle: Mapping[str, Any],
    *,
    default_run_id: str,
    extra_hollowing_rules: Sequence[HollowingRule],
    allowed_capture_prefixes: Sequence[str],
    required_artifact_kinds: Sequence[str],
) -> CanonLaw1StageVerdict:
    started = time.perf_counter()
    raw_hardware = bundle.get("hardware")
    if raw_hardware is None:
        return CanonLaw1StageVerdict(
            stage="hardware",
            passed=False,
            reasons=("missing hardware section",),
            details={"evidence_tier": "simulated"},
            latency_ms=_elapsed_ms(started),
        )
    try:
        evidence = _parse_studio_evidence(raw_hardware, default_run_id=default_run_id)
    except (TypeError, ValueError) as exc:
        return CanonLaw1StageVerdict(
            stage="hardware",
            passed=False,
            reasons=(f"malformed hardware section: {exc}",),
            details={"evidence_tier": "simulated"},
            latency_ms=_elapsed_ms(started),
        )

    receipt: StudioVerificationReceipt = verify_studio_run(
        evidence,
        extra_rules=extra_hollowing_rules,
        allowed_capture_prefixes=allowed_capture_prefixes,
        required_artifact_kinds=required_artifact_kinds,
        desktop_1_ids=DEFAULT_DESKTOP_1_IDS,
    )
    if receipt.passed:
        reasons: tuple[str, ...] = ()
    else:
        reasons = tuple(
            f"{v.rule_id}: {v.message}" for v in receipt.violations
        ) or ("hardware verification failed",)

    return CanonLaw1StageVerdict(
        stage="hardware",
        passed=receipt.passed,
        reasons=reasons,
        details=receipt.to_dict(),
        latency_ms=_elapsed_ms(started),
    )


def _evaluate_check_sequence(
    checks: Sequence[Any],
    *,
    policy: FusionMatchPolicy | None,
) -> tuple[list[FusionMatchVerdict], list[str]]:
    verdicts: list[FusionMatchVerdict] = []
    reasons: list[str] = []
    if not checks:
        return verdicts, ["uia_pixel_fusion checks sequence is empty"]
    for idx, item in enumerate(checks):
        if not isinstance(item, Mapping):
            reasons.append(f"checks[{idx}] must be a mapping")
            continue
        if "expected" not in item or "observed" not in item:
            reasons.append(f"checks[{idx}] must contain expected and observed")
            continue
        verdicts.append(
            match_element_observation(
                item["expected"],
                item["observed"],
                policy=policy,
            )
        )
    return verdicts, reasons


def _run_fusion_stage(
    bundle: Mapping[str, Any],
    *,
    fusion_policy: FusionMatchPolicy | None,
) -> CanonLaw1StageVerdict:
    started = time.perf_counter()
    raw_fusion = bundle.get("uia_pixel_fusion")
    if raw_fusion is None:
        return CanonLaw1StageVerdict(
            stage="uia_pixel_fusion",
            passed=False,
            reasons=("missing uia_pixel_fusion section",),
            details={"check_count": 0, "aligned_count": 0, "failed_count": 0, "verdicts": []},
            latency_ms=_elapsed_ms(started),
        )

    effective_policy = fusion_policy
    verdicts: list[FusionMatchVerdict] = []
    reasons: list[str] = []

    if isinstance(raw_fusion, Mapping):
        if effective_policy is None and "policy" in raw_fusion and raw_fusion["policy"] is not None:
            try:
                effective_policy = _parse_fusion_policy(raw_fusion["policy"])
            except (TypeError, ValueError) as exc:
                return CanonLaw1StageVerdict(
                    stage="uia_pixel_fusion",
                    passed=False,
                    reasons=(f"malformed uia_pixel_fusion policy: {exc}",),
                    details={
                        "check_count": 0,
                        "aligned_count": 0,
                        "failed_count": 0,
                        "verdicts": [],
                    },
                    latency_ms=_elapsed_ms(started),
                )

        if "checks" in raw_fusion:
            raw_checks = raw_fusion["checks"]
            if not _is_sequence(raw_checks):
                return CanonLaw1StageVerdict(
                    stage="uia_pixel_fusion",
                    passed=False,
                    reasons=("uia_pixel_fusion.checks must be a sequence",),
                    details={
                        "check_count": 0,
                        "aligned_count": 0,
                        "failed_count": 0,
                        "verdicts": [],
                    },
                    latency_ms=_elapsed_ms(started),
                )
            verdicts, reasons = _evaluate_check_sequence(raw_checks, policy=effective_policy)
        elif "expected_elements" in raw_fusion and "observed_elements" in raw_fusion:
            raw_expected = raw_fusion["expected_elements"]
            raw_observed = raw_fusion["observed_elements"]
            if not isinstance(raw_expected, (Mapping, list, tuple)) or not isinstance(
                raw_observed, (Mapping, list, tuple)
            ):
                return CanonLaw1StageVerdict(
                    stage="uia_pixel_fusion",
                    passed=False,
                    reasons=(
                        (
                            "uia_pixel_fusion expected_elements and observed_elements "
                            "must be mappings or sequences"
                        ),
                    ),
                    details={
                        "check_count": 0,
                        "aligned_count": 0,
                        "failed_count": 0,
                        "verdicts": [],
                    },
                    latency_ms=_elapsed_ms(started),
                )
            snapshot_verdicts = match_snapshot_elements(
                raw_expected,
                raw_observed,
                policy=effective_policy,
            )
            verdicts = list(snapshot_verdicts.values())
            if not verdicts:
                reasons.append("uia_pixel_fusion snapshot produced zero element verdicts")
        else:
            return CanonLaw1StageVerdict(
                stage="uia_pixel_fusion",
                passed=False,
                reasons=(
                    (
                        "uia_pixel_fusion mapping must provide checks or "
                        "expected_elements/observed_elements"
                    ),
                ),
                details={
                    "check_count": 0,
                    "aligned_count": 0,
                    "failed_count": 0,
                    "verdicts": [],
                },
                latency_ms=_elapsed_ms(started),
            )
    elif _is_sequence(raw_fusion):
        verdicts, reasons = _evaluate_check_sequence(raw_fusion, policy=effective_policy)
    else:
        return CanonLaw1StageVerdict(
            stage="uia_pixel_fusion",
            passed=False,
            reasons=("uia_pixel_fusion section must be a mapping or sequence",),
            details={"check_count": 0, "aligned_count": 0, "failed_count": 0, "verdicts": []},
            latency_ms=_elapsed_ms(started),
        )

    aligned_count = 0
    failed_count = 0
    for idx, verdict in enumerate(verdicts):
        if verdict.ok and verdict.status == "aligned":
            aligned_count += 1
        else:
            failed_count += 1
            label = verdict.element_id or f"check[{idx}]"
            detail_reasons = ", ".join(verdict.reasons) if verdict.reasons else verdict.status
            reasons.append(f"{label} ({verdict.status}): {detail_reasons}")

    passed = not reasons and aligned_count > 0 and failed_count == 0
    if not passed and not reasons:
        reasons.append("uia_pixel_fusion verification failed")

    return CanonLaw1StageVerdict(
        stage="uia_pixel_fusion",
        passed=passed,
        reasons=tuple(reasons),
        details={
            "check_count": len(verdicts),
            "aligned_count": aligned_count,
            "failed_count": failed_count,
            "verdicts": [v.to_dict() for v in verdicts],
        },
        latency_ms=_elapsed_ms(started),
    )


def _fail_closed_receipt(
    *,
    run_id: str,
    reason: str,
    started_at: float,
) -> CanonLaw1PipelineReceipt:
    stages = tuple(
        CanonLaw1StageVerdict(
            stage=stage_name,
            passed=False,
            reasons=(reason,),
            details={},
            latency_ms=0.0,
        )
        for stage_name in _STAGE_NAMES
    )
    violation_reasons = tuple(f"{stage.stage}: {reason}" for stage in stages)
    return CanonLaw1PipelineReceipt(
        schema_version=SCHEMA_VERSION,
        run_id=run_id,
        passed=False,
        verdict="fail",
        honesty_tier="unit_verified",
        stages=stages,
        violation_reasons=violation_reasons,
        latency_ms=_elapsed_ms(started_at),
        timestamp_utc=_utc_now_iso(),
    )


def _extract_run_id(bundle: Mapping[str, Any]) -> str:
    raw_run_id = bundle.get("run_id")
    if isinstance(raw_run_id, str) and raw_run_id.strip():
        return raw_run_id.strip()
    hardware = bundle.get("hardware")
    if isinstance(hardware, Mapping):
        hw_run_id = hardware.get("run_id")
        if isinstance(hw_run_id, str) and hw_run_id.strip():
            return hw_run_id.strip()
    elif isinstance(hardware, StudioRunEvidence) and hardware.run_id.strip():
        return hardware.run_id.strip()
    provenance = bundle.get("provenance")
    if isinstance(provenance, Mapping):
        artifact = provenance.get("artifact")
        if isinstance(artifact, Mapping):
            session_id = artifact.get("session_id")
            if isinstance(session_id, str) and session_id.strip():
                return session_id.strip()
    elif isinstance(provenance, RenderProvenanceBundle) and provenance.artifact.session_id.strip():
        return provenance.artifact.session_id.strip()
    return ""


def run_canon_law1_e2e_pipeline(
    bundle: Mapping[str, Any] | str | Path,
    *,
    repo_root: str | Path | None = None,
    artifact_bytes: bytes | None = None,
    artifact_path: str | Path | None = None,
    expected_session_id: str = "",
    expected_seat_id: str = "",
    extra_banned_shortcuts: Sequence[str] = (),
    extra_hollowing_rules: Sequence[HollowingRule] = (),
    allowed_capture_prefixes: Sequence[str] = DEFAULT_ALLOWED_CAPTURE_PREFIXES,
    required_artifact_kinds: Sequence[str] = (),
    fusion_policy: FusionMatchPolicy | None = None,
) -> CanonLaw1PipelineReceipt:
    """Execute all 3 Canon Law 1 verification stages and return a fail-closed receipt."""
    started = time.perf_counter()

    if isinstance(bundle, (str, Path)):
        try:
            loaded_bundle: Any = load_canon_law1_bundle(bundle)
        except (FileNotFoundError, OSError, ValueError, TypeError) as exc:
            return _fail_closed_receipt(
                run_id="",
                reason=f"failed to load bundle: {exc}",
                started_at=started,
            )
    else:
        loaded_bundle = bundle

    if not isinstance(loaded_bundle, Mapping):
        return _fail_closed_receipt(
            run_id="",
            reason="bundle must be a mapping or JSON file path",
            started_at=started,
        )

    run_id = _extract_run_id(loaded_bundle)

    provenance_stage = _run_provenance_stage(
        loaded_bundle,
        repo_root=repo_root,
        artifact_bytes=artifact_bytes,
        artifact_path=artifact_path,
        expected_session_id=expected_session_id,
        expected_seat_id=expected_seat_id,
        extra_banned_shortcuts=extra_banned_shortcuts,
    )
    hardware_stage = _run_hardware_stage(
        loaded_bundle,
        default_run_id=run_id,
        extra_hollowing_rules=extra_hollowing_rules,
        allowed_capture_prefixes=allowed_capture_prefixes,
        required_artifact_kinds=required_artifact_kinds,
    )
    fusion_stage = _run_fusion_stage(
        loaded_bundle,
        fusion_policy=fusion_policy,
    )

    stages = (provenance_stage, hardware_stage, fusion_stage)
    passed = all(stage.passed for stage in stages)
    verdict = "pass" if passed else "fail"

    prov_live = provenance_stage.details.get("evidence_kind") == "live_verified"
    hw_live = hardware_stage.details.get("evidence_tier") == "live_verified"
    honesty_tier = "live_verified" if (passed and prov_live and hw_live) else "unit_verified"

    violation_reasons = tuple(
        f"{stage.stage}: {reason}"
        for stage in stages
        if not stage.passed
        for reason in stage.reasons
    )

    return CanonLaw1PipelineReceipt(
        schema_version=SCHEMA_VERSION,
        run_id=run_id,
        passed=passed,
        verdict=verdict,
        honesty_tier=honesty_tier,
        stages=stages,
        violation_reasons=violation_reasons,
        latency_ms=_elapsed_ms(started),
        timestamp_utc=_utc_now_iso(),
    )


def format_canon_law1_summary(receipt: CanonLaw1PipelineReceipt) -> str:
    """Format a concise human-readable summary for a Canon Law 1 receipt."""
    lines = [
        (
            f"canon-law1 ({receipt.verdict}): passed={receipt.passed} "
            f"honesty_tier={receipt.honesty_tier} run_id={receipt.run_id or 'unknown'} "
            f"latency_ms={receipt.latency_ms:.3f}"
        )
    ]
    for stage in receipt.stages:
        status = "pass" if stage.passed else "fail"
        lines.append(f"  - {stage.stage}: {status} ({stage.latency_ms:.3f} ms)")
        for reason in stage.reasons:
            lines.append(f"      reason: {reason}")
    return "\n".join(lines)


__all__ = [
    "SCHEMA_VERSION",
    "CanonLaw1PipelineReceipt",
    "CanonLaw1StageVerdict",
    "format_canon_law1_summary",
    "load_canon_law1_bundle",
    "run_canon_law1_e2e_pipeline",
]
