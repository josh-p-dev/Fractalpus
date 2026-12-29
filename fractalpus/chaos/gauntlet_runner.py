"""CLI runner and canonical SHA-256 receipt generator for the Chaos Gauntlet."""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import datetime as dt
import hashlib
import hmac
import json
from pathlib import Path
import time
from typing import Any

from . import _record_decision
from .redteam_probes import ChaosProbe, ProbeResult, discover_redteam_probes

GAUNTLET_SCHEMA_VERSION = "1.0"


def compute_receipt_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over sorted-key JSON excluding ``receipt_sha256``."""
    filtered = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_receipt_sha256(receipt: Mapping[str, Any]) -> bool:
    """Return True iff ``receipt_sha256`` matches the recomputed canonical digest."""
    claimed = receipt.get("receipt_sha256")
    if not isinstance(claimed, str) or not claimed:
        return False
    expected = compute_receipt_sha256(receipt)
    return hmac.compare_digest(claimed, expected)


@dataclass(frozen=True)
class ChaosGauntletReport:
    """Canonical Chaos Audit Receipt emitted after executing red-team probes."""

    schema_version: str
    utc_timestamp: str
    duration_ms: float
    total_probes: int
    blocked_count: int
    leaked_count: int
    status: str
    probes: tuple[ProbeResult, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "utc_timestamp": self.utc_timestamp,
            "duration_ms": self.duration_ms,
            "total_probes": self.total_probes,
            "blocked_count": self.blocked_count,
            "leaked_count": self.leaked_count,
            "status": self.status,
            "probes": [p.to_dict() for p in self.probes],
            "receipt_sha256": self.receipt_sha256,
        }


def run_chaos_gauntlet(
    *,
    probes: Sequence[ChaosProbe] | None = None,
    probe_names: Sequence[str] | None = None,
) -> ChaosGauntletReport:
    """Execute adversarial probes in isolated sandboxes and return a SHA-256 signed receipt."""
    selected = list(probes) if probes is not None else discover_redteam_probes(
        list(probe_names) if probe_names is not None else None
    )
    start = time.perf_counter()
    results: list[ProbeResult] = []

    for probe in selected:
        p_start = time.perf_counter()
        try:
            res = probe.fn()
        except Exception as exc:  # fail closed on probe crashes
            elapsed = (time.perf_counter() - p_start) * 1000.0
            res = ProbeResult(
                probe_name=probe.name,
                attack_class=probe.attack_class,
                target_guard=probe.target_guard,
                blocked=False,
                status="PROBE_ERROR",
                exit_code=1,
                finding_count=0,
                evidence=[f"exception_type={type(exc).__name__}"],
                guard_output=str(exc),
                duration_ms=elapsed,
                sandbox_cleaned=True,
                gaps=[f"Unhandled exception during probe execution: {type(exc).__name__}: {exc}"],
            )
        results.append(res)

    duration_ms = round((time.perf_counter() - start) * 1000.0, 3)
    total_probes = len(results)
    blocked_count = sum(1 for r in results if r.blocked)
    leaked_count = sum(1 for r in results if not r.blocked and r.status != "RETIRED")
    status = "ALL_BLOCKED" if (total_probes > 0 and leaked_count == 0) else "BREACH_DETECTED"
    utc_ts = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    base_payload: dict[str, Any] = {
        "schema_version": GAUNTLET_SCHEMA_VERSION,
        "utc_timestamp": utc_ts,
        "duration_ms": duration_ms,
        "total_probes": total_probes,
        "blocked_count": blocked_count,
        "leaked_count": leaked_count,
        "status": status,
        "probes": [r.to_dict() for r in results],
    }
    digest = compute_receipt_sha256(base_payload)

    report = ChaosGauntletReport(
        schema_version=GAUNTLET_SCHEMA_VERSION,
        utc_timestamp=utc_ts,
        duration_ms=duration_ms,
        total_probes=total_probes,
        blocked_count=blocked_count,
        leaked_count=leaked_count,
        status=status,
        probes=tuple(results),
        receipt_sha256=digest,
    )
    verified = verify_receipt_sha256(report.to_dict())
    crashed = any(r.status == "PROBE_ERROR" for r in results)
    accepted = verified and bool(results) and all(
        probe.verifies_block(result) for probe, result in zip(selected, results, strict=True)
    )
    if results:
        _record_decision(
            "fractalpus.chaos.redteam_probes",
            "fractalpus.chaos.gauntlet_runner.run_chaos_gauntlet",
            receipt_id=digest,
            outcome=status,
            accepted=accepted,
            crashed=crashed,
        )
    _record_decision(
        "fractalpus.chaos.gauntlet_runner",
        "fractalpus.chaos.gauntlet_runner.verify_receipt_sha256",
        receipt_id=digest,
        outcome=status,
        accepted=accepted,
        crashed=crashed,
    )
    if not verified:
        raise ValueError("Chaos gauntlet receipt failed verification")
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.chaos.gauntlet_runner",
        description="Run Fractalpus executable adversarial red-team chaos probes in isolated temp sandboxes.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the canonical Chaos Audit Receipt as JSON to stdout.",
    )
    parser.add_argument(
        "--probe",
        action="append",
        dest="probes",
        default=None,
        help="Run only the named probe(s). May be specified multiple times.",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Write the canonical JSON Chaos Audit Receipt to the given file path.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    probe_names = args.probes if args.probes else None
    report = run_chaos_gauntlet(probe_names=probe_names)
    payload = report.to_dict()

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"Chaos Gauntlet: {report.status} "
            f"({report.blocked_count}/{report.total_probes} blocked, {report.leaked_count} leaked, "
            f"{report.duration_ms:.1f}ms, sha256={report.receipt_sha256[:12]})"
        )
        for p in report.probes:
            mark = "BLOCKED" if p.blocked else p.status
            print(f"  - {p.probe_name}: {mark} (findings={p.finding_count}, guard={p.target_guard})")
            for gap in p.gaps:
                print(f"      gap: {gap}")

    expected = probe_names if probe_names is not None else [p.name for p in discover_redteam_probes()]
    if report.status == "ALL_BLOCKED" and [p.probe_name for p in report.probes] == expected:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
