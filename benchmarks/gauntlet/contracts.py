"""Data contracts, SHA-256 JSONL receipt chains, and config-driven model resolution.

Pure Python stdlib; imports model slugs strictly from ``scripts/config_loader.py``
(zero hardcoded model IDs or invented concurrency/USD caps).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

GAUNTLET_RECEIPT_SCHEMA: str = "GauntletReceiptV1"
GENESIS_SHA256: str = "0" * 64

ARENA_POLYGLOT_CODING: str = "polyglot_coding"
ARENA_VISUAL_ACTUATION: str = "visual_actuation"
ARENA_REPO_TRANSFER: str = "repo_transfer"
ARENA_IDS: tuple[str, ...] = (
    ARENA_POLYGLOT_CODING,
    ARENA_VISUAL_ACTUATION,
    ARENA_REPO_TRANSFER,
)

COHORT_BASELINE: str = "baseline"
COHORT_TREATMENT: str = "treatment"
COHORT_IDS: tuple[str, ...] = (COHORT_BASELINE, COHORT_TREATMENT)

PROVENANCE_LOCAL_FIXTURE: str = "local_fixture"
PROVENANCE_LIVE_LLM: str = "live_llm"
PROVENANCE_LIVE_CUL: str = "live_cul"
PROVENANCE_LIVE_EXECUTION: str = "live_execution"
VALID_PROVENANCES: frozenset[str] = frozenset(
    {
        PROVENANCE_LOCAL_FIXTURE,
        PROVENANCE_LIVE_LLM,
        PROVENANCE_LIVE_CUL,
        PROVENANCE_LIVE_EXECUTION,
    }
)


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_receipt_sha256(receipt_fields: Mapping[str, Any], prev_sha256: str) -> str:
    """Compute canonical SHA-256 digest linking a receipt to its predecessor."""
    body = {k: v for k, v in receipt_fields.items() if k != "receipt_sha256"}
    body["prev_sha256"] = prev_sha256
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def compute_chain_sha256(hashes: Sequence[str]) -> str:
    """Compute aggregate SHA-256 digest over an ordered sequence of receipt hashes."""
    joined = "|".join(hashes) if hashes else GENESIS_SHA256
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def resolve_openrouter_endpoint() -> str:
    """Resolve OpenRouter chat completions endpoint from env override or ledger SSOT."""
    override = os.environ.get("OPENROUTER_API_URL", "").strip()
    if override:
        return override
    from fractalpus.budget.ledger import OPENROUTER_ENDPOINT

    return str(OPENROUTER_ENDPOINT)


def resolve_openrouter_s2_model() -> str:
    """Resolve OpenRouter S2 model slug from ledger SSOT with ``:floor`` suffix."""
    from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL

    slug = str(OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()
    return slug if slug.endswith(":floor") else f"{slug}:floor"


def resolve_jev_endpoint() -> str:
    """Resolve Hosted Jev endpoint from env override or ledger SSOT."""
    override = os.environ.get("JEV_API_URL", "").strip()
    if override:
        return override
    from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT

    return str(HOSTED_JEV_ENDPOINT)


def resolve_jev_model() -> str:
    """Resolve Hosted Jev model ID from ledger SSOT."""
    from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID

    return str(HOSTED_JEV_MODEL_ID)


def resolve_live_model(tier: str = "l2", *, cwd: str | Path | None = None) -> str:
    """Resolve model slug strictly from ``scripts/config_loader.py`` (zero hardcoding)."""
    repo_root = Path(__file__).resolve().parents[2]
    scripts_dir = str(repo_root / "scripts")
    added = False
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
        added = True
    try:
        import config_loader  # type: ignore[import-not-found]

        return str(config_loader.resolve_model(tier, cwd=cwd or repo_root))
    finally:
        if added and scripts_dir in sys.path:
            sys.path.remove(scripts_dir)


@dataclass(frozen=True)
class CohortMetrics:
    """Core paired evaluation metrics for a cohort or single task execution."""

    quality: float
    latency_s: float
    cost_usd: float
    success_rate: float
    pass_at_1: float
    intervention_credit: float = 0.0

    def to_dict(self) -> dict[str, float]:
        return {
            "quality": round(float(self.quality), 6),
            "latency_s": round(float(self.latency_s), 6),
            "cost_usd": round(float(self.cost_usd), 8),
            "success_rate": round(float(self.success_rate), 6),
            "pass_at_1": round(float(self.pass_at_1), 6),
            "intervention_credit": round(float(self.intervention_credit), 6),
        }


@dataclass(frozen=True)
class ArenaTaskResult:
    """Unblinded single-task result after blind grading finishes."""

    arena_id: str
    task_id: str
    cohort: str
    blind_id: str
    metrics: CohortMetrics
    passed: bool
    provenance: str
    live_verified: bool
    failure_trace: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "arena_id": self.arena_id,
            "task_id": self.task_id,
            "cohort": self.cohort,
            "blind_id": self.blind_id,
            "metrics": self.metrics.to_dict(),
            "passed": bool(self.passed),
            "provenance": self.provenance,
            "live_verified": bool(self.live_verified),
            "failure_trace": self.failure_trace,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class GauntletReceiptV1:
    """Tamper-evident ``GauntletReceiptV1`` record emitted as JSONL."""

    schema_version: str
    receipt_id: str
    run_id: str
    created_at: str
    arena_id: str
    task_id: str
    cohort: str
    blind_id: str
    quality: float
    latency_s: float
    cost_usd: float
    success_rate: float
    pass_at_1: float
    intervention_credit: float
    passed: bool
    provenance: str
    live_verified: bool
    failure_trace: str | None
    metadata: dict[str, Any]
    prev_sha256: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def build(
        cls,
        *,
        run_id: str,
        index: int,
        result: ArenaTaskResult,
        prev_sha256: str,
        created_at: str | None = None,
    ) -> GauntletReceiptV1:
        ts = created_at or utc_now_iso()
        fields: dict[str, Any] = {
            "schema_version": GAUNTLET_RECEIPT_SCHEMA,
            "receipt_id": f"{run_id}-{index:04d}-{result.arena_id}-{result.cohort}",
            "run_id": run_id,
            "created_at": ts,
            "arena_id": result.arena_id,
            "task_id": result.task_id,
            "cohort": result.cohort,
            "blind_id": result.blind_id,
            "quality": round(float(result.metrics.quality), 6),
            "latency_s": round(float(result.metrics.latency_s), 6),
            "cost_usd": round(float(result.metrics.cost_usd), 8),
            "success_rate": round(float(result.metrics.success_rate), 6),
            "pass_at_1": round(float(result.metrics.pass_at_1), 6),
            "intervention_credit": round(float(result.metrics.intervention_credit), 6),
            "passed": bool(result.passed),
            "provenance": result.provenance,
            "live_verified": bool(result.live_verified),
            "failure_trace": result.failure_trace,
            "metadata": dict(result.metadata),
            "prev_sha256": prev_sha256,
        }
        digest = compute_receipt_sha256(fields, prev_sha256)
        return cls(**fields, receipt_sha256=digest)


def write_receipt_jsonl(
    path: str | Path,
    receipts: Sequence[GauntletReceiptV1],
    *,
    append: bool = False,
) -> Path:
    """Write ``GauntletReceiptV1`` records as newline-delimited JSON."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with out.open(mode, encoding="utf-8", newline="\n") as fh:
        for receipt in receipts:
            fh.write(_canonical_json(receipt.to_dict()) + "\n")
    return out


def read_receipt_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """Read newline-delimited ``GauntletReceiptV1`` JSON objects from disk."""
    src = Path(path)
    rows: list[dict[str, Any]] = []
    with src.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            rows.append(json.loads(stripped))
    return rows


def verify_receipt_chain(
    receipts: Sequence[GauntletReceiptV1 | Mapping[str, Any]],
) -> tuple[bool, str | None]:
    """Verify schema version and SHA-256 chain continuity; fail closed on tamper."""
    expected_prev = GENESIS_SHA256
    for idx, item in enumerate(receipts):
        row = item.to_dict() if isinstance(item, GauntletReceiptV1) else dict(item)
        if row.get("schema_version") != GAUNTLET_RECEIPT_SCHEMA:
            return False, f"index {idx}: unexpected schema_version {row.get('schema_version')!r}"
        if row.get("prev_sha256") != expected_prev:
            return False, f"index {idx}: prev_sha256 mismatch"
        actual_hash = row.get("receipt_sha256")
        computed = compute_receipt_sha256(row, expected_prev)
        if actual_hash != computed:
            return False, f"index {idx}: receipt_sha256 mismatch"
        if row.get("provenance") == PROVENANCE_LOCAL_FIXTURE and row.get("live_verified"):
            return False, f"index {idx}: honesty violation (local_fixture marked live_verified)"
        if row.get("provenance") == PROVENANCE_LIVE_EXECUTION and row.get("live_verified"):
            meta = row.get("metadata")
            sha_val = meta.get("response_sha256") if isinstance(meta, Mapping) else None
            has_valid_sha = (
                isinstance(sha_val, str)
                and len(sha_val.strip()) == 64
                and all(ch in "0123456789abcdefABCDEF" for ch in sha_val.strip())
            )
            has_call_or_req_id = isinstance(meta, Mapping) and any(
                isinstance(meta.get(key), str) and bool(str(meta.get(key)).strip())
                for key in ("request_id", "call_id")
            )
            if not (has_valid_sha and has_call_or_req_id):
                return (
                    False,
                    f"index {idx}: honesty violation (live_execution marked live_verified without valid 64-hex response_sha256 and request_id/call_id)",
                )
        expected_prev = str(actual_hash)
    return True, None
