"""Cross-harness fractal topology guard (pure Python 3.10+ stdlib).

Enforces the Fractalpus `L0 -> L1 -> L2 -> worker` delegation law across
Antigravity (`PreToolUse` and `PreInvocation`) and Codex/external hook payloads
(`tool_name`/`tool_input` and `tool`/`input`):
  - `L0` fans out to `L1` via `scripts/org_bus.py launch-one --level L1 ...`
  - `L1` fans out to `L2` via `scripts/org_bus.py launch-one --level L2 ...`
  - `L2` owns an intra-L2 `/swarm` board and delegates to workers
  - `L2` and `worker` may edit source files directly and use `swarm add`

Coordinators (`L0`/`L1`) may still edit orchestration metadata matching
`allowed_coordinator_edit_globs` (default `.ops/**`, `**/SHIFT_HANDOFF.*`,
`**/deliverable.md`, `**/DONE.json`, `**/*_brief.md`) and run non-`add`
swarm actions (`status`, `kill`, `model`, `title`, etc.).
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import config_loader  # noqa: E402
import pcp_engine  # noqa: E402

_DEFAULT_TOPOLOGY: dict[str, Any] = {
    "fanout_law": {
        "L0": "org_bus:L1",
        "L1": "org_bus:L2",
        "L2": "swarm:worker",
    },
    "enforce_topology_hook": True,
    "forbid_direct_code_edits_at": ["L0", "L1"],
    "allowed_coordinator_edit_globs": [
        ".ops/**",
        "**/SHIFT_HANDOFF.*",
        "**/deliverable.md",
        "**/DONE.json",
        "**/*_brief.md",
    ],
    "max_parallel_l1": 8,
    "max_parallel_l2_per_l1": 6,
    "max_workers_per_l2": 5,
}

_HARD_BLOCK_SWARM_ADD_LEVELS: frozenset[str] = frozenset({"L0", "L1"})

_DIRECT_EDIT_TOOLS = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "apply_patch",
}

_PATH_ARG_KEYS = (
    "Path",
    "path",
    "TargetFile",
    "file_path",
    "target_file",
    "filePath",
    "notebook_path",
)

_PATCH_FILE_RE = re.compile(
    r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(.+?)\s*$",
    re.MULTILINE,
)

_PATCH_MOVE_RE = re.compile(
    r"^\*\*\*\s+Move\s+to:\s*(.+?)\s*$",
    re.MULTILINE,
)


def _load_topology(ws_root: Path | None) -> dict[str, Any]:
    """Load effective topology settings via `config_loader.resolve_topology`."""
    cwd_arg = str(ws_root) if ws_root is not None else None
    resolver = getattr(config_loader, "resolve_topology", None)
    raw: dict[str, Any] = {}
    if callable(resolver):
        try:
            loaded = resolver(cwd=cwd_arg)
            if isinstance(loaded, dict):
                raw = loaded
        except Exception:
            raw = {}
    else:
        try:
            cfg = config_loader.load_config(cwd_arg)
            topo = cfg.get("topology") if isinstance(cfg, dict) else None
            if isinstance(topo, dict):
                raw = topo
        except Exception:
            raw = {}

    merged = dict(_DEFAULT_TOPOLOGY)
    merged["fanout_law"] = dict(_DEFAULT_TOPOLOGY["fanout_law"])
    merged["forbid_direct_code_edits_at"] = list(_DEFAULT_TOPOLOGY["forbid_direct_code_edits_at"])
    merged["allowed_coordinator_edit_globs"] = list(_DEFAULT_TOPOLOGY["allowed_coordinator_edit_globs"])

    if isinstance(raw.get("fanout_law"), dict):
        for k, v in raw["fanout_law"].items():
            merged["fanout_law"][str(k).upper()] = str(v)
    if isinstance(raw.get("enforce_topology_hook"), bool):
        merged["enforce_topology_hook"] = raw["enforce_topology_hook"]
    if isinstance(raw.get("forbid_direct_code_edits_at"), list):
        merged["forbid_direct_code_edits_at"] = [
            _normalize_level(item) for item in raw["forbid_direct_code_edits_at"]
        ]
    if isinstance(raw.get("allowed_coordinator_edit_globs"), list):
        merged["allowed_coordinator_edit_globs"] = [
            str(g) for g in raw["allowed_coordinator_edit_globs"] if isinstance(g, str) and g.strip()
        ]
    for int_key in ("max_parallel_l1", "max_parallel_l2_per_l1", "max_workers_per_l2"):
        val = raw.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            merged[int_key] = val
    return merged


def _normalize_level(raw: Any) -> str:
    """Normalize arbitrary level string to `L0`, `L1`, `L2`, or `worker` (fail-closed to `L0`)."""
    text = str(raw or "").strip().lower()
    if text in ("l0", "level-0", "level_0", "level0", "level 0", "0"):
        return "L0"
    if text in ("l1", "level-1", "level_1", "level1", "level 1", "1"):
        return "L1"
    if text in ("l2", "level-2", "level_2", "level2", "level 2", "2"):
        return "L2"
    if text in ("worker", "swarm", "swarm_worker"):
        return "worker"
    return "L0"


def _resolve_workspace_root(payload: dict[str, Any]) -> Path | None:
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        resolved = pcp_engine.resolve_workspace_root(cwd, ws_paths)
        if resolved is not None:
            return Path(resolved)
    except Exception:
        pass
    if cwd and cwd.strip():
        return Path(cwd)
    return None


def resolve_caller_level(payload: dict[str, Any], ws_root: Path | None) -> str:
    """Resolve caller level from payload keys, environment, or PCP shift card."""
    for key in ("level", "pcpLevel", "shiftLevel"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return _normalize_level(val)

    for env_key in ("FRACTALPUS_LEVEL", "PCP_LEVEL"):
        val = os.environ.get(env_key)
        if val and val.strip():
            return _normalize_level(val)

    conv_id = str(payload.get("conversationId") or "").strip()
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None

    try:
        result = pcp_engine.resolve_shift_card(
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        card = result[0] if isinstance(result, tuple) and result else result
        if isinstance(card, dict) and card.get("level"):
            return _normalize_level(card.get("level"))
    except Exception:
        return "L0"

    return "L0"


def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob supporting `**/`, `**`, `*`, and `?`."""
    norm = pattern.replace("\\", "/").strip()
    if norm.startswith("./"):
        norm = norm[2:]
    out: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        if norm[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif norm[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif norm[i] == "*":
            out.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(norm[i]))
            i += 1
    out.append("$")
    flags = re.IGNORECASE if os.name == "nt" else 0
    return re.compile("".join(out), flags)


def _resolve_target_path(path_str: str, ws_root: Path | None) -> Path | None:
    """Normalize separators and resolve `path_str` against `ws_root` when relative."""
    raw = path_str.replace("\\", "/").strip()
    if not raw:
        return None
    try:
        p = Path(raw)
        if p.is_absolute() or ws_root is None:
            return p.resolve(strict=False)
        return (ws_root / p).resolve(strict=False)
    except (OSError, ValueError):
        return None


def _path_is_within(child: Path, parent: Path) -> bool:
    """Return True if `child` equals or lies inside `parent` (separator-safe)."""
    try:
        c = os.path.normcase(os.path.normpath(str(child.resolve(strict=False))))
        p = os.path.normcase(os.path.normpath(str(parent.resolve(strict=False))))
    except (OSError, ValueError):
        return False
    p_prefix = p.rstrip("\\/") + os.sep
    return c == p or c.startswith(p_prefix)


def _resolve_allowed_coordinator_dirs(payload: dict[str, Any], ws_root: Path | None) -> list[Path]:
    """Dynamically resolve allowed coordinator runtime dirs (excluding `ws_root` and its ancestors)."""
    raw_dirs: list[str] = []
    cwd_arg = str(ws_root) if ws_root is not None else None
    resolver = getattr(config_loader, "resolve_paths", None)
    if callable(resolver):
        try:
            paths_cfg = resolver(cwd=cwd_arg)
            if isinstance(paths_cfg, dict):
                for key in ("ops_runtime_dir", "shifts_dir"):
                    val = paths_cfg.get(key)
                    if isinstance(val, str) and val.strip():
                        raw_dirs.append(val.strip())
        except Exception:
            pass

    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        raw_dirs.append(art_dir.strip())

    allowed: list[Path] = []
    for raw in raw_dirs:
        resolved = _resolve_target_path(raw, ws_root)
        if resolved is None:
            continue
        if ws_root is not None and _path_is_within(ws_root, resolved):
            continue
        allowed.append(resolved)
    return allowed


def _candidate_paths(path_str: str, ws_root: Path | None) -> list[str]:
    """Build normalized POSIX candidate strings for glob matching (traversal-safe)."""
    raw = path_str.replace("\\", "/").strip()
    if not raw:
        return []
    abs_p = _resolve_target_path(raw, ws_root)
    if ws_root is not None and abs_p is not None:
        try:
            abs_root = ws_root.resolve(strict=False)
            rel = abs_p.relative_to(abs_root)
            return [rel.as_posix()]
        except ValueError:
            return [abs_p.as_posix()]
        except OSError:
            pass
    norm = posixpath.normpath(raw)
    if norm.startswith("./"):
        norm = norm[2:]
    return [norm] if norm and norm != "." else []


def is_allowed_coordinator_path(
    path_str: str,
    allowed_globs: list[str],
    ws_root: Path | None,
    *,
    allowed_dirs: list[Path] | None = None,
) -> bool:
    """Return True if `path_str` matches an allowed glob or runtime coordinator directory."""
    if allowed_dirs:
        target_path = _resolve_target_path(path_str, ws_root)
        if target_path is not None:
            for d in allowed_dirs:
                if _path_is_within(target_path, d):
                    return True
    candidates = _candidate_paths(path_str, ws_root)
    if not candidates:
        return False
    compiled = [_compile_glob(g) for g in allowed_globs]
    for pat in compiled:
        for cand in candidates:
            if pat.match(cand):
                return True
    return False


def _extract_tool_info(payload: dict[str, Any]) -> tuple[str | None, dict[str, Any], str]:
    """Return `(tool_name, tool_args, harness)` or `(None, {}, harness)` if PreInvocation."""
    if isinstance(payload.get("toolCall"), dict):
        tc = payload["toolCall"]
        name = tc.get("name")
        args = tc.get("args")
        return (str(name) if name is not None else "", args if isinstance(args, dict) else {}, "antigravity")

    if "tool_name" in payload or "tool" in payload:
        name = payload.get("tool_name") if "tool_name" in payload else payload.get("tool")
        tool_input = payload.get("tool_input")
        generic_input = payload.get("input")
        if isinstance(tool_input, dict) and tool_input:
            args = tool_input
        elif isinstance(generic_input, dict) and generic_input:
            args = generic_input
        elif isinstance(tool_input, dict):
            args = tool_input
        elif isinstance(generic_input, dict):
            args = generic_input
        else:
            args = {}
        return (str(name) if name is not None else "", args, "codex_or_generic")

    return (None, {}, "antigravity")


def _extract_target_paths(tool_name: str, args: dict[str, Any]) -> list[str]:
    """Extract target file path(s) from a direct edit tool call."""
    if tool_name == "apply_patch":
        patch_text = ""
        for key in ("patch", "content", "input", "Patch"):
            val = args.get(key)
            if isinstance(val, str):
                patch_text = val
                break
        if not patch_text:
            return []
        paths = [m.group(1).strip() for m in _PATCH_FILE_RE.finditer(patch_text)]
        paths.extend(m.group(1).strip() for m in _PATCH_MOVE_RE.finditer(patch_text))
        return [p for p in paths if p]

    for key in _PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return [val.strip()]
    return []


def _is_swarm_add(tool_name: str, args: dict[str, Any]) -> bool:
    norm = tool_name.strip().lower()
    if norm == "swarm" or norm.endswith("_swarm") or norm.endswith(":swarm") or norm.endswith("/swarm"):
        return str(args.get("action") or "").strip().lower() == "add"
    return False


def _target_level_for(level: str, topo: dict[str, Any]) -> str:
    law = str(topo.get("fanout_law", {}).get(level, "")).strip()
    if ":" in law:
        _, target = law.split(":", 1)
        target = target.strip().upper()
        if target in ("L1", "L2"):
            return target
    return "L1" if level == "L0" else "L2"


def build_guard_message(
    level: str,
    violation_kind: str,
    target: str,
    topo: dict[str, Any],
) -> str:
    """Build actionable `[FRACTAL-TOPOLOGY GUARD]` message for blocks and reminders."""
    next_level = _target_level_for(level, topo)
    law = str(topo.get("fanout_law", {}).get(level, f"org_bus:{next_level}"))
    max_l1 = topo.get("max_parallel_l1", 8)
    max_l2 = topo.get("max_parallel_l2_per_l1", 6)
    max_w = topo.get("max_workers_per_l2", 5)
    role_choices = (
        "chief_of_staff|researcher|architect|builder|coordinator|verifier|integrator|skeptic"
        if next_level == "L1"
        else "chief_of_staff|researcher|architect|builder|verifier|integrator|skeptic"
    )
    cmd = (
        f"python -B scripts/org_bus.py launch-one --level {next_level} "
        f"--role <{role_choices}> --auto-role-layer "
        f'--slot <slot> --title "<title>" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir>'
    )
    gh_plan = (
        "GitHub Issues Law: Plan on GitHub Epics & Sub-Issues (`gh_board.py`) BEFORE spawning waves; "
        "bind every L1/L2 to a distinct `--epic <N> --issue <M>` + disjoint file boundary; "
        "sync status & receipts on claim (`in-progress`), PR open (`in-review`), and merge (`close`/SHA)."
    )
    why = (
        "Why: isolated context windows, zero context rot, independent /swarm boards, "
        f"and true massive L0 -> L1 -> L2 -> worker parallelism "
        f"(live fan-out budgets: max_parallel_l1={max_l1}, "
        f"max_parallel_l2_per_l1={max_l2}, max_workers_per_l2={max_w})."
    )
    if violation_kind == "reminder":
        return (
            f"[FRACTAL-TOPOLOGY GUARD] Active caller level is {level} (`{law}`). "
            f"Delegate code edits and worker fan-out to {next_level} via:\n"
            f"  {cmd}\n"
            f"{gh_plan}\n"
            f"{why}"
        )
    if violation_kind == "swarm_add":
        return (
            f'[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {level} must not call flat `swarm{{action:"add"}}` '
            f"(effective law: `{law}`; unconditionally blocked at L0/L1). "
            f"Launch an independent {next_level} conversation instead:\n"
            f"  {cmd}\n"
            f"Non-`add` swarm actions (status, kill, model, models, title) remain allowed. "
            f"L2 owns intra-L2 `/swarm` worker boards.\n"
            f"{gh_plan}\n"
            f"{why}"
        )
    return (
        f"[FRACTAL-TOPOLOGY GUARD] {level} must not edit `{target}` directly (`{law}`). "
        f"Delegate implementation to {next_level} instead:\n"
        f"  {cmd}\n"
        f"{gh_plan}\n"
        f"{why}"
    )


def _allow_response(harness: str) -> dict[str, Any]:
    return {"decision": "allow"} if harness == "antigravity" else {}


def _deny_response(reason: str, harness: str) -> dict[str, Any]:
    if harness == "antigravity":
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Route `PreToolUse` and `PreInvocation` hook payloads."""
    ws_root = _resolve_workspace_root(payload)
    topo = _load_topology(ws_root)
    tool_name, args, harness = _extract_tool_info(payload)

    if not topo.get("enforce_topology_hook", True):
        return _allow_response(harness) if tool_name is not None else {}

    level = resolve_caller_level(payload, ws_root)
    forbid_edit_levels = set(topo.get("forbid_direct_code_edits_at") or [])
    fanout_law = topo.get("fanout_law") or {}
    law_val = str(fanout_law.get(level, "")).strip().lower()

    if tool_name is not None:
        if tool_name in _DIRECT_EDIT_TOOLS and level in forbid_edit_levels:
            allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
            allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
            targets = _extract_target_paths(tool_name, args)
            if not targets and tool_name != "apply_patch":
                msg = build_guard_message(
                    level,
                    "direct_edit",
                    f"{tool_name} (missing target path)",
                    topo,
                )
                return _deny_response(msg, harness)
            for target in targets:
                if not is_allowed_coordinator_path(
                    target,
                    allowed_globs,
                    ws_root,
                    allowed_dirs=allowed_dirs,
                ):
                    msg = build_guard_message(level, "direct_edit", target, topo)
                    return _deny_response(msg, harness)
            return _allow_response(harness)

        if _is_swarm_add(tool_name, args) and (
            level in _HARD_BLOCK_SWARM_ADD_LEVELS or law_val.startswith("org_bus:")
        ):
            msg = build_guard_message(level, "swarm_add", "swarm:add", topo)
            return _deny_response(msg, harness)

        return _allow_response(harness)

    # PreInvocation mode
    if (level in forbid_edit_levels or law_val.startswith("org_bus:")) and int(payload.get("invocationNum") or 0) == 0:
        msg = build_guard_message(level, "reminder", level, topo)
        return {
            "injectSteps": [{"systemMessage": {"systemMessage": msg}}],
            "terminationBehavior": "",
        }
    return {}


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "demo_repo"
        repo.mkdir(parents=True)
        cwd = str(repo)

        # 1. L0 direct edit src/app.py -> deny + [FRACTAL-TOPOLOGY GUARD] + launch-one --level L1
        r1 = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
        })
        assert r1.get("decision") == "deny", r1
        assert "[FRACTAL-TOPOLOGY GUARD]" in r1["reason"], r1
        assert "org_bus.py launch-one --level L1" in r1["reason"], r1

        # 2. L1 direct edit crates/core/lib.rs -> deny + launch-one --level L2
        r2 = handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "write_file", "args": {"Path": str(repo / "crates" / "core" / "lib.rs")}},
        })
        assert r2.get("decision") == "deny", r2
        assert "org_bus.py launch-one --level L2" in r2["reason"], r2

        # 3. L0 flat swarm add -> deny + launch-one --level L1
        r3 = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "helper"}},
        })
        assert r3.get("decision") == "deny", r3
        assert "org_bus.py launch-one --level L1" in r3["reason"], r3

        # 4. L1 flat swarm add -> deny + launch-one --level L2
        r4 = handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "helper"}},
        })
        assert r4.get("decision") == "deny", r4
        assert "org_bus.py launch-one --level L2" in r4["reason"], r4

        # 5. L0/L1 allowed metadata paths -> allow
        for rel in (
            ".ops/CURRENT.md",
            "dir/SHIFT_HANDOFF.md",
            "dir/deliverable.md",
            "dir/DONE.json",
            "dir/task_brief.md",
        ):
            for lvl in ("L0", "L1"):
                ra = handle_payload({
                    "cwd": cwd,
                    "level": lvl,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / rel)}},
                })
                assert ra.get("decision") == "allow", f"{lvl} {rel}: {ra}"

        # 6. L1 swarm status -> allow
        r6 = handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "swarm", "args": {"action": "status"}},
        })
        assert r6.get("decision") == "allow", r6

        # 7. L2 and worker direct edit src/app.py and swarm add -> allow
        for lvl in ("L2", "worker"):
            re_ok = handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
            })
            rs_ok = handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
            })
            assert re_ok.get("decision") == "allow", f"{lvl} edit: {re_ok}"
            assert rs_ok.get("decision") == "allow", f"{lvl} swarm: {rs_ok}"

        # 8. enforce_topology_hook: false via temp repo .ops/fractalpus.json -> allow
        ops_dir = repo / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"topology": {"enforce_topology_hook": False}}),
            encoding="utf-8",
        )
        r8 = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
        })
        assert r8.get("decision") == "allow", r8
        (ops_dir / "fractalpus.json").unlink()

        # 9. PreInvocation turn start (invocationNum=0) for L0/L1 injects; invocationNum=1 or L2 -> {}
        for lvl in ("L0", "L1"):
            r9 = handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 0})
            msg9 = r9["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "[FRACTAL-TOPOLOGY GUARD]" in msg9, r9
            assert "gh_board.py" in msg9 and "Epics & Sub-Issues" in msg9, msg9
            assert handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 1}) == {}
        assert handle_payload({"cwd": cwd, "level": "L2", "invocationNum": 0}) == {}

        # 10. Codex tool_name / tool_input payload format -> hookSpecificOutput.permissionDecision == "deny"
        r10 = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / "src" / "app.py")},
        })
        assert r10.get("hookSpecificOutput", {}).get("permissionDecision") == "deny", r10

        # 11. Hard-block L0/L1 swarm add even when fanout_law is overridden to swarm:worker
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"topology": {"fanout_law": {"L0": "swarm:worker", "L1": "swarm:worker"}}}),
            encoding="utf-8",
        )
        for lvl, expected in (("L0", "L1"), ("L1", "L2")):
            r11 = handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "bypass-attempt"}},
            })
            assert r11.get("decision") == "deny", f"{lvl} override bypass: {r11}"
            assert f"org_bus.py launch-one --level {expected} --role <" in r11["reason"], r11
            assert "--auto-role-layer" in r11["reason"], r11
        (ops_dir / "fractalpus.json").unlink()

    print("PASS: all 11 fractal_topology_guard checks verified.")
    return 0


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        stdin_buf = getattr(sys.stdin, "buffer", None)
        if stdin_buf is not None:
            raw = stdin_buf.read().decode("utf-8-sig", errors="replace")
        else:
            raw = sys.stdin.read().lstrip("\ufeff")
        if not raw.strip():
            sys.stdout.write("{}")
            return
        payload = json.loads(raw)
        sys.stdout.write(json.dumps(handle_payload(payload)))
    except Exception:
        sys.stdout.write("{}")


if __name__ == "__main__":
    main()
