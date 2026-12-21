#!/usr/bin/env python3
"""CLI entrypoint for Fractalpus OSS Shield risk scanning."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Sequence

try:
    from scripts._sibling_loader import (
        load_sibling_module as _load_sibling_module,
        try_load_sibling_module as _try_load_sibling_module,
    )
except ImportError:
    try:
        from _sibling_loader import (  # type: ignore[no-redef]
            load_sibling_module as _load_sibling_module,
            try_load_sibling_module as _try_load_sibling_module,
        )
    except ImportError:
        _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _sl_spec = importlib.util.spec_from_file_location("scripts._sibling_loader", _sl_path)
        if _sl_spec is None or _sl_spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {_sl_path}")
        _sl_mod = importlib.util.module_from_spec(_sl_spec)
        sys.modules.setdefault("scripts._sibling_loader", _sl_mod)
        _sl_spec.loader.exec_module(_sl_mod)
        _load_sibling_module = _sl_mod.load_sibling_module
        _try_load_sibling_module = _sl_mod.try_load_sibling_module

try:
    from fractalpus.oss_shield import (
        VERDICT_ALLOW,
        VERDICT_BLOCK,
        VERDICT_REVIEW_REQUIRED,
        ShieldFinding,
        evaluate_verdict,
        scan_diff,
        scan_git_range,
        scan_metadata,
        scan_paths,
    )
except ImportError:
    _oss_shield_mod = _load_sibling_module(
        "oss_shield",
        base_dir=Path(__file__).resolve().parents[1] / "fractalpus",
        cache_name="fractalpus.oss_shield",
    )
    VERDICT_ALLOW = _oss_shield_mod.VERDICT_ALLOW
    VERDICT_BLOCK = _oss_shield_mod.VERDICT_BLOCK
    VERDICT_REVIEW_REQUIRED = _oss_shield_mod.VERDICT_REVIEW_REQUIRED
    ShieldFinding = _oss_shield_mod.ShieldFinding
    evaluate_verdict = _oss_shield_mod.evaluate_verdict
    scan_diff = _oss_shield_mod.scan_diff
    scan_git_range = _oss_shield_mod.scan_git_range
    scan_metadata = _oss_shield_mod.scan_metadata
    scan_paths = _oss_shield_mod.scan_paths

try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _try_load_sibling_module("summary_emitter")
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: object, stream: object = None) -> None:
                target = stream if stream is not None else sys.stdout
                target.write(json.dumps(payload, separators=(",", ":")) + "\n")  # type: ignore[attr-defined]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oss_shield_check",
        description="Run OSS Shield security and policy checks on diffs, metadata, paths, or git ranges.",
    )
    parser.add_argument("--base", help="Base git ref for range scanning (requires --head).")
    parser.add_argument("--head", help="Head git ref for range scanning (requires --base).")
    parser.add_argument("--diff-file", help="Path to a unified diff file to scan.")
    parser.add_argument("--metadata-json", help="Path to a JSON file containing PR/issue metadata.")
    parser.add_argument("--paths", nargs="+", help="One or more file paths to scan.")
    parser.add_argument("--json", action="store_true", help="Print verdict as formatted JSON.")
    parser.add_argument("--summary", action="store_true", help="Emit compact single-line JSON summary output.")
    parser.add_argument("--markdown", action="store_true", help="Print verdict as Markdown.")
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress verbose summary on ALLOW; emit a 1-line OK summary or full summary on violations.",
    )
    parser.add_argument(
        "--fail-on-review",
        action="store_true",
        help="Exit with code 2 on REVIEW_REQUIRED as well as BLOCK.",
    )
    parser.add_argument("--repo", default=".", help="Repository root path (default: '.').")
    return parser


def _format_summary(
    verdict_name: str,
    requires_maintainer_signoff: bool,
    requires_security_audit: bool,
    finding_count: int,
    sensitive_count: int,
) -> str:
    return (
        f"OSS Shield verdict: {verdict_name}\n"
        f"  requires_maintainer_signoff: {requires_maintainer_signoff}\n"
        f"  requires_security_audit: {requires_security_audit}\n"
        f"  findings: {finding_count}\n"
        f"  sensitive_paths: {sensitive_count}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    has_base = args.base is not None
    has_head = args.head is not None
    if has_base != has_head:
        print("Error: --base and --head must be provided together.", file=sys.stderr)
        return 1

    has_range = has_base and has_head
    has_diff = args.diff_file is not None
    has_metadata = args.metadata_json is not None
    has_paths = bool(args.paths)

    if not (has_range or has_diff or has_metadata or has_paths):
        parser.print_usage(sys.stderr)
        print(
            "Error: provide at least one scan input (--base/--head, --diff-file, --metadata-json, or --paths).",
            file=sys.stderr,
        )
        return 1

    repo_root = Path(args.repo).resolve()
    findings: list[ShieldFinding] = []
    sensitive_paths: list[str] = []

    if has_range:
        range_verdict = scan_git_range(repo_root, args.base, args.head)
        findings.extend(range_verdict.findings)
        sensitive_paths.extend(range_verdict.sensitive_paths)

    if has_diff:
        diff_path = Path(args.diff_file)
        if not diff_path.is_file():
            print(f"Error: diff file not found: {args.diff_file}", file=sys.stderr)
            return 1
        diff_text = diff_path.read_text(encoding="utf-8", errors="replace")
        diff_findings, diff_sensitive = scan_diff(diff_text)
        findings.extend(diff_findings)
        sensitive_paths.extend(diff_sensitive)

    if has_metadata:
        metadata_path = Path(args.metadata_json)
        if not metadata_path.is_file():
            print(f"Error: metadata JSON file not found: {args.metadata_json}", file=sys.stderr)
            return 1
        try:
            raw_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Error: invalid metadata JSON ({args.metadata_json}): {exc}", file=sys.stderr)
            return 1
        if not isinstance(raw_metadata, dict):
            print(f"Error: metadata JSON must be an object: {args.metadata_json}", file=sys.stderr)
            return 1
        meta_findings, meta_sensitive = scan_metadata(raw_metadata)
        findings.extend(meta_findings)
        sensitive_paths.extend(meta_sensitive)

    if has_paths:
        path_findings, path_sensitive = scan_paths(args.paths, repo_root=repo_root)
        findings.extend(path_findings)
        sensitive_paths.extend(path_sensitive)

    verdict = evaluate_verdict(findings, sensitive_paths)

    if args.summary:
        summary = {
            "verdict": verdict.verdict,
            "requires_maintainer_signoff": verdict.requires_maintainer_signoff,
            "requires_security_audit": verdict.requires_security_audit,
            "finding_count": len(verdict.findings),
            "sensitive_path_count": len(verdict.sensitive_paths),
        }
        emit_summary(summary)
    elif args.json:
        print(json.dumps(verdict.to_dict(), indent=2))
    elif args.markdown:
        print(verdict.to_markdown())
    elif args.quiet and verdict.verdict == VERDICT_ALLOW:
        print("OSS Shield: OK (0 findings, 0 sensitive paths)")
    else:
        print(
            _format_summary(
                verdict.verdict,
                verdict.requires_maintainer_signoff,
                verdict.requires_security_audit,
                len(verdict.findings),
                len(verdict.sensitive_paths),
            )
        )

    if verdict.verdict == VERDICT_BLOCK:
        return 2
    if verdict.verdict == VERDICT_REVIEW_REQUIRED and args.fail_on_review:
        return 2
    if verdict.verdict == VERDICT_ALLOW or verdict.verdict == VERDICT_REVIEW_REQUIRED:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
