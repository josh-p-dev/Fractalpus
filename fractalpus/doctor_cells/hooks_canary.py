"""Hook registration, hash/syntax runtime checks, and canary path resolution."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ._common import _load_disk_cache, _make_check, _read_json, _save_disk_cache
from .hook_canary_latency_probe import (
    DEFAULT_LATENCY_BUDGET_MS,
    probe_hook_canary_latency,
)

_HOOK_SCRIPT_RE = re.compile(r"hooks[\\/]+([A-Za-z0-9_.-]+\.py)")
_HOOK_HELPER_MARKER_RE = re.compile(
    r"(?:FRACTALPUS_HOOK_HELPER\s*=\s*True|#\s*fractalpus:\s*hook-helper\b)"
)
_STRIPPED_PATH_CANARY_TIMEOUT_FLOOR = 20.0
_BARE_NATIVE_SEG_RE = re.compile(
    r"^(\s*)(?:fractalpus-nativew?)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)
_BARE_PYTHON_SEG_RE = re.compile(
    r"^(\s*)(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)


def _measure_host_load_factor() -> float:
    """Return a load-aware timeout multiplier ``>= 1.0`` derived from real host signals.

    Uses ``os.getloadavg() / os.cpu_count()`` where available and falls back to
    ``1.0`` when the OS does not expose load averages. Never imposes an invented
    static concurrency cap.
    """
    try:
        load1, _load5, _load15 = os.getloadavg()
        cpus = os.cpu_count() or 1
        ratio = float(load1) / float(max(1, cpus))
        if ratio > 1.0:
            return round(ratio, 2)
    except (AttributeError, OSError, ValueError):
        pass
    return 1.0


def _is_transient_timeout_result(result: dict[str, Any]) -> bool:
    """Return True only when every failure in ``result`` is a transient timeout."""
    if result.get("ok"):
        return False
    if result.get("all_failures_transient_timeout") is True:
        return True
    if result.get("failure_classification") == "transient_cpu_load_timeout":
        return True
    raw_results = result.get("results") or []
    failed = [r for r in raw_results if isinstance(r, dict) and not r.get("ok")]
    if not failed:
        return False
    return all(
        r.get("failure_kind") == "transient_cpu_load_timeout"
        or "timeout" in str(r.get("error") or "").lower()
        for r in failed
    )


def _summarize_hook_canary_diagnostics(
    result: dict[str, Any],
    *,
    elapsed_s: float,
    timeout_floor_s: float,
    load_factor: float,
    retried_on_load_timeout: bool = False,
) -> dict[str, Any]:
    """Extract per-hook timing and failure-kind diagnostics for ``evidence``."""
    raw_results = result.get("results") or []
    hook_timings: list[dict[str, Any]] = []
    slowest_hook: str | None = None
    slowest_elapsed = -1.0
    for row in raw_results:
        if not isinstance(row, dict):
            continue
        entry = str(row.get("entry") or "")
        event = str(row.get("event") or "")
        label = f"{event}:{entry}" if event and entry else (event or entry or "unknown")
        row_elapsed = row.get("elapsed_s", row.get("duration_s"))
        row_elapsed_val = (
            round(float(row_elapsed), 3)
            if isinstance(row_elapsed, (int, float)) and not isinstance(row_elapsed, bool)
            else None
        )
        hook_timings.append(
            {
                "entry": entry,
                "event": event,
                "ok": bool(row.get("ok")),
                "attempts": int(row.get("attempts") or 1),
                "failure_kind": row.get("failure_kind"),
                "elapsed_s": row_elapsed_val,
            }
        )
        if row_elapsed_val is not None and row_elapsed_val > slowest_elapsed:
            slowest_elapsed = row_elapsed_val
            slowest_hook = label
    if slowest_hook is None and hook_timings:
        # Fall back to the hook with the most attempts (or first failed hook).
        candidate = max(
            hook_timings,
            key=lambda h: (not h["ok"], h["attempts"]),
        )
        slowest_hook = (
            f"{candidate['event']}:{candidate['entry']}"
            if candidate["event"] and candidate["entry"]
            else (candidate["event"] or candidate["entry"] or "unknown")
        )
    if result.get("ok"):
        failure_kind = "ok"
    elif _is_transient_timeout_result(result):
        failure_kind = "transient_cpu_load_timeout"
    else:
        failure_kind = "genuine_breakage"
    return {
        "elapsed_s": round(float(elapsed_s), 3),
        "timeout_floor_s": round(float(timeout_floor_s), 3),
        "load_factor": round(float(load_factor), 2),
        "retried_on_load_timeout": retried_on_load_timeout,
        "hook_timings": hook_timings,
        "slowest_hook": slowest_hook,
        "failure_kind": failure_kind,
    }


def _is_non_hook_helper_script(path: Path) -> bool:
    """Return True for background IPC daemons or helper modules in ``hooks/``.

    Background daemons like ``hooks/hook_daemon.py`` are spawned *by* hooks
    rather than registered as Antigravity hook entrypoints in ``hooks.json``.
    """
    name = path.name
    if name == "hook_daemon.py":
        return True
    try:
        src = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if _HOOK_HELPER_MARKER_RE.search(src):
        return True
    if name.endswith("_daemon.py"):
        try:
            tree = ast.parse(src, filename=str(path))
        except (SyntaxError, ValueError):
            return False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(a.name in ("socketserver", "socket") for a in node.names):
                    return True
            elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".", 1)[0] in (
                "socketserver",
                "socket",
            ):
                return True
    return False


def _collect_hook_script_refs(
    path: Path,
    *,
    on_disk: set[str],
    stems: dict[str, str],
) -> set[str]:
    """Extract sibling ``hooks/*.py`` scripts referenced via AST imports or string literals."""
    refs: set[str] = set()
    try:
        src = path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src, filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return refs

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "hooks" and len(parts) > 1 and parts[1] in stems:
                    refs.add(stems[parts[1]])
                elif parts[0] in stems:
                    refs.add(stems[parts[0]])
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            parts = mod.split(".") if mod else []
            if parts and parts[0] == "hooks" and len(parts) > 1 and parts[1] in stems:
                refs.add(stems[parts[1]])
            elif parts and parts[0] in stems:
                refs.add(stems[parts[0]])
            elif mod == "hooks" or node.level >= 1:
                for alias in node.names:
                    if alias.name in stems:
                        refs.add(stems[alias.name])
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value.strip()
            if not val:
                continue
            if val in stems:
                refs.add(stems[val])
                continue
            if val.startswith("hooks."):
                mod_part = val.split(".", 2)[1]
                if mod_part in stems:
                    refs.add(stems[mod_part])
                    continue
            if val.endswith(".py"):
                base = val.replace("\\", "/").rsplit("/", 1)[-1]
                if base in on_disk:
                    refs.add(base)
                    continue
            for m in _HOOK_SCRIPT_RE.finditer(val):
                if m.group(1) in on_disk:
                    refs.add(m.group(1))
    return refs


def _resolve_reachable_hook_scripts(
    repo_root: Path,
    hooks_dir: Path,
    registered: set[str],
    on_disk: list[str],
) -> set[str]:
    """Transitively resolve all ``hooks/*.py`` scripts reachable from registered entrypoints.

    Walks AST imports and string-literal references starting from registered
    ``hooks.json`` entrypoints (plus subpackage helper modules such as
    ``hooks/*_cells/*.py``) and checks ``fractalpus/native_cutover/hooks_rewriter.py``
    so delegated sub-hooks and the native shim are recognized without any
    hardcoded allowlist while genuine orphan scripts are still flagged.
    """
    on_disk_set = set(on_disk)
    stems = {Path(name).stem: name for name in on_disk}
    reachable: set[str] = {name for name in registered if name in on_disk_set}
    queue: list[Path] = [hooks_dir / name for name in sorted(reachable) if (hooks_dir / name).is_file()]

    # Include pure-stdlib subpackage cells (e.g. hooks/session_start_cells/*.py)
    # whose parent entrypoint is already registered.
    for sub in sorted(hooks_dir.iterdir()):
        if not sub.is_dir() or sub.name.startswith("_"):
            continue
        queue.extend(sorted(sub.glob("*.py")))

    # Include native shim script if referenced directly by hooks_rewriter.py.
    rewriter_path = repo_root / "fractalpus" / "native_cutover" / "hooks_rewriter.py"
    if rewriter_path.is_file():
        for ref in _collect_hook_script_refs(rewriter_path, on_disk=on_disk_set, stems=stems):
            if ref not in reachable:
                reachable.add(ref)
                ref_path = hooks_dir / ref
                if ref_path.is_file():
                    queue.append(ref_path)

    visited_files: set[Path] = set()
    while queue:
        cur = queue.pop(0)
        if cur in visited_files:
            continue
        visited_files.add(cur)
        for ref in _collect_hook_script_refs(cur, on_disk=on_disk_set, stems=stems):
            if ref not in reachable:
                reachable.add(ref)
                ref_path = hooks_dir / ref
                if ref_path.is_file():
                    queue.append(ref_path)
    return reachable


def _resolve_native_executable_for_canary(repo_root: Path, ctx: dict[str, Any]) -> str | None:
    """Resolve an absolute ``fractalpus-native`` binary path if available."""
    raw = ctx.get("native_bin")
    if raw:
        cand = Path(raw)
        if cand.is_file():
            return str(cand.resolve())
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    which_hit = shutil.which(bin_name) or shutil.which("fractalpus-native")
    if which_hit and Path(which_hit).is_file():
        return str(Path(which_hit).resolve())
    repo_cand = repo_root / ".ops" / "native" / bin_name
    if repo_cand.is_file():
        return str(repo_cand.resolve())
    return None


def _resolve_command_for_stripped_path(
    command: str,
    *,
    python_exe: str,
    native_exe: str | None = None,
) -> tuple[str, bool]:
    """Rewrite bare ``fractalpus-native``/``python``/``python3`` segments to quoted absolute paths."""
    if not command or "||" not in command:
        parts = [command]
    else:
        parts = [seg.strip() for seg in command.split("||") if seg.strip()]

    quoted_py = f'"{python_exe}"'
    quoted_native = f'"{native_exe}"' if native_exe else None
    rewritten: list[str] = []
    seen_py: set[str] = set()
    changed = False
    has_python_fallback = any(_BARE_PYTHON_SEG_RE.match(seg) for seg in parts)

    for seg in parts:
        if _BARE_NATIVE_SEG_RE.match(seg):
            if has_python_fallback:
                changed = True
                continue
            if quoted_native:
                new_seg = _BARE_NATIVE_SEG_RE.sub(lambda m: f"{m.group(1)}{quoted_native}", seg, count=1)
                rewritten.append(new_seg)
                changed = True
            else:
                rewritten.append(seg)
            continue
        if _BARE_PYTHON_SEG_RE.match(seg):
            new_seg = _BARE_PYTHON_SEG_RE.sub(lambda m: f"{m.group(1)}{quoted_py}", seg, count=1)
            changed = True
            if new_seg not in seen_py:
                seen_py.add(new_seg)
                rewritten.append(new_seg)
            continue
        rewritten.append(seg)

    if not rewritten:
        return command, False
    result = " || ".join(rewritten)
    return result, (changed and result != command)


def _resolve_stripped_path_manifest(
    manifest_data: dict[str, Any],
    *,
    python_exe: str,
    native_exe: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return ``(copy_or_orig, changed)`` with bare hook executables resolved for stripped PATH."""
    changed = False
    updated = copy.deepcopy(manifest_data)
    for section in updated.values():
        if not isinstance(section, dict):
            continue
        for items in section.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("command"), str):
                    new_cmd, seg_changed = _resolve_command_for_stripped_path(
                        item["command"],
                        python_exe=python_exe,
                        native_exe=native_exe,
                    )
                    if seg_changed:
                        item["command"] = new_cmd
                        changed = True
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                            new_cmd, seg_changed = _resolve_command_for_stripped_path(
                                sub["command"],
                                python_exe=python_exe,
                                native_exe=native_exe,
                            )
                            if seg_changed:
                                sub["command"] = new_cmd
                                changed = True
    return updated, changed


def _invoke_canary_with_manifest(
    installed_plugin: Path,
    hooks_file: Path,
    manifest_data: Any,
    manifest_err: str | None,
    *,
    repo_root: Path,
    ctx: dict[str, Any],
    target_timeout: float,
    canary_fn: Any,
) -> dict[str, Any]:
    if manifest_err is None and isinstance(manifest_data, dict):
        bumped, changed_timeout = _apply_timeout_floor(manifest_data, target_timeout)
        native_exe = _resolve_native_executable_for_canary(repo_root, ctx)
        resolved, changed_cmds = _resolve_stripped_path_manifest(
            bumped,
            python_exe=sys.executable,
            native_exe=native_exe,
        )
        if changed_timeout or changed_cmds:
            with tempfile.TemporaryDirectory(
                prefix="fractalpus-canary-manifest-", ignore_cleanup_errors=True
            ) as tmp_dir:
                tmp_manifest = Path(tmp_dir) / "hooks.json"
                tmp_manifest.write_text(json.dumps(resolved, indent=2) + "\n", encoding="utf-8")
                res = canary_fn(
                    installed_plugin,
                    hooks_json_path=tmp_manifest,
                    timeout=target_timeout,
                )
            res["hooks_json"] = str(hooks_file)
            return res
    return canary_fn(
        installed_plugin,
        hooks_json_path=hooks_file,
        timeout=target_timeout,
    )


def _apply_timeout_floor(manifest_data: dict[str, Any], floor_seconds: float) -> tuple[dict[str, Any], bool]:
    """Return ``(copy_or_orig, changed)`` ensuring every hook timeout is >= ``floor_seconds``."""
    changed = False
    updated = copy.deepcopy(manifest_data)
    for section in updated.values():
        if not isinstance(section, dict):
            continue
        for items in section.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if (
                    isinstance(item.get("timeout"), (int, float))
                    and not isinstance(item.get("timeout"), bool)
                    and float(item["timeout"]) < floor_seconds
                ):
                    item["timeout"] = floor_seconds
                    changed = True
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if not isinstance(sub, dict):
                            continue
                        if (
                            isinstance(sub.get("timeout"), (int, float))
                            and not isinstance(sub.get("timeout"), bool)
                            and float(sub["timeout"]) < floor_seconds
                        ):
                            sub["timeout"] = floor_seconds
                            changed = True
    return updated, changed


def _resolve_hook_canary_path(repo_root: Path, plugins_dir: Path | None) -> Path | None:
    candidates: list[Path] = []
    if plugins_dir is not None:
        candidates.append(plugins_dir / "fractalpus" / "fractalpus" / "hook_isolation_canary.py")
        candidates.append(plugins_dir / "fractalpus" / "hook_isolation_canary.py")
    candidates.append(repo_root / "fractalpus" / "hook_isolation_canary.py")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _collect_hook_commands(hooks_json: dict[str, Any]) -> list[tuple[str, bool, str]]:
    out: list[tuple[str, bool, str]] = []
    for name, entry in hooks_json.items():
        if not isinstance(entry, dict):
            continue
        enabled = bool(entry.get("enabled", True))
        for items in entry.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("command"), str):
                    out.append((name, enabled, item["command"]))
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                            out.append((name, enabled, sub["command"]))
    return out


def _hook_digest(root: Path, manifest: dict[str, Any], *, installed: bool) -> str | None:
    """Hash the input tree, including delegated scripts and the checker itself.

    Installers may re-stamp identical files. Hashing also catches same-size
    edits with restored timestamps. A read failure always forces a live run.
    """
    digest = hashlib.sha256(json.dumps(manifest).encode())
    digest.update(sys.version.encode())
    try:
        files = [Path(__file__)]
        if installed:
            from fractalpus import hook_isolation_canary

            files.append(Path(hook_isolation_canary.__file__))
            digest.update(hook_isolation_canary.stripped_path_env()["PATH"].encode())
            commands = {cmd for _, enabled, cmd in _collect_hook_commands(manifest) if enabled}
            for command in sorted(commands):
                match = re.match(r"""^\s*(?:"([^"]+)"|'([^']+)'|(\S+))""", command)
                if match is None:
                    return None
                executable = Path(next(part for part in match.groups() if part))
                if not executable.is_absolute():
                    return None
                st = executable.stat()
                digest.update(str((st.st_mtime_ns, st.st_size, st.st_mode)).encode())
        else:
            rewriter = root / "fractalpus" / "native_cutover" / "hooks_rewriter.py"
            if rewriter.is_file():
                files.append(rewriter)
        files.extend(sorted((root / "hooks").rglob("*.py")))
        for source in files:
            digest.update(str(source).encode())
            digest.update(hashlib.sha256(source.read_bytes()).digest())
    except (OSError, ValueError):
        return None
    return digest.hexdigest()


def _check_hooks_registration(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "hooks.registration"
    hooks_dir = repo_root / "hooks"
    hooks_file = repo_root / "hooks.json"
    if not hooks_dir.is_dir() and not hooks_file.is_file():
        return _make_check(cid, severity="ERROR", status="ok", symptom="No hooks/ or hooks.json present.")
    if not hooks_file.is_file():
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom="hooks/ exists but hooks.json is missing.",
            root_cause="Missing hook registration manifest.",
            remediation="Restore hooks.json at the repository root.",
        )

    data, err = _read_json(hooks_file)
    if err or not isinstance(data, dict):
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"hooks.json is invalid JSON ({err}).",
            root_cause="Malformed hooks.json.",
            remediation="Fix JSON syntax in hooks.json.",
        )

    registered: set[str] = set()
    disabled: list[str] = []
    for name, enabled, cmd in _collect_hook_commands(data):
        for m in _HOOK_SCRIPT_RE.finditer(cmd):
            registered.add(m.group(1))
            if not enabled:
                disabled.append(f"{name}:{m.group(1)}")

    on_disk = (
        sorted(
            p.name
            for p in hooks_dir.glob("*.py")
            if not p.name.startswith("_") and not _is_non_hook_helper_script(p)
        )
        if hooks_dir.is_dir()
        else []
    )
    signature = (
        _hook_digest(repo_root, data, installed=False)
        if ctx.get("fast_default_run") and hooks_dir.is_dir() else None
    )
    cache_key = str(repo_root)
    cache = _load_disk_cache("hooks_registration_v1") if signature else {}
    cached = bool(signature and cache.get(cache_key) == signature)
    if cached:
        # Only a fully reachable tree is saved, so a match needs no AST walk.
        reachable = set(on_disk)
    elif hooks_dir.is_dir():
        reachable = _resolve_reachable_hook_scripts(repo_root, hooks_dir, registered, on_disk)
    else:
        reachable = set(registered)
    missing = [name for name in on_disk if name not in reachable]
    if missing or disabled:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"Hook registration issue: missing={missing}, disabled={disabled}",
            root_cause="One or more hook scripts are not registered/enabled in hooks.json.",
            evidence={
                "missing": missing,
                "disabled": disabled,
                "registered": sorted(registered),
                "reachable": sorted(reachable),
            },
            remediation="Register and enable all hooks/*.py entries in hooks.json.",
        )

    if signature and not cached:
        cache[cache_key] = signature
        _save_disk_cache("hooks_registration_v1", cache)

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=(
            f"All {len(on_disk)} hook script(s) accounted for "
            f"({len(registered)} registered entrypoint(s), {len(reachable) - len(registered)} transitively delegated)."
        ),
        evidence={
            "count": len(on_disk),
            "cached": cached,
            "registered": sorted(registered),
            "reachable": sorted(reachable),
        },
    )


def _check_hooks_hash_runtime(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "hooks.hash_runtime"
    hooks_file = repo_root / "hooks.json"
    if not hooks_file.is_file():
        return _make_check(cid, severity="ERROR", status="ok", symptom="No hooks.json present.")

    data, err = _read_json(hooks_file)
    if err or not isinstance(data, dict):
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"hooks.json cannot be parsed ({err}).",
            root_cause="Malformed hooks.json.",
            remediation="Fix JSON syntax in hooks.json.",
        )

    checked: set[str] = set()
    missing_files: list[str] = []
    syntax_errors: dict[str, str] = {}
    for _name, _enabled, cmd in _collect_hook_commands(data):
        for m in _HOOK_SCRIPT_RE.finditer(cmd):
            script_name = m.group(1)
            if script_name in checked:
                continue
            checked.add(script_name)
            path = repo_root / "hooks" / script_name
            if not path.is_file():
                missing_files.append(script_name)
                continue
            try:
                src = path.read_text(encoding="utf-8")
                ast.parse(src, filename=str(path))
            except SyntaxError as exc:
                syntax_errors[script_name] = f"line {exc.lineno}: {exc.msg}"
            except OSError as exc:
                syntax_errors[script_name] = str(exc)

    if missing_files or syntax_errors:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"Hook runtime issue: missing={missing_files}, syntax_errors={list(syntax_errors)}",
            root_cause="Registered hook script is missing or fails AST syntax check.",
            evidence={"missing_files": missing_files, "syntax_errors": syntax_errors},
            remediation="Restore missing hook files and fix any Python syntax errors.",
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=f"Verified {len(checked)} registered hook script(s) exist and parse cleanly.",
        evidence={"checked": sorted(checked)},
    )


def _check_hooks_stripped_path_canary(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "hooks.stripped_path_canary"
    plugins_dir = ctx.get("plugins_dir")
    if not plugins_dir:
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="No plugins_dir configured; skipped installed hooks.json stripped-PATH canary.",
        )
    installed_plugin = Path(plugins_dir) / "fractalpus"
    hooks_file = installed_plugin / "hooks.json"
    if not installed_plugin.is_dir():
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="No installed plugin directory present; skipped stripped-PATH canary.",
        )
    if not hooks_file.is_file():
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=(
                f"Installed plugin at {installed_plugin} is missing hooks.json; "
                "cannot verify hook commands under stripped OS/GUI PATH."
            ),
            root_cause="Installed plugin manifest hooks.json is missing or was not copied during install/upgrade.",
            evidence={
                "installed_plugin": str(installed_plugin),
                "hooks_json": str(hooks_file),
                "passed_count": 0,
                "checked_count": 0,
                "failed_count": 1,
            },
            remediation=(
                "Re-run fractalpus upgrade --local-main so hooks.json is installed and stamped "
                "with the quoted absolute sys.executable path."
            ),
        )
    from fractalpus.hook_isolation_canary import run_stripped_path_hook_canary

    raw_floor = ctx.get("hook_canary_timeout")
    base_timeout_floor = max(
        _STRIPPED_PATH_CANARY_TIMEOUT_FLOOR,
        float(raw_floor) if isinstance(raw_floor, (int, float)) and not isinstance(raw_floor, bool) else 0.0,
    )
    load_factor = _measure_host_load_factor()
    timeout_floor = round(base_timeout_floor * load_factor, 3)
    manifest_data, manifest_err = _read_json(hooks_file)
    canary_cache_key = os.path.normcase(os.path.abspath(str(hooks_file)))
    canary_sig = None
    if manifest_err is None and isinstance(manifest_data, dict):
        canary_sig = _hook_digest(installed_plugin, manifest_data, installed=True)
    cache = _load_disk_cache("hooks_canary_v2") if canary_sig else {}
    receipt = cache.get(canary_cache_key)
    if (
        ctx.get("fast_default_run") and canary_sig and isinstance(receipt, dict)
        and receipt.get("sig") == canary_sig
        and receipt.get("timeout") in (base_timeout_floor, timeout_floor)
        and isinstance(receipt.get("time"), (int, float))
        and 0 <= time.time() - receipt["time"] < 900
        and isinstance(receipt.get("checked_count"), int)
        and receipt["checked_count"] > 0
        and receipt.get("passed_count") == receipt["checked_count"]
    ):
        count = receipt["checked_count"]
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom=(
                f"All {count}/{count} unique installed hook command(s) "
                "succeeded under stripped OS/GUI PATH (cached receipt; unchanged hooks)."
            ),
            evidence={
                "passed_count": count,
                "checked_count": count,
                "failed_count": 0,
                "stripped_path": receipt.get("stripped_path"),
                "cached": True,
                "checked_at": receipt["time"],
                "timeout_floor_s": base_timeout_floor,
                "load_factor": load_factor,
                "failure_kind": "ok",
            },
        )

    def _invoke_canary(target_timeout: float) -> dict[str, Any]:
        return _invoke_canary_with_manifest(
            installed_plugin,
            hooks_file,
            manifest_data,
            manifest_err,
            repo_root=repo_root,
            ctx=ctx,
            target_timeout=target_timeout,
            canary_fn=run_stripped_path_hook_canary,
        )

    t0 = time.monotonic()
    retried_on_load_timeout = False
    result = _invoke_canary(timeout_floor)
    if not result.get("ok") and _is_transient_timeout_result(result):
        retried_on_load_timeout = True
        retry_timeout = round(timeout_floor * max(1.5, load_factor), 3)
        result = _invoke_canary(retry_timeout)
        timeout_floor = retry_timeout
    elapsed_s = time.monotonic() - t0
    diagnostics = _summarize_hook_canary_diagnostics(
        result,
        elapsed_s=elapsed_s,
        timeout_floor_s=timeout_floor,
        load_factor=load_factor,
        retried_on_load_timeout=retried_on_load_timeout,
    )
    raw_results = result.get("results") or []
    checked_count = int(result.get("checked_count") or 0)
    failed_count = int(result.get("failed_count") or 0)
    passed_count = (
        sum(1 for r in raw_results if isinstance(r, dict) and r.get("ok"))
        if raw_results
        else max(0, checked_count - failed_count)
    )
    if not result.get("ok") or not checked_count or passed_count != checked_count or failed_count:
        # A failing explicit probe supersedes any warm success.
        if canary_cache_key in cache:
            cache.pop(canary_cache_key)
            _save_disk_cache("hooks_canary_v2", cache)
        failed = [r for r in raw_results if isinstance(r, dict) and not r.get("ok")]
        first_err = (
            failed[0].get("error")
            if failed
            else str(result.get("error") or "stripped_path_canary_failed")
        )
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=(
                f"Installed hooks.json failed under stripped OS/GUI PATH "
                f"({passed_count}/{checked_count} passed, {failed_count} failed, "
                f"kind={diagnostics['failure_kind']}, elapsed={diagnostics['elapsed_s']}s): {first_err}"
            ),
            root_cause=(
                "Installed hooks.json timed out under transient host CPU load after retry."
                if diagnostics["failure_kind"] == "transient_cpu_load_timeout"
                else (
                    "Installed hooks.json command relies on bare python/python3 not present in stripped "
                    "GUI PATH or exits non-zero under cmd /c or sh -c."
                )
            ),
            evidence={
                "hooks_json": result.get("hooks_json"),
                "stripped_path": result.get("stripped_path"),
                "passed_count": passed_count,
                "checked_count": checked_count,
                "failed_count": failed_count,
                "failed_events": [r.get("event") for r in failed],
                **diagnostics,
            },
            remediation=(
                "Re-run fractalpus doctor when host load settles or pass a higher hook_canary_timeout."
                if diagnostics["failure_kind"] == "transient_cpu_load_timeout"
                else (
                    "Re-run fractalpus upgrade --local-main so installed hooks.json is stamped with "
                    "the quoted absolute sys.executable path."
                )
            ),
        )
    if canary_sig:
        cache[canary_cache_key] = {
            "sig": canary_sig,
            "timeout": base_timeout_floor,
            "time": time.time(),
            "passed_count": passed_count,
            "checked_count": checked_count,
            "stripped_path": result.get("stripped_path"),
        }
        _save_disk_cache("hooks_canary_v2", cache)
    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=(
            f"All {passed_count}/{checked_count} unique installed hook command(s) "
            "succeeded under stripped OS/GUI PATH."
        ),
        evidence={
            "passed_count": passed_count,
            "checked_count": checked_count,
            "failed_count": failed_count,
            "stripped_path": result.get("stripped_path"),
            **diagnostics,
        },
    )


def _check_hooks_latency_probe(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "hooks.latency_probe"
    hooks_file = repo_root / "hooks.json"
    if not hooks_file.is_file():
        return _make_check(cid, severity="WARNING", status="ok", symptom="No hooks.json present.")

    data, err = _read_json(hooks_file)
    if err or not isinstance(data, dict):
        return _make_check(
            cid,
            severity="WARNING",
            status="error",
            symptom=f"hooks.json cannot be parsed for latency probe ({err}).",
            root_cause="Malformed hooks.json.",
            remediation="Fix JSON syntax in hooks.json.",
        )

    raw_budget = ctx.get("hook_latency_budget_ms")
    budget_ms = (
        float(raw_budget)
        if isinstance(raw_budget, (int, float)) and not isinstance(raw_budget, bool) and float(raw_budget) > 0
        else DEFAULT_LATENCY_BUDGET_MS
    )
    raw_timeout = ctx.get("hook_canary_timeout")
    timeout_s = (
        float(raw_timeout)
        if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) and float(raw_timeout) > 0
        else None
    )
    report = probe_hook_canary_latency(
        data,
        budget_ms=budget_ms,
        timeout_s=timeout_s,
        cwd=repo_root,
    )
    if report.ok:
        return _make_check(
            cid,
            severity="WARNING",
            status="ok",
            symptom=(
                f"Hook canary latency healthy "
                f"(p50={report.p50_ms:.1f}ms, p95={report.p95_ms:.1f}ms, "
                f"max={report.max_ms:.1f}ms, budget={report.budget_ms:.1f}ms)."
            ),
            evidence=report.to_dict(),
        )
    return _make_check(
        cid,
        severity="WARNING",
        status="warning",
        symptom=(
            f"Hook canary latency probe issue "
            f"(broken={len(report.broken_hooks)}, "
            f"budget_exceeded={report.latency_budget_exceeded}, "
            f"p95={report.p95_ms:.1f}ms, budget={report.budget_ms:.1f}ms)."
        ),
        root_cause=(
            "One or more registered hooks failed execution, timed out, or exceeded the latency budget."
        ),
        evidence=report.to_dict(),
        remediation="; ".join(report.remediation_commands) if report.remediation_commands else "",
    )


CELL_CHECKS = {
    "hooks.registration": _check_hooks_registration,
    "hooks.hash_runtime": _check_hooks_hash_runtime,
    "hooks.stripped_path_canary": _check_hooks_stripped_path_canary,
    "hooks.latency_probe": _check_hooks_latency_probe,
}
