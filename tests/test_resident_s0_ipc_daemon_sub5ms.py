"""Live integration, latency benchmark, and fallback tests for S0 IPC daemon.

Spawns a real ``native.s0_ipc_daemon`` subprocess over the real OS transport
(Windows Named Pipe or POSIX Unix domain socket) with zero transport mocks.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.bus.native_dispatch import (
    _validate_directory_load_schema,
    _validate_directory_resolve_schema,
    _validate_rebind_schema,
    _validate_send_schema,
    _validate_status_schema,
)
from fractalpus.bus.s0_ipc_client import S0IpcClient, S0IpcDispatcher
from fractalpus.comms.directory import load_directory, resolve_address
from fractalpus.status_reader import read_status

WORKTREE_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class LiveDaemon:
    repo_root: Path
    ops_dir: Path
    shifts_dir: Path
    state_file: Path
    proc: subprocess.Popen[str]
    state: dict[str, Any]


def _seed_workspace(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    shifts_dir = ops_dir / "shifts"
    state_file = ops_dir / "s0_ipc_daemon.json"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "bus_inbox").mkdir(parents=True, exist_ok=True)

    directory_payload = {
        "schema_version": "bus_directory.v1",
        "entries": {
            "cid-l2-alpha": {
                "conversation_id": "cid-l2-alpha",
                "logical_key": "l2:alpha",
                "role": "l2",
                "slot": "alpha",
                "status": "active",
                "topics": ["ipc", "bench"],
                "parent_cid": "cid-l1-core",
            },
            "cid-l1-core": {
                "conversation_id": "cid-l1-core",
                "logical_key": "l1:core",
                "role": "l1",
                "slot": "core",
                "status": "active",
                "topics": ["ipc"],
            },
        },
        "topics": {
            "ipc": ["cid-l1-core", "cid-l2-alpha"],
            "bench": ["cid-l2-alpha"],
        },
    }
    (ops_dir / "bus_directory.json").write_text(
        json.dumps(directory_payload, indent=2),
        encoding="utf-8",
    )

    shift_card = {
        "schema_version": "shift_card.v1",
        "shift_id": "shift-l2-alpha",
        "role": "l2",
        "role_key": "l2:alpha",
        "logical_key": "l2:alpha",
        "conversation_id": "cid-l2-alpha",
        "status": "working",
        "summary": "S0 IPC daemon test lane",
    }
    (shifts_dir / "shift-l2-alpha.json").write_text(
        json.dumps(shift_card, indent=2),
        encoding="utf-8",
    )

    (ops_dir / "MISSION.json").write_text(
        json.dumps(
            {
                "mission_id": "test-s0-ipc",
                "goal": "Verify sub-5ms S0 IPC daemon",
                "status": "active",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    return repo_root, ops_dir, shifts_dir, state_file


def _wait_for_daemon_ready(
    proc: subprocess.Popen[str],
    state_file: Path,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_err = "state_file_not_created"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr = proc.stderr.read() if proc.stderr else ""
            stdout = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(
                f"s0_ipc_daemon exited early (rc={proc.returncode}): "
                f"stdout={stdout!r} stderr={stderr!r}"
            )
        if state_file.is_file():
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                last_err = f"state_read_error:{exc}"
            else:
                if state.get("endpoint") and state.get("nonce"):
                    try:
                        with S0IpcClient(state_file=state_file) as client:
                            resp = client.request("ping")
                        if resp.get("ok") is True:
                            return state
                        last_err = f"ping_not_ok:{resp!r}"
                    except Exception as exc:  # noqa: BLE001
                        last_err = f"ping_failed:{exc}"
        time.sleep(0.05)
    raise TimeoutError(f"s0_ipc_daemon failed to become ready in {timeout_s}s: {last_err}")


@contextmanager
def live_daemon(tmp_path: Path) -> Iterator[LiveDaemon]:
    repo_root, ops_dir, shifts_dir, state_file = _seed_workspace(tmp_path)
    env = os.environ.copy()
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{WORKTREE_ROOT}{os.pathsep}{existing_py}" if existing_py else str(WORKTREE_ROOT)
    )
    cmd = [
        sys.executable,
        "-m",
        "native.s0_ipc_daemon",
        "--repo-root",
        str(repo_root),
        "--ops-dir",
        str(ops_dir),
        "--shifts-dir",
        str(shifts_dir),
        "--state-file",
        str(state_file),
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(WORKTREE_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        state = _wait_for_daemon_ready(proc, state_file)
        yield LiveDaemon(
            repo_root=repo_root,
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            state_file=state_file,
            proc=proc,
            state=state,
        )
    finally:
        if proc.poll() is None:
            try:
                with S0IpcClient(state_file=state_file) as client:
                    client.request("shutdown")
            except OSError:
                pass
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def _percentiles(samples_ms: list[float]) -> dict[str, float]:
    ordered = sorted(samples_ms)
    n = len(ordered)
    p95_idx = min(n - 1, max(0, round(0.95 * (n - 1))))
    return {
        "min": round(ordered[0], 3),
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[p95_idx], 3),
        "max": round(ordered[-1], 3),
    }


def _send_raw_ipc_line(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Send a single raw JSON-line request over the real OS pipe/socket."""
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.WriteFile.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        kernel32.WriteFile.restype = wintypes.BOOL
        kernel32.ReadFile.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        kernel32.ReadFile.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = wintypes.BOOL

        generic_read_write = 0xC0000000
        open_existing = 3
        invalid_handle = ctypes.c_void_p(-1).value
        handle = kernel32.CreateFileW(
            endpoint,
            generic_read_write,
            0,
            None,
            open_existing,
            0,
            None,
        )
        if not handle or handle == invalid_handle:
            raise OSError(f"CreateFileW failed for {endpoint}")
        try:
            written = wintypes.DWORD(0)
            ok = kernel32.WriteFile(handle, raw, len(raw), ctypes.byref(written), None)
            if not ok:
                raise OSError("WriteFile failed")
            buf = ctypes.create_string_buffer(65536)
            read = wintypes.DWORD(0)
            ok = kernel32.ReadFile(handle, buf, len(buf), ctypes.byref(read), None)
            if not ok or read.value == 0:
                raise OSError("ReadFile failed")
            line = buf.raw[: read.value].split(b"\n", 1)[0]
            return json.loads(line.decode("utf-8"))
        finally:
            kernel32.CloseHandle(handle)

    import socket

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5.0)
        sock.connect(endpoint)
        sock.sendall(raw)
        data = b""
        while b"\n" not in data:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.split(b"\n", 1)[0].decode("utf-8"))


def test_s0_ipc_sub5ms_benchmark_and_receipt(tmp_path: Path) -> None:
    """Warm real OS IPC benchmark (n=50) verifying p50 < 5.0 ms."""
    n = 50
    with live_daemon(tmp_path) as daemon:
        with S0IpcDispatcher(
            repo_root=daemon.repo_root,
            ops_dir=daemon.ops_dir,
            shifts_dir=daemon.shifts_dir,
            state_file=daemon.state_file,
        ) as disp:
            # Warmup
            ping_res = disp.ping()
            assert ping_res.ok is True
            assert ping_res.transport == "ipc"
            assert disp.status().transport == "ipc"
            assert disp.directory(action="load").transport == "ipc"
            assert disp.directory(action="resolve", address="l2:alpha").transport == "ipc"

            status_samples: list[float] = []
            for _ in range(n):
                t0 = time.perf_counter()
                res = disp.status()
                elapsed = (time.perf_counter() - t0) * 1000.0
                assert res.ok is True
                assert res.transport == "ipc"
                status_samples.append(elapsed)

            dir_load_samples: list[float] = []
            for _ in range(n):
                t0 = time.perf_counter()
                res = disp.directory(action="load")
                elapsed = (time.perf_counter() - t0) * 1000.0
                assert res.ok is True
                assert res.transport == "ipc"
                dir_load_samples.append(elapsed)

            dir_resolve_samples: list[float] = []
            for _ in range(n):
                t0 = time.perf_counter()
                res = disp.directory(action="resolve", address="l2:alpha")
                elapsed = (time.perf_counter() - t0) * 1000.0
                assert res.ok is True
                assert res.transport == "ipc"
                dir_resolve_samples.append(elapsed)

        receipt = {
            "transport": daemon.state["transport"],
            "endpoint": daemon.state["endpoint"],
            "n": n,
            "status_ms": _percentiles(status_samples),
            "directory_load_ms": _percentiles(dir_load_samples),
            "directory_resolve_ms": _percentiles(dir_resolve_samples),
        }
        print(f"\nS0_IPC_BENCHMARK_RECEIPT={json.dumps(receipt)}")

        assert receipt["status_ms"]["p50"] < 5.0
        assert receipt["directory_load_ms"]["p50"] < 5.0
        assert receipt["directory_resolve_ms"]["p50"] < 5.0


def test_s0_ipc_schema_parity_against_reference(tmp_path: Path) -> None:
    """Validate IPC responses against native_dispatch validators and Python refs."""
    with live_daemon(tmp_path) as daemon, S0IpcDispatcher(
        repo_root=daemon.repo_root,
        ops_dir=daemon.ops_dir,
        shifts_dir=daemon.shifts_dir,
        state_file=daemon.state_file,
    ) as disp:
        status_res = disp.status()
        assert status_res.transport == "ipc"
        assert status_res.ok is True
        assert _validate_status_schema(status_res.data) is None

        ref_status = read_status(ops_dir=daemon.ops_dir)
        assert status_res.data["schema_version"] == ref_status["schema_version"]
        assert status_res.data["progress"]["total"] == ref_status["progress"]["total"]

        dir_load_res = disp.directory(action="load")
        assert dir_load_res.transport == "ipc"
        assert dir_load_res.ok is True
        assert _validate_directory_load_schema(dir_load_res.data) is None

        ref_dir = load_directory(ops_dir=daemon.ops_dir)
        assert dir_load_res.data["schema_version"] == ref_dir["schema_version"]
        for role_key, ref_entry in ref_dir["entries"].items():
            assert role_key in dir_load_res.data["entries"]
            assert (
                dir_load_res.data["entries"][role_key]["conversation_id"]
                == ref_entry["conversation_id"]
            )

        dir_resolve_res = disp.directory(action="resolve", address="l2:alpha")
        assert dir_resolve_res.transport == "ipc"
        assert dir_resolve_res.ok is True
        assert _validate_directory_resolve_schema(dir_resolve_res.data) is None

        ref_resolved = resolve_address("l2:alpha", ops_dir=daemon.ops_dir)
        assert len(dir_resolve_res.data) == len(ref_resolved)
        if ref_resolved:
            assert (
                dir_resolve_res.data[0]["conversation_id"]
                == ref_resolved[0]["conversation_id"]
            )


def test_s0_ipc_mutations_hook_eval_and_auth_fail_closed(tmp_path: Path) -> None:
    """Test rebind, send spooling, hook_eval allow/deny, and wrong-nonce rejection."""
    with live_daemon(tmp_path) as daemon:
        # Wrong nonce must fail closed.
        bad_resp = _send_raw_ipc_line(
            daemon.state["endpoint"],
            {"op": "ping", "nonce": "0" * 64, "params": {}, "id": "bad-auth"},
        )
        assert bad_resp.get("ok") is False

        with S0IpcDispatcher(
            repo_root=daemon.repo_root,
            ops_dir=daemon.ops_dir,
            shifts_dir=daemon.shifts_dir,
            state_file=daemon.state_file,
        ) as disp:
            # Rebind updates directory + shift card on disk.
            rebind_res = disp.rebind(
                role_key="l2:alpha",
                old_cid="cid-l2-alpha",
                new_cid="cid-l2-alpha-v2",
            )
            assert rebind_res.transport == "ipc"
            assert rebind_res.ok is True
            assert _validate_rebind_schema(rebind_res.data) is None
            assert rebind_res.data["role_key"] == "l2:alpha"
            assert rebind_res.data["new_cid"] == "cid-l2-alpha-v2"

            updated_dir = json.loads(
                (daemon.ops_dir / "bus_directory.json").read_text(encoding="utf-8")
            )
            assert any(
                entry.get("conversation_id") == "cid-l2-alpha-v2"
                for entry in updated_dir["entries"].values()
            )

            updated_card = json.loads(
                (daemon.shifts_dir / "shift-l2-alpha.json").read_text(encoding="utf-8")
            )
            assert updated_card["conversation_id"] == "cid-l2-alpha-v2"

            # Send spools durably to inbox on disk.
            send_res = disp.send(
                to_cid="cid-l2-alpha-v2",
                body="hello over s0 ipc",
                from_cid="l3-tests",
                kind="INFO",
            )
            assert send_res.transport == "ipc"
            assert send_res.ok is True
            assert _validate_send_schema(send_res.data) is None
            assert send_res.data["spooled_count"] >= 1 or send_res.data["pushed_count"] >= 1

            inbox_files = list((daemon.ops_dir / "bus_inbox").rglob("*.json")) + list(
                (daemon.ops_dir / "bus_inbox").rglob("*.jsonl")
            )
            assert len(inbox_files) >= 1

            # Hook eval allow: safe file inside owned glob.
            allow_res = disp.hook_eval(
                hook="pre_write",
                target_path="tests/test_s0_ipc_daemon_sub5ms.py",
                owned_globs=["tests/*.py"],
                content="def test_ok():\n    assert True\n",
            )
            assert allow_res.transport == "ipc"
            assert allow_res.ok is True
            assert allow_res.data["decision"] == "allow"

            # Hook eval deny: forbidden .env path.
            deny_env = disp.hook_eval(
                hook="pre_write",
                target_path=".env",
                owned_globs=["*"],
                content="FOO=bar\n",
            )
            assert deny_env.transport == "ipc"
            assert deny_env.data["decision"] == "deny"

            # Hook eval deny: secret-like token in content.
            synthetic_key = "sk-" + "1234567890" + "abcdef1234567890"
            deny_secret = disp.hook_eval(
                hook="pre_write",
                target_path="src/app.py",
                owned_globs=["src/*.py"],
                content=f"TOKEN = '{synthetic_key}'\n",
            )
            assert deny_secret.transport == "ipc"
            assert deny_secret.data["decision"] == "deny"

            # Hook eval deny: path outside owned_globs.
            deny_glob = disp.hook_eval(
                hook="pre_write",
                target_path="native/server.py",
                owned_globs=["tests/*.py"],
                content="pass\n",
            )
            assert deny_glob.transport == "ipc"
            assert deny_glob.data["decision"] == "deny"


def test_s0_ipc_clean_shutdown_and_fail_closed_fallback(tmp_path: Path) -> None:
    """Verify clean shutdown (rc=0, state removed) and fallback after stop."""
    with live_daemon(tmp_path) as daemon, S0IpcDispatcher(
        repo_root=daemon.repo_root,
        ops_dir=daemon.ops_dir,
        shifts_dir=daemon.shifts_dir,
        state_file=daemon.state_file,
    ) as disp:
        shut_res = disp.shutdown()
        assert shut_res.ok is True
        assert shut_res.transport == "ipc"

        rc = daemon.proc.wait(timeout=5.0)
        assert rc == 0
        assert not daemon.state_file.exists()

        # After daemon stops, every op must fall back cleanly with valid schema.
        status_fb = disp.status()
        assert status_fb.transport == "fallback"
        assert status_fb.ok is True
        assert status_fb.fallback_reason
        assert _validate_status_schema(status_fb.data) is None

        dir_fb = disp.directory(action="load")
        assert dir_fb.transport == "fallback"
        assert dir_fb.ok is True
        assert dir_fb.fallback_reason
        assert _validate_directory_load_schema(dir_fb.data) is None

        rebind_fb = disp.rebind(
            role_key="l2:alpha",
            old_cid="cid-l2-alpha",
            new_cid="cid-l2-alpha-fb",
        )
        assert rebind_fb.transport == "fallback"
        assert rebind_fb.ok is True
        assert rebind_fb.fallback_reason
        assert _validate_rebind_schema(rebind_fb.data) is None

        send_fb = disp.send(
            to_cid="cid-l2-alpha-fb",
            body="fallback send",
            from_cid="l3-tests",
            kind="INFO",
        )
        assert send_fb.transport == "fallback"
        assert send_fb.ok is True
        assert send_fb.fallback_reason
        assert _validate_send_schema(send_fb.data) is None

        hook_fb = disp.hook_eval(
            hook="pre_write",
            target_path="tests/test_example.py",
            owned_globs=["tests/*.py"],
            content="pass\n",
        )
        assert hook_fb.transport == "fallback"
        assert hook_fb.ok is True
        assert hook_fb.fallback_reason
        assert hook_fb.data["decision"] == "allow"
