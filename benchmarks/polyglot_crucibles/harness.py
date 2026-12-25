"""4-Ecosystem Polyglot Holdout Crucible Harness.

Executes installed-CLI end-to-end tasks (``init``, ``exorcise``, ``architect``,
``status --json``) plus multi-file bugfix preflight -> patch -> postflight
verification inside isolated temporary sandboxes with scrubbed ``PYTHONPATH=""``,
SHA-256 receipt chains, and strict Honesty Ladder evidence classification.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence

from .fixtures import ECOSYSTEM_NAMES, MaterializedSandbox, materialize_sandbox

try:
    from fractalpus.budget.ledger import estimate_hosted_jev_cost_usd
except Exception:  # pragma: no cover - optional fallback when run standalone
    estimate_hosted_jev_cost_usd = None  # type: ignore[assignment]

try:
    from fractalpus import jev_adapter as _jev_adapter
except Exception:  # pragma: no cover - optional fallback when run standalone
    _jev_adapter = None  # type: ignore[assignment]

GENESIS_SHA256 = "0" * 64
EVIDENCE_LIVE_CLI_VERIFIED = "live_cli_verified"
EVIDENCE_TOOLCHAIN_UNAVAILABLE = "toolchain_unavailable"
EVIDENCE_FAILED = "failed"


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_receipt_sha256(receipt_fields: Mapping[str, Any], prev_sha256: str) -> str:
    """Compute the deterministic SHA-256 hash for a single task receipt."""
    body = {k: v for k, v in receipt_fields.items() if k != "receipt_sha256"}
    body["prev_sha256"] = prev_sha256
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def compute_chain_sha256(hashes: Sequence[str]) -> str:
    """Compute a deterministic chain digest over an ordered sequence of SHA-256 hashes."""
    joined = "|".join(hashes) if hashes else GENESIS_SHA256
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EcosystemTaskReceipt:
    """Tamper-evident execution receipt for one CLI or test step."""

    ecosystem: str
    task_name: str
    command: tuple[str, ...]
    exit_code: int
    passed: bool
    wall_clock_ms: float
    cost_usd: float
    evidence_class: str
    toolchain_status: str
    stdout_excerpt: str
    stderr_excerpt: str
    prev_sha256: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["command"] = list(self.command)
        return data


@dataclass(frozen=True)
class EcosystemSummary:
    """Aggregated verification summary for one ecosystem sandbox."""

    ecosystem: str
    project_name: str
    seed: int
    sandbox_dir: str
    toolchain_binary: str
    toolchain_status: str
    evidence_class: str
    cli_tasks_passed: int
    cli_tasks_total: int
    bugfix_verified: bool
    wall_clock_ms: float
    cost_usd: float
    receipts: tuple[EcosystemTaskReceipt, ...]
    chain_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ecosystem": self.ecosystem,
            "project_name": self.project_name,
            "seed": self.seed,
            "sandbox_dir": self.sandbox_dir,
            "toolchain_binary": self.toolchain_binary,
            "toolchain_status": self.toolchain_status,
            "evidence_class": self.evidence_class,
            "cli_tasks_passed": self.cli_tasks_passed,
            "cli_tasks_total": self.cli_tasks_total,
            "bugfix_verified": self.bugfix_verified,
            "wall_clock_ms": self.wall_clock_ms,
            "cost_usd": self.cost_usd,
            "receipts": [r.to_dict() for r in self.receipts],
            "chain_sha256": self.chain_sha256,
        }


@dataclass(frozen=True)
class PolyglotCrucibleReport:
    """Top-level report across all executed polyglot ecosystems."""

    schema_version: str
    seed: int
    ecosystems: tuple[str, ...]
    jev_configured: bool
    total_wall_clock_ms: float
    total_cost_usd: float
    summaries: tuple[EcosystemSummary, ...]
    chain_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seed": self.seed,
            "ecosystems": list(self.ecosystems),
            "jev_configured": self.jev_configured,
            "total_wall_clock_ms": self.total_wall_clock_ms,
            "total_cost_usd": self.total_cost_usd,
            "summaries": [s.to_dict() for s in self.summaries],
            "chain_sha256": self.chain_sha256,
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)


def verify_receipt_chain(
    receipts: Sequence[EcosystemTaskReceipt],
    expected_chain_sha256: str,
) -> bool:
    """Verify every receipt's SHA-256 hash link and the aggregate chain digest."""
    prev = GENESIS_SHA256
    hashes: list[str] = []
    for receipt in receipts:
        if receipt.prev_sha256 != prev:
            return False
        expected = compute_receipt_sha256(receipt.to_dict(), prev)
        if receipt.receipt_sha256 != expected:
            return False
        prev = receipt.receipt_sha256
        hashes.append(receipt.receipt_sha256)
    return compute_chain_sha256(hashes) == expected_chain_sha256


def _is_binary_available(binary: str, path_env: str | None = None) -> bool:
    candidate = Path(binary)
    if candidate.is_file():
        return True
    return shutil.which(binary, path=path_env) is not None


def _resolve_cli_prefix(cli_executable: str | None = None) -> tuple[str, ...]:
    if cli_executable:
        return (cli_executable,)
    found = shutil.which("fractalpus")
    if found:
        return (found,)
    return (sys.executable, "-m", "fractalpus")


def _build_scrubbed_env(extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a sanitized subprocess environment with ``PYTHONPATH=""``."""
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env.setdefault("PYTHONUTF8", "1")
    if extra_env:
        env.update(extra_env)
    return env


def _is_jev_configured(env: Mapping[str, str]) -> bool:
    if not env.get("JEV_API_KEY", "").strip():
        return False
    if _jev_adapter is not None and hasattr(_jev_adapter, "is_configured"):
        try:
            return bool(_jev_adapter.is_configured())
        except Exception:
            return False
    return True


def _excerpt(text: str, limit: int = 400) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "...[truncated]"


class PolyglotCrucibleHarness:
    """Runs isolated Fractalpus CLI & bugfix crucibles across 4 ecosystems."""

    def __init__(
        self,
        *,
        cli_executable: str | None = None,
        timeout_seconds: float = 120.0,
        extra_env: Mapping[str, str] | None = None,
    ) -> None:
        self._cli_prefix = _resolve_cli_prefix(cli_executable)
        self._timeout_seconds = timeout_seconds
        self._extra_env = dict(extra_env) if extra_env else {}

    def _run_step(
        self,
        *,
        ecosystem: str,
        task_name: str,
        command: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        prev_sha256: str,
        expect_nonzero: bool = False,
        toolchain_status: str = "available",
    ) -> EcosystemTaskReceipt:
        t0 = time.perf_counter()
        try:
            completed = subprocess.run(
                list(command),
                cwd=str(cwd),
                env=dict(env),
                capture_output=True,
                text=True,
                timeout=self._timeout_seconds,
                check=False,
            )
            exit_code = int(completed.returncode)
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
        except FileNotFoundError as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            fields: dict[str, Any] = {
                "ecosystem": ecosystem,
                "task_name": task_name,
                "command": list(command),
                "exit_code": -1,
                "passed": False,
                "wall_clock_ms": elapsed_ms,
                "cost_usd": 0.0,
                "evidence_class": EVIDENCE_TOOLCHAIN_UNAVAILABLE,
                "toolchain_status": "toolchain_unavailable",
                "stdout_excerpt": "",
                "stderr_excerpt": _excerpt(str(exc)),
                "prev_sha256": prev_sha256,
            }
            digest = compute_receipt_sha256(fields, prev_sha256)
            return EcosystemTaskReceipt(
                ecosystem=ecosystem,
                task_name=task_name,
                command=tuple(command),
                exit_code=-1,
                passed=False,
                wall_clock_ms=elapsed_ms,
                cost_usd=0.0,
                evidence_class=EVIDENCE_TOOLCHAIN_UNAVAILABLE,
                toolchain_status="toolchain_unavailable",
                stdout_excerpt="",
                stderr_excerpt=fields["stderr_excerpt"],
                prev_sha256=prev_sha256,
                receipt_sha256=digest,
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        passed = (exit_code != 0) if expect_nonzero else (exit_code == 0)
        evidence_class = EVIDENCE_LIVE_CLI_VERIFIED if passed else EVIDENCE_FAILED
        cost_usd = 0.0
        if estimate_hosted_jev_cost_usd is not None and _is_jev_configured(env):
            # Local harvest/init/architect/status commands incur $0 hosted JEV spend.
            cost_usd = 0.0

        fields = {
            "ecosystem": ecosystem,
            "task_name": task_name,
            "command": list(command),
            "exit_code": exit_code,
            "passed": passed,
            "wall_clock_ms": elapsed_ms,
            "cost_usd": cost_usd,
            "evidence_class": evidence_class,
            "toolchain_status": toolchain_status,
            "stdout_excerpt": _excerpt(stdout),
            "stderr_excerpt": _excerpt(stderr),
            "prev_sha256": prev_sha256,
        }
        digest = compute_receipt_sha256(fields, prev_sha256)
        return EcosystemTaskReceipt(
            ecosystem=ecosystem,
            task_name=task_name,
            command=tuple(command),
            exit_code=exit_code,
            passed=passed,
            wall_clock_ms=elapsed_ms,
            cost_usd=cost_usd,
            evidence_class=evidence_class,
            toolchain_status=toolchain_status,
            stdout_excerpt=fields["stdout_excerpt"],
            stderr_excerpt=fields["stderr_excerpt"],
            prev_sha256=prev_sha256,
            receipt_sha256=digest,
        )

    def run_ecosystem(
        self,
        sandbox: MaterializedSandbox,
        *,
        patch_hook: Callable[[Path], list[str]] | None = None,
        run_bugfix: bool = True,
    ) -> EcosystemSummary:
        """Execute all CLI and bugfix verification steps on a single sandbox."""
        env = _build_scrubbed_env(self._extra_env)
        receipts: list[EcosystemTaskReceipt] = []
        prev_sha = GENESIS_SHA256
        repo_str = str(sandbox.root_dir)

        cli_steps: list[tuple[str, tuple[str, ...]]] = [
            ("init", (*self._cli_prefix, "init", "--auto", repo_str)),
            ("exorcise", (*self._cli_prefix, "exorcise", "--repo", repo_str, "--harvest", "--json")),
            ("architect", (*self._cli_prefix, "architect", "scan", "--repo", repo_str, "--json")),
            ("status", (*self._cli_prefix, "status", "--repo", repo_str, "--json")),
        ]

        for task_name, cmd in cli_steps:
            rec = self._run_step(
                ecosystem=sandbox.ecosystem,
                task_name=task_name,
                command=cmd,
                cwd=sandbox.root_dir,
                env=env,
                prev_sha256=prev_sha,
            )
            receipts.append(rec)
            prev_sha = rec.receipt_sha256

        cli_passed = sum(1 for r in receipts if r.passed)
        cli_total = len(cli_steps)

        binary_ok = _is_binary_available(sandbox.required_binary, env.get("PATH"))
        toolchain_status = "available" if binary_ok else "toolchain_unavailable"
        bugfix_verified = False

        if run_bugfix:
            if not binary_ok:
                fields: dict[str, Any] = {
                    "ecosystem": sandbox.ecosystem,
                    "task_name": "bugfix_preflight",
                    "command": list(sandbox.test_command),
                    "exit_code": -1,
                    "passed": False,
                    "wall_clock_ms": 0.0,
                    "cost_usd": 0.0,
                    "evidence_class": EVIDENCE_TOOLCHAIN_UNAVAILABLE,
                    "toolchain_status": "toolchain_unavailable",
                    "stdout_excerpt": "",
                    "stderr_excerpt": f"Required toolchain binary not found: {sandbox.required_binary}",
                    "prev_sha256": prev_sha,
                }
                digest = compute_receipt_sha256(fields, prev_sha)
                rec = EcosystemTaskReceipt(
                    ecosystem=sandbox.ecosystem,
                    task_name="bugfix_preflight",
                    command=sandbox.test_command,
                    exit_code=-1,
                    passed=False,
                    wall_clock_ms=0.0,
                    cost_usd=0.0,
                    evidence_class=EVIDENCE_TOOLCHAIN_UNAVAILABLE,
                    toolchain_status="toolchain_unavailable",
                    stdout_excerpt="",
                    stderr_excerpt=fields["stderr_excerpt"],
                    prev_sha256=prev_sha,
                    receipt_sha256=digest,
                )
                receipts.append(rec)
                prev_sha = rec.receipt_sha256
            else:
                # 1. Pre-fix test MUST fail to prove the bug is real.
                preflight = self._run_step(
                    ecosystem=sandbox.ecosystem,
                    task_name="bugfix_preflight",
                    command=sandbox.test_command,
                    cwd=sandbox.root_dir,
                    env=env,
                    prev_sha256=prev_sha,
                    expect_nonzero=True,
                )
                receipts.append(preflight)
                prev_sha = preflight.receipt_sha256

                # 2. Apply candidate patch hook.
                t_patch = time.perf_counter()
                applier = patch_hook or sandbox.reference_patch
                modified_files = applier(sandbox.root_dir)
                patch_ms = round((time.perf_counter() - t_patch) * 1000.0, 3)
                patch_fields: dict[str, Any] = {
                    "ecosystem": sandbox.ecosystem,
                    "task_name": "bugfix_patch",
                    "command": ["patch_hook"],
                    "exit_code": 0,
                    "passed": bool(modified_files),
                    "wall_clock_ms": patch_ms,
                    "cost_usd": 0.0,
                    "evidence_class": (
                        EVIDENCE_LIVE_CLI_VERIFIED if modified_files else EVIDENCE_FAILED
                    ),
                    "toolchain_status": "available",
                    "stdout_excerpt": ", ".join(modified_files),
                    "stderr_excerpt": "",
                    "prev_sha256": prev_sha,
                }
                patch_digest = compute_receipt_sha256(patch_fields, prev_sha)
                patch_rec = EcosystemTaskReceipt(
                    ecosystem=sandbox.ecosystem,
                    task_name="bugfix_patch",
                    command=("patch_hook",),
                    exit_code=0,
                    passed=bool(modified_files),
                    wall_clock_ms=patch_ms,
                    cost_usd=0.0,
                    evidence_class=patch_fields["evidence_class"],
                    toolchain_status="available",
                    stdout_excerpt=patch_fields["stdout_excerpt"],
                    stderr_excerpt="",
                    prev_sha256=prev_sha,
                    receipt_sha256=patch_digest,
                )
                receipts.append(patch_rec)
                prev_sha = patch_rec.receipt_sha256

                # 3. Post-fix test MUST pass.
                postflight = self._run_step(
                    ecosystem=sandbox.ecosystem,
                    task_name="bugfix_postflight",
                    command=sandbox.test_command,
                    cwd=sandbox.root_dir,
                    env=env,
                    prev_sha256=prev_sha,
                    expect_nonzero=False,
                )
                receipts.append(postflight)
                prev_sha = postflight.receipt_sha256
                bugfix_verified = preflight.passed and patch_rec.passed and postflight.passed

        if cli_passed == cli_total and (not run_bugfix or bugfix_verified):
            overall_evidence = EVIDENCE_LIVE_CLI_VERIFIED
        elif cli_passed == cli_total and toolchain_status == "toolchain_unavailable":
            overall_evidence = EVIDENCE_TOOLCHAIN_UNAVAILABLE
        else:
            overall_evidence = EVIDENCE_FAILED

        total_ms = round(sum(r.wall_clock_ms for r in receipts), 3)
        total_cost = round(sum(r.cost_usd for r in receipts), 6)
        chain_sha = compute_chain_sha256([r.receipt_sha256 for r in receipts])

        return EcosystemSummary(
            ecosystem=sandbox.ecosystem,
            project_name=sandbox.project_name,
            seed=sandbox.seed,
            sandbox_dir=repo_str,
            toolchain_binary=sandbox.required_binary,
            toolchain_status=toolchain_status,
            evidence_class=overall_evidence,
            cli_tasks_passed=cli_passed,
            cli_tasks_total=cli_total,
            bugfix_verified=bugfix_verified,
            wall_clock_ms=total_ms,
            cost_usd=total_cost,
            receipts=tuple(receipts),
            chain_sha256=chain_sha,
        )

    def run(
        self,
        *,
        ecosystems: Sequence[str] = ECOSYSTEM_NAMES,
        seed: int = 42,
        work_dir: Path | None = None,
        concurrency: int | None = None,
        patch_hooks: Mapping[str, Callable[[Path], list[str]]] | None = None,
        run_bugfix: bool = True,
    ) -> PolyglotCrucibleReport:
        """Materialize and execute the polyglot crucible across requested ecosystems."""
        requested = tuple(e.strip().lower() for e in ecosystems if e.strip())
        if not requested:
            raise ValueError("At least one ecosystem must be specified.")

        env = _build_scrubbed_env(self._extra_env)
        hooks = dict(patch_hooks) if patch_hooks else {}
        t0 = time.perf_counter()

        def _execute(base_path: Path) -> list[EcosystemSummary]:
            sandboxes = [
                materialize_sandbox(eco, base_dir=base_path, seed=seed)
                for eco in requested
            ]
            worker_count = (
                concurrency
                if concurrency is not None and concurrency > 0
                else max(1, os.cpu_count() or 1)
            )
            if worker_count == 1 or len(sandboxes) == 1:
                return [
                    self.run_ecosystem(
                        sb,
                        patch_hook=hooks.get(sb.ecosystem),
                        run_bugfix=run_bugfix,
                    )
                    for sb in sandboxes
                ]
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = [
                    pool.submit(
                        self.run_ecosystem,
                        sb,
                        patch_hook=hooks.get(sb.ecosystem),
                        run_bugfix=run_bugfix,
                    )
                    for sb in sandboxes
                ]
                return [f.result() for f in futures]

        if work_dir is not None:
            work_dir.mkdir(parents=True, exist_ok=True)
            summaries = _execute(work_dir)
        else:
            with tempfile.TemporaryDirectory(prefix="polyglot-crucible-") as tmp:
                summaries = _execute(Path(tmp))

        total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        total_cost = round(sum(s.cost_usd for s in summaries), 6)
        report_chain = compute_chain_sha256([s.chain_sha256 for s in summaries])

        return PolyglotCrucibleReport(
            schema_version="1.0",
            seed=seed,
            ecosystems=requested,
            jev_configured=_is_jev_configured(env),
            total_wall_clock_ms=total_ms,
            total_cost_usd=total_cost,
            summaries=tuple(summaries),
            chain_sha256=report_chain,
        )


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks.polyglot_crucibles.harness",
        description="Run the 4-ecosystem polyglot holdout crucible harness.",
    )
    parser.add_argument(
        "--ecosystems",
        default=",".join(ECOSYSTEM_NAMES),
        help="Comma-separated ecosystems to run (default: python,typescript,rust,go).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic seed for procedural fixture generation (default: 42).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Parallel worker count (defaults to OS CPU count).",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="Optional directory to materialize sandboxes into (defaults to temp dir).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write the JSON crucible report.",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    ecosystems = [e.strip() for e in args.ecosystems.split(",") if e.strip()]
    harness = PolyglotCrucibleHarness()
    report = harness.run(
        ecosystems=ecosystems,
        seed=args.seed,
        work_dir=args.work_dir,
        concurrency=args.concurrency,
    )
    payload = report.to_json()
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8", newline="\n")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
