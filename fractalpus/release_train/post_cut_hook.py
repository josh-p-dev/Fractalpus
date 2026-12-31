# cli-only-intentional: reason=post-cut-release-hook-invoked-by-release-train-cli expiry=2027-06-30
"""Post-cut release verification hook wrapping ReleasePostVerifier."""

from __future__ import annotations

import datetime
import json
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.fleet.release_post_verifier import (
    DEFAULT_CANARY_CMD,
    ReleasePostVerifier,
)
from fractalpus.release_train.canary_scorer import (
    collect_post_cut_canary_signals,
    score_release_canary,
)

DEFAULT_RECEIPT_DIR = ".ops/release_train"
_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _sanitize_tag(tag: str) -> str:
    cleaned = _SAFE_TAG_RE.sub("_", str(tag or "").strip()).strip("._")
    return cleaned or "unknown"


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _is_strict_true(value: Any) -> bool:
    return isinstance(value, bool) and value is True


def _normalize_receipt(raw: Any) -> dict[str, Any]:
    if hasattr(raw, "to_dict") and callable(raw.to_dict):
        data = raw.to_dict()
        if isinstance(data, dict):
            return data
    if isinstance(raw, dict):
        return dict(raw)
    raise TypeError(
        f"Unexpected verifier receipt type: expected dict or object with to_dict(), got {type(raw).__name__}"
    )


def _append_error(existing: str, addition: str) -> str:
    return f"{existing}; {addition}" if existing else addition


def run_post_cut_verification(
    *,
    repo_root: Path | str,
    release_tag: str,
    github_repo: str = "",
    local_wheel_path: Path | str | None = None,
    checksum_file: Path | str | None = None,
    expected_sha256: str | None = None,
    verifier: Any | None = None,
    canary_cmd: Sequence[str] | None = None,
    no_deps: bool = False,
    receipt_dir: str | Path | None = None,
    run_live_canaries: bool = False,
    canary_timeout_seconds: float = 5.0,
    sync_sums_dir: Path | str | None = None,
    behavioral_baseline: dict[str, Any] | None = None,
    behavioral_current: dict[str, Any] | None = None,
    max_regression_ratio: float = 0.25,
    rollback_live_dir: Path | str | None = None,
    rollback_backup_dir: Path | str | None = None,
    manifest_backups: dict[Path | str, Path | str] | None = None,
    canary_signals: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run fail-closed post-cut verification and persist a structured JSON receipt.

    Supports both:
    - ``local_wheel`` mode (when ``local_wheel_path`` is provided), suitable for
      dry-run or local-wheel self-verification.
    - ``github_release`` mode (when ``local_wheel_path`` is ``None``), verifying
      a published GitHub release asset and its ``SHA256SUMS`` manifest.

    Optionally executes W1-4 ``<5s`` live contract canaries, W1-1 atomic
    ``SHA256SUMS`` sync, ``>25%`` behavioral regression gating, and automatic
    byte-for-byte rollback on any failure.
    """
    root = Path(repo_root).resolve()
    mode = "local_wheel" if local_wheel_path is not None else "github_release"
    active_verifier = verifier if verifier is not None else ReleasePostVerifier()
    effective_canary = canary_cmd or DEFAULT_CANARY_CMD
    timestamp_utc = _utc_now_iso()

    ok = False
    receipt_dict: dict[str, Any] | None = None
    error = ""
    live_contract_canary: dict[str, Any] | None = None
    sums_sync: dict[str, Any] | None = None
    behavioral_regression: dict[str, Any] | None = None
    rollback_receipt: dict[str, Any] | None = None
    canary_score: dict[str, Any] | None = None

    if not isinstance(release_tag, str) or not release_tag.strip():
        error = f"release_tag must be a non-empty string, got {release_tag!r} (fail-closed)"
    elif not _is_finite_number(canary_timeout_seconds) or float(canary_timeout_seconds) <= 0.0:
        error = (
            f"canary_timeout_seconds must be a finite positive number, "
            f"got {canary_timeout_seconds!r} (fail-closed)"
        )
    elif not _is_finite_number(max_regression_ratio) or float(max_regression_ratio) < 0.0:
        error = (
            f"max_regression_ratio must be a finite non-negative number, "
            f"got {max_regression_ratio!r} (fail-closed)"
        )
    else:
        try:
            if local_wheel_path is not None:
                raw_receipt = active_verifier.verify_local_release(
                    local_wheel_path,
                    release_tag=release_tag,
                    checksum_file=checksum_file,
                    expected_sha256=expected_sha256,
                    no_deps=no_deps,
                    canary_cmd=effective_canary,
                )
                receipt_dict = _normalize_receipt(raw_receipt)
                raw_ok = (
                    receipt_dict["overall_ok"]
                    if "overall_ok" in receipt_dict
                    else receipt_dict.get("ok", False)
                )
                ok = _is_strict_true(raw_ok)
                error = str(receipt_dict.get("error") or "")
                if not ok and not error:
                    error = f"Post-cut local wheel verification failed for {release_tag}"
            else:
                repo_slug = github_repo.strip() if isinstance(github_repo, str) else ""
                if not repo_slug:
                    ok = False
                    error = (
                        f"github_repo is required for live post-cut verification of {release_tag} "
                        "(fail-closed)"
                    )
                else:
                    raw_receipt = active_verifier.verify_github_release(
                        repo_slug,
                        release_tag,
                        no_deps=no_deps,
                        canary_cmd=effective_canary,
                    )
                    receipt_dict = _normalize_receipt(raw_receipt)
                    raw_ok = (
                        receipt_dict["overall_ok"]
                        if "overall_ok" in receipt_dict
                        else receipt_dict.get("ok", False)
                    )
                    ok = _is_strict_true(raw_ok)
                    error = str(receipt_dict.get("error") or "")
                    if not ok and not error:
                        error = f"Post-cut GitHub release verification failed for {repo_slug}@{release_tag}"

            if ok and expected_sha256 is not None and isinstance(receipt_dict, dict):
                expected_sha = expected_sha256.strip().lower() if isinstance(expected_sha256, str) else ""
                actual_sha = receipt_dict.get("sha256", receipt_dict.get("actual_sha256"))
                if not expected_sha:
                    ok = False
                    error = _append_error(error, "expected_sha256 must be a non-empty string")
                elif actual_sha is not None and (
                    not isinstance(actual_sha, str) or actual_sha.strip().lower() != expected_sha
                ):
                    ok = False
                    error = _append_error(
                        error,
                        f"sha256 mismatch: expected {expected_sha!r}, got {actual_sha!r}",
                    )
        except Exception as exc:  # noqa: BLE001 — fail-closed structured capture
            ok = False
            error = f"Post-cut verification raised {type(exc).__name__}: {exc}"

    if ok and run_live_canaries:
        try:
            from fractalpus.upgrade_cells.canary_rollback import (
                run_live_contract_canary_probe,
            )

            live_contract_canary = run_live_contract_canary_probe(
                root,
                timeout_seconds=canary_timeout_seconds,
            )
            if not isinstance(live_contract_canary, dict) or live_contract_canary.get("ok") is not True:
                ok = False
                canary_err = (
                    str(live_contract_canary.get("error") or "live_contract_canary_failed")
                    if isinstance(live_contract_canary, dict)
                    else f"invalid live_contract_canary type: {type(live_contract_canary).__name__}"
                )
                error = _append_error(error, canary_err)
        except Exception as exc:  # noqa: BLE001 — fail-closed structured capture
            ok = False
            error = _append_error(error, f"live_contract_canary raised {type(exc).__name__}: {exc}")

    if ok and sync_sums_dir is not None:
        try:
            from fractalpus.upgrade_cells.canary_rollback import (
                sync_atomic_sha256sums_for_cut,
            )

            sums_sync = sync_atomic_sha256sums_for_cut(sync_sums_dir)
            if not isinstance(sums_sync, dict) or sums_sync.get("ok") is not True:
                ok = False
                sync_err = (
                    str(sums_sync.get("error") or "atomic_sums_sync_failed")
                    if isinstance(sums_sync, dict)
                    else f"invalid sums_sync type: {type(sums_sync).__name__}"
                )
                error = _append_error(error, sync_err)
        except Exception as exc:  # noqa: BLE001 — fail-closed structured capture
            ok = False
            error = _append_error(error, f"sums_sync raised {type(exc).__name__}: {exc}")

    if behavioral_current is not None and behavioral_baseline is not None:
        try:
            from fractalpus.release_train.behavioral_delta_gate import (
                evaluate_behavioral_regression,
            )

            behavioral_regression = evaluate_behavioral_regression(
                behavioral_current,
                behavioral_baseline,
                max_regression_ratio=max_regression_ratio,
            )
            if not isinstance(behavioral_regression, dict):
                ok = False
                error = _append_error(
                    error,
                    f"invalid behavioral_regression type: {type(behavioral_regression).__name__}",
                )
            elif behavioral_regression.get("regression_exceeded") is True:
                ok = False
                reg_err = (
                    f"behavioral_regression_exceeded:>{int(float(max_regression_ratio) * 100)}%"
                )
                error = _append_error(error, reg_err)
            elif "ok" in behavioral_regression and behavioral_regression.get("ok") is not True:
                ok = False
                error = _append_error(error, "behavioral_regression_not_ok")
        except Exception as exc:  # noqa: BLE001 — fail-closed structured capture
            ok = False
            error = _append_error(error, f"behavioral_regression raised {type(exc).__name__}: {exc}")

    if not ok and rollback_live_dir is not None and rollback_backup_dir is not None:
        try:
            from fractalpus.upgrade_cells.canary_rollback import (
                rollback_generation_byte_for_byte,
            )

            rollback_receipt = rollback_generation_byte_for_byte(
                rollback_backup_dir,
                rollback_live_dir,
                manifest_backups=manifest_backups,
                reason=error or "post_cut_verification_failed",
            )
        except Exception as exc:  # noqa: BLE001 — fail-closed structured capture
            error = _append_error(error, f"rollback raised {type(exc).__name__}: {exc}")

    try:
        collected_canary_signals = collect_post_cut_canary_signals(
            receipt=receipt_dict,
            live_contract_canary=live_contract_canary,
            sums_sync=sums_sync,
            explicit_signals=canary_signals,
        )
        canary_score = score_release_canary(
            collected_canary_signals,
            release_tag=release_tag if isinstance(release_tag, str) else "unknown",
        ).to_dict()
    except Exception as exc:  # noqa: BLE001 — fail-closed structured capture
        ok = False
        error = _append_error(error, f"canary_scoring raised {type(exc).__name__}: {exc}")

    safe_tag = _sanitize_tag(release_tag)
    target_dir = root / (receipt_dir or DEFAULT_RECEIPT_DIR)
    target_path = target_dir / f"post_cut_verify_{safe_tag}.json"

    result: dict[str, Any] = {
        "ok": ok,
        "mode": mode,
        "release_tag": release_tag,
        "receipt": receipt_dict,
        "receipt_path": str(target_path),
        "error": error,
        "timestamp_utc": timestamp_utc,
        "live_contract_canary": live_contract_canary,
        "sums_sync": sums_sync,
        "behavioral_regression": behavioral_regression,
        "rollback": rollback_receipt,
        "canary_score": canary_score,
    }

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
        target_path.write_text(payload, encoding="utf-8")
    except (OSError, ValueError, TypeError) as exc:
        result["ok"] = False
        result["receipt_path"] = None
        persist_err = f"Failed to write post-cut verification receipt: {exc}"
        result["error"] = _append_error(result["error"], persist_err)

    return result
