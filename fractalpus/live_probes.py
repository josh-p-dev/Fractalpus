"""Hermetic live-probe harness for Fractalpus capabilities.

Pure Python 3.10+ standard library, ``python -I`` safe, zero external deps,
zero network calls by default, and zero writes to production ``.ops/``.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import queue
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Sequence
import urllib.error
import urllib.request

try:
    from fractalpus.crucibles import live_contract_canaries, win32_popup_canary
except ImportError:
    live_contract_canaries = None  # type: ignore[assignment]
    win32_popup_canary = None  # type: ignore[assignment]

HONESTY_LEVELS: tuple[str, ...] = (
    "UNAVAILABLE",
    "PRESENT_ONLY",
    "UNIT_VERIFIED",
    "LIVE_VERIFIED",
    "FAILED",
    "TIMED_OUT",
)

_HONESTY_SET: frozenset[str] = frozenset(HONESTY_LEVELS)

DEFAULT_GLOBAL_BUDGET_MS: int = 1950
_SUBPROCESS_CREATIONFLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
COMMAND_NAME: str = "fractalpus capabilities --verify-live"
SCHEMA_VERSION: str = "1.0"

_SECRET_ENV_KEYS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "JEV_API_KEY",
    "TYPESAFE_API_KEY",
    "CODEX_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "OPENROUTER_API_KEY",
)


@dataclass(frozen=True)
class ProbeSpec:
    id: str
    expected_level: str
    budget_ms: int
    failure_code: str
    remediation: str
    target: str


PROBE_SPECS: tuple[ProbeSpec, ...] = (
    ProbeSpec(
        id="core.bus_contract",
        expected_level="UNIT_VERIFIED",
        budget_ms=20,
        failure_code="BUS_CONTRACT_FAILED",
        remediation="Check fractalpus/bus_contract.py OrgPhysicsContract and OrgRuntimeBounds.",
        target="fractalpus/bus_contract.py",
    ),
    ProbeSpec(
        id="core.bus_roundtrip",
        expected_level="LIVE_VERIFIED",
        budget_ms=190,
        failure_code="BUS_ROUNDTRIP_FAILED",
        remediation="Check scripts/org_bus.py and fractalpus/bus_contract.py validation round-trip.",
        target="scripts/org_bus.py",
    ),
    ProbeSpec(
        id="core.config_loader",
        expected_level="UNIT_VERIFIED",
        budget_ms=30,
        failure_code="CONFIG_LOADER_FAILED",
        remediation="Ensure scripts/config_loader.py preserves inherited banned_models when null.",
        target="scripts/config_loader.py",
    ),
    ProbeSpec(
        id="core.capability_discovery",
        expected_level="UNIT_VERIFIED",
        budget_ms=30,
        failure_code="CAPABILITY_DISCOVERY_FAILED",
        remediation="Check fractalpus/capability_discovery.py action-time index builder.",
        target="fractalpus/capability_discovery.py",
    ),
    ProbeSpec(
        id="jev.adapter_offline",
        expected_level="UNIT_VERIFIED",
        budget_ms=30,
        failure_code="JEV_ADAPTER_FAILED",
        remediation="Check scripts/jev_adapter.py offline digest and envelope validation.",
        target="scripts/jev_adapter.py",
    ),
    ProbeSpec(
        id="jev.gates_offline",
        expected_level="LIVE_VERIFIED",
        budget_ms=25,
        failure_code="JEV_GATES_FAILED",
        remediation="Check scripts/jev_gates.py offline dry-run gate evaluation.",
        target="scripts/jev_gates.py",
    ),
    ProbeSpec(
        id="jev.tile_search",
        expected_level="UNIT_VERIFIED",
        budget_ms=30,
        failure_code="JEV_TILE_SEARCH_FAILED",
        remediation="Check scripts/jev_tile_search.py search_haystack(live=False).",
        target="scripts/jev_tile_search.py",
    ),
    ProbeSpec(
        id="memory.graveyard_recall",
        expected_level="LIVE_VERIFIED",
        budget_ms=30,
        failure_code="GRAVEYARD_RECALL_FAILED",
        remediation="Check scripts/graveyard_graph.py JSONL recall against temp graveyard.",
        target="scripts/graveyard_graph.py",
    ),
    ProbeSpec(
        id="memory.graveyard_graph",
        expected_level="LIVE_VERIFIED",
        budget_ms=40,
        failure_code="GRAVEYARD_GRAPH_FAILED",
        remediation="Check scripts/graveyard_graph.py blackboard post/read/supersede/clear.",
        target="scripts/graveyard_graph.py",
    ),
    ProbeSpec(
        id="memory.prior_art_consult",
        expected_level="LIVE_VERIFIED",
        budget_ms=30,
        failure_code="PRIOR_ART_CONSULT_FAILED",
        remediation="Check scripts/graveyard_graph.py consult_prior_art(include_gh=False).",
        target="scripts/graveyard_graph.py",
    ),
    ProbeSpec(
        id="ops.org_vitals",
        expected_level="LIVE_VERIFIED",
        budget_ms=35,
        failure_code="ORG_VITALS_FAILED",
        remediation="Check scripts/org_vitals.py vitals ledger round-trip in temp ops_dir.",
        target="scripts/org_vitals.py",
    ),
    ProbeSpec(
        id="ops.pcp_engine",
        expected_level="UNIT_VERIFIED",
        budget_ms=40,
        failure_code="PCP_ENGINE_FAILED",
        remediation="Check scripts/pcp_engine.py rendering for unresolved placeholders.",
        target="scripts/pcp_engine.py",
    ),
    ProbeSpec(
        id="smartscript.pre_pr_verify",
        expected_level="LIVE_VERIFIED",
        budget_ms=40,
        failure_code="SMARTSCRIPT_PRE_PR_FAILED",
        remediation="Provide .ops/smartscripts/pre-pr-verify/v1.manifest.json with valid SHA-256.",
        target=".ops/smartscripts/pre-pr-verify/v1.manifest.json",
    ),
    ProbeSpec(
        id="hook.session_start",
        expected_level="LIVE_VERIFIED",
        budget_ms=220,
        failure_code="HOOK_SESSION_START_FAILED",
        remediation="Check hooks/session_start.py handling of synthetic SessionStart JSON.",
        target="hooks/session_start.py",
    ),
    ProbeSpec(
        id="hook.universal_safety",
        expected_level="LIVE_VERIFIED",
        budget_ms=110,
        failure_code="HOOK_UNIVERSAL_SAFETY_FAILED",
        remediation="Check hooks/guard_universal_safety.py blocks unsafe force-push commands.",
        target="hooks/guard_universal_safety.py",
    ),
    ProbeSpec(
        id="hook.pcp_recovery",
        expected_level="LIVE_VERIFIED",
        budget_ms=115,
        failure_code="HOOK_PCP_RECOVERY_FAILED",
        remediation="Check hooks/pcp_recovery_hook.py handling of normal PreInvocation JSON.",
        target="hooks/pcp_recovery_hook.py",
    ),
    ProbeSpec(
        id="hook.shift_staleness",
        expected_level="LIVE_VERIFIED",
        budget_ms=115,
        failure_code="HOOK_SHIFT_STALENESS_FAILED",
        remediation="Check hooks/shift_staleness_guard.py handling of turn-0 PreInvocation JSON.",
        target="hooks/shift_staleness_guard.py",
    ),
    ProbeSpec(
        id="hook.topology_guard",
        expected_level="LIVE_VERIFIED",
        budget_ms=125,
        failure_code="HOOK_TOPOLOGY_GUARD_FAILED",
        remediation="Check hooks/fractal_topology_guard.py hard-blocks synthetic L4 launch.",
        target="hooks/fractal_topology_guard.py",
    ),
    ProbeSpec(
        id="hook.post_tool_use",
        expected_level="LIVE_VERIFIED",
        budget_ms=100,
        failure_code="HOOK_POST_TOOL_USE_FAILED",
        remediation="Check hooks/post_tool_use.py handling of benign PostToolUse JSON.",
        target="hooks/post_tool_use.py",
    ),
    ProbeSpec(
        id="hook.symbol_guard",
        expected_level="LIVE_VERIFIED",
        budget_ms=80,
        failure_code="HOOK_SYMBOL_GUARD_FAILED",
        remediation="Check hooks/symbol_guard_hook.py handling of non-Python PreToolUse JSON.",
        target="hooks/symbol_guard_hook.py",
    ),
    ProbeSpec(
        id="hook.dogfood_telemetry",
        expected_level="LIVE_VERIFIED",
        budget_ms=105,
        failure_code="HOOK_DOGFOOD_TELEMETRY_FAILED",
        remediation="Check hooks/dogfood_telemetry_hook.py redacts fake secrets and exits 0.",
        target="hooks/dogfood_telemetry_hook.py",
    ),
    ProbeSpec(
        id="hook.spool_filter",
        expected_level="LIVE_VERIFIED",
        budget_ms=130,
        failure_code="HOOK_SPOOL_FILTER_FAILED",
        remediation="Check hooks/tool_output_spooled_filter.py handling >16 KB command output.",
        target="hooks/tool_output_spooled_filter.py",
    ),
    ProbeSpec(
        id="organ.runtime_activation",
        expected_level="LIVE_VERIFIED",
        budget_ms=150,
        failure_code="ORGAN_ACTIVATION_FAILED",
        remediation="Run `python -m fractalpus.organ_activation_audit` and fix any SHADOW_ONLY, FLAG_GATED, BYPASSED, or HALF_WIRED organ.",
        target="fractalpus/organ_activation_audit.py",
    ),
    ProbeSpec(
        id="octopus.mesh_wiring",
        expected_level="LIVE_VERIFIED",
        budget_ms=60,
        failure_code="OCTOPUS_WIRING_FAILED",
        remediation="Register the Octopus Mesh MCP tools and check the wire dispatch roundtrip.",
        target="fractalpus/mcp_server/octopus_mesh_tools.py",
    ),
    ProbeSpec(
        id="canary.live_contract",
        expected_level="LIVE_VERIFIED",
        budget_ms=1500,
        failure_code="CANARY_LIVE_CONTRACT_FAILED",
        remediation="Check fractalpus/crucibles/live_contract_canaries.py live contract canaries.",
        target="fractalpus/crucibles/live_contract_canaries.py",
    ),
    ProbeSpec(
        id="canary.win32_popup",
        expected_level="LIVE_VERIFIED",
        budget_ms=350,
        failure_code="CANARY_WIN32_POPUP_FAILED",
        remediation="Check fractalpus/crucibles/win32_popup_canary.py Win32 popup canary.",
        target="fractalpus/crucibles/win32_popup_canary.py",
    ),
)

MANDATORY_PROBE_IDS: frozenset[str] = frozenset(
    {
        "core.bus_contract",
        "core.bus_roundtrip",
        "core.config_loader",
        "canary.live_contract",
        "canary.win32_popup",
    }
)

NETWORK_PROBE_SPECS: tuple[ProbeSpec, ...] = (
    ProbeSpec(
        id="network.jev_api",
        expected_level="LIVE_VERIFIED",
        budget_ms=1800,
        failure_code="NETWORK_JEV_API_FAILED",
        remediation="Set JEV_API_KEY and verify network reachability to Jev API.",
        target="scripts/jev_adapter.py",
    ),
    ProbeSpec(
        id="network.openrouter_api",
        expected_level="LIVE_VERIFIED",
        budget_ms=1800,
        failure_code="NETWORK_OPENROUTER_API_FAILED",
        remediation="Set OPENROUTER_API_KEY and verify network reachability to OpenRouter API.",
        target="https://openrouter.ai/api/v1/models",
    ),
    ProbeSpec(
        id="network.blood_toolchain",
        expected_level="LIVE_VERIFIED",
        budget_ms=1800,
        failure_code="NETWORK_BLOOD_TOOLCHAIN_FAILED",
        remediation="Install the Blood toolchain or ensure 'blood' is on PATH.",
        target="blood",
    ),
    ProbeSpec(
        id="network.github_api",
        expected_level="LIVE_VERIFIED",
        budget_ms=1800,
        failure_code="NETWORK_GITHUB_API_FAILED",
        remediation="Verify HTTPS reachability to https://api.github.com/zen.",
        target="https://api.github.com/zen",
    ),
)

_PROBE_MAP: dict[str, ProbeSpec] = {spec.id: spec for spec in PROBE_SPECS}
_NETWORK_PROBE_MAP: dict[str, ProbeSpec] = {spec.id: spec for spec in NETWORK_PROBE_SPECS}
_ALL_PROBE_MAP: dict[str, ProbeSpec] = {**_PROBE_MAP, **_NETWORK_PROBE_MAP}

# Platform-calibrated per-probe budgets (ms) for Windows hosts (conda/NTFS cold
# subprocess startup + large stdlib/package imports). Nominal POSIX spec.budget_ms
# values in PROBE_SPECS remain untouched.
WINDOWS_BUDGET_MS: dict[str, int] = {
    "core.bus_contract": 360,
    "core.bus_roundtrip": 1950,
    "core.config_loader": 460,
    "core.capability_discovery": 420,
    "jev.adapter_offline": 290,
    "jev.gates_offline": 400,
    "jev.tile_search": 290,
    "memory.graveyard_recall": 450,
    "memory.graveyard_graph": 900,
    "memory.prior_art_consult": 430,
    "ops.org_vitals": 350,
    "ops.pcp_engine": 680,
    "smartscript.pre_pr_verify": 780,
    "hook.session_start": 1850,
    "hook.universal_safety": 1250,
    "hook.pcp_recovery": 1500,
    "hook.shift_staleness": 1380,
    "hook.topology_guard": 1650,
    "hook.post_tool_use": 1000,
    "hook.symbol_guard": 760,
    "hook.dogfood_telemetry": 1450,
    "hook.spool_filter": 1750,
    "organ.runtime_activation": 900,
    "octopus.mesh_wiring": 500,
    "canary.live_contract": 1800,
    "canary.win32_popup": 500,
}


def effective_budget_ms(spec: ProbeSpec, *, is_windows: bool | None = None) -> int:
    """Return the platform-calibrated per-probe latency budget in milliseconds."""
    use_windows = (os.name == "nt") if is_windows is None else bool(is_windows)
    if use_windows:
        return int(WINDOWS_BUDGET_MS.get(spec.id, spec.budget_ms))
    return int(spec.budget_ms)


_PKG_ROOT = Path(__file__).resolve().parent.parent
_PLUGIN_RELATIVE_PREFIXES: tuple[str, ...] = ("scripts/", "hooks/", "pcp/", "templates/")
_MOD_LOCK = threading.Lock()
_MOD_LOCKS: dict[str, threading.Lock] = {}
_MOD_CACHE: dict[str, Any] = {}
_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen[str]] = set()


def _resolve_plugin_root() -> Path:
    for env_key in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_key, "").strip()
        if env_root:
            candidate = Path(env_root).expanduser().resolve()
            if (candidate / "fractalpus.config.json").is_file() or (candidate / "pcp").is_dir():
                return candidate
    bundled = _PKG_ROOT / "fractalpus" / "_plugin_root"
    if (bundled / "fractalpus.config.json").is_file() and (bundled / "scripts").is_dir():
        return bundled
    if (_PKG_ROOT / "fractalpus.config.json").is_file() and (_PKG_ROOT / "scripts").is_dir():
        return _PKG_ROOT
    legacy_share = Path(sys.prefix) / "share" / "fractalpus"
    if (legacy_share / "fractalpus.config.json").is_file() or (legacy_share / "pcp").is_dir():
        return legacy_share.resolve()
    return _PKG_ROOT


def _resolve_engine_path(repo_root: Path, rel: str) -> Path:
    """Resolve ``rel`` from ``repo_root`` first, falling back to package/plugin root."""
    rel_norm = rel.replace("\\", "/")
    local = repo_root / rel_norm
    if local.exists():
        return local
    if rel_norm.startswith("fractalpus/"):
        pkg_candidate = _PKG_ROOT / rel_norm
        if pkg_candidate.exists():
            return pkg_candidate
    if rel_norm.startswith(_PLUGIN_RELATIVE_PREFIXES) or rel_norm == "fractalpus.config.json":
        plugin_candidate = _resolve_plugin_root() / rel_norm
        if plugin_candidate.exists():
            return plugin_candidate
    return local


def _resolve_repo_root(repo_root: Path | str | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    if (_PKG_ROOT / "fractalpus.config.json").is_file() and (_PKG_ROOT / "hooks").is_dir():
        return _PKG_ROOT
    return _resolve_plugin_root()


def _load_module_from_path(name: str, path: Path) -> Any:
    resolved_path = path.resolve()
    key = str(resolved_path)
    with _MOD_LOCK:
        cached = _MOD_CACHE.get(key)
        if cached is not None:
            return cached
        mod_lock = _MOD_LOCKS.setdefault(key, threading.Lock())
    with mod_lock:
        with _MOD_LOCK:
            cached = _MOD_CACHE.get(key)
            if cached is not None:
                return cached
        existing = sys.modules.get(name)
        if existing is not None:
            existing_file = getattr(existing, "__file__", None)
            if existing_file is not None and Path(existing_file).resolve() == resolved_path:
                with _MOD_LOCK:
                    _MOD_CACHE[key] = existing
                return existing
        mod_key = f"_lp_path_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}"
        existing_alt = sys.modules.get(mod_key)
        if existing_alt is not None:
            existing_alt_file = getattr(existing_alt, "__file__", None)
            if existing_alt_file is not None and Path(existing_alt_file).resolve() == resolved_path:
                with _MOD_LOCK:
                    _MOD_CACHE[key] = existing_alt
                return existing_alt
        spec = importlib.util.spec_from_file_location(mod_key, key)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load module {name} from {path}")
        mod = importlib.util.module_from_spec(spec)
        try:
            sys.modules[mod_key] = mod
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(mod_key, None)
            raise
        with _MOD_LOCK:
            _MOD_CACHE[key] = mod
        return mod


def build_scrubbed_env(
    temp_dir: Path,
    *,
    include_network: bool = False,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a clean subprocess env rooted in ``temp_dir``."""
    env = dict(os.environ)
    if not include_network:
        for key in _SECRET_ENV_KEYS:
            env.pop(key, None)
    ops_dir = temp_dir / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(temp_dir)
    env["USERPROFILE"] = str(temp_dir)
    env["FRACTALPUS_OPS_DIR"] = str(ops_dir)
    env["FRACTALPUS_OPS_RUNTIME_DIR"] = str(ops_dir)
    env["FRACTALPUS_SHIFTS_DIR"] = str(shifts_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Force-terminate a subprocess by exact numeric PID."""
    pid = proc.pid
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=0.15)
    except Exception:
        pass
    if proc.poll() is None and os.name == "nt" and isinstance(pid, int) and pid > 0:
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
                check=False,
                creationflags=_SUBPROCESS_CREATIONFLAGS,
            )
        except Exception:
            pass
        try:
            proc.wait(timeout=0.25)
        except Exception:
            pass


def _track_proc(proc: subprocess.Popen[str]) -> None:
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)


def _untrack_proc(proc: subprocess.Popen[str]) -> None:
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.discard(proc)


def _terminate_active_procs() -> None:
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
        _ACTIVE_PROCS.clear()
    for proc in procs:
        _kill_process_tree(proc)


def run_subprocess_with_timeout(
    cmd: Sequence[str],
    *,
    stdin_text: str = "",
    env: dict[str, str] | None = None,
    cwd: Path | str | None = None,
    timeout_s: float = 0.5,
) -> tuple[bool, int | None, str, str]:
    """Run ``cmd`` with strict timeout and exact-PID teardown on timeout.

    Returns ``(timed_out, returncode, stdout, stderr)``.
    """
    proc = subprocess.Popen(
        list(cmd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        creationflags=_SUBPROCESS_CREATIONFLAGS,
    )
    _track_proc(proc)
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=max(0.05, timeout_s))
        return False, proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        return True, None, "", "process timed out"
    finally:
        _untrack_proc(proc)


_HOOK_WORKER_SCRIPT = r"""
import io, json, os, runpy, sys, time, traceback

_PROTO_IN = sys.stdin
_PROTO_OUT = sys.stdout
_PROTO_ERR = sys.stderr


class _HybridIO(io.StringIO):
    def __init__(self, initial=""):
        super().__init__(initial)
        self.buffer = io.BytesIO(initial.encode("utf-8") if initial else b"")

    def get_combined(self):
        text = self.getvalue()
        raw = self.buffer.getvalue()
        if raw:
            return text + raw.decode("utf-8", errors="replace")
        return text


def _restore_env(snapshot):
    for key in list(os.environ.keys()):
        if key not in snapshot:
            os.environ.pop(key, None)
    for key, val in snapshot.items():
        if os.environ.get(key) != val:
            os.environ[key] = val


def _handle(req):
    t0 = time.perf_counter()
    hook_path = req["hook_path"]
    payload = req.get("payload", {})
    env_updates = req.get("env_updates") or {}
    cwd = req.get("cwd") or os.getcwd()
    stdin_text = payload if isinstance(payload, str) else json.dumps(payload)

    orig_env = dict(os.environ)
    orig_cwd = os.getcwd()
    orig_argv = list(sys.argv)
    orig_sys_path = list(sys.path)
    orig_in, orig_out, orig_err = sys.stdin, sys.stdout, sys.stderr

    in_buf = _HybridIO(stdin_text)
    out_buf = _HybridIO()
    err_buf = _HybridIO()
    rc = 0
    try:
        for k, v in env_updates.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = str(v)
        os.chdir(cwd)
        sys.argv = [hook_path]
        sys.stdin = in_buf
        sys.stdout = out_buf
        sys.stderr = err_buf
        try:
            runpy.run_path(hook_path, run_name="__main__")
        except SystemExit as exc:
            code = exc.code
            if code is None:
                rc = 0
            elif isinstance(code, bool):
                rc = int(code)
            elif isinstance(code, int):
                rc = code
            else:
                err_buf.write(str(code) + "\n")
                rc = 1
        except BaseException:
            traceback.print_exc(file=err_buf)
            rc = 1
    finally:
        sys.stdin = orig_in
        sys.stdout = orig_out
        sys.stderr = orig_err
        sys.argv = orig_argv
        sys.path[:] = orig_sys_path
        try:
            os.chdir(orig_cwd)
        except OSError:
            pass
        _restore_env(orig_env)

    return {
        "rc": rc,
        "stdout": out_buf.get_combined(),
        "stderr": err_buf.get_combined(),
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def _main():
    for raw_line in _PROTO_IN:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if req.get("cmd") == "exit":
                break
            resp = _handle(req)
        except Exception as exc:
            resp = {"rc": 1, "stdout": "", "stderr": f"worker protocol error: {exc}", "duration_ms": 0.0}
        _PROTO_OUT.write(json.dumps(resp) + "\n")
        _PROTO_OUT.flush()


if __name__ == "__main__":
    _main()
"""


class _WarmHookWorker:
    """Single persistent ``python -B -S`` worker executing hooks via ``runpy.run_path``."""

    def __init__(self, base_env: dict[str, str]) -> None:
        self._base_env = dict(base_env)
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_q: queue.Queue[str | None] | None = None
        self._stderr_tail: list[str] = []
        self._lock = threading.Lock()
        self.broken = False

    def _start(self) -> bool:
        self.close()
        self._stderr_tail = []
        try:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-S", "-c", _HOOK_WORKER_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=self._base_env,
                creationflags=_SUBPROCESS_CREATIONFLAGS,
            )
        except OSError:
            self.broken = True
            return False
        _track_proc(proc)
        out_q: queue.Queue[str | None] = queue.Queue()

        def _pump_stdout() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    out_q.put(line)
            except Exception:
                pass
            finally:
                out_q.put(None)

        def _pump_stderr() -> None:
            try:
                assert proc.stderr is not None
                for line in proc.stderr:
                    if len(self._stderr_tail) < 20:
                        self._stderr_tail.append(line.rstrip())
            except Exception:
                pass

        threading.Thread(target=_pump_stdout, daemon=True).start()
        threading.Thread(target=_pump_stderr, daemon=True).start()
        self._proc = proc
        self._stdout_q = out_q
        self.broken = False
        return True

    def run_hook(
        self,
        *,
        hook_path: Path,
        payload: dict[str, Any],
        env_updates: dict[str, str],
        cwd: Path,
        expect_blocked: bool,
        timeout_s: float,
    ) -> tuple[bool, bool, int | None, str, str]:
        """Run one hook in the warm worker.

        Returns ``(protocol_ok, timed_out, rc, stdout, stderr)``.
        If ``protocol_ok`` is False, caller may fall back to ``run_subprocess_with_timeout``.
        """
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                if not self._start():
                    return False, False, None, "", "failed to start warm hook worker"
            assert self._proc is not None and self._stdout_q is not None
            req = json.dumps(
                {
                    "hook_path": str(hook_path),
                    "payload": payload,
                    "env_updates": env_updates,
                    "cwd": str(cwd),
                    "expect_blocked": bool(expect_blocked),
                }
            )
            try:
                assert self._proc.stdin is not None
                self._proc.stdin.write(req + "\n")
                self._proc.stdin.flush()
            except (OSError, ValueError):
                self.close()
                return False, False, None, "", "warm worker stdin write failed"

            try:
                raw_line = self._stdout_q.get(timeout=max(0.05, timeout_s))
            except queue.Empty:
                self.close()
                return True, True, None, "", "warm hook worker timed out"

            if raw_line is None:
                err_hint = "; ".join(self._stderr_tail[-3:])
                self.close()
                return False, False, None, "", f"warm worker exited unexpectedly ({err_hint})"

            try:
                data = json.loads(raw_line)
                if not isinstance(data, dict) or "rc" not in data:
                    self.close()
                    return False, False, None, "", "warm worker returned malformed JSON"
                return (
                    True,
                    False,
                    int(data["rc"]),
                    str(data.get("stdout", "")),
                    str(data.get("stderr", "")),
                )
            except (ValueError, TypeError):
                self.close()
                return False, False, None, "", "warm worker returned invalid JSON"

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._stdout_q = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write('{"cmd":"exit"}\n')
                    proc.stdin.flush()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=0.08)
                except Exception:
                    pass
            if proc.poll() is None:
                _kill_process_tree(proc)
        finally:
            _untrack_proc(proc)


def _make_result(
    spec: ProbeSpec,
    status: str,
    duration_ms: float,
    *,
    failure_code: str = "",
    remediation: str = "",
) -> dict[str, Any]:
    if status not in _HONESTY_SET:
        status = "FAILED"
    eff_budget = effective_budget_ms(spec)
    duration_rounded = round(max(0.0, duration_ms), 2)
    over_budget = bool(duration_rounded > eff_budget)
    budget_ratio = round(duration_rounded / max(1, eff_budget), 3)
    return {
        "id": spec.id,
        "status": status,
        "duration_ms": duration_rounded,
        "elapsed_ms": duration_rounded,
        "budget_ms": int(eff_budget),
        "over_budget": over_budget,
        "budget_ratio": budget_ratio,
        "failure_code": failure_code,
        "remediation": remediation,
    }


def _probe_core_bus_contract(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_bus_contract", _resolve_engine_path(repo_root, "fractalpus/bus_contract.py"))
    contract = mod.OrgPhysicsContract()
    assert contract.validate_tier("L0") is True
    assert contract.validate_tier("L4") is False
    contract.validate_state("PENDING")
    try:
        contract.validate_state("BOGUS_STATE")
        return "FAILED", "BUS_CONTRACT_STATE_NOT_REJECTED", "OrgPhysicsContract.validate_state must reject invalid state."
    except ValueError:
        pass
    bounds = mod.OrgRuntimeBounds()
    bounds.validate()
    return "UNIT_VERIFIED", "", ""


def _probe_core_bus_roundtrip(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    bus_mod = _load_module_from_path("_lp_org_bus", _resolve_engine_path(repo_root, "scripts/org_bus.py"))
    bc_mod = _load_module_from_path("_lp_bus_contract", _resolve_engine_path(repo_root, "fractalpus/bus_contract.py"))
    contract = bc_mod.OrgPhysicsContract()
    if contract.validate_tier("L3") is not True or contract.validate_tier("L4") is not False:
        return "FAILED", "BUS_CONTRACT_TIER_INVALID", "OrgPhysicsContract tier validation failed."
    ops_dir = temp_dir / ".ops"
    bb_dir = str(ops_dir / "blackboard")
    ops_dir.mkdir(parents=True, exist_ok=True)
    post_fn = getattr(bus_mod, "blackboard_post", None)
    read_fn = getattr(bus_mod, "blackboard_read", None)
    supersede_fn = getattr(bus_mod, "blackboard_supersede", None)
    clear_fn = getattr(bus_mod, "blackboard_clear", None)
    if not (callable(post_fn) and callable(read_fn) and callable(clear_fn)):
        return (
            "FAILED",
            "BUS_ROUNDTRIP_API_MISSING",
            "scripts/org_bus.py must expose blackboard_post, blackboard_read, and blackboard_clear.",
        )
    nonce = secrets.token_hex(16)
    scope = f"probe-roundtrip-{nonce[:8]}"
    posted = post_fn(
        scope=scope,
        kind="note",
        message=f"roundtrip_nonce:{nonce}",
        blackboard_dir=bb_dir,
        cwd=temp_dir,
    )
    entry_id = posted.get("id", "") if isinstance(posted, dict) else ""
    if not entry_id:
        return "FAILED", "BUS_ROUNDTRIP_PUBLISH_FAILED", "bus publish did not return a message id."
    rows = read_fn(scope=scope, blackboard_dir=bb_dir, cwd=temp_dir)
    if not isinstance(rows, list) or not any(nonce in str(r.get("message", "")) for r in rows if isinstance(r, dict)):
        return "FAILED", "BUS_ROUNDTRIP_NONCE_MISMATCH", "Published nonce was dropped or mismatched on read-back."
    if callable(supersede_fn):
        supersede_fn(
            scope=scope,
            old_id=entry_id,
            superseded_by=f"ack-{nonce[:8]}",
            blackboard_dir=bb_dir,
            cwd=temp_dir,
        )
    clear_fn(scope=scope, blackboard_dir=bb_dir, cwd=temp_dir)
    remaining = read_fn(scope=scope, blackboard_dir=bb_dir, cwd=temp_dir)
    if remaining:
        return "FAILED", "BUS_ROUNDTRIP_ACK_FAILED", "bus clear/ack did not consume the roundtrip message."
    return "LIVE_VERIFIED", "", ""


def _probe_core_config_loader(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_config_loader", _resolve_engine_path(repo_root, "scripts/config_loader.py"))
    repo_ops = temp_dir / ".ops"
    repo_ops.mkdir(parents=True, exist_ok=True)
    cfg_path = repo_ops / "fractalpus.json"
    cfg_path.write_text(json.dumps({"banned_models": None}), encoding="utf-8")
    merged = mod.load_config(cwd=temp_dir) if hasattr(mod, "load_config") else {}
    if isinstance(merged, dict):
        bans = merged.get("banned_models")
        if bans is None:
            return "FAILED", "CONFIG_NULL_CLEARED_BANS", "banned_models: null must not clear inherited bans."
    return "UNIT_VERIFIED", "", ""


def _probe_core_capability_discovery(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_cap_disc", _resolve_engine_path(repo_root, "fractalpus/capability_discovery.py"))
    fn = getattr(mod, "build_action_time_capability_index", None)
    if fn is None:
        return "UNAVAILABLE", "CAPABILITY_INDEX_MISSING", "build_action_time_capability_index not found."
    ops_dir = temp_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    try:
        idx = fn(temp_dir)
    except TypeError:
        idx = fn()
    if idx is None:
        return "FAILED", "CAPABILITY_INDEX_NONE", "build_action_time_capability_index returned None."
    return "UNIT_VERIFIED", "", ""


def _probe_organ_runtime_activation(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    _ = temp_dir, env, timeout_s
    try:
        from fractalpus import organ_activation_audit  # type: ignore[import-not-found]
    except ImportError:
        return (
            "UNAVAILABLE",
            "ORGAN_ACTIVATION_UNAVAILABLE",
            "fractalpus/organ_activation_audit.py is not yet installed or importable.",
        )
    fn = getattr(organ_activation_audit, "run_organ_activation_audit", None)
    if fn is None:
        return (
            "UNAVAILABLE",
            "ORGAN_ACTIVATION_ENTRYPOINT_MISSING",
            "run_organ_activation_audit entrypoint not found in fractalpus.organ_activation_audit.",
        )
    get_registry = getattr(organ_activation_audit, "get_organ_probe_registry", None)
    organ_ids: list[str] | None = None
    if callable(get_registry):
        organ_ids = [
            str(rec["id"])
            for rec in get_registry()
            if isinstance(rec, dict) and rec.get("id") and rec.get("id") != "subpackage_wiring_coverage"
        ]
    if organ_ids:
        report = fn(
            repo_root=repo_root,
            include_downstream_init=False,
            organ_ids=organ_ids,
            strict_wiring=True,
        )
    else:
        report = fn(
            repo_root=repo_root,
            include_downstream_init=False,
            strict_wiring=True,
        )
    if not isinstance(report, dict):
        return (
            "FAILED",
            "ORGAN_ACTIVATION_FAILED",
            "run_organ_activation_audit returned a non-dict report.",
        )
    failing_verdicts = getattr(
        organ_activation_audit,
        "FAILING_VERDICTS",
        frozenset({"SHADOW_ONLY", "FLAG_GATED", "BYPASSED", "HALF_WIRED"}),
    )
    failing_organs: list[str] = [
        str(oid) for oid in (report.get("failing_organs") or []) if oid
    ]
    for org in report.get("organs") or []:
        if isinstance(org, dict) and org.get("verdict") in failing_verdicts:
            oid = str(org.get("id") or "")
            if oid and oid not in failing_organs:
                failing_organs.append(oid)
    if failing_organs or not report.get("ok", False):
        failing_label = ", ".join(failing_organs) if failing_organs else "unknown"
        return (
            "FAILED",
            "ORGAN_ACTIVATION_FAILED",
            f"Failing organ runtime activation: {failing_label}. Run `python -m fractalpus.organ_activation_audit`.",
        )
    return "LIVE_VERIFIED", "", ""


def _inspect_octopus_mesh_wiring() -> dict[str, Any]:
    """Distinguish declared tools from handlers active in this process."""
    from fractalpus.mcp_server.octopus_mesh_tools import OCTOPUS_MESH_TOOL_SPECS
    from fractalpus.mcp_server.tools import get_tool

    missing = [s.name for s in OCTOPUS_MESH_TOOL_SPECS if get_tool(s.name) is not s]
    return {
        "mcp_tool_count": len(OCTOPUS_MESH_TOOL_SPECS) - len(missing),
        "missing_tools": missing,
    }


def _probe_octopus_mesh_wiring(
    repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float
) -> tuple[str, str, str]:
    """Exercise the opted-in registry without registering tools or writing to the caller's repo."""
    from fractalpus.mcp_server.tools import call_tool

    wiring = _inspect_octopus_mesh_wiring()
    if not wiring["mcp_tool_count"]:
        return "PRESENT_ONLY", "OCTOPUS_NOT_REGISTERED", "Opt in with register_octopus_mesh_tools()."
    if wiring["missing_tools"]:
        return "FAILED", "OCTOPUS_PARTIAL_REGISTRATION", ", ".join(wiring["missing_tools"])
    delta = {"status": "in_review"}
    result = call_tool(
        "octopus_wire_dispatch",
        {"msg_type": "STATUS_UPDATE", "entity_id": "issue:42", "state_delta": delta},
        repo_root=temp_dir,
    )
    decoded = result.get("decoded") or {}
    if not result.get("ok") or decoded.get("payload", {}).get("state") != delta:
        return "FAILED", "OCTOPUS_WIRING_FAILED", "Wire dispatch failed to preserve state."
    return "LIVE_VERIFIED", "", ""


def _probe_jev_adapter_offline(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_jev_adapter", _resolve_engine_path(repo_root, "scripts/jev_adapter.py"))
    d1 = mod.compute_state_digest({"a": 1, "b": 2})
    d2 = mod.compute_state_digest({"b": 2, "a": 1})
    assert d1 == d2
    raw = mod.validate_request_payload({"model": mod.DEFAULT_MODEL, "state": {"ok": True}, "questions": [{"id": "q1", "kind": "bool", "prompt": "ok?"}]})
    assert isinstance(raw, bytes) and len(raw) > 0
    resp = mod.validate_response_payload({"model": mod.DEFAULT_MODEL, "answers": {"q1": True}})
    assert isinstance(resp, dict)
    return "UNIT_VERIFIED", "", ""


def _probe_jev_gates_offline(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_jev_gates", _resolve_engine_path(repo_root, "scripts/jev_gates.py"))
    ledger = temp_dir / ".ops" / "routing_ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    res = mod.evaluate_pr_gate(
        files=["README.md"],
        diff_text="+docs update\n",
        issue_contract="probe check",
        live=False,
        ledger_path=ledger,
    )
    assert isinstance(res, dict)
    return "LIVE_VERIFIED", "", ""


def _probe_jev_tile_search(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_jev_tile_search", _resolve_engine_path(repo_root, "scripts/jev_tile_search.py"))
    log_path = temp_dir / "haystack.log"
    lines = [f"INFO line {i}: normal operation ok\n" for i in range(450)]
    lines.insert(225, "ERROR NEEDLE_TOKEN_42: synthetic fault detected\n")
    text = "".join(lines)
    log_path.write_text(text, encoding="utf-8")
    res = mod.search_haystack(
        text,
        "NEEDLE_TOKEN_42",
        path=str(log_path),
        live=False,
    )
    assert res is not None
    return "UNIT_VERIFIED", "", ""


def _probe_memory_graveyard_recall(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_graveyard_recall", _resolve_engine_path(repo_root, "scripts/graveyard_graph.py"))
    ops_dir = temp_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    gy = ops_dir / "graveyard.jsonl"
    ok = mod.seed_graveyard_entry(
        {
            "id": "scar-probe-1",
            "title": "probe timeout scar",
            "hypothesis": "unbounded wait stalls",
            "falsifying_receipt": "pytest exit 1",
            "tags": ["probe", "timeout"],
            "trust_tier": "receipt_verified",
        },
        path=gy,
        repo_root=temp_dir,
    )
    assert ok is True
    out = mod.query_graveyard_recall(temp_dir, keywords=["probe"], graveyard_path=gy)
    rendered = mod.render_graveyard_recall(out)
    assert "scar-probe-1" in rendered
    return "LIVE_VERIFIED", "", ""


def _probe_memory_graveyard_graph(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_graveyard_graph", _resolve_engine_path(repo_root, "scripts/graveyard_graph.py"))
    bb_dir = str(temp_dir / ".ops" / "blackboard")
    posted = mod.blackboard_post(
        scope="probe-scope",
        kind="note",
        message="probe entry",
        blackboard_dir=bb_dir,
        cwd=temp_dir,
    )
    old_id = posted.get("id", "")
    assert old_id
    rows = mod.blackboard_read(scope="probe-scope", blackboard_dir=bb_dir, cwd=temp_dir)
    assert len(rows) >= 1
    mod.blackboard_supersede(
        scope="probe-scope",
        old_id=old_id,
        superseded_by="probe-new-id",
        blackboard_dir=bb_dir,
        cwd=temp_dir,
    )
    mod.blackboard_clear(scope="probe-scope", blackboard_dir=bb_dir, cwd=temp_dir)
    return "LIVE_VERIFIED", "", ""


def _probe_memory_prior_art_consult(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_prior_art", _resolve_engine_path(repo_root, "scripts/graveyard_graph.py"))
    ops_dir = temp_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    gy = ops_dir / "graveyard.jsonl"
    gy.write_text(
        json.dumps({"id": "scar-pa-1", "hypothesis": "retry_token_probe", "trust_tier": "receipt_verified"}) + "\n",
        encoding="utf-8",
    )
    report = mod.consult_prior_art(
        ["retry_token_probe"],
        repo_root=temp_dir,
        graveyard_path=gy,
        include_gh=False,
    )
    assert isinstance(report, dict)
    assert len(report.get("graveyard_matches", report.get("matches", []))) >= 1
    return "LIVE_VERIFIED", "", ""


def _probe_ops_org_vitals(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_org_vitals", _resolve_engine_path(repo_root, "scripts/org_vitals.py"))
    ops_dir = temp_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    mod.record_eligible_event("evt-probe-1", ops_dir=ops_dir)
    mod.record_witnessed_event("evt-probe-1", ops_dir=ops_dir)
    reconciled = mod.reconcile_observer_events(ops_dir=ops_dir)
    assert isinstance(reconciled, dict)
    return "LIVE_VERIFIED", "", ""


def _probe_ops_pcp_engine(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    mod = _load_module_from_path("_lp_pcp_engine", _resolve_engine_path(repo_root, "scripts/pcp_engine.py"))
    plugin_root = (
        repo_root
        if (repo_root / "pcp").is_dir() and (repo_root / "fractalpus.config.json").is_file()
        else _resolve_plugin_root()
    )
    card = {
        "slot": "l3-probes",
        "level": "l3",
        "role": "builder",
        "title": "Synthetic PCP Probe",
        "brief": "Verify PCP rendering without unresolved placeholders.",
    }
    res = mod.render_pcp(card=card, plugin_root=plugin_root, workspace_root=temp_dir)
    text = str(res.get("prompt", res.get("rendered", res.get("text", ""))))
    if "{{" in text and "}}" in text:
        return "FAILED", "PCP_UNRESOLVED_PLACEHOLDER", "Rendered PCP contains unresolved {{...}} placeholders."
    return "UNIT_VERIFIED", "", ""


def _resolve_pre_pr_verify_manifest(repo_root: Path) -> Path | None:
    rel = Path(".ops") / "smartscripts" / "pre-pr-verify" / "v1.manifest.json"
    for base in (repo_root, _resolve_plugin_root(), _PKG_ROOT):
        candidate = base / rel
        if candidate.is_file():
            return candidate
    return None


def _sha256_matches_with_lf(path: Path, expected_sha: str) -> bool:
    expected = expected_sha.strip().lower()
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest().lower() == expected:
        return True
    normalized = raw.replace(b"\r\n", b"\n")
    return hashlib.sha256(normalized).hexdigest().lower() == expected


def _probe_smartscript_pre_pr_verify(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    manifest = _resolve_pre_pr_verify_manifest(repo_root)
    if manifest is None:
        try:
            import fractalpus.smartscripts.fleet_ops as fleet_ops
        except ImportError:
            fleet_path = _resolve_engine_path(repo_root, "fractalpus/smartscripts/fleet_ops.py")
            if not fleet_path.is_file():
                return (
                    "UNAVAILABLE",
                    "SMARTSCRIPT_MANIFEST_MISSING",
                    "Bundle .ops/smartscripts/pre-pr-verify/v1.manifest.json to enable live pre-pr verification.",
                )
            fleet_ops = _load_module_from_path("_lp_fleet_ops", fleet_path)
        _m, manifest, _script_path = fleet_ops.materialize_fleet_skill(
            "pre-pr-verify",
            temp_dir / ".ops" / "smartscripts",
        )
    if manifest is None or not manifest.is_file():
        return (
            "UNAVAILABLE",
            "SMARTSCRIPT_MANIFEST_MISSING",
            "Bundle .ops/smartscripts/pre-pr-verify/v1.manifest.json to enable live pre-pr verification.",
        )
    data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        return (
            "FAILED",
            "SMARTSCRIPT_MANIFEST_INVALID",
            "Ensure .ops/smartscripts/pre-pr-verify/v1.manifest.json is a JSON object.",
        )
    expected_sha = str(data.get("script_sha256") or data.get("sha256") or "").strip()
    entry_rel = str(data.get("entrypoint") or data.get("script_filename") or "").strip()
    if not expected_sha or not entry_rel:
        return (
            "FAILED",
            "SMARTSCRIPT_MANIFEST_INVALID",
            "Manifest must include non-empty script_sha256/sha256 and entrypoint/script_filename.",
        )
    entry_path = (manifest.parent / entry_rel).resolve()
    if not entry_path.is_file():
        return (
            "FAILED",
            "SMARTSCRIPT_ENTRYPOINT_MISSING",
            f"SmartScript entrypoint missing on disk: {entry_rel}.",
        )
    if not _sha256_matches_with_lf(entry_path, expected_sha):
        return (
            "FAILED",
            "SMARTSCRIPT_SHA_MISMATCH",
            "Regenerate .ops/smartscripts/pre-pr-verify/v1.manifest.json SHA-256.",
        )
    timed_out, rc, stdout, stderr = run_subprocess_with_timeout(
        [sys.executable, "-B", "-S", str(entry_path), "--help"],
        env=env,
        cwd=temp_dir,
        timeout_s=min(max(0.2, timeout_s), 1.5),
    )
    if timed_out:
        return (
            "TIMED_OUT",
            "SMARTSCRIPT_EXEC_TIMEOUT",
            f"SmartScript entrypoint {entry_rel} --help timed out.",
        )
    if rc != 0 or not (stdout.strip() or stderr.strip()):
        return (
            "FAILED",
            "SMARTSCRIPT_EXEC_FAILED",
            f"SmartScript entrypoint {entry_rel} --help exited {rc} without output.",
        )
    return "LIVE_VERIFIED", "", ""


def _probe_canary_live_contract(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    _ = temp_dir, env
    if live_contract_canaries is None:
        return (
            "UNAVAILABLE",
            "CANARY_LIVE_CONTRACT_UNAVAILABLE",
            "fractalpus/crucibles/live_contract_canaries.py is not yet installed or importable.",
        )
    fn = getattr(live_contract_canaries, "run_live_contract_canaries", None)
    if not callable(fn):
        return (
            "FAILED",
            "CANARY_LIVE_CONTRACT_ENTRYPOINT_MISSING",
            "run_live_contract_canaries not found in fractalpus.crucibles.live_contract_canaries.",
        )
    report = fn(repo_root=repo_root, timeout_s=min(timeout_s, 1.5), include_cli=False)
    if not isinstance(report, dict):
        return (
            "FAILED",
            "CANARY_LIVE_CONTRACT_FAILED",
            "run_live_contract_canaries returned a non-dict report.",
        )
    if not report.get("ok", False):
        detail = str(report.get("summary") or report.get("failures") or "canary failed")
        return "FAILED", "CANARY_LIVE_CONTRACT_FAILED", detail
    return "LIVE_VERIFIED", "", ""


def _probe_canary_win32_popup(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    _ = temp_dir, env
    if win32_popup_canary is None:
        return (
            "UNAVAILABLE",
            "CANARY_WIN32_POPUP_UNAVAILABLE",
            "fractalpus/crucibles/win32_popup_canary.py is not yet installed or importable.",
        )
    fn = getattr(win32_popup_canary, "run_win32_popup_canary", None)
    if not callable(fn):
        return (
            "FAILED",
            "CANARY_WIN32_POPUP_ENTRYPOINT_MISSING",
            "run_win32_popup_canary not found in fractalpus.crucibles.win32_popup_canary.",
        )
    report = fn(
        repo_root=repo_root,
        duration_s=min(0.25, max(0.05, timeout_s * 0.25)),
        run_workload=False,
    )
    if not isinstance(report, dict):
        return (
            "FAILED",
            "CANARY_WIN32_POPUP_FAILED",
            "run_win32_popup_canary returned a non-dict report.",
        )
    if not report.get("ok", False):
        detail = str(report.get("summary") or report.get("failures") or "popup canary failed")
        return "FAILED", "CANARY_WIN32_POPUP_FAILED", detail
    return "LIVE_VERIFIED", "", ""


def _run_hook_probe(
    repo_root: Path,
    temp_dir: Path,
    env: dict[str, str],
    timeout_s: float,
    hook_name: str,
    payload: dict[str, Any],
    *,
    expect_blocked: bool = False,
    hook_worker: _WarmHookWorker | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    hook_path = _resolve_engine_path(repo_root, f"hooks/{hook_name}")
    if not hook_path.is_file():
        return "UNAVAILABLE", "HOOK_MISSING", f"Missing hooks/{hook_name}"

    timed_out = False
    rc: int | None = None
    stdout = ""
    stderr = ""
    used_warm = False

    if hook_worker is not None:
        env_updates: dict[str, str] = {
            "HOME": str(temp_dir),
            "USERPROFILE": str(temp_dir),
            "FRACTALPUS_OPS_DIR": env.get("FRACTALPUS_OPS_DIR", str(temp_dir / ".ops")),
            "FRACTALPUS_OPS_RUNTIME_DIR": env.get("FRACTALPUS_OPS_RUNTIME_DIR", str(temp_dir / ".ops")),
            "FRACTALPUS_SHIFTS_DIR": env.get("FRACTALPUS_SHIFTS_DIR", str(temp_dir / ".ops" / "shifts")),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if extra_env:
            env_updates.update(extra_env)
        proto_ok, w_timed_out, w_rc, w_stdout, w_stderr = hook_worker.run_hook(
            hook_path=hook_path,
            payload=payload,
            env_updates=env_updates,
            cwd=temp_dir,
            expect_blocked=expect_blocked,
            timeout_s=timeout_s,
        )
        if proto_ok:
            used_warm = True
            timed_out, rc, stdout, stderr = w_timed_out, w_rc, w_stdout, w_stderr

    if not used_warm:
        timed_out, rc, stdout, stderr = run_subprocess_with_timeout(
            [sys.executable, "-B", "-S", str(hook_path)],
            stdin_text=json.dumps(payload),
            env=env,
            cwd=temp_dir,
            timeout_s=timeout_s,
        )

    if timed_out:
        return "TIMED_OUT", "HOOK_TIMEOUT", f"hooks/{hook_name} exceeded timeout ({timeout_s:.2f}s)."
    if expect_blocked:
        combined = f"{stdout}\n{stderr}".lower()
        blocked = (rc != 0) or ("block" in combined) or ("deny" in combined)
        if not blocked:
            return "FAILED", "HOOK_DID_NOT_BLOCK", f"hooks/{hook_name} did not block prohibited input (exit {rc})."
        return "LIVE_VERIFIED", "", ""
    if rc != 0:
        return "FAILED", f"HOOK_EXIT_{rc}", f"hooks/{hook_name} exited with code {rc}."
    return "LIVE_VERIFIED", "", ""


def _make_hook_fn(
    hook_name: str,
    payload_factory: Callable[[Path], dict[str, Any]],
    *,
    expect_blocked: bool = False,
    extra_env: dict[str, str] | None = None,
) -> Callable[..., tuple[str, str, str]]:
    def _runner(
        repo_root: Path,
        temp_dir: Path,
        env: dict[str, str],
        timeout_s: float,
        *,
        hook_worker: _WarmHookWorker | None = None,
    ) -> tuple[str, str, str]:
        hook_env = dict(env)
        if extra_env:
            hook_env.update(extra_env)
        return _run_hook_probe(
            repo_root,
            temp_dir,
            hook_env,
            timeout_s,
            hook_name,
            payload_factory(temp_dir),
            expect_blocked=expect_blocked,
            hook_worker=hook_worker,
            extra_env=extra_env,
        )

    _runner._is_hook_probe = True  # type: ignore[attr-defined]
    return _runner


def _probe_network_jev_api(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    api_key = env.get("JEV_API_KEY", "").strip() or env.get("TYPESAFE_API_KEY", "").strip()
    if not api_key:
        return "UNAVAILABLE", "JEV_API_KEY_MISSING", "Set JEV_API_KEY to enable live Jev API reachability probe."
    base_url = env.get("JEV_API_BASE_URL", "https://api.typesafe.ai").rstrip("/")
    req = urllib.request.Request(
        base_url,
        method="HEAD",
        headers={"User-Agent": "fractalpus-live-probe/1.0"},
    )
    t_lim = max(0.2, min(1.8, timeout_s))
    try:
        with urllib.request.urlopen(req, timeout=t_lim):
            return "LIVE_VERIFIED", "", ""
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return "FAILED", f"JEV_API_HTTP_{exc.code}", f"Jev API returned HTTP {exc.code} (check key/permissions)."
        if 400 <= exc.code < 500:
            return "LIVE_VERIFIED", "", ""
        return "FAILED", f"JEV_API_HTTP_{exc.code}", f"Jev API returned HTTP {exc.code}."
    except (TimeoutError, socket.timeout):
        return "TIMED_OUT", "JEV_API_TIMEOUT", f"Jev API timed out after {t_lim:.2f}s."
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
            return "TIMED_OUT", "JEV_API_TIMEOUT", f"Jev API timed out after {t_lim:.2f}s."
        return "UNAVAILABLE", "JEV_API_UNREACHABLE", f"Jev API unreachable ({type(exc.reason).__name__})."
    except OSError as exc:
        return "UNAVAILABLE", "JEV_API_UNREACHABLE", f"Jev API unreachable ({type(exc).__name__})."


def _probe_network_openrouter_api(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    api_key = env.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return "UNAVAILABLE", "OPENROUTER_API_KEY_MISSING", "Set OPENROUTER_API_KEY to enable live OpenRouter API reachability probe."
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/models",
        method="GET",
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "fractalpus-live-probe/1.0",
        },
    )
    t_lim = max(0.2, min(1.8, timeout_s))
    try:
        with urllib.request.urlopen(req, timeout=t_lim) as resp:
            if 200 <= resp.status < 300:
                return "LIVE_VERIFIED", "", ""
            return "FAILED", f"OPENROUTER_HTTP_{resp.status}", f"OpenRouter API returned HTTP {resp.status}."
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return "FAILED", f"OPENROUTER_HTTP_{exc.code}", f"OpenRouter API returned HTTP {exc.code} (check key/permissions)."
        return "FAILED", f"OPENROUTER_HTTP_{exc.code}", f"OpenRouter API returned HTTP {exc.code}."
    except (TimeoutError, socket.timeout):
        return "TIMED_OUT", "OPENROUTER_TIMEOUT", f"OpenRouter API timed out after {t_lim:.2f}s."
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
            return "TIMED_OUT", "OPENROUTER_TIMEOUT", f"OpenRouter API timed out after {t_lim:.2f}s."
        return "UNAVAILABLE", "OPENROUTER_UNREACHABLE", f"OpenRouter API unreachable ({type(exc.reason).__name__})."
    except OSError as exc:
        return "UNAVAILABLE", "OPENROUTER_UNREACHABLE", f"OpenRouter API unreachable ({type(exc).__name__})."


def _probe_network_blood_toolchain(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    blood_bin = shutil.which("blood")
    if not blood_bin:
        return "UNAVAILABLE", "BLOOD_TOOLCHAIN_MISSING", "Install the Blood toolchain or ensure 'blood' is on PATH."
    t_lim = max(0.2, min(1.8, timeout_s))
    timed_out, rc, _stdout, _stderr = run_subprocess_with_timeout(
        [blood_bin, "--version"],
        env=env,
        cwd=temp_dir,
        timeout_s=t_lim,
    )
    if timed_out:
        return "TIMED_OUT", "BLOOD_TOOLCHAIN_TIMEOUT", f"blood --version timed out after {t_lim:.2f}s."
    if rc == 0:
        return "LIVE_VERIFIED", "", ""
    return "FAILED", f"BLOOD_EXIT_{rc}", f"blood --version exited with code {rc}."


def _probe_network_github_api(repo_root: Path, temp_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[str, str, str]:
    headers = {"User-Agent": "fractalpus-live-probe/1.0"}
    req = urllib.request.Request("https://api.github.com/zen", method="GET", headers=headers)
    t_lim = max(0.2, min(1.8, timeout_s))
    try:
        with urllib.request.urlopen(req, timeout=t_lim) as resp:
            if 200 <= resp.status < 300:
                return "LIVE_VERIFIED", "", ""
            return "FAILED", f"GITHUB_API_HTTP_{resp.status}", f"GitHub API returned HTTP {resp.status}."
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return "FAILED", f"GITHUB_API_HTTP_{exc.code}", f"GitHub API returned HTTP {exc.code}."
        return "FAILED", f"GITHUB_API_HTTP_{exc.code}", f"GitHub API returned HTTP {exc.code}."
    except (TimeoutError, socket.timeout):
        return "TIMED_OUT", "GITHUB_API_TIMEOUT", f"GitHub API timed out after {t_lim:.2f}s."
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
            return "TIMED_OUT", "GITHUB_API_TIMEOUT", f"GitHub API timed out after {t_lim:.2f}s."
        return "UNAVAILABLE", "GITHUB_API_UNREACHABLE", f"GitHub API unreachable ({type(exc.reason).__name__})."
    except OSError as exc:
        return "UNAVAILABLE", "GITHUB_API_UNREACHABLE", f"GitHub API unreachable ({type(exc).__name__})."


_PROBE_RUNNERS: dict[str, Callable[[Path, Path, dict[str, str], float], tuple[str, str, str]]] = {
    "core.bus_contract": _probe_core_bus_contract,
    "core.bus_roundtrip": _probe_core_bus_roundtrip,
    "core.config_loader": _probe_core_config_loader,
    "core.capability_discovery": _probe_core_capability_discovery,
    "jev.adapter_offline": _probe_jev_adapter_offline,
    "jev.gates_offline": _probe_jev_gates_offline,
    "jev.tile_search": _probe_jev_tile_search,
    "memory.graveyard_recall": _probe_memory_graveyard_recall,
    "memory.graveyard_graph": _probe_memory_graveyard_graph,
    "memory.prior_art_consult": _probe_memory_prior_art_consult,
    "ops.org_vitals": _probe_ops_org_vitals,
    "ops.pcp_engine": _probe_ops_pcp_engine,
    "smartscript.pre_pr_verify": _probe_smartscript_pre_pr_verify,
    "hook.session_start": _make_hook_fn(
        "session_start.py",
        lambda d: {"hook_event_name": "SessionStart", "cwd": str(d)},
    ),
    "hook.universal_safety": _make_hook_fn(
        "guard_universal_safety.py",
        lambda d: {
            "hook_event_name": "PreToolUse",
            "tool_name": "run_command",
            "tool_input": {"command": "git push " + "--force" + " origin main"},
            "cwd": str(d),
        },
        expect_blocked=True,
    ),
    "hook.pcp_recovery": _make_hook_fn(
        "pcp_recovery_hook.py",
        lambda d: {"hook_event_name": "PreInvocation", "cwd": str(d)},
    ),
    "hook.shift_staleness": _make_hook_fn(
        "shift_staleness_guard.py",
        lambda d: {
            "hook_event_name": "PreInvocation",
            "turn": 0,
            "artifactDirectoryPath": str(d / "artifacts"),
            "cwd": str(d),
        },
    ),
    "hook.topology_guard": _make_hook_fn(
        "fractal_topology_guard.py",
        lambda d: {
            "hook_event_name": "PreToolUse",
            "tool_name": "run_command",
            "tool_input": {
                "command": "fractalpus bus launch-one " + "--level " + "L" + "4" + " --role builder",
            },
            "cwd": str(d),
        },
        expect_blocked=True,
    ),
    "hook.post_tool_use": _make_hook_fn(
        "post_tool_use.py",
        lambda d: {
            "hook_event_name": "PostToolUse",
            "tool_name": "read_file",
            "tool_input": {"Path": str(d / "README.md")},
            "tool_response": {"output": "ok"},
            "cwd": str(d),
        },
    ),
    "hook.symbol_guard": _make_hook_fn(
        "symbol_guard_hook.py",
        lambda d: {
            "hook_event_name": "PreToolUse",
            "tool_name": "edit_file",
            "tool_input": {"Path": str(d / "notes.md"), "Target": "a", "Replacement": "b"},
            "cwd": str(d),
        },
    ),
    "hook.dogfood_telemetry": _make_hook_fn(
        "dogfood_telemetry_hook.py",
        lambda d: {
            "hook_event_name": "PostToolUse",
            "tool_name": "edit_file",
            "tool_input": {
                "Path": str(d / "sample.py"),
                "Replacement": 'api_key = "' + "sk-" + 'fake0123456789abcdef0123"',
            },
            "cwd": str(d),
        },
    ),
    "hook.spool_filter": _make_hook_fn(
        "tool_output_spooled_filter.py",
        lambda d: {
            "hook_event_name": "PostToolUse",
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "echo probe"},
            "tool_response": {"output": "X" * 17000},
            "cwd": str(d),
        },
    ),
    "organ.runtime_activation": _probe_organ_runtime_activation,
    "octopus.mesh_wiring": _probe_octopus_mesh_wiring,
    "canary.live_contract": _probe_canary_live_contract,
    "canary.win32_popup": _probe_canary_win32_popup,
    "network.jev_api": _probe_network_jev_api,
    "network.openrouter_api": _probe_network_openrouter_api,
    "network.blood_toolchain": _probe_network_blood_toolchain,
    "network.github_api": _probe_network_github_api,
}


def _execute_single_probe(
    spec: ProbeSpec,
    *,
    repo_root: Path,
    include_network: bool,
    skip_live: bool,
    deadline_mono: float,
    hook_worker: _WarmHookWorker | None = None,
    wall_start_mono: float | None = None,
) -> dict[str, Any]:
    start = time.perf_counter()
    if skip_live:
        if spec.id == "smartscript.pre_pr_verify":
            present = (
                _resolve_pre_pr_verify_manifest(repo_root) is not None
                or _resolve_engine_path(repo_root, "fractalpus/smartscripts/fleet_ops.py").is_file()
            )
        elif spec.id in _NETWORK_PROBE_MAP:
            present = False
        else:
            present = _resolve_engine_path(repo_root, spec.target).exists()
        status = "PRESENT_ONLY" if present else "UNAVAILABLE"
        return _make_result(
            spec,
            status,
            (time.perf_counter() - start) * 1000.0,
            failure_code="" if status == "PRESENT_ONLY" else "TARGET_MISSING",
            remediation="" if status == "PRESENT_ONLY" else spec.remediation,
        )

    remaining_s = deadline_mono - time.monotonic()
    if remaining_s <= 0.02:
        elapsed_ms = (
            (time.monotonic() - wall_start_mono) * 1000.0
            if wall_start_mono is not None
            else (time.perf_counter() - start) * 1000.0
        )
        return _make_result(
            spec,
            "TIMED_OUT",
            elapsed_ms,
            failure_code="GLOBAL_BUDGET_EXHAUSTED",
            remediation=spec.remediation,
        )

    runner = _PROBE_RUNNERS.get(spec.id)
    if runner is None:
        return _make_result(
            spec,
            "UNAVAILABLE",
            (time.perf_counter() - start) * 1000.0,
            failure_code="PROBE_NOT_IMPLEMENTED",
            remediation=spec.remediation,
        )

    try:
        with tempfile.TemporaryDirectory(prefix="fp_probe_", ignore_cleanup_errors=True) as td:
            temp_dir = Path(td)
            env = build_scrubbed_env(temp_dir, include_network=include_network)
            if getattr(runner, "_is_hook_probe", False) and hook_worker is not None:
                status, fail_code, remediation = runner(
                    repo_root,
                    temp_dir,
                    env,
                    max(0.05, remaining_s),
                    hook_worker=hook_worker,
                )
            else:
                status, fail_code, remediation = runner(
                    repo_root,
                    temp_dir,
                    env,
                    max(0.05, remaining_s),
                )
    except Exception as exc:
        status = "FAILED"
        fail_code = spec.failure_code
        remediation = f"{spec.remediation} ({type(exc).__name__}: {exc})"

    duration_ms = (time.perf_counter() - start) * 1000.0
    return _make_result(
        spec,
        status,
        duration_ms,
        failure_code=fail_code,
        remediation=remediation,
    )


def run_live_probes(
    *,
    repo_root: Path | str | None = None,
    include_network: bool = False,
    skip_live: bool = False,
    probe_ids: Sequence[str] | None = None,
    max_workers: int | None = None,
    global_budget_ms: int = DEFAULT_GLOBAL_BUDGET_MS,
    command_name: str = COMMAND_NAME,
) -> dict[str, Any]:
    """Execute the configured live probes in isolated temp directories."""
    resolved_root = _resolve_repo_root(repo_root)
    if probe_ids is not None:
        selected: list[ProbeSpec] = []
        for pid in probe_ids:
            if pid not in _ALL_PROBE_MAP:
                raise ValueError(f"Unknown probe id: {pid!r}")
            selected.append(_ALL_PROBE_MAP[pid])
    else:
        selected = list(PROBE_SPECS)
        if include_network:
            selected.extend(NETWORK_PROBE_SPECS)

    wall_start = time.monotonic()
    effective_global_budget_ms = int(global_budget_ms)
    kill_headroom_s = 0.12 if effective_global_budget_ms >= 300 else 0.0
    if effective_global_budget_ms >= DEFAULT_GLOBAL_BUDGET_MS:
        execution_ceiling_s = max(effective_global_budget_ms / 1000.0, 8.0)
    else:
        execution_ceiling_s = max(1, effective_global_budget_ms) / 1000.0
    deadline_mono = wall_start + max(0.05, execution_ceiling_s - kill_headroom_s)
    net_deadline_mono = max(deadline_mono, wall_start + 1.9) if include_network else deadline_mono
    results_by_id: dict[str, dict[str, Any]] = {}

    hook_specs: list[ProbeSpec] = [s for s in selected if s.id.startswith("hook.")]
    other_specs: list[ProbeSpec] = [s for s in selected if not s.id.startswith("hook.")]

    # LPT-first dispatch ordering so slowest non-hook probes start immediately.
    _lpt_rank = {
        "organ.runtime_activation": 0,
        "core.bus_roundtrip": 1,
        "network.jev_api": 2,
        "network.openrouter_api": 3,
        "network.github_api": 4,
        "network.blood_toolchain": 5,
    }
    other_specs.sort(key=lambda s: (_lpt_rank.get(s.id, 100), -s.budget_ms))

    result_q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
    cancel_event = threading.Event()
    hook_worker: _WarmHookWorker | None = None
    threads: list[threading.Thread] = []

    def _run_one(spec: ProbeSpec) -> None:
        t0 = time.perf_counter()
        try:
            dline = net_deadline_mono if spec.id in _NETWORK_PROBE_MAP else deadline_mono
            res = _execute_single_probe(
                spec,
                repo_root=resolved_root,
                include_network=include_network,
                skip_live=skip_live,
                deadline_mono=dline,
            )
        except Exception as exc:
            res = _make_result(
                spec,
                "FAILED",
                (time.perf_counter() - t0) * 1000.0,
                failure_code=spec.failure_code,
                remediation=f"{spec.remediation} ({type(exc).__name__})",
            )
        result_q.put((spec.id, res))

    def _run_hooks_batch(specs: list[ProbeSpec]) -> None:
        nonlocal hook_worker
        try:
            if not skip_live:
                with tempfile.TemporaryDirectory(prefix="fp_hook_base_", ignore_cleanup_errors=True) as base_td:
                    base_env = build_scrubbed_env(Path(base_td), include_network=include_network)
                    hook_worker = _WarmHookWorker(base_env)
                    for spec in specs:
                        if cancel_event.is_set():
                            result_q.put((
                                spec.id,
                                _make_result(
                                    spec,
                                    "TIMED_OUT",
                                    (time.monotonic() - wall_start) * 1000.0,
                                    failure_code="GLOBAL_BUDGET_EXHAUSTED",
                                    remediation=spec.remediation,
                                ),
                            ))
                            continue
                        res = _execute_single_probe(
                            spec,
                            repo_root=resolved_root,
                            include_network=include_network,
                            skip_live=skip_live,
                            deadline_mono=deadline_mono,
                            hook_worker=hook_worker,
                            wall_start_mono=wall_start,
                        )
                        result_q.put((spec.id, res))
            else:
                for spec in specs:
                    res = _execute_single_probe(
                        spec,
                        repo_root=resolved_root,
                        include_network=include_network,
                        skip_live=skip_live,
                        deadline_mono=deadline_mono,
                    )
                    result_q.put((spec.id, res))
        finally:
            if hook_worker is not None:
                hook_worker.close()

    # Launch daemon threads: one warm-worker batch thread for all hook.* probes,
    # and bounded concurrent daemon threads for all remaining probes.
    if hook_specs:
        ht = threading.Thread(
            target=_run_hooks_batch,
            args=(hook_specs,),
            name="lp-hooks-warm",
            daemon=True,
        )
        threads.append(ht)
        ht.start()

    max_other_workers = (
        (len(other_specs) or 1)
        if max_workers is None
        else max(1, min(int(max_workers), len(other_specs) or 1))
    )
    sem = threading.Semaphore(max_other_workers)

    def _run_one_bounded(spec: ProbeSpec) -> None:
        with sem:
            if cancel_event.is_set():
                result_q.put((
                    spec.id,
                    _make_result(
                        spec,
                        "TIMED_OUT",
                        (time.monotonic() - wall_start) * 1000.0,
                        failure_code="GLOBAL_BUDGET_EXHAUSTED",
                        remediation=spec.remediation,
                    ),
                ))
                return
            _run_one(spec)

    for spec in other_specs:
        t = threading.Thread(
            target=_run_one_bounded,
            args=(spec,),
            name=f"lp-{spec.id}",
            daemon=True,
        )
        threads.append(t)
        t.start()

    hard_timeout_s = max(0.5, execution_ceiling_s + 1.0)
    hard_deadline = wall_start + hard_timeout_s
    expected_count = len(selected)
    timed_out_any = False

    while len(results_by_id) < expected_count:
        wait_s = hard_deadline - time.monotonic()
        if wait_s <= 0:
            timed_out_any = True
            break
        try:
            pid, res = result_q.get(timeout=wait_s)
            results_by_id[pid] = res
        except queue.Empty:
            timed_out_any = True
            break

    if timed_out_any:
        cancel_event.set()
        if hook_worker is not None:
            hook_worker.close()
        _terminate_active_procs()
        elapsed_ms = round((time.monotonic() - wall_start) * 1000.0, 2)
        for spec in selected:
            if spec.id not in results_by_id:
                results_by_id[spec.id] = _make_result(
                    spec,
                    "TIMED_OUT",
                    elapsed_ms,
                    failure_code=spec.failure_code,
                    remediation=f"{spec.remediation} (exceeded hard timeout {hard_timeout_s:.1f}s)",
                )

    ordered_results = [results_by_id[spec.id] for spec in selected]
    summary: dict[str, int] = {level: 0 for level in HONESTY_LEVELS}
    for row in ordered_results:
        summary[row["status"]] = summary.get(row["status"], 0) + 1

    wall_ms = round((time.monotonic() - wall_start) * 1000.0, 2)
    over_budget_probes = [row["id"] for row in ordered_results if row.get("over_budget")]
    over_budget_count = len(over_budget_probes)
    budget_status = "warn" if (over_budget_probes or wall_ms > effective_global_budget_ms) else "ok"
    mandatory_failures = (
        []
        if skip_live
        else [
            row["id"]
            for row in ordered_results
            if row["id"] in MANDATORY_PROBE_IDS
            and row["status"] in {"FAILED", "TIMED_OUT", "UNAVAILABLE"}
        ]
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "command": command_name,
        "include_network": bool(include_network),
        "wall_ms": wall_ms,
        "budget_ms": effective_global_budget_ms,
        "over_budget_probes": over_budget_probes,
        "over_budget_count": over_budget_count,
        "budget_status": budget_status,
        "mandatory_failures": mandatory_failures,
        "probes": ordered_results,
        "summary": summary,
    }


def format_table(report: dict[str, Any]) -> str:
    """Format a probe report as an ANSI-safe ASCII table."""
    lines = [
        "CAPABILITY | STATUS | LATENCY | BUDGET | REMEDIATION",
        "---------- | ------ | ------- | ------ | -----------",
    ]
    derived_over: list[str] = []
    for probe in report.get("probes", []):
        if probe.get("over_budget"):
            derived_over.append(str(probe["id"]))
            latency_cell = f"{probe['duration_ms']:.1f}ms [OVER_BUDGET {float(probe.get('budget_ratio', 0.0)):.2f}x]"
        else:
            latency_cell = f"{probe['duration_ms']:.1f}ms"
        lines.append(
            f"{probe['id']} | {probe['status']} | "
            f"{latency_cell} | {probe['budget_ms']}ms | "
            f"{probe.get('remediation', '')}"
        )
    over_probes = report.get("over_budget_probes")
    if over_probes is None:
        over_probes = derived_over
    over_count = int(report.get("over_budget_count", len(over_probes)))
    budget_status = report.get("budget_status", "warn" if over_count > 0 else "ok")
    if over_count > 0 or budget_status == "warn":
        if over_count > 0:
            lines.append(
                f"BUDGET WARNING: {over_count} probe(s) over budget: {', '.join(over_probes)}"
            )
        else:
            lines.append(
                f"BUDGET WARNING: 0 probe(s) over budget; "
                f"wall_ms={report.get('wall_ms', 0)}ms exceeded global budget {report.get('budget_ms', DEFAULT_GLOBAL_BUDGET_MS)}ms"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus.live_probes",
        description="Run hermetic Fractalpus capability live probes.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    parser.add_argument("--include-network", "--live-network", dest="include_network", action="store_true", help="Allow API key env vars.")
    parser.add_argument("--skip-live", action="store_true", help="Report PRESENT_ONLY without running probes.")
    parser.add_argument("--probe", action="append", dest="probes", help="Run only specific probe ID(s).")
    parser.add_argument("--repo", default=None, help="Target repository root.")
    args = parser.parse_args(argv)

    if args.probes:
        invalid = [pid for pid in args.probes if pid not in _ALL_PROBE_MAP]
        if invalid:
            sys.stderr.write(f"Unknown probe id(s): {', '.join(invalid)}\n")
            return 2

    report = run_live_probes(
        repo_root=args.repo,
        include_network=args.include_network,
        skip_live=args.skip_live,
        probe_ids=args.probes,
    )
    if args.json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(format_table(report) + "\n")

    summary = report.get("summary", {})
    if summary.get("FAILED", 0) > 0 or summary.get("TIMED_OUT", 0) > 0 or bool(report.get("mandatory_failures")):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
