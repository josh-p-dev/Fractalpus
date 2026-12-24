#!/usr/bin/env python3
"""Ingest live race artifacts into dispatch_topology_router's calibration ledger.

Pure-stdlib CLI that reads per-topology `trace.json` files from a `--race-dir`
(e.g. `live_race_1413/{flat_dag_successor,fractalpus_4tier,heterarchy}/trace.json`),
validates dispatch-time features with zero-leakage enforcement via
`scripts/dispatch_topology_router.py`, and appends (or replaces with
`--allow-overwrite`) a single race outcome record in a JSONL ledger.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

try:
    from scripts._sibling_loader import load_sibling_module as _load_sibling_module
except ImportError:
    try:
        from _sibling_loader import load_sibling_module as _load_sibling_module  # type: ignore[no-redef]
    except ImportError:
        _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _sl_spec = importlib.util.spec_from_file_location("scripts._sibling_loader", _sl_path)
        if _sl_spec is None or _sl_spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {_sl_path}")
        _sl_mod = importlib.util.module_from_spec(_sl_spec)
        sys.modules.setdefault("scripts._sibling_loader", _sl_mod)
        _sl_spec.loader.exec_module(_sl_mod)
        _load_sibling_module = _sl_mod.load_sibling_module

try:
    from fractalpus import storage_io
except ImportError:
    storage_io = _load_sibling_module(  # type: ignore[assignment]
        "storage_io",
        base_dir=Path(__file__).resolve().parents[1] / "fractalpus",
        cache_name="fractalpus.storage_io",
    )

# Ensure sibling scripts/ module can be imported whether run as
# `python scripts/race_to_router_ingest.py` or imported under pytest.
try:
    from scripts import dispatch_topology_router as dtr
except ImportError:
    dtr = _load_sibling_module(  # type: ignore[assignment]
        "dispatch_topology_router",
        base_dir=Path(__file__).resolve().parent,
        cache_name="scripts.dispatch_topology_router",
    )

TOPOLOGIES = dtr.TOPOLOGIES
ALLOWED_FEATURE_FIELDS = dtr.ALLOWED_FEATURE_FIELDS
FORBIDDEN_LEAKAGE_FIELDS = dtr.FORBIDDEN_LEAKAGE_FIELDS
LeakageError = dtr.LeakageError
_validate_features = dtr._validate_features
load_ledger = dtr.load_ledger
record_outcome = dtr.record_outcome
evaluate_ledger = dtr.evaluate_ledger

DEFAULT_FEATURES: dict[str, Any] = {
    "files": 1,
    "shared_contracts": 0,
    "prior_art_hit": False,
    "estimated_steps": 10,
    "risk": "low",
}


class IngestError(ValueError):
    """Raised when a race artifact directory or ingest request is invalid."""


def _load_json_arg(raw: str) -> Any:
    if raw == "-":
        return json.loads(sys.stdin.read())
    if raw.startswith("@"):
        return json.loads(Path(raw[1:]).read_text(encoding="utf-8"))
    return json.loads(raw)


def _validate_evidence_mode(payload: dict[str, Any], path: Path) -> None:
    """Fail closed if evidence_mode is explicitly present and not 'live'."""
    if "evidence_mode" not in payload:
        return
    mode = payload["evidence_mode"]
    if mode != "live":
        raise IngestError(
            f"non-live evidence_mode {mode!r} in {path}: only 'live' evidence may be ingested"
        )


def load_race_outcomes(race_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Read per-topology trace.json files from `race_dir`.

    Returns `(outcomes, metadata)` where `outcomes` maps topology name to
    `{"elapsed_seconds": float, "passed": bool}`. Fails closed if `race_dir`
    does not exist, contains any non-live `evidence_mode`, or contains zero
    valid `trace.json` entries.
    """
    if not race_dir.exists() or not race_dir.is_dir():
        raise IngestError(f"race directory does not exist or is not a directory: {race_dir}")

    for meta_name in ("race_report.json", "race_meta.json"):
        meta_path = race_dir / meta_name
        if not meta_path.is_file():
            continue
        try:
            meta_payload = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise IngestError(f"invalid JSON in {meta_path}: {exc}") from exc
        if isinstance(meta_payload, dict):
            _validate_evidence_mode(meta_payload, meta_path)

    outcomes: dict[str, dict[str, Any]] = {}
    sources: dict[str, str] = {}
    ignored_dirs: list[str] = []

    for child in sorted(race_dir.iterdir()):
        if not child.is_dir():
            continue
        trace_path = child / "trace.json"
        if not trace_path.is_file():
            ignored_dirs.append(child.name)
            continue

        try:
            trace = json.loads(trace_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise IngestError(f"invalid JSON in {trace_path}: {exc}") from exc

        if not isinstance(trace, dict):
            raise IngestError(f"trace.json must be a JSON object: {trace_path}")

        _validate_evidence_mode(trace, trace_path)

        topo = str(trace.get("topology") or child.name)
        if topo not in TOPOLOGIES:
            raise IngestError(
                f"unknown topology {topo!r} in {trace_path}; expected one of {list(TOPOLOGIES)}"
            )
        if "elapsed_seconds" not in trace:
            raise IngestError(f"missing 'elapsed_seconds' in {trace_path}")

        try:
            elapsed = float(trace["elapsed_seconds"])
        except (TypeError, ValueError) as exc:
            raise IngestError(f"invalid 'elapsed_seconds' in {trace_path}: {trace['elapsed_seconds']!r}") from exc

        if "passed" in trace:
            passed = bool(trace["passed"])
        else:
            passed = trace.get("tests_exit_code") == 0

        outcomes[topo] = {
            "elapsed_seconds": elapsed,
            "passed": passed,
        }
        sources[topo] = str(trace_path)

    if not outcomes:
        raise IngestError(f"no valid topology trace.json entries found in {race_dir}")

    meta = {
        "race_dir": str(race_dir),
        "trace_sources": sources,
        "ignored_dirs": ignored_dirs,
    }
    return outcomes, meta


def load_dispatch_features(
    race_dir: Path,
    features_arg: str | None = None,
) -> dict[str, Any]:
    """Load and strictly validate dispatch-time features.

    Precedence:
      1. Explicit `--features` (`<json|@file|->`)
      2. `<race_dir>/features.json`
      3. `<race_dir>/race_meta.json` (`features` key if present)
      4. Minimal defaults (`DEFAULT_FEATURES`)

    Never copies post-hoc outcome fields from traces into features.
    """
    if features_arg is not None:
        raw_features = _load_json_arg(features_arg)
        return _validate_features(raw_features, context="ingest.features")

    features_file = race_dir / "features.json"
    if features_file.is_file():
        raw_features = json.loads(features_file.read_text(encoding="utf-8"))
        return _validate_features(raw_features, context="ingest.features_json")

    meta_file = race_dir / "race_meta.json"
    if meta_file.is_file():
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if isinstance(meta, dict) and isinstance(meta.get("features"), dict):
            return _validate_features(meta["features"], context="ingest.race_meta")

    return _validate_features(dict(DEFAULT_FEATURES), context="ingest.defaults")


def _build_entry(
    *,
    task_id: str,
    features: dict[str, Any],
    outcomes: dict[str, dict[str, Any]],
    notes: str = "",
) -> dict[str, Any]:
    """Build a normalized ledger entry matching dispatch_topology_router.record_outcome."""
    clean_features = _validate_features(features, context="ingest.features")
    outcome_map = dtr._extract_outcome_map(outcomes)
    winner, winner_elapsed = dtr._oracle_winner(outcome_map)

    ranked = sorted(
        outcome_map.items(),
        key=lambda kv: (0 if kv[1].get("passed", True) else 1, kv[1]["elapsed_seconds"], kv[0]),
    )
    outcomes_with_rank: dict[str, dict[str, Any]] = {}
    for rank_idx, (topo, info) in enumerate(ranked, start=1):
        outcomes_with_rank[topo] = {
            "elapsed_seconds": round(info["elapsed_seconds"], 4),
            "passed": bool(info.get("passed", True)),
            "rank": rank_idx,
        }

    entry: dict[str, Any] = {
        "task_id": task_id,
        "features": clean_features,
        "outcomes": outcomes_with_rank,
        "winner": winner,
        "oracle_elapsed_seconds": round(winner_elapsed, 4),
    }
    if notes:
        entry["notes"] = notes
    return entry


def _rewrite_ledger_replacing(ledger_path: Path, task_id: str, entry: dict[str, Any]) -> None:
    """Rewrite JSONL ledger replacing any existing record with matching `task_id`."""
    existing = load_ledger(ledger_path)
    kept = [rec for rec in existing if str(rec.get("task_id", "")) != task_id]
    kept.append(entry)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    storage_io.locked_rewrite_jsonl(ledger_path, kept)


def ingest_race(
    *,
    race_dir: Path,
    ledger_path: Path,
    task_id: str | None = None,
    features_arg: str | None = None,
    notes: str = "",
    allow_overwrite: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ingest a race artifact directory into a dispatch_topology_router JSONL ledger."""
    resolved_task_id = task_id or race_dir.name
    outcomes, _meta = load_race_outcomes(race_dir)
    features = load_dispatch_features(race_dir, features_arg=features_arg)

    if dry_run:
        return _build_entry(
            task_id=resolved_task_id,
            features=features,
            outcomes=outcomes,
            notes=notes,
        )

    if allow_overwrite:
        entry = _build_entry(
            task_id=resolved_task_id,
            features=features,
            outcomes=outcomes,
            notes=notes,
        )
        _rewrite_ledger_replacing(ledger_path, resolved_task_id, entry)
        return entry

    with storage_io.file_lock(ledger_path):
        existing = load_ledger(ledger_path)
        has_duplicate = any(str(rec.get("task_id", "")) == resolved_task_id for rec in existing)
        if has_duplicate:
            raise IngestError(
                f"duplicate task_id {resolved_task_id!r} already exists in {ledger_path}; "
                "pass --allow-overwrite to replace it"
            )
        return record_outcome(
            ledger_path,
            task_id=resolved_task_id,
            features=features,
            outcomes=outcomes,
            notes=notes,
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="race_to_router_ingest",
        description="Ingest live race artifacts into dispatch_topology_router's JSONL ledger.",
    )
    parser.add_argument(
        "--race-dir",
        type=Path,
        required=True,
        help="Path to race artifact directory containing per-topology trace.json subdirs.",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        required=True,
        help="Path to dispatch_topology_router JSONL calibration ledger.",
    )
    parser.add_argument(
        "--race-id",
        "--task-id",
        dest="race_id",
        type=str,
        default=None,
        help="Task/race identifier (defaults to race_dir name).",
    )
    parser.add_argument(
        "--features",
        type=str,
        default=None,
        help="Optional dispatch-time features JSON (or @file / -).",
    )
    parser.add_argument(
        "--notes",
        type=str,
        default="",
        help="Optional notes to attach to the ledger record.",
    )
    parser.add_argument(
        "--allow-overwrite",
        action="store_true",
        help="Replace existing ledger entry with the same task_id/race_id.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and emit record without creating or modifying --ledger.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        entry = ingest_race(
            race_dir=args.race_dir,
            ledger_path=args.ledger,
            task_id=args.race_id,
            features_arg=args.features,
            notes=args.notes,
            allow_overwrite=args.allow_overwrite,
            dry_run=args.dry_run,
        )
        if args.json:
            print(json.dumps(entry, indent=2, sort_keys=True))
        else:
            print(json.dumps(entry, sort_keys=True))
        return 0
    except (LeakageError, IngestError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
