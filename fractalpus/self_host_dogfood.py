"""Core 6-engine self-hosting dogfood loop for Fractalpus (v1.8.0).

Wires together all six shipped Fractalpus engines on real repo/ops inputs:
  1. Cognitive Profiler + Trace-JIT (``cognitive_profiler``, ``trace_jit``)
  2. Stigmergic Blackboard & Causal Graveyard (``blackboard_g1``)
  3. Modality Router + WAL Workflow Skill Compiler (``modality_router``, ``skill_compiler``)
  4. Zero-Trust Federated Tablets Publisher/Verifier (``federated_tablets``)
  5. Live Shadow-Evolution Cycle (``evolve_engine``)
  6. Authorized Ghost Hands Session Pool Host Verification (``gh_pool``)

Pure Python 3.10+ standard library + internal ``fractalpus.*`` modules only.
All file writes are confined strictly to ``ops_dir`` (and explicit ``--json-out``)
using explicit UTF-8 encoding and atomic temp-file + ``os.replace`` swaps.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from typing import Any, Literal, Mapping, Sequence

from fractalpus.blackboard_g1 import (
    BlackboardEntry,
    CausalGraveyard,
    CausalScar,
    StigmergicBlackboard,
)
from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveProfiler,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
    canonical_digest,
    utc_now_iso,
)
from fractalpus.ghost_hands_pool import (
    BACKEND_HEADLESS_BROWSER_CDP,
    BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
    BACKEND_VIRTUAL_DISPLAY_CONTAINER,
    GhostHandsSessionPool,
    ExclusiveLeaseContentionError,
    FencingViolationError,
    HeadlessBrowserCdpDriver,
    LocalDesktopExclusiveDriver,
    VirtualDisplayContainerDriver,
)
from fractalpus.rsi.lineage import (
    EvaluationReceipt,
    NegativeResultLedger,
    PairedTaskOutcome,
    RuleEval,
    create_heldout_split,
    create_mutation_proposal,
    pin_evaluator_manifest,
    promote_winner,
    run_auto_prune,
    run_firewalled_evaluation,
    run_paired_shadow_trial,
    verify_split_isolation,
)
from fractalpus.federated_tablets import (
    FederatedBundle,
    FederatedRegistry,
    PublisherKeyring,
    VerificationResult,
    export_bundle,
    scan_bundle_hygiene,
    verify_bundle_integrity,
)
from fractalpus.modality_router import (
    ModalityAttemptResult,
    ModalityOutcome,
    ModalityRouteRequest,
    ModalityRouter,
    ModalityTier,
)
from fractalpus.smartscripts._primitives import (
    GuardedTrace,
    ReadSetMemoGraph,
    SkillCompiler,
    SkillExecutor,
    TraceStep,
    TrajectoryStep,
    VerificationReceipt,
    WorkflowTrajectory,
    non_null_guard,
    range_guard,
    run_skill_compiler_r1_5,
    schema_guard,
)

SCHEMA_VERSION = "1.0"
GRAVEYARD_INDEX_FILENAME = "graveyard_scars_index.json"
BLACKBOARD_FILENAME = "blackboard.json"
GRAVEYARD_FILENAME = "graveyard.json"
COGNITIVE_TRACE_FILENAME = "cognitive_traces.jsonl"
SEEDED_TRACE_FILENAME = "seeded_cognitive_traces.jsonl"
SYNTHETIC_WAL_FILENAME = "ops_workflows.synthetic.wal.jsonl"

EvidenceClass = Literal[
    "live_external_receipt",
    "live_local_os_or_fs",
    "synthetic_smoke",
    "mock_only",
    "degraded",
]
EVIDENCE_CLASSES: tuple[str, ...] = (
    "live_external_receipt",
    "live_local_os_or_fs",
    "synthetic_smoke",
    "mock_only",
    "degraded",
)
NON_LIVE_EVIDENCE_CLASSES: frozenset[str] = frozenset(
    {"synthetic_smoke", "mock_only", "degraded"}
)
SYNTHETIC_THEATER_ERROR_CODE = "SYNTHETIC_THEATER_VIOLATION"


class SyntheticTheaterViolationError(RuntimeError):
    """Raised when a stage claims live_verified=True on non-live evidence."""


def validate_stage_honesty(receipt: EngineStageReceipt) -> None:
    if receipt.evidence_class not in EVIDENCE_CLASSES:
        raise ValueError(
            f"Invalid evidence_class {receipt.evidence_class!r} for stage {receipt.engine_id!r}; "
            f"expected one of {EVIDENCE_CLASSES}"
        )
    if receipt.live_verified and receipt.evidence_class in NON_LIVE_EVIDENCE_CLASSES:
        raise SyntheticTheaterViolationError(
            f"{SYNTHETIC_THEATER_ERROR_CODE}: stage {receipt.engine_id!r} cannot claim "
            f"live_verified=True with evidence_class={receipt.evidence_class!r}"
        )


# ---------------------------------------------------------------------------
# Public Seed Scars (100% Clean-Room, Real Fractalpus Engineering Lessons)
# ---------------------------------------------------------------------------

DEFAULT_SEED_SCARS: tuple[dict[str, Any], ...] = (
    {
        "id": "narrow-pytest-doc-regression",
        "title": "Narrow pytest runs miss doc and contract regressions",
        "summary": (
            "Running only a single newly added test module can miss cross-file "
            "documentation, CLI contract, or public-hygiene regressions elsewhere "
            "in the repository."
        ),
        "mitigation": (
            "Before PR closeout, pair real CLI/E2E behavioral verification (installed wheel, PYTHONPATH=\"\") with full doc/hygiene "
            "checks and contract tests covering touched interfaces."
        ),
        "globs": ["docs/**", "tests/**", "fractalpus/**", "scripts/**"],
        "tags": ["pytest", "docs", "regression", "verification"],
        "patterns": ["pytest tests/test_", "docs/", "README.md", "check_public_hygiene"],
        "severity": "high",
        "evidence_kind": "verified_incident",
    },
    {
        "id": "passive-tablet-premature-closure",
        "title": "Passive tablet publication mistaken for verified closure",
        "summary": (
            "Writing a summary or knowledge bundle without executing local "
            "verification checks can cause lanes to declare closure before "
            "runtime invariants are actually confirmed."
        ),
        "mitigation": (
            "Always gate ticket closure and tablet admission on explicit local "
            "verification receipts with exit code 0 and non-empty assertions."
        ),
        "globs": ["fractalpus/federated_tablets.py", "fractalpus/blackboard_g1.py", "docs/**"],
        "tags": ["tablets", "verification", "closure", "honesty-ladder"],
        "patterns": ["federated_tablets", "knowledge_tablet", "locally_verified"],
        "severity": "high",
        "evidence_kind": "verified_incident",
    },
    {
        "id": "retrieval-dict-vs-tuple-schema-mismatch",
        "title": "Dict vs. tuple schema mismatch in retrieval helpers",
        "summary": (
            "Callers expecting dict records while a helper returns tuple pairs "
            "(or vice versa) trigger runtime TypeError/KeyError failures only "
            "when integrated end-to-end across modules."
        ),
        "mitigation": (
            "Define typed dataclasses or canonical dict schemas at module "
            "boundaries and verify cross-module callers with integration tests."
        ),
        "globs": ["fractalpus/**", "tests/**"],
        "tags": ["schema", "retrieval", "typing", "integration"],
        "patterns": ["query_", "search_", "from_dict", "to_dict"],
        "severity": "medium",
        "evidence_kind": "verified_incident",
    },
    {
        "id": "windows-file-locked-wheel-reinstall",
        "title": "Windows file-locked wheel reinstall failures",
        "summary": (
            "Reinstalling an editable or wheel package while an active Python "
            "process holds an open handle on Windows can leave partial or stale "
            "artifacts and trigger PermissionError."
        ),
        "mitigation": (
            "Stop active Python workers by exact PID before reinstalling "
            "wheels on Windows, or verify changes inside an isolated venv."
        ),
        "globs": ["pyproject.toml", "setup.cfg", "scripts/**", ".github/**"],
        "tags": ["windows", "packaging", "wheel", "file-lock"],
        "patterns": ["pip install", "wheel", "PermissionError", "WinError 32"],
        "severity": "medium",
        "evidence_kind": "verified_incident",
    },
    {
        "id": "stale-plugin-metadata-version-drift",
        "title": "Stale plugin metadata version drift across manifests",
        "summary": (
            "Bumping the package version in one manifest without updating "
            "companion plugin metadata causes version checks and release gates "
            "to drift out of sync."
        ),
        "mitigation": (
            "Update and assert matching version strings across package and "
            "plugin manifests inside the same PR and verify via automated tests."
        ),
        "globs": ["pyproject.toml", ".claude-plugin/**", "fractalpus/__init__.py", "plugin.json"],
        "tags": ["version", "metadata", "plugin", "release"],
        "patterns": ["version", "plugin.json", "marketplace.json", "pyproject.toml"],
        "severity": "medium",
        "evidence_kind": "verified_incident",
    },
)


# ---------------------------------------------------------------------------
# Frozen Dataclasses for Receipts & Report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EngineStageReceipt:
    """Structured execution receipt for a single dogfood engine stage."""

    engine_id: str
    stage_name: str
    status: str  # "ok" | "degraded" | "error" | "skipped"
    unit_verified: bool
    live_verified: bool
    latency_ms: float
    metrics: dict[str, Any] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    measured_benefit: dict[str, Any] = field(default_factory=dict)
    modeled_benefit: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    evidence_class: EvidenceClass = "synthetic_smoke"
    synthetic_smoke_ok: bool = False
    provenance_summary: str = ""

    def __post_init__(self) -> None:
        validate_stage_honesty(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine_id": self.engine_id,
            "stage_name": self.stage_name,
            "status": self.status,
            "unit_verified": self.unit_verified,
            "live_verified": self.live_verified,
            "latency_ms": round(self.latency_ms, 3),
            "metrics": self.metrics,
            "artifacts": list(self.artifacts),
            "measured_benefit": self.measured_benefit,
            "modeled_benefit": self.modeled_benefit,
            "error": self.error,
            "evidence_class": self.evidence_class,
            "synthetic_smoke_ok": self.synthetic_smoke_ok,
            "provenance_summary": self.provenance_summary,
        }


@dataclass(frozen=True)
class DogfoodCycleReport:
    """Top-level report returned by :func:`run_self_host_dogfood_cycle`."""

    schema_version: str
    ts_utc: str
    repo_root: str
    ops_dir: str
    live_mode: bool
    overall_status: str
    unit_verified: bool
    live_verified: bool
    measured_benefit: dict[str, Any]
    modeled_benefit: dict[str, Any]
    stages: list[EngineStageReceipt]
    honesty_ladder: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ts_utc": self.ts_utc,
            "repo_root": self.repo_root,
            "ops_dir": self.ops_dir,
            "live_mode": self.live_mode,
            "overall_status": self.overall_status,
            "unit_verified": self.unit_verified,
            "live_verified": self.live_verified,
            "measured_benefit": self.measured_benefit,
            "modeled_benefit": self.modeled_benefit,
            "stages": [stage.to_dict() for stage in self.stages],
            "honesty_ladder": self.honesty_ladder,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------------------
# Internal Helpers (Atomic UTF-8 I/O, Timestamps)
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, text: str) -> Path:
    """Atomically write UTF-8 text via temp file in the same directory + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _atomic_write_json(path: Path, payload: Any) -> Path:
    """Atomically write deterministic UTF-8 JSON to *path*."""
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return _atomic_write_text(path, serialized)


def _future_utc_iso(days: int = 30) -> str:
    """Return a strict ISO-8601 UTC timestamp ending in ``Z`` in the future."""
    dt = datetime.now(timezone.utc) + timedelta(days=days)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _normalize_glob_pattern(pattern: str) -> str:
    return pattern.replace("\\", "/").strip()


def _glob_matches(query_glob: str, scar_glob: str) -> bool:
    """Symmetric, clean matching between query globs and scar globs."""
    q = _normalize_glob_pattern(query_glob)
    s = _normalize_glob_pattern(scar_glob)
    if not q or not s:
        return False
    if q == s:
        return True
    if fnmatch.fnmatchcase(q, s) or fnmatch.fnmatchcase(s, q):
        return True
    q_prefix = q.split("*", 1)[0].rstrip("/")
    s_prefix = s.split("*", 1)[0].rstrip("/")
    if q_prefix and s_prefix and (q_prefix.startswith(s_prefix) or s_prefix.startswith(q_prefix)):
        return True
    return False


# ---------------------------------------------------------------------------
# Stage 2 Public API: Graveyard Seeding & Pre-Launch Brief Recall
# ---------------------------------------------------------------------------


def seed_causal_graveyard(ops_dir: str | Path) -> dict[str, Any]:
    """Seed the Stigmergic Blackboard, Causal Graveyard, and fast lookup index.

    Idempotent: re-running on an existing ``ops_dir`` updates/preserves scars
    without creating duplicate entries.
    """
    base_dir = Path(ops_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    bb_path = base_dir / BLACKBOARD_FILENAME
    gy_path = base_dir / GRAVEYARD_FILENAME
    idx_path = base_dir / GRAVEYARD_INDEX_FILENAME

    now_epoch = time.time()
    blackboard = StigmergicBlackboard.load(bb_path) if bb_path.exists() else StigmergicBlackboard(path=bb_path)
    graveyard = CausalGraveyard.load(gy_path) if gy_path.exists() else CausalGraveyard(path=gy_path)

    existing_scars = {s.scar_id for s in graveyard.query_active(include_quarantined=True)}
    seeded_count = 0
    for scar_def in DEFAULT_SEED_SCARS:
        scar_id = str(scar_def["id"])
        tags = tuple(str(t) for t in scar_def["tags"])
        if scar_id not in existing_scars:
            scar = CausalScar(
                scar_id=scar_id,
                signature=f"scar:{scar_id}",
                summary=f"{scar_def['title']}: {scar_def['summary']} Mitigation: {scar_def['mitigation']}",
                valid_at=now_epoch - 60.0,
                episode_id="self_host_dogfood_seed",
                scope_tags=tags,
                e_value=1.0,
                status="active",
            )
            graveyard.record_scar(scar)
            seeded_count += 1

        entry = BlackboardEntry(
            artifact_id=f"scar:{scar_id}",
            kind="verdict",
            author_id="self_host_dogfood",
            summary=f"[{scar_def['severity']}] {scar_def['title']}",
            salience=0.9 if scar_def["severity"] == "high" else 0.75,
            created_at=now_epoch,
            ttl_seconds=86400.0 * 30.0,
            scope_tags=tags,
            payload={
                "scar_id": scar_id,
                "mitigation": scar_def["mitigation"],
                "globs": list(scar_def["globs"]),
            },
        )
        blackboard.publish(entry)

    active_scars = graveyard.query_active(at_time=now_epoch)
    active_non_seed_scars = [
        s
        for s in active_scars
        if s.episode_id != "self_host_dogfood_seed" and s.status == "active"
    ]
    active_non_seed_scar_ids = sorted(s.scar_id for s in active_non_seed_scars)

    seed_ids = {str(s["id"]) for s in DEFAULT_SEED_SCARS}
    index_scars: list[dict[str, Any]] = [
        {**dict(s), "episode_id": "self_host_dogfood_seed", "is_seed": True, "status": "active"}
        for s in DEFAULT_SEED_SCARS
    ]
    for scar in active_non_seed_scars:
        if scar.scar_id in seed_ids:
            continue
        index_scars.append(
            {
                "id": scar.scar_id,
                "title": scar.signature or scar.scar_id,
                "summary": scar.summary,
                "mitigation": "",
                "globs": [],
                "tags": list(scar.scope_tags),
                "severity": "high",
                "evidence_kind": "live_graveyard_scar",
                "episode_id": scar.episode_id,
                "is_seed": False,
                "status": scar.status,
            }
        )

    index_payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_utc": utc_now_iso(),
        "scars": index_scars,
    }
    _atomic_write_json(idx_path, index_payload)

    real_non_seed_scar_count = len(active_non_seed_scars)
    ranked_entries = blackboard.query_ranked(now=now_epoch, k=5)
    injection_preview = blackboard.render_injection(now=now_epoch, k=5)

    return {
        "blackboard_path": str(bb_path),
        "graveyard_path": str(gy_path),
        "index_path": str(idx_path),
        "total_seed_scars": len(DEFAULT_SEED_SCARS),
        "newly_seeded_scars": seeded_count,
        "active_scar_count": len(active_scars),
        "real_non_seed_scar_count": real_non_seed_scar_count,
        "active_non_seed_scar_ids": active_non_seed_scar_ids,
        "ranked_entry_count": len(ranked_entries),
        "injection_preview_chars": len(injection_preview),
        "injection_preview": injection_preview,
    }


def _load_scar_index(ops_dir: str | Path | None) -> list[dict[str, Any]]:
    if ops_dir is not None:
        idx_path = Path(ops_dir) / GRAVEYARD_INDEX_FILENAME
        if idx_path.is_file():
            try:
                raw = json.loads(idx_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict) and isinstance(raw.get("scars"), list):
                    return [dict(item) for item in raw["scars"] if isinstance(item, dict)]
            except (OSError, json.JSONDecodeError):
                pass
    return [dict(item) for item in DEFAULT_SEED_SCARS]


def query_graveyard_for_brief(
    globs: Sequence[str],
    tags: Sequence[str] = (),
    ops_dir: str | Path | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Query relevant anti-scar advisories for L0/L1/L2 launch briefs.

    Reads ``<ops_dir>/graveyard_scars_index.json`` when present and falls back
    gracefully to :data:`DEFAULT_SEED_SCARS` when ``ops_dir`` is ``None`` or
    unseeded.
    """
    if limit <= 0:
        return []
    scars = _load_scar_index(ops_dir)
    norm_globs = [_normalize_glob_pattern(g) for g in globs if str(g).strip()]
    norm_tags = {str(t).strip().lower() for t in tags if str(t).strip()}

    scored: list[tuple[int, int, str, dict[str, Any]]] = []
    severity_rank = {"critical": 3, "high": 2, "medium": 1, "low": 0}
    for scar in scars:
        scar_globs = [_normalize_glob_pattern(g) for g in scar.get("globs", ())]
        scar_tags = {str(t).strip().lower() for t in scar.get("tags", ())}

        matched_globs = [
            qg for qg in norm_globs if any(_glob_matches(qg, sg) for sg in scar_globs)
        ]
        matched_tags = sorted(norm_tags & scar_tags)

        score = len(matched_globs) * 3 + len(matched_tags) * 2
        if score <= 0:
            continue
        sev_score = severity_rank.get(str(scar.get("severity", "medium")).lower(), 1)
        result_item = dict(scar)
        result_item["match_score"] = score
        result_item["matched_globs"] = matched_globs
        result_item["matched_tags"] = matched_tags
        scored.append((score, sev_score, str(scar.get("id", "")), result_item))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [item[3] for item in scored[:limit]]


def format_brief_scar_advisories(advisories: Sequence[dict[str, Any]]) -> str:
    """Format matched scar advisories as concise markdown bullets for launch briefs."""
    if not advisories:
        return ""
    lines = ["### Pre-Launch Causal Graveyard Advisories"]
    for adv in advisories:
        scar_id = str(adv.get("id", "unknown-scar"))
        severity = str(adv.get("severity", "medium")).upper()
        title = str(adv.get("title", scar_id))
        mitigation = str(adv.get("mitigation", "")).strip()
        if mitigation:
            lines.append(f"- **[{severity}] `{scar_id}`** — {title}. *Mitigation:* {mitigation}")
        else:
            lines.append(f"- **[{severity}] `{scar_id}`** — {title}.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Stage 1: Cognitive Profiler + Trace-JIT
# ---------------------------------------------------------------------------


def _parse_trace_line_to_record(raw: Mapping[str, Any]) -> CognitiveTraceRecord | None:
    """Parse either a native ``CognitiveTraceRecord`` dict or a hook telemetry envelope."""
    if "trace_signature_hash" in raw and "binding_classification" in raw:
        try:
            return CognitiveTraceRecord.from_dict(raw)
        except (KeyError, TypeError, ValueError):
            return None

    # Compact hook telemetry envelope from hooks/dogfood_telemetry_hook.py
    if "event_type" in raw and "tool_name" in raw:
        event_type_raw = raw.get("event_type")
        tool_name_raw = raw.get("tool_name")
        if not (isinstance(event_type_raw, str) and event_type_raw.strip()):
            return None
        if not (isinstance(tool_name_raw, str) and tool_name_raw.strip()):
            return None
        event_type = event_type_raw.strip()
        tool_name = tool_name_raw.strip()

        signature_raw = raw.get("signature")
        if signature_raw is not None:
            if not (isinstance(signature_raw, str) and signature_raw.strip()):
                return None
            signature = signature_raw.strip()
        else:
            signature = f"{tool_name}:call"

        status_raw = raw.get("status")
        if status_raw is not None:
            if not (isinstance(status_raw, str) and status_raw.strip()):
                return None
            status = status_raw.strip().lower()
        else:
            status = "unknown"

        duration_raw = raw.get("duration_ms")
        if duration_raw is not None:
            if not (
                isinstance(duration_raw, (int, float))
                and not isinstance(duration_raw, bool)
                and duration_raw >= 0
            ):
                return None
            duration_ms = float(duration_raw)
        else:
            duration_ms = 0.0

        ts_raw = raw.get("ts_utc")
        if ts_raw is not None:
            if not (isinstance(ts_raw, str) and ts_raw.strip()):
                return None
            timestamp_utc = ts_raw.strip()
        else:
            timestamp_utc = utc_now_iso()

        sig_hash = canonical_digest({"signature": signature, "tool_name": tool_name})
        inp_hash = canonical_digest({"event_type": event_type, "ts": str(ts_raw or "")})
        guard_result = "pass" if status == "ok" else ("bailout" if status == "error" else "not_applicable")
        return CognitiveTraceRecord(
            trace_signature_hash=sig_hash,
            tier="T3",
            perception_input_hash=inp_hash,
            perception_diff_bytes=0,
            read_set_keys=(tool_name,),
            binding_classification=BindingClassification(
                constants=[tool_name],
                inputs=[signature],
                transforms=[],
                residual_llm_slots=0,
            ),
            guard_result=guard_result,
            bailout_reason="hook_error" if status == "error" else None,
            tokens_in=0,
            tokens_out=0,
            wall_clock_ms=duration_ms,
            outcome_verified=(status == "ok"),
            timestamp_utc=timestamp_utc,
        )
    return None


def _run_stage_cognitive_profiler_and_jit(repo_root: Path, ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    hook_ledger_path = ops_dir / COGNITIVE_TRACE_FILENAME
    seeded_ledger_path = ops_dir / SEEDED_TRACE_FILENAME
    artifacts: list[str] = []

    records: list[CognitiveTraceRecord] = []
    source_kind = "hook_ledger"
    hook_envelopes_parsed = 0
    native_records_parsed = 0
    skipped_lines = 0

    if hook_ledger_path.is_file() and hook_ledger_path.stat().st_size > 0:
        artifacts.append(str(hook_ledger_path))
        with hook_ledger_path.open("r", encoding="utf-8-sig") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    skipped_lines += 1
                    continue
                if not isinstance(obj, Mapping):
                    skipped_lines += 1
                    continue
                is_hook = "event_type" in obj and "tool_name" in obj and "trace_signature_hash" not in obj
                rec = _parse_trace_line_to_record(obj)
                if rec is None:
                    skipped_lines += 1
                    continue
                records.append(rec)
                if is_hook:
                    hook_envelopes_parsed += 1
                else:
                    native_records_parsed += 1

    if not records:
        source_kind = "deterministic_seed"
        seeded_ledger = CognitiveTraceLedger(path=seeded_ledger_path)
        artifacts.append(str(seeded_ledger_path))
        existing = seeded_ledger.read_records()
        if not existing:
            hot_sig = canonical_digest({"op": "check_public_hygiene", "repo": "fractalpus"})
            for idx in range(6):
                rec = CognitiveTraceRecord(
                    trace_signature_hash=hot_sig,
                    tier="T3",
                    perception_input_hash=canonical_digest({"run": idx}),
                    perception_diff_bytes=128,
                    read_set_keys=("repo_manifest", "hygiene_rules"),
                    binding_classification=BindingClassification(
                        constants=["scripts/check_public_hygiene.py"],
                        inputs=["repo_root"],
                        transforms=["strip_ansi"],
                        residual_llm_slots=0,
                    ),
                    guard_result="pass",
                    tokens_in=600,
                    tokens_out=200,
                    wall_clock_ms=14.0 + idx,
                    outcome_verified=True,
                )
                seeded_ledger.append(rec)
            existing = seeded_ledger.read_records()
        records = existing
        native_records_parsed = len(records)

    profiler = CognitiveProfiler()
    summaries = profiler.summarize(records)
    promo_candidates = profiler.promotion_candidates(records)
    demotion_alerts = profiler.demotion_alerts(records)

    # Exercise ReadSetMemoGraph early-cutoff and cache hit behavior
    memo = ReadSetMemoGraph()
    memo.set_input("repo_name", repo_root.name)
    memo.set_input("hygiene_enabled", True)
    memo.define_node(
        "repo_digest",
        ["repo_name", "hygiene_enabled"],
        lambda vals: canonical_digest({"repo": vals["repo_name"], "hygiene": vals["hygiene_enabled"]}),
    )
    memo.define_node(
        "check_plan",
        ["repo_digest"],
        lambda vals: {"digest": vals["repo_digest"], "checks": ["hygiene", "graveyard", "skills"]},
    )
    _first = memo.get("check_plan")
    _second = memo.get("check_plan")
    memo.set_input("repo_name", repo_root.name)  # unchanged -> early cutoff / cache hit
    _third = memo.get("check_plan")

    # Exercise GuardedTrace + IRTGuard using evidence-derived inputs (pass run + bailout fallback run)
    observed_record_count = len(records)
    observed_signature_count = len(summaries)
    repo_name_input = repo_root.name.strip() if repo_root.name else ""
    trace = GuardedTrace(
        name="dogfood_ops_preflight",
        steps=[
            TraceStep(
                name="validate_context",
                guards=[
                    non_null_guard("repo_name"),
                    schema_guard("file_count", int),
                    range_guard("file_count", min_value=1, max_value=100000),
                    schema_guard("signature_count", int),
                    range_guard("signature_count", min_value=1, max_value=100000),
                ],
                action=lambda st: {**st, "validated": True, "route": "system1_jit"},
            ),
            TraceStep(
                name="emit_decision",
                guards=[non_null_guard("validated")],
                action=lambda st: {**st, "status": "ok"},
            ),
        ],
    )
    pass_res = trace.execute(
        {
            "repo_name": repo_name_input or None,
            "file_count": observed_record_count,
            "signature_count": observed_signature_count,
        }
    )
    bailout_res = trace.execute(
        {
            "repo_name": None,
            "file_count": observed_record_count,
            "signature_count": observed_signature_count,
        },
        fallback_t4=lambda bailout: {"status": "fallback_handled", "guard": bailout.guard_name},
        fallback_tokens=1000,
    )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    jit_ok = pass_res.succeeded and pass_res.guard_result == "pass" and bailout_res.guard_result == "bailout"
    assumed_tokens_per_t4_call = 1000
    modeled_tokens_saved = (len(promo_candidates) * assumed_tokens_per_t4_call) + (
        assumed_tokens_per_t4_call if pass_res.guard_result == "pass" else 0
    )

    has_real_telemetry = (
        source_kind == "hook_ledger" and observed_record_count > 0 and observed_signature_count > 0
    )
    if has_real_telemetry:
        stage_evidence_class: EvidenceClass = "live_local_os_or_fs" if jit_ok else "degraded"
        stage_live_verified = bool(live_mode and jit_ok)
        mode_note = "" if live_mode else " (live_mode=False; live_verified suppressed)"
        provenance_summary = (
            f"Loaded {len(records)} real trace record(s) from {hook_ledger_path} "
            f"(native_records_parsed={native_records_parsed}, "
            f"hook_envelopes_parsed={hook_envelopes_parsed}){mode_note}."
        )
    else:
        stage_evidence_class = "synthetic_smoke"
        stage_live_verified = False
        provenance_summary = (
            f"No real {COGNITIVE_TRACE_FILENAME} records found; "
            f"used {len(records)} deterministic seed trace(s) from {seeded_ledger_path}."
        )

    return EngineStageReceipt(
        engine_id="cognitive_profiler_trace_jit",
        stage_name="Cognitive Profiler + Trace-JIT",
        status="ok" if jit_ok else "degraded",
        unit_verified=bool(jit_ok),
        live_verified=stage_live_verified,
        latency_ms=elapsed_ms,
        metrics={
            "source_kind": source_kind,
            "records_ingested": len(records),
            "hook_envelopes_parsed": hook_envelopes_parsed,
            "native_records_parsed": native_records_parsed,
            "skipped_lines": skipped_lines,
            "unique_signatures": len(summaries),
            "promotion_candidates": len(promo_candidates),
            "demotion_alerts": len(demotion_alerts),
            "memo_cache_hits": memo.total_cache_hits,
            "memo_early_cutoffs": memo.total_early_cutoffs,
            "memo_recomputes": memo.total_recomputes,
            "jit_pass_succeeded": pass_res.succeeded,
            "jit_bailout_guard": bailout_res.bailout.guard_name if bailout_res.bailout else None,
        },
        artifacts=artifacts,
        measured_benefit={
            "observed_records": len(records),
            "observed_memo_cache_hits": memo.total_cache_hits,
            "observed_jit_zero_token_passes": 1 if pass_res.succeeded and pass_res.tokens_used == 0 else 0,
            "observed_promotion_candidates": len(promo_candidates),
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": f"Assumes {assumed_tokens_per_t4_call} tokens per bypassed T4 LLM call.",
            "estimated_tokens_saved": modeled_tokens_saved,
        },
        evidence_class=stage_evidence_class,
        synthetic_smoke_ok=bool(jit_ok),
        provenance_summary=provenance_summary,
    )


# ---------------------------------------------------------------------------
# Stage 2: Blackboard & Causal Graveyard Execution Wrapper
# ---------------------------------------------------------------------------


def _run_stage_blackboard_graveyard(ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    seed_result = seed_causal_graveyard(ops_dir)
    advisories = query_graveyard_for_brief(
        globs=["docs/**", "tests/**"],
        tags=["pytest", "docs"],
        ops_dir=ops_dir,
        limit=5,
    )
    formatted = format_brief_scar_advisories(advisories)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    ok = (
        seed_result["active_scar_count"] >= len(DEFAULT_SEED_SCARS)
        and seed_result["injection_preview_chars"] < 800
        and len(advisories) >= 1
        and len(formatted) > 0
    )
    real_non_seed_scar_count = int(seed_result["real_non_seed_scar_count"])
    active_non_seed_ids = set(seed_result.get("active_non_seed_scar_ids", ()))
    non_seed_advisory_hits = [
        str(a["id"]) for a in advisories if str(a.get("id", "")) in active_non_seed_ids
    ]
    if non_seed_advisory_hits:
        stage_evidence_class: EvidenceClass = "live_local_os_or_fs" if ok else "degraded"
        stage_live_verified = bool(live_mode and ok)
        mode_note = "" if live_mode else " (live_mode=False; live_verified suppressed)"
        provenance_summary = (
            f"Matched {len(non_seed_advisory_hits)} eligible active non-seed scar(s) "
            f"in brief advisory recall ({', '.join(non_seed_advisory_hits)}) from "
            f"{seed_result['graveyard_path']}{mode_note}."
        )
    else:
        stage_evidence_class = "synthetic_smoke"
        stage_live_verified = False
        if real_non_seed_scar_count > 0:
            provenance_summary = (
                f"Found {real_non_seed_scar_count} active non-seed scar(s) in "
                f"{seed_result['graveyard_path']}, but none matched brief advisory recall."
            )
        else:
            provenance_summary = (
                "Only DEFAULT_SEED_SCARS (episode_id='self_host_dogfood_seed') are active; "
                "no eligible non-seed graveyard scar participated in advisory recall."
            )

    return EngineStageReceipt(
        engine_id="blackboard_causal_graveyard",
        stage_name="Stigmergic Blackboard & Causal Graveyard",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=stage_live_verified,
        latency_ms=elapsed_ms,
        metrics={
            "total_seed_scars": seed_result["total_seed_scars"],
            "newly_seeded_scars": seed_result["newly_seeded_scars"],
            "active_scar_count": seed_result["active_scar_count"],
            "real_non_seed_scar_count": real_non_seed_scar_count,
            "non_seed_advisory_hits": non_seed_advisory_hits,
            "ranked_entry_count": seed_result["ranked_entry_count"],
            "injection_preview_chars": seed_result["injection_preview_chars"],
            "sample_query_hits": len(advisories),
            "sample_query_scar_ids": [a["id"] for a in advisories],
            "formatted_advisory_chars": len(formatted),
        },
        artifacts=[
            seed_result["blackboard_path"],
            seed_result["graveyard_path"],
            seed_result["index_path"],
        ],
        measured_benefit={
            "active_scars_indexed": seed_result["active_scar_count"],
            "brief_advisories_matched": len(advisories),
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Qualitative prevention of repeat scar incidents via pre-launch brief recall.",
            "estimated_repeat_incidents_avoided": 0,
        },
        evidence_class=stage_evidence_class,
        synthetic_smoke_ok=bool(ok),
        provenance_summary=provenance_summary,
    )


# ---------------------------------------------------------------------------
# Stage 3: Modality Router + WAL Workflow Skill Compiler
# ---------------------------------------------------------------------------


def _run_stage_modality_and_skill_compiler(repo_root: Path, ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    skills_dir = ops_dir / "compiled_skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    modality_receipts_path = skills_dir / "modality_receipts.jsonl"
    wal_path = skills_dir / "ops_workflows.wal.jsonl"
    synthetic_wal_path = skills_dir / SYNTHETIC_WAL_FILENAME
    exec_receipts_path = skills_dir / "skill_exec_receipts.jsonl"

    def _cli_ops_adapter(req: ModalityRouteRequest) -> ModalityAttemptResult:
        if req.action == "check_hygiene_presence":
            script_exists = (repo_root / "scripts" / "check_public_hygiene.py").is_file() or (
                (repo_root / ".ops" / "fractalpus.json").is_file() and (repo_root / "AGENTS.md").is_file()
            )
            return ModalityAttemptResult(
                tier=ModalityTier.CLI_API,
                outcome=ModalityOutcome.SUCCESS if script_exists else ModalityOutcome.FAILURE,
                payload={"script_exists": script_exists, "exit_code": 0 if script_exists else 1},
                reason="deterministic_fs_check" if script_exists else "hygiene_script_missing",
                latency_ms=0.5,
                cost_units=0.1,
            )
        if req.action == "check_pr_closeout_checklist":
            if (repo_root / "scripts" / "check_public_hygiene.py").is_file():
                required_checks = (
                    ("pyproject.toml", (repo_root / "pyproject.toml").is_file()),
                    ("scripts/check_public_hygiene.py", True),
                    ("tests", (repo_root / "tests").is_dir()),
                )
            else:
                required_checks = (
                    (".ops/fractalpus.json", (repo_root / ".ops" / "fractalpus.json").is_file()),
                    ("AGENTS.md", (repo_root / "AGENTS.md").is_file()),
                )
            missing = [label for label, present in required_checks if not present]
            checklist_ready = len(missing) == 0
            return ModalityAttemptResult(
                tier=ModalityTier.CLI_API,
                outcome=ModalityOutcome.SUCCESS if checklist_ready else ModalityOutcome.FAILURE,
                payload={
                    "checklist_ready": checklist_ready,
                    "missing": missing,
                    "exit_code": 0 if checklist_ready else 1,
                },
                reason="deterministic_checklist_check" if checklist_ready else "checklist_prerequisites_missing",
                latency_ms=0.3,
                cost_units=0.1,
            )
        return ModalityAttemptResult(
            tier=ModalityTier.CLI_API,
            outcome=ModalityOutcome.DECLINED,
            reason=f"unsupported_action:{req.action}",
        )

    router = ModalityRouter(
        adapters={ModalityTier.CLI_API: _cli_ops_adapter},
        receipt_log_path=modality_receipts_path,
    )
    route_receipt_1 = router.route(
        ModalityRouteRequest(task_id="dogfood_hygiene", action="check_hygiene_presence", allow_system2_fallback=False)
    )
    route_receipt_2 = router.route(
        ModalityRouteRequest(task_id="dogfood_closeout", action="check_pr_closeout_checklist", allow_system2_fallback=False)
    )

    # Scan candidate WAL files for live_execution trajectories BEFORE writing synthetic fixtures.
    candidate_wal_paths = (
        skills_dir / "live_workflows.wal.jsonl",
        ops_dir / "live_workflows.wal.jsonl",
        wal_path,
    )
    live_rows: list[dict[str, Any]] = []
    live_sha256s: list[str] = []
    live_source_paths: list[str] = []
    seen_source_paths: set[str] = set()
    for cand_path in candidate_wal_paths:
        if not cand_path.is_file():
            continue
        try:
            content = cand_path.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        cand_had_live = False
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                row = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("provenance") == "live_execution":
                verification = row.get("verification")
                if not isinstance(verification, dict):
                    continue
                if verification.get("verified") is not True:
                    continue
                if verification.get("exit_code") != 0:
                    continue
                if verification.get("abstained") is True:
                    continue
                assertions_passed = verification.get("assertions_passed")
                if not (
                    isinstance(assertions_passed, int)
                    and not isinstance(assertions_passed, bool)
                    and assertions_passed > 0
                ):
                    continue
                row_canonical = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                live_rows.append(row)
                live_sha256s.append(hashlib.sha256(row_canonical.encode("utf-8")).hexdigest())
                cand_had_live = True
        if cand_had_live:
            path_str = str(cand_path)
            if path_str not in seen_source_paths:
                seen_source_paths.add(path_str)
                live_source_paths.append(path_str)

    def _step_runner(step: TrajectoryStep, params: dict[str, Any]) -> dict[str, Any]:
        receipt = router.route(
            ModalityRouteRequest(
                task_id=f"replay_{step.action}",
                action=step.action,
                params=params,
                allow_system2_fallback=False,
            )
        )
        payload = dict(receipt.payload or {})
        if not receipt.success:
            return {"exit_code": int(payload.get("exit_code", 1) or 1), "status": "error", **payload}
        if payload.get("exit_code", 0) != 0:
            return {"status": "error", **payload}
        if "script_exists" in payload and not payload["script_exists"]:
            return {"exit_code": 1, "status": "error", **payload}
        if "checklist_ready" in payload and not payload["checklist_ready"]:
            return {"exit_code": 1, "status": "error", **payload}
        return {"exit_code": 0, "status": "ok", **payload}

    compiler = SkillCompiler(min_verified_runs=2)
    compile_error: str | None = None
    compiled_manifests: list[Any] = []
    saved_manifest_paths: list[str] = []
    replay_receipts: list[Any] = []

    if live_rows:
        tmp_wal_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                prefix=".live_wal_",
                suffix=".jsonl",
                dir=str(skills_dir),
                delete=False,
            ) as tmp_fh:
                tmp_wal_path = Path(tmp_fh.name)
                for row in live_rows:
                    tmp_fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
            compiled_manifests = compiler.compile_from_wal(tmp_wal_path, version="1.0.0")
        except Exception as exc:
            compiled_manifests = []
            compile_error = f"{exc.__class__.__name__}: {exc}"
        finally:
            if tmp_wal_path is not None:
                try:
                    tmp_wal_path.unlink()
                except OSError:
                    pass

        for manifest in compiled_manifests:
            out_path = skills_dir / f"{manifest.skill_id}.json"
            _atomic_write_json(out_path, manifest.to_dict())
            saved_manifest_paths.append(str(out_path))

        executor = SkillExecutor(step_runner=_step_runner, receipt_log_path=exec_receipts_path)
        for manifest in compiled_manifests:
            replay_inputs: dict[str, Any] = {"target_name": "dogfood_replay"}
            for row in live_rows:
                wf_name = row.get("workflow_name")
                if wf_name == manifest.workflow_name or wf_name == manifest.skill_id:
                    row_inputs = row.get("inputs")
                    if isinstance(row_inputs, dict):
                        replay_inputs = dict(row_inputs)
                    break
            replay_receipts.append(executor.execute(manifest, replay_inputs))

        replay_hits = sum(1 for r in replay_receipts if r.success and r.execution_mode == "system1_compiled")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ok = (
            route_receipt_1.success
            and route_receipt_2.success
            and len(compiled_manifests) >= 1
            and replay_hits == len(compiled_manifests)
            and compile_error is None
        )
        stage_evidence_class: EvidenceClass = "live_local_os_or_fs" if ok else "degraded"
        stage_live_verified = bool(live_mode and ok)
        mode_note = "" if live_mode else " (live_mode=False; live_verified suppressed)"
        err_note = f" Error: {compile_error}." if compile_error else ""
        provenance_summary = (
            f"Compiled from {len(live_rows)} live_execution WAL trajectory row(s) in "
            f"{', '.join(live_source_paths)} "
            f"(sha256={', '.join(live_sha256s)}){mode_note}.{err_note}"
        )
        stage_artifacts = [
            str(modality_receipts_path),
            *live_source_paths,
            str(exec_receipts_path),
            *saved_manifest_paths,
        ]
    else:
        # Write deterministic idempotent WAL trajectories (2 verified runs each)
        wal_trajectories = [
            WorkflowTrajectory(
                trajectory_id="wal-hygiene-001",
                workflow_name="public_hygiene_gate",
                inputs={"target_name": "repo"},
                steps=[
                    TrajectoryStep(
                        step_index=0,
                        modality="cli_api",
                        action="check_hygiene_presence",
                        params={"target": "repo"},
                        expected_exit_code=0,
                        latency_ms=1.0,
                        tokens_used=0,
                    )
                ],
                outputs={"exit_code": 0, "status": "ok"},
                verification=VerificationReceipt(
                    verified=True,
                    exit_code=0,
                    assertions_passed=2,
                    assertions_total=2,
                    abstained=False,
                    receipt_hash=hashlib.sha256(b"wal-hygiene-001").hexdigest(),
                ),
                source_tier="cli_api",
                total_latency_ms=1.0,
                total_tokens=0,
                timestamp_utc=utc_now_iso(),
            ),
            WorkflowTrajectory(
                trajectory_id="wal-hygiene-002",
                workflow_name="public_hygiene_gate",
                inputs={"target_name": "worktree"},
                steps=[
                    TrajectoryStep(
                        step_index=0,
                        modality="cli_api",
                        action="check_hygiene_presence",
                        params={"target": "worktree"},
                        expected_exit_code=0,
                        latency_ms=1.0,
                        tokens_used=0,
                    )
                ],
                outputs={"exit_code": 0, "status": "ok"},
                verification=VerificationReceipt(
                    verified=True,
                    exit_code=0,
                    assertions_passed=2,
                    assertions_total=2,
                    abstained=False,
                    receipt_hash=hashlib.sha256(b"wal-hygiene-002").hexdigest(),
                ),
                source_tier="cli_api",
                total_latency_ms=1.0,
                total_tokens=0,
                timestamp_utc=utc_now_iso(),
            ),
        ]
        wal_text = "\n".join(json.dumps(t.to_dict(), sort_keys=True) for t in wal_trajectories) + "\n"
        _atomic_write_text(synthetic_wal_path, wal_text)

        compiled_manifests = compiler.compile_from_wal(synthetic_wal_path, version="1.0.0")

        for manifest in compiled_manifests:
            out_path = skills_dir / f"{manifest.skill_id}.json"
            _atomic_write_json(out_path, manifest.to_dict())
            saved_manifest_paths.append(str(out_path))

        executor = SkillExecutor(step_runner=_step_runner, receipt_log_path=exec_receipts_path)
        replay_receipts = [executor.execute(m, {"target_name": "dogfood_replay"}) for m in compiled_manifests]
        replay_hits = sum(1 for r in replay_receipts if r.success and r.execution_mode == "system1_compiled")

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ok = (
            route_receipt_1.success
            and route_receipt_2.success
            and len(compiled_manifests) >= 1
            and replay_hits == len(compiled_manifests)
        )
        stage_evidence_class = "synthetic_smoke"
        stage_live_verified = False
        provenance_summary = (
            "No live_execution WAL rows found; used hardcoded synthetic fixtures "
            f"(wal-hygiene-001/002) in {SYNTHETIC_WAL_FILENAME} only."
        )
        stage_artifacts = [
            str(modality_receipts_path),
            str(synthetic_wal_path),
            str(exec_receipts_path),
            *saved_manifest_paths,
        ]

    if ok:
        r1_5_manifest_path = skills_dir / "public_hygiene_gate_r1_5.manifest.json"
        r1_5_result = run_skill_compiler_r1_5(
            workflow_name="public_hygiene_gate_r1_5",
            step_action="check_hygiene_presence",
            step_runner=_step_runner,
            modality_for_step=lambda action, params: {
                "modality_selected": (
                    route_receipt_1.modality_selected
                    if action == "check_hygiene_presence"
                    else route_receipt_2.modality_selected
                )
                or "cli_api",
                "hit_or_miss": route_receipt_1.hit_or_miss,
                "fallback_to_system2": route_receipt_1.fallback_to_system2,
                "latency_ms": route_receipt_1.latency_ms,
            },
            manifest_out_path=r1_5_manifest_path,
            receipt_log_path=exec_receipts_path,
        )
        r1_5_ok = bool(
            r1_5_result["run_2_variable_extraction"]["extracted_params"]
            and r1_5_result["run_3_held_out_operator"]["success"]
            and r1_5_result["run_3_held_out_operator"]["execution_mode"] == "system1_compiled"
            and r1_5_result["run_4_invalid_assumption_recovery"]["detected"]
            and r1_5_result["run_4_invalid_assumption_recovery"]["recovered"]
            and r1_5_result["run_5_cross_lane_reuse"]["cross_lane_hits"] >= 1
        )
        r1_5_summary = {
            "ok": r1_5_ok,
            "skill_id": r1_5_result["skill_id"],
            "manifest_sha256": r1_5_result["manifest_sha256"],
            "extracted_params": r1_5_result["run_2_variable_extraction"]["extracted_params"],
            "run_3_held_out_hit": bool(
                r1_5_result["run_3_held_out_operator"]["success"]
                and r1_5_result["run_3_held_out_operator"]["execution_mode"] == "system1_compiled"
            ),
            "run_4_recovered": bool(
                r1_5_result["run_4_invalid_assumption_recovery"]["detected"]
                and r1_5_result["run_4_invalid_assumption_recovery"]["recovered"]
            ),
            "cross_lane_hits": r1_5_result["run_5_cross_lane_reuse"]["cross_lane_hits"],
            "baseline_reasoning_calls": r1_5_result["run_5_cross_lane_reuse"]["baseline_reasoning_calls"],
            "compiled_reasoning_calls": r1_5_result["run_5_cross_lane_reuse"]["compiled_reasoning_calls"],
            "reasoning_calls_eliminated": r1_5_result["run_5_cross_lane_reuse"]["reasoning_calls_eliminated"],
        }
        if not r1_5_ok:
            ok = False
            stage_evidence_class = "degraded"
            stage_live_verified = False
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
    else:
        r1_5_summary = {
            "ok": False,
            "skipped": True,
            "reason": "stage_not_ok",
            "reasoning_calls_eliminated": 0,
        }
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    return EngineStageReceipt(
        engine_id="modality_router_skill_compiler",
        stage_name="Modality Router & WAL Skill Compiler",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=stage_live_verified,
        latency_ms=elapsed_ms,
        metrics={
            "modality_routes_ok": int(route_receipt_1.success) + int(route_receipt_2.success),
            "compiled_skill_count": len(compiled_manifests),
            "compiled_skill_ids": [m.skill_id for m in compiled_manifests],
            "replay_hits": replay_hits,
            "replay_total": len(replay_receipts),
            "live_trajectory_count": len(live_rows),
            "live_trajectory_sha256s": live_sha256s,
            "r1_5_lifecycle": r1_5_summary,
        },
        artifacts=stage_artifacts,
        measured_benefit={
            "system1_skills_compiled": len(compiled_manifests),
            "system1_replay_hits": replay_hits,
            "modality_cli_api_hits": int(route_receipt_1.hit_or_miss == "hit") + int(route_receipt_2.hit_or_miss == "hit"),
            "reasoning_calls_eliminated": r1_5_summary["reasoning_calls_eliminated"],
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Assumes 800 tokens saved per compiled System-1 replay replacing a System-2 checklist call.",
            "estimated_tokens_saved": replay_hits * 800,
        },
        error=compile_error,
        evidence_class=stage_evidence_class,
        synthetic_smoke_ok=bool(ok),
        provenance_summary=provenance_summary,
    )


# ---------------------------------------------------------------------------
# Stage 4: Zero-Trust Federated Tablets Publisher & Verifier
# ---------------------------------------------------------------------------


def _run_stage_federated_tablets(ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    tablets_dir = ops_dir / "tablets"
    tablets_dir.mkdir(parents=True, exist_ok=True)

    # Ephemeral per-run HMAC key generated cleanly in memory (no hardcoded secret literals).
    key_id = "local-dogfood-key-v1"
    keyring = PublisherKeyring({key_id: secrets.token_bytes(32)})
    expiry = _future_utc_iso(days=30)
    created = utc_now_iso()

    knowledge_bundle = FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="fractalpus-self-host",
        reason="Share verified dogfood invariant for pre-closeout hygiene gating.",
        expiry_utc=expiry,
        created_utc=created,
        scope_tags=["hygiene", "closeout", "dogfood"],
        payload={
            "rule_id": "rule-public-hygiene-before-closeout",
            "statement": "Run public hygiene verification before PR closeout.",
            "mechanism": "Scans tracked files for credentials, machine paths, and hygiene violations.",
            "counterexamples": ["Skipping hygiene scan on doc-only or generated files"],
            "verifier_suite": [{"kind": "cli", "command": "python -B scripts/check_public_hygiene.py"}],
            "domain_tags": ["hygiene", "release-gate"],
        },
    )
    scar_bundle = FederatedBundle.create(
        artifact_type="graveyard_scar",
        publisher_id="fractalpus-self-host",
        reason="Publish clean-room narrow-pytest regression scar for fleet recall.",
        expiry_utc=expiry,
        created_utc=created,
        scope_tags=["pytest", "docs"],
        payload={
            "scar_id": "narrow-pytest-doc-regression",
            "hypothesis": "Targeted single-file pytest suffices for doc and contract edits.",
            "failure_mode": "Cross-file contract or doc regressions escape narrow test selection.",
            "failing_witness": {"missed_checks": ["doc_link_check", "hygiene_gate"]},
            "domain_tags": ["pytest", "docs"],
        },
    )
    eval_bundle = FederatedBundle.create(
        artifact_type="eval_receipt",
        publisher_id="fractalpus-self-host",
        reason="Record clean-room self-hosting verification receipt.",
        expiry_utc=expiry,
        created_utc=created,
        scope_tags=["eval", "dogfood"],
        payload={
            "benchmark_id": "self-host-dogfood-smoke-v1",
            "manifest_sha256": hashlib.sha256(b"self-host-dogfood-smoke-v1").hexdigest(),
            "outcome": "pass",
            "metrics": {"hygiene_violations": 0, "schema_version": SCHEMA_VERSION},
            "domain_tags": ["dogfood", "smoke"],
        },
    )

    bundles = [
        ("knowledge_tablet.json", knowledge_bundle),
        ("graveyard_scar.json", scar_bundle),
        ("eval_receipt.json", eval_bundle),
    ]
    exported_paths: list[str] = []
    hygiene_violations = 0
    integrity_verified = 0

    for filename, bundle in bundles:
        violations = scan_bundle_hygiene(bundle.to_dict())
        hygiene_violations += len(violations)
        dest = tablets_dir / filename
        export_bundle(bundle, dest, keyring=keyring, key_id=key_id, cfg={"federated_tablets": {"export_enabled": True}})
        loaded = FederatedBundle.from_dict(json.loads(dest.read_text(encoding="utf-8")))
        verify_bundle_integrity(loaded, keyring=keyring, require_signature=True)
        integrity_verified += 1
        exported_paths.append(str(dest))

    def _local_tablet_verifier(bundle: FederatedBundle) -> VerificationResult:
        suite = bundle.payload.get("verifier_suite")
        passed = isinstance(suite, list) and len(suite) > 0
        return VerificationResult(
            passed=passed,
            witness={"verified_by": "self_host_dogfood", "suite_count": len(suite) if isinstance(suite, list) else 0},
        )

    registry = FederatedRegistry(
        tablet_verifier=_local_tablet_verifier,
        keyring=keyring,
        require_signature=True,
    )
    sync_report = registry.sync_from_directory(tablets_dir)
    active = registry.active_bundles()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = (
        hygiene_violations == 0
        and integrity_verified == 3
        and len(sync_report.admitted) == 3
        and len(sync_report.rejected_hygiene) == 0
        and len(sync_report.rejected_integrity) == 0
        and len(active) == 3
    )
    return EngineStageReceipt(
        engine_id="federated_tablets_verifier",
        stage_name="Zero-Trust Federated Tablets Publisher & Verifier",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=False,
        latency_ms=elapsed_ms,
        metrics={
            "exported_count": len(exported_paths),
            "integrity_verified_count": integrity_verified,
            "hygiene_violations": hygiene_violations,
            "admitted_count": len(sync_report.admitted),
            "rejected_hygiene_count": len(sync_report.rejected_hygiene),
            "rejected_integrity_count": len(sync_report.rejected_integrity),
            "active_bundle_count": len(active),
        },
        artifacts=exported_paths,
        measured_benefit={
            "signed_bundles_verified": integrity_verified,
            "bundles_admitted": len(sync_report.admitted),
            "hygiene_violations_blocked": len(sync_report.rejected_hygiene),
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Zero-trust signing and hygiene gating prevent unsafe cross-org knowledge propagation.",
            "estimated_bad_imports_prevented": 0,
        },
        evidence_class="synthetic_smoke",
        synthetic_smoke_ok=bool(ok),
        provenance_summary=(
            "Hardcoded in-process synthetic bundles signed with an ephemeral per-run HMAC key; "
            "no external publisher or registry receipt."
        ),
    )


# ---------------------------------------------------------------------------
# Stage 5: Live Shadow-Evolution Cycle
# ---------------------------------------------------------------------------


_EVAL_SCRIPT_SOURCE = '''"""Deterministic clean-room evaluator for self-host shadow evolution."""
import argparse
import json
from pathlib import Path

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--evaluator-manifest", required=True)
    parser.add_argument("--score", type=float, required=True)
    args = parser.parse_args()
    manifest = json.loads(Path(args.evaluator_manifest).read_text(encoding="utf-8"))
    print(json.dumps({
        "score": args.score,
        "manifest_digest": manifest["manifest_digest"],
        "candidate_strictly_better": args.score > 0.5,
    }))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''


def _run_stage_shadow_evolution(ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    evolve_dir = ops_dir / "evolve"
    evolve_dir.mkdir(parents=True, exist_ok=True)
    eval_script = evolve_dir / "shadow_evaluator.py"
    _atomic_write_text(eval_script, _EVAL_SCRIPT_SOURCE)

    manifest = pin_evaluator_manifest([eval_script], allowed_root=evolve_dir)
    split = create_heldout_split(
        train_task_ids=["train_01", "train_02", "train_03"],
        heldout_task_ids=[f"held_{i:02d}" for i in range(1, 13)],
    )
    iso_ok, iso_reasons = verify_split_isolation(split, list(split.heldout_task_ids))

    created = "2026-01-01T00:00:00Z"
    expiry = "2099-12-31T23:59:59Z"
    cand_a = create_mutation_proposal(
        proposal_id="dogfood_scar_advisory_v1",
        target_surface="prompts",
        reason="Inject concise matched graveyard scar advisories into L0/L1/L2 launch briefs.",
        diff_or_patch={"inject_scar_advisories": True, "max_advisories": 5},
        rollback_pointer="prompts:disable_scar_advisories",
        risk_tier="low",
        created_utc=created,
        expiry_utc=expiry,
        max_waves=10,
        created_wave=1,
        tokens_delta=40,
    )
    cand_b = create_mutation_proposal(
        proposal_id="dogfood_noop_regression_v1",
        target_surface="prompts",
        reason="Control candidate removing pre-launch checklist reminder to test honest rejection.",
        diff_or_patch={"inject_scar_advisories": False, "drop_checklist": True},
        rollback_pointer="prompts:restore_checklist",
        risk_tier="low",
        created_utc=created,
        expiry_utc=expiry,
        max_waves=10,
        created_wave=1,
        tokens_delta=0,
    )

    def _eval_candidate(proposal_digest: str, score: float) -> EvaluationReceipt:
        if live_mode:
            return run_firewalled_evaluation(
                [sys.executable, str(eval_script), "--score", str(score)],
                manifest=manifest,
                candidate_digest=proposal_digest,
                timeout_sec=15.0,
                cwd=evolve_dir,
            )
        return EvaluationReceipt(
            score=score,
            tamper_detected=False,
            unauthorized_effect=False,
            tamper_reasons=(),
            manifest_digest=manifest.manifest_digest,
            candidate_digest=proposal_digest,
            evaluator_stdout=json.dumps({"score": score, "manifest_digest": manifest.manifest_digest}),
            evaluator_stderr="",
            returncode=0,
            unavailable=False,
            candidate_strictly_better=(score > 0.5),
        )

    # Honest deterministic paired outcomes on the 12 held-out tasks
    outcomes_a = [
        PairedTaskOutcome(
            task_id=f"held_{i:02d}",
            baseline_pass=(i <= 3),
            candidate_pass=(i <= 11),
            baseline_latency_ms=25.0,
            candidate_latency_ms=24.0,
            baseline_cost=1.0,
            candidate_cost=0.95,
        )
        for i in range(1, 13)
    ]
    outcomes_b = [
        PairedTaskOutcome(
            task_id=f"held_{i:02d}",
            baseline_pass=(i <= 8),
            candidate_pass=(i <= 5),
            baseline_latency_ms=25.0,
            candidate_latency_ms=28.0,
            baseline_cost=1.0,
            candidate_cost=1.1,
        )
        for i in range(1, 13)
    ]

    neg_ledger = NegativeResultLedger(evolve_dir)
    eval_receipt_a = _eval_candidate(cand_a.proposal_digest, 0.92)
    eval_receipt_b = _eval_candidate(cand_b.proposal_digest, 0.42)

    trial_a = run_paired_shadow_trial(
        cand_a,
        outcomes_a,
        split,
        evaluator_manifest=manifest,
        eval_receipt=eval_receipt_a,
        negative_ledger=neg_ledger,
        current_wave=2,
        bootstrap_resamples=200,
    )
    trial_b = run_paired_shadow_trial(
        cand_b,
        outcomes_b,
        split,
        evaluator_manifest=manifest,
        eval_receipt=eval_receipt_b,
        negative_ledger=neg_ledger,
        current_wave=2,
        bootstrap_resamples=200,
    )

    promoted_ids: list[str] = []
    rejected_ids: list[str] = []
    for prop, trial in ((cand_a, trial_a), (cand_b, trial_b)):
        if trial.verdict == "promote":
            promote_winner(evolve_dir, prop, trial, dry_run=True, current_wave=2)
            promoted_ids.append(prop.proposal_id)
        else:
            rejected_ids.append(prop.proposal_id)
            if prop.proposal_digest not in neg_ledger.failed_digests():
                neg_ledger.record_negative(
                    proposal_id=prop.proposal_id,
                    proposal_digest=prop.proposal_digest,
                    reasons=trial.reasons or ("shadow_trial_rejected",),
                    trial_id=trial.trial_id,
                    trial_digest=trial.trial_digest,
                )

    prune_report = run_auto_prune(
        active_rules=[
            {
                "rule_id": cand_a.proposal_id,
                "reason": cand_a.reason,
                "expiry_utc": cand_a.expiry_utc,
                "max_waves": cand_a.max_waves,
                "created_wave": cand_a.created_wave,
                "delta": 0.25,
                "rollback_pointer": cand_a.rollback_pointer,
            }
        ],
        full_loss=0.10,
        rule_evals=[RuleEval(rule_id=cand_a.proposal_id, tokens=40, loss_without_rule=0.35)],
        current_wave=2,
        dry_run=True,
    )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = iso_ok and trial_a.verdict == "promote" and trial_b.verdict == "reject"
    return EngineStageReceipt(
        engine_id="shadow_evolution_cycle",
        stage_name="Live Shadow-Evolution Cycle",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=False,
        latency_ms=elapsed_ms,
        metrics={
            "split_isolation_ok": iso_ok,
            "split_isolation_reasons": list(iso_reasons),
            "candidate_a_verdict": trial_a.verdict,
            "candidate_a_mcnemar_p": round(trial_a.mcnemar_p_value, 6),
            "candidate_a_reasons": list(trial_a.reasons),
            "candidate_b_verdict": trial_b.verdict,
            "candidate_b_mcnemar_p": round(trial_b.mcnemar_p_value, 6),
            "candidate_b_reasons": list(trial_b.reasons),
            "promoted_ids": promoted_ids,
            "rejected_ids": rejected_ids,
            "negative_ledger_entries": len(neg_ledger.list_entries()),
            "auto_prune_kept": len(prune_report.get("kept", ())),
            "auto_prune_pruned": len(prune_report.get("pruned", ())),
            "firewalled_subprocess_used": bool(live_mode),
        },
        artifacts=[
            str(eval_script),
            str(evolve_dir / "negative_ledger.jsonl"),
        ],
        measured_benefit={
            "candidates_evaluated": 2,
            "candidates_promoted": len(promoted_ids),
            "candidates_rejected": len(rejected_ids),
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Deterministic held-out split smoke; real fleet ROI requires production wave telemetry.",
            "estimated_eval_regressions_blocked": len(rejected_ids),
        },
        evidence_class="synthetic_smoke",
        synthetic_smoke_ok=bool(ok),
        provenance_summary=(
            "Uses hardcoded synthetic paired outcomes (outcomes_a, outcomes_b) "
            f"even when firewalled_subprocess_used={bool(live_mode)}."
        ),
    )


# ---------------------------------------------------------------------------
# Stage 6: Authorized Ghost Hands Session Pool Host Verification
# ---------------------------------------------------------------------------


def _run_stage_gh_pool(ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    gh_dir = ops_dir / "ghost_hands"
    gh_dir.mkdir(parents=True, exist_ok=True)
    preexisting_sentinel = gh_dir / "kill_switch_sentinel"
    telemetry_path = gh_dir / "ghost_hands_pool_telemetry.jsonl"
    lock_path = gh_dir / "host_desktop.lock"
    preexisting_kill_switch_present = preexisting_sentinel.exists()

    isolation_checks_passed = 0
    fencing_check_passed = False
    exclusive_contention_passed = False
    kill_switch_revoked_count = 0
    kill_switch_active_after_trip = False
    workers_leased = 0
    simulated_actions = 0

    with tempfile.TemporaryDirectory(prefix="dogfood_ks_", dir=str(gh_dir)) as ks_tmp:
        kill_switch_path = Path(ks_tmp) / "kill_switch_sentinel"
        pool = GhostHandsSessionPool(
            drivers=[
                HeadlessBrowserCdpDriver(max_concurrency=4, allow_simulated=True),
                VirtualDisplayContainerDriver(max_concurrency=4, allow_simulated=True),
                LocalDesktopExclusiveDriver(max_concurrency=1, allow_simulated=True),
            ],
            kill_switch_path=kill_switch_path,
            telemetry_path=telemetry_path,
            default_ttl_sec=15.0,
            host_desktop_lock_path=lock_path,
            allow_simulated=True,
        )
        try:
            lease_cdp = pool.acquire("agent_cdp_1", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)
            lease_vdisp = pool.acquire("agent_vdisp_1", preferred_backend=BACKEND_VIRTUAL_DISPLAY_CONTAINER)
            workers_leased += 2

            if lease_cdp.display_endpoint != lease_vdisp.display_endpoint:
                isolation_checks_passed += 1

            act_cdp = pool.execute_action(lease_cdp.session_id, lease_cdp.fencing_token, "noop_probe", {"target": "local_sandbox"})
            act_vdisp = pool.execute_action(lease_vdisp.session_id, lease_vdisp.fencing_token, "noop_probe", {"target": "local_sandbox"})
            if act_cdp.isolation_verified and act_vdisp.isolation_verified:
                isolation_checks_passed += 1
            simulated_actions = int(act_cdp.simulated) + int(act_vdisp.simulated)

            # Verify fencing rejects stale/invalid token
            try:
                pool.execute_action(lease_cdp.session_id, lease_cdp.fencing_token + 999, "noop_probe")
            except FencingViolationError:
                fencing_check_passed = True

            # Verify exclusive lock contention on local_desktop_exclusive
            lease_excl = pool.acquire("agent_excl_1", preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE)
            workers_leased += 1
            try:
                pool.acquire("agent_excl_2", preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE, wait_timeout_sec=0.0)
            except ExclusiveLeaseContentionError:
                exclusive_contention_passed = True
            pool.release(lease_excl.session_id, lease_excl.fencing_token)

            # Verify kill-switch revokes remaining active leases
            kill_switch_revoked_count = pool.trigger_kill_switch(reason="self_host_dogfood_smoke")
            kill_switch_active_after_trip = pool.is_kill_switch_active()
            status_snap = pool.status()
        finally:
            pool.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = (
        isolation_checks_passed == 2
        and fencing_check_passed
        and exclusive_contention_passed
        and kill_switch_revoked_count >= 2
        and kill_switch_active_after_trip
    )
    return EngineStageReceipt(
        engine_id="gh_pool_host_verification",
        stage_name="Authorized Ghost Hands Session Pool Host Verification",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=False,
        latency_ms=elapsed_ms,
        metrics={
            "workers_leased": workers_leased,
            "isolation_checks_passed": isolation_checks_passed,
            "fencing_check_passed": fencing_check_passed,
            "exclusive_contention_passed": exclusive_contention_passed,
            "kill_switch_revoked_count": kill_switch_revoked_count,
            "kill_switch_active_after_trip": kill_switch_active_after_trip,
            "preexisting_kill_switch_present": preexisting_kill_switch_present,
            "peak_concurrency": status_snap.get("peak_concurrency", 0),
            "simulated_actions": simulated_actions,
            "driver_mode": "isolated_control_plane_simulated",
        },
        artifacts=[str(telemetry_path)],
        measured_benefit={
            "isolation_checks_passed": isolation_checks_passed,
            "revoked_leases_on_kill_switch": kill_switch_revoked_count,
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Control-plane smoke only; zero physical OS mouse/keyboard input or anti-bot activity.",
            "estimated_cursor_collisions_prevented": 1 if exclusive_contention_passed else 0,
        },
        evidence_class="mock_only",
        synthetic_smoke_ok=bool(ok),
        provenance_summary=(
            "driver_mode='isolated_control_plane_simulated'; "
            "no physical OS input or live browser host receipt."
        ),
    )


def _run_stage_rsi_empirical_checks(
    repo_path: Path,
    ops_path: Path,
    live_mode: bool,
) -> EngineStageReceipt:
    t0 = time.perf_counter()

    # 1. TelemetryMiner check (never fabricates records; reports parse_errors).
    miner_ok = False
    parse_errors = 0
    records_mined = 0
    miner_error: str | None = None
    try:
        from fractalpus.rsi.telemetry_miner import TelemetryMiner

        miner = TelemetryMiner(repo_root=repo_path)
        run_dirs = [ops_path] if ops_path.is_dir() else []
        bundle = miner.mine_run_dirs(run_dirs)
        miner_ok = True
        parse_errors = int(getattr(bundle, "parse_errors", 0))
        records_mined = len(bundle.records)
    except Exception as exc:
        miner_error = f"{exc.__class__.__name__}: {exc}"

    # 2. AdaptiveAnomalyDetector warmup fail-closed check.
    warmup_fail_closed_ok = False
    detector_error: str | None = None
    try:
        from fractalpus.rsi.anomaly_and_synthesis import AdaptiveAnomalyDetector

        detector = AdaptiveAnomalyDetector(warmup_min_samples=5, min_count_floor=1)
        warmup_events = [
            detector.observe("dogfood_warmup_probe", timestamp=1000.0 + i)
            for i in range(4)
        ]
        warmup_fail_closed_ok = all(ev is None for ev in warmup_events)
    except Exception as exc:
        detector_error = f"{exc.__class__.__name__}: {exc}"

    # 3. PolicyMutator AST validation + empirical DR-OPE fail-closed check.
    ast_validation_ok = False
    baseline_ast_ok = False
    forbidden_import_rejected = False
    dr_ope_fail_closed_ok = False
    policy_error: str | None = None
    try:
        from fractalpus.rsi.policy_mutator import (
            PolicyMutator,
            PolicySurface,
            replay_policy_on_trace,
            validate_policy_ast,
        )

        mutator = PolicyMutator()
        baselines = mutator.default_baselines()
        watch_prog = baselines[PolicySurface.WATCH_BACKOFF]
        baseline_ast_ok, _, _ = validate_policy_ast(
            watch_prog.source_code,
            watch_prog.function_name,
        )
        bad_ast_ok, _, _ = validate_policy_ast(
            "import os\ndef watch_backoff_seconds(s, r, c):\n    return 1.0\n",
            "watch_backoff_seconds",
        )
        forbidden_import_rejected = not bad_ast_ok
        ast_validation_ok = bool(baseline_ast_ok and forbidden_import_rejected)

        replay_res = replay_policy_on_trace(
            watch_prog,
            {"stall_seconds": 30.0, "retry_count": 1, "compactions": 0},
        )
        dr_ope_fail_closed_ok = getattr(replay_res, "empirical_available", None) is False
    except Exception as exc:
        policy_error = f"{exc.__class__.__name__}: {exc}"

    # 4. immutable_rails negative control (honestly report unchecked if unavailable).
    immutable_rails_checked = False
    immutable_rails_blocked_ok = False
    try:
        from fractalpus.rsi import immutable_rails

        immutable_rails_checked = True
        try:
            immutable_rails.check_path_immutable("hooks/guard_universal_safety.py")
        except immutable_rails.ImmutableRailViolation:
            immutable_rails_blocked_ok = True
    except ImportError:
        immutable_rails_checked = False
        immutable_rails_blocked_ok = False

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = bool(
        miner_ok
        and warmup_fail_closed_ok
        and ast_validation_ok
        and dr_ope_fail_closed_ok
        and (not immutable_rails_checked or immutable_rails_blocked_ok)
    )
    has_live_telemetry = bool(
        live_mode
        and (
            (ops_path / COGNITIVE_TRACE_FILENAME).is_file()
            or records_mined > 0
        )
    )
    evidence_class: EvidenceClass = (
        "live_local_os_or_fs" if has_live_telemetry else "synthetic_smoke"
    )
    live_verified = bool(ok and evidence_class == "live_local_os_or_fs")

    errors = [e for e in (miner_error, detector_error, policy_error) if e]
    return EngineStageReceipt(
        engine_id="rsi_empirical_checks",
        stage_name="RSI Empirical Fail-Closed Checks",
        status="ok" if ok else "degraded",
        unit_verified=ok,
        live_verified=live_verified,
        latency_ms=elapsed_ms,
        metrics={
            "miner_ok": miner_ok,
            "parse_errors": parse_errors,
            "records_mined": records_mined,
            "warmup_fail_closed_ok": warmup_fail_closed_ok,
            "baseline_ast_ok": baseline_ast_ok,
            "forbidden_import_rejected": forbidden_import_rejected,
            "ast_validation_ok": ast_validation_ok,
            "dr_ope_fail_closed_ok": dr_ope_fail_closed_ok,
            "immutable_rails_checked": immutable_rails_checked,
            "immutable_rails_blocked_ok": immutable_rails_blocked_ok,
        },
        measured_benefit={
            "miner_ok": int(miner_ok),
            "parse_errors": parse_errors,
            "records_mined": records_mined,
            "warmup_fail_closed_ok": int(warmup_fail_closed_ok),
            "ast_validation_ok": int(ast_validation_ok),
            "dr_ope_fail_closed_ok": int(dr_ope_fail_closed_ok),
            "immutable_rails_checked": int(immutable_rails_checked),
            "immutable_rails_blocked_ok": int(immutable_rails_blocked_ok),
        },
        modeled_benefit={
            "is_modeled": False,
            "assumptions": "Direct empirical RSI fail-closed checks; zero modeled uplift.",
            "estimated_tokens_saved": 0,
        },
        error="; ".join(errors) if errors else None,
        evidence_class=evidence_class,
        synthetic_smoke_ok=ok,
        provenance_summary=(
            f"live_mode={live_mode}; records_mined={records_mined}; parse_errors={parse_errors}; "
            f"warmup_fail_closed_ok={warmup_fail_closed_ok}; ast_validation_ok={ast_validation_ok}; "
            f"dr_ope_fail_closed_ok={dr_ope_fail_closed_ok}; "
            f"immutable_rails_checked={immutable_rails_checked}; "
            f"immutable_rails_blocked_ok={immutable_rails_blocked_ok}."
        ),
    )


# ---------------------------------------------------------------------------
# Public API: Downstream Onboarding Defaults Verification
# ---------------------------------------------------------------------------

_ONBOARD_CONCURRENCY_KEYS: tuple[tuple[str, str], ...] = (
    ("topology", "max_parallel_l1"),
    ("topology", "max_parallel_l2_per_l1"),
    ("topology", "max_parallel_l3_per_l2"),
    ("topology", "max_subagents_per_l3"),
    ("topology", "max_workers_per_l2"),
    ("planning", "default_max_l2_per_l1"),
)
_ONBOARD_GHOST_HANDS_KEYS: tuple[str, ...] = (
    "enabled",
    "tier_a_autonomous",
    "tier_b_require_human_confirm",
    "hard_privacy_rail",
    "captures_outside_git",
)
_ONBOARD_GITIGNORE_ENTRIES: tuple[str, ...] = (
    ".ops/",
    ".ops/captures/",
    "*.gh-capture.png",
    "*.gh-capture.mp4",
)
_ONBOARD_CONSUMER_PYPROJECT = (
    '[project]\n'
    'name = "dogfood-consumer"\n'
    'version = "0.1.0"\n'
)
_ONBOARD_PROBE_SCRIPT = """
import json
from pathlib import Path
import sys

temp_repo = Path(sys.argv[1]).resolve()
import fractalpus
from fractalpus.doctor import run_doctor
from fractalpus.polyglot_onboard import apply_onboarding, synthesize_ops_config

config_path = apply_onboarding(temp_repo)
config = json.loads(config_path.read_text(encoding="utf-8"))
synthesized = synthesize_ops_config(temp_repo)
synthesize_consistent = (synthesized == config)
gitignore_path = temp_repo / ".gitignore"
gitignore_text = gitignore_path.read_text(encoding="utf-8") if gitignore_path.is_file() else ""

doctor_clean_ok = False
doctor_error = None
try:
    doctor_res = run_doctor(temp_repo, check="config.schema_valid")
    doctor_clean_ok = (
        isinstance(doctor_res, dict)
        and "schema_version" in doctor_res
        and isinstance(doctor_res.get("checks"), list)
    )
except Exception as exc:
    doctor_clean_ok = False
    doctor_error = f"{exc.__class__.__name__}: {exc}"

print(json.dumps({
    "fractalpus_file": str(Path(fractalpus.__file__).resolve()),
    "config": config,
    "synthesize_consistent": synthesize_consistent,
    "gitignore_text": gitignore_text,
    "doctor_clean_ok": doctor_clean_ok,
    "doctor_error": doctor_error,
}))
""".strip()


def _seed_onboarding_consumer_repo(temp_repo: Path) -> Path:
    temp_repo.mkdir(parents=True, exist_ok=True)
    (temp_repo / "pyproject.toml").write_text(
        _ONBOARD_CONSUMER_PYPROJECT,
        encoding="utf-8",
        newline="\n",
    )
    return temp_repo


def _evaluate_onboarding_payload(
    *,
    config: dict[str, Any],
    gitignore_text: str,
    doctor_clean_ok: bool,
    synthesize_consistent: bool,
) -> dict[str, Any]:
    missing_or_capped_concurrency_keys: list[str] = []
    for section_name, key in _ONBOARD_CONCURRENCY_KEYS:
        section = config.get(section_name)
        if not (isinstance(section, dict) and key in section and section[key] is None):
            missing_or_capped_concurrency_keys.append(f"{section_name}.{key}")
    all_6_concurrency_keys_unlimited = len(missing_or_capped_concurrency_keys) == 0

    ghost_hands = config.get("ghost_hands")
    ghost_hands_failed_keys: list[str] = []
    if not isinstance(ghost_hands, dict):
        ghost_hands_failed_keys = [f"ghost_hands.{k}" for k in _ONBOARD_GHOST_HANDS_KEYS]
    else:
        for key in _ONBOARD_GHOST_HANDS_KEYS:
            if ghost_hands.get(key) is not True:
                ghost_hands_failed_keys.append(f"ghost_hands.{key}")
    ghost_hands_default_on = len(ghost_hands_failed_keys) == 0

    gitignore_lines = {line.strip() for line in gitignore_text.splitlines()}
    missing_gitignore_entries = [
        entry for entry in _ONBOARD_GITIGNORE_ENTRIES if entry not in gitignore_lines
    ]
    gitignore_hard_privacy_ok = len(missing_gitignore_entries) == 0

    return {
        "all_6_concurrency_keys_unlimited": all_6_concurrency_keys_unlimited,
        "missing_or_capped_concurrency_keys": missing_or_capped_concurrency_keys,
        "ghost_hands_default_on": ghost_hands_default_on,
        "ghost_hands_failed_keys": ghost_hands_failed_keys,
        "gitignore_hard_privacy_ok": gitignore_hard_privacy_ok,
        "missing_gitignore_entries": missing_gitignore_entries,
        "doctor_clean_ok": bool(doctor_clean_ok),
        "synthesize_consistent": bool(synthesize_consistent),
    }


def _run_onboarding_probe_subprocess(
    *,
    temp_repo: Path,
    cwd: Path,
    env: dict[str, str],
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _ONBOARD_PROBE_SCRIPT, str(temp_repo)],
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, f"{exc.__class__.__name__}: {exc}"

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if len(detail) > 400:
            detail = detail[-400:]
        return None, f"returncode={proc.returncode}: {detail}"

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"JSONDecodeError: {exc}"

    if not isinstance(payload, dict):
        return None, f"Unexpected probe JSON type: {type(payload).__name__}"
    return payload, None


def verify_downstream_onboarding_defaults(
    ops_dir: str | Path,
    *,
    live_mode: bool = True,
    repo_root: str | Path | None = None,
) -> EngineStageReceipt:
    """Verify downstream polyglot onboarding defaults, privacy rails, and clean PYTHONPATH."""
    t0 = time.perf_counter()
    repo_path = (
        Path(__file__).resolve().parents[1]
        if repo_root is None
        else Path(repo_root).resolve()
    )
    ops_path = Path(ops_dir).resolve()
    ops_path.mkdir(parents=True, exist_ok=True)

    installed_wheel_available = False
    pythonpath_empty_installed_ok = False
    pythonpath_empty_subprocess_ok = False
    subprocess_mode = "skipped_unit_only" if not live_mode else "subprocess_failed"
    errors: list[str] = []
    payload: dict[str, Any] | None = None

    with tempfile.TemporaryDirectory(prefix="dogfood_onboard_", dir=str(ops_path)) as tmp_root:
        tmp_base = Path(tmp_root)

        if not live_mode:
            temp_repo = _seed_onboarding_consumer_repo(tmp_base / "consumer_unit")
            try:
                from fractalpus.doctor import run_doctor
                from fractalpus.polyglot_onboard import apply_onboarding, synthesize_ops_config

                config_path = apply_onboarding(temp_repo)
                config = json.loads(config_path.read_text(encoding="utf-8"))
                synthesized = synthesize_ops_config(temp_repo)
                gitignore_path = temp_repo / ".gitignore"
                gitignore_text = (
                    gitignore_path.read_text(encoding="utf-8")
                    if gitignore_path.is_file()
                    else ""
                )
                doctor_clean_ok = False
                doctor_error: str | None = None
                try:
                    doctor_res = run_doctor(temp_repo, check="config.schema_valid")
                    doctor_clean_ok = (
                        isinstance(doctor_res, dict)
                        and "schema_version" in doctor_res
                        and isinstance(doctor_res.get("checks"), list)
                    )
                except Exception as exc:
                    doctor_clean_ok = False
                    doctor_error = f"{exc.__class__.__name__}: {exc}"
                payload = {
                    "config": config,
                    "synthesize_consistent": bool(synthesized == config),
                    "gitignore_text": gitignore_text,
                    "doctor_clean_ok": doctor_clean_ok,
                    "doctor_error": doctor_error,
                }
                if doctor_error:
                    errors.append(doctor_error)
            except Exception as exc:
                errors.append(f"{exc.__class__.__name__}: {exc}")
        else:
            clean_env = dict(os.environ)
            clean_env["PYTHONPATH"] = ""

            temp_repo_installed = _seed_onboarding_consumer_repo(tmp_base / "consumer_installed")
            attempt1_payload, attempt1_error = _run_onboarding_probe_subprocess(
                temp_repo=temp_repo_installed,
                cwd=temp_repo_installed,
                env=clean_env,
            )
            if attempt1_payload is not None:
                installed_wheel_available = True
                pythonpath_empty_installed_ok = True
            elif attempt1_error:
                errors.append(f"installed_probe: {attempt1_error}")

            target_pkg_dir = (repo_path / "fractalpus").resolve()
            loaded_file = (
                attempt1_payload.get("fractalpus_file")
                if attempt1_payload is not None
                else None
            )
            loaded_dir = (
                Path(loaded_file).resolve().parent
                if isinstance(loaded_file, str) and loaded_file
                else None
            )
            needs_checkout_attempt = (not pythonpath_empty_installed_ok) or (
                (repo_path / "fractalpus" / "polyglot_onboard.py").is_file()
                and loaded_dir != target_pkg_dir
            )

            if needs_checkout_attempt:
                temp_repo_checkout = _seed_onboarding_consumer_repo(tmp_base / "consumer_checkout")
                attempt2_payload, attempt2_error = _run_onboarding_probe_subprocess(
                    temp_repo=temp_repo_checkout,
                    cwd=repo_path,
                    env=clean_env,
                )
                if attempt2_payload is not None:
                    payload = attempt2_payload
                    pythonpath_empty_subprocess_ok = True
                    subprocess_mode = (
                        "installed_and_worktree_verified"
                        if pythonpath_empty_installed_ok
                        else "checkout_cwd_fallback"
                    )
                elif attempt1_payload is not None:
                    payload = attempt1_payload
                    pythonpath_empty_subprocess_ok = True
                    subprocess_mode = "installed_site_packages"
                    if attempt2_error:
                        errors.append(f"checkout_probe: {attempt2_error}")
                else:
                    pythonpath_empty_subprocess_ok = False
                    subprocess_mode = "subprocess_failed"
                    if attempt2_error:
                        errors.append(f"checkout_probe: {attempt2_error}")
            else:
                payload = attempt1_payload
                pythonpath_empty_subprocess_ok = True
                subprocess_mode = "installed_site_packages"

    raw_config = payload.get("config") if isinstance(payload, dict) else None
    eval_res = _evaluate_onboarding_payload(
        config=raw_config if isinstance(raw_config, dict) else {},
        gitignore_text=(
            str(payload.get("gitignore_text", "")) if isinstance(payload, dict) else ""
        ),
        doctor_clean_ok=(
            bool(payload.get("doctor_clean_ok")) if isinstance(payload, dict) else False
        ),
        synthesize_consistent=(
            bool(payload.get("synthesize_consistent")) if isinstance(payload, dict) else False
        ),
    )
    if isinstance(payload, dict) and payload.get("doctor_error"):
        doctor_err_str = str(payload["doctor_error"])
        if doctor_err_str not in errors:
            errors.append(doctor_err_str)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    defaults_ok = bool(
        eval_res["all_6_concurrency_keys_unlimited"]
        and eval_res["ghost_hands_default_on"]
        and eval_res["gitignore_hard_privacy_ok"]
        and eval_res["doctor_clean_ok"]
    )

    if not live_mode:
        ok = defaults_ok
        evidence_class: EvidenceClass = "synthetic_smoke" if ok else "degraded"
        live_verified = False
        unit_verified = bool(ok)
        synthetic_smoke_ok = bool(ok)
        status = "ok" if ok else "degraded"
    else:
        ok = bool(pythonpath_empty_subprocess_ok and defaults_ok)
        if ok:
            status = "ok"
            evidence_class = "live_local_os_or_fs"
            live_verified = True
            unit_verified = True
            synthetic_smoke_ok = True
        else:
            status = "degraded"
            evidence_class = "degraded"
            live_verified = False
            unit_verified = False
            synthetic_smoke_ok = False

    metrics: dict[str, Any] = {
        "installed_wheel_available": installed_wheel_available,
        "pythonpath_empty_installed_ok": pythonpath_empty_installed_ok,
        "pythonpath_empty_subprocess_ok": pythonpath_empty_subprocess_ok,
        "all_6_concurrency_keys_unlimited": eval_res["all_6_concurrency_keys_unlimited"],
        "ghost_hands_default_on": eval_res["ghost_hands_default_on"],
        "gitignore_hard_privacy_ok": eval_res["gitignore_hard_privacy_ok"],
        "doctor_clean_ok": eval_res["doctor_clean_ok"],
        "synthesize_consistent": eval_res["synthesize_consistent"],
        "subprocess_mode": subprocess_mode,
        "missing_or_capped_concurrency_keys": eval_res["missing_or_capped_concurrency_keys"],
        "ghost_hands_failed_keys": eval_res["ghost_hands_failed_keys"],
        "missing_gitignore_entries": eval_res["missing_gitignore_entries"],
    }

    return EngineStageReceipt(
        engine_id="downstream_onboarding_checks",
        stage_name="Downstream Onboarding Defaults & Clean PYTHONPATH Verification",
        status=status,
        unit_verified=unit_verified,
        live_verified=live_verified,
        latency_ms=elapsed_ms,
        metrics=metrics,
        measured_benefit={
            "all_6_concurrency_keys_unlimited": int(eval_res["all_6_concurrency_keys_unlimited"]),
            "ghost_hands_default_on": int(eval_res["ghost_hands_default_on"]),
            "gitignore_hard_privacy_ok": int(eval_res["gitignore_hard_privacy_ok"]),
            "doctor_clean_ok": int(eval_res["doctor_clean_ok"]),
            "pythonpath_empty_subprocess_ok": int(pythonpath_empty_subprocess_ok),
        },
        modeled_benefit={
            "is_modeled": False,
            "assumptions": "Direct downstream onboarding verification; zero modeled uplift.",
            "estimated_tokens_saved": 0,
        },
        error="; ".join(errors) if errors else None,
        evidence_class=evidence_class,
        synthetic_smoke_ok=synthetic_smoke_ok,
        provenance_summary=(
            f"live_mode={live_mode}; subprocess_mode={subprocess_mode}; "
            f"installed_wheel_available={installed_wheel_available}; "
            f"pythonpath_empty_installed_ok={pythonpath_empty_installed_ok}; "
            f"pythonpath_empty_subprocess_ok={pythonpath_empty_subprocess_ok}; "
            f"all_6_concurrency_keys_unlimited={eval_res['all_6_concurrency_keys_unlimited']}; "
            f"ghost_hands_default_on={eval_res['ghost_hands_default_on']}; "
            f"gitignore_hard_privacy_ok={eval_res['gitignore_hard_privacy_ok']}; "
            f"doctor_clean_ok={eval_res['doctor_clean_ok']}."
        ),
    )


# ---------------------------------------------------------------------------
# Public API: Autonomous Downstream Repo Mission Dogfood & Airlock
# ---------------------------------------------------------------------------


def _run_git_cmd(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def _create_sterile_dogfood_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    init_res = _run_git_cmd(repo_dir, "init")
    if init_res.returncode != 0:
        raise RuntimeError(f"git init failed: {init_res.stderr.strip()}")
    _run_git_cmd(repo_dir, "config", "user.name", "Fractalpus Dogfood")
    _run_git_cmd(repo_dir, "config", "user.email", "dogfood@example.invalid")
    _run_git_cmd(repo_dir, "checkout", "-B", "main")

    gitignore_content = (
        ".ops/\n"
        ".ops/captures/\n"
        "*.gh-capture.png\n"
        "*.gh-capture.mp4\n"
        "__pycache__/\n"
        ".pytest_cache/\n"
    )
    (repo_dir / ".gitignore").write_text(gitignore_content, encoding="utf-8", newline="\n")
    _run_git_cmd(repo_dir, "add", ".gitignore")
    commit_main = _run_git_cmd(repo_dir, "commit", "-m", "chore: initialize sterile dogfood repo")
    if commit_main.returncode != 0:
        raise RuntimeError(f"git commit on main failed: {commit_main.stderr.strip()}")

    branch_res = _run_git_cmd(repo_dir, "checkout", "-b", "feat/dogfood-mission")
    if branch_res.returncode != 0:
        raise RuntimeError(f"git checkout feature branch failed: {branch_res.stderr.strip()}")

    (repo_dir / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
        newline="\n",
    )
    tests_dir = repo_dir / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "test_app.py").write_text(
        "from app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    _run_git_cmd(repo_dir, "add", "app.py", "tests/test_app.py")
    commit_feat = _run_git_cmd(repo_dir, "commit", "-m", "feat: add sample module and test")
    if commit_feat.returncode != 0:
        raise RuntimeError(f"git commit on feature branch failed: {commit_feat.stderr.strip()}")

    import fractalpus

    downstream_ver = str(getattr(fractalpus, "__version__", "")).strip() or "dev"

    ops_subdir = repo_dir / ".ops"
    ops_subdir.mkdir(parents=True, exist_ok=True)
    (ops_subdir / "fractalpus.json").write_text(
        json.dumps(
            {
                "version": downstream_ver,
                "fractalpus_version": downstream_ver,
                "schema_version": "1.0",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    hook_receipts = [
        {"stage": "S1", "hook": "s1_preflight", "status": "ok", "ts_utc": utc_now_iso()},
        {"stage": "S2", "hook": "s2_postflight", "status": "ok", "ts_utc": utc_now_iso()},
    ]
    (ops_subdir / "hook_receipts.jsonl").write_text(
        "".join(json.dumps(item, sort_keys=True) + "\n" for item in hook_receipts),
        encoding="utf-8",
        newline="\n",
    )
    return repo_dir


def verify_downstream_repo_mission_dogfood(
    ops_dir: str | Path,
    *,
    downstream_repo: str | Path | None = None,
    live_mode: bool = True,
    repo_root: str | Path | None = None,
) -> EngineStageReceipt:
    """Verify end-to-end autonomous downstream repo mission dogfood and public/private airlock."""
    del repo_root
    t0 = time.perf_counter()
    ops_path = Path(ops_dir).resolve()
    ops_path.mkdir(parents=True, exist_ok=True)

    errors: list[str] = []
    dogfood_result: dict[str, Any] = {}
    airlock_fail_closed_ok: bool | None = None
    downstream_repo_provided = downstream_repo is not None

    try:
        from fractalpus.downstream_transfer_gate import (
            evaluate_public_private_airlock,
            run_downstream_repo_mission_dogfood,
        )

        if downstream_repo is not None:
            dogfood_result = run_downstream_repo_mission_dogfood(
                downstream_repo,
                ops_dir=ops_path,
                run_tests=live_mode,
            )
        else:
            with tempfile.TemporaryDirectory(prefix="dogfood_mission_", dir=str(ops_path)) as tmp_root:
                tmp_base = Path(tmp_root)
                sterile_repo = _create_sterile_dogfood_repo(tmp_base / "sterile_downstream")
                dogfood_result = run_downstream_repo_mission_dogfood(
                    sterile_repo,
                    run_tests=live_mode,
                )

                # Separate temp copy verifying fail-closed airlock on a dynamically constructed secret
                airlock_repo = tmp_base / "airlock_fail_closed"
                airlock_repo.mkdir(parents=True, exist_ok=True)
                _run_git_cmd(airlock_repo, "init")
                _run_git_cmd(airlock_repo, "config", "user.name", "Fractalpus Dogfood")
                _run_git_cmd(airlock_repo, "config", "user.email", "dogfood@example.invalid")
                synthetic_secret = "sk" + "-proj-" + ("a" * 32)
                (airlock_repo / "leak.txt").write_text(
                    f"TOKEN={synthetic_secret}\n",
                    encoding="utf-8",
                    newline="\n",
                )
                _run_git_cmd(airlock_repo, "add", "leak.txt")
                airlock_check = evaluate_public_private_airlock(airlock_repo)
                airlock_fail_closed_ok = bool(airlock_check.get("ok") is False)
                if not airlock_fail_closed_ok:
                    errors.append(
                        f"airlock fail-closed check unexpectedly passed: {airlock_check}"
                    )
    except (
        ImportError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        errors.append(f"{exc.__class__.__name__}: {exc}")

    pillars = dogfood_result.get("pillars") if isinstance(dogfood_result.get("pillars"), dict) else {}
    v5_upgrade_parity_ok = bool((pillars.get("v5_upgrade_parity") or {}).get("ok"))
    smartscripts_and_hooks_ok = bool((pillars.get("smartscripts_and_hooks") or {}).get("ok"))
    pr_readiness_ok = bool((pillars.get("pr_readiness") or {}).get("ok"))
    airlock_pillar = pillars.get("public_private_airlock") or dogfood_result.get("airlock") or {}
    airlock_clean_ok = bool(airlock_pillar.get("ok"))

    result_ok = bool(dogfood_result.get("ok"))
    if not result_ok and not errors:
        errors.append("run_downstream_repo_mission_dogfood reported ok=False")

    ok = result_ok and (True if airlock_fail_closed_ok is None else airlock_fail_closed_ok) and not errors

    if not live_mode:
        evidence_class: EvidenceClass = "synthetic_smoke" if ok else "degraded"
        live_verified = False
        unit_verified = bool(ok)
        synthetic_smoke_ok = bool(ok)
        status = "ok" if ok else "degraded"
    else:
        if ok:
            status = "ok"
            evidence_class = "live_local_os_or_fs"
            live_verified = True
            unit_verified = True
            synthetic_smoke_ok = True
        else:
            status = "degraded"
            evidence_class = "degraded"
            live_verified = False
            unit_verified = False
            synthetic_smoke_ok = False

    metrics: dict[str, Any] = {
        "downstream_repo_provided": downstream_repo_provided,
        "v5_upgrade_parity_ok": v5_upgrade_parity_ok,
        "smartscripts_and_hooks_ok": smartscripts_and_hooks_ok,
        "pr_readiness_ok": pr_readiness_ok,
        "airlock_clean_ok": airlock_clean_ok,
    }
    if airlock_fail_closed_ok is not None:
        metrics["airlock_fail_closed_ok"] = airlock_fail_closed_ok

    measured_benefit: dict[str, Any] = {
        "v5_upgrade_parity_ok": int(v5_upgrade_parity_ok),
        "smartscripts_and_hooks_ok": int(smartscripts_and_hooks_ok),
        "pr_readiness_ok": int(pr_readiness_ok),
        "airlock_clean_ok": int(airlock_clean_ok),
    }
    if airlock_fail_closed_ok is not None:
        measured_benefit["airlock_fail_closed_ok"] = int(airlock_fail_closed_ok)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return EngineStageReceipt(
        engine_id="downstream_repo_mission_dogfood",
        stage_name="Autonomous Downstream Repo Mission Dogfood & Airlock",
        status=status,
        unit_verified=unit_verified,
        live_verified=live_verified,
        latency_ms=elapsed_ms,
        metrics=metrics,
        measured_benefit=measured_benefit,
        modeled_benefit={
            "is_modeled": False,
            "assumptions": "Direct downstream mission dogfood & airlock verification; zero modeled uplift.",
            "estimated_tokens_saved": 0,
        },
        error="; ".join(errors) if errors else None,
        evidence_class=evidence_class,
        synthetic_smoke_ok=synthetic_smoke_ok,
        provenance_summary=(
            f"live_mode={live_mode}; downstream_repo_provided={downstream_repo_provided}; "
            f"v5_upgrade_parity_ok={v5_upgrade_parity_ok}; "
            f"smartscripts_and_hooks_ok={smartscripts_and_hooks_ok}; "
            f"pr_readiness_ok={pr_readiness_ok}; airlock_clean_ok={airlock_clean_ok}; "
            f"airlock_fail_closed_ok={airlock_fail_closed_ok}."
        ),
    )


# ---------------------------------------------------------------------------
# Public Orchestrator
# ---------------------------------------------------------------------------


def _run_stage_safely(engine_id: str, stage_name: str, fn: Any) -> EngineStageReceipt:
    t0 = time.perf_counter()
    try:
        return fn()
    except SyntheticTheaterViolationError:
        raise
    except Exception as exc:
        return EngineStageReceipt(
            engine_id=engine_id,
            stage_name=stage_name,
            status="error",
            unit_verified=False,
            live_verified=False,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=f"{exc.__class__.__name__}: {exc}",
            evidence_class="degraded",
            synthetic_smoke_ok=False,
            provenance_summary=f"Stage raised {exc.__class__.__name__}: {exc}",
        )


def run_self_host_dogfood_cycle(
    repo_root: str | Path,
    ops_dir: str | Path,
    live_mode: bool = True,
    *,
    downstream_repo: str | Path | None = None,
) -> DogfoodCycleReport:
    """Execute one full 6-engine self-hosting dogfood cycle.

    Never mutates ``repo_root`` tracked files; writes state exclusively inside
    ``ops_dir``. Safe and idempotent across repeated invocations.
    """
    repo_path = Path(repo_root).resolve()
    ops_path = Path(ops_dir).resolve()
    ops_path.mkdir(parents=True, exist_ok=True)

    stages = [
        _run_stage_safely(
            "cognitive_profiler_trace_jit",
            "Cognitive Profiler + Trace-JIT",
            lambda: _run_stage_cognitive_profiler_and_jit(repo_path, ops_path, live_mode),
        ),
        _run_stage_safely(
            "blackboard_causal_graveyard",
            "Stigmergic Blackboard & Causal Graveyard",
            lambda: _run_stage_blackboard_graveyard(ops_path, live_mode),
        ),
        _run_stage_safely(
            "modality_router_skill_compiler",
            "Modality Router & WAL Skill Compiler",
            lambda: _run_stage_modality_and_skill_compiler(repo_path, ops_path, live_mode),
        ),
        _run_stage_safely(
            "federated_tablets_verifier",
            "Zero-Trust Federated Tablets Publisher & Verifier",
            lambda: _run_stage_federated_tablets(ops_path, live_mode),
        ),
        _run_stage_safely(
            "shadow_evolution_cycle",
            "Live Shadow-Evolution Cycle",
            lambda: _run_stage_shadow_evolution(ops_path, live_mode),
        ),
        _run_stage_safely(
            "gh_pool_host_verification",
            "Authorized Ghost Hands Session Pool Host Verification",
            lambda: _run_stage_gh_pool(ops_path, live_mode),
        ),
    ]

    for stage in stages:
        validate_stage_honesty(stage)

    rsi_empirical_stage = _run_stage_safely(
        "rsi_empirical_checks",
        "RSI Empirical Fail-Closed Checks",
        lambda: _run_stage_rsi_empirical_checks(repo_path, ops_path, live_mode),
    )
    validate_stage_honesty(rsi_empirical_stage)
    rsi_empirical_summary = {
        "status": rsi_empirical_stage.status,
        "unit_verified": rsi_empirical_stage.unit_verified,
        "live_verified": rsi_empirical_stage.live_verified,
        "evidence_class": rsi_empirical_stage.evidence_class,
        "metrics": rsi_empirical_stage.metrics,
    }

    downstream_onboarding_stage = _run_stage_safely(
        "downstream_onboarding_checks",
        "Downstream Onboarding Defaults & Clean PYTHONPATH Verification",
        lambda: verify_downstream_onboarding_defaults(
            ops_path,
            live_mode=live_mode,
            repo_root=repo_path,
        ),
    )
    validate_stage_honesty(downstream_onboarding_stage)
    downstream_onboarding_summary = {
        "status": downstream_onboarding_stage.status,
        "unit_verified": downstream_onboarding_stage.unit_verified,
        "live_verified": downstream_onboarding_stage.live_verified,
        "evidence_class": downstream_onboarding_stage.evidence_class,
        "metrics": downstream_onboarding_stage.metrics,
    }

    downstream_mission_stage = _run_stage_safely(
        "downstream_repo_mission_dogfood",
        "Autonomous Downstream Repo Mission Dogfood & Airlock",
        lambda: verify_downstream_repo_mission_dogfood(
            ops_path,
            downstream_repo=downstream_repo,
            live_mode=live_mode,
            repo_root=repo_path,
        ),
    )
    validate_stage_honesty(downstream_mission_stage)
    downstream_mission_summary = {
        "status": downstream_mission_stage.status,
        "unit_verified": downstream_mission_stage.unit_verified,
        "live_verified": downstream_mission_stage.live_verified,
        "evidence_class": downstream_mission_stage.evidence_class,
        "metrics": downstream_mission_stage.metrics,
    }

    statuses = {s.status for s in stages}
    if "error" in statuses:
        overall_status = "error"
    elif "degraded" in statuses:
        overall_status = "degraded"
    else:
        overall_status = "ok"

    unit_verified = all(s.unit_verified for s in stages)
    live_verified = bool(live_mode and all(s.live_verified for s in stages))

    measured_benefit = {
        "stages_ok": sum(1 for s in stages if s.status == "ok"),
        "stages_total": len(stages),
        "by_stage": {s.engine_id: s.measured_benefit for s in stages},
        "rsi_empirical_checks": rsi_empirical_summary,
        "downstream_onboarding_checks": downstream_onboarding_summary,
        "downstream_repo_mission_dogfood": downstream_mission_summary,
    }
    modeled_benefit = {
        "is_modeled": True,
        "note": "Modeled estimates are explicitly separated from measured runtime receipts.",
        "estimated_tokens_saved_total": sum(
            int(s.modeled_benefit.get("estimated_tokens_saved", 0)) for s in stages
        ),
        "by_stage": {s.engine_id: s.modeled_benefit for s in stages},
    }
    honesty_ladder = {
        "intended": True,
        "implemented": True,
        "unit_verified": unit_verified,
        "live_verified": live_verified,
        "synthetic_smoke_ok": all(s.synthetic_smoke_ok for s in stages),
        "evidence_classes": {s.engine_id: s.evidence_class for s in stages},
        "rsi_empirical_checks": rsi_empirical_summary,
        "downstream_onboarding_checks": downstream_onboarding_summary,
        "downstream_repo_mission_dogfood": downstream_mission_summary,
        "merged": False,
        "notes": (
            "Synthetic, mock, and degraded stages never report live_verified=True. "
            "Ghost Hands built-in drivers execute in isolated control-plane simulated mode "
            "(no physical OS input). Shadow evolution promotes/rejects strictly by "
            "deterministic held-out rubric."
        ),
    }

    return DogfoodCycleReport(
        schema_version=SCHEMA_VERSION,
        ts_utc=utc_now_iso(),
        repo_root=str(repo_path),
        ops_dir=str(ops_path),
        live_mode=bool(live_mode),
        overall_status=overall_status,
        unit_verified=unit_verified,
        live_verified=live_verified,
        measured_benefit=measured_benefit,
        modeled_benefit=modeled_benefit,
        stages=stages,
        honesty_ladder=honesty_ladder,
    )


run_dogfood = run_self_host_dogfood_cycle


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.self_host_dogfood",
        description="Run the 6-engine Fractalpus self-hosting dogfood loop or query the causal graveyard.",
    )
    parser.add_argument("--repo-root", default=".", help="Repository root to inspect (read-only).")
    parser.add_argument(
        "--ops-dir",
        default=".ops/self_host_dogfood",
        help="Directory where dogfood state, ledgers, tablets, and indexes are written.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--live", action="store_true", help="Run full live-mode verification (default).")
    mode_group.add_argument("--unit-only", action="store_true", help="Run unit-safe verification without live subprocesses.")
    parser.add_argument("--json-out", default=None, help="Optional path to write full JSON report.")
    parser.add_argument("--query-globs", default=None, help="Comma-separated globs for graveyard recall mode.")
    parser.add_argument("--query-tags", default=None, help="Comma-separated tags for graveyard recall mode.")
    parser.add_argument(
        "--downstream-repo",
        default=None,
        help="Optional downstream repository path for autonomous mission dogfood verification.",
    )
    args = parser.parse_args(argv)

    if args.query_globs is not None:
        globs = _split_csv(args.query_globs)
        tags = _split_csv(args.query_tags)
        advisories = query_graveyard_for_brief(globs=globs, tags=tags, ops_dir=args.ops_dir, limit=5)
        if args.json_out:
            _atomic_write_json(Path(args.json_out), {"advisories": advisories})
        formatted = format_brief_scar_advisories(advisories)
        if formatted:
            print(formatted)
        return 0

    live_mode = not bool(args.unit_only)
    report = run_self_host_dogfood_cycle(
        repo_root=args.repo_root,
        ops_dir=args.ops_dir,
        live_mode=live_mode,
        downstream_repo=args.downstream_repo,
    )
    if args.json_out:
        _atomic_write_text(Path(args.json_out), report.to_json())
    print(report.to_json(), end="")
    return 0 if report.overall_status != "error" else 1


if __name__ == "__main__":
    raise SystemExit(main())
