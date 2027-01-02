"""Drop-in CLI cell: ``fractalpus prompt-audit`` (#2512 / G2-4)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_COMMAND_HELP = (
    "Run Pillar-4-safe prompt-retirement and session-start token budget audits."
)
_TOP_DUPLICATES_LIMIT = 10


def _validate_repo_dir(repo: str) -> Path:
    repo_path = Path(repo).expanduser().resolve()
    if not repo_path.exists():
        raise FileNotFoundError(f"Repository path does not exist: {repo_path}")
    if not repo_path.is_dir():
        raise NotADirectoryError(f"Repository path is not a directory: {repo_path}")
    return repo_path


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        default=".",
        help="Path to the repository root to scan (default: current directory).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit deterministic JSON output.",
    )


def _cmd_scan(args: argparse.Namespace) -> int:
    from fractalpus.autophagy.prompt_retirement_auditor import (
        audit_prompt_retirement,
    )

    repo_path = _validate_repo_dir(args.repo)
    report = audit_prompt_retirement(repo_root=repo_path, emit_telemetry=False)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"prompt-audit scan: files_scanned={report.files_scanned} "
            f"findings={len(report.findings)} "
            f"duplicate={report.duplicate_count} "
            f"stale={report.stale_version_count} "
            f"gate={report.gate_backed_prose_count} "
            f"est_tokens_saved={report.total_estimated_tokens_saved} "
            f"receipt={report.receipt_sha256[:12]}"
        )
    return 0


def _cmd_duplicates(args: argparse.Namespace) -> int:
    from fractalpus.autophagy.prompt_retirement_auditor import (
        SCHEMA_VERSION,
        scan_duplicate_prose_rules,
        sha256_canonical,
    )

    repo_path = _validate_repo_dir(args.repo)
    findings = scan_duplicate_prose_rules(repo_root=repo_path)
    serialized_findings = [finding.to_dict() for finding in findings]
    total_tokens_saved = sum(int(finding.estimated_tokens_saved) for finding in findings)
    body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(repo_path),
        "duplicate_count": len(serialized_findings),
        "total_estimated_tokens_saved": total_tokens_saved,
        "findings": serialized_findings,
    }
    payload = {
        **body,
        "receipt_sha256": sha256_canonical(body),
    }
    if args.as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"prompt-audit duplicates: count={payload['duplicate_count']} "
            f"est_tokens_saved={payload['total_estimated_tokens_saved']} "
            f"receipt={payload['receipt_sha256'][:12]}"
        )
        for finding in findings[:_TOP_DUPLICATES_LIMIT]:
            related = ",".join(finding.related_paths)
            print(
                f"  - {finding.path}:{finding.line_start}-{finding.line_end} "
                f"est_tokens_saved={finding.estimated_tokens_saved} "
                f"related={related} "
                f"summary={finding.summary}"
            )
    return 0


def _cmd_session_start_budget(args: argparse.Namespace) -> int:
    from fractalpus.autophagy.prompt_retirement_auditor import (
        audit_session_start_budget,
    )

    repo_path = _validate_repo_dir(args.repo)
    report = audit_session_start_budget(repo_root=repo_path, emit_telemetry=False)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"prompt-audit session-start-budget: surfaces={len(report.surfaces)} "
            f"total_tokens={report.total_estimated_tokens} "
            f"total_lines={report.total_lines} "
            f"total_chars={report.total_chars} "
            f"est_dedup_tokens_saved={report.estimated_dedup_tokens_saved} "
            f"receipt={report.receipt_sha256[:12]}"
        )
    return 0


def _cmd_handoffs(args: argparse.Namespace) -> int:
    from fractalpus.skills_mesh.handoff_auditor import (
        audit_handoffs,
        format_handoff_audit_report,
    )

    repo_path = _validate_repo_dir(args.repo)
    report = audit_handoffs(repo_root=repo_path)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(format_handoff_audit_report(report))
    return 0 if report.ok else 1


_HEADING_RE = re.compile(r"^##\s+(.+)$", re.MULTILINE)
_BRACKETED_SCAR_RE = re.compile(r"\[scar:([a-z0-9-]+)\]", re.IGNORECASE)
_BARE_SCAR_RE = re.compile(r"\b(scar-[0-9a-f]{6,})\b", re.IGNORECASE)
_WINDOWS_HOST_RE = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+([^\\/\s\"']+)")
_MACOS_HOST_RE = re.compile(r"/Users/([^/\s\"']+)")
_LINUX_HOST_RE = re.compile(r"/home/([^/\s\"']+)")
_ETA_RE_LIST = (
    re.compile(r"\bETA\b\s*[:=]?\s*(?:~|approx\.?|about)?\s*\d+", re.IGNORECASE),
    re.compile(
        r"~?\d+\s*(?:min(?:ute)?s?|hrs?|hours?)\s+(?:left|remaining|ETA)\b",
        re.IGNORECASE,
    ),
)


def _split_prompt_layers(text: str) -> list[tuple[str, str]]:
    """Split prompt markdown on ``## `` headings, preserving non-empty preamble."""
    matches = list(_HEADING_RE.finditer(text))
    if not matches:
        if not text:
            return []
        return [("preamble", text)]

    layers: list[tuple[str, str]] = []
    preamble = text[: matches[0].start()]
    if preamble.strip():
        layers.append(("preamble", preamble))

    for idx, match in enumerate(matches):
        name = match.group(1).strip()
        start = match.end()
        if start < len(text) and text[start] == "\r":
            start += 1
        if start < len(text) and text[start] == "\n":
            start += 1
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end]
        layers.append((name, body))
    return layers


def _estimate_tokens_from_bytes(byte_count: int) -> int:
    if byte_count <= 0:
        return 0
    return max(1, (byte_count + 3) // 4)


def _overlaps(span: tuple[int, int], used: list[tuple[int, int]]) -> bool:
    s, e = span
    return any(not (e <= us or s >= ue) for us, ue in used)


def analyze_prompt_assembly(text: str) -> dict[str, Any]:
    """Analyze per-layer prompt budget and pre-dispatch hygiene findings."""
    raw_layers = _split_prompt_layers(text)
    layers: list[dict[str, Any]] = []
    total_bytes = 0
    total_chars = 0
    total_lines = 0
    total_estimated_tokens = 0

    scar_occurrences: dict[str, dict[str, Any]] = {}
    unredacted_host_prefixes: list[dict[str, Any]] = []
    eta_tokens: list[dict[str, Any]] = []

    for name, body in raw_layers:
        body_bytes = len(body.encode("utf-8"))
        body_chars = len(body)
        body_lines = len(body.splitlines()) if body else 0
        est_tokens = _estimate_tokens_from_bytes(body_bytes)

        layers.append(
            {
                "name": name,
                "bytes": body_bytes,
                "chars": body_chars,
                "lines": body_lines,
                "estimated_tokens": est_tokens,
            }
        )
        total_bytes += body_bytes
        total_chars += body_chars
        total_lines += body_lines
        total_estimated_tokens += est_tokens

        # Duplicate scar IDs (avoid double-counting overlapping spans).
        used_scar_spans: list[tuple[int, int]] = []
        for match in _BRACKETED_SCAR_RE.finditer(body):
            sid = match.group(1).lower()
            used_scar_spans.append(match.span())
            entry = scar_occurrences.setdefault(sid, {"count": 0, "layers": []})
            entry["count"] += 1
            if name not in entry["layers"]:
                entry["layers"].append(name)
        for match in _BARE_SCAR_RE.finditer(body):
            if _overlaps(match.span(), used_scar_spans):
                continue
            sid = match.group(1).lower()
            used_scar_spans.append(match.span())
            entry = scar_occurrences.setdefault(sid, {"count": 0, "layers": []})
            entry["count"] += 1
            if name not in entry["layers"]:
                entry["layers"].append(name)

        # Unredacted host prefixes (ignore placeholder segments starting with '<').
        used_host_spans: list[tuple[int, int]] = []
        for kind, pattern in (
            ("windows", _WINDOWS_HOST_RE),
            ("macos", _MACOS_HOST_RE),
            ("linux", _LINUX_HOST_RE),
        ):
            for match in pattern.finditer(body):
                if _overlaps(match.span(), used_host_spans):
                    continue
                user_seg = match.group(1)
                if user_seg.startswith("<"):
                    continue
                used_host_spans.append(match.span())
                unredacted_host_prefixes.append(
                    {
                        "kind": kind,
                        "match": match.group(0),
                        "layer": name,
                    }
                )

        # Wall-clock ETA token claims.
        used_eta_spans: list[tuple[int, int]] = []
        for pattern in _ETA_RE_LIST:
            for match in pattern.finditer(body):
                if _overlaps(match.span(), used_eta_spans):
                    continue
                used_eta_spans.append(match.span())
                eta_tokens.append(
                    {
                        "match": match.group(0),
                        "layer": name,
                    }
                )

    duplicate_scars = [
        {"scar_id": sid, "count": info["count"], "layers": info["layers"]}
        for sid, info in sorted(scar_occurrences.items())
        if info["count"] > 1
    ]

    findings: list[dict[str, Any]] = []
    for item in duplicate_scars:
        findings.append({"kind": "duplicate_scar", **item})
    for item in unredacted_host_prefixes:
        findings.append({"kind": "unredacted_host_prefix", **item})
    for item in eta_tokens:
        findings.append({"kind": "eta_token", **item})

    return {
        "ok": len(findings) == 0,
        "layers": layers,
        "total_bytes": total_bytes,
        "total_chars": total_chars,
        "total_lines": total_lines,
        "total_estimated_tokens": total_estimated_tokens,
        "findings": findings,
        "duplicate_scars": duplicate_scars,
        "unredacted_host_prefixes": unredacted_host_prefixes,
        "eta_tokens": eta_tokens,
    }


def format_prompt_assembly_report(report: dict[str, Any]) -> str:
    """Format an ``analyze_prompt_assembly`` report for human-readable output."""
    status = "OK" if report.get("ok") else "ISSUES FOUND"
    lines = [
        (
            f"prompt-assembly budget ({status}): "
            f"layers={len(report.get('layers', []))} "
            f"total_tokens={report.get('total_estimated_tokens', 0)} "
            f"total_bytes={report.get('total_bytes', 0)} "
            f"total_chars={report.get('total_chars', 0)} "
            f"total_lines={report.get('total_lines', 0)} "
            f"findings={len(report.get('findings', []))}"
        )
    ]
    for layer in report.get("layers", []):
        lines.append(
            f"  - [{layer['name']}] bytes={layer['bytes']} "
            f"chars={layer['chars']} lines={layer['lines']} "
            f"est_tokens={layer['estimated_tokens']}"
        )
    for item in report.get("duplicate_scars", []):
        joined = ",".join(item["layers"])
        lines.append(
            f"  ! duplicate_scar: {item['scar_id']} count={item['count']} layers={joined}"
        )
    for item in report.get("unredacted_host_prefixes", []):
        lines.append(
            f"  ! unredacted_host_prefix ({item['kind']}): {item['match']} layer={item['layer']}"
        )
    for item in report.get("eta_tokens", []):
        lines.append(
            f"  ! eta_token: {item['match']} layer={item['layer']}"
        )
    return "\n".join(lines)


def _read_assembly_input(args: argparse.Namespace) -> str:
    file_path = getattr(args, "file_path", None)
    use_stdin = bool(getattr(args, "stdin", False)) or file_path == "-"
    if use_stdin:
        return sys.stdin.read().lstrip("\ufeff")
    if file_path:
        src = Path(file_path)
        if not src.is_file():
            raise FileNotFoundError(f"Input file does not exist: {file_path}")
        return src.read_text(encoding="utf-8-sig")
    raise ValueError("Provide --file <path> (or '-') or --stdin.")


def _cmd_assembly(args: argparse.Namespace) -> int:
    text = _read_assembly_input(args)
    report = analyze_prompt_assembly(text)
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_prompt_assembly_report(report))
    return 0 if report["ok"] else 1


def _print_help_to_stderr(args: argparse.Namespace) -> None:
    parser = getattr(args, "_prompt_audit_parser", None)
    if isinstance(parser, argparse.ArgumentParser):
        parser.print_help(file=sys.stderr)
        return
    print(
        "usage: fractalpus prompt-audit {scan,duplicates,session-start-budget} "
        "[--repo <path>] [--json]",
        file=sys.stderr,
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "prompt-audit",
        help=_COMMAND_HELP,
    )
    parser.add_argument(
        "--handoffs",
        action="store_true",
        default=False,
        help="Run the Cross-Harness Dual-Surface & *maxx Handoff Auditor.",
    )
    _add_common_args(parser)
    parser.set_defaults(func=cmd_prompt_audit, _prompt_audit_parser=parser)
    sub = parser.add_subparsers(dest="prompt_audit_subcommand", metavar="<subcommand>")

    p_scan = sub.add_parser(
        "scan",
        help="Run a read-only Pillar-4-safe prompt-retirement audit.",
    )
    _add_common_args(p_scan)
    p_scan.set_defaults(prompt_audit_handler=_cmd_scan)

    p_dups = sub.add_parser(
        "duplicates",
        help="Report cross-file duplicate prose rules across prompt surfaces.",
    )
    _add_common_args(p_dups)
    p_dups.set_defaults(prompt_audit_handler=_cmd_duplicates)

    p_budget = sub.add_parser(
        "session-start-budget",
        help="Measure session-start surface size and deduplication opportunities.",
    )
    _add_common_args(p_budget)
    p_budget.set_defaults(prompt_audit_handler=_cmd_session_start_budget)

    p_assembly = sub.add_parser(
        "assembly",
        help="Analyze per-layer prompt assembly budget and pre-dispatch hygiene.",
    )
    p_assembly.add_argument(
        "--file",
        dest="file_path",
        default=None,
        help="Read assembled prompt text from file (use '-' for stdin).",
    )
    p_assembly.add_argument(
        "--stdin",
        action="store_true",
        default=False,
        help="Read assembled prompt text from standard input.",
    )
    _add_common_args(p_assembly)
    p_assembly.set_defaults(prompt_audit_handler=_cmd_assembly)

    return parser


def cmd_prompt_audit(args: argparse.Namespace) -> int:
    handler = getattr(args, "prompt_audit_handler", None)
    if getattr(args, "handoffs", False):
        handler = _cmd_handoffs
    if handler is None:
        _print_help_to_stderr(args)
        return 2
    try:
        return int(handler(args))
    except (FileNotFoundError, NotADirectoryError, ValueError, OSError) as exc:
        print(f"prompt-audit error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"prompt-audit error: {exc}", file=sys.stderr)
        return 1


COMMAND_SPEC = CommandSpec(
    name="prompt-audit",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_prompt_audit,
    group="consolidation",
)
