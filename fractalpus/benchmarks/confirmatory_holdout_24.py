"""24-Cluster Confirmatory Holdout Runner with Anytime-Valid E-Value Receipt.

Implements a fail-closed, paired randomized A/B evaluation over at least 24
disjoint clusters using a bounded betting e-process (valid supermartingale
under H0: E[e_i | H0] <= 1). Emits SHA-256 stamped JSON and Markdown receipts
atomically via ``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import random
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text

SCHEMA_VERSION = "1.0"
REQUIRED_CLUSTERS = 24
DEFAULT_E_THRESHOLD = 20.0
DEFAULT_BET_LAMBDA = 0.5
DEFAULT_SCALE = 1.0
DEFAULT_HONESTY_TIER = "unit_verified"


@dataclass(frozen=True)
class ClusterSpec:
    """Input specification for a single disjoint holdout cluster."""

    cluster_id: str
    baseline_score: float
    treatment_score: float
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ClusterOutcome:
    """Paired evaluation outcome for a single cluster."""

    cluster_id: str
    order: str
    baseline_score: float
    treatment_score: float
    delta: float
    e_value: float
    log_e_value: float


@dataclass(frozen=True)
class HoldoutReceipt:
    """SHA-256 stamped confirmatory holdout receipt."""

    schema_version: str
    commit_sha: str
    seed: int
    required_clusters: int
    cluster_count: int
    e_threshold: float
    cumulative_e_value: float
    log_cumulative_e_value: float
    verdict: str
    honesty_tier: str
    generated_utc: str
    clusters: list[ClusterOutcome]
    sha256: str = ""

    def to_dict(self, *, include_sha256: bool = True) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "commit_sha": self.commit_sha,
            "seed": self.seed,
            "required_clusters": self.required_clusters,
            "cluster_count": self.cluster_count,
            "e_threshold": self.e_threshold,
            "cumulative_e_value": self.cumulative_e_value,
            "log_cumulative_e_value": self.log_cumulative_e_value,
            "verdict": self.verdict,
            "honesty_tier": self.honesty_tier,
            "generated_utc": self.generated_utc,
            "clusters": [dataclasses.asdict(c) for c in self.clusters],
        }
        if include_sha256:
            payload["sha256"] = self.sha256
        return payload


def compute_receipt_sha256(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over a receipt payload without ``sha256``."""
    canonical_payload = {k: v for k, v in payload.items() if k != "sha256"}
    encoded = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_receipt_sha256(payload: dict[str, Any]) -> bool:
    """Return True if ``payload['sha256']`` matches the canonical payload digest."""
    expected = payload.get("sha256")
    if not isinstance(expected, str) or not expected:
        return False
    return compute_receipt_sha256(payload) == expected


def validate_clusters(
    clusters: Sequence[ClusterSpec],
    *,
    required_clusters: int = REQUIRED_CLUSTERS,
) -> list[ClusterSpec]:
    """Fail-closed validation of cluster specifications.

    Rejects fewer than ``required_clusters`` entries, blank/duplicate cluster IDs,
    and non-finite baseline or treatment scores.
    """
    if required_clusters < REQUIRED_CLUSTERS:
        raise ValueError(
            f"required_clusters must be >= {REQUIRED_CLUSTERS}, got {required_clusters}"
        )
    if len(clusters) < required_clusters:
        raise ValueError(
            f"Confirmatory holdout requires at least {required_clusters} distinct clusters, "
            f"got {len(clusters)}"
        )

    seen: set[str] = set()
    duplicates: list[str] = []
    validated: list[ClusterSpec] = []
    for spec in clusters:
        cid = spec.cluster_id.strip() if isinstance(spec.cluster_id, str) else ""
        if not cid:
            raise ValueError("cluster_id must be a non-empty string")
        if cid in seen:
            duplicates.append(cid)
        seen.add(cid)
        if not (math.isfinite(spec.baseline_score) and math.isfinite(spec.treatment_score)):
            raise ValueError(f"Cluster {cid!r} has non-finite score values")
        validated.append(
            ClusterSpec(
                cluster_id=cid,
                baseline_score=float(spec.baseline_score),
                treatment_score=float(spec.treatment_score),
                metadata=dict(spec.metadata),
            )
        )

    if duplicates:
        dup_list = ", ".join(sorted(set(duplicates)))
        raise ValueError(f"Duplicate cluster_id values are forbidden: {dup_list}")
    return validated


def compute_paired_e_value(
    delta: float,
    *,
    bet_lambda: float = DEFAULT_BET_LAMBDA,
    scale: float = DEFAULT_SCALE,
) -> float:
    """Compute a bounded betting e-value for a paired score delta.

    Under the null hypothesis of symmetric zero-mean differences (E[z | H0] <= 0),
    ``e_i = 1 + bet_lambda * clip(delta / scale, -1, 1)`` satisfies
    ``E[e_i | H0] <= 1`` and stays strictly positive for ``0 < bet_lambda < 1``.
    """
    if not (0.0 < bet_lambda < 1.0):
        raise ValueError(f"bet_lambda must be strictly between 0 and 1, got {bet_lambda}")
    if not (math.isfinite(scale) and scale > 0.0):
        raise ValueError(f"scale must be finite and > 0, got {scale}")
    if not math.isfinite(delta):
        raise ValueError(f"delta must be finite, got {delta}")

    normalized = max(-1.0, min(1.0, delta / scale))
    return 1.0 + bet_lambda * normalized


def _resolve_commit_sha(commit_sha: str | None) -> str:
    if commit_sha and commit_sha.strip():
        return commit_sha.strip()
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except OSError:
        pass
    return "unknown"


def run_confirmatory_holdout(
    clusters: Sequence[ClusterSpec],
    *,
    seed: int = 0,
    e_threshold: float = DEFAULT_E_THRESHOLD,
    bet_lambda: float = DEFAULT_BET_LAMBDA,
    scale: float = DEFAULT_SCALE,
    commit_sha: str | None = None,
    honesty_tier: str = DEFAULT_HONESTY_TIER,
) -> HoldoutReceipt:
    """Run paired randomized A/B evaluation across 24+ disjoint clusters."""
    if not (math.isfinite(e_threshold) and e_threshold >= DEFAULT_E_THRESHOLD):
        raise ValueError(
            f"e_threshold must be finite and >= {DEFAULT_E_THRESHOLD} for promotion, "
            f"got {e_threshold}"
        )

    validated = validate_clusters(clusters, required_clusters=REQUIRED_CLUSTERS)
    rng = random.Random(seed)
    ordered = list(validated)
    rng.shuffle(ordered)

    outcomes: list[ClusterOutcome] = []
    log_cumulative = 0.0
    for spec in ordered:
        order = "treatment_first" if rng.random() < 0.5 else "baseline_first"
        delta = spec.treatment_score - spec.baseline_score
        e_val = compute_paired_e_value(delta, bet_lambda=bet_lambda, scale=scale)
        log_e_val = math.log(e_val)
        log_cumulative += log_e_val
        outcomes.append(
            ClusterOutcome(
                cluster_id=spec.cluster_id,
                order=order,
                baseline_score=spec.baseline_score,
                treatment_score=spec.treatment_score,
                delta=delta,
                e_value=e_val,
                log_e_value=log_e_val,
            )
        )

    cumulative_e = math.exp(min(log_cumulative, 700.0))
    verdict = (
        "CONFIRMED"
        if len(outcomes) >= REQUIRED_CLUSTERS and cumulative_e >= e_threshold
        else "FALSIFIED"
    )

    draft = HoldoutReceipt(
        schema_version=SCHEMA_VERSION,
        commit_sha=_resolve_commit_sha(commit_sha),
        seed=seed,
        required_clusters=REQUIRED_CLUSTERS,
        cluster_count=len(outcomes),
        e_threshold=float(e_threshold),
        cumulative_e_value=cumulative_e,
        log_cumulative_e_value=log_cumulative,
        verdict=verdict,
        honesty_tier=honesty_tier,
        generated_utc=datetime.now(timezone.utc).isoformat(),
        clusters=outcomes,
    )
    digest = compute_receipt_sha256(draft.to_dict(include_sha256=False))
    return dataclasses.replace(draft, sha256=digest)


def render_receipt_markdown(receipt: HoldoutReceipt) -> str:
    """Render a human-readable Markdown receipt for the holdout evaluation."""
    lines = [
        "# 24-Cluster Confirmatory Holdout Receipt",
        "",
        f"- **Verdict:** `{receipt.verdict}`",
        f"- **Cumulative E-Value:** `{receipt.cumulative_e_value:.6f}` (threshold: `{receipt.e_threshold:.2f}`)",
        f"- **Log Cumulative E-Value:** `{receipt.log_cumulative_e_value:.6f}`",
        f"- **Clusters:** `{receipt.cluster_count}` (required: `{receipt.required_clusters}`)",
        f"- **Commit SHA:** `{receipt.commit_sha}`",
        f"- **Seed:** `{receipt.seed}`",
        f"- **Honesty Tier:** `{receipt.honesty_tier}`",
        f"- **Generated UTC:** `{receipt.generated_utc}`",
        f"- **SHA-256:** `{receipt.sha256}`",
        "",
        "| Cluster ID | Order | Baseline | Treatment | Delta | E-Value |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for item in receipt.clusters:
        lines.append(
            f"| `{item.cluster_id}` | `{item.order}` | {item.baseline_score:.4f} | "
            f"{item.treatment_score:.4f} | {item.delta:+.4f} | {item.e_value:.6f} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_holdout_receipts(receipt: HoldoutReceipt, output_dir: Path | str) -> tuple[Path, Path]:
    """Atomically write JSON and Markdown receipts into ``output_dir``."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "holdout_receipt.json"
    md_path = out / "holdout_receipt.md"
    atomic_write_json(json_path, receipt.to_dict(include_sha256=True))
    atomic_write_text(md_path, render_receipt_markdown(receipt))
    return json_path, md_path


def _load_cluster_specs(input_path: Path) -> list[ClusterSpec]:
    raw = json.loads(input_path.read_text(encoding="utf-8"))
    items = raw.get("clusters", []) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise TypeError("Input JSON must be a list of clusters or an object with a 'clusters' list")
    specs: list[ClusterSpec] = []
    for entry in items:
        if not isinstance(entry, dict):
            raise TypeError("Each cluster entry must be a JSON object")
        specs.append(
            ClusterSpec(
                cluster_id=str(entry["cluster_id"]),
                baseline_score=float(entry["baseline_score"]),
                treatment_score=float(entry["treatment_score"]),
                metadata=dict(entry.get("metadata") or {}),
            )
        )
    return specs


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the 24-cluster confirmatory holdout runner."""
    parser = argparse.ArgumentParser(
        description="Run a 24-cluster paired confirmatory holdout and emit SHA-256 receipts."
    )
    parser.add_argument("--input", required=True, type=Path, help="Path to cluster specs JSON.")
    parser.add_argument("--output-dir", required=True, type=Path, help="Directory for receipts.")
    parser.add_argument("--seed", type=int, default=0, help="Deterministic pairing seed.")
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_E_THRESHOLD,
        help="Cumulative e-value threshold (>= 20.0).",
    )
    parser.add_argument(
        "--bet-lambda",
        type=float,
        default=DEFAULT_BET_LAMBDA,
        help="Bounded betting fraction in (0, 1).",
    )
    parser.add_argument("--scale", type=float, default=DEFAULT_SCALE, help="Delta normalization scale.")
    parser.add_argument("--commit-sha", type=str, default=None, help="Explicit commit SHA override.")
    args = parser.parse_args(argv)

    specs = _load_cluster_specs(args.input)
    receipt = run_confirmatory_holdout(
        specs,
        seed=args.seed,
        e_threshold=args.threshold,
        bet_lambda=args.bet_lambda,
        scale=args.scale,
        commit_sha=args.commit_sha,
    )
    json_path, md_path = write_holdout_receipts(receipt, args.output_dir)
    summary = {
        "verdict": receipt.verdict,
        "cumulative_e_value": receipt.cumulative_e_value,
        "cluster_count": receipt.cluster_count,
        "sha256": receipt.sha256,
        "json_receipt": str(json_path),
        "md_receipt": str(md_path),
    }
    print(json.dumps(summary, sort_keys=True))
    return 0 if receipt.verdict == "CONFIRMED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
