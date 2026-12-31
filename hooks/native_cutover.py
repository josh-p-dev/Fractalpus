"""v5.0.0 Native Blood Hook Cutover & 3-Layer Anti-Brick Shield.

Pure Python 3.10+ stdlib only, zero eager `fractalpus` imports, LF line endings.

Provides unified native-first Blood hook cutover for all 5 hook phases:
  - session-start
  - pre-invocation
  - pre-tool-use
  - post-tool-use
  - stop

3-Layer Anti-Brick Shield:
  Layer 1 (Discovery & Integrity): Deterministic search order + cached SHA-256
    verification against env, SHA256SUMS.txt, fractalpus-native-SHA256SUMS.txt,
    or native_manifest.json.
  Layer 2 (Fail-Closed Execution): shell=False, CREATE_NO_WINDOW on Windows,
    strict timeout (default 2.0s), exit code 0 + JSON dict validation, returning
    `certified_s0=True` when the verified native binary executes cleanly.
  Layer 3 (Anti-Brick Safe Fallback): If the native binary is absent, unverified,
    times out, exits non-zero, or emits malformed JSON, seamlessly delegates
    in-process to the sibling Python dispatcher so the session never bricks.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time
import types
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _HOOKS_DIR.parent
_MODULE_CACHE: dict[str, Any] = {}
_NATIVE_SHA256_CACHE: dict[tuple[str, int, int], str] = {}
_NATIVE_CAPABILITY_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_STDERR_DEDUP_CACHE: dict[str, float] = {}
_STDERR_DEDUP_COOLDOWN_S: float = 300.0
_STDERR_DEDUP_FILE_NAME: str = "fractalpus_native_cutover_stderr_dedup.json"

_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256SUM_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_NATIVE_HASH_CHUNK_SIZE: int = 65536
_NATIVE_HANDOFF_TIMEOUT_S: float = 2.0
_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

_STANDALONE_HOOKS_STEMS: frozenset[str] = frozenset({
    "fractalpus-hooks",
    "fractalpus-native-hooks",
})

SUPPORTED_PHASES: tuple[str, ...] = (
    "session-start",
    "pre-invocation",
    "pre-tool-use",
    "post-tool-use",
    "stop",
)

PHASE_FALLBACK_MODULES: dict[str, str] = {
    "session-start": "session_start",
    "pre-invocation": "pre_invocation_dispatcher",
    "pre-tool-use": "pre_tool_use_dispatcher",
    "post-tool-use": "post_tool_use_dispatcher",
    "stop": "session_end_octopus_hook",
}

HOOKS_JSON_SECTION_PHASES: dict[str, str] = {
    "fractalpus-session-mission": "session-start",
    "fractalpus-pre-invocation": "pre-invocation",
    "fractalpus-pre-tool-use": "pre-tool-use",
    "fractalpus-post-tool-use": "post-tool-use",
    "fractalpus-session-end-octopus": "stop",
}

ALLOWED_HOOKS_JSON_SECTION_KEYS: frozenset[str] = frozenset({
    "enabled",
    "SessionStart",
    "PreToolUse",
    "PostToolUse",
    "PreInvocation",
    "PostInvocation",
    "Stop",
})

_EVENT_KEY_TO_PHASE: dict[str, str] = {
    "SessionStart": "session-start",
    "PreInvocation": "pre-invocation",
    "PreToolUse": "pre-tool-use",
    "PostToolUse": "post-tool-use",
    "Stop": "stop",
}

_LEGACY_HOOKS_JSON_NON_PROTO_KEYS: frozenset[str] = frozenset({
    "nativeCutover",
    "nativePhase",
})


def resolve_section_native_phase(
    section_name: str,
    section_cfg: dict[str, Any] | None = None,
) -> str | None:
    """Resolve the native phase for a `hooks.json` section without requiring non-standard keys.

    Derives the phase from `HOOKS_JSON_SECTION_PHASES`, event keys, or env, while
    preserving backward compatibility if a caller passes a dict carrying `nativePhase`.
    """
    if isinstance(section_cfg, dict):
        legacy_phase = section_cfg.get("nativePhase")
        if isinstance(legacy_phase, str):
            norm_legacy = legacy_phase.strip().lower()
            if norm_legacy in SUPPORTED_PHASES:
                return norm_legacy
    mapped = HOOKS_JSON_SECTION_PHASES.get(section_name)
    if mapped is not None:
        return mapped
    if isinstance(section_cfg, dict):
        for event_key, phase in _EVENT_KEY_TO_PHASE.items():
            if event_key in section_cfg:
                return phase
    env_phase = os.environ.get("FRACTALPUS_NATIVE_HOOK_PHASE", "").strip().lower()
    if env_phase in SUPPORTED_PHASES:
        return env_phase
    return None


def resolve_section_native_cutover(
    section_name: str,
    section_cfg: dict[str, Any] | None = None,
) -> str:
    """Resolve native cutover mode from env/mapping without requiring `nativeCutover` in `hooks.json`."""
    if _is_truthy_env("FRACTALPUS_DISABLE_NATIVE_HOOKS") or _is_truthy_env("FRACTALPUS_DISABLE_NATIVE_BLOOD"):
        return "disabled"
    env_mode = os.environ.get("FRACTALPUS_NATIVE_CUTOVER", "").strip().lower()
    if env_mode:
        return env_mode
    if isinstance(section_cfg, dict):
        legacy_mode = section_cfg.get("nativeCutover")
        if isinstance(legacy_mode, str) and legacy_mode.strip():
            return legacy_mode.strip().lower()
    return "auto" if resolve_section_native_phase(section_name, section_cfg) is not None else "disabled"


@dataclass(frozen=True)
class NativeHookResult:
    """Structured result from Layer 2 native hook execution."""

    ok: bool
    phase: str
    response: dict[str, Any] | None = None
    certified_s0: bool = False
    binary_path: Path | None = None
    reason: str = ""
    elapsed_ms: float = 0.0


def _is_truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV_VALUES


def is_double_check_s0_enabled() -> bool:
    """Return True when FRACTALPUS_DOUBLE_CHECK_S0=1 forces Python S0 re-scan."""
    return _is_truthy_env("FRACTALPUS_DOUBLE_CHECK_S0")


def _get_envelope() -> Any:
    return _load_sibling_module("_hook_envelope")


def _stderr_dedup_file_path() -> Path:
    import tempfile

    return Path(tempfile.gettempdir()) / _STDERR_DEDUP_FILE_NAME


def _read_stderr_dedup_store() -> dict[str, float]:
    path = _stderr_dedup_file_path()
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return {str(k): float(v) for k, v in data.items() if isinstance(v, (int, float))}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _write_stderr_dedup_store(store: dict[str, float]) -> None:
    path = _stderr_dedup_file_path()
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(json.dumps(store), encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _should_emit_stderr(dedup_key: str, *, now: float | None = None) -> bool:
    """Rate-limit repeated stderr diagnostics per key across calls and hook subprocesses."""
    if _is_truthy_env("FRACTALPUS_NATIVE_DEBUG"):
        return True
    ts = time.time() if now is None else now
    last = _STDERR_DEDUP_CACHE.get(dedup_key)
    if last is not None and (ts - last) < _STDERR_DEDUP_COOLDOWN_S:
        return False
    store = _read_stderr_dedup_store()
    disk_last = store.get(dedup_key)
    if disk_last is not None and (ts - disk_last) < _STDERR_DEDUP_COOLDOWN_S:
        _STDERR_DEDUP_CACHE[dedup_key] = disk_last
        return False
    _STDERR_DEDUP_CACHE[dedup_key] = ts
    if len(_STDERR_DEDUP_CACHE) > 128:
        _STDERR_DEDUP_CACHE.clear()
        _STDERR_DEDUP_CACHE[dedup_key] = ts
    store[dedup_key] = ts
    if len(store) > 128:
        store = {k: v for k, v in store.items() if (ts - v) < _STDERR_DEDUP_COOLDOWN_S}
    _write_stderr_dedup_store(store)
    return True


def _log_stderr(prefix: str, detail: str) -> None:
    try:
        try:
            redacted = str(_get_envelope().redact_secret_text(str(detail), max_len=220))
        except Exception:
            redacted = str(detail)[:220]
        clean = " ".join(redacted.splitlines()).strip()
        dedup_key = f"{prefix}:{clean}"
        if not _should_emit_stderr(dedup_key):
            return
        sys.stderr.write(f"[native_cutover] {prefix}: {clean}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _validate_sha256_hex(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not _SHA256_HEX_RE.match(cleaned):
        return None
    return cleaned.lower()


def _extract_workspace_candidates(
    payload: dict[str, Any] | None,
    event: Any | None = None,
) -> list[str]:
    candidates: list[str] = []
    if isinstance(payload, dict):
        for key in ("cwd", "workspace_root", "repo_root"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
        for list_key in ("workspacePaths", "workspace_paths"):
            vals = payload.get(list_key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str) and item.strip():
                        candidates.append(item.strip())
    if event is not None:
        ev_cwd = getattr(event, "cwd", "")
        if isinstance(ev_cwd, str) and ev_cwd.strip():
            candidates.append(ev_cwd.strip())
        for item in getattr(event, "workspace_paths", ()) or ():
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        if raw not in seen:
            seen.add(raw)
            deduped.append(raw)
    return deduped


def _lookup_expected_sha256_from_sums(bin_path: Path) -> str | None:
    target_name = bin_path.name
    for filename in ("SHA256SUMS.txt", "fractalpus-native-SHA256SUMS.txt"):
        sums_path = bin_path.parent / filename
        try:
            if not sums_path.is_file():
                continue
            text = sums_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = _SHA256SUM_LINE_RE.match(stripped)
            if not match:
                continue
            digest_hex = match.group(1).lower()
            raw_entry = match.group(2).strip()
            entry_base = Path(raw_entry.replace("\\", "/")).name
            if raw_entry == target_name or entry_base == target_name:
                return digest_hex
    return None


def _lookup_expected_sha256_from_manifest(bin_path: Path) -> str | None:
    manifest_path = bin_path.parent / "native_manifest.json"
    try:
        data = _get_envelope().read_json_file(manifest_path, default=None)
    except Exception:
        try:
            if not manifest_path.is_file():
                return None
            data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
            return None
    if not isinstance(data, dict):
        return None
    direct = _validate_sha256_hex(data.get("sha256"))
    if direct is not None:
        return direct
    binaries = data.get("binaries")
    if isinstance(binaries, dict):
        entry = binaries.get(bin_path.name)
        if isinstance(entry, dict):
            return _validate_sha256_hex(entry.get("sha256"))
        return _validate_sha256_hex(entry)
    return None


def _lookup_expected_sha256(bin_path: Path, *, allow_env: bool) -> str | None:
    if allow_env:
        env_sha = os.environ.get("FRACTALPUS_NATIVE_HOOK_SHA256", "").strip()
        if env_sha:
            valid = _validate_sha256_hex(env_sha)
            if valid is None:
                _log_stderr("native hook rejected", "malformed FRACTALPUS_NATIVE_HOOK_SHA256 (must be 64-hex)")
            return valid
    from_sums = _lookup_expected_sha256_from_sums(bin_path)
    if from_sums is not None:
        return from_sums
    return _lookup_expected_sha256_from_manifest(bin_path)


def _compute_cached_sha256(resolved_path: Path) -> str:
    st = resolved_path.stat()
    cache_key = (str(resolved_path), st.st_mtime_ns, st.st_size)
    cached = _NATIVE_SHA256_CACHE.get(cache_key)
    if cached is not None:
        return cached
    hasher = hashlib.sha256()
    with open(resolved_path, "rb") as fh:
        while True:
            chunk = fh.read(_NATIVE_HASH_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    digest = hasher.hexdigest().lower()
    if len(_NATIVE_SHA256_CACHE) > 64:
        _NATIVE_SHA256_CACHE.clear()
    _NATIVE_SHA256_CACHE[cache_key] = digest
    return digest


def _verify_native_candidate(bin_path: Path, *, allow_env: bool) -> Path | None:
    try:
        resolved = bin_path.resolve()
    except OSError as exc:
        _log_stderr("native hook path error", f"{type(exc).__name__}: {exc}")
        return None
    expected_sha256 = _lookup_expected_sha256(bin_path, allow_env=allow_env)
    if expected_sha256 is None and bin_path != resolved:
        expected_sha256 = _lookup_expected_sha256(resolved, allow_env=False)
    if expected_sha256 is None:
        _log_stderr("native hook rejected", f"missing or invalid expected SHA-256 for {resolved.name}")
        return None
    try:
        actual_sha256 = _compute_cached_sha256(resolved)
    except OSError as exc:
        _log_stderr("native hook hash error", f"{type(exc).__name__}: {exc}")
        return None
    if not hmac.compare_digest(actual_sha256, expected_sha256):
        _log_stderr("native hook rejected", f"SHA-256 mismatch for {resolved.name}")
        return None
    return resolved


def _binary_suffixes() -> tuple[str, ...]:
    return (".exe", "") if os.name == "nt" else ("", ".exe")


def _workspace_probe_candidates(ws_root: Path) -> list[Path]:
    suffixes = _binary_suffixes()
    rel_bases = (
        (".ops", "native", "fractalpus-native"),
        ("fractalpus-native", "hooks", "target", "release", "fractalpus-native-hooks"),
        ("fractalpus-native", "target", "release", "fractalpus-native"),
    )
    out: list[Path] = []
    for parts in rel_bases:
        for suf in suffixes:
            out.append(ws_root.joinpath(*parts[:-1], parts[-1] + suf))
    return out


def resolve_verified_native_hook_binary(
    payload: dict[str, Any] | None = None,
    event: Any | None = None,
    *,
    include_user_bins: bool = True,
) -> Path | None:
    """Layer 1: Resolve and SHA-256-verify the optional `fractalpus-native` hook binary.

    Deterministic search order:
      1. FRACTALPUS_NATIVE_HOOK_BIN env var
      2. (when include_user_bins=True) ~/.local/bin/fractalpus-native[.exe]
         & %LOCALAPPDATA%/Fractalpus/bin/fractalpus-native[.exe]
      3. <plugin_root>/bin/fractalpus-native[.exe]
      4. <workspace>/.ops/native/fractalpus-native[.exe]
      5. <workspace>/fractalpus-native/hooks/target/release/fractalpus-native-hooks[.exe]
         & <workspace>/fractalpus-native/target/release/fractalpus-native[.exe]
    """
    if _is_truthy_env("FRACTALPUS_DISABLE_NATIVE_HOOKS") or _is_truthy_env("FRACTALPUS_DISABLE_NATIVE_BLOOD"):
        return None

    # 1. Explicit env override
    explicit_raw = os.environ.get("FRACTALPUS_NATIVE_HOOK_BIN", "").strip()
    if explicit_raw:
        bin_path = Path(explicit_raw).expanduser()
        if not bin_path.is_file():
            _log_stderr("native hook rejected", f"FRACTALPUS_NATIVE_HOOK_BIN not found: {bin_path.name}")
            return None
        return _verify_native_candidate(bin_path, allow_env=True)

    suffixes = _binary_suffixes()

    # 2. ~/.local/bin/fractalpus-native[.exe] and Windows %LOCALAPPDATA%\Fractalpus\bin\fractalpus-native.exe
    if include_user_bins:
        home_candidates: list[Path] = []
        try:
            home_bin = Path.home() / ".local" / "bin"
            for suf in suffixes:
                home_candidates.append(home_bin / f"fractalpus-native{suf}")
        except OSError:
            pass
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            win_bin = Path(local_app_data) / "Fractalpus" / "bin"
            for suf in suffixes:
                home_candidates.append(win_bin / f"fractalpus-native{suf}")
        for cand in home_candidates:
            try:
                if cand.is_file():
                    verified = _verify_native_candidate(cand, allow_env=False)
                    if verified is not None:
                        return verified
            except OSError:
                continue

    # 3. <plugin_root>/bin/fractalpus-native[.exe]
    plugin_bin = _PLUGIN_ROOT / "bin"
    for suf in suffixes:
        cand = plugin_bin / f"fractalpus-native{suf}"
        try:
            if cand.is_file():
                verified = _verify_native_candidate(cand, allow_env=False)
                if verified is not None:
                    return verified
        except OSError:
            continue

    # 4 & 5. Workspace-local & plugin-root staged/built binaries
    ws_strs = _extract_workspace_candidates(payload, event=event)
    ws_roots: list[Path] = [Path(w) for w in ws_strs]
    ws_roots.append(_PLUGIN_ROOT)

    seen_roots: set[str] = set()
    for ws_root in ws_roots:
        key = str(ws_root)
        if key in seen_roots:
            continue
        seen_roots.add(key)
        for candidate in _workspace_probe_candidates(ws_root):
            try:
                if candidate.is_file():
                    return _verify_native_candidate(candidate, allow_env=False)
            except OSError:
                continue
    return None


def is_unified_native_binary(bin_path: Path) -> bool:
    """Return True for unified `fractalpus-native` binaries (`hooks <phase>`)."""
    stem_lower = bin_path.stem.lower()
    if stem_lower in _STANDALONE_HOOKS_STEMS:
        return False
    name = bin_path.name.lower()
    is_non_binary = name.endswith((".json", ".txt", ".md", ".sha256", ".sig")) or (
        "manifest" in name or "sha256sums" in name
    )
    if is_non_binary:
        return False
    return stem_lower == "fractalpus-native" or (
        name.startswith("fractalpus-native-") and "hooks" not in name
    )


def build_native_hook_cmd(bin_path: Path, phase: str) -> list[str]:
    """Build argv for unified `fractalpus-native` (`hooks <phase>`) vs standalone binary."""
    if is_unified_native_binary(bin_path):
        return [str(bin_path), "hooks", phase]
    return [str(bin_path), phase]


def check_native_hook_binary_capabilities(bin_path: Path) -> dict[str, Any]:
    """Probe a verified native binary for unified `hooks` subcommand support (cached by mtime+size)."""
    resolved = bin_path.resolve()
    try:
        st = resolved.stat()
        cache_key: tuple[str, int, int] | None = (str(resolved), st.st_mtime_ns, st.st_size)
    except OSError:
        cache_key = None
    if cache_key is not None:
        cached = _NATIVE_CAPABILITY_CACHE.get(cache_key)
        if cached is not None:
            return dict(cached)

    is_standalone = not is_unified_native_binary(resolved)
    result: dict[str, Any] = {
        "ok": True,
        "unified": not is_standalone,
        "supports_hooks_subcommand": not is_standalone,
        "argv": build_native_hook_cmd(resolved, "pre-tool-use"),
        "probed": False,
    }
    if not is_standalone:
        try:
            proc = subprocess.run(
                [str(resolved), "capabilities"],
                capture_output=True,
                shell=False,
                timeout=_NATIVE_HANDOFF_TIMEOUT_S,
                creationflags=_WIN32_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout:
                parsed = json.loads(proc.stdout.decode("utf-8-sig").strip())
                if isinstance(parsed, dict):
                    result["probed"] = True
                    domains = parsed.get("domains") or parsed.get("crates") or parsed.get("capabilities")
                    if isinstance(domains, list):
                        norm_domains = {str(d).strip().lower() for d in domains}
                        if norm_domains and "hooks" not in norm_domains:
                            result["supports_hooks_subcommand"] = False
                            result["ok"] = False
                    if parsed.get("unified") is False:
                        result["unified"] = False
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            pass

    if cache_key is not None:
        if len(_NATIVE_CAPABILITY_CACHE) > 64:
            _NATIVE_CAPABILITY_CACHE.clear()
        _NATIVE_CAPABILITY_CACHE[cache_key] = dict(result)
    return result


def try_native_hook_phase(
    phase: str,
    payload: dict[str, Any],
    *,
    event: Any | None = None,
    raw_json: bytes | None = None,
    timeout_s: float = _NATIVE_HANDOFF_TIMEOUT_S,
    bin_path: Path | None = None,
    include_user_bins: bool = True,
) -> NativeHookResult:
    """Layer 2: Fail-closed execution of a verified native hook binary for `phase`."""
    resolved_bin = (
        bin_path
        if bin_path is not None
        else resolve_verified_native_hook_binary(payload, event=event, include_user_bins=include_user_bins)
    )
    if resolved_bin is None:
        return NativeHookResult(
            ok=False,
            phase=phase,
            certified_s0=False,
            reason="native_binary_unavailable",
        )

    stdin_bytes = (
        raw_json
        if raw_json is not None
        else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    )
    argv = build_native_hook_cmd(resolved_bin, phase)
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            argv,
            input=stdin_bytes,
            capture_output=True,
            shell=False,
            timeout=timeout_s,
            creationflags=_WIN32_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _log_stderr("native hook timeout", f"phase={phase} {type(exc).__name__}: {exc}")
        return NativeHookResult(
            ok=False,
            phase=phase,
            certified_s0=False,
            binary_path=resolved_bin,
            reason="native_timeout",
            elapsed_ms=elapsed_ms,
        )
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _log_stderr("native hook execution failed", f"phase={phase} {type(exc).__name__}: {exc}")
        return NativeHookResult(
            ok=False,
            phase=phase,
            certified_s0=False,
            binary_path=resolved_bin,
            reason="native_os_error",
            elapsed_ms=elapsed_ms,
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        _log_stderr("native hook non-zero exit", f"phase={phase} rc={proc.returncode}")
        return NativeHookResult(
            ok=False,
            phase=phase,
            certified_s0=False,
            binary_path=resolved_bin,
            reason=f"native_nonzero_exit:{proc.returncode}",
            elapsed_ms=elapsed_ms,
        )

    try:
        stdout_text = proc.stdout.decode("utf-8-sig").strip()
        native_resp = json.loads(stdout_text)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        _log_stderr("native hook invalid JSON stdout", f"phase={phase} {type(exc).__name__}: {exc}")
        return NativeHookResult(
            ok=False,
            phase=phase,
            certified_s0=False,
            binary_path=resolved_bin,
            reason="native_invalid_json",
            elapsed_ms=elapsed_ms,
        )

    if not isinstance(native_resp, dict):
        _log_stderr("native hook invalid response type", f"phase={phase} got {type(native_resp).__name__}")
        return NativeHookResult(
            ok=False,
            phase=phase,
            certified_s0=False,
            binary_path=resolved_bin,
            reason="native_non_dict_json",
            elapsed_ms=elapsed_ms,
        )

    return NativeHookResult(
        ok=True,
        phase=phase,
        response=native_resp,
        certified_s0=True,
        binary_path=resolved_bin,
        reason="native_ok",
        elapsed_ms=elapsed_ms,
    )


def _ensure_hooks_package() -> None:
    if "hooks" not in sys.modules:
        hooks_pkg = types.ModuleType("hooks")
        hooks_pkg.__path__ = [str(_HOOKS_DIR)]  # type: ignore[attr-defined]
        hooks_pkg.__package__ = "hooks"
        sys.modules["hooks"] = hooks_pkg


def _load_sibling_module(name: str) -> Any:
    cached = _MODULE_CACHE.get(name)
    if cached is not None:
        return cached
    _ensure_hooks_package()
    module_path = _HOOKS_DIR / f"{name}.py"
    cache_key = f"hooks.{name}"
    existing = sys.modules.get(cache_key)
    if existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == module_path.resolve():
                _MODULE_CACHE[name] = existing
                return existing
        except OSError:
            pass
    spec = importlib.util.spec_from_file_location(cache_key, str(module_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load sibling hook module {name!r} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[cache_key] = module
    setattr(sys.modules["hooks"], name, module)
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(cache_key, None)
        raise
    _MODULE_CACHE[name] = module
    return module


def _run_python_fallback(phase: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Delegate in-process to the sibling Python dispatcher for `phase`."""
    mod_name = PHASE_FALLBACK_MODULES.get(phase)
    if not mod_name:
        return {}
    mod = _load_sibling_module(mod_name)
    if phase == "pre-tool-use":
        return mod.dispatch_pre_tool_use(payload, allow_native=False)
    if phase == "pre-invocation":
        return mod.dispatch_pre_invocation(payload, allow_native=False)
    if phase == "post-tool-use":
        return mod.dispatch_post_tool_use(payload, allow_native=False)
    if phase == "session-start":
        fn = getattr(mod, "build_session_injection", None) or getattr(mod, "handle_session_start", None)
        if callable(fn):
            res = fn(payload)
            return res if isinstance(res, dict) else {}
        return {}
    if phase == "stop":
        fn = getattr(mod, "run_stop_hook", None) or getattr(mod, "handle_stop", None)
        if callable(fn):
            res = fn(payload)
            return res if isinstance(res, dict) else {}
        return {}
    return {}


def _try_daemon_hook_phase(
    phase: str,
    payload: dict[str, Any],
    *,
    raw_json: bytes | None = None,
    timeout_s: float = _NATIVE_HANDOFF_TIMEOUT_S,
) -> NativeHookResult:
    """Try the optional local loopback hook daemon when its state file exists."""
    if _is_truthy_env("FRACTALPUS_DISABLE_NATIVE_HOOKS") or _is_truthy_env("FRACTALPUS_DISABLE_NATIVE_BLOOD"):
        return NativeHookResult(ok=False, phase=phase, certified_s0=False, reason="daemon_disabled")
    if phase not in ("pre-tool-use", "post-tool-use", "pre-invocation", "safety"):
        return NativeHookResult(ok=False, phase=phase, certified_s0=False, reason="daemon_phase_unsupported")

    ws_candidates = _extract_workspace_candidates(payload)
    state_repo: Path | None = None
    for cand in (*ws_candidates, str(_PLUGIN_ROOT)):
        repo_path = Path(cand)
        if (repo_path / ".ops" / "native_hook_daemon.json").is_file():
            state_repo = repo_path
            break
    if state_repo is None:
        return NativeHookResult(ok=False, phase=phase, certified_s0=False, reason="daemon_state_absent")

    stdin_bytes = (
        raw_json
        if raw_json is not None
        else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    )
    try:
        from fractalpus.native_cutover import hook_daemon as _hook_daemon

        stdout_bytes, latency_ms = _hook_daemon.dispatch(
            phase,
            stdin_bytes,
            repo_root=state_repo,
            timeout_s=min(float(timeout_s), 1.0),
            connect_timeout_s=0.05,
        )
        parsed = json.loads(stdout_bytes.decode("utf-8-sig").strip())
        if isinstance(parsed, dict):
            return NativeHookResult(
                ok=True,
                phase=phase,
                response=parsed,
                certified_s0=False,
                reason="daemon_ok",
                elapsed_ms=latency_ms,
            )
    except Exception as exc:
        _log_stderr("hook daemon fallback", f"phase={phase} {type(exc).__name__}: {exc}")
    return NativeHookResult(ok=False, phase=phase, certified_s0=False, reason="daemon_unavailable")


def run_phase_with_fallback(
    phase: str,
    payload: dict[str, Any],
    *,
    raw_json: bytes | None = None,
    timeout_s: float = _NATIVE_HANDOFF_TIMEOUT_S,
) -> dict[str, Any]:
    """Layer 3: Try verified native binary first; seamlessly fall back to Python on any failure."""
    if not isinstance(payload, dict) or not payload:
        return {}
    if phase == "pre-tool-use":
        # The native process can acknowledge urgent messages before it returns.
        dispatcher = _load_sibling_module(PHASE_FALLBACK_MODULES[phase])
        safety_deny = dispatcher._run_universal_safety_guard(payload)
        if safety_deny is not None:
            return safety_deny
    daemon_res = _try_daemon_hook_phase(phase, payload, raw_json=raw_json, timeout_s=timeout_s)
    if daemon_res.ok and daemon_res.response is not None:
        return daemon_res.response
    native_res = try_native_hook_phase(phase, payload, raw_json=raw_json, timeout_s=timeout_s)
    if native_res.ok and native_res.response is not None:
        return native_res.response
    return _run_python_fallback(phase, payload)


def benchmark_native_hook_latency(
    bin_path: Path | str,
    phase: str = "pre-tool-use",
    iterations: int = 15,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Measure real wall-clock p50/p95 ms of direct native binary execution."""
    resolved = Path(bin_path).expanduser().resolve()
    if not resolved.is_file():
        return {"ok": False, "error": f"binary not found: {resolved}", "iterations": 0}
    sample_payload = payload or {
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
    }
    raw_bytes = json.dumps(sample_payload, ensure_ascii=False).encode("utf-8")
    argv = build_native_hook_cmd(resolved, phase)
    samples_ms: list[float] = []
    # 1 warmup call
    try:
        subprocess.run(
            argv,
            input=raw_bytes,
            capture_output=True,
            shell=False,
            timeout=_NATIVE_HANDOFF_TIMEOUT_S,
            creationflags=_WIN32_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": f"warmup failed: {type(exc).__name__}: {exc}", "iterations": 0}

    count = max(1, int(iterations))
    for _ in range(count):
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                argv,
                input=raw_bytes,
                capture_output=True,
                shell=False,
                timeout=_NATIVE_HANDOFF_TIMEOUT_S,
                creationflags=_WIN32_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "iterations": len(samples_ms)}
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0:
            return {"ok": False, "error": f"non-zero exit: {proc.returncode}", "iterations": len(samples_ms)}
        samples_ms.append(dt_ms)

    ordered = sorted(samples_ms)
    p50 = statistics.median(ordered)
    p95_idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    p95 = ordered[p95_idx]
    return {
        "ok": True,
        "binary": str(resolved),
        "phase": phase,
        "iterations": len(ordered),
        "p50_ms": round(p50, 3),
        "p95_ms": round(p95, 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
    }


def _format_direct_command(bin_path: Path | str, phase: str) -> str:
    raw = str(bin_path).strip()
    if not raw:
        raise ValueError("bin_path must be non-empty")
    quoted = f'"{raw}"' if (" " in raw and not (raw.startswith('"') and raw.endswith('"'))) else raw
    if is_unified_native_binary(Path(raw)):
        return f"{quoted} hooks {phase}"
    return f"{quoted} {phase}"


def _is_fractalpus_hook_command(cmd: Any) -> bool:
    if not isinstance(cmd, str):
        return False
    norm = cmd.replace("\\", "/").lower()
    return "hooks/" in norm or "fractalpus" in norm


def build_direct_native_hooks_json(
    bin_path: Path | str,
    template_path: Path | None = None,
) -> dict[str, Any]:
    """Build a direct zero-Python `<5ms` `hooks.json` for all 5 phases using a verified binary.

    Only rewrites entries whose `command` invokes a Fractalpus hook script,
    preserving any custom non-Fractalpus user callbacks untouched.
    """
    src_path = template_path if template_path is not None else (_PLUGIN_ROOT / "hooks.json")
    data = json.loads(src_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("hooks.json template must be a JSON object")

    for section_name, section in data.items():
        if not isinstance(section, dict):
            continue
        phase = resolve_section_native_phase(section_name, section)
        for legacy_key in _LEGACY_HOOKS_JSON_NON_PROTO_KEYS:
            section.pop(legacy_key, None)
        if phase is None:
            continue
        direct_cmd = _format_direct_command(bin_path, phase)
        for key, val in section.items():
            if key == "enabled" or not isinstance(val, list):
                continue
            for item in val:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "command" and _is_fractalpus_hook_command(item.get("command")):
                    item["command"] = direct_cmd
                for sub in item.get("hooks", []) or []:
                    if (
                        isinstance(sub, dict)
                        and sub.get("type") == "command"
                        and _is_fractalpus_hook_command(sub.get("command"))
                    ):
                        sub["command"] = direct_cmd
    return data


def _read_stdin_bytes() -> bytes:
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return b""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        return buf.read()
    return stream.read().encode("utf-8", errors="replace")


def _emit_utf8_json(payload: dict[str, Any]) -> None:
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        buf.flush()
    else:
        try:
            _get_envelope().emit_response(payload)
        except Exception:
            sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
            sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    phase = args[0].strip().lower() if args else "pre-tool-use"
    if phase not in PHASE_FALLBACK_MODULES:
        _emit_utf8_json({})
        return 0
    try:
        raw_bytes = _read_stdin_bytes()
        cleaned = raw_bytes.decode("utf-8-sig", errors="replace").strip()
        if not cleaned:
            _emit_utf8_json({})
            return 0
        try:
            parsed = json.loads(cleaned)
        except (json.JSONDecodeError, ValueError) as exc:
            _log_stderr("invalid stdin JSON", f"{type(exc).__name__}: {exc}")
            if phase == "pre-tool-use":
                _emit_utf8_json({
                    "decision": "deny",
                    "reason": f"[NATIVE-CUTOVER] FAIL-CLOSED: malformed JSON on stdin ({type(exc).__name__}).",
                })
            else:
                _emit_utf8_json({})
            return 0
        if not isinstance(parsed, dict) or not parsed:
            _emit_utf8_json({})
            return 0
        _emit_utf8_json(run_phase_with_fallback(phase, parsed, raw_json=raw_bytes))
        return 0
    except Exception as exc:
        _log_stderr("unhandled exception", f"{type(exc).__name__}: {exc}")
        _emit_utf8_json({})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
