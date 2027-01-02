"""Local self-upgrade verification, receipt ledger, event emission, and canary helpers.

Extracted from ``fractalpus.local_self_upgrade`` via Strangler-Fig decomposition
(BH-18B #9588). Zero top-level imports of ``local_self_upgrade`` to avoid circular
imports; sibling lookups resolve lazily through ``_host()`` so existing monkeypatches
on ``fractalpus.local_self_upgrade.*`` remain 100% effective.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any


def _host() -> Any:
    """Lazily resolve ``fractalpus.local_self_upgrade`` for monkeypatch-safe delegation."""
    from fractalpus import local_self_upgrade as host

    return host


def _read_tail_lines(path: Path, *, max_bytes: int = 512 * 1024) -> list[str]:
    """Read at most the last ``max_bytes`` of a text file with bounded memory."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # discard partial first line
            raw = fh.read()
        return raw.decode("utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []


def _read_last_receipt_sha(repo_root: Path, *, require_native_rebuilt: bool = False) -> str | None:
    receipt_file = repo_root / _host()._RECEIPT_REL_PATH
    if not receipt_file.is_file():
        return None
    last_sha: str | None = None
    for line in _host()._read_tail_lines(receipt_file):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not (isinstance(row, dict) and row.get("ok") is True):
            continue
        if require_native_rebuilt:
            if row.get("native_rebuilt") is not True:
                continue
            native_sha = str(row.get("native_sha256") or "").strip()
            if not _host()._HEX64_RE.match(native_sha):
                continue
        sha = str(row.get("merge_commit_sha") or "").strip()
        if sha:
            last_sha = sha
    return last_sha


def _append_receipt(receipt_path: Path, receipt: dict[str, Any]) -> bool:
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(receipt, separators=(",", ":")) + "\n"
        with receipt_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        return True
    except OSError as exc:
        print(
            f"[local-upgrade] WARNING: failed to append receipt {receipt_path}: {exc}",
            file=sys.stderr,
        )
        return False


def verify_local_main(repo_root: Path | str, *, require_main: bool = True) -> dict[str, Any]:
    """Verify git repo, resolve HEAD commit SHA, branch name, and package version.

    Refuses non-``main`` branches when ``require_main=True``.
    """
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Repository root does not exist: {root}")

    top_proc = _host()._run_git(root, "rev-parse", "--show-toplevel")
    if top_proc.returncode != 0:
        detail = (top_proc.stderr or top_proc.stdout or "").strip()
        raise ValueError(f"Not a git repository: {root} ({detail})")

    branch_proc = _host()._run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch_proc.returncode != 0:
        detail = (branch_proc.stderr or branch_proc.stdout or "").strip()
        raise ValueError(f"Failed to resolve git branch in {root}: {detail}")
    branch = branch_proc.stdout.strip()

    if require_main and branch != "main":
        raise ValueError(
            f"Refusing local self-upgrade from branch {branch!r}; expected 'main'."
        )

    sha_proc = _host()._run_git(root, "rev-parse", "HEAD")
    if sha_proc.returncode != 0:
        detail = (sha_proc.stderr or sha_proc.stdout or "").strip()
        raise ValueError(f"Failed to resolve HEAD commit SHA in {root}: {detail}")
    merge_commit_sha = sha_proc.stdout.strip()
    if not merge_commit_sha:
        raise ValueError(f"Empty HEAD commit SHA in {root}")

    status_proc = _host()._run_git(root, "status", "--porcelain")
    raw_dirty = bool(status_proc.returncode == 0 and status_proc.stdout.strip())
    is_source = _host().is_fractalpus_source_checkout(root)
    # Downstream consumer repos must never fail on their own dirty application working tree.
    dirty = raw_dirty if is_source else False
    version = _host()._read_repo_version(root)
    return {
        "repo_root": str(root),
        "branch": branch,
        "merge_commit_sha": merge_commit_sha,
        "short_sha": merge_commit_sha[:8],
        "version": version,
        "dirty": dirty,
        "consumer_dirty": raw_dirty if not is_source else False,
        "is_source_checkout": is_source,
    }


def _collect_new_capabilities(
    repo_root: Path,
    previous_sha: str | None,
    current_sha: str,
) -> list[str]:
    """Summarize newly changed top-level subsystems/skills since previous verified SHA."""
    if not previous_sha or previous_sha == current_sha:
        return []
    proc = _host()._run_git(
        repo_root,
        "diff",
        "--no-renames",
        "--name-only",
        previous_sha,
        current_sha,
        timeout=5.0,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    areas: set[str] = set()
    for line in proc.stdout.splitlines():
        rel = line.strip().replace("\\", "/")
        if not rel or rel.startswith(("tests/", ".ops/", "docs/")):
            continue
        parts = rel.split("/")
        if len(parts) >= 2 and parts[0] in ("fractalpus", "skills", "hooks", "scripts", "fractalpus-native"):
            areas.add(f"{parts[0]}/{parts[1]}")
        elif parts:
            areas.add(parts[0])
    return sorted(areas)[:25]


def emit_self_upgrade_activated_event(
    repo_root: Path | str,
    *,
    version: str,
    merge_commit_sha: str,
    previous_commit_sha: str | None = None,
    native_binary_sha256: str = "",
    observed_upgrade_epoch: int | str | None = None,
    new_capabilities: Sequence[str] = (),
    elapsed_s: float = 0.0,
    within_budget: bool = True,
    bus_inbox_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Emit structured ``[SELF_UPGRADE_ACTIVATED]`` event into ``.ops/bus_inbox/``."""
    root = Path(repo_root).expanduser().resolve()
    inbox = Path(bus_inbox_dir).expanduser().resolve() if bus_inbox_dir is not None else (root / _host()._BUS_INBOX_REL_PATH)
    short_sha = str(merge_commit_sha or "")[:8] or "unknown"
    ts_ns = time.time_ns()
    event_id = f"self_upgrade_activated_{short_sha}_{ts_ns}"
    event_path = inbox / f"{event_id}.json"
    caps = list(new_capabilities)
    if not caps and previous_commit_sha:
        caps = _host()._collect_new_capabilities(root, previous_commit_sha, merge_commit_sha)
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": event_id,
        "event_type": "[SELF_UPGRADE_ACTIVATED]",
        "tag": "[SELF_UPGRADE_ACTIVATED]",
        "version": str(version or "").strip(),
        "merge_commit_sha": str(merge_commit_sha or "").strip(),
        "previous_commit_sha": str(previous_commit_sha or "").strip() or None,
        "native_binary_sha256": str(native_binary_sha256 or "").strip().lower() or None,
        "observed_upgrade_epoch": observed_upgrade_epoch,
        "new_capabilities": caps,
        "elapsed_s": round(float(elapsed_s), 3),
        "within_budget_180s": bool(within_budget),
        "emitted_utc": _host()._utc_now_iso(),
        "action": "replan_and_assimilate_new_organs",
    }
    _host()._atomic_write_bytes(event_path, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return {"event_path": str(event_path), "event_id": event_id, "payload": payload}


def _probe_dispatcher_case(
    name: str,
    expected: str,
    argv: list[str],
    payload: dict[str, Any],
    workspace: str,
    env: dict[str, str],
    *,
    expect_native: bool = False,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "name": name,
        "ok": False,
        "blocked": False,
        "native_fallback_detected": False,
    }
    try:
        proc = subprocess.run(
            argv,
            cwd=workspace,
            env=env,
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            timeout=15.0,
            shell=False,
            creationflags=_host()._NO_WINDOW_FLAGS,
            check=False,
        )
        row["exit_code"] = proc.returncode
        stderr_lower = (proc.stderr or b"").decode("utf-8", errors="replace").lower()
        fallback_detected = any(tok in stderr_lower for tok in _host()._NATIVE_FALLBACK_STDERR_TOKENS)
        row["native_fallback_detected"] = fallback_detected
        if proc.returncode != 0:
            return row
        resp = json.loads(proc.stdout.decode("utf-8-sig"))
        if not isinstance(resp, dict):
            return row
        nested = resp.get("hookSpecificOutput") or {}
        if not isinstance(nested, dict):
            return row
        decisions = {
            str(obj.get(key, "")).strip().lower()
            for obj in (resp, nested)
            for key in ("decision", "permissionDecision")
        }
        blocked = bool(decisions & {"deny", "block"})
        row["blocked"] = blocked
        verdict_ok = blocked if expected == "deny" else ("allow" in decisions and not blocked)
        if expect_native and fallback_detected:
            row["ok"] = False
            row["error"] = "native_fallback_detected"
        else:
            row["ok"] = verdict_ok
    except (OSError, ValueError, UnicodeDecodeError, subprocess.TimeoutExpired) as exc:
        row["error"] = type(exc).__name__
    return row


def run_native_deny_parity_canary(
    plugin_root: Path | str,
    *,
    python_exe: str | None = None,
    native_bin: str | Path | None = None,
    native_sha256: str | None = None,
) -> dict[str, Any]:
    """Run PreToolUse deny-parity canary with native hooks ENABLED under ``-I -S -B``."""
    root = Path(plugin_root).resolve()
    dispatcher = root / "hooks" / "pre_tool_use_dispatcher.py"
    if not dispatcher.is_file():
        return {"ok": False, "probes": [], "error": f"missing dispatcher: {dispatcher}"}

    expect_native = native_bin is not None
    argv = [str(python_exe or sys.executable), "-I", "-S", "-B", str(dispatcher)]
    cases = [
        ("benign_command", "allow", "run_command", {"CommandLine": "echo hello"}),
        ("secret_command", "deny", "run_command", {"CommandLine": "echo ghp_" + "x" * 36}),
        ("forbidden_write", "deny", "write_file", {"file_path": ".env", "content": "NAME=value"}),
        ("forbidden_read", "deny", "read_file", {"Path": ".env"}),
    ]
    probes: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="fractalpus-native-canary-") as workspace:
        ws_path = Path(workspace)
        (ws_path / ".git").mkdir()
        (ws_path / "fractalpus.config.json").write_text(
            json.dumps({"safety_rails": {"forbidden_path_patterns": [r"\.env$"]}}) + "\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env.pop("FRACTALPUS_DISABLE_NATIVE_HOOKS", None)
        env.pop("FRACTALPUS_DISABLE_NATIVE_BLOOD", None)
        env.update(
            {
                "PYTHONPATH": "",
                "PYTHONNOUSERSITE": "1",
                "HOME": workspace,
                "USERPROFILE": workspace,
                "PLUGIN_ROOT": str(root),
                "FRACTALPUS_ROOT": str(root),
                "FRACTALPUS_NO_AUTO_PLUGIN_SYNC": "1",
                "FRACTALPUS_OPS_DIR": str(ws_path / ".ops"),
                "FRACTALPUS_USER_CONFIG": str(ws_path / "config.json"),
            }
        )
        if native_bin is not None:
            env["FRACTALPUS_NATIVE_HOOK_BIN"] = str(native_bin)
        if native_sha256 is not None:
            env["FRACTALPUS_NATIVE_HOOK_SHA256"] = str(native_sha256).strip()

        for name, expected, tool, args in cases:
            case_args = dict(args)
            if name == "forbidden_read":
                case_args["Path"] = str(ws_path / ".env")
            payload: dict[str, Any] = {
                "cwd": workspace,
                "workspacePaths": [workspace],
                "level": "L3",
                "toolCall": {"name": tool, "args": case_args},
            }
            probes.append(
                _host()._probe_dispatcher_case(
                    name,
                    expected,
                    argv,
                    payload,
                    workspace,
                    env,
                    expect_native=expect_native,
                )
            )

    native_fallback = any(bool(p.get("native_fallback_detected")) for p in probes)
    return {
        "ok": all(p["ok"] for p in probes),
        "native_bin_requested": expect_native,
        "native_fallback_detected": native_fallback,
        "native_bin": str(native_bin) if native_bin is not None else None,
        "probes": probes,
    }
