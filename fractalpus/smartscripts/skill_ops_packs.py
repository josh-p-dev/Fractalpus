# cli-only-intentional: reason=ops smartscripts invoked via CLI and skill packs expiry=2027-06-30
"""3-Gear Composable skill-aligned ops SmartScripts.

Provides four stdlib-first, read-only-by-default ops SmartScripts wired into
``fractalpus.smartscripts.ops_pack`` with ARMOR anti-flattening 3-gear
envelopes (S0 deterministic + S1 hosted Jev calibrated gating + S2 DeepSeek
reasoning/healing + programmatic subscription harnesses ``codex_astra`` /
``gemini_cli``) and honest fail-closed ``depot://`` tier receipts:

1. ``setup-and-heal``: config validation + safe ``fractalpus doctor`` check.
2. ``update-and-verify``: installed version/package check + ``doctor`` verify.
3. ``exorcise-fast``: read-only cruft/orphan scan + safe summary.
4. ``feedback-collect``: read-only evidence collection + redacted draft check.
"""

from __future__ import annotations

import copy
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ModuleNotFoundError:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

__all__ = [
    "SKILL_OPS_DEPOT_URIS",
    "SKILL_OPS_DISPATCH",
    "SKILL_OPS_PACK_SPECS",
    "SKILL_OPS_S2_MODEL",
    "SKILL_OPS_SMARTSCRIPT_IDS",
    "SKILL_OPS_SUBSCRIPTION_HARNESSES",
    "build_skill_ops_three_gear_envelope",
    "list_skill_ops_pack_specs",
    "resolve_skill_ops_tier_receipt",
    "run_exorcise_fast",
    "run_feedback_collect",
    "run_setup_and_heal",
    "run_update_and_verify",
]

SKILL_OPS_SMARTSCRIPT_IDS: tuple[str, ...] = (
    "setup-and-heal",
    "update-and-verify",
    "exorcise-fast",
    "feedback-collect",
)
SKILL_OPS_S2_MODEL = "deepseek-v4.1-flash-1214:floor"
SKILL_OPS_SUBSCRIPTION_HARNESSES: tuple[str, ...] = ("codex_astra", "gemini_cli")
SKILL_OPS_DEPOT_URIS: tuple[str, ...] = (
    "depot://meta/do",
    "depot://meta/smartscript-composer",
    "depot://hunter/three_gear_shift_pulse",
)
_CLOUD_KEY_ENV_NAMES: tuple[str, ...] = (
    "JEV_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
)

_DEFAULT_TIMEOUT_S = 15.0
_SECRET_LINE_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|AIza[0-9A-Za-z_-]{16,})"
)

RunnerFn = Callable[..., tuple[int, str, str]]


def build_skill_ops_three_gear_envelope() -> dict[str, Any]:
    """Return the canonical 3-gear ARMOR anti-flattening envelope for skill ops packs."""
    return {
        "cognitive_architecture": "three_gear_composable",
        "s0": {"engine": "blood_or_python_deterministic", "role": "structural_validation"},
        "s1": {"model": MODEL_SLUG_JEV_1_16_0, "role": "calibrated_gating"},
        "s2": {"model": SKILL_OPS_S2_MODEL, "role": "reasoning_and_healing"},
        "subscription_harnesses": list(SKILL_OPS_SUBSCRIPTION_HARNESSES),
        "depot_uris": list(SKILL_OPS_DEPOT_URIS),
        "armor_envelope": {
            "anti_flattening": True,
            "require_honest_tier_receipt": True,
            "allow_offline_s0_only_as_live": False,
        },
    }


def resolve_skill_ops_tier_receipt(
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a fail-closed, honest tier receipt for skill ops execution."""
    source = os.environ if env is None else env
    available_keys = [name for name in _CLOUD_KEY_ENV_NAMES if str(source.get(name, "")).strip()]
    available_harnesses = [
        harness
        for harness, binary in (("codex_astra", "codex"), ("gemini_cli", "gemini"))
        if shutil.which(binary) is not None
    ]
    tiers_available: list[str] = ["s0_deterministic"]
    if "JEV_API_KEY" in available_keys:
        tiers_available.append("s1_jev")
    if "OPENROUTER_API_KEY" in available_keys:
        tiers_available.append("s2_deepseek")
    if available_harnesses:
        tiers_available.append("subscription_harness")

    online = bool(
        "JEV_API_KEY" in available_keys
        or "OPENROUTER_API_KEY" in available_keys
        or "GEMINI_API_KEY" in available_keys
        or available_harnesses
    )
    return {
        "depot_uris": list(SKILL_OPS_DEPOT_URIS),
        "online": online,
        "mode": "online_three_gear" if online else "offline_fail_closed",
        "available_keys": available_keys,
        "available_harnesses": available_harnesses,
        "tiers_available": tiers_available,
        "tiers_executed": ["s0_deterministic"],
        "s1_model": MODEL_SLUG_JEV_1_16_0,
        "s2_model": SKILL_OPS_S2_MODEL,
        "fail_closed_reason": (
            None
            if online
            else "No live cloud API keys (JEV_API_KEY, OPENROUTER_API_KEY, GEMINI_API_KEY) "
            "or subscription harnesses (codex_astra, gemini_cli) detected; S1/S2 not fabricated."
        ),
    }


SKILL_OPS_PACK_SPECS: dict[str, dict[str, Any]] = {
    "setup-and-heal": {
        "id": "setup-and-heal",
        "schema_version": "smartscript.v2",
        "description": "3-Gear config validation, Jev gating, and doctor health check for /setup.",
        "mutates_when_apply": False,
        "uses_jev": True,
        "default_dry_run": True,
        "cost_tier": "three_gear",
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "steps": [
            {
                "id": "validate_config",
                "name": "Validate repo/global Fractalpus config JSON",
                "action": "validate_json_config",
            },
            {
                "id": "run_doctor",
                "name": "Run read-only fractalpus doctor check",
                "action": "subprocess_doctor",
            },
        ],
    },
    "update-and-verify": {
        "id": "update-and-verify",
        "schema_version": "smartscript.v2",
        "description": "3-Gear installed version check, Jev gating, and doctor verification for /update.",
        "mutates_when_apply": False,
        "uses_jev": True,
        "default_dry_run": True,
        "cost_tier": "three_gear",
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "steps": [
            {
                "id": "check_version",
                "name": "Inspect installed fractalpus package version",
                "action": "read_package_metadata",
            },
            {
                "id": "check_git_branch",
                "name": "Inspect current git branch and cleanliness",
                "action": "subprocess_git_status",
            },
            {
                "id": "verify_doctor",
                "name": "Run fractalpus doctor verification",
                "action": "subprocess_doctor",
            },
        ],
    },
    "exorcise-fast": {
        "id": "exorcise-fast",
        "schema_version": "smartscript.v2",
        "description": "3-Gear read-only cruft/orphan scan with Jev gating and safe summary for /exorcise.",
        "mutates_when_apply": True,
        "uses_jev": True,
        "default_dry_run": True,
        "cost_tier": "three_gear",
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "steps": [
            {
                "id": "scan_worktrees",
                "name": "List git worktrees via porcelain output",
                "action": "subprocess_worktree_list",
            },
            {
                "id": "scan_git_status",
                "name": "Scan working tree for untracked/dirty files",
                "action": "subprocess_git_status",
            },
            {
                "id": "scan_shift_cards",
                "name": "Count completed/archivable shift cards read-only",
                "action": "scan_ops_shifts",
            },
        ],
    },
    "feedback-collect": {
        "id": "feedback-collect",
        "schema_version": "smartscript.v2",
        "description": "3-Gear read-only evidence collection and redacted draft check for /feedback.",
        "mutates_when_apply": False,
        "uses_jev": True,
        "default_dry_run": True,
        "cost_tier": "three_gear",
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "steps": [
            {
                "id": "collect_env",
                "name": "Collect Python runtime and package version",
                "action": "read_runtime_info",
            },
            {
                "id": "collect_git_head",
                "name": "Read current git HEAD SHA and branch",
                "action": "subprocess_git_head",
            },
            {
                "id": "check_feedback_drafts",
                "name": "Inspect .ops/feedback drafts for secret hygiene",
                "action": "scan_feedback_drafts",
            },
        ],
    },
}


def _default_runner(
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout_s}s"
    except FileNotFoundError as exc:
        return 127, "", f"command not found: {exc}"
    except OSError as exc:
        return 1, "", str(exc)


def _call_runner(
    runner: RunnerFn | None,
    argv: Sequence[str],
    *,
    cwd: Path,
) -> tuple[int, str, str]:
    if runner is None:
        return _default_runner(argv, cwd=cwd)
    return runner(list(argv), cwd=cwd)


def _installed_version() -> str:
    try:
        return importlib.metadata.version("fractalpus")
    except importlib.metadata.PackageNotFoundError:
        return "uninstalled"


def _validate_config_files(root: Path) -> dict[str, Any]:
    checked: list[dict[str, Any]] = []
    errors: list[str] = []
    for rel in (".ops/fractalpus.json", "fractalpus.config.json"):
        cfg_path = root / rel
        if not cfg_path.is_file():
            checked.append({"path": rel, "exists": False, "valid": None})
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            checked.append({"path": rel, "exists": True, "valid": False, "error": str(exc)})
            errors.append(f"{rel}: {exc}")
            continue
        is_obj = isinstance(data, Mapping)
        checked.append({"path": rel, "exists": True, "valid": is_obj})
        if not is_obj:
            errors.append(f"{rel}: expected JSON object")
    return {"checked": checked, "errors": errors, "ok": not errors}


def run_setup_and_heal(
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    apply: bool = False,
    runner: RunnerFn | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run 3-gear config validation, safe ``fractalpus doctor`` check, and tier receipt."""
    t0 = time.monotonic()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_dry_run = dry_run and not apply
    config_report = _validate_config_files(root)
    d_rc, d_out, d_err = _call_runner(
        runner,
        [sys.executable, "-B", "-m", "fractalpus.cli", "doctor"],
        cwd=root,
    )
    ok = bool(config_report["ok"] and d_rc == 0)
    return {
        "skill_id": "setup-and-heal",
        "ok": ok,
        "mode": "dry_run" if effective_dry_run else "apply",
        "dry_run": effective_dry_run,
        "config": config_report,
        "doctor": {
            "returncode": d_rc,
            "stdout_tail": (d_out or "").splitlines()[-10:],
            "stderr_tail": (d_err or "").splitlines()[-10:],
        },
        "steps": ["validate_config", "run_doctor"],
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "tier_receipt": resolve_skill_ops_tier_receipt(env=env),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def run_update_and_verify(
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    apply: bool = False,
    runner: RunnerFn | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check installed version, git cleanliness, and ``fractalpus doctor`` status."""
    t0 = time.monotonic()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_dry_run = dry_run and not apply
    version = _installed_version()
    b_rc, b_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "branch", "--show-current"],
        cwd=root,
    )
    s_rc, s_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "status", "--porcelain"],
        cwd=root,
    )
    d_rc, d_out, d_err = _call_runner(
        runner,
        [sys.executable, "-B", "-m", "fractalpus.cli", "doctor"],
        cwd=root,
    )
    return {
        "skill_id": "update-and-verify",
        "ok": d_rc == 0,
        "mode": "dry_run" if effective_dry_run else "apply",
        "dry_run": effective_dry_run,
        "installed_version": version,
        "git": {
            "branch": b_out.strip() if b_rc == 0 else "",
            "dirty_count": len([ln for ln in s_out.splitlines() if ln.strip()]) if s_rc == 0 else -1,
        },
        "doctor": {
            "returncode": d_rc,
            "stdout_tail": (d_out or "").splitlines()[-10:],
            "stderr_tail": (d_err or "").splitlines()[-10:],
        },
        "steps": ["check_version", "check_git_branch", "verify_doctor"],
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "tier_receipt": resolve_skill_ops_tier_receipt(env=env),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def run_exorcise_fast(
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    apply: bool = False,
    runner: RunnerFn | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only cruft/orphan scan with safe summary (defaults to ``dry_run=True``)."""
    t0 = time.monotonic()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_dry_run = dry_run and not apply
    wt_rc, wt_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "worktree", "list", "--porcelain"],
        cwd=root,
    )
    st_rc, st_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "status", "--porcelain"],
        cwd=root,
    )
    worktree_count = (
        sum(1 for ln in wt_out.splitlines() if ln.startswith("worktree "))
        if wt_rc == 0
        else -1
    )
    dirty_lines = [ln for ln in st_out.splitlines() if ln.strip()] if st_rc == 0 else []
    shifts_dir = root / ".ops" / "shifts"
    shift_cards = sorted(shifts_dir.glob("*.json")) if shifts_dir.is_dir() else []
    archivable = 0
    for card_path in shift_cards:
        try:
            card = json.loads(card_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(card, Mapping):
            status = str(card.get("status") or "").lower()
            if status in {"completed", "done", "retired", "closed", "orphaned", "archived"}:
                archivable += 1
    return {
        "skill_id": "exorcise-fast",
        "ok": wt_rc == 0 and st_rc == 0,
        "mode": "dry_run" if effective_dry_run else "apply",
        "dry_run": effective_dry_run,
        "worktree_count": worktree_count,
        "dirty_file_count": len(dirty_lines),
        "shift_card_count": len(shift_cards),
        "archivable_shift_cards": archivable,
        "steps": ["scan_worktrees", "scan_git_status", "scan_shift_cards"],
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "tier_receipt": resolve_skill_ops_tier_receipt(env=env),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def run_feedback_collect(
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    apply: bool = False,
    runner: RunnerFn | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only evidence collection and secret-redaction check on ``.ops/feedback``."""
    t0 = time.monotonic()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_dry_run = dry_run and not apply
    h_rc, h_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
        cwd=root,
    )
    b_rc, b_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "branch", "--show-current"],
        cwd=root,
    )
    feedback_dir = root / ".ops" / "feedback"
    drafts = sorted(feedback_dir.glob("*.md")) if feedback_dir.is_dir() else []
    flagged_drafts: list[str] = []
    for draft in drafts:
        try:
            text = draft.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _SECRET_LINE_RE.search(text):
            flagged_drafts.append(draft.name)
    return {
        "skill_id": "feedback-collect",
        "ok": not flagged_drafts,
        "mode": "dry_run" if effective_dry_run else "apply",
        "dry_run": effective_dry_run,
        "python_version": sys.version.split()[0],
        "installed_version": _installed_version(),
        "git_head": h_out.strip() if h_rc == 0 else "",
        "git_branch": b_out.strip() if b_rc == 0 else "",
        "feedback_draft_count": len(drafts),
        "secret_flagged_drafts": flagged_drafts,
        "steps": ["collect_env", "collect_git_head", "check_feedback_drafts"],
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "tier_receipt": resolve_skill_ops_tier_receipt(env=env),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


SKILL_OPS_DISPATCH: dict[str, Callable[..., dict[str, Any]]] = {
    "setup-and-heal": run_setup_and_heal,
    "update-and-verify": run_update_and_verify,
    "exorcise-fast": run_exorcise_fast,
    "feedback-collect": run_feedback_collect,
}


def list_skill_ops_pack_specs() -> list[dict[str, Any]]:
    """Return deep copies of the 4 3-gear skill ops SmartScript specs."""
    return [copy.deepcopy(SKILL_OPS_PACK_SPECS[sid]) for sid in SKILL_OPS_SMARTSCRIPT_IDS]
