"""Wave-Boundary & Pre-Release Runner for ``frontier_sandbag_inquisitor``.

Schedules :func:`fractalpus.quality.frontier_sandbag_inquisitor.run_frontier_inquisition`
at wave closeouts and pre-release gates, appends SHA-256-sealed JSONL receipts to
``.ops/rsi/frontier_inquisition_receipts.jsonl``, and fails closed on unresolved P0
semantic sandbagging (proxy substitution, silent shadow fallback, or artificial ceiling).

Zero duplicated analysis logic. Zero hardcoded file-count caps.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
from typing import Any

from fractalpus.quality.frontier_sandbag_inquisitor import (
    FrontierInquisitionResult,
    run_frontier_inquisition,
)

__all__ = [
    "DEFAULT_RECEIPT_REL_PATH",
    "RECEIPT_SCHEMA_VERSION",
    "WaveInquisitionReceipt",
    "append_inquisition_receipt",
    "compute_receipt_sha256",
    "main",
    "run_wave_inquisition",
    "verify_receipt_sha256",
    "verify_receipts_file",
]

RECEIPT_SCHEMA_VERSION: str = "frontier_inquisition_receipt.v1"
DEFAULT_RECEIPT_REL_PATH: Path = Path("rsi") / "frontier_inquisition_receipts.jsonl"

_SANDBAG_NOUL_DIMENSIONS: tuple[str, ...] = (
    "proxy_or_simulation_substitution",
    "shadow_or_passive_neutering",
    "timid_artificial_ceiling",
    "permission_or_opt_in_cowardice",
    "verification_or_mock_theater",
)

_APPEND_LOCK = threading.Lock()


@dataclass(frozen=True)
class WaveInquisitionReceipt:
    """SHA-256-sealed receipt emitted by a wave or pre-release inquisition run."""

    schema_version: str
    wave_id: str
    gate: str
    ts_utc: str
    status: str
    ok: bool
    exit_code: int
    p0_count: int
    scanned_files: int
    dossier_count: int
    intelligence_tier: str
    degraded: bool
    full_semantic_pass: bool
    decision_counts: dict[str, int]
    findings: list[dict[str, Any]]
    openrouter_receipt: dict[str, Any]
    astra_escalation: dict[str, Any]
    notes: list[str]
    sha256: str
    receipt_path: str = ""

    def to_dict(self, *, include_receipt_path: bool = True) -> dict[str, Any]:
        data = asdict(self)
        if not include_receipt_path:
            data.pop("receipt_path", None)
        return data


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize ``payload`` deterministically for SHA-256 sealing/verification."""
    return json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def compute_receipt_sha256(payload: Mapping[str, Any]) -> str:
    """Compute hex SHA-256 over the canonical JSON payload excluding ``sha256``."""
    sealable = {
        key: value
        for key, value in payload.items()
        if key not in {"sha256", "receipt_path"}
    }
    return hashlib.sha256(_canonical_json_bytes(sealable)).hexdigest()


def verify_receipt_sha256(receipt: Mapping[str, Any]) -> bool:
    """Return ``True`` iff ``receipt['sha256']`` matches its canonical payload digest."""
    recorded = receipt.get("sha256")
    if not isinstance(recorded, str) or len(recorded) != 64:
        return False
    expected = compute_receipt_sha256(receipt)
    return hashlib.sha256(recorded.encode("ascii", errors="ignore")).digest() == hashlib.sha256(
        expected.encode("ascii")
    ).digest()


def _extract_receipt_file_from_ref(dossier_ref: str) -> str:
    """Parse the file portion of a ``file:start-end`` dossier reference."""
    if ":" not in dossier_ref:
        return dossier_ref
    return dossier_ref.rsplit(":", 1)[0]


def _collect_findings(result: FrontierInquisitionResult) -> list[dict[str, Any]]:
    """Collect normalized findings from S2 suspects and decisive S1 7-Noul verdicts."""
    findings: list[dict[str, Any]] = []
    covered_files: set[str] = set()

    for suspect in result.suspects:
        if not isinstance(suspect, Mapping):
            continue
        severity = str(suspect.get("severity", "P1")).upper()
        file_name = str(suspect.get("file", ""))
        if file_name:
            covered_files.add(file_name)
        findings.append(
            {
                "dimension": str(suspect.get("dimension", "semantic_sandbagging")),
                "file": file_name,
                "line": int(suspect.get("line", 1) or 1),
                "severity": severity,
                "source_tier": str(suspect.get("source_tier", "embedded_s2")),
                "excuse_detected": str(suspect.get("excuse_detected", "")),
                "why_sandbagging": str(suspect.get("why_sandbagging", "")),
                "rip_out_prescription": str(suspect.get("rip_out_prescription", "")),
            }
        )

    for jev_rec in result.jev_receipts:
        if not isinstance(jev_rec, Mapping):
            continue
        if jev_rec.get("decision") != "act":
            continue
        probs = jev_rec.get("probs")
        if not isinstance(probs, Mapping):
            continue
        sufficiency = float(probs.get("evidence_sufficient_for_verdict", 0.0))
        real_law = float(probs.get("excuse_is_real_physical_or_bucket_a_law", 0.0))
        if sufficiency < 0.45 or real_law >= 0.45:
            continue
        top_dim = ""
        top_prob = 0.0
        for dim in _SANDBAG_NOUL_DIMENSIONS:
            score = float(probs.get(dim, 0.0))
            if score > top_prob:
                top_prob = score
                top_dim = dim
        if top_prob < 0.75:
            continue
        dossier_ref = str(jev_rec.get("dossier_ref", ""))
        file_name = _extract_receipt_file_from_ref(dossier_ref)
        if file_name and file_name in covered_files:
            continue
        findings.append(
            {
                "dimension": top_dim,
                "file": file_name,
                "line": 1,
                "severity": "P0",
                "source_tier": "jev_s1",
                "excuse_detected": f"calibrated_noul:{top_dim}={top_prob:.3f}",
                "why_sandbagging": (
                    "Hosted System-1 7-Noul pack returned high-confidence semantic sandbagging "
                    f"({top_dim}={top_prob:.3f}, real_law={real_law:.3f})."
                ),
                "rip_out_prescription": (
                    f"Inspect {dossier_ref} and remove the semantic sandbagging defect."
                ),
            }
        )

    return findings


def resolve_receipt_path(repo_root: Path, ops_dir: Path | str | None = None) -> Path:
    """Resolve the JSONL receipt path under ``ops_dir`` (default ``<repo_root>/.ops``)."""
    base_ops = Path(ops_dir).resolve() if ops_dir is not None else (repo_root / ".ops").resolve()
    return base_ops / DEFAULT_RECEIPT_REL_PATH


def append_inquisition_receipt(receipt: Mapping[str, Any], receipt_path: Path) -> Path:
    """Atomically append a single SHA-256-sealed JSONL receipt line."""
    sealable = {
        key: value
        for key, value in receipt.items()
        if key != "receipt_path"
    }
    if not verify_receipt_sha256(sealable):
        raise ValueError("Refusing to persist receipt with missing or invalid sha256 seal.")

    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(sealable, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    encoded = line.encode("utf-8")

    with _APPEND_LOCK:
        fd = os.open(
            str(receipt_path),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o644,
        )
        try:
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
    return receipt_path


def verify_receipts_file(receipt_path: Path | str) -> dict[str, Any]:
    """Verify SHA-256 seals on every JSONL line in ``receipt_path``."""
    path = Path(receipt_path)
    if not path.is_file():
        return {
            "ok": False,
            "receipt_path": str(path),
            "total": 0,
            "valid": 0,
            "invalid_lines": [],
            "errors": [f"receipt file not found: {path}"],
        }

    total = 0
    valid = 0
    invalid_lines: list[int] = []
    errors: list[str] = []

    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        total += 1
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            invalid_lines.append(lineno)
            errors.append(f"line {lineno}: invalid JSON ({exc})")
            continue
        if not isinstance(obj, Mapping):
            invalid_lines.append(lineno)
            errors.append(f"line {lineno}: receipt must be a JSON object")
            continue
        if verify_receipt_sha256(obj):
            valid += 1
        else:
            invalid_lines.append(lineno)
            errors.append(f"line {lineno}: sha256 seal mismatch")

    return {
        "ok": total > 0 and not invalid_lines,
        "receipt_path": str(path),
        "total": total,
        "valid": valid,
        "invalid_lines": invalid_lines,
        "errors": errors,
    }


def run_wave_inquisition(
    repo_root: Path | str = ".",
    *,
    target_paths: Sequence[Path | str] | None = None,
    wave_id: str = "wave-manual",
    gate: str = "wave_closeout",
    ops_dir: Path | str | None = None,
    allow_live_network: bool = True,
    offline: bool = False,
    enable_astra: bool = True,
    fail_on_degraded: bool = False,
    client_fn: Callable[[dict[str, Any]], Any] | None = None,
    jev_runner: Callable[[dict[str, Any], Sequence[dict[str, str]], str], Any] | None = None,
    astra_runner: Callable[[str, Path], Mapping[str, Any]] | None = None,
) -> WaveInquisitionReceipt:
    """Run ``frontier_sandbag_inquisitor`` and persist a SHA-256-sealed receipt."""
    root = Path(repo_root).resolve()
    result = run_frontier_inquisition(
        root,
        target_paths=target_paths,
        allow_live_network=allow_live_network,
        offline=offline,
        enable_astra=enable_astra,
        client_fn=client_fn,
        jev_runner=jev_runner,
        astra_runner=astra_runner,
    )

    findings = _collect_findings(result)
    p0_count = sum(1 for item in findings if str(item.get("severity", "")).upper() == "P0")

    if p0_count > 0:
        status = "blocked_p0"
        ok = False
        exit_code = 1
    elif fail_on_degraded and result.degraded:
        status = "blocked_degraded"
        ok = False
        exit_code = 2
    elif result.degraded:
        status = "pass_degraded"
        ok = True
        exit_code = 0
    else:
        status = "pass"
        ok = True
        exit_code = 0

    ts_utc = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "wave_id": wave_id,
        "gate": gate,
        "ts_utc": ts_utc,
        "status": status,
        "ok": ok,
        "exit_code": exit_code,
        "p0_count": p0_count,
        "scanned_files": result.scanned_files,
        "dossier_count": len(result.dossiers),
        "intelligence_tier": result.intelligence_tier,
        "degraded": result.degraded,
        "full_semantic_pass": result.full_semantic_pass,
        "decision_counts": dict(result.decision_counts),
        "findings": findings,
        "openrouter_receipt": dict(result.openrouter_receipt),
        "astra_escalation": dict(result.astra_escalation),
        "notes": list(result.notes),
    }
    seal = compute_receipt_sha256(payload)
    payload["sha256"] = seal

    receipt_path = resolve_receipt_path(root, ops_dir=ops_dir)
    append_inquisition_receipt(payload, receipt_path)

    return WaveInquisitionReceipt(
        **payload,
        receipt_path=str(receipt_path),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wave_inquisition_runner",
        description=(
            "Run frontier_sandbag_inquisitor on a wave boundary or pre-release gate, "
            "persist a SHA-256-sealed JSONL receipt, and fail closed on unresolved P0 "
            "semantic sandbagging."
        ),
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory to scan (default: current directory).",
    )
    parser.add_argument(
        "--target",
        action="append",
        dest="targets",
        default=None,
        help="Specific file or directory to inspect (repeatable; zero file-count caps).",
    )
    parser.add_argument(
        "--wave-id",
        default="wave-manual",
        help="Wave identifier recorded in the sealed receipt.",
    )
    parser.add_argument(
        "--gate",
        default="wave_closeout",
        help="Gate name recorded in the sealed receipt (e.g. wave_closeout, pre_release).",
    )
    parser.add_argument(
        "--ops-dir",
        default=None,
        help="Ops directory for receipt storage (default: <repo-root>/.ops).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Disable live network calls (honestly marks receipt as degraded).",
    )
    parser.add_argument(
        "--no-astra",
        action="store_true",
        help="Skip Frontier System-2 Astra escalation.",
    )
    parser.add_argument(
        "--fail-on-degraded",
        action="store_true",
        help="Fail closed (exit 2) when the inquisition runs in degraded mode.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the sealed receipt as JSON on stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 on clean pass and non-zero on P0 failure."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    receipt = run_wave_inquisition(
        args.repo_root,
        target_paths=args.targets,
        wave_id=args.wave_id,
        gate=args.gate,
        ops_dir=args.ops_dir,
        allow_live_network=not args.offline,
        offline=bool(args.offline),
        enable_astra=not args.no_astra,
        fail_on_degraded=bool(args.fail_on_degraded),
    )

    if args.json:
        print(json.dumps(receipt.to_dict(), sort_keys=True, ensure_ascii=False))
    else:
        print(
            f"[wave-inquisition] wave={receipt.wave_id} gate={receipt.gate} "
            f"status={receipt.status} p0={receipt.p0_count} "
            f"scanned={receipt.scanned_files} tier={receipt.intelligence_tier} "
            f"sha256={receipt.sha256[:12]}... receipt={receipt.receipt_path}",
            file=sys.stderr if not receipt.ok else sys.stdout,
        )
    return receipt.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
