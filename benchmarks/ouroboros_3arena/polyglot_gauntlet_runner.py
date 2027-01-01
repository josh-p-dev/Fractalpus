"""DE-1 Paired P0 vs P1 External Polyglot Gauntlet Harness.

Clones a target repository into two isolated sandboxes (``P0`` and ``P1``),
checks out the exact identical ``commit_sha`` in both, randomizes trial
ordering with a deterministic seed, runs optional ``p0_executor`` /
``p1_executor`` hooks followed by the identical test command, and appends
HMAC-SHA256 signed JSONL receipts.

Honesty contract: if the required toolchain binary is missing on the host,
the runner records ``status="skipped_missing_toolchain"`` with ``passed=False``
and ``p0_exit=p1_exit=None`` — never fabricating a green win.

Pure Python 3.10+ stdlib only (zero third-party deps, zero ``INVENTED_CAP``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import random
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_KEY_ID = "de1-polyglot"

POLYGLOT_STACKS: dict[str, dict[str, Any]] = {
    "python_uv": {
        "label": "Python/uv",
        "default_test_command": ("pytest", "-q"),
        "required_toolchain": "pytest",
        "fallback_toolchains": ("uv", "python"),
    },
    "ts_cf_workers": {
        "label": "TypeScript/Cloudflare Workers",
        "default_test_command": ("npx", "vitest", "run"),
        "required_toolchain": "node",
        "fallback_toolchains": ("npx", "wrangler"),
    },
    "rust_cargo": {
        "label": "Rust/Cargo",
        "default_test_command": ("cargo", "test"),
        "required_toolchain": "cargo",
        "fallback_toolchains": (),
    },
}

__all__ = [
    "POLYGLOT_STACKS",
    "PolyglotGauntletRunner",
    "PolyglotTaskSpec",
    "PolyglotTrialReceipt",
    "run_polyglot_gauntlet",
    "verify_receipt_signature",
]


@dataclass(frozen=True)
class PolyglotTaskSpec:
    """Specification for a single paired ``P0 vs P1`` polyglot task."""

    task_id: str
    stack: str
    repo_url: str
    commit_sha: str | None = None
    test_command: tuple[str, ...] | None = None
    required_toolchain: str | None = None
    p0_executor: Callable[[Path, PolyglotTaskSpec], Mapping[str, Any] | None] | None = None
    p1_executor: Callable[[Path, PolyglotTaskSpec], Mapping[str, Any] | None] | None = None
    timeout_s: float = 120.0


@dataclass(frozen=True)
class PolyglotTrialReceipt:
    """Signed JSONL receipt emitted for a paired ``P0 vs P1`` trial."""

    task_id: str
    stack: str
    commit_sha: str
    trial_order: list[str]
    status: str
    missing_toolchain: str | None
    p0_exit: int | None
    p1_exit: int | None
    p0_passed: bool
    p1_passed: bool
    passed: bool
    p0_wall_ms: float
    p1_wall_ms: float
    wall_ms: float
    p0_tokens: int
    p1_tokens: int
    total_tokens: int
    timestamp_utc: str
    key_id: str
    signature: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _default_secret(key_id: str = DEFAULT_KEY_ID, seed: int = 42) -> bytes:
    """Derive a deterministic synthetic HMAC key without static secret literals."""
    return hashlib.sha256(f"de1-polyglot-hmac-{key_id}-{seed}".encode()).digest()


def _canonical_payload_bytes(payload: Mapping[str, Any]) -> bytes:
    unsigned = {k: v for k, v in payload.items() if k != "signature"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign_payload(payload: Mapping[str, Any], secret: bytes) -> str:
    return hmac.new(secret, _canonical_payload_bytes(payload), hashlib.sha256).hexdigest()


def _extract_secret(keyring_or_secret: Any, key_id: str) -> bytes | None:
    if isinstance(keyring_or_secret, (bytes, bytearray)):
        return bytes(keyring_or_secret)
    if isinstance(keyring_or_secret, str):
        return keyring_or_secret.encode("utf-8")
    if isinstance(keyring_or_secret, Mapping):
        val = keyring_or_secret.get(key_id)
        if isinstance(val, (bytes, bytearray)):
            return bytes(val)
        if isinstance(val, str):
            return val.encode("utf-8")
        return None
    hmac_keys = getattr(keyring_or_secret, "hmac_keys", None)
    if isinstance(hmac_keys, Mapping):
        val = hmac_keys.get(key_id)
        if isinstance(val, (bytes, bytearray)):
            return bytes(val)
        if isinstance(val, str):
            return val.encode("utf-8")
    return None


def verify_receipt_signature(
    receipt: Mapping[str, Any] | PolyglotTrialReceipt,
    keyring_or_secret: Any,
) -> bool:
    """Verify the HMAC-SHA256 signature of a ``PolyglotTrialReceipt``."""
    data = receipt.to_dict() if isinstance(receipt, PolyglotTrialReceipt) else dict(receipt)
    sig = data.get("signature")
    key_id = str(data.get("key_id", ""))
    if not isinstance(sig, str) or not sig:
        return False
    secret = _extract_secret(keyring_or_secret, key_id)
    if secret is None:
        return False
    expected = _sign_payload(data, secret)
    return hmac.compare_digest(sig, expected)


def _deterministic_trial_order(seed: int, task_id: str, task_index: int) -> list[str]:
    digest = hashlib.sha256(f"{seed}:{task_id}:{task_index}".encode()).digest()
    rng_seed = int.from_bytes(digest[:8], "big")
    rng = random.Random(rng_seed)
    order = ["P0", "P1"]
    rng.shuffle(order)
    return order


def _run_git(args: Sequence[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )


def _clone_and_checkout(repo_url: str, dest: Path, commit_sha: str | None) -> str:
    clone_proc = _run_git(["clone", "--quiet", repo_url, str(dest)])
    if clone_proc.returncode != 0:
        raise RuntimeError(
            f"git clone failed for {repo_url!r} -> {dest}: {clone_proc.stderr.strip()}"
        )
    if commit_sha:
        co_proc = _run_git(["checkout", "--quiet", "--detach", commit_sha], cwd=dest)
        if co_proc.returncode != 0:
            raise RuntimeError(
                f"git checkout {commit_sha!r} failed in {dest}: {co_proc.stderr.strip()}"
            )
    rev_proc = _run_git(["rev-parse", "HEAD"], cwd=dest)
    if rev_proc.returncode != 0:
        raise RuntimeError(f"git rev-parse HEAD failed in {dest}: {rev_proc.stderr.strip()}")
    return rev_proc.stdout.strip()


def _extract_tokens(meta: Mapping[str, Any] | None) -> int:
    if not isinstance(meta, Mapping):
        return 0
    raw = meta.get("total_tokens", meta.get("tokens", 0))
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


class PolyglotGauntletRunner:
    """Runs paired ``P0 vs P1`` trials in isolated git-clone sandboxes."""

    def __init__(
        self,
        *,
        sandbox_root: Path | str | None = None,
        receipts_path: Path | str | None = None,
        key_id: str = DEFAULT_KEY_ID,
        secret: bytes | None = None,
        seed: int = 42,
        which_fn: Callable[[str], str | None] | None = None,
    ) -> None:
        self._sandbox_root = Path(sandbox_root) if sandbox_root is not None else None
        self.receipts_path = Path(receipts_path) if receipts_path is not None else None
        self.key_id = key_id
        self._secret = secret if secret is not None else _default_secret(key_id, seed)
        self.seed = seed
        self._which_fn = which_fn if which_fn is not None else shutil.which

    def _resolve_toolchain(self, spec: PolyglotTaskSpec) -> str:
        stack_cfg = POLYGLOT_STACKS[spec.stack]
        if spec.required_toolchain:
            return spec.required_toolchain
        return str(stack_cfg["required_toolchain"])

    def _resolve_test_command(self, spec: PolyglotTaskSpec) -> tuple[str, ...]:
        if spec.test_command:
            return tuple(spec.test_command)
        return tuple(POLYGLOT_STACKS[spec.stack]["default_test_command"])

    def _append_receipt(self, receipt: PolyglotTrialReceipt) -> None:
        if self.receipts_path is None:
            return
        self.receipts_path.parent.mkdir(parents=True, exist_ok=True)
        with self.receipts_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(receipt.to_dict(), sort_keys=True) + "\n")

    def _build_signed_receipt(
        self,
        *,
        task_id: str,
        stack: str,
        commit_sha: str,
        trial_order: list[str],
        status: str,
        missing_toolchain: str | None,
        p0_exit: int | None,
        p1_exit: int | None,
        p0_wall_ms: float,
        p1_wall_ms: float,
        p0_tokens: int,
        p1_tokens: int,
    ) -> PolyglotTrialReceipt:
        p0_passed = p0_exit == 0
        p1_passed = p1_exit == 0
        passed = p0_passed and p1_passed
        wall_ms = round(p0_wall_ms + p1_wall_ms, 3)
        total_tokens = p0_tokens + p1_tokens
        timestamp_utc = datetime.now(timezone.utc).isoformat()
        unsigned: dict[str, Any] = {
            "task_id": task_id,
            "stack": stack,
            "commit_sha": commit_sha,
            "trial_order": trial_order,
            "status": status,
            "missing_toolchain": missing_toolchain,
            "p0_exit": p0_exit,
            "p1_exit": p1_exit,
            "p0_passed": p0_passed,
            "p1_passed": p1_passed,
            "passed": passed,
            "p0_wall_ms": round(p0_wall_ms, 3),
            "p1_wall_ms": round(p1_wall_ms, 3),
            "wall_ms": wall_ms,
            "p0_tokens": p0_tokens,
            "p1_tokens": p1_tokens,
            "total_tokens": total_tokens,
            "timestamp_utc": timestamp_utc,
            "key_id": self.key_id,
        }
        signature = _sign_payload(unsigned, self._secret)
        return PolyglotTrialReceipt(**unsigned, signature=signature)

    def run_task(
        self, spec: PolyglotTaskSpec, *, task_index: int = 0
    ) -> PolyglotTrialReceipt:
        """Execute a single paired ``P0 vs P1`` task and emit a signed receipt."""
        if spec.stack not in POLYGLOT_STACKS:
            raise ValueError(
                f"Unknown polyglot stack {spec.stack!r}; expected one of {sorted(POLYGLOT_STACKS)}"
            )
        trial_order = _deterministic_trial_order(self.seed, spec.task_id, task_index)
        toolchain = self._resolve_toolchain(spec)
        if self._which_fn(toolchain) is None:
            receipt = self._build_signed_receipt(
                task_id=spec.task_id,
                stack=spec.stack,
                commit_sha=spec.commit_sha or "",
                trial_order=trial_order,
                status="skipped_missing_toolchain",
                missing_toolchain=toolchain,
                p0_exit=None,
                p1_exit=None,
                p0_wall_ms=0.0,
                p1_wall_ms=0.0,
                p0_tokens=0,
                p1_tokens=0,
            )
            self._append_receipt(receipt)
            return receipt

        test_cmd = self._resolve_test_command(spec)
        owns_temp = self._sandbox_root is None
        base_dir = (
            Path(tempfile.mkdtemp(prefix=f"de1_{spec.task_id}_"))
            if owns_temp
            else self._sandbox_root / f"{spec.task_id}_{task_index}"
        )
        assert base_dir is not None
        p0_dir = base_dir / "P0"
        p1_dir = base_dir / "P1"
        base_dir.mkdir(parents=True, exist_ok=True)
        for existing in (p0_dir, p1_dir):
            if existing.exists():
                shutil.rmtree(existing)

        try:
            p0_sha = _clone_and_checkout(spec.repo_url, p0_dir, spec.commit_sha)
            p1_sha = _clone_and_checkout(spec.repo_url, p1_dir, p0_sha)
            if p0_sha != p1_sha:
                raise RuntimeError(
                    f"Commit SHA mismatch between P0 ({p0_sha}) and P1 ({p1_sha})"
                )

            results: dict[str, tuple[int, float, int]] = {}
            sandboxes = {"P0": (p0_dir, spec.p0_executor), "P1": (p1_dir, spec.p1_executor)}
            for arm in trial_order:
                sandbox_dir, executor = sandboxes[arm]
                t0 = time.perf_counter()
                tokens = 0
                if executor is not None:
                    meta = executor(sandbox_dir, spec)
                    tokens = _extract_tokens(meta)
                proc = subprocess.run(
                    list(test_cmd),
                    cwd=str(sandbox_dir),
                    capture_output=True,
                    text=True,
                    timeout=spec.timeout_s,
                    check=False,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                results[arm] = (proc.returncode, elapsed_ms, tokens)

            p0_exit, p0_wall_ms, p0_tokens = results["P0"]
            p1_exit, p1_wall_ms, p1_tokens = results["P1"]
            receipt = self._build_signed_receipt(
                task_id=spec.task_id,
                stack=spec.stack,
                commit_sha=p0_sha,
                trial_order=trial_order,
                status="completed",
                missing_toolchain=None,
                p0_exit=p0_exit,
                p1_exit=p1_exit,
                p0_wall_ms=p0_wall_ms,
                p1_wall_ms=p1_wall_ms,
                p0_tokens=p0_tokens,
                p1_tokens=p1_tokens,
            )
            self._append_receipt(receipt)
            return receipt
        finally:
            if owns_temp and base_dir.exists():
                shutil.rmtree(base_dir, ignore_errors=True)

    def run_all(self, specs: Sequence[PolyglotTaskSpec]) -> list[PolyglotTrialReceipt]:
        """Run all paired tasks sequentially in deterministic randomized arm order."""
        return [self.run_task(spec, task_index=idx) for idx, spec in enumerate(specs)]


def run_polyglot_gauntlet(
    specs: Sequence[PolyglotTaskSpec],
    *,
    sandbox_root: Path | str | None = None,
    receipts_path: Path | str | None = None,
    key_id: str = DEFAULT_KEY_ID,
    secret: bytes | None = None,
    seed: int = 42,
    which_fn: Callable[[str], str | None] | None = None,
) -> list[PolyglotTrialReceipt]:
    """Convenience entrypoint to run paired ``P0 vs P1`` polyglot gauntlet tasks."""
    runner = PolyglotGauntletRunner(
        sandbox_root=sandbox_root,
        receipts_path=receipts_path,
        key_id=key_id,
        secret=secret,
        seed=seed,
        which_fn=which_fn,
    )
    return runner.run_all(specs)
