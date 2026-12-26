"""Action-space demotion rules, data models, and safety validators."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
from pathlib import Path
import re
import shlex
from typing import Any

from fractalpus.smartscripts._primitives import SkillCondition
from fractalpus.smartscripts.trajectory_cerebellum import (
    BrowserAnchor,
    CliAnchor,
    TrajectoryStep,
)

from .constants import (
    TIER_LOCAL_CODE,
    _HOST_HOME_PATH_RE,
    _SECRET_PATTERN_SPECS,
    _facade_attr,
)
from .safety_motifs import _extract_template_vars_from_step, _step_text_blob

# ---------------------------------------------------------------------------
# UI-TARS-2 Hybrid GUI+CLI+FS Action-Space Demotion Compiler (#2144)
# ---------------------------------------------------------------------------

_SHELL_META_RE = re.compile(r"(?:;|&&|\|\||\||`|\$\(|>>?|<<?|\n|\r)")

_SAFE_CLI_ALLOWLIST: frozenset[str] = frozenset(
    {
        "git", "pytest", "python", "python3", "ruff", "mypy", "flake8", "black",
        "isort", "npm", "npx", "pnpm", "yarn", "node", "cargo", "rustc", "go",
        "make", "cmake", "gh", "ls", "dir", "cat", "head", "tail", "wc", "find",
        "rg", "grep", "echo", "pwd", "which", "where", "fractalpus", "uv", "pip",
        "poetry", "tsc", "eslint", "vitest", "jest",
    }
)

_UNSAFE_CLI_BINARIES: frozenset[str] = frozenset(
    {
        "rm", "rmdir", "del", "erase", "format", "mkfs", "dd", "fdisk",
        "shutdown", "reboot", "chmod", "chown", "sudo", "su", "curl", "wget",
        "powershell", "pwsh", "cmd", "bash", "sh", "zsh",
    }
)

_SAFE_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "status", "diff", "log", "add", "commit", "branch", "checkout",
        "switch", "show", "rev-parse", "stash", "tag",
    }
)

_SAFE_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/{}-]+$")
_FORBIDDEN_FS_PATH_RE = re.compile(
    r"(?:^|[/\\])(?:\.env(?:\.[A-Za-z0-9_-]+)?|id_rsa(?:\.pub)?|credentials\.json|secrets|\.ssh|passwd|shadow)(?:$|[/\\])",
    re.IGNORECASE,
)

_BROWSER_APP_RE = re.compile(
    r"(?:chrome|chromium|msedge|edge|firefox|safari|brave|arc|browser)",
    re.IGNORECASE,
)
_TERMINAL_APP_RE = re.compile(
    r"(?:terminal|powershell|pwsh|bash|zsh|console|shell|iterm|wt\.exe|cmd\.exe|integrated\s*terminal)",
    re.IGNORECASE,
)
_GIT_PANEL_RE = re.compile(
    r"(?:source\s*control|\bgit\b|\bscm\b|git\s*panel|git\s*changes|staged\s*changes)",
    re.IGNORECASE,
)


@dataclass
class DemotionMatch:
    """Result of a single demotion rule matching a GUI step window."""

    rule_name: str
    start_index: int
    end_index: int
    demoted_step: TrajectoryStep
    original_steps_count: int
    target_modality: str
    target_action: str
    reason: str
    preserved_params: list[str] = field(default_factory=list)
    preserved_postconditions: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_name": str(self.rule_name),
            "start_index": int(self.start_index),
            "end_index": int(self.end_index),
            "original_steps_count": int(self.original_steps_count),
            "target_modality": str(self.target_modality),
            "target_action": str(self.target_action),
            "reason": str(self.reason),
            "preserved_params": list(self.preserved_params),
            "preserved_postconditions": int(self.preserved_postconditions),
        }


@dataclass
class DemotionRule:
    """Self-contained cellular rule for demoting GUI sub-sequences to local_code."""

    name: str
    description: str
    target_modality: str
    matcher: Callable[[Sequence[TrajectoryStep], int, list[dict[str, Any]]], DemotionMatch | None]
    priority: int = 100


@dataclass
class DemotionReport:
    """Structured receipt emitted by :class:`ActionSpaceDemotionCompiler`."""

    demoted_sequences_count: int = 0
    demoted_steps_count: int = 0
    original_gui_steps_count: int = 0
    resulting_steps_count: int = 0
    demotion_ratio: float = 0.0
    demotion_rules_applied: list[str] = field(default_factory=list)
    demotion_receipts: list[dict[str, Any]] = field(default_factory=list)
    blocked_unsafe_demotions: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "demoted_sequences_count": int(self.demoted_sequences_count),
            "demoted_steps_count": int(self.demoted_steps_count),
            "original_gui_steps_count": int(self.original_gui_steps_count),
            "resulting_steps_count": int(self.resulting_steps_count),
            "demotion_ratio": round(float(self.demotion_ratio), 6),
            "demotion_rules_applied": list(self.demotion_rules_applied),
            "demotion_receipts": copy.deepcopy(self.demotion_receipts),
            "blocked_unsafe_demotions": copy.deepcopy(self.blocked_unsafe_demotions),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DemotionReport:
        return cls(
            demoted_sequences_count=int(data.get("demoted_sequences_count", 0)),
            demoted_steps_count=int(data.get("demoted_steps_count", 0)),
            original_gui_steps_count=int(data.get("original_gui_steps_count", 0)),
            resulting_steps_count=int(data.get("resulting_steps_count", 0)),
            demotion_ratio=float(data.get("demotion_ratio", 0.0)),
            demotion_rules_applied=[str(r) for r in (data.get("demotion_rules_applied") or [])],
            demotion_receipts=copy.deepcopy(list(data.get("demotion_receipts") or [])),
            blocked_unsafe_demotions=copy.deepcopy(list(data.get("blocked_unsafe_demotions") or [])),
        )


def _hotkey_norm(step: TrajectoryStep) -> str:
    if step.action != "hotkey":
        return ""
    raw = step.params.get("keys") or step.params.get("hotkey") or step.params.get("key") or ""
    if isinstance(raw, (list, tuple)):
        return "+".join(str(x).strip().lower() for x in raw if str(x).strip())
    return re.sub(r"\s+", "", str(raw).strip().lower())


def _is_enter_confirm_step(step: TrajectoryStep) -> bool:
    if step.modality != "desktop":
        return False
    if step.action == "hotkey" and _hotkey_norm(step) in {"enter", "return"}:
        return True
    if step.action == "click":
        blob = _step_text_blob(step).lower()
        return any(tok in blob for tok in ("open", "save", "ok", "confirm", "submit", "choose", "select folder"))
    return False


def _validate_safe_fs_path(raw_path: str) -> tuple[bool, str, str]:
    """Validate and normalize a filesystem path for demoted FS nodes."""
    if not isinstance(raw_path, str):
        return False, "", "non_string_path"
    cleaned = raw_path.strip()
    if not cleaned:
        return False, "", "empty_path"
    if "\x00" in cleaned:
        return False, "", "null_byte_in_path"
    if _SHELL_META_RE.search(cleaned):
        return False, "", "shell_metachar_in_path"

    normalized = cleaned.replace("\\", "/")
    segments = [seg for seg in normalized.split("/") if seg]
    if any(seg == ".." for seg in segments) or ".." in normalized:
        return False, "", "path_traversal_blocked"
    if _FORBIDDEN_FS_PATH_RE.search(normalized):
        return False, "", "forbidden_secret_path"
    for pattern, reason in _SECRET_PATTERN_SPECS:
        if pattern.search(normalized):
            return False, "", reason
    if _HOST_HOME_PATH_RE.search(normalized):
        return False, "", "unredacted_host_user_path"

    # Collapse duplicate slashes while preserving template tokens like {{path}}.
    collapsed = re.sub(r"/{2,}", "/", normalized)
    return True, collapsed, ""


def _validate_safe_cli_argv(raw_command: str) -> tuple[bool, list[str], str]:
    """Strictly tokenize and validate a CLI command for demotion (fail-closed)."""
    if not isinstance(raw_command, str) or not raw_command.strip():
        return False, [], "empty_command"
    cmd = raw_command.strip()
    if _SHELL_META_RE.search(cmd):
        return False, [], "shell_injection_metachar_blocked"
    for pattern, reason in _SECRET_PATTERN_SPECS:
        if pattern.search(cmd):
            return False, [], reason
    if _HOST_HOME_PATH_RE.search(cmd):
        return False, [], "unredacted_host_user_path"

    try:
        argv = shlex.split(cmd, posix=True)
    except ValueError:
        return False, [], "unbalanced_shell_quotes"
    if not argv:
        return False, [], "empty_argv"

    binary = Path(argv[0]).name.lower()
    if binary.endswith(".exe"):
        binary = binary[:-4]
    if binary in _UNSAFE_CLI_BINARIES:
        return False, [], f"destructive_or_unsafe_binary:{binary}"
    if binary not in _SAFE_CLI_ALLOWLIST:
        return False, [], f"unlisted_cli_binary:{binary}"

    lower_args = [a.lower() for a in argv[1:]]
    if "--no-verify" in lower_args:
        return False, [], "hook_bypass_no_verify"

    for arg in argv[1:]:
        if _FORBIDDEN_FS_PATH_RE.search(arg.replace("\\", "/")):
            return False, [], "forbidden_secret_path_in_argv"
        if ".." in arg.replace("\\", "/").split("/"):
            return False, [], "path_traversal_in_argv"

    if binary == "git":
        if len(argv) < 2:
            return False, [], "incomplete_git_command"
        subcmd = argv[1].lower()
        if subcmd not in _SAFE_GIT_SUBCOMMANDS:
            return False, [], f"disallowed_git_subcommand:{subcmd}"
        if any(flag in {"-f", "--force", "--force-with-lease", "--hard"} for flag in lower_args):
            return False, [], "destructive_git_flag_blocked"
        if subcmd == "clean" or (subcmd == "reset" and "--hard" in lower_args):
            return False, [], "destructive_git_command_blocked"

    if binary in {"python", "python3"} and ("-c" in lower_args):
        return False, [], "inline_code_execution_blocked"
    if binary == "node" and ("-e" in lower_args or "--eval" in lower_args):
        return False, [], "inline_code_execution_blocked"

    return True, argv, ""


def _merge_demoted_contracts(
    original_steps: Sequence[TrajectoryStep],
    demoted_step: TrajectoryStep,
    *,
    rule_name: str,
) -> tuple[bool, TrajectoryStep, list[str], str]:
    """Preserve postconditions, expected outputs, and {{param}} vars on demoted step."""
    orig_vars: set[str] = set()
    merged_expected: dict[str, Any] = {}
    merged_outputs: dict[str, Any] = {}
    merged_post: list[SkillCondition] = []
    seen_post: set[tuple[str, str, str]] = set()

    for orig in original_steps:
        orig_vars.update(_extract_template_vars_from_step(orig))
        merged_expected.update(copy.deepcopy(orig.expected_outputs))
        merged_outputs.update(copy.deepcopy(orig.outputs))
        for cond in orig.postconditions:
            key = (cond.name, cond.field_path, cond.operator)
            if key not in seen_post:
                seen_post.add(key)
                merged_post.append(copy.deepcopy(cond))

    demoted_vars = _extract_template_vars_from_step(demoted_step)
    missing_vars = sorted(orig_vars - demoted_vars)
    if missing_vars:
        return False, demoted_step, [], f"lost_template_vars:{','.join(missing_vars)}"

    demoted_step.expected_outputs = {**merged_expected, **demoted_step.expected_outputs}
    demoted_step.outputs = {**merged_outputs, **demoted_step.outputs}
    existing_post = {(c.name, c.field_path, c.operator) for c in demoted_step.postconditions}
    for cond in merged_post:
        key = (cond.name, cond.field_path, cond.operator)
        if key not in existing_post:
            demoted_step.postconditions.append(cond)
            existing_post.add(key)

    demoted_step.metadata["demotion"] = {
        "rule": rule_name,
        "original_step_count": len(original_steps),
        "original_modalities": [s.modality for s in original_steps],
        "original_actions": [s.action for s in original_steps],
    }
    demoted_step.metadata["execution_tier"] = TIER_LOCAL_CODE
    demoted_step.succeeded = all(s.succeeded for s in original_steps)
    demoted_step.latency_ms = min(
        1.0,
        sum(float(s.latency_ms or 0.0) for s in original_steps),
    )
    demoted_step.tokens_used = 0
    return True, demoted_step, sorted(demoted_vars), ""


def _rule_file_dialog_to_fs(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote File Open/Save/List/Stat GUI dialog sequences to deterministic ``fs`` ops."""
    step = steps[idx]
    if step.modality != "desktop":
        return None

    blob = _step_text_blob(step).lower()
    hk = _hotkey_norm(step)

    fs_action: str | None = None
    if hk in {"ctrl+o", "cmd+o"} or any(k in blob for k in ("open file", "file_open", "file->open", "open dialog")):
        fs_action = "fs_read"
    elif hk in {"ctrl+s", "cmd+s"} or any(k in blob for k in ("save file", "save as", "file_save", "file->save")):
        fs_action = "fs_write"
    elif any(k in blob for k in ("choose directory", "select folder", "open folder", "list directory", "dir_picker")):
        fs_action = "fs_list"
    elif any(k in blob for k in ("file properties", "file stat", "file info")):
        fs_action = "fs_stat"
    elif step.action == "click" and "file" in blob and idx + 1 < len(steps):
        nxt_blob = _step_text_blob(steps[idx + 1]).lower()
        if "open" in nxt_blob:
            fs_action = "fs_read"
        elif "save" in nxt_blob:
            fs_action = "fs_write"
        elif "folder" in nxt_blob or "directory" in nxt_blob:
            fs_action = "fs_list"

    if fs_action is None:
        return None

    # Locate typed path (either in current step or within next 2 steps).
    cursor = idx + 1
    raw_path = str(step.params.get("path") or step.params.get("file_path") or "").strip()
    content_val = step.params.get("content")
    source_var = step.params.get("source_var")

    if not raw_path and cursor < len(steps) and steps[cursor].modality == "desktop" and steps[cursor].action == "click":
        sub_blob = _step_text_blob(steps[cursor]).lower()
        if any(k in sub_blob for k in ("open", "save", "folder", "directory", "path", "filename")):
            cursor += 1

    if not raw_path and cursor < len(steps) and steps[cursor].modality == "desktop" and steps[cursor].action == "type":
        raw_path = str(
            steps[cursor].params.get("text")
            or steps[cursor].params.get("path")
            or steps[cursor].params.get("file_path")
            or ""
        ).strip()
        if content_val is None:
            content_val = steps[cursor].params.get("content")
        if source_var is None:
            source_var = steps[cursor].params.get("source_var")
        cursor += 1

    if cursor < len(steps) and _is_enter_confirm_step(steps[cursor]):
        if content_val is None:
            content_val = steps[cursor].params.get("content")
        cursor += 1

    if not raw_path:
        return None

    # Fail-closed for fs_write if no explicit content/source_var is attached.
    if fs_action == "fs_write" and content_val is None and source_var is None:
        return None

    safe_ok, norm_path, err = _validate_safe_fs_path(raw_path)
    if not safe_ok:
        blocked.append(
            {
                "rule_name": "file_dialog_to_fs",
                "start_index": idx,
                "end_index": cursor,
                "reason": err,
            }
        )
        return None

    params: dict[str, Any] = {"path": norm_path}
    if fs_action == "fs_write":
        if content_val is not None:
            params["content"] = content_val
        if source_var is not None:
            params["source_var"] = source_var

    demoted = TrajectoryStep(
        step_index=idx,
        modality="fs",
        action=fs_action,
        params=params,
        metadata={"demoted_from": "file_dialog_to_fs"},
    )
    return DemotionMatch(
        rule_name="file_dialog_to_fs",
        start_index=idx,
        end_index=cursor,
        demoted_step=demoted,
        original_steps_count=cursor - idx,
        target_modality="fs",
        target_action=fs_action,
        reason=f"demoted {cursor - idx}-step file dialog sequence to deterministic {fs_action}",
    )


def _rule_git_gui_to_cli(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote IDE Source Control / Git GUI panel clicks to deterministic local git CLI."""
    step = steps[idx]
    if step.modality != "desktop":
        return None

    blob = _step_text_blob(step)
    if not _GIT_PANEL_RE.search(blob):
        return None

    blob_l = blob.lower()
    cwd = str(step.params.get("cwd") or step.params.get("repo_path") or ".")

    # Fail-closed block on destructive git GUI actions.
    if any(
        bad in blob_l
        for bad in ("force push", "force-push", "push --force", "reset --hard", "hard reset", "clean -f", "--no-verify")
    ):
        blocked.append(
            {
                "rule_name": "git_gui_to_cli",
                "start_index": idx,
                "end_index": idx + 1,
                "reason": "destructive_git_gui_action_blocked",
            }
        )
        return None

    cursor = idx + 1
    argv: list[str] | None = None

    if "status" in blob_l or "refresh changes" in blob_l:
        argv = ["git", "status", "--short"]
    elif "diff" in blob_l:
        path_val = str(step.params.get("path") or step.params.get("file_path") or "").strip()
        if path_val:
            ok_p, norm_p, err_p = _validate_safe_fs_path(path_val)
            if not ok_p:
                blocked.append({"rule_name": "git_gui_to_cli", "start_index": idx, "end_index": cursor, "reason": err_p})
                return None
            argv = ["git", "diff", "--", norm_p]
        else:
            argv = ["git", "diff"]
    elif "stage" in blob_l or "git add" in blob_l:
        path_val = str(step.params.get("path") or step.params.get("file_path") or "").strip()
        if path_val:
            ok_p, norm_p, err_p = _validate_safe_fs_path(path_val)
            if not ok_p:
                blocked.append({"rule_name": "git_gui_to_cli", "start_index": idx, "end_index": cursor, "reason": err_p})
                return None
            argv = ["git", "add", "--", norm_p]
        elif "all" in blob_l or "tracked" in blob_l:
            argv = ["git", "add", "-u"]
    elif "commit" in blob_l:
        msg = str(step.params.get("message") or step.params.get("commit_message") or "").strip()
        if not msg and cursor < len(steps) and steps[cursor].modality == "desktop" and steps[cursor].action == "type":
            msg = str(steps[cursor].params.get("text") or "").strip()
            cursor += 1
        if cursor < len(steps) and steps[cursor].modality == "desktop":
            nxt_l = _step_text_blob(steps[cursor]).lower()
            if _is_enter_confirm_step(steps[cursor]) or "commit" in nxt_l:
                cursor += 1
        if not msg:
            return None
        if "--no-verify" in msg.lower():
            blocked.append(
                {
                    "rule_name": "git_gui_to_cli",
                    "start_index": idx,
                    "end_index": cursor,
                    "reason": "hook_bypass_no_verify",
                }
            )
            return None
        argv = ["git", "commit", "-m", msg]
    elif "branch" in blob_l or "checkout" in blob_l or "switch" in blob_l:
        branch = str(step.params.get("branch") or "").strip()
        create = bool(step.params.get("create", False) or "create" in blob_l or "new branch" in blob_l)
        if not branch and cursor < len(steps) and steps[cursor].modality == "desktop" and steps[cursor].action == "type":
            branch = str(steps[cursor].params.get("text") or "").strip()
            cursor += 1
        if cursor < len(steps) and _is_enter_confirm_step(steps[cursor]):
            cursor += 1
        if not branch or branch.startswith("-") or not _SAFE_BRANCH_NAME_RE.fullmatch(branch):
            return None
        if "switch" in blob_l:
            argv = ["git", "switch", "-c", branch] if create else ["git", "switch", branch]
        else:
            argv = ["git", "checkout", "-b", branch] if create else ["git", "checkout", branch]
    elif "log" in blob_l or "history" in blob_l:
        argv = ["git", "log", "-n", "10", "--oneline"]

    if not argv:
        return None

    demoted = TrajectoryStep(
        step_index=idx,
        modality="cli",
        action="exec",
        params={"argv": list(argv), "cwd": cwd},
        cli_anchor=CliAnchor(argv=list(argv), cwd_pattern=cwd, expected_exit_code=0),
        metadata={"demoted_from": "git_gui_to_cli"},
    )
    return DemotionMatch(
        rule_name="git_gui_to_cli",
        start_index=idx,
        end_index=cursor,
        demoted_step=demoted,
        original_steps_count=cursor - idx,
        target_modality="cli",
        target_action="exec",
        reason=f"demoted {cursor - idx}-step Git GUI panel sequence to deterministic `{' '.join(argv[:2])}` CLI",
    )


def _rule_clipboard_relay_to_dataflow(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote Focus-Source -> [Select-All] -> Copy -> Focus-Target -> Paste to direct dataflow."""
    if idx + 2 >= len(steps):
        return None
    s0 = steps[idx]
    if s0.modality != "desktop" or s0.action not in {"focus_window", "click"}:
        return None

    cursor = idx + 1
    # Optional Ctrl+A / Cmd+A select-all.
    if cursor < len(steps) and steps[cursor].modality == "desktop" and _hotkey_norm(steps[cursor]) in {"ctrl+a", "cmd+a"}:
        cursor += 1

    # Required Copy step (Ctrl+C / Cmd+C or click Copy).
    if cursor >= len(steps) or steps[cursor].modality != "desktop":
        return None
    copy_step = steps[cursor]
    is_copy = _hotkey_norm(copy_step) in {"ctrl+c", "cmd+c"} or (
        copy_step.action == "click" and "copy" in _step_text_blob(copy_step).lower()
    )
    if not is_copy:
        return None
    cursor += 1

    # Required Focus-Target step.
    if cursor >= len(steps) or steps[cursor].modality != "desktop" or steps[cursor].action not in {"focus_window", "click"}:
        return None
    target_step = steps[cursor]
    cursor += 1

    # Required Paste step (Ctrl+V / Cmd+V or click Paste).
    if cursor >= len(steps) or steps[cursor].modality != "desktop":
        return None
    paste_step = steps[cursor]
    is_paste = _hotkey_norm(paste_step) in {"ctrl+v", "cmd+v"} or (
        paste_step.action == "click" and "paste" in _step_text_blob(paste_step).lower()
    )
    if not is_paste:
        return None
    cursor += 1

    source_id = str(
        s0.params.get("source_path")
        or s0.params.get("source_var")
        or s0.params.get("target")
        or (s0.desktop_anchor.uia_name if s0.desktop_anchor else "")
        or (s0.desktop_anchor.window_title_pattern if s0.desktop_anchor else "")
    ).strip()
    target_id = str(
        target_step.params.get("target_path")
        or target_step.params.get("target_var")
        or target_step.params.get("target")
        or (target_step.desktop_anchor.uia_name if target_step.desktop_anchor else "")
        or (target_step.desktop_anchor.window_title_pattern if target_step.desktop_anchor else "")
    ).strip()
    if not source_id or not target_id:
        return None

    params: dict[str, Any] = {
        "source": source_id,
        "target": target_id,
        "binding_var": str(
            paste_step.params.get("binding_var")
            or copy_step.params.get("binding_var")
            or f"relay_{idx}"
        ),
    }
    if "source_path" in s0.params:
        ok_s, norm_s, err_s = _validate_safe_fs_path(str(s0.params["source_path"]))
        if not ok_s:
            blocked.append({"rule_name": "clipboard_relay_to_dataflow", "start_index": idx, "end_index": cursor, "reason": err_s})
            return None
        params["source_path"] = norm_s
    if "target_path" in target_step.params:
        ok_t, norm_t, err_t = _validate_safe_fs_path(str(target_step.params["target_path"]))
        if not ok_t:
            blocked.append({"rule_name": "clipboard_relay_to_dataflow", "start_index": idx, "end_index": cursor, "reason": err_t})
            return None
        params["target_path"] = norm_t

    demoted = TrajectoryStep(
        step_index=idx,
        modality="fs",
        action="data_transfer",
        params=params,
        metadata={"demoted_from": "clipboard_relay_to_dataflow"},
    )
    return DemotionMatch(
        rule_name="clipboard_relay_to_dataflow",
        start_index=idx,
        end_index=cursor,
        demoted_step=demoted,
        original_steps_count=cursor - idx,
        target_modality="fs",
        target_action="data_transfer",
        reason=f"demoted {cursor - idx}-step clipboard copy-paste relay to deterministic local data_transfer",
    )


def _rule_terminal_gui_to_cli(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote Click Terminal Pane -> Type Safe Command -> Enter to deterministic CliAnchor."""
    if idx + 1 >= len(steps):
        return None
    s0 = steps[idx]
    if s0.modality != "desktop" or s0.action not in {"click", "focus_window"}:
        return None
    if not _TERMINAL_APP_RE.search(_step_text_blob(s0)):
        return None

    s1 = steps[idx + 1]
    if s1.modality != "desktop" or s1.action != "type":
        return None
    raw_cmd = str(s1.params.get("text") or s1.params.get("command") or "").strip()
    if not raw_cmd:
        return None

    cursor = idx + 2
    if cursor < len(steps) and _is_enter_confirm_step(steps[cursor]):
        cursor += 1

    ok_cmd, argv, err_cmd = _validate_safe_cli_argv(raw_cmd)
    if not ok_cmd:
        blocked.append(
            {
                "rule_name": "terminal_gui_to_cli",
                "start_index": idx,
                "end_index": cursor,
                "reason": err_cmd,
            }
        )
        return None

    cwd = str(s0.params.get("cwd") or s1.params.get("cwd") or ".")
    demoted = TrajectoryStep(
        step_index=idx,
        modality="cli",
        action="exec",
        params={"argv": list(argv), "cwd": cwd},
        cli_anchor=CliAnchor(argv=list(argv), cwd_pattern=cwd, expected_exit_code=0),
        metadata={"demoted_from": "terminal_gui_to_cli"},
    )
    return DemotionMatch(
        rule_name="terminal_gui_to_cli",
        start_index=idx,
        end_index=cursor,
        demoted_step=demoted,
        original_steps_count=cursor - idx,
        target_modality="cli",
        target_action="exec",
        reason=f"demoted {cursor - idx}-step terminal GUI sequence to deterministic CLI `{argv[0]}`",
    )


def _rule_browser_pixel_to_dom(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote browser address-bar GUI typing or pixel clicks with DOM/ARIA metadata to BrowserAnchor."""
    step = steps[idx]
    if step.modality != "desktop":
        return None

    blob = _step_text_blob(step)
    blob_l = blob.lower()
    hk = _hotkey_norm(step)

    # Case A: Browser address bar / omnibox navigation sequence.
    is_url_bar = (
        hk in {"ctrl+l", "cmd+l"}
        or any(tok in blob_l for tok in ("address bar", "address_bar", "omnibox", "url bar", "url_bar", "location bar"))
    )
    if is_url_bar and idx + 1 < len(steps) and steps[idx + 1].modality == "desktop" and steps[idx + 1].action == "type":
        raw_url = str(steps[idx + 1].params.get("text") or steps[idx + 1].params.get("url") or "").strip()
        cursor = idx + 2
        if cursor < len(steps) and _is_enter_confirm_step(steps[cursor]):
            cursor += 1
        if not raw_url:
            return None
        if not (raw_url.startswith("https://") or raw_url.startswith("http://") or raw_url.startswith("{{")):
            blocked.append(
                {
                    "rule_name": "browser_pixel_to_dom",
                    "start_index": idx,
                    "end_index": cursor,
                    "reason": "unsafe_or_non_http_url_scheme",
                }
            )
            return None
        demoted = TrajectoryStep(
            step_index=idx,
            modality="browser",
            action="navigate",
            params={"url": raw_url},
            browser_anchor=BrowserAnchor(url_pattern=raw_url),
            metadata={"demoted_from": "browser_pixel_to_dom"},
        )
        return DemotionMatch(
            rule_name="browser_pixel_to_dom",
            start_index=idx,
            end_index=cursor,
            demoted_step=demoted,
            original_steps_count=cursor - idx,
            target_modality="browser",
            target_action="navigate",
            reason=f"demoted {cursor - idx}-step browser address-bar GUI sequence to deterministic browser navigate",
        )

    # Case B: Single pixel click inside a browser carrying recorded DOM/ARIA selector metadata.
    if step.action == "click" and _BROWSER_APP_RE.search(blob):
        css = str(step.params.get("css_selector") or step.metadata.get("css_selector") or "").strip()
        testid = str(step.params.get("data_testid") or step.metadata.get("data_testid") or "").strip()
        ax_role = str(step.params.get("ax_role") or step.metadata.get("ax_role") or "").strip()
        ax_name = str(step.params.get("ax_name") or step.metadata.get("ax_name") or "").strip()
        url_pat = str(step.params.get("url") or step.metadata.get("url_pattern") or "").strip()
        if css or testid or (ax_role and ax_name):
            demoted = TrajectoryStep(
                step_index=idx,
                modality="browser",
                action="click",
                params={k: v for k, v in step.params.items() if k not in {"x", "y", "bbox", "roi_norm_milli"}},
                browser_anchor=BrowserAnchor(
                    url_pattern=url_pat,
                    css_selector=css,
                    ax_role=ax_role,
                    ax_name=ax_name,
                    data_testid=testid,
                ),
                metadata={"demoted_from": "browser_pixel_to_dom"},
            )
            return DemotionMatch(
                rule_name="browser_pixel_to_dom",
                start_index=idx,
                end_index=idx + 1,
                demoted_step=demoted,
                original_steps_count=1,
                target_modality="browser",
                target_action="click",
                reason="demoted browser pixel-click to deterministic DOM/ARIA BrowserAnchor click",
            )

    return None


DEFAULT_DEMOTION_RULES: tuple[DemotionRule, ...] = (
    DemotionRule(
        name="file_dialog_to_fs",
        description="Demote GUI file-open/save/list/stat dialogs to deterministic fs local_code ops.",
        target_modality="fs",
        matcher=_rule_file_dialog_to_fs,
        priority=10,
    ),
    DemotionRule(
        name="git_gui_to_cli",
        description="Demote IDE Source Control / Git GUI clicks to deterministic local git CLI nodes.",
        target_modality="cli",
        matcher=_rule_git_gui_to_cli,
        priority=20,
    ),
    DemotionRule(
        name="clipboard_relay_to_dataflow",
        description="Demote copy-paste clipboard relay sequences to deterministic data_transfer nodes.",
        target_modality="fs",
        matcher=_rule_clipboard_relay_to_dataflow,
        priority=30,
    ),
    DemotionRule(
        name="terminal_gui_to_cli",
        description="Demote terminal-in-GUI typing sequences to strict allowlisted CliAnchor argv nodes.",
        target_modality="cli",
        matcher=_rule_terminal_gui_to_cli,
        priority=40,
    ),
    DemotionRule(
        name="browser_pixel_to_dom",
        description="Demote browser URL-bar typing and DOM-annotated pixel clicks to BrowserAnchor nodes.",
        target_modality="browser",
        matcher=_rule_browser_pixel_to_dom,
        priority=50,
    ),
)

__all__ = [
    "DEFAULT_DEMOTION_RULES",
    "DemotionMatch",
    "DemotionReport",
    "DemotionRule",
    "_BROWSER_APP_RE",
    "_FORBIDDEN_FS_PATH_RE",
    "_GIT_PANEL_RE",
    "_SAFE_BRANCH_NAME_RE",
    "_SAFE_CLI_ALLOWLIST",
    "_SAFE_GIT_SUBCOMMANDS",
    "_SHELL_META_RE",
    "_TERMINAL_APP_RE",
    "_UNSAFE_CLI_BINARIES",
    "_facade_attr",
    "_hotkey_norm",
    "_is_enter_confirm_step",
    "_merge_demoted_contracts",
    "_rule_browser_pixel_to_dom",
    "_rule_clipboard_relay_to_dataflow",
    "_rule_file_dialog_to_fs",
    "_rule_git_gui_to_cli",
    "_rule_terminal_gui_to_cli",
    "_step_text_blob",
    "_validate_safe_cli_argv",
    "_validate_safe_fs_path",
]
