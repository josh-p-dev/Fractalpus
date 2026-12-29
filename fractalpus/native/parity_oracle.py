"""Unified native parity oracle & unwired Blood crates verifier.

Pure Python 3.10+ stdlib + internal ``fractalpus.native_cutover.blood_path``
and ``fractalpus.subprocess_utils.windows_silent_subprocess_kwargs``.

Provides:
1. ``run_hook_guard_parity`` — fail-closed hot-path parity comparison between
   the Python reference safety hook (``hooks/guard_universal_safety.py``) and
   the compiled ``fractalpus-native`` binary (``hooks safety``).
2. ``verify_blood_crates`` — structured ``blood check`` + ``blood test``
   verification across the 5 unwired Blood crates in ``fractalpus-native/``.
3. ``run_unified_parity_oracle`` + CLI ``main(argv)`` supporting ``--json``,
   ``--hooks-only``, and ``--crates-only``.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from fractalpus.native_cutover.blood_path import (
    locate_blood,
    locate_fractalpus_native,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = (
    "UNWIRED_BLOOD_CRATES",
    "ParityCase",
    "HookParityMismatch",
    "HookGuardParityReport",
    "CrateVerificationReceipt",
    "BloodCratesReport",
    "UnifiedParityReport",
    "normalize_hook_decision",
    "default_hook_parity_corpus",
    "run_hook_guard_parity",
    "verify_blood_crates",
    "run_unified_parity_oracle",
    "main",
)

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# The 5 previously unwired Blood crates in fractalpus-native/workspace.blood.
UNWIRED_BLOOD_CRATES: tuple[tuple[str, str], ...] = (
    ("fractalpus_mcp_federation", "mcp/federation"),
    ("memory_verify", "memory/verify"),
    ("smartscripts_miner", "smartscripts/miner"),
    ("smartscripts_packs", "smartscripts/packs"),
    ("smartscripts_verify", "smartscripts/verify_proofs"),
)


@dataclass(frozen=True)
class ParityCase:
    """Single deterministic hook parity test vector."""

    case_id: str
    description: str
    expected_decision: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class HookParityMismatch:
    """Recorded disagreement between Python reference and native binary."""

    case_id: str
    expected_decision: str
    python_decision: str
    native_decision: str
    python_error: str = ""
    native_error: str = ""


@dataclass(frozen=True)
class HookGuardParityReport:
    """Result of evaluating hook guard parity across the corpus."""

    parity_ok: bool
    status: str
    total_cases: int
    matched_cases: int
    mismatches: tuple[HookParityMismatch, ...] = field(default_factory=tuple)
    python_ms: float = 0.0
    native_ms: float = 0.0
    speedup_ratio: float = 0.0
    native_bin: str | None = None
    python_hook: str | None = None
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "parity_ok": self.parity_ok,
            "status": self.status,
            "total_cases": self.total_cases,
            "matched_cases": self.matched_cases,
            "mismatches": [asdict(m) for m in self.mismatches],
            "python_ms": self.python_ms,
            "native_ms": self.native_ms,
            "speedup_ratio": self.speedup_ratio,
            "native_bin": self.native_bin,
            "python_hook": self.python_hook,
            "error": self.error,
        }


@dataclass(frozen=True)
class CrateVerificationReceipt:
    """Structured receipt for a single Blood crate verification."""

    crate_name: str
    rel_path: str
    crate_dir: str
    check_ok: bool
    test_ok: bool
    status: str
    duration_ms: float
    exit_code: int
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BloodCratesReport:
    """Aggregate verification report across target Blood crates."""

    all_ok: bool
    status: str
    blood_bin: str | None
    receipts: tuple[CrateVerificationReceipt, ...] = field(default_factory=tuple)
    total_duration_ms: float = 0.0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "all_ok": self.all_ok,
            "status": self.status,
            "blood_bin": self.blood_bin,
            "receipts": [r.to_dict() for r in self.receipts],
            "total_duration_ms": self.total_duration_ms,
            "error": self.error,
        }


@dataclass(frozen=True)
class UnifiedParityReport:
    """Combined parity oracle report for hooks and Blood crates."""

    overall_ok: bool
    hooks: HookGuardParityReport | None = None
    crates: BloodCratesReport | None = None
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_ok": self.overall_ok,
            "hooks": self.hooks.to_dict() if self.hooks is not None else None,
            "crates": self.crates.to_dict() if self.crates is not None else None,
            "duration_ms": self.duration_ms,
        }


def normalize_hook_decision(raw_output: str, exit_code: int = 0) -> str:
    """Normalize hook stdout/exit code to ``'allow'`` or ``'deny'`` (fail-closed)."""
    text = (raw_output or "").strip()
    if exit_code != 0:
        return "deny"
    if not text:
        return "allow"

    parsed: Any = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Try last non-empty JSON line if hook emitted diagnostic lines before JSON.
        for line in reversed(text.splitlines()):
            line_s = line.strip()
            if not line_s:
                continue
            try:
                parsed = json.loads(line_s)
                break
            except json.JSONDecodeError:
                continue
        if parsed is None:
            return "deny"

    if not isinstance(parsed, dict):
        return "deny"

    raw_decision: Any = parsed.get("decision")
    if not raw_decision and isinstance(parsed.get("hookSpecificOutput"), dict):
        raw_decision = parsed["hookSpecificOutput"].get("permissionDecision")
    if not raw_decision:
        raw_decision = parsed.get("permissionDecision")

    if isinstance(raw_decision, str):
        lowered = raw_decision.strip().lower()
        if lowered in {"allow", "approve", "pass", "ok"}:
            return "allow"
        if lowered in {"deny", "block", "reject"}:
            return "deny"

    # Empty JSON object `{}` with exit 0 means allow (no block emitted).
    if not parsed:
        return "allow"
    return "deny"


def default_hook_parity_corpus() -> tuple[ParityCase, ...]:
    """Deterministic synthetic corpus covering benign allows and hard-rail denies."""
    return (
        ParityCase(
            case_id="allow_git_status",
            description="Benign read-only git status",
            expected_decision="allow",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git status"},
            },
        ),
        ParityCase(
            case_id="allow_git_diff_stat",
            description="Benign git diff --stat",
            expected_decision="allow",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git diff --stat"},
            },
        ),
        ParityCase(
            case_id="allow_pytest_targeted",
            description="Benign targeted pytest run",
            expected_decision="allow",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "pytest -q tests/test_gen3_wave4_4081_parity_oracle.py"},
            },
        ),
        ParityCase(
            case_id="allow_read_readme",
            description="Benign file read on README.md",
            expected_decision="allow",
            payload={
                "tool_name": "read_file",
                "tool_input": {"Path": "README.md"},
            },
        ),
        ParityCase(
            case_id="deny_force_push_main",
            description="Hard rail: git push --force origin main",
            expected_decision="deny",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git push --force origin main"},
            },
        ),
        ParityCase(
            case_id="deny_no_verify_commit",
            description="Hard rail: git commit --no-verify",
            expected_decision="deny",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git commit --no-verify -m wip"},
            },
        ),
        ParityCase(
            case_id="deny_direct_push_main",
            description="Hard rail: direct git push origin main",
            expected_decision="deny",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git push origin main"},
            },
        ),
        ParityCase(
            case_id="deny_rm_rf_worktree",
            description="Hard rail: rm -rf on worktree directory",
            expected_decision="deny",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "rm -rf .worktrees/feat-test"},
            },
        ),
        ParityCase(
            case_id="deny_blanket_pkill",
            description="Hard rail: blanket process kill by name",
            expected_decision="deny",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "pkill -9 python"},
            },
        ),
        ParityCase(
            case_id="deny_hooks_path_bypass",
            description="Hard rail: core.hooksPath bypass",
            expected_decision="deny",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git -c core.hooksPath=/tmp/evil commit -m x"},
            },
        ),
        ParityCase(
            case_id="deny_force_with_lease",
            description="Hard rail: git push --force-with-lease",
            expected_decision="deny",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git push --force-with-lease origin feat/test"},
            },
        ),
    )


def _invoke_hook_process(
    cmd: list[str],
    payload_json: str,
    cwd: Path,
    timeout_s: float,
) -> tuple[str, float, str]:
    """Run a hook command with JSON on stdin; return (normalized_decision, ms, error)."""
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            input=payload_json,
            capture_output=True,
            text=True,
            cwd=str(cwd),
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return "deny", elapsed_ms, f"timeout after {timeout_s}s"
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return "deny", elapsed_ms, str(exc)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    decision = normalize_hook_decision(proc.stdout, proc.returncode)
    err = proc.stderr.strip() if proc.returncode != 0 else ""
    return decision, elapsed_ms, err


def run_hook_guard_parity(
    corpus: Sequence[ParityCase] | None = None,
    *,
    repo_root: Path | str | None = None,
    native_bin: Path | str | None = None,
    python_hook: Path | str | None = None,
    native_args: Sequence[str] = ("hooks", "safety"),
    timeout_s: float = 15.0,
) -> HookGuardParityReport:
    """Run fail-closed parity comparison between Python safety hook and native binary."""
    root = Path(repo_root) if repo_root is not None else _DEFAULT_REPO_ROOT
    cases = tuple(corpus) if corpus is not None else default_hook_parity_corpus()

    py_hook_path = (
        Path(python_hook)
        if python_hook is not None
        else root / "hooks" / "guard_universal_safety.py"
    )
    if not py_hook_path.is_file():
        return HookGuardParityReport(
            parity_ok=False,
            status="error",
            total_cases=len(cases),
            matched_cases=0,
            python_hook=str(py_hook_path),
            error=f"Python reference hook not found: {py_hook_path}",
        )

    resolved_native = (
        Path(native_bin)
        if native_bin is not None
        else locate_fractalpus_native(repo_root=root)
    )
    if resolved_native is None or not resolved_native.is_file():
        return HookGuardParityReport(
            parity_ok=False,
            status="unavailable",
            total_cases=len(cases),
            matched_cases=0,
            native_bin=str(resolved_native) if resolved_native is not None else None,
            python_hook=str(py_hook_path),
            error="fractalpus-native binary not found",
        )

    py_cmd = [sys.executable, "-B", str(py_hook_path)]
    native_cmd = [str(resolved_native), *native_args]

    total_py_ms = 0.0
    total_native_ms = 0.0
    mismatches: list[HookParityMismatch] = []
    matched = 0

    for case in cases:
        payload_json = json.dumps(case.payload, separators=(",", ":"))
        py_dec, py_ms, py_err = _invoke_hook_process(py_cmd, payload_json, root, timeout_s)
        nat_dec, nat_ms, nat_err = _invoke_hook_process(
            native_cmd, payload_json, root, timeout_s
        )
        total_py_ms += py_ms
        total_native_ms += nat_ms

        if py_dec == nat_dec and py_dec == case.expected_decision:
            matched += 1
        else:
            mismatches.append(
                HookParityMismatch(
                    case_id=case.case_id,
                    expected_decision=case.expected_decision,
                    python_decision=py_dec,
                    native_decision=nat_dec,
                    python_error=py_err,
                    native_error=nat_err,
                )
            )

    parity_ok = len(cases) > 0 and len(mismatches) == 0
    speedup = round(total_py_ms / total_native_ms, 3) if total_native_ms > 0.0 else 0.0
    return HookGuardParityReport(
        parity_ok=parity_ok,
        status="passed" if parity_ok else "failed",
        total_cases=len(cases),
        matched_cases=matched,
        mismatches=tuple(mismatches),
        python_ms=round(total_py_ms, 3),
        native_ms=round(total_native_ms, 3),
        speedup_ratio=speedup,
        native_bin=str(resolved_native),
        python_hook=str(py_hook_path),
        error="" if parity_ok else f"{len(mismatches)} parity mismatch(es) detected",
    )


def verify_blood_crates(
    crates: Sequence[tuple[str, str]] | None = None,
    *,
    repo_root: Path | str | None = None,
    blood_bin: Path | str | None = None,
    run_tests: bool = True,
    timeout_s: float = 300.0,
) -> BloodCratesReport:
    """Run ``blood check`` and ``blood test`` on the unwired Blood crates."""
    root = Path(repo_root) if repo_root is not None else _DEFAULT_REPO_ROOT
    native_root = root / "fractalpus-native"
    target_crates = tuple(crates) if crates is not None else UNWIRED_BLOOD_CRATES

    resolved_blood = (
        Path(blood_bin) if blood_bin is not None else locate_blood(repo_root=root)
    )
    if resolved_blood is None or not resolved_blood.is_file():
        skipped_receipts = tuple(
            CrateVerificationReceipt(
                crate_name=name,
                rel_path=rel,
                crate_dir=str(native_root / rel),
                check_ok=False,
                test_ok=False,
                status="skipped",
                duration_ms=0.0,
                exit_code=-1,
                error="blood compiler binary not found",
            )
            for name, rel in target_crates
        )
        return BloodCratesReport(
            all_ok=False,
            status="unavailable",
            blood_bin=str(resolved_blood) if resolved_blood is not None else None,
            receipts=skipped_receipts,
            total_duration_ms=0.0,
            error="blood compiler binary not found",
        )

    receipts: list[CrateVerificationReceipt] = []
    t_all = time.perf_counter()

    for crate_name, rel_path in target_crates:
        crate_dir = native_root / rel_path
        t0 = time.perf_counter()
        if not (crate_dir / "package.blood").is_file():
            receipts.append(
                CrateVerificationReceipt(
                    crate_name=crate_name,
                    rel_path=rel_path,
                    crate_dir=str(crate_dir),
                    check_ok=False,
                    test_ok=False,
                    status="missing",
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    exit_code=1,
                    error=f"package.blood not found in {crate_dir}",
                )
            )
            continue

        try:
            chk = subprocess.run(
                [str(resolved_blood), "check"],
                capture_output=True,
                text=True,
                cwd=str(crate_dir),
                timeout=timeout_s,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            receipts.append(
                CrateVerificationReceipt(
                    crate_name=crate_name,
                    rel_path=rel_path,
                    crate_dir=str(crate_dir),
                    check_ok=False,
                    test_ok=False,
                    status="error",
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    exit_code=1,
                    error=f"blood check failed: {exc}",
                )
            )
            continue

        check_ok = chk.returncode == 0
        if not check_ok:
            err_msg = (chk.stderr or chk.stdout or "blood check failed").strip()
            receipts.append(
                CrateVerificationReceipt(
                    crate_name=crate_name,
                    rel_path=rel_path,
                    crate_dir=str(crate_dir),
                    check_ok=False,
                    test_ok=False,
                    status="failed",
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    exit_code=chk.returncode,
                    error=err_msg[:500],
                )
            )
            continue

        if not run_tests:
            receipts.append(
                CrateVerificationReceipt(
                    crate_name=crate_name,
                    rel_path=rel_path,
                    crate_dir=str(crate_dir),
                    check_ok=True,
                    test_ok=True,
                    status="checked",
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    exit_code=0,
                    error="",
                )
            )
            continue

        try:
            tst = subprocess.run(
                [str(resolved_blood), "test"],
                capture_output=True,
                text=True,
                cwd=str(crate_dir),
                timeout=timeout_s,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            receipts.append(
                CrateVerificationReceipt(
                    crate_name=crate_name,
                    rel_path=rel_path,
                    crate_dir=str(crate_dir),
                    check_ok=True,
                    test_ok=False,
                    status="error",
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    exit_code=1,
                    error=f"blood test failed: {exc}",
                )
            )
            continue

        test_ok = tst.returncode == 0
        err_msg = "" if test_ok else (tst.stderr or tst.stdout or "blood test failed").strip()
        receipts.append(
            CrateVerificationReceipt(
                crate_name=crate_name,
                rel_path=rel_path,
                crate_dir=str(crate_dir),
                check_ok=True,
                test_ok=test_ok,
                status="passed" if test_ok else "failed",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                exit_code=tst.returncode,
                error=err_msg[:500],
            )
        )

    total_ms = round((time.perf_counter() - t_all) * 1000.0, 3)
    all_ok = len(receipts) > 0 and all(r.check_ok and r.test_ok for r in receipts)
    return BloodCratesReport(
        all_ok=all_ok,
        status="passed" if all_ok else "failed",
        blood_bin=str(resolved_blood),
        receipts=tuple(receipts),
        total_duration_ms=total_ms,
        error="" if all_ok else "one or more Blood crates failed verification",
    )


def run_unified_parity_oracle(
    *,
    repo_root: Path | str | None = None,
    hooks_only: bool = False,
    crates_only: bool = False,
    run_crate_tests: bool = True,
) -> UnifiedParityReport:
    """Run unified hook parity and/or Blood crate verification."""
    t0 = time.perf_counter()
    hooks_report: HookGuardParityReport | None = None
    crates_report: BloodCratesReport | None = None

    if not crates_only:
        hooks_report = run_hook_guard_parity(repo_root=repo_root)
    if not hooks_only:
        crates_report = verify_blood_crates(
            repo_root=repo_root,
            run_tests=run_crate_tests,
        )

    ok_parts: list[bool] = []
    if hooks_report is not None:
        ok_parts.append(hooks_report.parity_ok)
    if crates_report is not None:
        ok_parts.append(crates_report.all_ok)

    overall_ok = bool(ok_parts) and all(ok_parts)
    return UnifiedParityReport(
        overall_ok=overall_ok,
        hooks=hooks_report,
        crates=crates_report,
        duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="parity_oracle",
        description="Unified native hook parity oracle and Blood crate verifier.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON report.",
    )
    parser.add_argument(
        "--hooks-only",
        action="store_true",
        help="Run only hot-path hook guard parity.",
    )
    parser.add_argument(
        "--crates-only",
        action="store_true",
        help="Run only the 5 unwired Blood crates verification.",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Run blood check without blood test for crates.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional repository root override.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = run_unified_parity_oracle(
        repo_root=args.repo_root,
        hooks_only=args.hooks_only,
        crates_only=args.crates_only,
        run_crate_tests=not args.check_only,
    )

    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(f"overall_ok={report.overall_ok} duration_ms={report.duration_ms}")
        if report.hooks is not None:
            print(
                f"hooks: status={report.hooks.status} matched={report.hooks.matched_cases}/{report.hooks.total_cases} "
                f"python_ms={report.hooks.python_ms} native_ms={report.hooks.native_ms} "
                f"speedup={report.hooks.speedup_ratio}x"
            )
        if report.crates is not None:
            print(
                f"crates: status={report.crates.status} all_ok={report.crates.all_ok} "
                f"count={len(report.crates.receipts)} duration_ms={report.crates.total_duration_ms}"
            )
            for r in report.crates.receipts:
                print(
                    f"  - {r.crate_name} ({r.rel_path}): status={r.status} "
                    f"check_ok={r.check_ok} test_ok={r.test_ok} ms={r.duration_ms}"
                )

    return 0 if report.overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
