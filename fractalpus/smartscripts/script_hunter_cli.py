"""Read-only SmartScript trace hunter and opt-in manifest approver.

Scans ``cognitive_traces.jsonl`` strictly read-only, filters shell boilerplate
and forbidden/secret steps, extracts recurring contiguous multi-step motifs,
ranks candidates by deterministic value score, and optionally promotes an
explicitly approved ``candidate_id`` into a validated ``smartscript.v2`` DAG
manifest.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts import dag, graduation, miner, recorder

__all__ = [
    "approve_candidate",
    "format_hunt_report",
    "hunt_candidates",
    "main",
    "synthesize_from_scan",
]

_PS_NOISE_VERBS: frozenset[str] = frozenset(
    {
        "set-location",
        "get-location",
        "push-location",
        "pop-location",
        "write-host",
        "write-output",
        "write-verbose",
        "write-debug",
        "clear-host",
        "out-null",
        "select-object",
        "format-table",
        "format-list",
        "measure-object",
    }
)
_SHELL_NOISE_VERBS: frozenset[str] = frozenset(
    {
        "cd",
        "pwd",
        "echo",
        "printf",
        "cls",
        "clear",
        "ls",
        "dir",
        "ll",
        "true",
        "false",
        "sleep",
        "nop",
        "exit",
        "noop",
        ":",
    }
)
_NOISE_VERBS: frozenset[str] = _PS_NOISE_VERBS | _SHELL_NOISE_VERBS
_VAR_ASSIGN_RE = re.compile(r"^\$?[A-Za-z_][A-Za-z0-9_]*\s*=\s*.*$")
_EXITCODE_CHECK_RE = re.compile(r"^(?:\$LASTEXITCODE|echo\s+\$\?|\$\?|%\s*errorlevel\s*%)\b", re.IGNORECASE)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_trace_path(root: Path) -> Path:
    primary = root / ".ops" / "smartscripts" / "cognitive_traces.jsonl"
    if primary.is_file():
        return primary
    fallback = root / ".ops" / "cognitive_traces.jsonl"
    return fallback if fallback.is_file() else primary


def _step_command_text(step: Mapping[str, Any]) -> str:
    skel = str(step.get("command_skeleton") or "").strip()
    if skel:
        return skel
    sig = str(step.get("signature") or "").strip()
    if sig:
        return sig
    argv = step.get("argv_template")
    if isinstance(argv, list) and argv:
        return " ".join(str(a) for a in argv).strip()
    return str(step.get("tool_name") or "").strip()


def _is_noise_step(step: dict[str, Any]) -> bool:
    """Return True if a normalized trace event is trivial shell boilerplate."""
    text = _step_command_text(step).strip()
    if not text or text.startswith(("#", "-")):
        return True
    if _EXITCODE_CHECK_RE.match(text) or _VAR_ASSIGN_RE.match(text):
        return True
    first = text.split(None, 1)[0].strip("'\"").lower()
    return first in _NOISE_VERBS


def _is_forbidden_or_secret(command_text: str) -> bool:
    if any(pat.search(command_text) for _, pat in miner._FORBIDDEN_PATTERNS):
        return True
    return recorder._redact_text(command_text) != command_text


def _read_json_any_encoding(path: Path) -> Any:
    """Read a JSON file handling UTF-8, UTF-8-SIG, UTF-16, and UTF-32 BOMs."""
    if not path.is_file():
        raise ValueError(f"Input JSON file not found: {path}")
    raw = path.read_bytes()
    if not raw or not raw.strip():
        raise ValueError(f"Input JSON file is empty: {path}")
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encoding = "utf-32"
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        encoding = "utf-8-sig"
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ValueError(f"Failed to decode {path} as {encoding}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc


def _build_dag_nodes(commands: Sequence[str]) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for idx, cmd in enumerate(commands):
        nodes.append(
            {
                "id": f"step_{idx}",
                "kind": "det",
                "depends_on": [f"step_{idx - 1}"] if idx > 0 else [],
                "spec": {"command": cmd, "ref": cmd},
            }
        )
    return nodes


def _read_trace_events(trace_path: Path) -> tuple[list[dict[str, Any]], int]:
    events: list[dict[str, Any]] = []
    with trace_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            raw_line = line.strip()
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if miner._is_wal_trajectory_row(obj):
                events.extend(miner._normalize_wal_trajectory(obj))
            else:
                events.append(miner._normalize_event(obj))
    return events, len(events)


def _check_shadowing(
    candidate: Mapping[str, Any],
    store_dir: Path | None,
) -> list[str]:
    if store_dir is None or not (store_dir / "active.json").is_file():
        return []
    try:
        result = graduation.check_skill_shadowing(
            str(candidate["skill_id"]),
            " -> ".join(candidate["steps"]),
            store_dir / "active.json",
            candidate_steps=candidate["steps"],
            use_jev=False,
        )
        flagged = result.get("flagged") or result.get("matches") or []
        return [str(m.get("skill_id") or m) for m in flagged] if isinstance(flagged, list) else []
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return []


def synthesize_from_scan(
    scan_path: str | Path,
    *,
    repo_root: str | Path | None = None,
    min_occurrences: int = 2,
    reusable_only: bool = False,
    max_candidates: int = 50,
    output_path: str | Path | None = None,
    store_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Synthesize validated ``smartscript.v2`` candidates from a hunt scan JSON.

    Reads scan JSON files containing ``clusters`` (``frequency``, ``harnesses``,
    ``pattern_key``, ``sample_commands``, ``suggested_params``), including
    UTF-16LE BOM files produced by PowerShell redirection. Filters noise and
    forbidden/secret commands. When ``output_path`` is provided, writes output
    atomically only after synthesis succeeds so a 0-byte file is never created.
    """
    if min_occurrences < 1:
        raise ValueError(f"min_occurrences must be >= 1, got {min_occurrences}")
    if max_candidates < 1:
        raise ValueError(f"max_candidates must be >= 1, got {max_candidates}")

    resolved_scan = Path(scan_path).resolve()
    payload = _read_json_any_encoding(resolved_scan)
    clusters = payload.get("clusters") if isinstance(payload, dict) else None
    if not isinstance(clusters, list):
        raise ValueError(f"Scan JSON must be an object containing a 'clusters' list: {resolved_scan}")  # noqa: TRY004
    resolved_store = Path(store_dir).resolve() if store_dir is not None else None
    noise_filtered = 0
    rejected_forbidden = 0
    candidates: list[dict[str, Any]] = []

    for cluster in clusters:
        if not isinstance(cluster, dict):
            noise_filtered += 1
            continue
        pattern_key = str(cluster.get("pattern_key") or "").strip()
        try:
            frequency = int(cluster.get("frequency") or 0)
        except (TypeError, ValueError):
            frequency = 0
        if not pattern_key or frequency < min_occurrences:
            noise_filtered += 1
            continue
        reusable_upstream = bool(cluster.get("reusable_upstream"))
        if reusable_only and not reusable_upstream:
            continue

        raw_samples = cluster.get("sample_commands")
        if not isinstance(raw_samples, list) or not raw_samples:
            noise_filtered += 1
            continue

        cleaned_commands: list[str] = []
        seen_cmds: set[str] = set()
        cluster_had_forbidden = False
        for raw_cmd in raw_samples:
            cmd = str(raw_cmd or "").strip()
            if not cmd:
                continue
            if _is_forbidden_or_secret(cmd):
                cluster_had_forbidden = True
                continue
            if _is_noise_step({"command_skeleton": cmd}):
                noise_filtered += 1
                continue
            if cmd not in seen_cmds:
                seen_cmds.add(cmd)
                cleaned_commands.append(cmd)

        if not cleaned_commands:
            if cluster_had_forbidden:
                rejected_forbidden += 1
            else:
                noise_filtered += 1
            continue

        harnesses_raw = cluster.get("harnesses")
        harnesses = [str(h) for h in harnesses_raw if str(h).strip()] if isinstance(harnesses_raw, list) else []
        params_raw = cluster.get("suggested_params")
        suggested_params = [str(p) for p in params_raw if str(p).strip()] if isinstance(params_raw, list) else []

        short_hash = miner._sha256_text(f"{pattern_key}||{'||'.join(cleaned_commands)}")[:8]
        candidate_id = f"cand-{short_hash}"
        slug = miner._slugify(pattern_key, max_len=36)
        skill_id = f"{slug}-{short_hash}"
        score = round(
            frequency * (1.5 if reusable_upstream else 1.0) * len(cleaned_commands) * max(1, len(harnesses)),
            3,
        )
        nodes = _build_dag_nodes(cleaned_commands)
        cand: dict[str, Any] = {
            "candidate_id": candidate_id,
            "skill_id": skill_id,
            "schema_version": "smartscript.v2",
            "pattern_key": pattern_key,
            "frequency": frequency,
            "occurrences": frequency,
            "distinct_sessions": max(1, len(harnesses)),
            "harnesses": harnesses,
            "suggested_params": suggested_params,
            "reusable_upstream": reusable_upstream,
            "steps": cleaned_commands,
            "signatures": cleaned_commands,
            "nodes": nodes,
            "pass_rate": 1.0,
            "score": score,
            "approve_command": f"fractalpus script hunt --approve {candidate_id}",
        }
        shadow = _check_shadowing(cand, resolved_store)
        if shadow:
            cand["shadow_warning"] = shadow
        candidates.append(cand)

    candidates.sort(key=lambda c: (-c["score"], -c["frequency"], c["candidate_id"]))
    candidates = candidates[:max_candidates]

    report: dict[str, Any] = {
        "status": "ok",
        "mode": "scan_synth",
        "scan_path": str(resolved_scan),
        "clusters_seen": len(clusters),
        "candidates": candidates,
        "candidate_count": len(candidates),
        "noise_filtered": noise_filtered,
        "rejected_forbidden": rejected_forbidden,
        "created_utc": _utc_now(),
        "read_only": output_path is None,
        "writes_performed": 0,
    }
    if output_path is not None:
        resolved_out = Path(output_path).resolve()
        miner._atomic_write_json(resolved_out, report)
        report["output_path"] = str(resolved_out)
        report["read_only"] = False
        report["writes_performed"] = 1
    return report


def hunt_candidates(
    *,
    trace_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    min_occurrences: int = 2,
    min_steps: int = 2,
    max_steps: int = 5,
    store_dir: str | Path | None = None,
    max_freedom: float = 0.65,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Scan trace JSONL read-only and return ranked SmartScript workflow candidates."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    resolved_trace = Path(trace_path).resolve() if trace_path is not None else _default_trace_path(root)
    if min_steps < 1 or max_steps < min_steps:
        raise ValueError(f"Invalid step window: min_steps={min_steps}, max_steps={max_steps}")
    if min_occurrences < 1:
        raise ValueError(f"min_occurrences must be >= 1, got {min_occurrences}")

    if not resolved_trace.is_file():
        empty_report: dict[str, Any] = {
            "status": "ok",
            "trace_path": str(resolved_trace),
            "trace_exists": False,
            "candidates": [],
            "events_read": 0,
            "noise_filtered": 0,
            "rejected_forbidden": 0,
            "sessions_seen": 0,
            "read_only": output_path is None,
            "writes_performed": 0,
        }
        if output_path is not None:
            resolved_out = Path(output_path).resolve()
            miner._atomic_write_json(resolved_out, empty_report)
            empty_report["output_path"] = str(resolved_out)
            empty_report["writes_performed"] = 1
        return empty_report

    events, events_read = _read_trace_events(resolved_trace)
    by_session: dict[str, list[dict[str, Any]]] = defaultdict(list)
    noise_filtered = 0
    for ev in events:
        if _is_noise_step(ev):
            noise_filtered += 1
            continue
        by_session[str(ev.get("session_id") or miner.UNGROUPED_SESSION)].append(ev)

    motifs: dict[tuple[str, ...], list[tuple[str, bool, list[str]]]] = defaultdict(list)
    for sid, sess_events in by_session.items():
        sigs = [_step_command_text(ev) for ev in sess_events]
        oks = [bool(ev.get("is_ok")) for ev in sess_events]
        n = len(sigs)
        for length in range(min_steps, min(max_steps, n) + 1):
            for idx in range(n - length + 1):
                sig_tuple = tuple(sigs[idx : idx + length])
                all_ok = all(oks[idx : idx + length])
                motifs[sig_tuple].append((sid, all_ok, list(sig_tuple)))

    resolved_store = Path(store_dir).resolve() if store_dir is not None else None
    rejected_forbidden = 0
    candidates: list[dict[str, Any]] = []
    for sig_tuple, occs in motifs.items():
        if len(occs) < min_occurrences:
            continue
        if any(_is_forbidden_or_secret(s) for s in sig_tuple):
            rejected_forbidden += 1
            continue
        freedom = round(miner._compute_behavior_freedom([" -> ".join(o[2]) for o in occs]), 4)
        if freedom > max_freedom:
            continue
        occurrences = len(occs)
        distinct_sessions = len({o[0] for o in occs})
        pass_rate = round(sum(1 for o in occs if o[1]) / occurrences, 4)
        short_hash = miner._sha256_text("||".join(sig_tuple))[:8]
        candidate_id = f"cand-{short_hash}"
        slug = miner._slugify(" ".join(sig_tuple), max_len=36)
        skill_id = f"{slug}-{short_hash}"
        score = round(occurrences * max(1, distinct_sessions) * len(sig_tuple) * pass_rate * (1.0 - 0.5 * freedom), 3)
        cand: dict[str, Any] = {
            "candidate_id": candidate_id,
            "skill_id": skill_id,
            "steps": list(sig_tuple),
            "signatures": list(sig_tuple),
            "occurrences": occurrences,
            "distinct_sessions": distinct_sessions,
            "pass_rate": pass_rate,
            "behavior_freedom": freedom,
            "score": score,
            "approve_command": f"fractalpus script hunt --approve {candidate_id}",
        }
        shadow = _check_shadowing(cand, resolved_store)
        if shadow:
            cand["shadow_warning"] = shadow
        candidates.append(cand)

    candidates.sort(key=lambda c: (-c["score"], -c["occurrences"], -len(c["steps"]), c["candidate_id"]))
    report: dict[str, Any] = {
        "status": "ok",
        "trace_path": str(resolved_trace),
        "trace_exists": True,
        "candidates": candidates,
        "events_read": events_read,
        "noise_filtered": noise_filtered,
        "rejected_forbidden": rejected_forbidden,
        "sessions_seen": len(by_session),
        "read_only": output_path is None,
        "writes_performed": 0,
    }
    if output_path is not None:
        resolved_out = Path(output_path).resolve()
        miner._atomic_write_json(resolved_out, report)
        report["output_path"] = str(resolved_out)
        report["read_only"] = False
        report["writes_performed"] = 1
    return report


def approve_candidate(
    candidate_id: str,
    *,
    trace_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    output_dir: str | Path | None = None,
    min_occurrences: int = 2,
    min_steps: int = 2,
    max_steps: int = 5,
    store_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Promote an approved ``candidate_id`` into a validated ``smartscript.v2`` manifest."""
    target_id = str(candidate_id or "").strip()
    if not target_id:
        raise ValueError("candidate_id must be non-empty")

    report = hunt_candidates(
        trace_path=trace_path,
        repo_root=repo_root,
        min_occurrences=min_occurrences,
        min_steps=min_steps,
        max_steps=max_steps,
        store_dir=store_dir,
    )
    matches = [c for c in report["candidates"] if c["candidate_id"] == target_id]
    if not matches:
        raise ValueError(f"Candidate not found: {target_id}")
    if len(matches) > 1:
        raise ValueError(f"Candidate ID is ambiguous: {target_id}")
    cand = matches[0]

    violations = graduation._check_immutable_rails(
        {
            "skill_id": cand["skill_id"],
            "description": " -> ".join(cand["steps"]),
            "steps": cand["steps"],
        }
    )
    if violations:
        raise ValueError(f"Immutable rail violation for {target_id}: {', '.join(violations)}")

    nodes = _build_dag_nodes(cand["steps"])

    manifest: dict[str, Any] = {
        "schema_version": "smartscript.v2",
        "plan_id": cand["skill_id"],
        "metadata": {
            "candidate_id": cand["candidate_id"],
            "skill_id": cand["skill_id"],
            "source": "script_hunt",
            "trace_path": report["trace_path"],
            "occurrences": cand["occurrences"],
            "distinct_sessions": cand["distinct_sessions"],
            "pass_rate": cand["pass_rate"],
            "behavior_freedom": cand["behavior_freedom"],
            "score": cand["score"],
            "created_utc": _utc_now(),
            "provenance": "live_execution",
        },
        "nodes": nodes,
    }
    plan = dag.lift_plan(manifest)
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    out_dir = Path(output_dir).resolve() if output_dir is not None else (root / ".ops" / "smartscripts" / "custom")
    manifest_path = out_dir / f"{cand['skill_id']}.smartscript.json"
    miner._atomic_write_json(manifest_path, manifest)

    return {
        "status": "approved",
        "candidate_id": cand["candidate_id"],
        "skill_id": cand["skill_id"],
        "manifest_path": str(manifest_path),
        "canonical_hash": plan.canonical_hash(),
        "node_count": len(nodes),
        "manifest": manifest,
    }


def format_hunt_report(report: Mapping[str, Any]) -> str:
    """Format a hunt report dict into a concise human-readable ranked table."""
    lines = [
        f"SmartScript Hunt ({report.get('trace_path', '')})",
        (
            f"events_read={report.get('events_read', 0)} "
            f"noise_filtered={report.get('noise_filtered', 0)} "
            f"rejected_forbidden={report.get('rejected_forbidden', 0)} "
            f"sessions={report.get('sessions_seen', 0)}"
        ),
    ]
    candidates = report.get("candidates") or []
    if not candidates:
        lines.append("No candidate workflows found.")
        return "\n".join(lines)

    lines.append(f"{'ID':<14} {'Count':>5} {'Sessions':>8} {'Steps':>5} {'Pass':>6} {'Score':>8}  Workflow")
    for c in candidates:
        workflow = " -> ".join(c.get("steps") or [])
        if len(workflow) > 64:
            workflow = workflow[:61] + "..."
        lines.append(
            f"{c['candidate_id']:<14} {c['occurrences']:>5} {c['distinct_sessions']:>8} "
            f"{len(c.get('steps') or []):>5} {c['pass_rate']:>6.2f} {c['score']:>8.3f}  {workflow}"
        )
        lines.append(f"  approve: {c['approve_command']}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hunt recurring SmartScript workflows from trace logs.")
    parser.add_argument("--trace", dest="trace_path", default=None, help="Path to cognitive_traces.jsonl")
    parser.add_argument("--scan", dest="scan_path", default=None, help="Path to hunt scan JSON containing clusters")
    parser.add_argument("--repo-root", dest="repo_root", default=None, help="Repository root for default paths")
    parser.add_argument("--min-count", dest="min_count", type=int, default=2, help="Minimum occurrences")
    parser.add_argument("--min-steps", dest="min_steps", type=int, default=2, help="Minimum motif step count")
    parser.add_argument("--max-steps", dest="max_steps", type=int, default=5, help="Maximum motif step count")
    parser.add_argument("--max-candidates", dest="max_candidates", type=int, default=50, help="Maximum synthesized candidates")
    parser.add_argument("--reusable-only", dest="reusable_only", action="store_true", help="Only synthesize reusable_upstream scan clusters")
    parser.add_argument("--approve", dest="approve", default=None, help="Approve candidate_id into a manifest")
    parser.add_argument("--output-dir", dest="output_dir", default=None, help="Output directory for approved manifest")
    parser.add_argument("--output", dest="output_path", default=None, help="Atomic JSON output file path")
    parser.add_argument("--store-dir", dest="store_dir", default=None, help="Optional SmartScripts store for shadowing check")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if args.scan_path:
            report = synthesize_from_scan(
                args.scan_path,
                repo_root=args.repo_root,
                min_occurrences=args.min_count,
                reusable_only=args.reusable_only,
                max_candidates=args.max_candidates,
                output_path=args.output_path,
                store_dir=args.store_dir,
            )
            if args.as_json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                print(format_hunt_report(report))
            return 0

        if args.approve:
            result = approve_candidate(
                args.approve,
                trace_path=args.trace_path,
                repo_root=args.repo_root,
                output_dir=args.output_dir,
                min_occurrences=args.min_count,
                min_steps=args.min_steps,
                max_steps=args.max_steps,
                store_dir=args.store_dir,
            )
            if args.as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(f"Approved {result['candidate_id']} -> {result['manifest_path']} ({result['node_count']} nodes)")
            return 0

        report = hunt_candidates(
            trace_path=args.trace_path,
            repo_root=args.repo_root,
            min_occurrences=args.min_count,
            min_steps=args.min_steps,
            max_steps=args.max_steps,
            store_dir=args.store_dir,
            output_path=args.output_path,
        )
        if args.as_json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(format_hunt_report(report))
        return 0
    except (ValueError, OSError) as exc:
        if args.as_json:
            print(json.dumps({"status": "error", "error": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
