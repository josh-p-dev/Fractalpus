"""Extracted helper cell for ``fractalpus.live_probes`` (Strangler-Fig HC-3 #9242).

Pure Python 3.10+ standard library, zero circular imports, zero writes to production ``.ops/``.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import queue
import subprocess
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HONESTY_LEVELS: tuple[str, ...] = (
    "UNAVAILABLE",
    "PRESENT_ONLY",
    "AVAILABLE",
    "CLI_REACHABLE",
    "OFFLINE_READY",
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


_PKG_ROOT = Path(__file__).resolve().parent.parent.parent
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
    except (OSError, subprocess.SubprocessError):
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
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc.wait(timeout=0.25)
        except (OSError, subprocess.SubprocessError):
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
            except (OSError, ValueError):
                pass
            finally:
                out_q.put(None)

        def _pump_stderr() -> None:
            try:
                assert proc.stderr is not None
                for line in proc.stderr:
                    if len(self._stderr_tail) < 20:
                        self._stderr_tail.append(line.rstrip())
            except (OSError, ValueError):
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
            if (self._proc is None or self._proc.poll() is not None) and not self._start():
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
                except (OSError, ValueError):
                    pass
                try:
                    proc.wait(timeout=0.08)
                except (OSError, subprocess.SubprocessError):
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
    budget_ms: int | None = None,
) -> dict[str, Any]:
    if status not in _HONESTY_SET:
        status = "FAILED"
    eff_budget = int(spec.budget_ms) if budget_ms is None else int(budget_ms)
    duration_rounded = round(max(0.0, duration_ms), 2)
    over_budget = bool(duration_rounded > eff_budget)
    budget_ratio = round(duration_rounded / max(1, eff_budget), 3)
    return {
        "id": spec.id,
        "status": status,
        "duration_ms": duration_rounded,
        "elapsed_ms": duration_rounded,
        "budget_ms": eff_budget,
        "over_budget": over_budget,
        "budget_ratio": budget_ratio,
        "failure_code": failure_code,
        "remediation": remediation,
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
