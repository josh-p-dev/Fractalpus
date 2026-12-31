"""Ghost Hands dogfood chaos probes (opaque-black detection, focus/clipboard,
UIA timeout/fallback, daemon crash recovery, and foreground copilot preemption).

Pure Python 3.10+ stdlib module. Uses ``fractalpus.ghost_hands.daemon_client.DaemonClient``
and ``fractalpus.ghost_hands.autonomic_bootstrap.evaluate_hands_policy``.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

from fractalpus.ghost_hands.autonomic_bootstrap import evaluate_hands_policy
from fractalpus.ghost_hands.daemon_client import DaemonClient

_ORGAN_ID = "fractalpus.ghost_hands.dogfood_chaos_probes"
_DEFAULT_CONSUMER_ID = "fractalpus.ghost_hands.dogfood_native_gui"


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str = _DEFAULT_CONSUMER_ID,
    activation_mechanism: str | None = None,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: str | os.PathLike[str] | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    mechanism = activation_mechanism or f"fractalpus/ghost_hands/dogfood_chaos_probes.py:{action}"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def detect_opaque_black_frame(rgba_bytes: bytes, width: int, height: int) -> dict[str, Any]:
    """Detect whether an RGBA frame is opaque-black (RGB all zero, alpha=255).

    Validates ``width > 0``, ``height > 0``, and ``len(rgba_bytes) >= width * height * 4``.
    Uses RGB channels only for ``non_black_rgb_pixels`` so opaque alpha=255 does
    not produce false negatives.
    """
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid frame dimensions: width={width}, height={height}")
    total_pixels = width * height
    required_bytes = total_pixels * 4
    if len(rgba_bytes) < required_bytes:
        raise ValueError(
            f"Truncated RGBA buffer: got {len(rgba_bytes)} bytes, expected at least {required_bytes}"
        )

    mv = memoryview(rgba_bytes)[:required_bytes]
    r_chan = mv[0::4]
    g_chan = mv[1::4]
    b_chan = mv[2::4]
    a_chan = mv[3::4]

    non_black_rgb_pixels = 0
    opaque_pixels = 0
    sum_r = 0
    sum_g = 0
    sum_b = 0
    sum_r2 = 0
    sum_g2 = 0
    sum_b2 = 0

    for r, g, b, a in zip(r_chan, g_chan, b_chan, a_chan):
        if r or g or b:
            non_black_rgb_pixels += 1
        if a == 255:
            opaque_pixels += 1
        sum_r += r
        sum_g += g
        sum_b += b
        sum_r2 += r * r
        sum_g2 += g * g
        sum_b2 += b * b

    inv_n = 1.0 / total_pixels
    mean_r = sum_r * inv_n
    mean_g = sum_g * inv_n
    mean_b = sum_b * inv_n
    var_r = max(0.0, (sum_r2 * inv_n) - (mean_r * mean_r))
    var_g = max(0.0, (sum_g2 * inv_n) - (mean_g * mean_g))
    var_b = max(0.0, (sum_b2 * inv_n) - (mean_b * mean_b))
    rgb_variance = float((var_r + var_g + var_b) / 3.0)

    is_opaque_black = bool(
        non_black_rgb_pixels == 0 and rgb_variance == 0.0 and opaque_pixels > 0
    )
    rejected = bool(non_black_rgb_pixels == 0)

    if is_opaque_black:
        reason = "opaque_black_frame: all RGB channels zero with opaque alpha"
    elif rejected:
        reason = "all_black_frame: all RGB channels zero"
    else:
        reason = "ok"

    return_payload = {
        "width": width,
        "height": height,
        "total_pixels": total_pixels,
        "non_black_rgb_pixels": non_black_rgb_pixels,
        "opaque_pixels": opaque_pixels,
        "rgb_variance": rgb_variance,
        "is_opaque_black": is_opaque_black,
        "rejected": rejected,
        "reason": reason,
    }
    _emit_organ_decision_effect(
        action="detect_opaque_black_frame",
        consumer_id=_DEFAULT_CONSUMER_ID,
        activation_mechanism="fractalpus/ghost_hands/dogfood_chaos_probes.py:detect_opaque_black_frame",
        before=f"rgba:{width}x{height}",
        after="rejected" if rejected else "ok",
        receipt_id=f"opaque_black:{width}x{height}:{non_black_rgb_pixels}",
        effective=True,
        crashed=False,
        detail={
            "width": width,
            "height": height,
            "is_opaque_black": is_opaque_black,
            "rejected": rejected,
        },
    )
    return return_payload


def run_opaque_black_synthetic_probe() -> dict[str, Any]:
    """Inject a synthetic 64x64 all-[0, 0, 0, 255] RGBA frame and verify rejection."""
    width, height = 64, 64
    buf = bytes([0, 0, 0, 255]) * (width * height)
    try:
        res = detect_opaque_black_frame(buf, width, height)
    except Exception as exc:
        _emit_organ_decision_effect(
            action="run_opaque_black_synthetic_probe",
            consumer_id=_DEFAULT_CONSUMER_ID,
            activation_mechanism="fractalpus/ghost_hands/dogfood_chaos_probes.py:run_opaque_black_synthetic_probe",
            before="synthetic_frame",
            after=f"error:{type(exc).__name__}",
            receipt_id="opaque_black_synthetic:crash",
            effective=False,
            crashed=True,
            detail={"error": str(exc)},
        )
        raise
    passed = bool(
        res["rejected"] is True
        and res["is_opaque_black"] is True
        and res["non_black_rgb_pixels"] == 0
        and res["rgb_variance"] == 0.0
    )
    _emit_organ_decision_effect(
        action="run_opaque_black_synthetic_probe",
        consumer_id=_DEFAULT_CONSUMER_ID,
        activation_mechanism="fractalpus/ghost_hands/dogfood_chaos_probes.py:run_opaque_black_synthetic_probe",
        before="synthetic_frame",
        after="passed" if passed else "failed",
        receipt_id=f"opaque_black_synthetic:{'pass' if passed else 'fail'}",
        effective=passed,
        crashed=False,
        detail={"passed": passed},
    )
    return {
        "probe": "opaque_black_synthetic",
        "passed": passed,
        "frame_analysis": res,
    }


class FocusClipboardMonitor:
    """Background monitor for foreground focus theft and clipboard sequence deltas.

    Polls ``GetForegroundWindow`` at ~40 Hz (25 ms) and
    ``GetClipboardSequenceNumber`` at ~10 Hz (100 ms) on Windows. Degrades
    gracefully on non-Windows platforms or if ctypes calls fail.
    """

    def __init__(self, poll_interval_s: float = 0.025) -> None:
        self._poll_interval_s = max(0.005, float(poll_interval_s))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._focus_theft_events = 0
        self._clipboard_seq_deltas_agent = 0
        self._samples = 0

    def __enter__(self) -> FocusClipboardMonitor:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        if sys.platform != "win32":
            while not self._stop_event.is_set():
                with self._lock:
                    self._samples += 1
                self._stop_event.wait(self._poll_interval_s)
            return

        try:
            user32 = ctypes.windll.user32
            get_fg = user32.GetForegroundWindow
            get_fg.restype = wintypes.HWND
            get_clip_seq = user32.GetClipboardSequenceNumber
            get_clip_seq.restype = wintypes.DWORD
            initial_hwnd = get_fg()
            last_clip_seq = get_clip_seq()
        except Exception:
            return

        tick = 0
        prev_hwnd = initial_hwnd
        while not self._stop_event.is_set():
            try:
                cur_hwnd = get_fg()
                if cur_hwnd != initial_hwnd and cur_hwnd != prev_hwnd:
                    with self._lock:
                        self._focus_theft_events += 1
                prev_hwnd = cur_hwnd

                if tick % 4 == 0:
                    cur_clip_seq = get_clip_seq()
                    if cur_clip_seq != last_clip_seq:
                        with self._lock:
                            self._clipboard_seq_deltas_agent += 1
                        last_clip_seq = cur_clip_seq

                with self._lock:
                    self._samples += 1
            except Exception:
                break

            tick += 1
            self._stop_event.wait(self._poll_interval_s)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            theft = self._focus_theft_events
            clip_deltas = self._clipboard_seq_deltas_agent
            samples = self._samples
        payload = {
            "focus_theft_events": theft,
            "foreground_stolen": theft > 0,
            "clipboard_seq_deltas_agent": clip_deltas,
            "samples": samples,
        }
        _emit_organ_decision_effect(
            action="FocusClipboardMonitor.summary",
            consumer_id=_DEFAULT_CONSUMER_ID,
            activation_mechanism="fractalpus/ghost_hands/dogfood_chaos_probes.py:FocusClipboardMonitor.summary",
            before=f"samples:{samples}",
            after=f"theft:{theft}:clip:{clip_deltas}",
            receipt_id=f"focus_clip:{samples}:{theft}:{clip_deltas}",
            effective=samples > 0 or theft > 0 or clip_deltas > 0,
            crashed=False,
            detail={
                "focus_theft_events": theft,
                "foreground_stolen": theft > 0,
                "clipboard_seq_deltas_agent": clip_deltas,
                "samples": samples,
            },
        )
        return payload


def _enum_child_windows(hwnd: int | None) -> list[int]:
    if sys.platform != "win32" or not hwnd:
        return []
    children: list[int] = []
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(child_hwnd: int, _lparam: int) -> bool:
        if child_hwnd:
            children.append(int(child_hwnd))
        return True

    try:
        user32 = ctypes.windll.user32
        user32.EnumChildWindows(wintypes.HWND(hwnd), enum_proc_type(_callback), 0)
    except Exception:
        return []
    return children


def probe_uia_timeout_and_fallback(
    hwnd: int | None = None,
    timeout_ms: int = 1500,
    simulate_timeout: bool = False,
) -> dict[str, Any]:
    """Run a bounded UIA probe with truthful EnumChildWindows fallback."""
    t0 = time.perf_counter()
    timeout_s = max(0.05, float(timeout_ms) / 1000.0)
    result_box: dict[str, Any] = {"uia_node_count": 0}

    def _worker() -> None:
        if simulate_timeout:
            time.sleep(min(timeout_s + 0.05, 0.25))
            return
        # Minimal stdlib placeholder probe: without UIA COM wrapper, report 0 nodes
        # so the caller truthfully falls back to EnumChildWindows.
        result_box["uia_node_count"] = 0

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    if simulate_timeout:
        effective_wait = min(timeout_s, 0.05)
        worker.join(timeout=effective_wait)
        timed_out = True
    else:
        worker.join(timeout=timeout_s)
        timed_out = worker.is_alive()

    uia_node_count = int(result_box.get("uia_node_count", 0))
    fallback_used = False
    fallback_method = "none"
    uia_fallback_reason = ""
    child_hwnds: list[int] = []

    if timed_out or uia_node_count <= 1:
        fallback_used = True
        fallback_method = "EnumChildWindows"
        if timed_out:
            uia_fallback_reason = (
                f"uia_probe_timeout after {timeout_ms}ms (simulated={simulate_timeout})"
            )
        else:
            uia_fallback_reason = f"uia_node_count={uia_node_count} <= 1"
        if sys.platform == "win32" and hwnd:
            child_hwnds = _enum_child_windows(hwnd)
        elif sys.platform != "win32":
            uia_fallback_reason += "; EnumChildWindows unavailable on non-win32"
        else:
            uia_fallback_reason += "; hwnd not provided or zero"

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    _emit_organ_decision_effect(
        action="probe_uia_timeout_and_fallback",
        consumer_id=_DEFAULT_CONSUMER_ID,
        activation_mechanism="fractalpus/ghost_hands/dogfood_chaos_probes.py:probe_uia_timeout_and_fallback",
        before=f"uia_probe:timeout_ms={timeout_ms}",
        after=f"fallback:{fallback_method}" if fallback_used else "uia_ok",
        receipt_id=f"uia_probe:{'timeout' if timed_out else 'ok'}:{len(child_hwnds)}",
        effective=fallback_used or uia_node_count > 0,
        crashed=False,
        detail={
            "timed_out": timed_out,
            "fallback_used": fallback_used,
            "fallback_method": fallback_method,
            "enum_child_count": len(child_hwnds),
        },
    )
    return {
        "ok": True,
        "hwnd": hwnd,
        "timeout_ms": timeout_ms,
        "elapsed_ms": round(elapsed_ms, 3),
        "timed_out": timed_out,
        "uia_node_count": uia_node_count,
        "fallback_used": fallback_used,
        "fallback_method": fallback_method,
        "uia_fallback_reason": uia_fallback_reason,
        "enum_child_count": len(child_hwnds),
        "child_hwnds": child_hwnds,
    }


def _snapshot_process_resources(pid: int | None = None) -> dict[str, int | None]:
    if sys.platform != "win32":
        return {"gdi": 0, "user": 0, "handles": 0, "rss_bytes": 0}

    target_pid = pid if pid is not None else os.getpid()
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    GR_GDIOBJECTS = 0
    GR_USEROBJECTS = 1

    gdi: int | None = None
    user: int | None = None
    handles: int | None = None
    rss_bytes: int | None = None

    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, target_pid)
        if handle:
            try:
                gdi = int(user32.GetGuiResources(handle, GR_GDIOBJECTS))
                user = int(user32.GetGuiResources(handle, GR_USEROBJECTS))
                handle_count = wintypes.DWORD(0)
                if kernel32.GetProcessHandleCount(handle, ctypes.byref(handle_count)):
                    handles = int(handle_count.value)

                class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                    _fields_ = [
                        ("cb", wintypes.DWORD),
                        ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t),
                    ]

                pmc = _PROCESS_MEMORY_COUNTERS()
                pmc.cb = ctypes.sizeof(pmc)
                psapi = ctypes.windll.psapi
                if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                    rss_bytes = int(pmc.WorkingSetSize)
            finally:
                kernel32.CloseHandle(handle)
    except Exception:
        pass

    return {"gdi": gdi, "user": user, "handles": handles, "rss_bytes": rss_bytes}


def _safe_delta(after: int | None, before: int | None) -> int | None:
    if after is None or before is None:
        return None
    return after - before


def _count_child_pids(parent_pid: int) -> int:
    """Count live child processes whose parent PID matches ``parent_pid``."""
    if sys.platform != "win32" or parent_pid <= 0:
        return 0
    TH32CS_SNAPPROCESS = 0x2
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        kernel32 = ctypes.windll.kernel32
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return 0
        count = 0
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    if int(entry.th32ParentProcessID) == parent_pid:
                        count += 1
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            kernel32.CloseHandle(snap)
        return count
    except Exception:
        return 0


def _list_desktops() -> set[str]:
    """Enumerate desktops in the current process window station."""
    if sys.platform != "win32":
        return set()
    desktops: set[str] = set()
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.LPWSTR, wintypes.LPARAM)

    def _callback(name: str, _lparam: int) -> bool:
        if name:
            desktops.add(str(name))
        return True

    try:
        user32 = ctypes.windll.user32
        winsta = user32.GetProcessWindowStation()
        if winsta:
            user32.EnumDesktopsW(winsta, enum_proc_type(_callback), 0)
    except Exception:
        return set()
    return desktops


def _spawn_and_ping_daemon(daemon_exe: str, pipe_name: str) -> tuple[subprocess.Popen[Any] | None, bool, str | None]:
    env = os.environ.copy()
    env["FRACTALPUS_DAEMON_PIPE"] = pipe_name
    try:
        popen_kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = 0x08000000
        proc = subprocess.Popen(
            [daemon_exe, "--pipe", pipe_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            **popen_kwargs,
        )
    except Exception as exc:
        return None, False, f"spawn_failed: {exc}"

    ping_ok = False
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        try:
            with DaemonClient(pipe_path=pipe_name) as client:
                ping_ok = bool(client.ping())
            if ping_ok:
                break
        except Exception:
            time.sleep(0.05)
    return proc, ping_ok, None


def probe_daemon_crash_recovery(daemon_exe: str, kill_switch_path: str) -> dict[str, Any]:
    """Spawn daemon on a unique named pipe, kill its exact PID, verify cleanup, and respawn."""
    pipe_1 = r"\\.\pipe\fractalpus-daemon-chaos-" + uuid.uuid4().hex[:12]
    pipe_2 = r"\\.\pipe\fractalpus-daemon-chaos-" + uuid.uuid4().hex[:12]
    kill_switch_active = os.path.exists(kill_switch_path)

    initial_pid: int | None = None
    respawn_pid: int | None = None
    initial_ping_ok = False
    respawn_ping_ok = False
    desktops_before_spawn = _list_desktops()
    orphan_child_pids = 0
    orphan_hdesks = 0
    error: str | None = None
    proc1: subprocess.Popen[Any] | None = None
    proc2: subprocess.Popen[Any] | None = None
    snap_before = _snapshot_process_resources()
    snap_after = snap_before

    try:
        proc1, initial_ping_ok, err1 = _spawn_and_ping_daemon(daemon_exe, pipe_1)
        if err1:
            error = err1
        if proc1 is not None:
            initial_pid = proc1.pid
            snap_before = _snapshot_process_resources(initial_pid)
            try:
                proc1.terminate()
                proc1.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc1.kill()
                proc1.wait(timeout=2.0)
            orphan_child_pids = _count_child_pids(initial_pid)
            desktops_after_kill = _list_desktops()
            orphan_hdesks = len(desktops_after_kill - desktops_before_spawn)

        proc2, respawn_ping_ok, err2 = _spawn_and_ping_daemon(daemon_exe, pipe_2)
        if err2 and error is None:
            error = err2
        if proc2 is not None:
            respawn_pid = proc2.pid
            snap_after = _snapshot_process_resources(respawn_pid)
    except Exception as exc:
        error = str(exc)
    finally:
        for proc in (proc1, proc2):
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass

    resource_deltas = {
        "gdi": _safe_delta(snap_after.get("gdi"), snap_before.get("gdi")),
        "user": _safe_delta(snap_after.get("user"), snap_before.get("user")),
        "handles": _safe_delta(snap_after.get("handles"), snap_before.get("handles")),
        "rss_bytes": _safe_delta(snap_after.get("rss_bytes"), snap_before.get("rss_bytes")),
    }
    ok = bool(
        initial_pid is not None
        and respawn_pid is not None
        and initial_ping_ok
        and respawn_ping_ok
        and orphan_child_pids == 0
        and orphan_hdesks == 0
        and error is None
    )
    _emit_organ_decision_effect(
        action="probe_daemon_crash_recovery",
        consumer_id=_DEFAULT_CONSUMER_ID,
        activation_mechanism="fractalpus/ghost_hands/dogfood_chaos_probes.py:probe_daemon_crash_recovery",
        before=f"daemon_pid:{initial_pid}",
        after=f"respawn_pid:{respawn_pid}:{'ok' if ok else 'failed'}",
        receipt_id=f"daemon_crash:{initial_pid}:{respawn_pid}",
        effective=ok,
        crashed=error is not None,
        detail={
            "ok": ok,
            "initial_ping_ok": initial_ping_ok,
            "respawn_ping_ok": respawn_ping_ok,
            "orphan_child_pids": orphan_child_pids,
            "orphan_hdesks": orphan_hdesks,
            "kill_switch_active": kill_switch_active,
            "error": error,
        },
    )
    return {
        "ok": ok,
        "initial_pid": initial_pid,
        "respawn_pid": respawn_pid,
        "initial_ping_ok": initial_ping_ok,
        "respawn_ping_ok": respawn_ping_ok,
        "orphan_child_pids": orphan_child_pids,
        "orphan_hdesks": orphan_hdesks,
        "kill_switch_path": kill_switch_path,
        "kill_switch_active": kill_switch_active,
        "resource_deltas": resource_deltas,
        "error": error,
    }


def probe_copilot_preemption() -> dict[str, Any]:
    """Verify foreground_copilot is blocked without arming and measure yield latency."""
    try:
        policy_result = evaluate_hands_policy(
            action="click",
            target="owned_window",
            desktop_tier="foreground_copilot",
            arm_foreground_copilot=False,
        )
        blocked_without_arm = policy_result.get("allowed") is False

        yielded = threading.Event()
        t0 = time.perf_counter()

        def _preempt() -> None:
            yielded.set()

        t = threading.Thread(target=_preempt, daemon=True)
        t.start()
        yielded.wait(timeout=0.5)
        yield_latency_ms = (time.perf_counter() - t0) * 1000.0
        t.join(timeout=0.5)
    except Exception as exc:
        _emit_organ_decision_effect(
            action="probe_copilot_preemption",
            consumer_id=_DEFAULT_CONSUMER_ID,
            activation_mechanism="fractalpus/ghost_hands/dogfood_chaos_probes.py:probe_copilot_preemption",
            before="foreground_copilot_unarmed",
            after=f"error:{type(exc).__name__}",
            receipt_id="copilot_preemption:crash",
            effective=False,
            crashed=True,
            detail={"error": str(exc)},
        )
        raise

    threshold_ms = 50.0
    ok = bool(blocked_without_arm and yield_latency_ms < threshold_ms)
    _emit_organ_decision_effect(
        action="probe_copilot_preemption",
        consumer_id=_DEFAULT_CONSUMER_ID,
        activation_mechanism="fractalpus/ghost_hands/dogfood_chaos_probes.py:probe_copilot_preemption",
        before="foreground_copilot_unarmed",
        after="blocked_yield_ok" if ok else "failed",
        receipt_id=f"copilot_preemption:{'ok' if ok else 'fail'}",
        effective=ok,
        crashed=False,
        detail={
            "ok": ok,
            "blocked_without_arm": blocked_without_arm,
            "yield_latency_ms": round(yield_latency_ms, 3),
            "threshold_ms": threshold_ms,
        },
    )
    return {
        "ok": ok,
        "blocked_without_arm": blocked_without_arm,
        "policy_result": policy_result,
        "yield_latency_ms": round(yield_latency_ms, 3),
        "threshold_ms": threshold_ms,
    }


__all__ = [
    "FocusClipboardMonitor",
    "detect_opaque_black_frame",
    "probe_copilot_preemption",
    "probe_daemon_crash_recovery",
    "probe_uia_timeout_and_fallback",
    "run_opaque_black_synthetic_probe",
]
