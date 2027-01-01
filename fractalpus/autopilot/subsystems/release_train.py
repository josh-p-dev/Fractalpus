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
import uuid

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
    run_organ_wiring_preflight,
    validate_semver,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

CONFIG_REL_PATH = ".ops/fractalpus.json"
LOCK_REL_PATH = ".ops/release_train.lock"
# Dedicated path so skipped/disabled ticks never collide with train_state.py's
# shared .ops/release_train_state.json (which drives merge-starvation release_hold).
STATE_REL_PATH = ".ops/release_train_subsystem_state.json"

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
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_ORIGIN_DISCUSSION_RE = re.compile(r"\bOrigin-Discussion:\s*#(\d+)\b", re.IGNORECASE)
_GH_REMOTE_RE = re.compile(r"github\.com[:/]([^/]+/[^/\s]+?)(?:\.git)?$", re.IGNORECASE)


def _infer_repo_slug(repo_root: Path) -> str:
    """Best-effort ``owner/repo`` lookup from ``origin`` remote URL."""
    res = _run_git(repo_root, ["config", "--get", "remote.origin.url"])
    if res.returncode != 0:
        return ""
    match = _GH_REMOTE_RE.search(res.stdout.strip())
    return match.group(1) if match else ""


def _extract_discussion_numbers_from_commits(commits: list[dict[str, Any]]) -> list[int]:
    """Extract unique positive ``Origin-Discussion: #<N>`` numbers from commit text."""
    found: list[int] = []
    seen: set[int] = set()
    for commit in commits:
        text = "\n".join(
            str(commit.get(k) or "")
            for k in ("subject", "body", "message")
            if commit.get(k)
        )
        for raw_num in _ORIGIN_DISCUSSION_RE.findall(text):
            num = int(raw_num)
            if num > 0 and num not in seen:
                seen.add(num)
                found.append(num)
    return found


def _close_discussions_for_release(
    *,
    repo_root: Path,
    release_tag: str,
    commits: list[dict[str, Any]],
    prev_state: Mapping[str, Any],
    repo_slug: str = "",
    discussion_numbers: list[int] | tuple[int, ...] | None = None,
    pr_numbers: tuple[int, ...] = (),
    merge_shas: tuple[str, ...] = (),
    dry_run: bool = False,
    closeout_handler: Callable[..., dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Invoke ``handle_release_closeout_discussion`` idempotently for each unique discussion."""
    raw_prev_keys = prev_state.get("closed_discussion_keys")
    closed_keys: list[str] = (
        [str(k) for k in raw_prev_keys if isinstance(k, str)]
        if isinstance(raw_prev_keys, list)
        else []
    )
    closed_set = set(closed_keys)

    if discussion_numbers is not None:
        targets = list(dict.fromkeys(int(n) for n in discussion_numbers if int(n) > 0))
    else:
        targets = _extract_discussion_numbers_from_commits(commits)

    if not targets:
        return [], closed_keys

    slug = repo_slug.strip() or _infer_repo_slug(repo_root)
    handler = closeout_handler
    if handler is None:
        from fractalpus.feedback.discussion_closeout_hook import (
            handle_release_closeout_discussion,
        )

        handler = handle_release_closeout_discussion

    receipts: list[dict[str, Any]] = []
    for disc_num in targets:
        key = f"{release_tag}:{disc_num}"
        if key in closed_set:
            receipts.append(
                {
                    "discussion_number": disc_num,
                    "release_tag": release_tag,
                    "ok": True,
                    "skipped": True,
                    "reason": "already_processed",
                }
            )
            continue
        try:
            res = handler(
                repo_root=repo_root,
                repo_slug=slug,
                discussion_number=disc_num,
                release_tag=release_tag,
                summary=f"Shipped in {release_tag}.",
                pr_numbers=pr_numbers,
                merge_shas=merge_shas,
                force=False,
                runner=None,
                dry_run=dry_run,
            )
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
            receipts.append(
                {
                    "discussion_number": disc_num,
                    "release_tag": release_tag,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        entry = dict(res) if isinstance(res, dict) else {"ok": bool(res)}
        entry.setdefault("discussion_number", disc_num)
        entry.setdefault("release_tag", release_tag)
        receipts.append(entry)
        if entry.get("ok") is True and key not in closed_set:
            closed_set.add(key)
            closed_keys.append(key)
    return receipts, closed_keys


def _utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _read_json_dict_strict(path: Path) -> tuple[dict[str, Any], str | None]:
    """Read a JSON object strictly, distinguishing absent from unreadable/malformed/BOM."""
    if not path.exists():
        return {}, None
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        return {}, f"read_error:{type(exc).__name__}"
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return {}, "utf8_bom_not_allowed"
    try:
        text = raw_bytes.decode("utf-8")
        data = json.loads(text)
    except UnicodeDecodeError:
        return {}, "invalid_utf8"
    except json.JSONDecodeError as exc:
        return {}, f"invalid_json:{exc.msg}"
    if not isinstance(data, dict):
        return {}, "config_root_not_object"
    return data, None


def _read_json_dict(path: Path) -> dict[str, Any]:
    data, _err = _read_json_dict_strict(path)
    return data


def _strict_bool(raw: Mapping[str, Any], key: str, default: bool) -> bool:
    if key not in raw:
        return default
    val = raw[key]
    if isinstance(val, bool):
        return val
    raise ValueError(f"release_train.{key} must be a JSON boolean, got {type(val).__name__}")


def _strict_int(raw: Mapping[str, Any], key: str, default: int, *, minimum: int) -> int:
    if key not in raw:
        return default
    val = raw[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"release_train.{key} must be an integer, got {type(val).__name__}")
    return max(minimum, val)


def _semver_tuple(version: str | None) -> tuple[int, int, int] | None:
    if not version:
        return None
    normalized = _normalize_tag_version(version)
    if not normalized:
        return None
    try:
        validate_semver(normalized)
    except ValueError:
        return None
    major, minor, patch = (int(part) for part in normalized.split("."))
    return (major, minor, patch)


def _max_semver(*candidates: str | None) -> str | None:
    best_ver: str | None = None
    best_key: tuple[int, int, int] | None = None
    for cand in candidates:
        parsed = _semver_tuple(cand)
        if parsed is None:
            continue
        if best_key is None or parsed > best_key:
            best_key = parsed
            best_ver = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
    return best_ver


def load_release_train_config(repo_root: Path | str) -> dict[str, Any]:
    """Load and strictly validate ``release_train`` config from ``.ops/fractalpus.json``."""
    root = Path(repo_root).resolve()
    cfg_path = root / CONFIG_REL_PATH
    full_cfg, read_err = _read_json_dict_strict(cfg_path)
    merged = dict(DEFAULT_RELEASE_TRAIN_CONFIG)
    if read_err is not None:
        merged["_config_error"] = f"config_unreadable:{read_err}"
        return merged

    raw = full_cfg.get("release_train")
    if raw is None:
        return merged
    if not isinstance(raw, Mapping):
        merged["_config_error"] = "release_train_section_not_object"
        return merged

    try:
        merged["enabled"] = _strict_bool(raw, "enabled", False)
        merged["min_commits"] = _strict_int(raw, "min_commits", 3, minimum=1)
        merged["max_interval_minutes"] = _strict_int(raw, "max_interval_minutes", 15, minimum=0)
        merged["cooldown_minutes"] = _strict_int(raw, "cooldown_minutes", 10, minimum=0)
        merged["require_green_ci"] = _strict_bool(raw, "require_green_ci", True)
        merged["patch_only"] = _strict_bool(raw, "patch_only", True)
        if "auto_bump_strategy" in raw:
            strategy = raw["auto_bump_strategy"]
            if not isinstance(strategy, str) or not strategy.strip():
                raise ValueError("release_train.auto_bump_strategy must be a non-empty string")
            merged["auto_bump_strategy"] = strategy.strip()
    except ValueError as exc:
        merged["enabled"] = False
        merged["require_green_ci"] = True
        merged["_config_error"] = str(exc)
    return merged


def save_release_train_config(
    repo_root: Path | str,
    updates: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically update ``release_train`` settings in ``.ops/fractalpus.json`` (fail-closed)."""
    root = Path(repo_root).resolve()
    cfg_path = root / CONFIG_REL_PATH
    full_cfg, read_err = _read_json_dict_strict(cfg_path)
    if read_err is not None:
        raise ValueError(f"Refusing to overwrite {cfg_path}: {read_err}")

    current = load_release_train_config(root)
    if current.get("_config_error"):
        raise ValueError(f"Refusing to overwrite invalid config in {cfg_path}: {current['_config_error']}")
    current.pop("_config_error", None)
    current.update(dict(updates))
    # Re-validate updates before persisting.
    for bool_key in ("enabled", "require_green_ci", "patch_only"):
        if bool_key in current and not isinstance(current[bool_key], bool):
            raise ValueError(f"release_train.{bool_key} must be a JSON boolean")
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
    head_sha: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Check CI run on ``branch`` pinned to ``head_sha`` via ``gh run list`` (fail-closed)."""
    root = Path(repo_root).resolve()
    limit = "10" if head_sha else "1"
    cmd = [
        "gh",
        "run",
        "list",
        "--branch",
        branch,
        "--limit",
        limit,
        "--json",
        "conclusion,status,headSha",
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
            "head_sha": head_sha,
            "reason": f"ci_check_error:{type(exc).__name__}",
        }

    if proc.returncode != 0:
        return {
            "ok": False,
            "status": "unknown",
            "conclusion": None,
            "head_sha": head_sha,
            "reason": "ci_check_failed",
        }

    try:
        runs = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return {
            "ok": False,
            "status": "unknown",
            "conclusion": None,
            "head_sha": head_sha,
            "reason": "ci_parse_error",
        }

    if not isinstance(runs, list) or not runs:
        return {
            "ok": False,
            "status": "missing",
            "conclusion": None,
            "head_sha": head_sha,
            "reason": "ci_no_runs",
        }

    if head_sha:
        matching = [
            r for r in runs
            if isinstance(r, dict) and str(r.get("headSha") or "").strip().lower() == head_sha.lower()
        ]
        if not matching:
            return {
                "ok": False,
                "status": "missing",
                "conclusion": None,
                "head_sha": head_sha,
                "reason": "ci_head_sha_missing",
            }
        latest = matching[0]
    else:
        latest = runs[0] if isinstance(runs[0], dict) else {}

    status = str(latest.get("status") or "").strip().lower()
    conclusion = str(latest.get("conclusion") or "").strip().lower() or None
    observed_sha = str(latest.get("headSha") or "").strip() or head_sha

    if status != "completed":
        return {
            "ok": False,
            "status": status or "unknown",
            "conclusion": conclusion,
            "head_sha": observed_sha,
            "reason": f"ci_in_progress:{status or 'unknown'}",
        }
    if conclusion != "success":
        return {
            "ok": False,
            "status": status,
            "conclusion": conclusion,
            "head_sha": observed_sha,
            "reason": f"ci_not_green:{conclusion or 'none'}",
        }
    return {
        "ok": True,
        "status": status,
        "conclusion": conclusion,
        "head_sha": observed_sha,
        "reason": "ci_green",
    }


def _check_release_workflow_terminal_failure(
    repo_root: Path,
    tag: str,
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Check whether ``release.yml`` for ``tag`` ended in a terminal failure.

    Fail-open-safe toward staying ``pending``: any ``gh`` error, parse failure,
    missing run, or non-completed run returns ``terminal_failure=False``.
    """
    try:
        wf_proc = subprocess.run(
            [
                "gh",
                "run",
                "list",
                "--workflow",
                "release.yml",
                "--branch",
                tag,
                "--json",
                "status,conclusion",
                "--limit",
                "1",
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except Exception:
        return {"ok": False, "reason": "publication_not_found"}
    if wf_proc.returncode != 0:
        return {"ok": False, "reason": "publication_not_found"}
    try:
        runs = json.loads(wf_proc.stdout or "[]")
    except json.JSONDecodeError:
        return {"ok": False, "reason": "publication_not_found"}
    if not isinstance(runs, list) or not runs or not isinstance(runs[0], dict):
        return {"ok": False, "reason": "publication_not_found"}
    latest = runs[0]
    status = str(latest.get("status") or "").strip().lower()
    conclusion = str(latest.get("conclusion") or "").strip().lower()
    if status == "completed" and conclusion in {"failure", "cancelled", "timed_out"}:
        return {
            "ok": False,
            "terminal_failure": True,
            "status": status,
            "conclusion": conclusion,
            "tag": tag,
            "reason": f"publication_workflow_{conclusion}",
        }
    return {
        "ok": False,
        "status": status or "unknown",
        "conclusion": conclusion or None,
        "reason": "publication_not_found",
    }


def _default_publication_checker(
    repo_root: Path,
    version: str,
    target_sha: str,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Verify that the GitHub Release for ``v<version>`` exists and is published."""
    tag = f"v{version}"
    try:
        proc = subprocess.run(
            ["gh", "release", "view", tag, "--json", "tagName,targetCommitish,isDraft"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except Exception as exc:
        return {"ok": False, "reason": f"publication_check_error:{type(exc).__name__}"}
    if proc.returncode != 0:
        return _check_release_workflow_terminal_failure(
            repo_root,
            tag,
            timeout=timeout,
        )
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "reason": "publication_parse_error"}
    if not isinstance(data, dict) or data.get("isDraft") is True:
        return {"ok": False, "reason": "publication_draft"}
    if str(data.get("tagName") or "") != tag:
        return {"ok": False, "reason": "publication_tag_mismatch"}
    return {"ok": True, "tag": tag, "source_sha": target_sha}


def _resolve_immutable_ref(
    repo_root: Path,
    preferred: str | None = None,
) -> tuple[str, str | None, str | None]:
    """Resolve authoritative ref (default ``origin/main``) to one immutable commit SHA.

    Never silently falls back to local ``HEAD`` when ``origin/main`` is missing.
    Returns ``(ref_name, resolved_sha, error_reason)``.
    """
    ref_name = preferred if preferred else "origin/main"
    res = _run_git(repo_root, ["rev-parse", "--verify", f"{ref_name}^{{commit}}"])
    sha = res.stdout.strip() if res.returncode == 0 else ""
    if not sha or not _SHA_RE.fullmatch(sha):
        return ref_name, None, f"ref_missing:{ref_name}"
    return ref_name, sha, None


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        from fractalpus.autopilot.daemon_supervisor import is_pid_alive

        return bool(is_pid_alive(pid))
    except Exception:
        if os.name == "nt":
            try:
                from fractalpus.autopilot.cross_os_proc import (
                    is_pid_alive as _cross_os_pid_alive,
                )

                return bool(_cross_os_pid_alive(pid))
            except (ImportError, OSError, ValueError, RuntimeError):
                return False
        try:
            os.kill(pid, 0)
            return True
        except Exception:
            return False


def _acquire_lock(lock_path: Path, now_ts: float) -> str | None:
    """Acquire an atomic PID+token lockfile with race-safe stale reclamation.

    Returns the unique ``owner_token`` string if acquired, or ``None``.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    owner_token = f"{os.getpid()}:{uuid.uuid4().hex}"
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "owner_token": owner_token,
            "acquired_epoch": now_ts,
        }
    ) + "\n"
    for _attempt in range(3):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            existing = _read_json_dict(lock_path)
            existing_pid = existing.get("pid")
            if isinstance(existing_pid, int) and not _pid_is_alive(existing_pid):
                # Atomically move stale lock to a unique tombstone path before verifying & deleting.
                tombstone = lock_path.with_name(
                    f".{lock_path.name}.stale.{os.getpid()}.{uuid.uuid4().hex[:8]}"
                )
                try:
                    os.replace(lock_path, tombstone)
                except OSError:
                    return None
                moved = _read_json_dict(tombstone)
                moved_pid = moved.get("pid")
                if isinstance(moved_pid, int) and _pid_is_alive(moved_pid):
                    # Another live owner won the race right before our replace; restore if slot empty.
                    try:
                        os.link(tombstone, lock_path)
                    except OSError:
                        pass
                    try:
                        tombstone.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return None
                try:
                    tombstone.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            return None
        except OSError:
            return None
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            return owner_token
    return None


def _release_lock(lock_path: Path, owner_token: str) -> None:
    """Release lockfile only if it is still owned by ``owner_token``."""
    existing = _read_json_dict(lock_path)
    if existing.get("owner_token") == owner_token:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


_LOCAL_UNTRACKED_ALLOWLIST: frozenset[str] = frozenset({"AGENTS.md", ".ops", "worktrees"})


def _is_blocking_dirty_line(line: str) -> bool:
    """Return True if a ``git status --porcelain`` line should block a release cut.

    Tracked changes (``M``, ``A``, ``D``, ``R``, ``C``, ``U``) always fail closed —
    including under ``.ops/``, ``worktrees/``, or ``AGENTS.md``. Only local-only
    untracked artifacts (``?? AGENTS.md``, ``?? .ops``, ``?? .ops/...``,
    ``?? worktrees``, ``?? worktrees/...``) are exempted.
    """
    stripped = line.rstrip("\r\n")
    if not stripped.strip():
        return False
    status = stripped[:2]
    rel_path = stripped[3:].strip().strip('"').replace("\\", "/")
    if status == "??":
        norm_path = rel_path.rstrip("/")
        if (
            norm_path in _LOCAL_UNTRACKED_ALLOWLIST
            or rel_path.startswith(".ops/")
            or rel_path.startswith("worktrees/")
        ):
            return False
        return True
    return True


def _collect_git_snapshot(
    repo_root: Path,
    *,
    base_ref: str,
    target_sha: str,
    now_ts: float,
    prev_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    status_proc = _run_git(repo_root, ["status", "--porcelain"])
    if status_proc.returncode != 0:
        is_dirty = True
    else:
        dirty_lines = [
            line
            for line in status_proc.stdout.splitlines()
            if _is_blocking_dirty_line(line)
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
            target_sha,
        ],
    )
    latest_tag = (
        tag_proc.stdout.strip()
        if tag_proc.returncode == 0 and tag_proc.stdout.strip()
        else None
    )
    last_tag_epoch: int | None = None
    if latest_tag is not None:
        tag_ts_proc = _run_git(repo_root, ["log", "-1", "--format=%ct", f"{latest_tag}^{{commit}}"])
        if tag_ts_proc.returncode == 0 and tag_ts_proc.stdout.strip().isdigit():
            last_tag_epoch = int(tag_ts_proc.stdout.strip())

    # Prefer persisted last_released_sha checkpoint so side-branch release tags
    # (unreachable from origin/main) never cause duplicate cuts of the same version,
    # UNLESS a newer published git tag exists on target_sha — in which case reconcile
    # last_released_version & checkpoint_sha forward to the tag's actual commit.
    checkpoint_sha: str | None = None
    last_released_version: str | None = None
    if prev_state:
        raw_sha = prev_state.get("last_released_sha")
        raw_ver = prev_state.get("last_released_version")
        if isinstance(raw_sha, str) and _SHA_RE.fullmatch(raw_sha.strip()):
            verify_cp = _run_git(repo_root, ["rev-parse", "--verify", f"{raw_sha.strip()}^{{commit}}"])
            if verify_cp.returncode == 0:
                checkpoint_sha = raw_sha.strip()
        if isinstance(raw_ver, str) and _semver_tuple(raw_ver) is not None:
            last_released_version = _normalize_tag_version(raw_ver)

    latest_tag_semver = _semver_tuple(latest_tag)
    last_rel_semver = _semver_tuple(last_released_version)
    if (
        latest_tag is not None
        and latest_tag_semver is not None
        and last_rel_semver is not None
        and latest_tag_semver > last_rel_semver
    ):
        tag_commit_proc = _run_git(repo_root, ["rev-list", "-n", "1", latest_tag])
        tag_commit_sha = tag_commit_proc.stdout.strip() if tag_commit_proc.returncode == 0 else ""
        if _SHA_RE.fullmatch(tag_commit_sha):
            checkpoint_sha = tag_commit_sha
            last_released_version = _normalize_tag_version(latest_tag)

    commits: list[dict[str, Any]] = []
    if checkpoint_sha is not None:
        log_proc = _run_git(
            repo_root,
            ["log", f"--format={_LOG_FORMAT}", f"{checkpoint_sha}..{target_sha}"],
        )
        if log_proc.returncode == 0:
            commits = parse_commits(log_proc.stdout)
    elif latest_tag is not None:
        log_proc = _run_git(
            repo_root,
            ["log", f"--format={_LOG_FORMAT}", f"{latest_tag}..{target_sha}"],
        )
        if log_proc.returncode == 0:
            commits = parse_commits(log_proc.stdout)
    else:
        log_proc = _run_git(repo_root, ["log", f"--format={_LOG_FORMAT}", target_sha])
        if log_proc.returncode == 0:
            commits = parse_commits(log_proc.stdout)

    all_tags_proc = _run_git(
        repo_root,
        ["tag", "--list", "v[0-9]*.[0-9]*.[0-9]*"],
    )
    max_existing_semver_tag: str | None = None
    if all_tags_proc.returncode == 0 and all_tags_proc.stdout.strip():
        tag_candidates = [
            line.strip()
            for line in all_tags_proc.stdout.splitlines()
            if line.strip()
        ]
        max_existing_ver = _max_semver(*tag_candidates)
        if max_existing_ver is not None:
            max_existing_semver_tag = f"v{max_existing_ver}"

    pyproject_version = _read_pyproject_version(repo_root)
    base_version = _max_semver(
        latest_tag,
        max_existing_semver_tag,
        last_released_version,
        pyproject_version,
    )
    uf = compute_unreleased_user_facing_age(commits, now_epoch=now_ts)
    oldest_uf_minutes = round(float(uf.get("age_hours", 0.0)) * 60.0, 2)

    return {
        "base_ref": base_ref,
        "target_sha": target_sha,
        "is_dirty": is_dirty,
        "latest_tag": latest_tag,
        "max_existing_semver_tag": max_existing_semver_tag,
        "last_tag_epoch": last_tag_epoch,
        "last_released_version": last_released_version,
        "last_released_sha": checkpoint_sha,
        "base_version": base_version,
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
    last_state = _read_json_dict(root / STATE_REL_PATH)
    ref_name, target_sha, ref_err = _resolve_immutable_ref(root, base_ref)
    if ref_err is not None or target_sha is None:
        return {
            "schema_version": "1.0",
            "ok": False,
            "checked_utc": _utc_iso(now_ts),
            "repo_root": str(root),
            "config": config,
            "base_ref": ref_name,
            "target_sha": None,
            "error": ref_err or "ref_resolution_failed",
            "last_state": last_state or None,
        }

    snap = _collect_git_snapshot(
        root,
        base_ref=ref_name,
        target_sha=target_sha,
        now_ts=now_ts,
        prev_state=last_state,
    )
    next_version = compute_next_version(
        snap["base_version"],
        snap["commits"],
        auto_bump_strategy=config["auto_bump_strategy"],
        patch_only=config["patch_only"],
    )
    return {
        "schema_version": "1.0",
        "ok": True,
        "checked_utc": _utc_iso(now_ts),
        "repo_root": str(root),
        "config": config,
        "base_ref": ref_name,
        "target_sha": target_sha,
        "is_dirty": snap["is_dirty"],
        "latest_tag": snap["latest_tag"],
        "last_tag_epoch": snap["last_tag_epoch"],
        "last_released_version": snap["last_released_version"],
        "last_released_sha": snap["last_released_sha"],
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
    target_sha: str,
) -> dict[str, Any]:
    cfg = ReleaseTrainConfig(
        version=version,
        base_ref=target_sha,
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
    ci_checker: Callable[..., Mapping[str, Any]] | None = None,
    release_executor: Callable[[Path, str, str], dict[str, Any]] | None = None,
    publication_checker: Callable[[Path, str, str], Mapping[str, Any]] | None = None,
    organ_wiring_checker: Callable[[Path], Mapping[str, Any]] | None = None,
    discussion_numbers: list[int] | tuple[int, ...] | None = None,
    discussion_closeout_handler: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one fail-closed continuous micro-release train evaluation tick."""
    root = Path(repo_root).resolve()
    now_ts = clock()
    config = load_release_train_config(root)
    lock_path = root / LOCK_REL_PATH
    state_path = root / STATE_REL_PATH

    if config.get("_config_error"):
        err_msg = str(config["_config_error"])
        return {
            "schema_version": "1.0",
            "ok": False,
            "updated_utc": _utc_iso(now_ts),
            "enabled": False,
            "dry_run": dry_run,
            "action_taken": "none",
            "trigger_reason": None,
            "skip_reason": "invalid_config",
            "status": "error",
            "error": err_msg,
        }

    # Fast-return in <5ms BEFORE lock acquisition or any git/gh/subprocess work
    # whenever release_train is disabled and not forced.
    if not config["enabled"] and not force:
        prev_state = _read_json_dict(state_path)
        disabled_receipt: dict[str, Any] = {
            "schema_version": "1.0",
            "ok": True,
            "updated_utc": _utc_iso(now_ts),
            "enabled": False,
            "dry_run": dry_run,
            "action_taken": "none",
            "trigger_reason": None,
            "skip_reason": "disabled",
            "status": "skipped",
            "error": None,
        }
        for keep_key in (
            "last_released_version",
            "last_released_sha",
            "last_cut_epoch",
            "publication_state",
            "pending_version",
            "pending_sha",
        ):
            if prev_state.get(keep_key) is not None:
                disabled_receipt[keep_key] = prev_state[keep_key]
        prev_has_stale = any(
            k in prev_state
            for k in (
                "last_tag",
                "next_version",
                "next_tag",
                "target_sha",
                "unreleased_commits",
                "user_facing_commits",
                "ci_status",
                "ci_conclusion",
                "head_sha",
                "plan",
            )
        )
        if (
            prev_state.get("enabled") is not False
            or prev_state.get("skip_reason") != "disabled"
            or prev_state.get("status") != "skipped"
            or prev_has_stale
        ):
            _atomic_write_text(
                state_path, json.dumps(disabled_receipt, indent=2, sort_keys=True) + "\n"
            )
        return disabled_receipt

    owner_token = _acquire_lock(lock_path, now_ts)
    if owner_token is None:
        return {
            "schema_version": "1.0",
            "ok": True,
            "updated_utc": _utc_iso(now_ts),
            "enabled": config["enabled"],
            "dry_run": dry_run,
            "action_taken": "none",
            "trigger_reason": None,
            "skip_reason": "lock_held",
            "status": "skipped",
        }

    try:
        prev_state = _read_json_dict(state_path)

        ref_name, target_sha, ref_err = _resolve_immutable_ref(root, base_ref)
        if ref_err is not None or target_sha is None:
            receipt_err: dict[str, Any] = {
                **prev_state,
                "schema_version": "1.0",
                "ok": False,
                "updated_utc": _utc_iso(now_ts),
                "enabled": config["enabled"],
                "dry_run": dry_run,
                "base_ref": ref_name,
                "target_sha": None,
                "action_taken": "none",
                "trigger_reason": None,
                "skip_reason": ref_err or "ref_resolution_failed",
                "status": "error",
                "error": ref_err or "ref_resolution_failed",
            }
            _atomic_write_text(state_path, json.dumps(receipt_err, indent=2, sort_keys=True) + "\n")
            return receipt_err

        # Reconcile pending publication before starting any new cut.
        pending_version = prev_state.get("pending_version")
        pending_sha = prev_state.get("pending_sha")
        pub_state = prev_state.get("publication_state")
        if (
            pub_state == "pending"
            and isinstance(pending_version, str)
            and isinstance(pending_sha, str)
            and not dry_run
        ):
            pub_check_fn = publication_checker or _default_publication_checker
            pub_res = dict(pub_check_fn(root, pending_version, pending_sha))
            if pub_res.get("ok") is True:
                prev_state["publication_state"] = "published"
                prev_state["last_released_version"] = pending_version
                prev_state["last_released_sha"] = pending_sha
                prev_state["last_cut_epoch"] = prev_state.get("last_cut_epoch") or now_ts
                prev_state["pending_version"] = None
                prev_state["pending_sha"] = None
            elif pub_res.get("terminal_failure") is True:
                prev_state["publication_state"] = "failed"
                prev_state["last_failed_version"] = pending_version
                prev_state["last_failed_tag"] = f"v{pending_version}"
                prev_state["pending_version"] = None
                prev_state["pending_sha"] = None
            else:
                pending_receipt: dict[str, Any] = {
                    **prev_state,
                    "schema_version": "1.0",
                    "ok": True,
                    "updated_utc": _utc_iso(now_ts),
                    "enabled": config["enabled"],
                    "dry_run": dry_run,
                    "base_ref": ref_name,
                    "target_sha": target_sha,
                    "action_taken": "publication_pending",
                    "trigger_reason": None,
                    "skip_reason": "publication_pending",
                    "status": "pending",
                    "error": None,
                }
                _atomic_write_text(
                    state_path, json.dumps(pending_receipt, indent=2, sort_keys=True) + "\n"
                )
                return pending_receipt

        snap = _collect_git_snapshot(
            root,
            base_ref=ref_name,
            target_sha=target_sha,
            now_ts=now_ts,
            prev_state=prev_state,
        )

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
            if ci_checker is not None:
                try:
                    ci_status = dict(ci_checker(root, head_sha=target_sha))
                except TypeError:
                    ci_status = dict(ci_checker(root))
            else:
                ci_status = dict(
                    check_main_ci_green(root, branch="main", head_sha=target_sha)
                )
        else:
            prev_ci = prev_state.get("ci_status")
            prev_ci_dict = prev_ci if isinstance(prev_ci, Mapping) else {}
            prev_sha = str(
                prev_ci_dict.get("head_sha")
                or prev_state.get("head_sha")
                or prev_state.get("target_sha")
                or ""
            ).strip()
            prev_conclusion = (
                prev_ci_dict.get("conclusion")
                if prev_ci_dict.get("conclusion") is not None
                else prev_state.get("ci_conclusion")
            )
            carried_conclusion = (
                prev_conclusion
                if prev_sha and prev_sha.lower() == target_sha.lower() and prev_conclusion is not None
                else None
            )
            ci_status = {
                "ok": not config["require_green_ci"],
                "status": "skipped",
                "conclusion": carried_conclusion,
                "head_sha": target_sha,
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
            snap["base_version"],
            snap["commits"],
            auto_bump_strategy=config["auto_bump_strategy"],
            patch_only=config["patch_only"],
        )
        next_tag = f"v{next_version}"

        ok = True
        action_taken = "none"
        status_str = "skipped"
        plan: dict[str, Any] | None = None
        exec_error: str | None = None
        new_last_cut_epoch = prev_cut_epoch
        new_last_released_version = snap["last_released_version"]
        new_last_released_sha = snap["last_released_sha"]
        new_publication_state = prev_state.get("publication_state")
        new_pending_version = prev_state.get("pending_version")
        new_pending_sha = prev_state.get("pending_sha")
        discussion_closeouts: list[dict[str, Any]] = []
        raw_prev_closed = prev_state.get("closed_discussion_keys")
        closed_discussion_keys: list[str] = (
            [str(k) for k in raw_prev_closed if isinstance(k, str)]
            if isinstance(raw_prev_closed, list)
            else []
        )

        if should_cut:
            if dry_run:
                plan = ReleaseTrainController(
                    ReleaseTrainConfig(
                        version=next_version,
                        base_ref=target_sha,
                        repo_root=root,
                        dry_run=True,
                        draft_notes=True,
                    )
                ).dry_run_plan()
                action_taken = "dry_run_would_cut"
                status_str = "dry_run"
            else:
                wiring_check_fn = organ_wiring_checker or run_organ_wiring_preflight
                try:
                    if organ_wiring_checker is None:
                        wiring_res = dict(wiring_check_fn(root, target_sha=target_sha))
                    else:
                        try:
                            wiring_res = dict(wiring_check_fn(root, target_sha=target_sha))
                        except TypeError:
                            wiring_res = dict(wiring_check_fn(root))
                except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
                    wiring_res = {
                        "ok": False,
                        "reason": f"organ_wiring_exception:{type(exc).__name__}: {exc}",
                    }
                if not wiring_res.get("ok"):
                    ok = False
                    exec_error = str(
                        wiring_res.get("reason") or "organ_wiring_preflight_failed"
                    )
                    action_taken = "preflight_failed"
                    skip_reason = "organ_wiring_failed"
                    status_str = "error"
                else:
                    executor = release_executor or _default_release_executor
                    try:
                        exec_res = executor(root, next_version, target_sha)
                    except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
                        ok = False
                        exec_error = f"{type(exc).__name__}: {exc}"
                        action_taken = "release_failed"
                        status_str = "error"
                    else:
                        if isinstance(exec_res, dict) and exec_res.get("ok") is True:
                            new_last_cut_epoch = now_ts
                            if exec_res.get("publication_verified") is True:
                                action_taken = "release_cut"
                                status_str = "ok"
                                new_publication_state = "published"
                                new_last_released_version = next_version
                                new_last_released_sha = target_sha
                                new_pending_version = None
                                new_pending_sha = None
                                discussion_closeouts, closed_discussion_keys = (
                                    _close_discussions_for_release(
                                        repo_root=root,
                                        release_tag=next_tag,
                                        commits=snap["commits"],
                                        prev_state=prev_state,
                                        discussion_numbers=discussion_numbers,
                                        merge_shas=(target_sha,),
                                        dry_run=dry_run,
                                        closeout_handler=discussion_closeout_handler,
                                    )
                                )
                            else:
                                action_taken = "publication_pending"
                                status_str = "pending"
                                new_publication_state = "pending"
                                new_pending_version = next_version
                                new_pending_sha = target_sha
                        else:
                            ok = False
                            exec_error = str(
                                (exec_res or {}).get("error")
                                if isinstance(exec_res, dict)
                                else "release_executor_failed"
                            )
                            action_taken = "release_failed"
                            status_str = "error"

        receipt: dict[str, Any] = {
            "schema_version": "1.0",
            "ok": ok,
            "updated_utc": _utc_iso(now_ts),
            "enabled": config["enabled"],
            "dry_run": dry_run,
            "base_ref": ref_name,
            "target_sha": target_sha,
            "last_tag": snap["latest_tag"],
            "last_tag_epoch": last_tag_epoch,
            "last_cut_epoch": new_last_cut_epoch,
            "last_released_version": new_last_released_version,
            "last_released_sha": new_last_released_sha,
            "publication_state": new_publication_state,
            "pending_version": new_pending_version,
            "pending_sha": new_pending_sha,
            "last_failed_version": prev_state.get("last_failed_version"),
            "last_failed_tag": prev_state.get("last_failed_tag"),
            "unreleased_commits": snap["unreleased_commits"],
            "user_facing_commits": snap["user_facing_commits"],
            "oldest_user_facing_age_minutes": snap["oldest_user_facing_age_minutes"],
            "next_version": next_version,
            "next_tag": next_tag,
            "ci_status": ci_status,
            "ci_conclusion": ci_status.get("conclusion"),
            "head_sha": ci_status.get("head_sha") or target_sha,
            "cooldown_remaining_seconds": cooldown_remaining,
            "action_taken": action_taken,
            "trigger_reason": trigger_reason,
            "skip_reason": skip_reason,
            "status": status_str,
            "discussion_closeouts": discussion_closeouts,
            "closed_discussion_keys": closed_discussion_keys,
            "plan": plan,
            "error": exec_error,
        }
        _atomic_write_text(state_path, json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        return receipt
    finally:
        _release_lock(lock_path, owner_token)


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
