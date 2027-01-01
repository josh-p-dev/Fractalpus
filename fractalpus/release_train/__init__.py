"""Autonomous Continuous Micro-Release Train package."""

from __future__ import annotations

import importlib.util as _importlib_util
import sys as _sys
from pathlib import Path as _Path

_LEGACY_PATH = _Path(__file__).resolve().parent.parent / "release_train.py"
if _LEGACY_PATH.is_file():
    _legacy_spec = _importlib_util.spec_from_file_location(
        "fractalpus._release_train_legacy",
        _LEGACY_PATH,
    )
    if _legacy_spec is not None and _legacy_spec.loader is not None:
        _legacy_mod = _importlib_util.module_from_spec(_legacy_spec)
        _sys.modules.setdefault("fractalpus._release_train_legacy", _legacy_mod)
        _legacy_spec.loader.exec_module(_legacy_mod)
        for _attr in dir(_legacy_mod):
            if not (_attr.startswith("__") and _attr.endswith("__")):
                globals()[_attr] = getattr(_legacy_mod, _attr)

from .behavioral_delta_gate import (
    BehavioralDeltaGateResult,
    CommandRunner,
    render_verified_live_delta_markdown,
    run_behavioral_delta_gate,
    sanitize_release_notes_text,
)
from .changelog import (
    SECTION_ORDER,
    build_structured_changelog,
    render_markdown_changelog,
)
from .ci_gate import CIStatus, StatusProvider, check_ci_status
from .clean_room_gate import CleanRoomGateResult, run_clean_room_gate
from .git_history import (
    ParsedCommit,
    Semver,
    compute_next_version,
    determine_bump_kind,
    find_latest_tag,
    get_head_sha,
    list_unreleased_commits,
    parse_conventional_commit,
    resolve_github_repo,
)
from .parity import ParityResult, run_parity_check
from .policy import ReleaseTrainPolicy, load_policy
from .receipts import (
    load_latest_behavioral_delta_receipt,
    load_latest_receipt,
    record_clean_micro_release,
    write_behavioral_delta_receipt,
    write_latest_notification,
    write_receipt,
)
from .reconcile_facade import (
    build_dry_run_reconcile_plan,
    reconcile_release_train,
)
from .runner import (
    REASON_BEHAVIORAL_DELTA_FAILED,
    REASON_BELOW_MIN_COMMITS,
    REASON_CI_NOT_GREEN,
    REASON_CLEAN_ROOM_FAILED,
    REASON_COOLDOWN_ACTIVE,
    REASON_DISABLED,
    REASON_NO_UNRELEASED_COMMITS,
    REASON_PARITY_FAILED,
    REASON_READY,
    generate_changelog,
    get_status,
    plan_release,
    run_release,
    verify_published_release_assets,
)

__all__ = [
    "REASON_BEHAVIORAL_DELTA_FAILED",
    "REASON_BELOW_MIN_COMMITS",
    "REASON_CI_NOT_GREEN",
    "REASON_CLEAN_ROOM_FAILED",
    "REASON_COOLDOWN_ACTIVE",
    "REASON_DISABLED",
    "REASON_NO_UNRELEASED_COMMITS",
    "REASON_PARITY_FAILED",
    "REASON_READY",
    "SECTION_ORDER",
    "BehavioralDeltaGateResult",
    "CIStatus",
    "CleanRoomGateResult",
    "CommandRunner",
    "ParityResult",
    "ParsedCommit",
    "ReleaseTrainPolicy",
    "Semver",
    "StatusProvider",
    "build_dry_run_reconcile_plan",
    "build_structured_changelog",
    "check_ci_status",
    "compute_next_version",
    "determine_bump_kind",
    "find_latest_tag",
    "generate_changelog",
    "get_head_sha",
    "get_status",
    "list_unreleased_commits",
    "load_latest_behavioral_delta_receipt",
    "load_latest_receipt",
    "load_policy",
    "parse_conventional_commit",
    "plan_release",
    "reconcile_release_train",
    "record_clean_micro_release",
    "render_markdown_changelog",
    "render_verified_live_delta_markdown",
    "resolve_github_repo",
    "run_behavioral_delta_gate",
    "run_clean_room_gate",
    "run_parity_check",
    "run_release",
    "sanitize_release_notes_text",
    "verify_published_release_assets",
    "write_behavioral_delta_receipt",
    "write_latest_notification",
    "write_receipt",
]
