"""Cohesive helper cells extracted from ``fractalpus.release_train.compat_shim``.

GM-2 (#9143, Epic #9135) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.release_train.compat_shim``
  at module load time.
- Python 3.10+ stdlib only (uses ``datetime.timezone.utc``, never ``datetime.UTC``).
- Zero ``INVENTED_CAP``.
- Strictly ``< 800 LOC``.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


def normalize_tag_version(tag: str | None) -> str | None:
    """Strip a leading ``v`` from a release tag, preserving ``None``/empty."""
    if not tag:
        return None
    return tag.removeprefix("v")


def read_pyproject_version(
    repo_root: Path,
    *,
    version_re: Any,
    validate_semver_fn: Callable[[str], str],
) -> str | None:
    """Read and validate ``[project].version`` from ``pyproject.toml``."""
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return None
    text = pyproject_path.read_text(encoding="utf-8")
    match = version_re.search(text)
    if not match:
        return None
    version = match.group(2).strip()
    try:
        return validate_semver_fn(version)
    except ValueError:
        return version or None


def run_git_command(
    repo_root: Path,
    args: list[str],
    *,
    timeout: float,
    subprocess_kwargs_fn: Callable[[], dict[str, Any]],
) -> subprocess.CompletedProcess[str]:
    """Run a git command in ``repo_root`` with timeout handling."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **subprocess_kwargs_fn(),
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=124,
            stdout="",
            stderr=f"git command timed out after {timeout}s: {exc}",
        )


def export_result_stage_telemetry(target: Any, *, state_enum: type[Any]) -> dict[str, Any]:
    """Export a defensive copy of stage telemetry from a ``ReleaseTrainResult``-like object."""
    state_val = target.state
    return {
        "state": state_val.value if isinstance(state_val, state_enum) else str(state_val),
        "version": target.version,
        "tag": target.tag,
        "commit_sha": target.commit_sha,
        "timings_ms": copy.deepcopy(target.timings_ms),
        "events": copy.deepcopy(target.events),
        "canary_receipt": copy.deepcopy(target.canary_receipt),
        "artifacts": copy.deepcopy(target.artifacts),
        "sha256sums_path": target.sha256sums_path,
        "provenance_path": target.provenance_path,
        "proof_capsule_path": target.proof_capsule_path,
    }


def compute_wheel_artifact_identity(
    *,
    wheel_dir: Path | str | None = None,
    public_wheel_sha256: str | None = None,
) -> dict[str, Any]:
    """Compute SHA-256 identity of local wheel artifacts and compare to a public digest."""
    internal_wheels: list[dict[str, Any]] = []
    if wheel_dir is not None:
        wheel_path = Path(wheel_dir)
        if wheel_path.is_dir():
            for p in sorted(
                (item for item in wheel_path.glob("*.whl") if item.is_file()),
                key=lambda item: item.name,
            ):
                digest = hashlib.sha256()
                with p.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        digest.update(chunk)
                internal_wheels.append(
                    {
                        "filename": p.name,
                        "sha256": digest.hexdigest().lower(),
                        "size_bytes": p.stat().st_size,
                    }
                )
    normalized_public = (
        public_wheel_sha256.strip().lower()
        if public_wheel_sha256 and public_wheel_sha256.strip()
        else None
    )
    matches_public: bool | None = (
        None
        if normalized_public is None
        else any(w["sha256"] == normalized_public for w in internal_wheels)
    )
    return {
        "internal_wheels": internal_wheels,
        "public_wheel_sha256": normalized_public,
        "matches_public": matches_public,
    }


def compute_artifact_identity(
    *,
    head_sha: str | None,
    pyproject_version: str | None,
    branch: str | None,
    latest_tag: str | None,
    tag_commit_sha: str | None,
    ahead_by: int | None,
    behind_by: int | None = None,
) -> dict[str, Any]:
    """Compute internal vs. public release artifact identity and alignment."""
    normalized_tag = normalize_tag_version(latest_tag)
    versions_match = bool(
        pyproject_version and normalized_tag and pyproject_version == normalized_tag
    )
    shas_match = bool(head_sha and tag_commit_sha and head_sha == tag_commit_sha)
    return {
        "internal": {
            "head_sha": head_sha,
            "pyproject_version": pyproject_version,
            "branch": branch,
        },
        "public": {
            "latest_tag": latest_tag,
            "tag_commit_sha": tag_commit_sha,
        },
        "ahead_by": ahead_by,
        "behind_by": behind_by,
        "is_ahead": bool(ahead_by and ahead_by > 0),
        "aligned": versions_match and shas_match,
    }


def build_status_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for release train status and readiness."""
    parser = argparse.ArgumentParser(
        description="Report release train status, unreleased commit ages, and readiness blockers."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print the report as JSON to stdout.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the git repository root (default: .).",
    )
    parser.add_argument(
        "--base-ref",
        default="HEAD",
        help="Git ref to compare against the latest release tag (default: HEAD).",
    )
    parser.add_argument(
        "--latest-tag",
        default=None,
        help="Override the latest release tag instead of auto-detecting.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to atomically write the JSON report.",
    )
    parser.add_argument(
        "--target-version",
        default=None,
        help="Optional target release version to include in the report.",
    )
    parser.add_argument(
        "--wheel-dir",
        default=None,
        help="Optional directory containing built *.whl artifacts to hash.",
    )
    parser.add_argument(
        "--public-wheel-sha256",
        default=None,
        help="Optional expected SHA-256 hex digest of the public wheel artifact.",
    )
    parser.add_argument(
        "--allow-not-ready",
        action="store_true",
        default=False,
        help="Return exit code 0 even when release readiness verdict is not ready.",
    )
    parser.add_argument(
        "--always-exit-zero",
        action="store_true",
        default=False,
        help="Always return exit code 0 regardless of release readiness verdict.",
    )
    return parser


def load_keyring_from_json(keyring_path: Path) -> Any:
    """Load a ``CapsuleKeyring`` from a JSON file."""
    from fractalpus.proof_carrying_capsules import CapsuleKeyring

    raw = json.loads(keyring_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Keyring JSON must be an object: {keyring_path}")  # noqa: TRY004
    if isinstance(raw.get("hmac_keys"), dict):
        keys_map = raw["hmac_keys"]
    elif isinstance(raw.get("keys"), dict):
        keys_map = raw["keys"]
    else:
        keys_map = raw
    hmac_keys: dict[str, str] = {}
    for kid, secret in keys_map.items():
        if not isinstance(kid, str) or not isinstance(secret, str):
            raise ValueError(f"Invalid keyring entry for key_id={kid!r}")  # noqa: TRY004
        hmac_keys[kid] = secret
    return CapsuleKeyring(hmac_keys=hmac_keys)


def verify_native_blood_release_manifest_impl(
    dist_dir: Path | str,
    *,
    result_cls: type[Any],
    resolve_asset_name_fn: Callable[..., str | None],
    is_safe_filename_fn: Callable[[str], bool],
    sha256_file_fn: Callable[[Path], str],
    parse_sha256sums_fn: Callable[[Path], tuple[dict[str, str], str | None]],
    asset_name: str | None = None,
    system: str | None = None,
    machine: str | None = None,
    proof_capsule_path: Path | str | None = None,
    keyring: Any | None = None,
    require_signature: bool = False,
) -> Any:
    """Verify a native Blood release binary using pure-stdlib SHA-256 and optional proof capsule."""
    t0 = time.perf_counter_ns()

    def _result(
        *,
        verified: bool,
        tampered: bool,
        fallback_mode: str,
        resolved_asset: str | None,
        binary_path: str | None,
        expected_sha256: str | None,
        actual_sha256: str | None,
        reason: str,
        capsule_verified: bool | None = None,
    ) -> Any:
        latency_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
        return result_cls(
            verified=verified,
            tampered=tampered,
            fallback_mode=fallback_mode,
            asset_name=resolved_asset,
            binary_path=binary_path,
            expected_sha256=expected_sha256,
            actual_sha256=actual_sha256,
            reason=reason,
            capsule_verified=capsule_verified,
            latency_ms=latency_ms,
        )

    resolved_asset = (
        asset_name
        if asset_name is not None
        else resolve_asset_name_fn(system=system, machine=machine)
    )
    if not resolved_asset:
        return _result(
            verified=False,
            tampered=False,
            fallback_mode="python",
            resolved_asset=None,
            binary_path=None,
            expected_sha256=None,
            actual_sha256=None,
            reason="unsupported_platform",
        )
    if not is_safe_filename_fn(resolved_asset):
        return _result(
            verified=False,
            tampered=True,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=None,
            expected_sha256=None,
            actual_sha256=None,
            reason="invalid_asset_name",
        )

    dist_path = Path(dist_dir).resolve()
    bin_path = dist_path / resolved_asset
    if not bin_path.is_file():
        return _result(
            verified=False,
            tampered=False,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=None,
            expected_sha256=None,
            actual_sha256=None,
            reason="binary_absent",
        )

    actual_sha = sha256_file_fn(bin_path).lower()
    entries, parse_err = parse_sha256sums_fn(dist_path / "SHA256SUMS.txt")
    if parse_err is not None:
        return _result(
            verified=False,
            tampered=True,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=str(bin_path),
            expected_sha256=None,
            actual_sha256=actual_sha,
            reason=parse_err,
        )

    expected_sha = entries.get(resolved_asset)
    if expected_sha is None:
        return _result(
            verified=False,
            tampered=True,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=str(bin_path),
            expected_sha256=None,
            actual_sha256=actual_sha,
            reason="asset_missing_from_sha256sums",
        )

    if not hmac.compare_digest(actual_sha, expected_sha):
        return _result(
            verified=False,
            tampered=True,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=str(bin_path),
            expected_sha256=expected_sha,
            actual_sha256=actual_sha,
            reason="sha256_mismatch",
        )

    cap_path: Path | None = None
    if proof_capsule_path is not None:
        cap_path = Path(proof_capsule_path)
        if not cap_path.is_file():
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason="proof_capsule_missing",
                capsule_verified=False,
            )
    else:
        discovered = sorted(dist_path.glob("fractalpus-*-proof-capsule.json"))
        if discovered:
            cap_path = discovered[-1]

    capsule_verified: bool | None = None
    if cap_path is not None:
        try:
            cap_data = json.loads(cap_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason="proof_capsule_invalid_json",
                capsule_verified=False,
            )
        if not isinstance(cap_data, dict):
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason="proof_capsule_invalid_schema",
                capsule_verified=False,
            )
        from fractalpus.proof_carrying_capsules import (
            verify_release_proof_capsule_v1,
        )

        cap_receipt = verify_release_proof_capsule_v1(
            cap_data,
            keyring=keyring,
            dist_dir=dist_path,
            require_signature=bool(
                require_signature or keyring is not None or cap_data.get("signature")
            ),
        )
        if not cap_receipt.verified:
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason=f"capsule_verification_failed:{cap_receipt.reject_reason}",
                capsule_verified=False,
            )

        bundle = cap_data.get("merkle_bundle")
        leaves = bundle.get("leaves") if isinstance(bundle, dict) else None
        ac_leaf = leaves.get("artifact_checksums") if isinstance(leaves, dict) else None
        artifacts_map = (
            ac_leaf.get("artifacts")
            if isinstance(ac_leaf, dict) and isinstance(ac_leaf.get("artifacts"), dict)
            else ac_leaf
        )
        cap_digest = (
            artifacts_map.get(resolved_asset)
            if isinstance(artifacts_map, dict)
            else None
        )
        if not isinstance(cap_digest, str) or not hmac.compare_digest(
            cap_digest.lower(), actual_sha
        ):
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason="capsule_asset_digest_mismatch",
                capsule_verified=False,
            )
        capsule_verified = True

    return _result(
        verified=True,
        tampered=False,
        fallback_mode="native",
        resolved_asset=resolved_asset,
        binary_path=str(bin_path),
        expected_sha256=expected_sha,
        actual_sha256=actual_sha,
        reason="verified",
        capsule_verified=capsule_verified,
    )


def verify_dist_cli_impl(
    args: argparse.Namespace,
    *,
    parse_sha256sums_fn: Callable[[Path], tuple[dict[str, str], str | None]],
    sha256_file_fn: Callable[[Path], str],
    load_keyring_fn: Callable[[Path], Any] = load_keyring_from_json,
) -> int:
    """Verify ``SHA256SUMS.txt``, artifacts, and optional proof capsule for ``--verify-dist``."""
    dist_path = Path(args.verify_dist).resolve()
    errors: list[str] = []
    sha_checked = 0
    capsule_verified: bool | None = None
    capsule_path_used: str | None = None

    if not dist_path.is_dir():
        errors.append(f"dist directory does not exist: {dist_path}")
    else:
        entries, parse_err = parse_sha256sums_fn(dist_path / "SHA256SUMS.txt")
        if parse_err is not None:
            errors.append(f"SHA256SUMS.txt invalid: {parse_err}")
        else:
            for filename, expected_digest in sorted(entries.items()):
                artifact_path = dist_path / filename
                if not artifact_path.is_file():
                    errors.append(f"missing artifact on disk: {filename}")
                    continue
                actual_digest = sha256_file_fn(artifact_path).lower()
                sha_checked += 1
                if not hmac.compare_digest(actual_digest, expected_digest):
                    errors.append(
                        f"sha256 mismatch for {filename}: expected {expected_digest}, got {actual_digest}"
                    )

        keyring: Any | None = None
        if args.keyring_json:
            try:
                keyring = load_keyring_fn(Path(args.keyring_json))
            except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                errors.append(f"failed to load keyring: {exc}")

        cap_path: Path | None = None
        if args.proof_capsule:
            cap_path = Path(args.proof_capsule)
            if not cap_path.is_file():
                errors.append(f"proof capsule not found: {cap_path}")
                cap_path = None
        else:
            discovered = sorted(dist_path.glob("fractalpus-*-proof-capsule.json"))
            if discovered:
                cap_path = discovered[-1]
            elif args.require_signature or args.keyring_json:
                errors.append("proof capsule required but none found in dist dir")

        if cap_path is not None and not errors:
            capsule_path_used = str(cap_path)
            try:
                cap_data = json.loads(cap_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                errors.append(f"proof capsule JSON parse failed: {exc}")
                capsule_verified = False
            else:
                if not isinstance(cap_data, dict):
                    errors.append("proof capsule must be a JSON object")
                    capsule_verified = False
                else:
                    if args.key_id:
                        sig = cap_data.get("signature")
                        sig_kid = sig.get("key_id") if isinstance(sig, dict) else None
                        if sig_kid != args.key_id:
                            errors.append(
                                f"capsule key_id mismatch: expected {args.key_id!r}, got {sig_kid!r}"
                            )
                            capsule_verified = False
                    if not errors:
                        from fractalpus.proof_carrying_capsules import (
                            verify_release_proof_capsule_v1,
                        )

                        cap_receipt = verify_release_proof_capsule_v1(
                            cap_data,
                            keyring=keyring,
                            dist_dir=dist_path,
                            require_signature=bool(
                                args.require_signature
                                or keyring is not None
                                or cap_data.get("signature")
                            ),
                        )
                        capsule_verified = bool(cap_receipt.verified)
                        if not cap_receipt.verified:
                            errors.append(
                                f"capsule verification failed: {cap_receipt.reject_reason}"
                            )
                            errors.extend(cap_receipt.errors)

    ok = len(errors) == 0
    payload = {
        "ok": ok,
        "dist_dir": str(dist_path),
        "artifacts_checked": sha_checked,
        "proof_capsule_path": capsule_path_used,
        "capsule_verified": capsule_verified,
        "errors": errors,
    }
    if args.json:
        print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
    else:
        print(
            f"verify-dist: ok={ok} artifacts_checked={sha_checked} "
            f"capsule_verified={capsule_verified}"
        )
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
    return 0 if ok else 1


def build_release_train_parser(*, default_timeout: float) -> argparse.ArgumentParser:
    """Build the standalone CLI parser for release train planning and execution."""
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.release_train",
        description="Emit a deterministic release train plan or execute the release train FSM.",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Target strict semver release version (e.g. 1.12.0).",
    )
    parser.add_argument(
        "--verify-dist",
        default=None,
        help="Verify SHA256SUMS.txt, artifacts, and ProofCarryingCapsuleV1 in this dist directory.",
    )
    parser.add_argument(
        "--proof-capsule",
        default=None,
        help="Optional explicit path to a ProofCarryingCapsuleV1 JSON file for --verify-dist.",
    )
    parser.add_argument(
        "--keyring-json",
        default=None,
        help="Optional path to a JSON keyring file for verifying signed proof capsules.",
    )
    parser.add_argument(
        "--key-id",
        default=None,
        help="Optional expected signing key_id when verifying a proof capsule.",
    )
    parser.add_argument(
        "--require-signature",
        action="store_true",
        default=False,
        help="Fail closed if the proof capsule is unsigned during --verify-dist.",
    )
    parser.add_argument(
        "--base-ref",
        default="origin/main",
        help="Base git ref for the release branch (default: origin/main).",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the git repository root (default: .).",
    )
    parser.add_argument(
        "--dist-dir",
        default=None,
        help="Optional output directory for built artifacts and receipts.",
    )
    parser.add_argument(
        "--ops-dir",
        default=None,
        help="Optional .ops directory for locks and WAL/checkpoint state.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Emit a deterministic non-mutating plan without modifying git or GitHub state.",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="Execute the release train FSM (creates branch, commits, builds, tags, pushes).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output a compact single-line JSON plan or result summary.",
    )
    parser.add_argument(
        "--draft-notes",
        action="store_true",
        default=False,
        help="Include draft changelog note generation in the sync_versions gate.",
    )
    parser.add_argument(
        "--skip-canary",
        action="store_true",
        default=False,
        help="Skip the run_cold_canary gate.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=default_timeout,
        help=f"Default subprocess timeout in seconds (default: {default_timeout}).",
    )
    return parser
