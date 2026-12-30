"""Cross-platform Pure-Blood S0 hook cutover and 3-tier dispatch router.

Pure Python 3.10+ stdlib only, LF line endings.

Routes hook events across 3 tiers without ever raising on native or daemon
unavailability:
  1. Native S0 binary (`fractalpus-native` / `fractalpus-native-hooks`)
  2. IPC hook daemon (`hooks.hook_daemon.dispatch_via_daemon`)
  3. In-process Python dispatchers (`allow_native=False`)
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_PLUGIN_ROOT = Path(__file__).resolve().parent.parent

_EVENT_TO_PHASE: dict[str, str] = {
    "preinvocation": "pre-invocation",
    "pre-invocation": "pre-invocation",
    "pre_invocation": "pre-invocation",
    "postinvocation": "post-invocation",
    "post-invocation": "post-invocation",
    "post_invocation": "post-invocation",
    "pretooluse": "pre-tool-use",
    "pre-tool-use": "pre-tool-use",
    "pre_tool_use": "pre-tool-use",
    "posttooluse": "post-tool-use",
    "post-tool-use": "post-tool-use",
    "post_tool_use": "post-tool-use",
}

_PHASE_TO_EVENT: dict[str, str] = {
    "pre-invocation": "PreInvocation",
    "post-invocation": "PostInvocation",
    "pre-tool-use": "PreToolUse",
    "post-tool-use": "PostToolUse",
}

_OVERRIDE_ENV_VARS: tuple[str, ...] = (
    "FRACTALPUS_HOOKS_NATIVE_BIN",
    "FRACTALPUS_NATIVE_HOOK_BIN",
    "FRACTALPUS_NATIVE_HOOKS_BIN",
)

_RELATIVE_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("bin", "fractalpus-native"),
    (".ops/native", "fractalpus-native"),
    (".ops/native_bin", "fractalpus-native"),
    ("fractalpus-native/hooks/target/release", "fractalpus-native-hooks"),
    ("fractalpus-native/target/release", "fractalpus-native"),
)

_PATH_BIN_NAMES: tuple[str, ...] = (
    "fractalpus-native",
    "fractalpus-hooks",
    "fractalpus-native-hooks",
)

_STANDALONE_HOOK_NAMES: frozenset[str] = frozenset({
    "fractalpus-hooks",
    "fractalpus-native-hooks",
})

_MEMORY_CONE_S0_BIN_ENV = "FRACTALPUS_MEMORY_CONE_S0_BIN"
_MEMORY_CONE_S0_REL_CANDIDATES: tuple[str, ...] = (
    "fractalpus-native/memory_cone_s0/target/release",
    "fractalpus-native/memory_cone_s0/target/debug",
    "fractalpus-native/target/release",
    ".ops/native",
)

_S1_S2_SMARTSCRIPTS_TRIGGER_KEYS: frozenset[str] = frozenset({
    "s1_trigger",
    "s2_trigger",
    "smartscript",
    "smartscripts",
    "jev_rerank",
    "require_s1_s2",
})


@dataclass(frozen=True)
class HookDispatchResult:
    """Structured result from the 3-tier hook dispatch router."""

    ok: bool
    event_type: str
    phase: str
    backend: str
    response: dict[str, Any]
    elapsed_ms: float
    native_bin: str | None = None
    fallback_reason: str = ""


def _is_truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV_VALUES


def normalize_hook_event(event_type: str) -> tuple[str, str]:
    """Normalize a hook event name into `(canonical_event, cli_phase)`.

    Supports all 4 canonical events in PascalCase, kebab-case, or snake_case.
    """
    raw = str(event_type or "").strip()
    key = raw.lower()
    phase = _EVENT_TO_PHASE.get(key)
    if phase is None:
        compact = key.replace("-", "").replace("_", "")
        phase = _EVENT_TO_PHASE.get(compact)
    if phase is None:
        raise ValueError(f"Unsupported hook event: {event_type!r}")
    return _PHASE_TO_EVENT[phase], phase


def _candidate_filenames(stem: str) -> tuple[str, ...]:
    if os.name == "nt":
        return (f"{stem}.exe", stem)
    return (stem, f"{stem}.exe")


def _extract_repo_root(repo_root: str | Path | None, payload: dict[str, Any] | None) -> Path | None:
    if repo_root is not None:
        return Path(repo_root)
    if isinstance(payload, dict):
        for key in ("repo_root", "cwd", "workspace"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return Path(val)
    return None


def resolve_native_hooks_binary(
    repo_root: str | Path | None = None,
    payload: dict[str, Any] | None = None,
    include_path: bool = True,
) -> Path | None:
    """Resolve the Pure-Blood S0 native hooks binary across platforms."""
    if _is_truthy_env("FRACTALPUS_DISABLE_NATIVE_HOOKS") or _is_truthy_env(
        "FRACTALPUS_DISABLE_NATIVE_BLOOD"
    ):
        return None

    # 1. Explicit env overrides (if set and missing, return None immediately).
    for env_name in _OVERRIDE_ENV_VARS:
        raw = os.environ.get(env_name)
        if raw is not None and raw.strip():
            candidate = Path(raw.strip()).expanduser()
            if candidate.is_file():
                try:
                    return candidate.resolve()
                except OSError:
                    return candidate
            return None

    # 2. Packaged / local build outputs under repo_root and plugin root.
    roots: list[Path] = []
    resolved_repo = _extract_repo_root(repo_root, payload)
    if resolved_repo is not None:
        roots.append(resolved_repo)
    if _PLUGIN_ROOT not in roots:
        roots.append(_PLUGIN_ROOT)

    for root in roots:
        for rel_dir, stem in _RELATIVE_CANDIDATES:
            for filename in _candidate_filenames(stem):
                candidate = root / rel_dir / filename
                if candidate.is_file():
                    try:
                        return candidate.resolve()
                    except OSError:
                        return candidate

    if not include_path:
        return None

    # 3. User bin directories.
    user_dirs: list[Path] = [Path.home() / ".local" / "bin"]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        user_dirs.append(Path(local_app_data) / "Fractalpus" / "bin")

    for user_dir in user_dirs:
        for filename in _candidate_filenames("fractalpus-native"):
            candidate = user_dir / filename
            if candidate.is_file():
                try:
                    return candidate.resolve()
                except OSError:
                    return candidate

    # 4. PATH lookup.
    for name in _PATH_BIN_NAMES:
        found = shutil.which(name)
        if found:
            candidate = Path(found)
            if candidate.is_file():
                try:
                    return candidate.resolve()
                except OSError:
                    return candidate

    return None


def resolve_memory_cone_s0_binary(repo_root: str | Path | None = None) -> Path | None:
    """Resolve the Pure-Blood S0 ``memory_cone_s0`` binary, or return ``None``."""
    if _is_truthy_env("FRACTALPUS_DISABLE_NATIVE_HOOKS") or _is_truthy_env(
        "FRACTALPUS_DISABLE_NATIVE_BLOOD"
    ):
        return None

    env_override = os.environ.get(_MEMORY_CONE_S0_BIN_ENV)
    if env_override is not None and env_override.strip():
        candidate = Path(env_override.strip()).expanduser()
        if candidate.is_file():
            try:
                return candidate.resolve()
            except OSError:
                return candidate
        return None

    roots: list[Path] = []
    if repo_root is not None:
        roots.append(Path(repo_root))
    if _PLUGIN_ROOT not in roots:
        roots.append(_PLUGIN_ROOT)

    for root in roots:
        for rel_dir in _MEMORY_CONE_S0_REL_CANDIDATES:
            for filename in _candidate_filenames("memory_cone_s0"):
                candidate = root / rel_dir / filename
                if candidate.is_file():
                    try:
                        return candidate.resolve()
                    except OSError:
                        return candidate

    return None


def _frame_hook_event_python(event_type: str, fallback_reason: str) -> dict[str, Any]:
    canonical_event, phase = normalize_hook_event(event_type)
    return {
        "ok": True,
        "engine": "python_fallback",
        "native_used": False,
        "event_type": canonical_event,
        "phase": phase,
        "preserve_s1_s2_smartscripts": True,
        "fallback_reason": fallback_reason,
    }


def frame_hook_event_s0(
    event_type: str,
    *,
    repo_root: str | Path | None = None,
    timeout_s: float = 1.0,
) -> dict[str, Any]:
    """Frame a hook event via Pure-Blood S0 ``memory_cone_s0``, falling back to Python."""
    if _is_truthy_env("FRACTALPUS_DISABLE_NATIVE_HOOKS") or _is_truthy_env(
        "FRACTALPUS_DISABLE_NATIVE_BLOOD"
    ):
        return _frame_hook_event_python(event_type, "native_hooks_disabled")

    bin_path = resolve_memory_cone_s0_binary(repo_root=repo_root)
    if bin_path is None:
        return _frame_hook_event_python(event_type, "memory_cone_s0_not_found")

    cmd = [str(bin_path), "frame-hook", str(event_type)]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=timeout_s,
            creationflags=_WIN32_NO_WINDOW,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed fallback to Python
        return _frame_hook_event_python(event_type, f"native_error:{type(exc).__name__}:{exc}")

    if proc.returncode != 0:
        return _frame_hook_event_python(event_type, f"native_exit:{proc.returncode}")

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return _frame_hook_event_python(event_type, "native_empty_stdout")

    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return _frame_hook_event_python(event_type, f"native_invalid_json:{exc.msg}")

    if not isinstance(parsed, dict):
        return _frame_hook_event_python(event_type, "native_non_object_json")

    raw_event = parsed.get("event_type") or event_type
    try:
        canonical_event, canonical_phase = normalize_hook_event(str(raw_event))
    except ValueError:
        return _frame_hook_event_python(event_type, "native_invalid_event_type")

    phase = str(parsed.get("phase") or canonical_phase)
    return {
        "ok": True,
        "engine": "blood_s0",
        "native_used": True,
        "event_type": canonical_event,
        "phase": phase,
        "preserve_s1_s2_smartscripts": True,
    }


def _payload_has_s1_s2_trigger(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    for key in _S1_S2_SMARTSCRIPTS_TRIGGER_KEYS:
        if key in payload and payload[key] not in (None, False, "", [], {}):
            return True
    return False


def build_native_command(bin_path: str | Path, event_type: str) -> list[str]:
    """Build argv for either the unified or standalone native hooks binary."""
    path = Path(bin_path)
    _, phase = normalize_hook_event(event_type)
    stem = path.stem.lower()
    if stem in _STANDALONE_HOOK_NAMES:
        return [str(path), phase]
    return [str(path), "hooks", phase]


def _load_hooks_module(module_name: str, repo_root: Path | None = None) -> Any:
    """Lazy-load a module from `hooks/` via standard import or file fallback."""
    try:
        return importlib.import_module(f"hooks.{module_name}")
    except ImportError:
        # Fall back to direct file loading from repo_root / plugin root.
        spec = None

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(repo_root)
    if _PLUGIN_ROOT not in search_roots:
        search_roots.append(_PLUGIN_ROOT)

    for root in search_roots:
        mod_path = root / "hooks" / f"{module_name}.py"
        if not mod_path.is_file():
            continue
        cache_key = f"hooks.{module_name}"
        existing = sys.modules.get(cache_key)
        if existing is not None:
            return existing
        spec = importlib.util.spec_from_file_location(cache_key, str(mod_path))
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[cache_key] = module
        spec.loader.exec_module(module)
        return module
    raise ImportError(f"Cannot locate hooks.{module_name}")


def _dispatch_native(
    bin_path: Path,
    phase: str,
    payload: dict[str, Any],
    timeout_s: float,
) -> tuple[bool, dict[str, Any], str]:
    cmd = build_native_command(bin_path, phase)
    stdin_data = json.dumps(payload, separators=(",", ":"))
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_data,
            text=True,
            capture_output=True,
            shell=False,
            check=False,
            timeout=timeout_s,
            creationflags=_WIN32_NO_WINDOW,
        )
    except Exception as exc:  # noqa: BLE001 - never break tool execution on native errors
        return False, {}, f"native_error:{type(exc).__name__}:{exc}"

    if proc.returncode != 0:
        return False, {}, f"native_exit:{proc.returncode}"

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return True, {}, ""
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return False, {}, f"native_invalid_json:{exc.msg}"

    if not isinstance(parsed, dict):
        return False, {}, "native_non_object_json"
    return True, parsed, ""


def _dispatch_daemon(
    phase: str,
    payload: dict[str, Any],
    *,
    repo_root: Path | None,
    state_path: str | Path | None,
    auto_start_daemon: bool,
    timeout_s: float,
) -> tuple[bool, dict[str, Any], str]:
    try:
        daemon_mod = _load_hooks_module("hook_daemon", repo_root=repo_root)
        result = daemon_mod.dispatch_via_daemon(
            phase,
            payload,
            repo_root=repo_root,
            state_path=state_path,
            auto_start=auto_start_daemon,
            timeout_s=timeout_s,
        )
    except Exception as exc:  # noqa: BLE001 - never break tool execution on daemon errors
        return False, {}, f"daemon_error:{type(exc).__name__}:{exc}"

    if isinstance(result, tuple) and result and isinstance(result[0], dict):
        return True, result[0], ""
    if isinstance(result, dict):
        return True, result, ""
    return False, {}, "daemon_unavailable"


def _dispatch_python_fallback(
    event_type: str,
    payload: dict[str, Any],
    repo_root: Path | None,
) -> tuple[bool, dict[str, Any], str]:
    if event_type == "PostInvocation":
        return True, {}, ""

    dispatch_map: dict[str, tuple[str, str]] = {
        "PreToolUse": ("pre_tool_use_dispatcher", "dispatch_pre_tool_use"),
        "PostToolUse": ("post_tool_use_dispatcher", "dispatch_post_tool_use"),
        "PreInvocation": ("pre_invocation_dispatcher", "dispatch_pre_invocation"),
    }
    mod_name, fn_name = dispatch_map[event_type]
    try:
        mod = _load_hooks_module(mod_name, repo_root=repo_root)
        fn = getattr(mod, fn_name)
        resp = fn(payload, allow_native=False)
    except Exception as exc:  # noqa: BLE001 - report fallback failure without raising
        return False, {}, f"python_error:{type(exc).__name__}:{exc}"

    if isinstance(resp, dict):
        return True, resp, ""
    return True, {}, ""


def dispatch_hook_event(
    event_type: str,
    payload: dict[str, Any],
    *,
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
    auto_start_daemon: bool = False,
    allow_native: bool = True,
    allow_daemon: bool = True,
    native_timeout_s: float = 2.0,
    daemon_timeout_s: float = 3.0,
) -> HookDispatchResult:
    """Dispatch a hook event through Native S0 -> IPC Daemon -> Python fallback."""
    t0 = time.perf_counter()
    canonical_event, phase = normalize_hook_event(event_type)
    resolved_repo = _extract_repo_root(repo_root, payload)
    reasons: list[str] = []
    native_bin_str: str | None = None

    # Tier 1: Pure-Blood S0 native binary.
    if allow_native:
        native_bin = resolve_native_hooks_binary(repo_root=resolved_repo, payload=payload)
        if native_bin is not None:
            native_bin_str = str(native_bin)
            ok, resp, reason = _dispatch_native(native_bin, phase, payload, native_timeout_s)
            if ok:
                if (
                    canonical_event in ("PreInvocation", "PreToolUse")
                    and not resp
                    and _payload_has_s1_s2_trigger(payload)
                ):
                    reasons.append("native_empty_s1_s2_passthrough")
                else:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    return HookDispatchResult(
                        ok=True,
                        event_type=canonical_event,
                        phase=phase,
                        backend="native_s0",
                        response=resp,
                        elapsed_ms=elapsed_ms,
                        native_bin=native_bin_str,
                        fallback_reason="",
                    )
            if reason:
                reasons.append(reason)
        else:
            reasons.append("native_not_found")
    else:
        reasons.append("native_disabled")

    # Tier 2: IPC daemon.
    if allow_daemon:
        ok, resp, reason = _dispatch_daemon(
            phase,
            payload,
            repo_root=resolved_repo,
            state_path=state_path,
            auto_start_daemon=auto_start_daemon,
            timeout_s=daemon_timeout_s,
        )
        if ok:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return HookDispatchResult(
                ok=True,
                event_type=canonical_event,
                phase=phase,
                backend="ipc_daemon",
                response=resp,
                elapsed_ms=elapsed_ms,
                native_bin=native_bin_str,
                fallback_reason=";".join(reasons),
            )
        if reason:
            reasons.append(reason)
    else:
        reasons.append("daemon_disabled")

    # Tier 3: In-process Python fallback.
    ok, resp, reason = _dispatch_python_fallback(canonical_event, payload, resolved_repo)
    if reason:
        reasons.append(reason)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return HookDispatchResult(
        ok=ok,
        event_type=canonical_event,
        phase=phase,
        backend="python_fallback",
        response=resp,
        elapsed_ms=elapsed_ms,
        native_bin=native_bin_str,
        fallback_reason=";".join(reasons),
    )


def dispatch_pre_invocation(payload: dict[str, Any], **kwargs: Any) -> HookDispatchResult:
    return dispatch_hook_event("PreInvocation", payload, **kwargs)


def dispatch_post_invocation(payload: dict[str, Any], **kwargs: Any) -> HookDispatchResult:
    return dispatch_hook_event("PostInvocation", payload, **kwargs)


def dispatch_pre_tool_use(payload: dict[str, Any], **kwargs: Any) -> HookDispatchResult:
    return dispatch_hook_event("PreToolUse", payload, **kwargs)


def dispatch_post_tool_use(payload: dict[str, Any], **kwargs: Any) -> HookDispatchResult:
    return dispatch_hook_event("PostToolUse", payload, **kwargs)


def run_cutover_benchmark(
    iterations: int = 100,
    event_type: str = "PreToolUse",
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Delegate cutover benchmarking to `fractalpus.hooks_bench.run_benchmark`."""
    from fractalpus import hooks_bench

    return hooks_bench.run_benchmark(
        iterations=iterations,
        event_type=event_type,
        repo_root=repo_root,
    )
