"""Gen-3 organ cell: ``truth_check`` — Honesty-Ladder receipt verification & gauntlet."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import tempfile
from typing import Any

from fractalpus.pilots.truth_check.gauntlet_runner import (
    run_truth_check_gauntlet,
    verify_truth_check_receipt,
)

ORGAN_META: dict[str, Any] = {
    "name": "truth_check",
    "description": "Truth-Check honesty-ladder receipt verification, gauntlet execution, and .ops status.",
    "priority": 35,
    "tags": ("truth-check", "honesty-ladder", "gauntlet", "verification"),
}


def _resolve_contained_path(
    raw_path: str | Path,
    repo_root: Path,
    *,
    allow_temp: bool = True,
) -> tuple[Path | None, str | None]:
    """Resolve *raw_path* and reject path traversal outside *repo_root* (or temp)."""
    resolved_repo = repo_root.resolve()
    raw_candidate = Path(raw_path)
    is_relative = not raw_candidate.is_absolute()
    candidate = (resolved_repo / raw_candidate).resolve() if is_relative else raw_candidate.resolve()

    allowed_roots = [resolved_repo]
    if allow_temp and not is_relative:
        allowed_roots.append(Path(tempfile.gettempdir()).resolve())

    for root in allowed_roots:
        try:
            candidate.relative_to(root)
            return candidate, None
        except ValueError:
            continue

    return None, f"PATH_TRAVERSAL_REJECTED:{raw_path}"


def _collect_truth_check_status(repo_root: Path) -> dict[str, Any]:
    ops_dir = repo_root / ".ops"
    candidates: list[Path] = []
    tc_dir = ops_dir / "truth_check"
    if tc_dir.is_dir():
        try:
            candidates.extend(p for p in tc_dir.glob("*.json") if p.is_file())
        except OSError:
            pass
    if ops_dir.is_dir():
        try:
            candidates.extend(p for p in ops_dir.glob("*truth_check*.json") if p.is_file())
        except OSError:
            pass

    unique_files = sorted(
        {p.resolve() for p in candidates},
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    receipt_summaries: list[dict[str, Any]] = []
    for path in unique_files[:20]:
        entry: dict[str, Any] = {"path": str(path), "name": path.name}
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                entry["schema_version"] = data.get("schema_version")
                entry["ok"] = data.get("ok")
                entry["verdict"] = data.get("verdict")
        except (OSError, ValueError):
            entry["parse_error"] = True
        receipt_summaries.append(entry)

    return {
        "ok": True,
        "organ": "truth_check",
        "action": "status",
        "available": True,
        "status": "ready",
        "receipt_count": len(unique_files),
        "latest": receipt_summaries[0] if receipt_summaries else None,
        "receipts": receipt_summaries,
        "repo_root": str(repo_root),
    }


def _handle_verify_receipt(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    receipt_obj = args.get("receipt")
    receipt_path = args.get("receipt_path")

    if receipt_obj is None and receipt_path is None:
        return {
            "ok": False,
            "organ": "truth_check",
            "action": "verify_receipt",
            "valid": False,
            "errors": ["MISSING_RECEIPT_OR_PATH"],
        }

    if receipt_obj is None:
        resolved, err = _resolve_contained_path(str(receipt_path), repo_root, allow_temp=True)
        if err is not None or resolved is None:
            return {
                "ok": False,
                "organ": "truth_check",
                "action": "verify_receipt",
                "valid": False,
                "errors": [err or "INVALID_RECEIPT_PATH"],
            }
        if not resolved.is_file():
            return {
                "ok": False,
                "organ": "truth_check",
                "action": "verify_receipt",
                "valid": False,
                "errors": [f"RECEIPT_NOT_FOUND:{resolved}"],
            }
        try:
            receipt_obj = json.loads(resolved.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "organ": "truth_check",
                "action": "verify_receipt",
                "valid": False,
                "errors": [f"RECEIPT_PARSE_ERROR:{exc}"],
            }

    if not isinstance(receipt_obj, Mapping):
        return {
            "ok": False,
            "organ": "truth_check",
            "action": "verify_receipt",
            "valid": False,
            "errors": ["INVALID_RECEIPT_PAYLOAD"],
        }

    valid, errors = verify_truth_check_receipt(receipt_obj)
    return {
        "ok": bool(valid),
        "organ": "truth_check",
        "action": "verify_receipt",
        "valid": bool(valid),
        "errors": list(errors),
    }


def _handle_run_gauntlet(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    raw_artifact = args.get("artifact_path")
    if not raw_artifact:
        return {
            "ok": False,
            "organ": "truth_check",
            "action": "run_gauntlet",
            "errors": ["MISSING_ARTIFACT_PATH"],
        }

    resolved_artifact, err = _resolve_contained_path(str(raw_artifact), repo_root, allow_temp=True)
    if err is not None or resolved_artifact is None:
        return {
            "ok": False,
            "organ": "truth_check",
            "action": "run_gauntlet",
            "errors": [err or "INVALID_ARTIFACT_PATH"],
        }

    out_path_raw = args.get("out_path")
    resolved_out: Path | None = None
    if out_path_raw:
        resolved_out, out_err = _resolve_contained_path(str(out_path_raw), repo_root, allow_temp=True)
        if out_err is not None or resolved_out is None:
            return {
                "ok": False,
                "organ": "truth_check",
                "action": "run_gauntlet",
                "errors": [out_err or "INVALID_OUT_PATH"],
            }

    receipt = run_truth_check_gauntlet(
        repo_root=repo_root,
        artifact_path=resolved_artifact,
        kind=str(args.get("kind") or "external_oss_bounty_pr"),
        spec=args.get("spec"),
        evidence=args.get("evidence"),
        strict_isolation=bool(args.get("strict_isolation", False)),
        allow_s0_without_judge=bool(args.get("allow_s0_without_judge", False)),
        smoke_command=args.get("smoke_command"),
        deterministic_only=bool(args.get("deterministic_only", False)),
        out_path=resolved_out,
        head_sha=args.get("head_sha"),
        require_head_sha=bool(args.get("require_head_sha", True)),
    )
    return {
        "ok": bool(receipt.ok),
        "organ": "truth_check",
        "action": "run_gauntlet",
        "receipt": receipt.to_dict(),
    }


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch ``truth_check`` organ actions: ``status``, ``verify_receipt``, ``run_gauntlet``."""
    payload = args if isinstance(args, dict) else {}
    action = str(payload.get("action") or "status").strip().lower()
    if action == "status":
        return _collect_truth_check_status(repo_root)
    if action == "verify_receipt":
        return _handle_verify_receipt(payload, repo_root)
    if action == "run_gauntlet":
        return _handle_run_gauntlet(payload, repo_root)
    return {
        "ok": False,
        "organ": "truth_check",
        "action": action,
        "error": f"UNKNOWN_ACTION:{action}",
        "supported_actions": ["status", "verify_receipt", "run_gauntlet"],
    }
