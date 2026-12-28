"""Gen-3 cellular nozzle: ``depot://verify/slice``.

Runs diff-scoped ``pytest``, ``ruff``, ``anti_theater_guard``, and
``public_hygiene`` in parallel and emits an HMAC-SHA256 signed
``do.receipt.v1`` receipt.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

NOZZLE_ID = "depot://verify/slice"
NOZZLE_CLI_NAME = "verify-slice"
NOZZLE_SUMMARY = (
    "Run diff-scoped pytest, ruff, anti_theater_guard, and public_hygiene "
    "in parallel with HMAC-signed do.receipt.v1 output."
)

_FALLBACK_HMAC_KEY = "fractalpus-constitution-local-hmac-key"
_GENERIC_STEMS = frozenset(
    {
        "__init__",
        "__main__",
        "base",
        "cli",
        "common",
        "config",
        "constants",
        "core",
        "helpers",
        "main",
        "models",
        "types",
        "utils",
    }
)
_FAIL_LINE_LIMIT = 40
_UNTRACKED_SUFFIXES = (".py", ".json")
_PYTEST_NOISE_RE = re.compile(r"^\s*(?:[.\s]+(?:\[\s*\d+%\])?|\d+\s+passed.*|collected\s+\d+\s+item.*)\s*$")
_PYTEST_FAIL_HINT_RE = re.compile(
    r"(?:^FAILED\s|^ERROR\s|^E\s+|AssertionError|Error:|Exception:|ModuleNotFoundError|ImportError|SyntaxError|Traceback|={3,}\s+(?:FAILURES|ERRORS)\s+={3,})"
)


def _normalize_rel_path(raw: str, root: Path) -> str | None:
    text = raw.strip()
    if not text:
        return None
    if text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    text = text.replace("\\", "/")
    path = Path(text)
    if path.is_absolute():
        try:
            rel = path.resolve().relative_to(root.resolve())
            return rel.as_posix()
        except ValueError:
            return None
    while text.startswith("./"):
        text = text[2:]
    return text or None


def _run_cmd(cmd: Sequence[str], *, cwd: Path, timeout: int = 180) -> tuple[int, str, str, float]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return proc.returncode, proc.stdout or "", proc.stderr or "", elapsed_ms
    except (OSError, subprocess.SubprocessError) as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return 2, "", str(exc), elapsed_ms


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _fallback_hmac_key(secret_key: str | None = None) -> str:
    if isinstance(secret_key, str) and secret_key.strip():
        return secret_key
    return (
        os.environ.get("FRACTALPUS_CONSTITUTION_HMAC_KEY", "").strip()
        or os.environ.get("SMARTSCRIPT_DEPOT_HMAC_KEY", "").strip()
        or _FALLBACK_HMAC_KEY
    )


def _sign_receipt_payload(receipt: Mapping[str, Any], secret_key: str | None = None) -> dict[str, Any]:
    unsigned = {k: v for k, v in receipt.items() if k != "signature"}
    try:
        from fractalpus.smartscripts.constitution_kernel import (
            _resolve_hmac_key,
            sign_receipt,
        )

        key = _resolve_hmac_key(secret_key)
        return sign_receipt(unsigned, key)
    except ImportError:
        key = _fallback_hmac_key(secret_key)
        sig = hmac.new(key.encode("utf-8"), _canonical_json_bytes(unsigned), hashlib.sha256).hexdigest()
        return {**unsigned, "signature": sig}


def verify_receipt_signature(receipt: dict[str, Any], secret_key: str | None = None) -> bool:
    """Verify the HMAC-SHA256 signature on a ``do.receipt.v1`` receipt."""
    if not isinstance(receipt, Mapping):
        return False
    sig = receipt.get("signature")
    if not isinstance(sig, str) or not sig.strip():
        return False
    try:
        from fractalpus.smartscripts.constitution_kernel import (
            _resolve_hmac_key,
            verify_receipt,
        )

        key = _resolve_hmac_key(secret_key)
        return bool(verify_receipt(receipt, key))
    except ImportError:
        key = _fallback_hmac_key(secret_key)
        unsigned = {k: v for k, v in receipt.items() if k != "signature"}
        expected = hmac.new(key.encode("utf-8"), _canonical_json_bytes(unsigned), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)


def discover_changed_files(
    repo_root: Path | str = ".",
    files: Sequence[str] | None = None,
    base_ref: str | None = None,
) -> list[str]:
    """Return sorted unique existing repo-relative forward-slash paths for the slice."""
    root = Path(repo_root).resolve()
    candidates: set[str] = set()

    if files:
        for raw in files:
            norm = _normalize_rel_path(str(raw), root)
            if norm and (root / norm).is_file():
                candidates.add(norm)
        return sorted(candidates)

    diff_cmd = ["git", "diff", "--name-only"]
    if base_ref:
        diff_cmd.append(base_ref)
    rc, out, _err, _ms = _run_cmd(diff_cmd, cwd=root, timeout=30)
    if rc == 0:
        for line in out.splitlines():
            norm = _normalize_rel_path(line, root)
            if norm and (root / norm).is_file():
                candidates.add(norm)

    rc, out, _err, _ms = _run_cmd(["git", "diff", "--cached", "--name-only"], cwd=root, timeout=30)
    if rc == 0:
        for line in out.splitlines():
            norm = _normalize_rel_path(line, root)
            if norm and (root / norm).is_file():
                candidates.add(norm)

    rc, out, _err, _ms = _run_cmd(["git", "status", "--porcelain"], cwd=root, timeout=30)
    if rc == 0:
        for line in out.splitlines():
            if not line.startswith("?? "):
                continue
            raw_path = line[3:].strip()
            norm = _normalize_rel_path(raw_path, root)
            if norm and norm.endswith(_UNTRACKED_SUFFIXES) and (root / norm).is_file():
                candidates.add(norm)

    return sorted(candidates)


def _build_module_patterns(changed_py_outside_tests: Sequence[str]) -> tuple[set[str], list[re.Pattern[str]]]:
    match_stems: set[str] = set()
    ref_patterns: list[re.Pattern[str]] = []

    for rel in changed_py_outside_tests:
        p = Path(rel)
        stem = p.stem
        if stem.lower() not in _GENERIC_STEMS and len(stem) >= 3:
            match_stems.add(stem.lower())

        parts = list(p.with_suffix("").parts)
        if not parts:
            continue
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if not parts:
            continue

        dotted_mod = ".".join(parts)
        ref_patterns.append(
            re.compile(rf"\b(?:from|import)\s+{re.escape(dotted_mod)}(?![A-Za-z0-9_])")
        )
        if len(parts) >= 2 and stem.lower() not in _GENERIC_STEMS:
            pkg_stem = f"{parts[-2]}.{parts[-1]}"
            ref_patterns.append(re.compile(rf"(?<![A-Za-z0-9_]){re.escape(pkg_stem)}(?![A-Za-z0-9_])"))

    return match_stems, ref_patterns


def map_affected_tests(changed_files: Sequence[str], repo_root: Path | str = ".") -> list[str]:
    """Map changed source and test files to impacted ``tests/**/test_*.py`` paths."""
    root = Path(repo_root).resolve()
    affected: set[str] = set()
    source_py: list[str] = []

    for raw in changed_files:
        norm = _normalize_rel_path(str(raw), root)
        if not norm:
            continue
        p = Path(norm)
        if p.parts and p.parts[0] == "tests" and p.name.startswith("test_") and p.suffix == ".py":
            if (root / norm).is_file():
                affected.add(norm)
        elif p.suffix == ".py":
            source_py.append(norm)

    if not source_py:
        return sorted(affected)

    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return sorted(affected)

    match_stems, ref_patterns = _build_module_patterns(source_py)
    for test_path in sorted(tests_dir.rglob("test_*.py")):
        rel_test = test_path.relative_to(root).as_posix()
        if rel_test in affected:
            continue
        test_stem_lower = test_path.stem.lower()
        if any(stem in test_stem_lower for stem in match_stems):
            affected.add(rel_test)
            continue
        try:
            content = test_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(pat.search(content) for pat in ref_patterns):
            affected.add(rel_test)

    return sorted(affected)


def _distill_pytest_lines(stdout: str, stderr: str) -> list[str]:
    lines: list[str] = []
    for raw in (stdout + "\n" + stderr).splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if _PYTEST_NOISE_RE.match(line):
            continue
        if _PYTEST_FAIL_HINT_RE.search(line):
            lines.append(line[:240])
            if len(lines) >= _FAIL_LINE_LIMIT:
                break
    if not lines:
        fallback = [ln.rstrip()[:240] for ln in (stderr + "\n" + stdout).splitlines() if ln.strip()]
        lines = fallback[-min(len(fallback), _FAIL_LINE_LIMIT) :]
    return lines


def _distill_generic_lines(stdout: str, stderr: str) -> list[str]:
    lines = [ln.rstrip()[:240] for ln in (stdout + "\n" + stderr).splitlines() if ln.strip()]
    return lines[:_FAIL_LINE_LIMIT]


def _run_pytest_gate(root: Path, mapped_tests: Sequence[str], *, skip: bool) -> dict[str, Any]:
    if skip:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped", "failing_lines": []}
    if not mapped_tests:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped_no_tests", "failing_lines": []}

    cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short", *mapped_tests]
    rc, stdout, stderr, elapsed_ms = _run_cmd(cmd, cwd=root)
    if rc == 0:
        return {"exit_code": 0, "elapsed_ms": elapsed_ms, "status": "ok", "failing_lines": []}
    status = "failed" if rc == 1 else "error"
    return {
        "exit_code": rc,
        "elapsed_ms": elapsed_ms,
        "status": status,
        "failing_lines": _distill_pytest_lines(stdout, stderr),
    }


def _run_ruff_gate(root: Path, changed_files: Sequence[str], *, skip: bool) -> dict[str, Any]:
    if skip:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped", "failing_lines": []}
    changed_py = [f for f in changed_files if f.endswith(".py")]
    if not changed_py:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped_no_py", "failing_lines": []}

    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        cmd = [ruff_bin, "check", *changed_py]
    else:
        cmd = [sys.executable, "-m", "ruff", "check", *changed_py]

    rc, stdout, stderr, elapsed_ms = _run_cmd(cmd, cwd=root)
    if rc == 0:
        return {"exit_code": 0, "elapsed_ms": elapsed_ms, "status": "ok", "failing_lines": []}
    status = "failed" if rc == 1 else "error"
    return {
        "exit_code": rc,
        "elapsed_ms": elapsed_ms,
        "status": status,
        "failing_lines": _distill_generic_lines(stdout, stderr),
    }


def _locate_guard_script(root: Path) -> Path | None:
    candidate = root / "scripts" / "anti_theater_guard.py"
    if candidate.is_file():
        return candidate
    fallback = Path(__file__).resolve().parents[3] / "scripts" / "anti_theater_guard.py"
    if fallback.is_file():
        return fallback
    return None


def _run_anti_theater_gate(
    root: Path,
    changed_files: Sequence[str],
    *,
    base_ref: str | None,
    skip: bool,
) -> dict[str, Any]:
    if skip:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped", "failing_lines": []}
    changed_py = [f for f in changed_files if f.endswith(".py")]
    if not changed_py:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped_no_py", "failing_lines": []}
    guard_script = _locate_guard_script(root)
    if guard_script is None:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped_no_guard", "failing_lines": []}

    cmd = [
        sys.executable,
        "-B",
        str(guard_script),
        "--repo-root",
        str(root),
        "--format",
        "json",
        "--skip-organ-wiring",
        "--files",
        *changed_py,
    ]
    if base_ref:
        cmd.extend(["--diff-base", base_ref])

    rc, stdout, stderr, elapsed_ms = _run_cmd(cmd, cwd=root)
    changed_set = {f.replace("\\", "/") for f in changed_files}

    try:
        report = json.loads(stdout) if stdout.strip() else {}
    except json.JSONDecodeError:
        if rc != 0:
            return {
                "exit_code": rc,
                "elapsed_ms": elapsed_ms,
                "status": "error",
                "failing_lines": _distill_generic_lines(stdout, stderr),
            }
        return {
            "exit_code": 2,
            "elapsed_ms": elapsed_ms,
            "status": "error",
            "failing_lines": ["anti_theater_guard returned invalid JSON"],
        }

    if not isinstance(report, Mapping):
        return {
            "exit_code": 2,
            "elapsed_ms": elapsed_ms,
            "status": "error",
            "failing_lines": ["anti_theater_guard JSON root was not an object"],
        }

    failing_lines: list[str] = []
    for finding in report.get("findings") or []:
        if not isinstance(finding, Mapping):
            continue
        file_norm = _normalize_rel_path(str(finding.get("file", "")), root) or ""
        if file_norm in changed_set:
            line_no = finding.get("line", 0)
            rule = finding.get("rule", "finding")
            msg = str(finding.get("message", "")).strip()
            failing_lines.append(f"{file_norm}:{line_no}: [{rule}] {msg}"[:240])

    for err in report.get("parse_errors") or []:
        if not isinstance(err, Mapping):
            continue
        file_norm = _normalize_rel_path(str(err.get("file", "")), root) or ""
        if file_norm in changed_set:
            msg = str(err.get("error", err.get("message", "parse error"))).strip()
            failing_lines.append(f"{file_norm}: [parse_error] {msg}"[:240])

    if failing_lines:
        return {
            "exit_code": 1,
            "elapsed_ms": elapsed_ms,
            "status": "failed",
            "failing_lines": failing_lines[:_FAIL_LINE_LIMIT],
        }
    if rc != 0:
        return {
            "exit_code": rc,
            "elapsed_ms": elapsed_ms,
            "status": "error",
            "failing_lines": _distill_generic_lines("", stderr) or [f"anti_theater_guard exited {rc}"],
        }
    return {"exit_code": 0, "elapsed_ms": elapsed_ms, "status": "ok", "failing_lines": []}


def _locate_hygiene_script(root: Path) -> Path | None:
    candidate = root / "scripts" / "check_public_hygiene.py"
    if candidate.is_file():
        return candidate
    fallback = Path(__file__).resolve().parents[3] / "scripts" / "check_public_hygiene.py"
    if fallback.is_file():
        return fallback
    return None


def _run_public_hygiene_gate(
    root: Path,
    changed_files: Sequence[str],
    *,
    skip: bool,
) -> dict[str, Any]:
    if skip:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped", "failing_lines": []}
    if not changed_files:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped_no_files", "failing_lines": []}
    hygiene_script = _locate_hygiene_script(root)
    if hygiene_script is None:
        return {"exit_code": 0, "elapsed_ms": 0.0, "status": "skipped_no_script", "failing_lines": []}

    cmd = [
        sys.executable,
        "-B",
        str(hygiene_script),
        "--repo",
        str(root),
        "--json",
        "--files",
        *changed_files,
    ]
    rc, stdout, stderr, elapsed_ms = _run_cmd(cmd, cwd=root)

    try:
        report = json.loads(stdout) if stdout.strip() else {}
    except json.JSONDecodeError:
        if rc != 0:
            return {
                "exit_code": rc,
                "elapsed_ms": elapsed_ms,
                "status": "error",
                "failing_lines": _distill_generic_lines(stdout, stderr),
            }
        return {
            "exit_code": 2,
            "elapsed_ms": elapsed_ms,
            "status": "error",
            "failing_lines": ["check_public_hygiene returned invalid JSON"],
        }

    if not isinstance(report, Mapping):
        return {
            "exit_code": 2,
            "elapsed_ms": elapsed_ms,
            "status": "error",
            "failing_lines": ["check_public_hygiene JSON root was not an object"],
        }

    failing_lines: list[str] = []
    for finding in report.get("findings") or []:
        if not isinstance(finding, Mapping):
            continue
        if finding.get("severity") == "warning":
            continue
        raw_path = str(finding.get("path", "")).strip()
        path = _normalize_rel_path(raw_path, root) or raw_path
        line_no = finding.get("line") if finding.get("line") is not None else 0
        kind = finding.get("kind", "hygiene")
        rule = finding.get("rule", "finding")
        msg = str(finding.get("message", "")).strip()
        failing_lines.append(f"{path}:{line_no}: [{kind}:{rule}] {msg}"[:240])
        if len(failing_lines) >= _FAIL_LINE_LIMIT:
            break

    if failing_lines:
        return {
            "exit_code": 1,
            "elapsed_ms": elapsed_ms,
            "status": "failed",
            "failing_lines": failing_lines,
        }
    if rc != 0:
        return {
            "exit_code": rc,
            "elapsed_ms": elapsed_ms,
            "status": "error",
            "failing_lines": _distill_generic_lines("", stderr) or [f"check_public_hygiene exited {rc}"],
        }
    return {"exit_code": 0, "elapsed_ms": elapsed_ms, "status": "ok", "failing_lines": []}


def run_verify_slice(
    repo_root: Path | str = ".",
    *,
    files: Sequence[str] | None = None,
    base_ref: str | None = None,
    skip_pytest: bool = False,
    skip_ruff: bool = False,
    skip_anti_theater: bool = False,
    skip_public_hygiene: bool = False,
    secret_key: str | None = None,
) -> dict[str, Any]:
    """Run diff-scoped pytest, ruff, anti_theater_guard, and public_hygiene in parallel."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    changed_files = discover_changed_files(root, files=files, base_ref=base_ref)
    mapped_tests = map_affected_tests(changed_files, root)

    with ThreadPoolExecutor() as executor:
        fut_pytest = executor.submit(_run_pytest_gate, root, mapped_tests, skip=skip_pytest)
        fut_ruff = executor.submit(_run_ruff_gate, root, changed_files, skip=skip_ruff)
        fut_guard = executor.submit(
            _run_anti_theater_gate,
            root,
            changed_files,
            base_ref=base_ref,
            skip=skip_anti_theater,
        )
        fut_hygiene = executor.submit(
            _run_public_hygiene_gate,
            root,
            changed_files,
            skip=skip_public_hygiene,
        )
        checks = {
            "pytest": fut_pytest.result(),
            "ruff": fut_ruff.result(),
            "anti_theater": fut_guard.result(),
            "public_hygiene": fut_hygiene.result(),
        }

    statuses = {check["status"] for check in checks.values()}
    if "error" in statuses:
        overall_status = "error"
    elif "failed" in statuses or any(int(check["exit_code"]) != 0 for check in checks.values()):
        overall_status = "failed"
    else:
        overall_status = "ok"

    receipt: dict[str, Any] = {
        "schema_version": "do.receipt.v1",
        "nozzle_id": NOZZLE_ID,
        "status": overall_status,
        "provenance": "live_execution",
        "changed_files": changed_files,
        "mapped_tests": mapped_tests,
        "tests_discovered": len(mapped_tests),
        "checks": checks,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }
    return _sign_receipt_payload(receipt, secret_key=secret_key)


def _format_human_summary(receipt: Mapping[str, Any]) -> str:
    lines = [
        f"verify-slice: status={receipt['status']} "
        f"changed={len(receipt['changed_files'])} "
        f"tests={receipt['tests_discovered']} "
        f"elapsed_ms={receipt['elapsed_ms']}"
    ]
    checks = receipt.get("checks") or {}
    for name in ("pytest", "ruff", "anti_theater", "public_hygiene"):
        check = checks.get(name) or {}
        lines.append(
            f"  - {name}: status={check.get('status')} "
            f"exit_code={check.get('exit_code')} "
            f"elapsed_ms={check.get('elapsed_ms')}"
        )
        for fail_line in check.get("failing_lines") or []:
            lines.append(f"      {fail_line}")
    return "\n".join(lines)


def handle_cli(args: argparse.Namespace) -> int:
    """Execute the ``verify-slice`` nozzle from parsed CLI arguments."""
    receipt = run_verify_slice(
        repo_root=args.repo_root,
        files=args.files,
        base_ref=args.base_ref,
        skip_pytest=bool(args.skip_pytest),
        skip_ruff=bool(args.skip_ruff),
        skip_anti_theater=bool(args.skip_anti_theater),
        skip_public_hygiene=bool(args.skip_public_hygiene),
    )
    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(_format_human_summary(receipt))

    status = receipt.get("status")
    if status == "ok":
        return 0
    if status == "failed":
        return 1
    return 2


def register_subparser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    """Register the ``verify-slice`` subcommand on an argparse subparsers action."""
    parser = subparsers.add_parser(NOZZLE_CLI_NAME, help=NOZZLE_SUMMARY)
    parser.add_argument("--files", nargs="*", default=None, help="Explicit changed file paths to verify.")
    parser.add_argument("--base-ref", default=None, help="Optional git ref for diff-scoped verification.")
    parser.add_argument("--repo-root", default=".", help="Repository root path.")
    parser.add_argument("--skip-pytest", action="store_true", help="Skip the pytest gate.")
    parser.add_argument("--skip-ruff", action="store_true", help="Skip the ruff gate.")
    parser.add_argument("--skip-anti-theater", action="store_true", help="Skip the anti_theater_guard gate.")
    parser.add_argument("--skip-public-hygiene", action="store_true", help="Skip the public_hygiene gate.")
    parser.add_argument("--json", action="store_true", help="Print the signed do.receipt.v1 JSON receipt.")
    parser.set_defaults(nozzle_handler=handle_cli)
    return parser


__all__ = [
    "NOZZLE_CLI_NAME",
    "NOZZLE_ID",
    "NOZZLE_SUMMARY",
    "discover_changed_files",
    "handle_cli",
    "map_affected_tests",
    "register_subparser",
    "run_verify_slice",
    "verify_receipt_signature",
]
