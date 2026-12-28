"""Drop-in autopilot subsystem: continuous micro-release train.

Reuses ``fractalpus.release_train`` primitives for semver validation, commit
parsing, user-facing age calculation, atomic writes, and isolated release
branch execution (never force-pushes, never writes directly to ``main``).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Mapping

from fractalpus.release_train import (
    _LOG_FORMAT,
    ReleaseTrainConfig,
    ReleaseTrainController,
    _atomic_write_text,
    _normalize_tag_version,
    _read_pyproject_version,
    _run_git,
    compute_unreleased_user_facing_age,
    parse_commits,
    validate_semver,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

CONFIG_REL_PATH = ".ops/fractalpus.json"
LOCK_REL_PATH = ".ops/release_train.lock"
STATE_REL_PATH = ".ops/release_train_state.json"

DEFAULT_RELEASE_TRAIN_CONFIG: dict[str, Any] = {
    "enabled": False,
    "min_commits": 3,
    "max_interval_minutes": 15,
    "cooldown_minutes": 10,
    "require_green_ci": True,
    "auto_bump_strategy": "conventional",
    "patch_only": True,
}

_BREAKING_RE = re.compile(r"^[a-zA-Z]+(?:\([^)]*\))?!:")


def _utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_release_train_config(repo_root: Path | str) -> dict[str, Any]:
    """Load and normalize ``release_train`` config from ``.ops/fractalpus.json``."""
    root = Path(repo_root).resolve()
    full_cfg = _read_json_dict(root / CONFIG_REL_PATH)
    raw = full_cfg.get("release_train")
    merged = dict(DEFAULT_RELEASE_TRAIN_CONFIG)
    if isinstance(raw, Mapping):
        if "enabled" in raw:
            merged["enabled"] = bool(raw["enabled"])
        if "min_commits" in raw:
            merged["min_commits"] = max(1, int(raw["min_commits"]))
        if "max_interval_minutes" in raw:
            merged["max_interval_minutes"] = max(0, int(raw["max_interval_minutes"]))
        if "cooldown_minutes" in raw:
            merged["cooldown_minutes"] = max(0, int(raw["cooldown_minutes"]))
        if "require_green_ci" in raw:
            merged["require_green_ci"] = bool(raw["require_green_ci"])
        if "auto_bump_strategy" in raw:
            merged["auto_bump_strategy"] = str(raw["auto_bump_strategy"]).strip() or "conventional"
        if "patch_only" in raw:
            merged["patch_only"] = bool(raw["patch_only"])
    return merged


def save_release_train_config(
    repo_root: Path | str,
    updates: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically update ``release_train`` settings in ``.ops/fractalpus.json``."""
    root = Path(repo_root).resolve()
    cfg_path = root / CONFIG_REL_PATH
    full_cfg = _read_json_dict(cfg_path)
    current = load_release_train_config(root)
    current.update(dict(updates))
    full_cfg["release_train"] = current
    _atomic_write_text(cfg_path, json.dumps(full_cfg, indent=2) + "\n")
    return current


def compute_next_version(
    current_tag_or_version: str | None,
    commits: list[dict[str, Any]],
    *,
    auto_bump_strategy: str = "conventional",
    patch_only: bool = True,
) -> str:
    """Compute the next strict X.Y.Z semver from the latest tag and unreleased commits."""
    normalized = _normalize_tag_version(current_tag_or_version)
    if not normalized:
        normalized = "0.1.0"
    validate_semver(normalized)
    major, minor, patch = (int(part) for part in normalized.split("."))

    if patch_only or auto_bump_strategy != "conventional":
        return f"{major}.{minor}.{patch + 1}"

    has_breaking = any(
        _BREAKING_RE.match(str(c.get("subject", "")).strip())
        for c in commits
    )
    if has_breaking:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def check_main_ci_green(
    repo_root: Path | str,
    *,
    branch: str = "main",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Check latest CI run on ``branch`` via ``gh run list`` (fail-closed)."""
    root = Path(repo_root).resolve()
    cmd = [
        "gh",
        "run",
        "list",
        "--branch",
        branch,
        "--limit",
        "1",
        "--json",
        "conclusion,status",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except Exception as exc:
        return {
            "ok": False,
            "status": "unknown",
            "conclusion": None,
            "reason": f"ci_check_error:{type(exc).__name__}",
        }

    if proc.returncode != 0:
        return {
            "ok": False,
            "status": "unknown",
            "conclusion": None,
            "reason": "ci_check_failed",
        }

    try:
        runs = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return {
            "ok": False,
            "status": "unknown",
            "conclusion": None,
            "reason": "ci_parse_error",
        }

    if not isinstance(runs, list) or not runs:
        return {
            "ok": False,
            "status": "missing",
            "conclusion": None,
            "reason": "ci_no_runs",
        }

    latest = runs[0] if isinstance(runs[0], dict) else {}
    status = str(latest.get("status") or "").strip().lower()
    conclusion = str(latest.get("conclusion") or "").strip().lower() or None

    if status != "completed":
        return {
            "ok": False,
            "status": status or "unknown",
            "conclusion": conclusion,
            "reason": f"ci_in_progress:{status or 'unknown'}",
        }
    if conclusion != "success":
        return {
            "ok": False,
            "status": status,
            "conclusion": conclusion,
            "reason": f"ci_not_green:{conclusion or 'none'}",
        }
    return {
        "ok": True,
        "status": status,
        "conclusion": conclusion,
        "reason": "ci_green",
    }


def _resolve_base_ref(repo_root: Path, preferred: str | None = None) -> str:
    if preferred:
        return preferred
    for candidate in ("origin/main", "main", "HEAD"):
        res = _run_git(repo_root, ["rev-parse", "--verify", f"{candidate}^{{commit}}"])
        if res.returncode == 0 and res.stdout.strip():
            return candidate
    return "HEAD"


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        from fractalpus.autopilot.daemon_supervisor import is_pid_alive

        return bool(is_pid_alive(pid))
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except Exception:
            return False


def _acquire_lock(lock_path: Path, now_ts: float) -> bool:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"pid": os.getpid(), "acquired_epoch": now_ts}) + "\n"
    for _attempt in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            existing = _read_json_dict(lock_path)
            existing_pid = existing.get("pid")
            if isinstance(existing_pid, int) and not _pid_is_alive(existing_pid):
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    return False
                continue
            return False
        except OSError:
            return False
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            return True
    return False


def _release_lock(lock_path: Path) -> None:
    existing = _read_json_dict(lock_path)
    existing_pid = existing.get("pid")
    if existing_pid is None or existing_pid == os.getpid():
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _collect_git_snapshot(
    repo_root: Path,
    *,
    base_ref: str,
    now_ts: float,
) -> dict[str, Any]:
    status_proc = _run_git(repo_root, ["status", "--porcelain"])
    if status_proc.returncode != 0:
        is_dirty = True
    else:
        dirty_lines = [
            line
            for line in status_proc.stdout.splitlines()
            if line.strip() and not line[3:].strip().startswith(".ops/") and line[3:].strip() != ".ops"
        ]
        is_dirty = bool(dirty_lines)

    tag_proc = _run_git(
        repo_root,
        [
            "describe",
            "--tags",
            "--match",
            "v[0-9]*.[0-9]*.[0-9]*",
            "--abbrev=0",
            base_ref,
        ],
    )
    latest_tag = tag_proc.stdout.strip() if tag_proc.returncode == 0 and tag_proc.stdout.strip() else None
    last_tag_epoch: int | None = None
    commits: list[dict[str, Any]] = []

    if latest_tag is not None:
        tag_ts_proc = _run_git(repo_root, ["log", "-1", "--format=%ct", f"{latest_tag}^{{commit}}"])
        if tag_ts_proc.returncode == 0 and tag_ts_proc.stdout.strip().isdigit():
            last_tag_epoch = int(tag_ts_proc.stdout.strip())
        log_proc = _run_git(repo_root, ["log", f"--format={_LOG_FORMAT}", f"{latest_tag}..{base_ref}"])
        if log_proc.returncode == 0:
            commits = parse_commits(log_proc.stdout)
    else:
        log_proc = _run_git(repo_root, ["log", f"--format={_LOG_FORMAT}", base_ref])
        if log_proc.returncode == 0:
            commits = parse_commits(log_proc.stdout)

    pyproject_version = _read_pyproject_version(repo_root)
    uf = compute_unreleased_user_facing_age(commits, now_epoch=now_ts)
    oldest_uf_minutes = round(float(uf.get("age_hours", 0.0)) * 60.0, 2)

    return {
        "base_ref": base_ref,
        "is_dirty": is_dirty,
        "latest_tag": latest_tag,
        "last_tag_epoch": last_tag_epoch,
        "pyproject_version": pyproject_version,
        "commits": commits,
        "unreleased_commits": len(commits),
        "user_facing_commits": int(uf.get("count", 0)),
        "oldest_user_facing_age_minutes": oldest_uf_minutes,
    }


def evaluate_release_trigger(
    *,
    enabled: bool,
    force: bool,
    is_dirty: bool,
    ci_status: Mapping[str, Any],
    unreleased_commits: int,
    user_facing_commits: int,
    oldest_user_facing_age_minutes: float,
    seconds_since_last_cut: float | None,
    min_commits: int,
    max_interval_minutes: int,
    cooldown_minutes: int,
    require_green_ci: bool,
) -> tuple[bool, str | None, str | None]:
    """Return ``(should_cut, trigger_reason, skip_reason)`` (fail-closed)."""
    if not enabled and not force:
        return False, None, "disabled"
    if is_dirty:
        return False, None, "dirty_working_tree"
    if unreleased_commits <= 0:
        return False, None, "no_unreleased_commits"

    cooldown_sec = max(0, int(cooldown_minutes)) * 60.0
    if (
        cooldown_sec > 0.0
        and not force
        and seconds_since_last_cut is not None
        and seconds_since_last_cut < cooldown_sec
    ):
        return False, None, "cooldown_active"

    if require_green_ci and not bool(ci_status.get("ok")):
        reason = str(ci_status.get("reason") or "ci_not_green")
        return False, None, reason

    if unreleased_commits >= min_commits:
        return True, "min_commits_reached", None
    if user_facing_commits >= 1 and oldest_user_facing_age_minutes >= max_interval_minutes:
        return True, "max_interval_elapsed", None
    if force and unreleased_commits >= 1:
        return True, "forced", None
    return False, None, "threshold_not_met"


def get_release_train_status(
    repo_root: Path | str,
    *,
    base_ref: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Read current config, git snapshot, and last persisted release-train receipt."""
    root = Path(repo_root).resolve()
    now_ts = clock()
    config = load_release_train_config(root)
    resolved_ref = _resolve_base_ref(root, base_ref)
    snap = _collect_git_snapshot(root, base_ref=resolved_ref, now_ts=now_ts)
    last_state = _read_json_dict(root / STATE_REL_PATH)
    next_version = compute_next_version(
        snap["latest_tag"] or snap["pyproject_version"],
        snap["commits"],
        auto_bump_strategy=config["auto_bump_strategy"],
        patch_only=config["patch_only"],
    )
    return {
        "schema_version": "1.0",
        "checked_utc": _utc_iso(now_ts),
        "repo_root": str(root),
        "config": config,
        "base_ref": resolved_ref,
        "is_dirty": snap["is_dirty"],
        "latest_tag": snap["latest_tag"],
        "last_tag_epoch": snap["last_tag_epoch"],
        "pyproject_version": snap["pyproject_version"],
        "unreleased_commits": snap["unreleased_commits"],
        "user_facing_commits": snap["user_facing_commits"],
        "oldest_user_facing_age_minutes": snap["oldest_user_facing_age_minutes"],
        "next_version": next_version,
        "next_tag": f"v{next_version}",
        "last_state": last_state or None,
    }


def _default_release_executor(
    repo_root: Path,
    version: str,
    base_ref: str,
) -> dict[str, Any]:
    cfg = ReleaseTrainConfig(
        version=version,
        base_ref=base_ref,
        repo_root=repo_root,
        dry_run=False,
        draft_notes=True,
        skip_canary=False,
    )
    result = ReleaseTrainController(cfg).run()
    return result.to_dict()


def run_release_train_tick(
    repo_root: Path | str,
    *,
    dry_run: bool = False,
    force: bool = False,
    base_ref: str | None = None,
    clock: Callable[[], float] = time.time,
    ci_checker: Callable[[Path], Mapping[str, Any]] | None = None,
    release_executor: Callable[[Path, str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one fail-closed continuous micro-release train evaluation tick."""
    root = Path(repo_root).resolve()
    now_ts = clock()
    config = load_release_train_config(root)
    lock_path = root / LOCK_REL_PATH
    state_path = root / STATE_REL_PATH

    if not _acquire_lock(lock_path, now_ts):
        return {
            "schema_version": "1.0",
            "updated_utc": _utc_iso(now_ts),
            "enabled": config["enabled"],
            "dry_run": dry_run,
            "action_taken": "none",
            "trigger_reason": None,
            "skip_reason": "lock_held",
            "status": "skipped",
        }

    try:
        resolved_ref = _resolve_base_ref(root, base_ref)
        snap = _collect_git_snapshot(root, base_ref=resolved_ref, now_ts=now_ts)
        prev_state = _read_json_dict(state_path)

        last_tag_epoch = snap["last_tag_epoch"]
        prev_cut_epoch = prev_state.get("last_cut_epoch")
        ref_cut_epoch: float | None = None
        if isinstance(last_tag_epoch, (int, float)):
            ref_cut_epoch = float(last_tag_epoch)
        if isinstance(prev_cut_epoch, (int, float)):
            if ref_cut_epoch is None or float(prev_cut_epoch) > ref_cut_epoch:
                ref_cut_epoch = float(prev_cut_epoch)

        seconds_since_last_cut = (
            max(0.0, now_ts - ref_cut_epoch) if ref_cut_epoch is not None else None
        )
        cooldown_sec = max(0, int(config["cooldown_minutes"])) * 60.0
        cooldown_remaining = (
            round(max(0.0, cooldown_sec - seconds_since_last_cut), 2)
            if seconds_since_last_cut is not None
            else 0.0
        )

        # Only query CI when enabled/forced and local preconditions pass.
        if (
            config["require_green_ci"]
            and (config["enabled"] or force)
            and not snap["is_dirty"]
            and snap["unreleased_commits"] > 0
            and (cooldown_remaining <= 0.0 or force)
        ):
            checker = ci_checker or (lambda p: check_main_ci_green(p, branch="main"))
            ci_status = dict(checker(root))
        else:
            ci_status = {
                "ok": not config["require_green_ci"],
                "status": "skipped",
                "conclusion": None,
                "reason": "ci_check_skipped",
            }

        should_cut, trigger_reason, skip_reason = evaluate_release_trigger(
            enabled=config["enabled"],
            force=force,
            is_dirty=snap["is_dirty"],
            ci_status=ci_status,
            unreleased_commits=snap["unreleased_commits"],
            user_facing_commits=snap["user_facing_commits"],
            oldest_user_facing_age_minutes=snap["oldest_user_facing_age_minutes"],
            seconds_since_last_cut=seconds_since_last_cut,
            min_commits=config["min_commits"],
            max_interval_minutes=config["max_interval_minutes"],
            cooldown_minutes=config["cooldown_minutes"],
            require_green_ci=config["require_green_ci"],
        )

        next_version = compute_next_version(
            snap["latest_tag"] or snap["pyproject_version"],
            snap["commits"],
            auto_bump_strategy=config["auto_bump_strategy"],
            patch_only=config["patch_only"],
        )
        next_tag = f"v{next_version}"

        action_taken = "none"
        status_str = "skipped"
        plan: dict[str, Any] | None = None
        exec_error: str | None = None
        new_last_cut_epoch = prev_cut_epoch

        if should_cut:
            if dry_run:
                plan = ReleaseTrainController(
                    ReleaseTrainConfig(
                        version=next_version,
                        base_ref=resolved_ref,
                        repo_root=root,
                        dry_run=True,
                        draft_notes=True,
                    )
                ).dry_run_plan()
                action_taken = "dry_run_would_cut"
                status_str = "dry_run"
            else:
                executor = release_executor or _default_release_executor
                try:
                    exec_res = executor(root, next_version, resolved_ref)
                except Exception as exc:
                    exec_error = f"{type(exc).__name__}: {exc}"
                    action_taken = "release_failed"
                    status_str = "error"
                else:
                    if isinstance(exec_res, dict) and exec_res.get("ok", True):
                        action_taken = "release_cut"
                        status_str = "ok"
                        new_last_cut_epoch = now_ts
                    else:
                        exec_error = str(
                            (exec_res or {}).get("error")
                            if isinstance(exec_res, dict)
                            else "release_executor_failed"
                        )
                        action_taken = "release_failed"
                        status_str = "error"

        receipt: dict[str, Any] = {
            "schema_version": "1.0",
            "updated_utc": _utc_iso(now_ts),
            "enabled": config["enabled"],
            "dry_run": dry_run,
            "base_ref": resolved_ref,
            "last_tag": snap["latest_tag"],
            "last_tag_epoch": last_tag_epoch,
            "last_cut_epoch": new_last_cut_epoch,
            "unreleased_commits": snap["unreleased_commits"],
            "user_facing_commits": snap["user_facing_commits"],
            "oldest_user_facing_age_minutes": snap["oldest_user_facing_age_minutes"],
            "next_version": next_version,
            "next_tag": next_tag,
            "ci_status": ci_status,
            "cooldown_remaining_seconds": cooldown_remaining,
            "action_taken": action_taken,
            "trigger_reason": trigger_reason,
            "skip_reason": skip_reason,
            "status": status_str,
            "plan": plan,
            "error": exec_error,
        }
        _atomic_write_text(state_path, json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        return receipt
    finally:
        _release_lock(lock_path)


def run_subsystem(repo_dir: Path, context: Mapping[str, Any]) -> dict[str, Any]:
    """Entry point invoked by ``AutopilotDaemonSupervisor``."""
    return run_release_train_tick(
        repo_dir,
        dry_run=bool(context.get("dry_run", False)),
        force=bool(context.get("force", False)),
    )


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": "release_train",
    "cadence_sec": 60.0,
    "timeout_sec": 120.0,
    "run": run_subsystem,
}

__all__ = [
    "CONFIG_REL_PATH",
    "DEFAULT_RELEASE_TRAIN_CONFIG",
    "LOCK_REL_PATH",
    "STATE_REL_PATH",
    "SUBSYSTEM_SPEC",
    "check_main_ci_green",
    "compute_next_version",
    "evaluate_release_trigger",
    "get_release_train_status",
    "load_release_train_config",
    "run_release_train_tick",
    "run_subsystem",
    "save_release_train_config",
]
