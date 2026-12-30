"""Post-cut release verification hook wrapping ReleasePostVerifier."""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.fleet.release_post_verifier import (
    DEFAULT_CANARY_CMD,
    ReleasePostVerifier,
)

DEFAULT_RECEIPT_DIR = ".ops/release_train"
_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _sanitize_tag(tag: str) -> str:
    cleaned = _SAFE_TAG_RE.sub("_", str(tag or "").strip()).strip("._")
    return cleaned or "unknown"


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
) -> dict[str, Any]:
    """Run fail-closed post-cut verification and persist a structured JSON receipt.

    Supports both:
    - ``local_wheel`` mode (when ``local_wheel_path`` is provided), suitable for
      dry-run or local-wheel self-verification.
    - ``github_release`` mode (when ``local_wheel_path`` is ``None``), verifying
      a published GitHub release asset and its ``SHA256SUMS`` manifest.
    """
    root = Path(repo_root).resolve()
    mode = "local_wheel" if local_wheel_path is not None else "github_release"
    active_verifier = verifier if verifier is not None else ReleasePostVerifier()
    effective_canary = canary_cmd or DEFAULT_CANARY_CMD
    timestamp_utc = _utc_now_iso()

    ok = False
    receipt_dict: dict[str, Any] | None = None
    error = ""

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
            ok = bool(receipt_dict.get("overall_ok", receipt_dict.get("ok", False)))
            error = str(receipt_dict.get("error") or "")
            if not ok and not error:
                error = f"Post-cut local wheel verification failed for {release_tag}"
        else:
            repo_slug = github_repo.strip()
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
                ok = bool(receipt_dict.get("overall_ok", receipt_dict.get("ok", False)))
                error = str(receipt_dict.get("error") or "")
                if not ok and not error:
                    error = f"Post-cut GitHub release verification failed for {repo_slug}@{release_tag}"
    except Exception as exc:  # noqa: BLE001 — fail-closed structured capture
        ok = False
        error = f"Post-cut verification raised {type(exc).__name__}: {exc}"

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
    }

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path.write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        result["ok"] = False
        result["receipt_path"] = None
        persist_err = f"Failed to write post-cut verification receipt: {exc}"
        result["error"] = f"{result['error']}; {persist_err}" if result["error"] else persist_err

    return result
