"""Drop-in CLI command cell for recording and distilling Ghost Hands trajectories."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

DEFAULT_TRAJECTORY_NAME = "recorded-workflow"
DEFAULT_TRAJECTORIES_DIR = Path(".ops") / "captures" / "trajectories"
DEFAULT_SMARTSCRIPTS_DIR = Path(".ops") / "captures" / "smartscripts"
TRAJECTORY_SCHEMA_VERSION = "ghost_hands.trajectory.v1"
SMARTSCRIPT_SCHEMA_VERSION = "smartscript.v2"
COST_TIER_LOCAL = "$0.00_local_deterministic"


def _slugify(value: str, default: str = DEFAULT_TRAJECTORY_NAME) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return cleaned or default


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(raw)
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


def _emit_receipt(receipt: Mapping[str, Any], *, as_json: bool, stream: Any = None) -> None:
    target = stream if stream is not None else sys.stdout
    if as_json:
        target.write(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n")
        return
    for key, value in receipt.items():
        if isinstance(value, (list, dict)):
            rendered = json.dumps(value, ensure_ascii=False)
        else:
            rendered = str(value)
        target.write(f"{key}: {rendered}\n")


def _error_receipt(
    *,
    name: str,
    error: str,
    distill: bool,
    trajectory_path: str | None = None,
    pack_path: str | None = None,
    schema_valid: bool | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "name": name,
        "trajectory_path": trajectory_path,
        "pack_path": pack_path,
        "redacted_count": 0,
        "secret_param_names": [],
        "tier_b_pause_count": 0,
        "schema_valid": schema_valid,
        "schema_version": SMARTSCRIPT_SCHEMA_VERSION if distill else TRAJECTORY_SCHEMA_VERSION,
        "replay_cost_usd": 0.0,
        "cost_tier": COST_TIER_LOCAL,
        "error": error,
    }


def _load_and_redact_record(
    trace_path: Path | None,
    requested_name: str | None,
) -> tuple[Any, str]:
    from fractalpus.ghost_hands.trajectory_recorder import (
        TrajectoryRecorder,
        load_trajectory,
        redact_trajectory_record,
    )

    if trace_path is None:
        resolved_name = (requested_name or DEFAULT_TRAJECTORY_NAME).strip() or DEFAULT_TRAJECTORY_NAME
        recorder = TrajectoryRecorder(name=resolved_name)
        record = redact_trajectory_record(recorder.build_record())
        return record, resolved_name

    if not trace_path.is_file():
        raise FileNotFoundError(f"Trace file not found: {trace_path}")

    raw_text = trace_path.read_text(encoding="utf-8")
    raw_payload = json.loads(raw_text)
    if not isinstance(raw_payload, Mapping):
        raise TypeError(f"Trace JSON root must be an object: {trace_path}")

    trace_name = str(raw_payload.get("name") or "").strip()
    resolved_name = (requested_name or trace_name or DEFAULT_TRAJECTORY_NAME).strip() or DEFAULT_TRAJECTORY_NAME
    source = str(raw_payload.get("source") or "agent_verified")
    trajectory_id = raw_payload.get("trajectory_id")

    record: Any = None
    if raw_payload.get("schema_version") == TRAJECTORY_SCHEMA_VERSION:
        try:
            record = load_trajectory(trace_path)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            record = None

    if record is None:
        recorder = TrajectoryRecorder(
            name=resolved_name,
            source=source,
            trajectory_id=str(trajectory_id) if trajectory_id else None,
        )
        steps = raw_payload.get("steps")
        if isinstance(steps, list):
            for entry in steps:
                if isinstance(entry, Mapping):
                    recorder.record_from_mapping(entry)
        record = recorder.build_record()

    record = redact_trajectory_record(record)
    if requested_name and getattr(record, "name", None) != resolved_name:
        record = replace(record, name=resolved_name)
        record = redact_trajectory_record(record)
    return record, resolved_name


def _count_tier_b_pauses_in_record(record: Any) -> int:
    steps = getattr(record, "steps", ()) or ()
    return sum(1 for step in steps if bool(getattr(step, "requires_tier_b_pause", False)))


def _count_tier_b_pauses_in_pack(pack: Mapping[str, Any]) -> int:
    metadata = pack.get("metadata")
    if isinstance(metadata, Mapping):
        paused = metadata.get("tier_b_pause_steps")
        if isinstance(paused, list):
            return len(paused)
    nodes = pack.get("nodes")
    if isinstance(nodes, Mapping):
        total = 0
        for node in nodes.values():
            if isinstance(node, Mapping):
                spec = node.get("spec")
                if isinstance(spec, Mapping) and spec.get("requires_tier_b_pause"):
                    total += 1
        return total
    return 0


def _merge_redaction_stats(
    record: Any,
    pack: Mapping[str, Any] | None,
) -> tuple[int, list[str]]:
    rec_summary = getattr(record, "redaction_summary", None)
    redacted_count = 0
    secret_names: list[str] = []
    seen: set[str] = set()

    if isinstance(rec_summary, Mapping):
        try:
            redacted_count = int(rec_summary.get("redacted_count", 0) or 0)
        except (TypeError, ValueError):
            redacted_count = 0
        raw_names = rec_summary.get("secret_param_names")
        if isinstance(raw_names, list):
            for item in raw_names:
                name_str = str(item).strip()
                if name_str and name_str not in seen:
                    seen.add(name_str)
                    secret_names.append(name_str)

    if isinstance(pack, Mapping):
        metadata = pack.get("metadata")
        if isinstance(metadata, Mapping):
            pack_summary = metadata.get("redaction_summary")
            if isinstance(pack_summary, Mapping):
                try:
                    pack_count = int(pack_summary.get("redacted_count", 0) or 0)
                except (TypeError, ValueError):
                    pack_count = 0
                redacted_count = max(redacted_count, pack_count)
                raw_names = pack_summary.get("secret_param_names")
                if isinstance(raw_names, list):
                    for item in raw_names:
                        name_str = str(item).strip()
                        if name_str and name_str not in seen:
                            seen.add(name_str)
                            secret_names.append(name_str)
        params = pack.get("parameters")
        if isinstance(params, list):
            for param in params:
                if isinstance(param, Mapping) and param.get("secret"):
                    name_str = str(param.get("name") or "").strip()
                    if name_str and name_str not in seen:
                        seen.add(name_str)
                        secret_names.append(name_str)

    return redacted_count, secret_names


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``hands-record`` CLI subparser."""
    parser = subparsers.add_parser(
        "hands-record",
        help="Record or distill a Ghost Hands trajectory into a smartscript.v2 pack.",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="Pack/trajectory name (defaults from trace name or 'recorded-workflow').",
    )
    parser.add_argument(
        "--from-trace",
        dest="from_trace",
        default=None,
        help="Path to an existing trace or trajectory JSON file.",
    )
    parser.add_argument(
        "--distill",
        action="store_true",
        help="Compile the redacted trajectory into a smartscript.v2 pack.",
    )
    parser.add_argument(
        "--output-dir",
        dest="output_dir",
        default=None,
        help="Output directory override for trajectory and pack JSON files.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit a structured JSON receipt.",
    )
    parser.set_defaults(func=cmd_hands_record)
    return parser


def cmd_hands_record(args: argparse.Namespace) -> int:
    """Execute the ``hands-record`` command and return a process exit code."""
    requested_name: str | None = getattr(args, "name", None)
    from_trace_arg: str | None = getattr(args, "from_trace", None)
    distill: bool = bool(getattr(args, "distill", False))
    output_dir_arg: str | None = getattr(args, "output_dir", None)
    as_json: bool = bool(getattr(args, "as_json", False) or getattr(args, "json", False))

    fallback_name = (requested_name or DEFAULT_TRAJECTORY_NAME).strip() or DEFAULT_TRAJECTORY_NAME
    trace_path = Path(from_trace_arg) if from_trace_arg else None

    try:
        record, resolved_name = _load_and_redact_record(trace_path, requested_name)
    except FileNotFoundError as exc:
        receipt = _error_receipt(name=fallback_name, error=str(exc), distill=distill)
        _emit_receipt(receipt, as_json=as_json)
        return 2
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        receipt = _error_receipt(name=fallback_name, error=str(exc), distill=distill)
        _emit_receipt(receipt, as_json=as_json)
        return 2
    except (OSError, RuntimeError, KeyError) as exc:
        receipt = _error_receipt(name=fallback_name, error=f"{type(exc).__name__}: {exc}", distill=distill)
        _emit_receipt(receipt, as_json=as_json)
        return 1

    slug = _slugify(resolved_name)
    base_dir = Path(output_dir_arg) if output_dir_arg else None
    trajectory_dir = base_dir if base_dir is not None else DEFAULT_TRAJECTORIES_DIR
    smartscript_dir = base_dir if base_dir is not None else DEFAULT_SMARTSCRIPTS_DIR

    trajectory_path = trajectory_dir / f"{slug}.trajectory.json"
    try:
        _atomic_write_json(trajectory_path, record.to_dict())
    except OSError as exc:
        receipt = _error_receipt(
            name=resolved_name,
            error=f"Failed to write trajectory: {exc}",
            distill=distill,
            trajectory_path=str(trajectory_path),
        )
        _emit_receipt(receipt, as_json=as_json)
        return 1

    pack: dict[str, Any] | None = None
    pack_path: Path | None = None
    schema_valid: bool | None = None

    if distill:
        try:
            from fractalpus.ghost_hands.trajectory_distiller import (
                TrajectoryDistiller,
                validate_smartscript_v2_pack,
            )

            distiller = TrajectoryDistiller()
            pack = distiller.distill(record, pack_name=resolved_name)
            valid, reason = validate_smartscript_v2_pack(pack)
            schema_valid = bool(valid)
            if not valid:
                receipt = _error_receipt(
                    name=resolved_name,
                    error=f"Schema validation failed: {reason}",
                    distill=True,
                    trajectory_path=str(trajectory_path),
                    schema_valid=False,
                )
                _emit_receipt(receipt, as_json=as_json)
                return 1

            pack_path = smartscript_dir / f"{slug}.smartscript.json"
            _atomic_write_json(pack_path, pack)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            receipt = _error_receipt(
                name=resolved_name,
                error=f"Distillation failed: {type(exc).__name__}: {exc}",
                distill=True,
                trajectory_path=str(trajectory_path),
                pack_path=str(pack_path) if pack_path is not None else None,
                schema_valid=schema_valid,
            )
            _emit_receipt(receipt, as_json=as_json)
            return 1

    redacted_count, secret_param_names = _merge_redaction_stats(record, pack)
    tier_b_pause_count = (
        _count_tier_b_pauses_in_pack(pack)
        if pack is not None
        else _count_tier_b_pauses_in_record(record)
    )

    receipt = {
        "ok": True,
        "name": resolved_name,
        "trajectory_path": str(trajectory_path),
        "pack_path": str(pack_path) if pack_path is not None else None,
        "redacted_count": redacted_count,
        "secret_param_names": secret_param_names,
        "tier_b_pause_count": tier_b_pause_count,
        "schema_valid": schema_valid,
        "schema_version": SMARTSCRIPT_SCHEMA_VERSION if distill else TRAJECTORY_SCHEMA_VERSION,
        "replay_cost_usd": 0.0,
        "cost_tier": COST_TIER_LOCAL,
    }
    _emit_receipt(receipt, as_json=as_json)
    return 0


def _build_standalone_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="hands-record",
        description="Record or distill a Ghost Hands trajectory into a smartscript.v2 pack.",
    )
    root.add_argument(
        "--name",
        default=None,
        help="Pack/trajectory name (defaults from trace name or 'recorded-workflow').",
    )
    root.add_argument(
        "--from-trace",
        dest="from_trace",
        default=None,
        help="Path to an existing trace or trajectory JSON file.",
    )
    root.add_argument(
        "--distill",
        action="store_true",
        help="Compile the redacted trajectory into a smartscript.v2 pack.",
    )
    root.add_argument(
        "--output-dir",
        dest="output_dir",
        default=None,
        help="Output directory override for trajectory and pack JSON files.",
    )
    root.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit a structured JSON receipt.",
    )
    return root


def main(argv: Sequence[str] | None = None) -> int:
    """Standalone argparse entrypoint for direct invocation in scripts and tests."""
    parser = _build_standalone_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return cmd_hands_record(args)


COMMAND_SPEC = CommandSpec(
    name="hands-record",
    help="Record or distill a Ghost Hands trajectory into a smartscript.v2 pack.",
    register_parser=register_parser,
    handler=cmd_hands_record,
    group="automation",
)


__all__ = [
    "COMMAND_SPEC",
    "cmd_hands_record",
    "main",
    "register_parser",
]


if __name__ == "__main__":
    raise SystemExit(main())
