"""Native Pareto oracle adapter for HeartbeatSupervisorDaemon and PID lockfiles.

Runs deterministic single-tick dry-run sweeps with zero background daemons and
zero network calls, plus a live-vs-stale PID lockfile probe confined to workdir.
Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any

from fractalpus.arena.native_adapters import (
    GateThresholds,
    NormalizedOutcome,
    ParityVector,
    register_native_adapter,
)

__all__ = (
    "AutopilotAdapter",
    "build_autopilot_vectors",
)

FIXED_NOW = 1_700_000_000.0
_DEAD_PID = 99_999_999

_SUPERVISOR_PROBE = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "from fractalpus.autopilot.heartbeat_supervisor import (\n"
    "    DynamicResourceGovernor, HeartbeatSupervisorDaemon\n"
    ")\n"
    "workdir = Path(sys.argv[1])\n"
    "fixed_now = float(sys.argv[2])\n"
    "ops = workdir / '.ops' / 'autopilot'\n"
    "gov = DynamicResourceGovernor(\n"
    "    repo_root=workdir,\n"
    "    ram_probe=lambda: 32.0,\n"
    "    cpu_probe=lambda: 10.0,\n"
    "    worktree_probe=lambda: 1,\n"
    "    clock=lambda: fixed_now,\n"
    ")\n"
    "daemon = HeartbeatSupervisorDaemon(\n"
    "    repo_root=workdir,\n"
    "    shifts_dir=workdir / '.ops' / 'shifts',\n"
    "    brain_dir=workdir / 'brain',\n"
    "    state_path=ops / 'heartbeat_state.json',\n"
    "    events_path=ops / 'heartbeat_events.jsonl',\n"
    "    dry_run=True,\n"
    "    use_jev=False,\n"
    "    governor=gov,\n"
    "    active_process_checker=lambda _wt: False,\n"
    "    clock=lambda: fixed_now,\n"
    ")\n"
    "print(json.dumps(daemon.run_once(), sort_keys=True))\n"
)

_PID_LOCK_PROBE = (
    "import ctypes, json, os, sys\n"
    "from pathlib import Path\n"
    "def is_alive(pid):\n"
    "    if pid <= 0:\n"
    "        return False\n"
    "    if os.name == 'nt':\n"
    "        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)\n"
    "        if not handle:\n"
    "            return False\n"
    "        try:\n"
    "            code = ctypes.c_ulong(0)\n"
    "            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))\n"
    "            return bool(ok and code.value == 259)\n"
    "        finally:\n"
    "            ctypes.windll.kernel32.CloseHandle(handle)\n"
    "    try:\n"
    "        os.kill(pid, 0)\n"
    "        return True\n"
    "    except OSError:\n"
    "        return False\n"
    "lock_dir = Path(sys.argv[1]) / '.ops' / 'autopilot'\n"
    "live_file = lock_dir / 'live.pid'\n"
    "stale_file = lock_dir / 'stale.pid'\n"
    "live_pid = os.getpid()\n"
    "live_file.write_text(f'{live_pid}\\n', encoding='utf-8', newline='\\n')\n"
    "stale_pid = int(stale_file.read_text(encoding='utf-8').strip())\n"
    "live_alive = is_alive(live_pid)\n"
    "stale_alive = is_alive(stale_pid)\n"
    "stale_reclaimed = False\n"
    "if not stale_alive and stale_file.is_file():\n"
    "    stale_file.unlink()\n"
    "    stale_reclaimed = True\n"
    "if live_file.is_file():\n"
    "    live_file.unlink()\n"
    "print(json.dumps({\n"
    "    'mode': 'pid_lockfile_probe',\n"
    "    'live_pid_alive': live_alive,\n"
    "    'stale_pid_alive': stale_alive,\n"
    "    'stale_reclaimed': stale_reclaimed,\n"
    "}, sort_keys=True))\n"
)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def _write_aged_file(path: Path, content: str, age_sec: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    mtime = FIXED_NOW - age_sec
    os.utime(path, (mtime, mtime))


def _write_card(shifts_dir: Path, filename: str, card: dict[str, Any], age_sec: float) -> None:
    path = shifts_dir / filename
    _write_aged_file(path, json.dumps(card, indent=2, sort_keys=True) + "\n", age_sec)


def _prepare_silent_parent_live_child(workdir: Path) -> None:
    shifts = workdir / ".ops" / "shifts"
    _write_card(
        shifts,
        "parent.json",
        {"cid": "cid-parent-1", "role": "l1_lead", "level": "L1", "status": "working"},
        age_sec=300.0,
    )
    _write_card(
        shifts,
        "child.json",
        {
            "cid": "cid-child-1",
            "parent_cid": "cid-parent-1",
            "role": "worker",
            "level": "L3",
            "status": "working",
        },
        age_sec=30.0,
    )


def _prepare_standing_by_cos(workdir: Path) -> None:
    shifts = workdir / ".ops" / "shifts"
    _write_card(
        shifts,
        "cos.json",
        {
            "cid": "cid-cos-1",
            "role": "chief_of_staff",
            "standing_by": True,
            "status": "standing_by",
        },
        age_sec=500.0,
    )


def _prepare_l0_retired_done(workdir: Path) -> None:
    shifts = workdir / ".ops" / "shifts"
    done_wt = workdir / "wt_done"
    done_wt.mkdir(parents=True, exist_ok=True)
    _write_json(done_wt / "DONE.json", {"ok": True})
    _write_card(shifts, "l0.json", {"cid": "cid-l0", "level": "L0", "status": "active"}, 500.0)
    _write_card(shifts, "retired.json", {"cid": "cid-retired", "status": "retired"}, 500.0)
    _write_card(
        shifts,
        "done.json",
        {"cid": "cid-done", "status": "working", "worktree": str(done_wt)},
        500.0,
    )


def _prepare_leaf_nudge_and_rescue(workdir: Path) -> None:
    shifts = workdir / ".ops" / "shifts"
    state_path = workdir / ".ops" / "autopilot" / "heartbeat_state.json"
    _write_card(
        shifts,
        "leaf_nudge.json",
        {"cid": "cid-leaf-nudge", "role": "worker", "status": "working"},
        age_sec=150.0,
    )
    _write_card(
        shifts,
        "leaf_rescue.json",
        {
            "cid": "cid-leaf-rescue",
            "parent_cid": "cid-parent-esc",
            "role": "worker",
            "status": "working",
        },
        age_sec=300.0,
    )
    _write_json(
        state_path,
        {
            "lanes": {
                "cid-leaf-rescue": {
                    "nudged_at": FIXED_NOW - 180.0,
                    "nudge_count": 1,
                }
            }
        },
    )


def _prepare_pid_lockfile(workdir: Path) -> None:
    lock_dir = workdir / ".ops" / "autopilot"
    lock_dir.mkdir(parents=True, exist_ok=True)
    _write_aged_file(lock_dir / "stale.pid", f"{_DEAD_PID}\n", age_sec=10.0)


def _replace_workdir_prefix(value: Any, prefixes: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        text = value
        for prefix in prefixes:
            if prefix and prefix in text:
                text = text.replace(prefix, "<WORKDIR>")
        return text
    if isinstance(value, list):
        return [_replace_workdir_prefix(item, prefixes) for item in value]
    if isinstance(value, dict):
        return {k: _replace_workdir_prefix(v, prefixes) for k, v in value.items()}
    return value


def _workdir_prefixes(workdir: Path) -> tuple[str, ...]:
    raw = str(workdir)
    resolved = str(workdir.resolve())
    candidates = [raw, resolved, raw.replace("\\", "/"), resolved.replace("\\", "/")]
    seen: set[str] = set()
    ordered: list[str] = []
    for item in sorted(candidates, key=len, reverse=True):
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def _normalize_action(item: dict[str, Any]) -> dict[str, Any]:
    children = sorted(str(c) for c in (item.get("active_child_cids") or []))
    norm: dict[str, Any] = {
        "cid": str(item.get("cid") or ""),
        "action": str(item.get("action") or ""),
        "status": item.get("status"),
        "active_child_cids": children,
    }
    esc = item.get("parent_push_escalation")
    if isinstance(esc, dict):
        norm["parent_push_escalation"] = {
            "event": esc.get("event"),
            "parent_cid": esc.get("parent_cid"),
            "child_cid": esc.get("child_cid"),
            "reason": esc.get("reason"),
            "recommended_action": esc.get("recommended_action"),
        }
    return norm


def build_autopilot_vectors() -> tuple[ParityVector, ...]:
    """Return the deterministic autopilot parity vector suite."""
    return (
        ParityVector(
            vector_id="silent_parent_with_live_child",
            category="supervisor",
            fixture_spec={"kind": "silent_parent_live_child"},
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="standing_by_cos",
            category="supervisor",
            fixture_spec={"kind": "standing_by_cos"},
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="l0_retired_done_skipped",
            category="supervisor",
            fixture_spec={"kind": "l0_retired_done"},
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="leaf_nudge_and_rescue",
            category="supervisor",
            fixture_spec={"kind": "leaf_nudge_and_rescue"},
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="pid_lockfile_probe",
            category="lockfile",
            fixture_spec={"kind": "pid_lockfile"},
            expected_exit_code=0,
        ),
    )


def _decode_stream(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, (bytes, bytearray)):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _parse_json_object(raw_out: str, raw_err: str, exit_code: int) -> tuple[dict[str, Any] | None, NormalizedOutcome | None]:
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        return None, NormalizedOutcome(
            exit_code=exit_code,
            verdict=None,
            ok=False,
            error=f"invalid_json:{exc.msg}",
            raw_stdout_excerpt=raw_out[:400],
            raw_stderr_excerpt=raw_err[:400],
        )
    if not isinstance(parsed, dict):
        return None, NormalizedOutcome(
            exit_code=exit_code,
            verdict=None,
            ok=False,
            error="json_root_not_object",
            raw_stdout_excerpt=raw_out[:400],
            raw_stderr_excerpt=raw_err[:400],
        )
    return parsed, None


class AutopilotAdapter:
    """Native Pareto oracle adapter for ``HeartbeatSupervisorDaemon``."""

    name = "autopilot"
    thresholds = GateThresholds(
        min_parity_rate=1.0,
        warmup_runs=1,
        measured_runs=1,
    )

    def load_vectors(self, repo_root: Path) -> tuple[ParityVector, ...]:
        """Return deterministic autopilot supervisor and lockfile vectors."""
        del repo_root
        return build_autopilot_vectors()

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        """Populate an isolated workdir fixture for ``vector``."""
        del repo_root
        kind = str(vector.fixture_spec.get("kind") or "")
        builders = {
            "silent_parent_live_child": _prepare_silent_parent_live_child,
            "standing_by_cos": _prepare_standing_by_cos,
            "l0_retired_done": _prepare_l0_retired_done,
            "leaf_nudge_and_rescue": _prepare_leaf_nudge_and_rescue,
            "pid_lockfile": _prepare_pid_lockfile,
        }
        builder = builders.get(kind)
        if builder is not None:
            builder(workdir)

    def build_baseline_cmd(
        self, repo_root: Path, workdir: Path, vector: ParityVector
    ) -> list[str]:
        """Build the Python baseline command for ``vector``."""
        del repo_root
        if vector.category == "lockfile":
            return [sys.executable, "-B", "-c", _PID_LOCK_PROBE, str(workdir)]
        return [sys.executable, "-B", "-c", _SUPERVISOR_PROBE, str(workdir), str(FIXED_NOW)]

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        """Build the candidate executable command for ``vector``."""
        exe_str = str(candidate_exe)
        prefix = [sys.executable, "-B", exe_str] if exe_str.endswith(".py") else [exe_str]
        if vector.category == "lockfile":
            return [*prefix, "--mode", "pid_lockfile_probe", "--repo", str(workdir), *vector.args]
        return [
            *prefix,
            "--once",
            "--dry-run",
            "--json",
            "--repo",
            str(workdir),
            "--shifts-dir",
            str(workdir / ".ops" / "shifts"),
            *vector.args,
        ]

    def normalize(
        self,
        exit_code: int,
        stdout: bytes | str,
        stderr: bytes | str,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome:
        """Normalize supervisor or lockfile probe JSON into a deterministic verdict."""
        raw_out = _decode_stream(stdout)
        raw_err = _decode_stream(stderr)
        parsed, failure = _parse_json_object(raw_out, raw_err, exit_code)
        if failure is not None or parsed is None:
            return failure  # type: ignore[return-value]
        cleaned = _replace_workdir_prefix(parsed, _workdir_prefixes(workdir))
        if vector.category == "lockfile":
            verdict: dict[str, Any] = {
                "exit_code": exit_code,
                "mode": cleaned.get("mode"),
                "live_pid_alive": cleaned.get("live_pid_alive"),
                "stale_pid_alive": cleaned.get("stale_pid_alive"),
                "stale_reclaimed": cleaned.get("stale_reclaimed"),
            }
        else:
            raw_actions = cleaned.get("actions") or []
            norm_actions = sorted(
                (_normalize_action(a) for a in raw_actions if isinstance(a, dict)),
                key=lambda row: (row["cid"], row["action"]),
            )
            verdict = {
                "exit_code": exit_code,
                "scanned_cards": cleaned.get("scanned_cards"),
                "actions": norm_actions,
            }
        expected = vector.expected_exit_code
        ok = True if expected is None else (exit_code == expected)
        err = None if ok else f"exit_code_mismatch:{exit_code}!={expected}"
        return NormalizedOutcome(
            exit_code=exit_code,
            verdict=verdict,
            ok=ok,
            error=err,
            raw_stdout_excerpt=raw_out[:400],
            raw_stderr_excerpt=raw_err[:400],
        )


register_native_adapter(AutopilotAdapter())
