"""Detached zero-window idempotent YELLOW 75% handoff pre-warm pipeline.

Writes verified pre-warmed ``SHIFT_HANDOFF.{md,json}`` and
``SHIFT_HANDOFF_INDEX.json`` into ``.ops/shifts/handoff_cache/<cid>/`` at most
once per 10% context milestone (``70``, ``80``, ``90``, ``100``, ...).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - fallback when run standalone
    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        return {"creationflags": 0x08000000} if os.name == "nt" else {}

SCHEMA_INDEX = "shift_handoff_index/v1"
YELLOW_CONTEXT_PCT_DEFAULT = 75.0
RED_CONTEXT_PCT_DEFAULT = 85.0
MILESTONE_STEP_PCT = 10
_SAFE_CID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sanitize_cid(cid: str) -> str:
    cleaned = _SAFE_CID_RE.sub("_", str(cid or "").strip())
    return cleaned or "unknown"


def _compute_milestone(context_pct: float | None) -> int:
    """Bucket ``context_pct`` to a 10% milestone (e.g. 75 -> 70, 85 -> 80)."""
    if context_pct is None:
        return int(YELLOW_CONTEXT_PCT_DEFAULT // MILESTONE_STEP_PCT) * MILESTONE_STEP_PCT
    clamped = max(0.0, min(100.0, float(context_pct)))
    return int(clamped // MILESTONE_STEP_PCT) * MILESTONE_STEP_PCT


def handoff_cache_dir(ws_root: Path, cid: str) -> Path:
    """Return ``<ws_root>/.ops/shifts/handoff_cache/<sanitized_cid>``."""
    return Path(ws_root) / ".ops" / "shifts" / "handoff_cache" / _sanitize_cid(cid)


def _milestone_lock_path(cache_dir: Path, cid: str, milestone: int, step_index: int | None) -> Path:
    step_tag = f"s{int(step_index)}" if step_index is not None else "sNA"
    return cache_dir / f".prewarm_{_sanitize_cid(cid)}_m{milestone}_{step_tag}.lock"


def prewarm_receipt_path(ws_root: Path, cid: str, step_index: int | None) -> Path:
    """Return ``<ws_root>/.ops/shifts/prewarm_receipt_<sanitized_cid>_<step>.json``."""
    step_tag = str(int(step_index)) if step_index is not None else "NA"
    return Path(ws_root) / ".ops" / "shifts" / f"prewarm_receipt_{_sanitize_cid(cid)}_{step_tag}.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(target, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _try_acquire_milestone_lock(lock_path: Path, payload: dict[str, Any]) -> bool:
    """Atomically create milestone lockfile; return False if already present."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    except Exception:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return True


def _synthesize_fallback_handoff(
    ws_root: Path,
    cid: str,
    context_pct: float | None,
    step_index: int | None,
    reason: str,
) -> tuple[str, dict[str, Any]]:
    now = _utc_now()
    milestone = _compute_milestone(context_pct)
    payload: dict[str, Any] = {
        "schema_version": "shift_handoff/v1",
        "conversation_id": cid,
        "workspace_root": str(ws_root),
        "generated_utc": now,
        "context_pct": context_pct,
        "milestone_pct": milestone,
        "step_index": step_index,
        "source": "prewarm_fallback",
        "fallback_mode": "deterministic_s0_lossless",
        "fallback_reason": reason,
        "status": "prewarmed",
    }
    md_lines = [
        f"# Pre-Warmed Shift Handoff — `{cid}`",
        "",
        f"- **Generated (UTC):** {now}",
        f"- **Context Watermark:** {context_pct if context_pct is not None else 'unspecified'}% (milestone `{milestone}%`)",
        f"- **Step Index:** {step_index if step_index is not None else 'n/a'}",
        f"- **Source:** `prewarm_fallback` ({reason})",
        "",
        "## Cold-Start Verification",
        "1. Verify `git status`, active PRs, and `.ops/MISSION.json`.",
        "2. Inspect `.ops/shifts/handoff_cache/" + _sanitize_cid(cid) + "/SHIFT_HANDOFF_INDEX.json`.",
    ]
    return "\n".join(md_lines) + "\n", payload


def run_prewarm_sync(
    ws_root: Path,
    cid: str,
    *,
    context_pct: float | None = None,
    step_index: int | None = None,
    transcript_dir: Path | str | None = None,
    force: bool = False,
    verify: bool = False,
) -> dict[str, Any]:
    """Run idempotent deterministic S0 handoff pre-warm synchronously into the cache directory."""
    ws = Path(ws_root).resolve()
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return {"ok": False, "status": "error", "error": "cid is required"}

    milestone = _compute_milestone(context_pct)
    cache_dir = handoff_cache_dir(ws, clean_cid)
    lock_path = _milestone_lock_path(cache_dir, clean_cid, milestone, step_index)

    if not force:
        acquired = _try_acquire_milestone_lock(
            lock_path,
            {
                "conversation_id": clean_cid,
                "milestone_pct": milestone,
                "step_index": step_index,
                "context_pct": context_pct,
                "acquired_utc": _utc_now(),
            },
        )
        if not acquired:
            return {
                "ok": True,
                "status": "skipped_already_prewarmed",
                "conversation_id": clean_cid,
                "milestone_pct": milestone,
                "step_index": step_index,
                "cache_dir": str(cache_dir),
                "lock_path": str(lock_path),
            }

    md_path = cache_dir / "SHIFT_HANDOFF.md"
    json_path = cache_dir / "SHIFT_HANDOFF.json"
    index_path = cache_dir / "SHIFT_HANDOFF_INDEX.json"

    md_text: str | None = None
    handoff_payload: dict[str, Any] | None = None
    source = "full_session_handoff_organ"

    try:
        from fractalpus.consolidation.full_session_handoff_organ import (
            synthesize_lossless_shift_handoff,
        )

        call_kwargs: dict[str, Any] = {
            "outgoing_cid": clean_cid,
            "output_dir": cache_dir,
            "repo_root": ws,
            "live_s2": False,
            "live_s1": False,
            "use_prewarm_cache": False,
        }
        if transcript_dir is not None:
            call_kwargs["transcript_dir"] = transcript_dir
        result = synthesize_lossless_shift_handoff(**call_kwargs)
        if isinstance(result, dict):
            payload = result.get("handoff_payload")
            handoff_payload = payload if isinstance(payload, dict) else result
            raw_md = result.get("handoff_markdown")
            if isinstance(raw_md, str) and raw_md:
                md_text = raw_md
            elif md_path.is_file():
                md_text = md_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        source = "prewarm_fallback"
        md_text, handoff_payload = _synthesize_fallback_handoff(
            ws,
            clean_cid,
            context_pct,
            step_index,
            f"{type(exc).__name__}: {exc}",
        )

    if md_text is None or handoff_payload is None:
        source = "prewarm_fallback"
        md_text, handoff_payload = _synthesize_fallback_handoff(
            ws,
            clean_cid,
            context_pct,
            step_index,
            "organ returned empty result",
        )

    if not md_path.is_file() or source == "prewarm_fallback":
        _atomic_write_text(md_path, md_text)
    if not json_path.is_file() or source == "prewarm_fallback":
        _atomic_write_json(json_path, handoff_payload)

    receipt_meta = (
        handoff_payload.get("receipt")
        if isinstance(handoff_payload, dict) and isinstance(handoff_payload.get("receipt"), dict)
        else {}
    )
    index_payload: dict[str, Any] = {
        "schema_version": SCHEMA_INDEX,
        "conversation_id": clean_cid,
        "milestone_pct": milestone,
        "context_pct": context_pct,
        "step_index": step_index,
        "source": source,
        "fallback_mode": receipt_meta.get("fallback_mode") or "deterministic_s0_lossless",
        "s0_ms": receipt_meta.get("s0_ms"),
        "generated_utc": _utc_now(),
        "cache_dir": str(cache_dir),
        "artifacts": {
            "markdown": {
                "path": str(md_path),
                "bytes": md_path.stat().st_size,
                "sha256": _sha256_file(md_path),
            },
            "json": {
                "path": str(json_path),
                "bytes": json_path.stat().st_size,
                "sha256": _sha256_file(json_path),
            },
        },
    }
    _atomic_write_json(index_path, index_payload)
    receipt_path = prewarm_receipt_path(ws, clean_cid, step_index)
    receipt_payload: dict[str, Any] = {
        "schema_version": "prewarm_receipt/v1",
        "conversation_id": clean_cid,
        "step_index": step_index,
        "context_pct": context_pct,
        "milestone_pct": milestone,
        "status": "prewarmed",
        "source": source,
        "generated_utc": index_payload["generated_utc"],
        "cache_dir": str(cache_dir),
        "index_path": str(index_path),
        "lock_path": str(lock_path),
    }
    _atomic_write_json(receipt_path, receipt_payload)
    out: dict[str, Any] = {
        "ok": True,
        "status": "prewarmed",
        "conversation_id": clean_cid,
        "milestone_pct": milestone,
        "step_index": step_index,
        "source": source,
        "cache_dir": str(cache_dir),
        "index_path": str(index_path),
        "receipt_path": str(receipt_path),
    }
    if verify:
        out["verification"] = verify_prewarm_cache(ws, clean_cid)
    return out


def verify_prewarm_cache(
    ws_root: Path,
    cid: str,
    *,
    expected_state: dict[str, Any] | None = None,
    report_path: Path | None = None,
) -> dict[str, Any]:
    """Run lossless digest/state verification on a prewarmed handoff cache."""
    from fractalpus.consolidation.handoff_stress_verifier import verify_handoff_lossless

    return verify_handoff_lossless(
        ws_root,
        cid,
        expected_state=expected_state,
        report_path=report_path,
    ).to_dict()


def trigger_prewarm_detached(
    ws_root: Path,
    cid: str,
    *,
    context_pct: float | None = None,
    step_index: int | None = None,
) -> dict[str, Any]:
    """Spawn a detached zero-window background pre-warm process if not already locked."""
    ws = Path(ws_root).resolve()
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return {"ok": False, "status": "error", "error": "cid is required"}

    milestone = _compute_milestone(context_pct)
    cache_dir = handoff_cache_dir(ws, clean_cid)
    lock_path = _milestone_lock_path(cache_dir, clean_cid, milestone, step_index)
    if lock_path.exists():
        return {
            "ok": True,
            "status": "skipped_already_prewarmed",
            "conversation_id": clean_cid,
            "milestone_pct": milestone,
            "cache_dir": str(cache_dir),
        }

    cmd = [
        sys.executable,
        "-m",
        "fractalpus.consolidation.handoff_prewarm",
        "--cid",
        clean_cid,
        "--repo-root",
        str(ws),
    ]
    if context_pct is not None:
        cmd.extend(["--context-pct", str(context_pct)])
    if step_index is not None:
        cmd.extend(["--step-index", str(step_index)])

    silent_kwargs = windows_silent_subprocess_kwargs()
    if os.name == "nt":
        detached_flag = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group_flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        no_window_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        extra_flags = int(silent_kwargs.get("creationflags", 0)) | detached_flag | new_group_flag | no_window_flag
        proc = subprocess.Popen(
            cmd,
            cwd=str(ws),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=extra_flags,
        )
    else:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ws),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            **windows_silent_subprocess_kwargs(),
        )
    return {
        "ok": True,
        "status": "spawned",
        "pid": proc.pid,
        "conversation_id": clean_cid,
        "milestone_pct": milestone,
        "cache_dir": str(cache_dir),
    }


def inspect_prewarmed_handoff(ws_root: Path, cid: str) -> dict[str, Any]:
    """Inspect pre-warmed handoff cache artifacts and verify SHA-256 integrity."""
    ws = Path(ws_root).resolve()
    clean_cid = str(cid or "").strip()
    cache_dir = handoff_cache_dir(ws, clean_cid)
    index_path = cache_dir / "SHIFT_HANDOFF_INDEX.json"
    if not index_path.is_file():
        return {
            "ok": False,
            "status": "missing",
            "conversation_id": clean_cid,
            "cache_dir": str(cache_dir),
        }
    try:
        index_data = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "status": "corrupt_index",
            "conversation_id": clean_cid,
            "error": str(exc),
        }

    verified = True
    checks: dict[str, bool] = {}
    artifacts = index_data.get("artifacts", {})
    if isinstance(artifacts, dict):
        for name, meta in artifacts.items():
            if not isinstance(meta, dict):
                checks[name] = False
                verified = False
                continue
            p = Path(str(meta.get("path") or ""))
            expected_sha = str(meta.get("sha256") or "")
            if not p.is_file() or not expected_sha:
                checks[name] = False
                verified = False
            else:
                ok = _sha256_file(p) == expected_sha
                checks[name] = ok
                if not ok:
                    verified = False
    else:
        verified = False

    return {
        "ok": verified,
        "status": "verified" if verified else "integrity_mismatch",
        "conversation_id": clean_cid,
        "cache_dir": str(cache_dir),
        "index_path": str(index_path),
        "checks": checks,
        "index": index_data,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run detached YELLOW 75% handoff pre-warm.")
    parser.add_argument("--cid", required=True, help="Conversation ID to pre-warm.")
    parser.add_argument("--repo-root", default=".", help="Repository workspace root.")
    parser.add_argument("--context-pct", type=float, default=None, help="Current context percentage.")
    parser.add_argument("--step-index", type=int, default=None, help="Current step index.")
    parser.add_argument("--force", action="store_true", help="Ignore existing milestone lock.")
    parser.add_argument(
        "--yellow-trigger",
        action="store_true",
        help="Run the idempotent 75%% Yellow detached trigger instead of synchronous pre-warm.",
    )
    args = parser.parse_args(argv)
    if args.yellow_trigger:
        from fractalpus.consolidation.yellow_prewarm_trigger import (
            maybe_trigger_yellow_prewarm,
        )

        trigger_res = maybe_trigger_yellow_prewarm(
            args.cid,
            step_index=args.step_index if args.step_index is not None else 0,
            context_pct=args.context_pct if args.context_pct is not None else 0.0,
            repo_root=Path(args.repo_root),
        )
        print(json.dumps(trigger_res.to_dict(), indent=2, sort_keys=True))
        return 0 if not trigger_res.reason.startswith("spawn_error:") else 1
    result = run_prewarm_sync(
        Path(args.repo_root),
        args.cid,
        context_pct=args.context_pct,
        step_index=args.step_index,
        force=args.force,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
