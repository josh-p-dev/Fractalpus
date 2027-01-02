"""Fail-closed sandbox replay verifier for cross-OS SmartScript determinism.

Executes a target runner inside two isolated sandbox directories using distinct
runtime profiles (defaulting to LF and CRLF line endings), computes CNSA 2.0
SHA-384 digests over exit code, stdout, and every regular non-symlink artifact
file, and emits an atomic JSON verdict receipt.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fractalpus.fs_atomic import atomic_write_text

__all__ = [
    "REASON_DETERMINISTIC",
    "REASON_NON_DETERMINISTIC",
    "REPLAY_RECEIPT_SCHEMA_VERSION",
    "ArtifactDigestEntry",
    "ReplayVerdictReceipt",
    "SandboxRunResult",
    "SandboxRunSnapshot",
    "compute_combined_replay_sha384",
    "compute_normalized_replay_sha256",
    "hash_artifact_tree",
    "normalize_line_endings_bytes",
    "normalize_line_endings_text",
    "verify_sandbox_replay",
    "write_replay_verdict_receipt",
]

REPLAY_RECEIPT_SCHEMA_VERSION = "1.0"
REASON_DETERMINISTIC = "DETERMINISTIC_REPLAY"
REASON_NON_DETERMINISTIC = "NON_DETERMINISTIC_REPLAY"

_DEFAULT_BASELINE_PROFILE: Mapping[str, str] = {"name": "lf", "line_ending": "\n"}
_DEFAULT_REPLAY_PROFILE: Mapping[str, str] = {"name": "crlf", "line_ending": "\r\n"}


def normalize_line_endings_text(text: str) -> str:
    """Normalize CRLF and CR line endings in ``text`` to LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def normalize_line_endings_bytes(data: bytes) -> bytes:
    """Normalize CRLF and CR line endings in ``data`` to LF."""
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _sha384_hex(data: bytes) -> str:
    return hashlib.sha384(data).hexdigest()


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _coerce_exit_code(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"exit_code must be an int (not bool), got {type(value).__name__}"
        raise TypeError(msg)
    return value


def _normalize_stdout_bytes(
    stdout: str | bytes,
    *,
    normalize_line_endings: bool,
) -> bytes:
    raw = stdout.encode("utf-8") if isinstance(stdout, str) else bytes(stdout)
    if normalize_line_endings:
        return normalize_line_endings_bytes(raw)
    return raw


@dataclass(frozen=True)
class ArtifactDigestEntry:
    """SHA-384 digest and size record for a single artifact file."""

    rel_posix_path: str
    sha384: str
    size_bytes: int

    @property
    def passed(self) -> bool:
        """Return True iff the replay receipt proved deterministic parity."""
        return (
            bool(self.deterministic)
            and self.reason_code == REASON_DETERMINISTIC
            and len(self.drift_details) == 0
            and bool(self.baseline_sha384)
            and self.baseline_sha384 == self.replay_sha384
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_posix_path": self.rel_posix_path,
            "sha384": self.sha384,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class SandboxRunResult:
    """Normalized outcome returned by a sandbox replay runner."""

    exit_code: int = 0
    stdout: str | bytes = ""
    artifacts_dir: Path | str | None = None

    @property
    def passed(self) -> bool:
        """Return True iff the replay receipt proved deterministic parity."""
        return (
            bool(self.deterministic)
            and self.reason_code == REASON_DETERMINISTIC
            and len(self.drift_details) == 0
            and bool(self.baseline_sha384)
            and self.baseline_sha384 == self.replay_sha384
        )

    def to_dict(self) -> dict[str, Any]:
        stdout_value = (
            self.stdout.decode("utf-8", errors="replace")
            if isinstance(self.stdout, bytes)
            else self.stdout
        )
        return {
            "exit_code": self.exit_code,
            "stdout": stdout_value,
            "artifacts_dir": (
                str(self.artifacts_dir) if self.artifacts_dir is not None else None
            ),
        }


@dataclass(frozen=True)
class SandboxRunSnapshot:
    """Cryptographic digest snapshot of a single isolated sandbox run."""

    profile: str
    exit_code: int
    stdout_sha384: str
    artifact_tree_sha384: str
    artifacts: tuple[ArtifactDigestEntry, ...]
    combined_sha384: str

    @property
    def passed(self) -> bool:
        """Return True iff the replay receipt proved deterministic parity."""
        return (
            bool(self.deterministic)
            and self.reason_code == REASON_DETERMINISTIC
            and len(self.drift_details) == 0
            and bool(self.baseline_sha384)
            and self.baseline_sha384 == self.replay_sha384
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "exit_code": self.exit_code,
            "stdout_sha384": self.stdout_sha384,
            "artifact_tree_sha384": self.artifact_tree_sha384,
            "artifacts": [entry.to_dict() for entry in self.artifacts],
            "combined_sha384": self.combined_sha384,
        }


@dataclass(frozen=True)
class ReplayVerdictReceipt:
    """Fail-closed replay determinism receipt comparing baseline and replay runs."""

    schema_version: str
    timestamp_utc: str
    skill_id: str
    deterministic: bool
    reason_code: str
    normalize_line_endings: bool
    baseline_sha384: str
    replay_sha384: str
    baseline: SandboxRunSnapshot
    replay: SandboxRunSnapshot
    drift_details: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        """Return True iff the replay receipt proved deterministic parity."""
        return (
            bool(self.deterministic)
            and self.reason_code == REASON_DETERMINISTIC
            and len(self.drift_details) == 0
            and bool(self.baseline_sha384)
            and self.baseline_sha384 == self.replay_sha384
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "skill_id": self.skill_id,
            "deterministic": self.deterministic,
            "reason_code": self.reason_code,
            "normalize_line_endings": self.normalize_line_endings,
            "baseline_sha384": self.baseline_sha384,
            "replay_sha384": self.replay_sha384,
            "baseline": self.baseline.to_dict(),
            "replay": self.replay.to_dict(),
            "drift_details": list(self.drift_details),
        }


def compute_normalized_replay_sha256(receipt: ReplayVerdictReceipt) -> str:
    """Compute canonical SHA-256 digest over normalized replay receipt provenance."""
    canonical = {
        "schema_version": normalize_line_endings_text(receipt.schema_version).strip(),
        "skill_id": normalize_line_endings_text(receipt.skill_id).strip(),
        "deterministic": bool(receipt.deterministic),
        "reason_code": receipt.reason_code,
        "normalize_line_endings": bool(receipt.normalize_line_endings),
        "baseline_sha384": receipt.baseline_sha384.strip().lower(),
        "replay_sha384": receipt.replay_sha384.strip().lower(),
    }
    return hashlib.sha256(_canonical_json_bytes(canonical)).hexdigest()


def hash_artifact_tree(
    root: Path | str,
    *,
    normalize_line_endings: bool = True,
) -> tuple[str, tuple[ArtifactDigestEntry, ...]]:
    """Recursively hash all regular non-symlink files under ``root`` with SHA-384.

    If ``root`` exists and is not a directory, raises ``NotADirectoryError``.
    If ``root`` does not exist, returns the digest of an empty tree.
    """
    root_path = Path(root)
    if root_path.exists() and not root_path.is_dir():
        raise NotADirectoryError(str(root_path))

    entries: list[ArtifactDigestEntry] = []
    if root_path.exists():
        for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
            dirnames.sort()
            current_dir = Path(dirpath)
            for filename in sorted(filenames):
                file_path = current_dir / filename
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                raw = file_path.read_bytes()
                processed = (
                    normalize_line_endings_bytes(raw) if normalize_line_endings else raw
                )
                rel_posix = file_path.relative_to(root_path).as_posix()
                entries.append(
                    ArtifactDigestEntry(
                        rel_posix_path=rel_posix,
                        sha384=_sha384_hex(processed),
                        size_bytes=len(processed),
                    )
                )

    entries.sort(key=lambda item: item.rel_posix_path)
    tree_payload = [
        {
            "path": entry.rel_posix_path,
            "sha384": entry.sha384,
            "size_bytes": entry.size_bytes,
        }
        for entry in entries
    ]
    tree_sha384 = _sha384_hex(_canonical_json_bytes(tree_payload))
    return tree_sha384, tuple(entries)


def compute_combined_replay_sha384(
    *,
    exit_code: int,
    stdout_sha384: str,
    artifact_tree_sha384: str,
) -> str:
    """Compute the combined SHA-384 replay digest over exit code, stdout, and artifacts."""
    payload = {
        "exit_code": int(exit_code),
        "stdout_sha384": stdout_sha384.lower(),
        "artifact_tree_sha384": artifact_tree_sha384.lower(),
    }
    return _sha384_hex(_canonical_json_bytes(payload))


def _coerce_run_result(
    raw_result: SandboxRunResult | Mapping[str, Any] | int,
    *,
    sandbox_dir: Path,
) -> SandboxRunResult:
    if isinstance(raw_result, SandboxRunResult):
        exit_code = _coerce_exit_code(raw_result.exit_code)
        artifacts_dir = (
            Path(raw_result.artifacts_dir)
            if raw_result.artifacts_dir is not None
            else sandbox_dir
        )
        return SandboxRunResult(
            exit_code=exit_code,
            stdout=raw_result.stdout,
            artifacts_dir=artifacts_dir,
        )
    if isinstance(raw_result, Mapping):
        exit_code = _coerce_exit_code(raw_result.get("exit_code", 0))
        stdout = raw_result.get("stdout", "")
        if not isinstance(stdout, (str, bytes)):
            msg = f"stdout must be str or bytes, got {type(stdout).__name__}"
            raise TypeError(msg)
        raw_artifacts = raw_result.get("artifacts_dir")
        artifacts_dir = Path(raw_artifacts) if raw_artifacts is not None else sandbox_dir
        return SandboxRunResult(
            exit_code=exit_code,
            stdout=stdout,
            artifacts_dir=artifacts_dir,
        )
    exit_code = _coerce_exit_code(raw_result)
    return SandboxRunResult(
        exit_code=exit_code,
        stdout="",
        artifacts_dir=sandbox_dir,
    )


def _execute_snapshot(
    runner: Callable[[Path, Mapping[str, Any]], SandboxRunResult | Mapping[str, Any] | int],
    *,
    sandbox_dir: Path,
    profile: Mapping[str, Any],
    normalize_line_endings: bool,
) -> SandboxRunSnapshot:
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    profile_copy = dict(profile)
    profile_name = str(profile_copy.get("name") or "unnamed")
    raw_result = runner(sandbox_dir, profile_copy)
    result = _coerce_run_result(raw_result, sandbox_dir=sandbox_dir)
    stdout_bytes = _normalize_stdout_bytes(
        result.stdout,
        normalize_line_endings=normalize_line_endings,
    )
    stdout_sha384 = _sha384_hex(stdout_bytes)
    artifacts_root = (
        Path(result.artifacts_dir) if result.artifacts_dir is not None else sandbox_dir
    )
    artifact_tree_sha384, artifacts = hash_artifact_tree(
        artifacts_root,
        normalize_line_endings=normalize_line_endings,
    )
    combined_sha384 = compute_combined_replay_sha384(
        exit_code=result.exit_code,
        stdout_sha384=stdout_sha384,
        artifact_tree_sha384=artifact_tree_sha384,
    )
    return SandboxRunSnapshot(
        profile=profile_name,
        exit_code=result.exit_code,
        stdout_sha384=stdout_sha384,
        artifact_tree_sha384=artifact_tree_sha384,
        artifacts=artifacts,
        combined_sha384=combined_sha384,
    )


def _collect_drift_details(
    baseline: SandboxRunSnapshot,
    replay: SandboxRunSnapshot,
) -> tuple[str, ...]:
    drifts: list[str] = []

    if baseline.exit_code != replay.exit_code:
        drifts.append(f"exit_code_mismatch:{baseline.exit_code}!={replay.exit_code}")

    if baseline.stdout_sha384 != replay.stdout_sha384:
        drifts.append(
            f"stdout_sha384_mismatch:{baseline.stdout_sha384}!={replay.stdout_sha384}"
        )

    baseline_map = {entry.rel_posix_path: entry for entry in baseline.artifacts}
    replay_map = {entry.rel_posix_path: entry for entry in replay.artifacts}

    artifact_drift_recorded = False
    for path in sorted(baseline_map.keys() - replay_map.keys()):
        drifts.append(f"missing_artifact:{path}")
        artifact_drift_recorded = True

    for path in sorted(replay_map.keys() - baseline_map.keys()):
        drifts.append(f"extra_artifact:{path}")
        artifact_drift_recorded = True

    for path in sorted(baseline_map.keys() & replay_map.keys()):
        base_entry = baseline_map[path]
        repl_entry = replay_map[path]
        if (
            base_entry.sha384 != repl_entry.sha384
            or base_entry.size_bytes != repl_entry.size_bytes
        ):
            drifts.append(
                f"artifact_drift:{path}:"
                f"sha384={base_entry.sha384}!={repl_entry.sha384}:"
                f"size={base_entry.size_bytes}!={repl_entry.size_bytes}"
            )
            artifact_drift_recorded = True

    if (
        not artifact_drift_recorded
        and baseline.artifact_tree_sha384 != replay.artifact_tree_sha384
    ):
        drifts.append(
            f"artifact_tree_sha384_mismatch:"
            f"{baseline.artifact_tree_sha384}!={replay.artifact_tree_sha384}"
        )

    if not drifts and baseline.combined_sha384 != replay.combined_sha384:
        drifts.append(
            f"combined_sha384_mismatch:{baseline.combined_sha384}!={replay.combined_sha384}"
        )

    return tuple(drifts)


def verify_sandbox_replay(
    skill_id: str,
    runner: Callable[[Path, Mapping[str, Any]], SandboxRunResult | Mapping[str, Any] | int],
    *,
    baseline_profile: Mapping[str, Any] | None = None,
    replay_profile: Mapping[str, Any] | None = None,
    normalize_line_endings: bool = True,
    work_root: Path | str | None = None,
) -> ReplayVerdictReceipt:
    """Execute ``runner`` in two isolated sandboxes and verify SHA-384 replay parity."""
    cleaned_skill_id = skill_id.strip() if isinstance(skill_id, str) else ""
    if not cleaned_skill_id:
        msg = "skill_id must be a non-empty string"
        raise ValueError(msg)

    base_prof = baseline_profile if baseline_profile is not None else _DEFAULT_BASELINE_PROFILE
    repl_prof = replay_profile if replay_profile is not None else _DEFAULT_REPLAY_PROFILE

    if work_root is None:
        with TemporaryDirectory(prefix="fractalpus-replay-") as tmp_dir:
            root = Path(tmp_dir)
            baseline = _execute_snapshot(
                runner,
                sandbox_dir=root / "baseline",
                profile=base_prof,
                normalize_line_endings=normalize_line_endings,
            )
            replay = _execute_snapshot(
                runner,
                sandbox_dir=root / "replay",
                profile=repl_prof,
                normalize_line_endings=normalize_line_endings,
            )
    else:
        root = Path(work_root)
        baseline = _execute_snapshot(
            runner,
            sandbox_dir=root / "baseline",
            profile=base_prof,
            normalize_line_endings=normalize_line_endings,
        )
        replay = _execute_snapshot(
            runner,
            sandbox_dir=root / "replay",
            profile=repl_prof,
            normalize_line_endings=normalize_line_endings,
        )

    drift_details = _collect_drift_details(baseline, replay)
    deterministic = (
        len(drift_details) == 0 and baseline.combined_sha384 == replay.combined_sha384
    )
    reason_code = REASON_DETERMINISTIC if deterministic else REASON_NON_DETERMINISTIC
    timestamp_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    return ReplayVerdictReceipt(
        schema_version=REPLAY_RECEIPT_SCHEMA_VERSION,
        timestamp_utc=timestamp_utc,
        skill_id=cleaned_skill_id,
        deterministic=deterministic,
        reason_code=reason_code,
        normalize_line_endings=normalize_line_endings,
        baseline_sha384=baseline.combined_sha384,
        replay_sha384=replay.combined_sha384,
        baseline=baseline,
        replay=replay,
        drift_details=drift_details,
    )


def write_replay_verdict_receipt(
    receipt: ReplayVerdictReceipt,
    output_path: Path | str,
) -> Path:
    """Atomically write a ``ReplayVerdictReceipt`` JSON receipt (UTF-8, no BOM)."""
    target = Path(output_path)
    payload = json.dumps(receipt.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_write_text(target, payload, encoding="utf-8")
    return target
