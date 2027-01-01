# cli-only-intentional: reason=standalone_eval_ergonomics_cli_harness_for_operators expiry=2027-06-30
"""Standalone Eval Ergonomics harness: ``fractalpus eval init | run | harvest``.

Provides:
- Fail-closed anti-contamination path assertions with deterministic SHA-256 attestations.
- One-flag model matrix presets (``--same-model`` / ``--heterogeneous``) backed dynamically
  by ``scripts/config_loader.py`` (never hardcoding banned model lists or slugs).
- Isolated read-only/ephemeral Docker bind-mount spec generation with ``try/finally``
  automatic sibling-repo conversation retirement and temporary git worktree cleanup.
- Unified JSON/JSONL telemetry export aggregating pass rate, latency percentiles,
  token/dollar costs, model preset metadata, and audit status.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION: str = "1.0"
ORG_TIERS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker", "subagent")
BUILTIN_CONTAMINATION_PATTERNS: tuple[str, ...] = (
    "held_out",
    "heldout",
    "judge",
    "grading",
    "ground_truth",
    "gold_patch",
    "answer_key",
    "eval_tests",
    "private_tests",
    "solution.patch",
)
SUBCOMMANDS: tuple[str, ...] = ("init", "run", "harvest")


class AntiContaminationError(ValueError):
    """Raised when anti-contamination path assertions detect a violation."""

    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report
        count = len(report.get("violations") or ())
        super().__init__(f"Anti-contamination check failed with {count} violation(s).")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load_config_loader() -> Any:
    """Dynamically load ``config_loader`` without duplicating policy logic."""
    try:
        from fractalpus import config_loader as mod

        return mod
    except ImportError:
        pass
    try:
        from fractalpus._paths import load_plugin_script

        return load_plugin_script("config_loader")
    except ImportError:
        pass
    existing = sys.modules.get("fractalpus.config_loader") or sys.modules.get("config_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parents[2] / "scripts" / "config_loader.py"
    spec = importlib.util.spec_from_file_location("config_loader", str(loader_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load config_loader from {loader_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["config_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("config_loader", None)
        raise
    return mod


def _norm_path_str(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _canonical_path(path: Path | str) -> Path:
    return Path(path).expanduser().resolve(strict=False)


def _paths_overlap(a: Path, b: Path) -> bool:
    """Return True if ``a`` and ``b`` are equal or one is an ancestor of the other."""
    na = Path(_norm_path_str(_canonical_path(a)))
    nb = Path(_norm_path_str(_canonical_path(b)))
    if na == nb:
        return True
    try:
        na.relative_to(nb)
        return True
    except ValueError:
        pass
    try:
        nb.relative_to(na)
        return True
    except ValueError:
        return False


def _match_contamination_pattern(
    text: str,
    patterns: Sequence[str],
) -> str | None:
    low = str(text).replace("\\", "/").lower()
    parts = [p for p in low.split("/") if p]
    for pat in patterns:
        pat_low = str(pat).lower()
        if not pat_low:
            continue
        if any(pat_low in part for part in parts) or pat_low in low:
            return pat
    return None


def _resolve_symlink_target(entry_path: Path) -> Path:
    """Resolve a symlink target canonically, even for relative or broken targets."""
    try:
        raw_target = os.readlink(entry_path)
    except OSError:
        return entry_path.resolve(strict=False)
    target_path = Path(raw_target)
    if not target_path.is_absolute():
        target_path = entry_path.parent / target_path
    return target_path.resolve(strict=False)


def _normalize_mount_entries(
    docker_mounts: Sequence[Mapping[str, Any] | str],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for entry in docker_mounts:
        if isinstance(entry, Mapping):
            src = str(entry.get("source", "")).strip()
            dst = str(entry.get("target", "")).strip()
            readonly = bool(entry.get("readonly", False))
            kind = str(entry.get("kind", "bind"))
            normalized.append(
                {
                    "source": src,
                    "target": dst,
                    "readonly": readonly,
                    "kind": kind,
                }
            )
            continue
        raw = str(entry).strip()
        if not raw:
            continue
        # Support "type=bind,source=...,target=...,readonly" or "source:target[:ro]"
        if "source=" in raw or "target=" in raw:
            fields: dict[str, Any] = {"source": "", "target": "", "readonly": False, "kind": "bind"}
            for chunk in raw.split(","):
                item = chunk.strip()
                if item.lower() in {"readonly", "ro"}:
                    fields["readonly"] = True
                elif "=" in item:
                    k, v = item.split("=", 1)
                    k_low = k.strip().lower()
                    if k_low in {"source", "src"}:
                        fields["source"] = v.strip()
                    elif k_low in {"target", "dst", "destination"}:
                        fields["target"] = v.strip()
                    elif k_low == "type":
                        fields["kind"] = v.strip()
            normalized.append(fields)
        else:
            parsed = _parse_mount_spec(raw, readonly=False)
            normalized.append(parsed)
    return normalized


def assert_anti_contamination_paths(
    workspace: Path | str,
    *,
    forbidden_paths: Sequence[Path | str] = (),
    docker_mounts: Sequence[Mapping[str, Any] | str] = (),
    patterns: Sequence[str] = BUILTIN_CONTAMINATION_PATTERNS,
    raise_on_violation: bool = False,
) -> dict[str, Any]:
    """Assert zero held-out/test/judge/answer-key paths overlap workspace or mounts.

    Checks:
    - Bidirectional ancestor/descendant overlap between canonical workspace and forbidden paths.
    - Workspace entries (files, dirs, symlinks) matching built-in contamination patterns.
    - Symlink targets inside the workspace overlapping forbidden paths or patterns.
    - Docker bind-mount ``source`` and ``target`` paths against forbidden paths and patterns.
    """
    ws_resolved = _canonical_path(workspace)
    forbidden_resolved: list[Path] = [_canonical_path(p) for p in forbidden_paths if str(p).strip()]
    normalized_mounts = _normalize_mount_entries(docker_mounts)
    active_patterns = tuple(str(p) for p in patterns if str(p).strip())
    violations: list[dict[str, Any]] = []

    # 1. Check workspace vs forbidden paths overlap in both directions.
    for fp in forbidden_resolved:
        if _paths_overlap(ws_resolved, fp):
            violations.append(
                {
                    "kind": "workspace_forbidden_overlap",
                    "workspace": str(ws_resolved),
                    "forbidden_path": str(fp),
                    "message": f"Workspace '{ws_resolved}' overlaps forbidden path '{fp}'.",
                }
            )

    # 2. Walk workspace for contamination pattern names and symlinks.
    if ws_resolved.exists() and ws_resolved.is_dir():
        for dirpath, dirnames, filenames in os.walk(ws_resolved, followlinks=False):
            current = Path(dirpath)
            for name in list(dirnames) + list(filenames):
                entry = current / name
                rel = ""
                try:
                    rel = str(entry.relative_to(ws_resolved)).replace("\\", "/")
                except ValueError:
                    rel = name
                matched = _match_contamination_pattern(name, active_patterns)
                if matched:
                    violations.append(
                        {
                            "kind": "workspace_contamination_pattern",
                            "path": str(entry),
                            "relative_path": rel,
                            "pattern": matched,
                            "message": f"Workspace entry '{rel}' matches contamination pattern '{matched}'.",
                        }
                    )
                if entry.is_symlink():
                    target = _resolve_symlink_target(entry)
                    for fp in forbidden_resolved:
                        if _paths_overlap(target, fp):
                            violations.append(
                                {
                                    "kind": "workspace_symlink_forbidden_overlap",
                                    "path": str(entry),
                                    "relative_path": rel,
                                    "target": str(target),
                                    "forbidden_path": str(fp),
                                    "message": (
                                        f"Symlink '{rel}' targets '{target}', "
                                        f"which overlaps forbidden path '{fp}'."
                                    ),
                                }
                            )
                    target_pat = _match_contamination_pattern(str(target), active_patterns)
                    if target_pat:
                        violations.append(
                            {
                                "kind": "workspace_symlink_contamination_pattern",
                                "path": str(entry),
                                "relative_path": rel,
                                "target": str(target),
                                "pattern": target_pat,
                                "message": (
                                    f"Symlink '{rel}' targets '{target}', "
                                    f"matching contamination pattern '{target_pat}'."
                                ),
                            }
                        )
    elif ws_resolved.is_symlink():
        target = _resolve_symlink_target(ws_resolved)
        for fp in forbidden_resolved:
            if _paths_overlap(target, fp):
                violations.append(
                    {
                        "kind": "workspace_symlink_forbidden_overlap",
                        "path": str(ws_resolved),
                        "target": str(target),
                        "forbidden_path": str(fp),
                        "message": f"Workspace symlink targets forbidden path '{fp}'.",
                    }
                )

    # 3. Check Docker bind-mount source and target paths.
    for idx, mount in enumerate(normalized_mounts):
        src_raw = mount.get("source", "")
        dst_raw = mount.get("target", "")
        if src_raw:
            src_resolved = _canonical_path(src_raw)
            src_pat = _match_contamination_pattern(src_raw, active_patterns) or _match_contamination_pattern(
                str(src_resolved), active_patterns
            )
            if src_pat:
                violations.append(
                    {
                        "kind": "docker_mount_source_contamination_pattern",
                        "mount_index": idx,
                        "source": str(src_resolved),
                        "target": dst_raw,
                        "pattern": src_pat,
                        "message": f"Docker mount source '{src_resolved}' matches contamination pattern '{src_pat}'.",
                    }
                )
            for fp in forbidden_resolved:
                if _paths_overlap(src_resolved, fp):
                    violations.append(
                        {
                            "kind": "docker_mount_source_forbidden_overlap",
                            "mount_index": idx,
                            "source": str(src_resolved),
                            "target": dst_raw,
                            "forbidden_path": str(fp),
                            "message": f"Docker mount source '{src_resolved}' overlaps forbidden path '{fp}'.",
                        }
                    )
            src_path_obj = Path(src_raw).expanduser()
            if src_path_obj.is_symlink():
                sym_target = _resolve_symlink_target(src_path_obj)
                for fp in forbidden_resolved:
                    if _paths_overlap(sym_target, fp):
                        violations.append(
                            {
                                "kind": "docker_mount_symlink_forbidden_overlap",
                                "mount_index": idx,
                                "source": str(src_path_obj),
                                "target": str(sym_target),
                                "forbidden_path": str(fp),
                                "message": f"Docker mount symlink targets forbidden path '{fp}'.",
                            }
                        )
        if dst_raw:
            dst_pat = _match_contamination_pattern(dst_raw, active_patterns)
            if dst_pat:
                violations.append(
                    {
                        "kind": "docker_mount_target_contamination_pattern",
                        "mount_index": idx,
                        "source": src_raw,
                        "target": dst_raw,
                        "pattern": dst_pat,
                        "message": f"Docker mount target '{dst_raw}' matches contamination pattern '{dst_pat}'.",
                    }
                )
            for fp in forbidden_resolved:
                if _paths_overlap(Path(dst_raw), fp):
                    violations.append(
                        {
                            "kind": "docker_mount_target_forbidden_overlap",
                            "mount_index": idx,
                            "source": src_raw,
                            "target": dst_raw,
                            "forbidden_path": str(fp),
                            "message": f"Docker mount target '{dst_raw}' overlaps forbidden path '{fp}'.",
                        }
                    )

    clean = len(violations) == 0
    attestation: dict[str, Any] | None = None
    if clean:
        attestation_body = {
            "schema_version": SCHEMA_VERSION,
            "canonical_workspace": str(ws_resolved),
            "checked_mounts": normalized_mounts,
            "forbidden_paths": sorted(str(p) for p in forbidden_resolved),
            "builtin_patterns": list(active_patterns),
            "clean": True,
        }
        canonical_json = json.dumps(attestation_body, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        attestation = {
            **attestation_body,
            "timestamp": _utc_now_iso(),
            "sha256": digest,
        }

    report: dict[str, Any] = {
        "ok": clean,
        "clean": clean,
        "canonical_workspace": str(ws_resolved),
        "forbidden_paths": sorted(str(p) for p in forbidden_resolved),
        "checked_mounts": normalized_mounts,
        "violations": violations,
        "anti_contamination_attestation": attestation,
    }
    if not clean and raise_on_violation:
        raise AntiContaminationError(report)
    return report


def resolve_model_matrix(
    *,
    same_model: str | None = None,
    heterogeneous: bool = False,
    cwd: Path | str | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the 6-tier model matrix preset dynamically via ``scripts/config_loader.py``."""
    same_raw = str(same_model).strip() if same_model is not None else ""
    if same_raw and heterogeneous:
        raise ValueError("--same-model and --heterogeneous are mutually exclusive.")

    cl = _load_config_loader()
    loaded = cfg if cfg is not None else cl.load_config(cwd=cwd)
    banned_substrings = list(cl.resolve_banned_substrings(allow_l0=False, cfg=loaded))

    if same_raw:
        resolved = cl.resolve_model_alias(same_raw, loaded)
        is_banned, sub = cl.is_model_banned(resolved, allow_l0=False, cfg=loaded)
        if is_banned:
            raise ValueError(
                f"Model '{resolved}' (requested via --same-model '{same_raw}') "
                f"is banned by policy substring '{sub}'."
            )
        matrix = {tier: resolved for tier in ORG_TIERS}
        return {
            "preset": "same_model",
            "same_model": resolved,
            "model_matrix": matrix,
            "banned_substrings": banned_substrings,
        }

    matrix = {}
    for tier in ORG_TIERS:
        matrix[tier] = cl.resolve_model(tier, cfg=loaded)
    return {
        "preset": "heterogeneous",
        "same_model": None,
        "model_matrix": matrix,
        "banned_substrings": banned_substrings,
    }


def _parse_mount_spec(spec: str, *, readonly: bool = True) -> dict[str, Any]:
    raw = str(spec).strip()
    if not raw:
        raise ValueError("Empty mount specification.")
    # Handle Windows drive letters (e.g. C:\foo\bar:/inputs/bar) cleanly.
    src = raw
    dst = ""
    if len(raw) >= 3 and raw[1] == ":" and raw[2] in ("\\", "/"):
        # Search for separator ':' after drive letter.
        rest = raw[2:]
        if ":" in rest:
            src_rest, dst = rest.split(":", 1)
            src = raw[:2] + src_rest
    elif ":" in raw:
        src, dst = raw.split(":", 1)

    src_path = _canonical_path(src)
    if not dst.strip():
        dst = f"/inputs/{src_path.name or 'mount'}"
    return {
        "source": str(src_path),
        "target": dst.strip(),
        "readonly": bool(readonly),
        "kind": "bind",
    }


def build_docker_mount_specs(
    workspace: Path | str,
    *,
    ro_mounts: Sequence[str] = (),
    scratch_dir: Path | str | None = None,
    network: str = "none",
) -> dict[str, Any]:
    """Build isolated Docker bind-mount specifications and CLI arguments."""
    ws_resolved = _canonical_path(workspace)
    mounts: list[dict[str, Any]] = [
        {
            "source": str(ws_resolved),
            "target": "/workspace",
            "readonly": False,
            "kind": "bind",
        }
    ]
    for spec in ro_mounts:
        if str(spec).strip():
            mounts.append(_parse_mount_spec(spec, readonly=True))
    if scratch_dir is not None and str(scratch_dir).strip():
        mounts.append(
            {
                "source": str(_canonical_path(scratch_dir)),
                "target": "/scratch",
                "readonly": False,
                "kind": "bind",
            }
        )

    docker_args: list[str] = ["--network", str(network or "none")]
    for m in mounts:
        mount_str = f"type=bind,source={m['source']},target={m['target']}"
        if m.get("readonly"):
            mount_str += ",readonly"
        docker_args.extend(["--mount", mount_str])

    return {
        "network": str(network or "none"),
        "mounts": mounts,
        "docker_args": docker_args,
    }


def _find_git_main_repo_for_worktree(worktree_path: Path) -> Path | None:
    """Resolve the owning main git repo for a linked worktree without mutating it."""
    if not worktree_path.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree_path), "rev-parse", "--git-common-dir"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15.0,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common_dir = Path(proc.stdout.strip())
            if not common_dir.is_absolute():
                common_dir = (worktree_path / common_dir).resolve(strict=False)
            else:
                common_dir = common_dir.resolve(strict=False)
            if common_dir.name == ".git":
                return common_dir.parent
            return common_dir
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def cleanup_temp_worktrees(worktree_paths: Sequence[Path | str]) -> list[dict[str, Any]]:
    """Remove temporary eval git worktrees via ``git worktree remove --force``."""
    receipts: list[dict[str, Any]] = []
    for raw_path in worktree_paths:
        if not str(raw_path).strip():
            continue
        wt = _canonical_path(raw_path)
        repo_root = _find_git_main_repo_for_worktree(wt)
        cmd = (
            ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt)]
            if repo_root is not None
            else ["git", "worktree", "remove", "--force", str(wt)]
        )
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=30.0,
                **windows_silent_subprocess_kwargs(),
            )
            receipts.append(
                {
                    "path": str(wt),
                    "repo_root": str(repo_root) if repo_root is not None else None,
                    "ok": proc.returncode == 0,
                    "command": cmd,
                    "exit_code": int(proc.returncode),
                    "stdout": proc.stdout.strip(),
                    "stderr": proc.stderr.strip(),
                }
            )
        except (OSError, subprocess.SubprocessError) as exc:
            receipts.append(
                {
                    "path": str(wt),
                    "repo_root": str(repo_root) if repo_root is not None else None,
                    "ok": False,
                    "command": cmd,
                    "exit_code": -1,
                    "stdout": "",
                    "stderr": "",
                    "error": str(exc),
                }
            )
    return receipts


def retire_sibling_conversations(
    sibling_cids: Sequence[str],
    *,
    retire_hook: Callable[[str], Any] | None = None,
) -> list[dict[str, Any]]:
    """Retire registered sibling-repo conversations via hook or ``fractalpus bus retire``."""
    receipts: list[dict[str, Any]] = []
    for raw_cid in sibling_cids:
        cid = str(raw_cid).strip()
        if not cid:
            continue
        if retire_hook is not None:
            try:
                hook_result = retire_hook(cid)
                ok = True
                if isinstance(hook_result, bool):
                    ok = hook_result
                elif isinstance(hook_result, Mapping) and "ok" in hook_result:
                    ok = bool(hook_result["ok"])
                receipts.append(
                    {
                        "conversation_id": cid,
                        "ok": ok,
                        "mode": "hook",
                        "result": hook_result,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                receipts.append(
                    {
                        "conversation_id": cid,
                        "ok": False,
                        "mode": "hook",
                        "error": str(exc),
                    }
                )
            continue

        cmd = [
            sys.executable,
            "-m",
            "fractalpus",
            "bus",
            "retire",
            "--conversation-id",
            cid,
            "--archive",
            "--no-recursive",
        ]
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=30.0,
                **windows_silent_subprocess_kwargs(),
            )
            receipts.append(
                {
                    "conversation_id": cid,
                    "ok": proc.returncode == 0,
                    "mode": "cli",
                    "command": cmd,
                    "exit_code": int(proc.returncode),
                    "stdout": proc.stdout.strip(),
                    "stderr": proc.stderr.strip(),
                }
            )
        except (OSError, subprocess.SubprocessError) as exc:
            receipts.append(
                {
                    "conversation_id": cid,
                    "ok": False,
                    "mode": "cli",
                    "command": cmd,
                    "exit_code": -1,
                    "stdout": "",
                    "stderr": "",
                    "error": str(exc),
                }
            )
    return receipts


def _extract_metrics_from_stdout(stdout: str) -> dict[str, float | int]:
    """Best-effort extraction of token/cost metrics from JSON stdout."""
    extracted: dict[str, float | int] = {}
    text = (stdout or "").strip()
    if not text:
        return extracted
    candidates = [text] + [line.strip() for line in reversed(text.splitlines()) if line.strip().startswith("{")]
    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except ValueError:
            continue
        if not isinstance(parsed, dict):
            continue
        for key in ("input_tokens", "output_tokens"):
            val = parsed.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                extracted[key] = int(val)
        for key in ("total_cost_usd", "cost_usd"):
            val = parsed.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                extracted["total_cost_usd"] = float(val)
                break
        if extracted:
            break
    return extracted


def _parse_command_argv(command: str | Sequence[str]) -> list[str]:
    if isinstance(command, str):
        return shlex.split(command, posix=(os.name != "nt"))
    return [str(part) for part in command]


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Compute percentile via linear interpolation on already-sorted values."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (n - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    frac = rank - lo
    return float(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]))


def init_eval_workspace(
    workspace: Path | str,
    *,
    same_model: str | None = None,
    heterogeneous: bool = False,
    forbidden_paths: Sequence[Path | str] = (),
    ro_mounts: Sequence[str] = (),
    scratch_dir: Path | str | None = None,
    network: str = "none",
    cwd: Path | str | None = None,
) -> dict[str, Any]:
    """Initialize a standalone eval workspace and write ``eval_config.json``."""
    ws_path = _canonical_path(workspace)
    mount_spec = build_docker_mount_specs(
        ws_path,
        ro_mounts=ro_mounts,
        scratch_dir=scratch_dir,
        network=network,
    )
    ac_report = assert_anti_contamination_paths(
        ws_path,
        forbidden_paths=forbidden_paths,
        docker_mounts=mount_spec["mounts"],
        raise_on_violation=False,
    )
    if not ac_report["clean"]:
        return {
            "ok": False,
            "command": "init",
            "workspace": str(ws_path),
            "error": "Anti-contamination path assertion failed.",
            "violations": ac_report["violations"],
            "anti_contamination_attestation": None,
        }

    try:
        matrix_info = resolve_model_matrix(
            same_model=same_model,
            heterogeneous=heterogeneous,
            cwd=cwd or ws_path,
        )
    except ValueError as exc:
        return {
            "ok": False,
            "command": "init",
            "workspace": str(ws_path),
            "error": str(exc),
        }

    ws_path.mkdir(parents=True, exist_ok=True)
    config_path = ws_path / "eval_config.json"
    eval_config = {
        "schema_version": SCHEMA_VERSION,
        "workspace": str(ws_path),
        "preset": matrix_info["preset"],
        "same_model": matrix_info["same_model"],
        "model_matrix": matrix_info["model_matrix"],
        "banned_substrings": matrix_info["banned_substrings"],
        "forbidden_paths": ac_report["forbidden_paths"],
        "docker_mounts": mount_spec,
        "anti_contamination_attestation": ac_report["anti_contamination_attestation"],
        "created_at": _utc_now_iso(),
    }
    config_path.write_text(json.dumps(eval_config, indent=2) + "\n", encoding="utf-8", newline="\n")
    return {
        "ok": True,
        "command": "init",
        "workspace": str(ws_path),
        "eval_config_path": str(config_path),
        **eval_config,
    }


def run_eval(
    workspace: Path | str,
    *,
    task_id: str | None = None,
    runs_dir: Path | str | None = None,
    same_model: str | None = None,
    heterogeneous: bool = False,
    forbidden_paths: Sequence[Path | str] = (),
    ro_mounts: Sequence[str] = (),
    scratch_dir: Path | str | None = None,
    network: str = "none",
    dry_run: bool = False,
    command: str | Sequence[str] | None = None,
    temp_worktrees: Sequence[Path | str] = (),
    sibling_cids: Sequence[str] = (),
    retire_hook: Callable[[str], Any] | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_usd: float | None = None,
    cwd: Path | str | None = None,
) -> dict[str, Any]:
    """Run (or dry-run) an isolated eval with anti-contamination checks and ``finally`` cleanup."""
    ws_path = _canonical_path(workspace)
    resolved_runs_dir = _canonical_path(runs_dir) if runs_dir else (ws_path / ".eval_runs")
    run_id = f"run-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    effective_task_id = str(task_id).strip() if task_id else run_id

    mount_spec = build_docker_mount_specs(
        ws_path,
        ro_mounts=ro_mounts,
        scratch_dir=scratch_dir,
        network=network,
    )
    ac_report: dict[str, Any] = {
        "ok": False,
        "clean": False,
        "violations": [],
        "anti_contamination_attestation": None,
    }
    matrix_info: dict[str, Any] | None = None
    exit_code = 1
    passed = False
    ok = False
    status = "error"
    duration_ms = 0.0
    stdout_text = ""
    stderr_text = ""
    error_msg: str | None = None
    metrics: dict[str, float | int] = {
        "input_tokens": int(input_tokens) if input_tokens is not None else 0,
        "output_tokens": int(output_tokens) if output_tokens is not None else 0,
        "total_cost_usd": float(cost_usd) if cost_usd is not None else 0.0,
    }
    worktree_cleanup_receipts: list[dict[str, Any]] = []
    retirement_receipts: list[dict[str, Any]] = []
    receipt_path: Path | None = None

    try:
        ac_report = assert_anti_contamination_paths(
            ws_path,
            forbidden_paths=forbidden_paths,
            docker_mounts=mount_spec["mounts"],
            raise_on_violation=False,
        )
        if not ac_report["clean"]:
            status = "contamination_rejected"
            exit_code = 2
            error_msg = "Anti-contamination path assertion failed."
        else:
            matrix_info = resolve_model_matrix(
                same_model=same_model,
                heterogeneous=heterogeneous,
                cwd=cwd or ws_path,
            )
            if dry_run or not command:
                status = "dry_run" if dry_run else "validated"
                exit_code = 0
                passed = True
                ok = True
            else:
                argv = _parse_command_argv(command)
                t0 = time.perf_counter()
                try:
                    proc = subprocess.run(
                        argv,
                        cwd=str(ws_path) if ws_path.is_dir() else None,
                        check=False,
                        capture_output=True,
                        text=True,
                        **windows_silent_subprocess_kwargs(),
                    )
                    duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    exit_code = int(proc.returncode)
                    stdout_text = proc.stdout
                    stderr_text = proc.stderr
                    parsed_metrics = _extract_metrics_from_stdout(stdout_text)
                    if input_tokens is None and "input_tokens" in parsed_metrics:
                        metrics["input_tokens"] = int(parsed_metrics["input_tokens"])
                    if output_tokens is None and "output_tokens" in parsed_metrics:
                        metrics["output_tokens"] = int(parsed_metrics["output_tokens"])
                    if cost_usd is None and "total_cost_usd" in parsed_metrics:
                        metrics["total_cost_usd"] = float(parsed_metrics["total_cost_usd"])
                    passed = exit_code == 0
                    ok = passed
                    status = "passed" if passed else "failed"
                except (OSError, subprocess.SubprocessError) as exc:
                    duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    exit_code = 1
                    passed = False
                    ok = False
                    status = "error"
                    error_msg = str(exc)
    except ValueError as exc:
        status = "invalid_config"
        exit_code = 2
        ok = False
        passed = False
        error_msg = str(exc)
    except Exception as exc:  # noqa: BLE001
        status = "error"
        exit_code = 1
        ok = False
        passed = False
        error_msg = str(exc)
    finally:
        worktree_cleanup_receipts = cleanup_temp_worktrees(temp_worktrees)
        retirement_receipts = retire_sibling_conversations(
            sibling_cids,
            retire_hook=retire_hook,
        )
        receipt: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "task_id": effective_task_id,
            "workspace": str(ws_path),
            "status": status,
            "ok": ok,
            "passed": passed,
            "exit_code": exit_code,
            "dry_run": bool(dry_run),
            "duration_ms": duration_ms,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "error": error_msg,
            "input_tokens": metrics["input_tokens"],
            "output_tokens": metrics["output_tokens"],
            "total_cost_usd": round(float(metrics["total_cost_usd"]), 6),
            "preset": matrix_info["preset"] if matrix_info else None,
            "same_model": matrix_info["same_model"] if matrix_info else None,
            "model_matrix": matrix_info["model_matrix"] if matrix_info else None,
            "docker_mounts": mount_spec,
            "anti_contamination_clean": bool(ac_report.get("clean")),
            "anti_contamination_attestation": ac_report.get("anti_contamination_attestation"),
            "violations": list(ac_report.get("violations") or ()),
            "worktree_cleanup_receipts": worktree_cleanup_receipts,
            "retirement_receipts": retirement_receipts,
            "timestamp": _utc_now_iso(),
        }
        try:
            resolved_runs_dir.mkdir(parents=True, exist_ok=True)
            receipt_path = resolved_runs_dir / f"{run_id}.json"
            receipt_path.write_text(
                json.dumps(receipt, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            receipt["receipt_path"] = str(receipt_path)
        except OSError as write_exc:
            receipt["receipt_write_error"] = str(write_exc)

    return receipt


def harvest_eval_runs(
    runs_dir: Path | str,
    *,
    fmt: str = "json",
    out_path: Path | str | None = None,
) -> dict[str, Any]:
    """Aggregate per-run receipt JSON files into a unified JSON or JSONL telemetry bundle."""
    rdir = _canonical_path(runs_dir)
    if fmt not in {"json", "jsonl"}:
        raise ValueError(f"Unsupported harvest format '{fmt}'. Expected 'json' or 'jsonl'.")

    receipt_files = sorted(rdir.glob("*.json")) if rdir.is_dir() else []
    runs: list[dict[str, Any]] = []
    durations: list[float] = []
    total_input_tokens = 0
    total_output_tokens = 0
    total_cost_usd = 0.0
    passed_count = 0
    failed_count = 0
    presets: dict[str, int] = {}
    same_model_runs = 0
    heterogeneous_runs = 0
    tier_maps: list[dict[str, Any]] = []
    per_run_audit: list[dict[str, Any]] = []
    all_ac_clean = True
    all_ret_clean = True
    all_wt_clean = True

    for fp in receipt_files:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue

        is_passed = bool(data.get("passed", data.get("ok", False)))
        if is_passed:
            passed_count += 1
        else:
            failed_count += 1

        dur = float(data.get("duration_ms", 0.0) or 0.0)
        durations.append(dur)

        in_tok = int(data.get("input_tokens", 0) or 0)
        out_tok = int(data.get("output_tokens", 0) or 0)
        cost = float(data.get("total_cost_usd", data.get("cost_usd", 0.0)) or 0.0)
        total_input_tokens += in_tok
        total_output_tokens += out_tok
        total_cost_usd += cost

        preset = data.get("preset")
        if preset:
            preset_str = str(preset)
            presets[preset_str] = presets.get(preset_str, 0) + 1
            if preset_str == "same_model":
                same_model_runs += 1
            elif preset_str == "heterogeneous":
                heterogeneous_runs += 1

        model_matrix = data.get("model_matrix")
        if isinstance(model_matrix, dict):
            tier_maps.append(
                {
                    "run_id": data.get("run_id") or fp.stem,
                    "preset": preset,
                    "same_model": data.get("same_model"),
                    "model_matrix": model_matrix,
                }
            )

        ac_clean = bool(data.get("anti_contamination_clean", False))
        if not ac_clean:
            all_ac_clean = False
        ret_receipts = list(data.get("retirement_receipts") or ())
        ret_clean = all(bool(r.get("ok", False)) for r in ret_receipts)
        if not ret_clean:
            all_ret_clean = False
        wt_receipts = list(data.get("worktree_cleanup_receipts") or ())
        wt_clean = all(bool(r.get("ok", False)) for r in wt_receipts)
        if not wt_clean:
            all_wt_clean = False

        att = data.get("anti_contamination_attestation")
        per_run_audit.append(
            {
                "run_id": data.get("run_id") or fp.stem,
                "task_id": data.get("task_id") or fp.stem,
                "anti_contamination_clean": ac_clean,
                "anti_contamination_sha256": att.get("sha256") if isinstance(att, dict) else None,
                "retirements_count": len(ret_receipts),
                "retirements_clean": ret_clean,
                "worktree_cleanups_count": len(wt_receipts),
                "worktree_cleanups_clean": wt_clean,
            }
        )

        runs.append(
            {
                "run_id": data.get("run_id") or fp.stem,
                "task_id": data.get("task_id") or fp.stem,
                "passed": is_passed,
                "status": data.get("status"),
                "exit_code": data.get("exit_code"),
                "duration_ms": dur,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "total_cost_usd": round(cost, 6),
                "preset": preset,
                "same_model": data.get("same_model"),
                "anti_contamination_clean": ac_clean,
                "retirements_clean": ret_clean,
                "worktree_cleanups_clean": wt_clean,
                "source_file": str(fp),
            }
        )

    total_runs = len(runs)
    durations_sorted = sorted(durations)
    total_dur = round(sum(durations_sorted), 3)
    mean_dur = round(total_dur / total_runs, 3) if total_runs > 0 else 0.0
    p50_dur = round(_percentile(durations_sorted, 50.0), 3)
    p95_dur = round(_percentile(durations_sorted, 95.0), 3)
    pass_rate = round(passed_count / total_runs, 6) if total_runs > 0 else 0.0

    bundle: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "runs_dir": str(rdir),
        "total_runs": total_runs,
        "passed": passed_count,
        "failed": failed_count,
        "pass_rate": pass_rate,
        "latency": {
            "total_duration_ms": total_dur,
            "mean_duration_ms": mean_dur,
            "p50_duration_ms": p50_dur,
            "p95_duration_ms": p95_dur,
        },
        "cost": {
            "input_tokens": total_input_tokens,
            "output_tokens": total_output_tokens,
            "total_cost_usd": round(total_cost_usd, 6),
        },
        "models": {
            "presets": presets,
            "same_model_runs": same_model_runs,
            "heterogeneous_runs": heterogeneous_runs,
            "tier_maps": tier_maps,
        },
        "audit": {
            "all_anti_contamination_clean": all_ac_clean if total_runs > 0 else True,
            "all_retirements_clean": all_ret_clean if total_runs > 0 else True,
            "all_worktree_cleanups_clean": all_wt_clean if total_runs > 0 else True,
            "per_run_audit": per_run_audit,
        },
        "runs": runs,
        "harvested_at": _utc_now_iso(),
    }

    if out_path is not None and str(out_path).strip():
        target = _canonical_path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "jsonl":
            lines = [json.dumps({"record_type": "run", **r}, sort_keys=True) for r in runs]
            summary_row = {k: v for k, v in bundle.items() if k != "runs"}
            lines.append(json.dumps({"record_type": "summary", **summary_row}, sort_keys=True))
            target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        else:
            target.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8", newline="\n")
        bundle["out_path"] = str(target)

    return bundle


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus eval",
        description="First-class standalone eval ergonomics harness (init | run | harvest).",
    )
    sub = parser.add_subparsers(dest="eval_command")

    p_init = sub.add_parser("init", help="Initialize an anti-contaminated eval workspace and eval_config.json.")
    p_init.add_argument("--workspace", required=True, help="Target eval workspace directory.")
    p_init_mode = p_init.add_mutually_exclusive_group()
    p_init_mode.add_argument("--same-model", dest="same_model", default=None, help="Pin all 6 org tiers to one model.")
    p_init_mode.add_argument("--heterogeneous", action="store_true", help="Use configured multi-tier routing matrix.")
    p_init.add_argument(
        "--forbidden-path",
        "--held-out-path",
        dest="forbidden_paths",
        action="append",
        default=[],
        help="Forbidden or held-out path that must not overlap workspace/mounts (repeatable).",
    )
    p_init.add_argument(
        "--ro-mount",
        dest="ro_mounts",
        action="append",
        default=[],
        help="Read-only Docker bind mount spec 'src[:target]' (repeatable).",
    )
    p_init.add_argument("--scratch-dir", dest="scratch_dir", default=None, help="Optional isolated writable scratch dir.")
    p_init.add_argument("--network", default="none", help="Docker network mode (default: none).")
    p_init.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_run = sub.add_parser("run", help="Run or dry-run an isolated eval with try/finally cleanup.")
    p_run.add_argument("--workspace", required=True, help="Target eval workspace directory.")
    p_run.add_argument("--task-id", dest="task_id", default=None, help="Optional task identifier for telemetry.")
    p_run.add_argument("--runs-dir", dest="runs_dir", default=None, help="Directory to write per-run receipt JSON.")
    p_run_mode = p_run.add_mutually_exclusive_group()
    p_run_mode.add_argument("--same-model", dest="same_model", default=None, help="Pin all 6 org tiers to one model.")
    p_run_mode.add_argument("--heterogeneous", action="store_true", help="Use configured multi-tier routing matrix.")
    p_run.add_argument(
        "--forbidden-path",
        "--held-out-path",
        dest="forbidden_paths",
        action="append",
        default=[],
        help="Forbidden or held-out path that must not overlap workspace/mounts (repeatable).",
    )
    p_run.add_argument(
        "--ro-mount",
        dest="ro_mounts",
        action="append",
        default=[],
        help="Read-only Docker bind mount spec 'src[:target]' (repeatable).",
    )
    p_run.add_argument("--scratch-dir", dest="scratch_dir", default=None, help="Optional isolated writable scratch dir.")
    p_run.add_argument("--network", default="none", help="Docker network mode (default: none).")
    p_run.add_argument("--dry-run", dest="dry_run", action="store_true", help="Validate and emit receipt without executing command.")
    p_run.add_argument("--command", default=None, help="Optional runner command string to execute inside workspace.")
    p_run.add_argument(
        "--temp-worktree",
        dest="temp_worktrees",
        action="append",
        default=[],
        help="Temporary eval git worktree to remove in finally via git worktree remove --force (repeatable).",
    )
    p_run.add_argument(
        "--sibling-cid",
        dest="sibling_cids",
        action="append",
        default=[],
        help="Sibling-repo conversation ID to retire in finally (repeatable).",
    )
    p_run.add_argument("--input-tokens", dest="input_tokens", type=int, default=None, help="Optional input token count.")
    p_run.add_argument("--output-tokens", dest="output_tokens", type=int, default=None, help="Optional output token count.")
    p_run.add_argument("--cost-usd", dest="cost_usd", type=float, default=None, help="Optional dollar cost USD.")
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_harvest = sub.add_parser("harvest", help="Aggregate per-run eval receipts into JSON or JSONL telemetry.")
    p_harvest.add_argument("--runs-dir", dest="runs_dir", required=True, help="Directory containing per-run receipt JSON files.")
    p_harvest.add_argument("--format", dest="fmt", choices=("json", "jsonl"), default="json", help="Output format.")
    p_harvest.add_argument("--out", dest="out_path", default=None, help="Optional output file path.")
    p_harvest.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or (raw == ["--json"]):
        payload = {
            "ok": False,
            "error": "Missing eval subcommand. Expected one of: init, run, harvest.",
            "subcommands": list(SUBCOMMANDS),
        }
        if "--json" in raw:
            print(json.dumps(payload, indent=2))
        else:
            print(
                "usage: fractalpus eval {init,run,harvest} ...\n"
                "error: missing eval subcommand (expected: init, run, harvest)",
                file=sys.stderr,
            )
        return 2

    parser = _build_parser()
    try:
        args = parser.parse_args(raw)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    subcmd = getattr(args, "eval_command", None)
    if subcmd == "init":
        result = init_eval_workspace(
            args.workspace,
            same_model=args.same_model,
            heterogeneous=bool(args.heterogeneous),
            forbidden_paths=args.forbidden_paths,
            ro_mounts=args.ro_mounts,
            scratch_dir=args.scratch_dir,
            network=args.network,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        elif result.get("ok"):
            print(f"eval init ok workspace={result['workspace']} config={result['eval_config_path']} preset={result['preset']}")
        else:
            print(result.get("error", "eval init failed"), file=sys.stderr)
        return 0 if result.get("ok") else 2

    if subcmd == "run":
        result = run_eval(
            args.workspace,
            task_id=args.task_id,
            runs_dir=args.runs_dir,
            same_model=args.same_model,
            heterogeneous=bool(args.heterogeneous),
            forbidden_paths=args.forbidden_paths,
            ro_mounts=args.ro_mounts,
            scratch_dir=args.scratch_dir,
            network=args.network,
            dry_run=bool(args.dry_run),
            command=args.command,
            temp_worktrees=args.temp_worktrees,
            sibling_cids=args.sibling_cids,
            input_tokens=args.input_tokens,
            output_tokens=args.output_tokens,
            cost_usd=args.cost_usd,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        elif result.get("ok"):
            print(
                f"eval run ok status={result['status']} run_id={result['run_id']} "
                f"duration_ms={result['duration_ms']}"
            )
        else:
            print(result.get("error") or f"eval run failed status={result['status']}", file=sys.stderr)
        return 0 if result.get("ok") else int(result.get("exit_code") or 1)

    if subcmd == "harvest":
        try:
            bundle = harvest_eval_runs(args.runs_dir, fmt=args.fmt, out_path=args.out_path)
        except ValueError as exc:
            err_payload = {"ok": False, "error": str(exc)}
            if args.json or args.fmt == "json":
                print(json.dumps(err_payload, indent=2))
            else:
                print(str(exc), file=sys.stderr)
            return 2

        if args.out_path:
            if args.json:
                print(json.dumps(bundle, indent=2))
            else:
                print(
                    f"eval harvest ok total={bundle['total_runs']} "
                    f"pass_rate={bundle['pass_rate']} out={bundle['out_path']}"
                )
        elif args.fmt == "jsonl":
            for run in bundle["runs"]:
                print(json.dumps({"record_type": "run", **run}, sort_keys=True))
            summary_row = {k: v for k, v in bundle.items() if k != "runs"}
            print(json.dumps({"record_type": "summary", **summary_row}, sort_keys=True))
        else:
            print(json.dumps(bundle, indent=2))
        return 0

    payload = {
        "ok": False,
        "error": f"Unknown eval subcommand: {subcmd!r}. Expected one of: init, run, harvest.",
        "subcommands": list(SUBCOMMANDS),
    }
    print(json.dumps(payload, indent=2), file=sys.stderr)
    return 2


__all__ = [
    "BUILTIN_CONTAMINATION_PATTERNS",
    "ORG_TIERS",
    "SCHEMA_VERSION",
    "SUBCOMMANDS",
    "AntiContaminationError",
    "assert_anti_contamination_paths",
    "build_docker_mount_specs",
    "cleanup_temp_worktrees",
    "harvest_eval_runs",
    "init_eval_workspace",
    "main",
    "resolve_model_matrix",
    "retire_sibling_conversations",
    "run_eval",
]
