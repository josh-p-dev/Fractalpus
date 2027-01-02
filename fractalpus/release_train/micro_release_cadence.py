"""Continuous Micro-Release Cadence Rail.

Evaluates unreleased commit count and elapsed time since the latest ``vX.Y.Z``
tag on ``main`` against configurable thresholds (``release_cadence`` section in
``fractalpus.config.json`` / ``.ops/fractalpus.json``).

Fail-closed release invariants:
- Never triggers when ``main`` CI is red, pending, or unreachable
  (``due=False, reason="main_ci_not_green"``).
- Never triggers on a dirty working tree (``due=False, reason="dirty_working_tree"``).
- Never triggers on missing/broken tag state or unreadable HEAD SHA.
- Never triggers when ``0`` commits exist since the latest tag.
- Deduplicates alerts and auto-release triggers idempotently per
  ``(latest_tag, head_sha)`` under ``.ops/release_cadence_state.json``.

Honors wheel-safe stdlib + ``fractalpus.*`` imports only (zero ``scripts.*``)
and zero invented concurrency caps.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.vitals.live_hud_receipt_generator import atomic_write_json

from .ci_gate import CIStatus, StatusProvider, check_ci_status
from .git_history import _run_git, find_latest_tag, get_head_sha

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
DEFAULT_MAX_PRS_SINCE_TAG = 10
DEFAULT_MAX_MINUTES_SINCE_TAG = 30.0
DEFAULT_BRANCH = "main"
DEFAULT_TAG_PREFIX = "v"
ALERT_TAG = "[MICRO_RELEASE_DUE]"

DEFAULT_STATE_REL = Path(".ops") / "release_cadence_state.json"
DEFAULT_ALERT_REL = Path(".ops") / "release_cadence_alert.json"
DEFAULT_ALERT_LOG_REL = Path(".ops") / "release_cadence_alerts.jsonl"


@dataclass(frozen=True)
class ReleaseCadenceConfig:
    """Threshold and gating configuration for micro-release cadence checks."""

    max_prs_since_tag: int = DEFAULT_MAX_PRS_SINCE_TAG
    max_minutes_since_tag: float = DEFAULT_MAX_MINUTES_SINCE_TAG
    branch: str = DEFAULT_BRANCH
    tag_prefix: str = DEFAULT_TAG_PREFIX
    require_clean_tree: bool = True
    require_ci_green: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


@dataclass(frozen=True)
class CadenceEvaluation:
    """Structured result of one micro-release cadence evaluation."""

    due: bool
    reason: str
    latest_tag: str | None
    latest_tag_utc: str | None
    head_sha: str
    unreleased_commit_count: int
    elapsed_minutes: float | None
    max_prs_since_tag: int
    max_minutes_since_tag: float
    ci_green: bool
    ci_state: str
    ci_detail: str
    tree_clean: bool
    alert_emitted: bool = False
    alert_tag: str = ""
    triggered: bool = False
    deduplicated: bool = False
    trigger_result: dict[str, Any] | None = None
    evaluated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _parse_positive_int(name: str, value: Any, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"release_cadence.{name} must be an integer >= 1, got {value!r}")
    return value


def _parse_positive_float(name: str, value: Any, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"release_cadence.{name} must be a positive number, got {value!r}")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise ValueError(f"release_cadence.{name} must be a finite number > 0, got {value!r}")
    return parsed


def _parse_bool(name: str, value: Any, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise TypeError(f"release_cadence.{name} must be a boolean, got {value!r}")
    return value


def _parse_str(name: str, value: Any, default: str, *, allow_empty: bool = False) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise TypeError(f"release_cadence.{name} must be a string, got {value!r}")
    stripped = value.strip()
    if not allow_empty and not stripped:
        raise ValueError(f"release_cadence.{name} must be a non-empty string")
    return stripped if not allow_empty else value


def _read_config_section(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Config file '{path}' must contain a JSON object")
    section = raw.get("release_cadence")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise TypeError(f"Config section 'release_cadence' in '{path}' must be a JSON object")
    return dict(section)


def load_release_cadence_config(
    repo_root: Path | str,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> ReleaseCadenceConfig:
    """Load ``ReleaseCadenceConfig`` from layered JSON configs with optional overrides."""
    root = Path(repo_root).resolve()
    plugin_root = Path(__file__).resolve().parents[2]
    merged: dict[str, Any] = {}
    for candidate in (
        plugin_root / "fractalpus.config.json",
        root / "fractalpus.config.json",
        root / ".ops" / "fractalpus.json",
        root / ".ops" / "fractalpus.local.json",
    ):
        merged.update(_read_config_section(candidate))
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                merged[key] = value
    return ReleaseCadenceConfig(
        max_prs_since_tag=_parse_positive_int(
            "max_prs_since_tag",
            merged.get("max_prs_since_tag"),
            DEFAULT_MAX_PRS_SINCE_TAG,
        ),
        max_minutes_since_tag=_parse_positive_float(
            "max_minutes_since_tag",
            merged.get("max_minutes_since_tag"),
            DEFAULT_MAX_MINUTES_SINCE_TAG,
        ),
        branch=_parse_str("branch", merged.get("branch"), DEFAULT_BRANCH),
        tag_prefix=_parse_str(
            "tag_prefix",
            merged.get("tag_prefix"),
            DEFAULT_TAG_PREFIX,
            allow_empty=True,
        ),
        require_clean_tree=_parse_bool(
            "require_clean_tree",
            merged.get("require_clean_tree"),
            True,
        ),
        require_ci_green=_parse_bool(
            "require_ci_green",
            merged.get("require_ci_green"),
            True,
        ),
    )


def check_working_tree_clean(repo_root: Path) -> tuple[bool, str]:
    """Return ``(is_clean, detail)`` by inspecting ``git status --porcelain``."""
    proc = _run_git(repo_root, ["status", "--porcelain"])
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"git status exited {proc.returncode}"
        return (False, detail)
    dirty_lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if dirty_lines:
        return (False, f"{len(dirty_lines)} dirty path(s) in working tree")
    return (True, "clean")


def _verify_tag_commit(repo_root: Path, tag_name: str) -> str:
    proc = _run_git(repo_root, ["rev-parse", "--verify", f"refs/tags/{tag_name}^{{commit}}"])
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _count_commits_since_tag(repo_root: Path, tag_name: str, branch: str) -> int | None:
    proc = _run_git(repo_root, ["rev-list", "--count", f"{tag_name}..{branch}"])
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    try:
        count = int(raw)
    except ValueError:
        return None
    return count if count >= 0 else None


def _parse_iso_utc(iso_timestamp: str | None) -> datetime | None:
    if not iso_timestamp:
        return None
    text = iso_timestamp.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_dedup_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _append_alert_log(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)


def _normalize_trigger_result(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"ok": True}
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, bool):
        return {"ok": raw}
    return {"ok": True, "result": str(raw)}


def evaluate_micro_release_cadence(
    repo_root: Path | str,
    *,
    branch: str | None = None,
    tag_prefix: str | None = None,
    config: ReleaseCadenceConfig | None = None,
    ci_provider: StatusProvider | None = None,
    github_repo: str = "",
    require_clean_tree: bool | None = None,
    require_ci_green: bool | None = None,
    now_utc: datetime | None = None,
    state_path: Path | str | None = None,
    alert_path: Path | str | None = None,
    alert_log_path: Path | str | None = None,
    auto_trigger: Callable[[CadenceEvaluation], Any] | None = None,
    alert_emitter: Callable[[dict[str, Any]], Any] | None = None,
) -> CadenceEvaluation:
    """Evaluate micro-release cadence and emit/trigger idempotently when due."""
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)
    now_iso = now.isoformat()
    cfg = config or load_release_cadence_config(root)

    target_branch = branch if branch is not None else cfg.branch
    prefix = tag_prefix if tag_prefix is not None else cfg.tag_prefix
    enforce_clean = cfg.require_clean_tree if require_clean_tree is None else require_clean_tree
    enforce_ci = cfg.require_ci_green if require_ci_green is None else require_ci_green

    resolved_state_path = Path(state_path) if state_path is not None else root / DEFAULT_STATE_REL
    resolved_alert_path = Path(alert_path) if alert_path is not None else root / DEFAULT_ALERT_REL
    resolved_alert_log_path = (
        Path(alert_log_path) if alert_log_path is not None else root / DEFAULT_ALERT_LOG_REL
    )

    def _blocked(
        reason: str,
        *,
        latest_tag: str | None = None,
        latest_tag_utc: str | None = None,
        head_sha: str = "",
        commit_count: int = 0,
        elapsed_minutes: float | None = None,
        ci_green: bool = False,
        ci_state: str = "unchecked",
        ci_detail: str = "",
        tree_clean: bool = False,
    ) -> CadenceEvaluation:
        return CadenceEvaluation(
            due=False,
            reason=reason,
            latest_tag=latest_tag,
            latest_tag_utc=latest_tag_utc,
            head_sha=head_sha,
            unreleased_commit_count=commit_count,
            elapsed_minutes=elapsed_minutes,
            max_prs_since_tag=cfg.max_prs_since_tag,
            max_minutes_since_tag=cfg.max_minutes_since_tag,
            ci_green=ci_green,
            ci_state=ci_state,
            ci_detail=ci_detail,
            tree_clean=tree_clean,
            evaluated_utc=now_iso,
        )

    # 1. Fail-closed on dirty working tree or failed git status.
    tree_clean, tree_detail = check_working_tree_clean(root)
    if enforce_clean and not tree_clean:
        reason = "dirty_working_tree" if "dirty path" in tree_detail else "git_status_failed"
        return _blocked(reason, ci_detail=tree_detail, tree_clean=False)

    # 2. Resolve target branch HEAD SHA.
    head_sha = get_head_sha(root, branch=target_branch)
    if not head_sha:
        return _blocked(
            "invalid_head_sha",
            ci_detail=f"Unable to resolve HEAD SHA for '{target_branch}'",
            tree_clean=tree_clean,
        )

    # 3. Resolve and validate latest semver tag.
    latest_tag, _latest_sv, latest_tag_utc = find_latest_tag(root, prefix=prefix)
    if not latest_tag:
        return _blocked(
            "no_base_tag",
            head_sha=head_sha,
            tree_clean=tree_clean,
        )

    if not _verify_tag_commit(root, latest_tag):
        return _blocked(
            "broken_tag_state",
            latest_tag=latest_tag,
            latest_tag_utc=latest_tag_utc,
            head_sha=head_sha,
            tree_clean=tree_clean,
        )

    tag_dt = _parse_iso_utc(latest_tag_utc)
    if tag_dt is None:
        return _blocked(
            "broken_tag_state",
            latest_tag=latest_tag,
            latest_tag_utc=latest_tag_utc,
            head_sha=head_sha,
            tree_clean=tree_clean,
        )

    # 4. Count unreleased commits since latest tag.
    commit_count = _count_commits_since_tag(root, latest_tag, target_branch)
    if commit_count is None:
        return _blocked(
            "broken_tag_state",
            latest_tag=latest_tag,
            latest_tag_utc=latest_tag_utc,
            head_sha=head_sha,
            tree_clean=tree_clean,
        )

    raw_elapsed = (now - tag_dt).total_seconds() / 60.0
    elapsed_minutes = round(max(0.0, raw_elapsed), 3)

    if commit_count == 0:
        return _blocked(
            "no_unreleased_commits",
            latest_tag=latest_tag,
            latest_tag_utc=latest_tag_utc,
            head_sha=head_sha,
            commit_count=0,
            elapsed_minutes=elapsed_minutes,
            tree_clean=tree_clean,
        )

    # 5. Fail-closed on non-green CI when required.
    if enforce_ci:
        ci_status: CIStatus = check_ci_status(
            root,
            branch=target_branch,
            provider=ci_provider,
            github_repo=github_repo,
        )
        ci_green = bool(ci_status.green)
        ci_state = ci_status.state
        ci_detail = ci_status.detail
        if not ci_green:
            return _blocked(
                "main_ci_not_green",
                latest_tag=latest_tag,
                latest_tag_utc=latest_tag_utc,
                head_sha=head_sha,
                commit_count=commit_count,
                elapsed_minutes=elapsed_minutes,
                ci_green=False,
                ci_state=ci_state,
                ci_detail=ci_detail,
                tree_clean=tree_clean,
            )
    else:
        ci_green = True
        ci_state = "skipped"
        ci_detail = "require_ci_green=False"

    # 6. Evaluate release cadence thresholds.
    if commit_count >= cfg.max_prs_since_tag:
        due_reason = "pr_count_threshold"
    elif elapsed_minutes >= cfg.max_minutes_since_tag:
        due_reason = "age_threshold"
    else:
        return _blocked(
            "below_thresholds",
            latest_tag=latest_tag,
            latest_tag_utc=latest_tag_utc,
            head_sha=head_sha,
            commit_count=commit_count,
            elapsed_minutes=elapsed_minutes,
            ci_green=ci_green,
            ci_state=ci_state,
            ci_detail=ci_detail,
            tree_clean=tree_clean,
        )

    base_eval = CadenceEvaluation(
        due=True,
        reason=due_reason,
        latest_tag=latest_tag,
        latest_tag_utc=latest_tag_utc,
        head_sha=head_sha,
        unreleased_commit_count=commit_count,
        elapsed_minutes=elapsed_minutes,
        max_prs_since_tag=cfg.max_prs_since_tag,
        max_minutes_since_tag=cfg.max_minutes_since_tag,
        ci_green=ci_green,
        ci_state=ci_state,
        ci_detail=ci_detail,
        tree_clean=tree_clean,
        evaluated_utc=now_iso,
    )

    # 7. Idempotent (latest_tag, head_sha) deduplication.
    prev_state = _read_dedup_state(resolved_state_path)
    if (
        prev_state.get("latest_tag") == latest_tag
        and prev_state.get("head_sha") == head_sha
    ):
        return replace(base_eval, deduplicated=True)

    # 8. Emit structured [MICRO_RELEASE_DUE] alert and fire trigger hook.
    alert_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "alert_tag": ALERT_TAG,
        "reason": due_reason,
        "latest_tag": latest_tag,
        "latest_tag_utc": latest_tag_utc,
        "head_sha": head_sha,
        "unreleased_commit_count": commit_count,
        "elapsed_minutes": elapsed_minutes,
        "max_prs_since_tag": cfg.max_prs_since_tag,
        "max_minutes_since_tag": cfg.max_minutes_since_tag,
        "ci_state": ci_state,
        "evaluated_utc": now_iso,
        "message": (
            f"{ALERT_TAG} tag={latest_tag} head={head_sha[:12]} "
            f"commits={commit_count} elapsed_min={elapsed_minutes} reason={due_reason}"
        ),
    }
    atomic_write_json(resolved_alert_path, alert_payload)
    _append_alert_log(resolved_alert_log_path, alert_payload)
    logger.warning(alert_payload["message"])
    if alert_emitter is not None:
        alert_emitter(alert_payload)

    triggered = False
    trigger_result: dict[str, Any] | None = None
    trigger_failed = False
    if auto_trigger is not None:
        try:
            trigger_result = _normalize_trigger_result(auto_trigger(base_eval))
            triggered = bool(trigger_result.get("ok", True))
            trigger_failed = not triggered
        except Exception as exc:  # noqa: BLE001 - capture trigger error cleanly
            triggered = False
            trigger_failed = True
            trigger_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    if not trigger_failed:
        dedup_state: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "alert_tag": ALERT_TAG,
            "latest_tag": latest_tag,
            "head_sha": head_sha,
            "reason": due_reason,
            "unreleased_commit_count": commit_count,
            "elapsed_minutes": elapsed_minutes,
            "triggered": triggered,
            "trigger_result": trigger_result,
            "recorded_utc": now_iso,
        }
        atomic_write_json(resolved_state_path, dedup_state)

    return replace(
        base_eval,
        alert_emitted=True,
        alert_tag=ALERT_TAG,
        triggered=triggered,
        deduplicated=False,
        trigger_result=trigger_result,
    )


def run_micro_release_cadence_tick(
    repo_root: Path | str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run one cadence evaluation and return a JSON-serializable tick phase dict."""
    evaluation = evaluate_micro_release_cadence(repo_root, **kwargs)
    return {"ok": True, **evaluation.to_dict()}


__all__ = [
    "ALERT_TAG",
    "DEFAULT_ALERT_LOG_REL",
    "DEFAULT_ALERT_REL",
    "DEFAULT_BRANCH",
    "DEFAULT_MAX_MINUTES_SINCE_TAG",
    "DEFAULT_MAX_PRS_SINCE_TAG",
    "DEFAULT_STATE_REL",
    "DEFAULT_TAG_PREFIX",
    "SCHEMA_VERSION",
    "CadenceEvaluation",
    "ReleaseCadenceConfig",
    "check_working_tree_clean",
    "evaluate_micro_release_cadence",
    "load_release_cadence_config",
    "run_micro_release_cadence_tick",
]
