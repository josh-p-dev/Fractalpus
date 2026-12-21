#!/usr/bin/env python3
"""Deterministic single-mutation check gate for Fractalpus.

Applies a literal find/replace mutation to a target file, runs a test command
before (baseline) and after (mutated), and verifies that the test suite kills
the mutation (exits non-zero). Original file bytes are always restored in a
``try/finally`` block and verified by SHA-256.

Stdlib-only. Cross-platform (Windows and POSIX).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util as _importlib_util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path` or adding non-stdlib imports."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module
_se_mod = _load_sibling_module("summary_emitter", base_dir=Path(__file__).resolve().parent)
emit_summary = _se_mod.emit_summary


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run_cmd(cmd: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        cmd,
        shell=True,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
    )


def _emit(payload: dict[str, Any], as_json: bool, summary: bool = False) -> None:
    if summary:
        summary_payload: dict[str, Any] = {
            "status": payload.get("status", "unknown"),
            "file": payload.get("file"),
            "killed": payload.get("killed"),
            "survived": payload.get("survived"),
            "restored": payload.get("restored"),
            "baseline_rc": payload.get("baseline_rc"),
            "mutated_rc": payload.get("mutated_rc"),
        }
        if payload.get("error"):
            summary_payload["error"] = payload["error"]
        if as_json:
            emit_summary(summary_payload)
            return
        file_val = (
            Path(str(summary_payload["file"])).name
            if summary_payload["file"]
            else None
        )
        parts = [
            f"[mutation_check] status={summary_payload['status']}",
            f"file={file_val}",
            f"killed={summary_payload['killed']}",
            f"survived={summary_payload['survived']}",
            f"restored={summary_payload['restored']}",
            f"baseline_rc={summary_payload['baseline_rc']}",
            f"mutated_rc={summary_payload['mutated_rc']}",
        ]
        if "error" in summary_payload:
            parts.append(f"error={summary_payload['error']}")
        print(" ".join(parts))
        return
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    status = payload.get("status", "unknown")
    print(f"[mutation_check] status={status}")
    print(
        f"  file={payload.get('file')} "
        f"killed={payload.get('killed')} survived={payload.get('survived')} "
        f"restored={payload.get('restored')}"
    )
    print(
        f"  baseline_rc={payload.get('baseline_rc')} "
        f"mutated_rc={payload.get('mutated_rc')}"
    )
    print(
        f"  sha256_before={payload.get('sha256_before')} "
        f"sha256_after={payload.get('sha256_after')}"
    )
    if payload.get("error"):
        print(f"  error={payload['error']}")
    if payload.get("message"):
        print(f"  message={payload['message']}")


def run_mutation_check(
    target_file: Path,
    find_text: str,
    replace_text: str,
    cmd: str,
    *,
    replace_all: bool = False,
    cwd: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run a single literal find/replace mutation check.

    By default, only the first occurrence of ``find_text`` is replaced.
    Set ``replace_all=True`` to replace every occurrence.

    Returns ``(exit_code, receipt_dict)``.
    """
    resolved = target_file.resolve()
    result: dict[str, Any] = {
        "file": str(resolved),
        "killed": False,
        "survived": False,
        "baseline_rc": None,
        "mutated_rc": None,
        "sha256_before": None,
        "sha256_after": None,
        "restored": False,
        "replace_all": bool(replace_all),
        "occurrences_found": 0,
        "status": "error",
    }

    if not resolved.is_file():
        result["error"] = f"Target file does not exist: {resolved}"
        return 2, result

    if not find_text:
        result["error"] = "--find must be a non-empty literal string."
        return 2, result

    original_bytes = resolved.read_bytes()
    sha_before = _sha256_bytes(original_bytes)
    result["sha256_before"] = sha_before

    try:
        original_text = original_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["error"] = f"Target file is not valid UTF-8: {exc}"
        return 2, result

    occurrences = original_text.count(find_text)
    result["occurrences_found"] = occurrences

    # 1. Verify pattern exists before running anything destructive.
    if occurrences == 0:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "pattern_not_found"
        result["error"] = "Mutation pattern (--find) not found in target file."
        return 2, result

    # 2. Run baseline test command; must exit 0.
    baseline = _run_cmd(cmd, cwd=cwd)
    result["baseline_rc"] = baseline.returncode
    if baseline.returncode != 0:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "baseline_failed"
        result["error"] = (
            f"Baseline test command failed with exit code {baseline.returncode}; "
            "aborting without mutating target file."
        )
        return 2, result

    # 3. Apply mutation and run mutated test command inside try/finally.
    if replace_all:
        mutated_text = original_text.replace(find_text, replace_text)
    else:
        mutated_text = original_text.replace(find_text, replace_text, 1)

    if mutated_text == original_text:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "no_op_mutation"
        result["error"] = "Mutation produced no change in target file."
        return 2, result

    try:
        resolved.write_bytes(mutated_text.encode("utf-8"))
        mutated = _run_cmd(cmd, cwd=cwd)
        result["mutated_rc"] = mutated.returncode
    finally:
        resolved.write_bytes(original_bytes)
        sha_after = _sha256_bytes(resolved.read_bytes())
        result["sha256_after"] = sha_after
        result["restored"] = sha_after == sha_before

    if not result["restored"]:
        result["status"] = "restore_failed"
        result["error"] = (
            "CRITICAL: Restored file SHA-256 does not match original SHA-256."
        )
        return 3, result

    if mutated.returncode != 0:
        result["killed"] = True
        result["survived"] = False
        result["status"] = "killed"
        result["message"] = (
            f"Mutation KILLED (mutated test exited {mutated.returncode})."
        )
        return 0, result

    result["killed"] = False
    result["survived"] = True
    result["status"] = "survived"
    result["message"] = (
        "ANTI-SILENT-FALLBACK FAILURE: Mutation SURVIVED "
        "(mutated test still exited 0)."
    )
    return 1, result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Apply a literal find/replace mutation (first occurrence by default), "
            "run baseline and mutated test commands, and verify the mutation is killed."
        )
    )
    parser.add_argument(
        "--file",
        required=True,
        help="Path to the target source file to mutate.",
    )
    parser.add_argument(
        "--find",
        required=True,
        dest="find_text",
        help="Literal string to find in the target file.",
    )
    parser.add_argument(
        "--replace",
        required=True,
        dest="replace_text",
        help="Literal replacement string for the mutation.",
    )
    parser.add_argument(
        "--cmd",
        required=True,
        help="Test command to run for baseline and mutated checks.",
    )
    parser.add_argument(
        "--replace-all",
        action="store_true",
        help="Replace all occurrences of --find (default: replace first occurrence only).",
    )
    parser.add_argument(
        "--cwd",
        default=None,
        help="Optional working directory for running --cmd.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON receipt.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    rc, payload = run_mutation_check(
        target_file=Path(args.file),
        find_text=args.find_text,
        replace_text=args.replace_text,
        cmd=args.cmd,
        replace_all=args.replace_all,
        cwd=Path(args.cwd) if args.cwd else None,
    )
    _emit(payload, as_json=args.as_json, summary=args.summary)
    return rc


if __name__ == "__main__":
    sys.exit(main())
