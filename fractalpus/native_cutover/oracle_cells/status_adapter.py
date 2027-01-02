"""BloodBusCommsParetoAdapter and BloodStatusParetoAdapter for status --json parity."""
from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.manifest import build_domain_argv
from fractalpus.native_cutover.oracle_cells.common import (
    _STATUS_VOLATILE_KEYS,
    DEFAULT_E_VALUE_THRESHOLD,
    GateThresholds,
    NormalizedOutcome,
    ParityVector,
)


def _status_fixtures() -> list[ParityVector]:
    return [
        ParityVector(
            vector_id="bus_01_active_multi_lane",
            category="status_parity",
            fixture_spec={
                "mission": {
                    "schema_version": "1.0",
                    "title": "Active Multi-Lane Wave",
                    "state": "active",
                    "objective": "Verify multi-lane status parity.",
                },
                "lanes": [
                    ("lane-00", "done"),
                    ("lane-01", "done"),
                    ("lane-02", "working"),
                    ("lane-03", "working"),
                    ("lane-04", "stuck"),
                ],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="bus_02_empty_shifts",
            category="status_parity",
            fixture_spec={
                "mission": {
                    "schema_version": "1.0",
                    "title": "Empty Shifts Baseline",
                    "state": "idle",
                    "objective": "Verify empty shifts directory parity.",
                },
                "lanes": [],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="bus_03_all_completed_lanes",
            category="status_parity",
            fixture_spec={
                "mission": {
                    "schema_version": "1.0",
                    "title": "Completed Wave",
                    "state": "done",
                    "objective": "Verify all-done lanes parity.",
                },
                "lanes": [
                    ("lane-00", "done"),
                    ("lane-01", "done"),
                    ("lane-02", "done"),
                    ("lane-03", "done"),
                ],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="bus_04_blocked_and_stuck_lanes",
            category="status_parity",
            fixture_spec={
                "mission": {
                    "schema_version": "1.0",
                    "title": "Blocked And Stuck Wave",
                    "state": "blocked",
                    "objective": "Verify blocked and stuck lane parity.",
                },
                "lanes": [
                    ("lane-00", "working"),
                    ("lane-01", "blocked"),
                    ("lane-02", "stuck"),
                    ("lane-03", "stuck"),
                ],
            },
            expected_exit_code=0,
        ),
    ]


def _strip_status_volatiles(obj: Any, workdir_str: str) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): _strip_status_volatiles(v, workdir_str)
            for k, v in obj.items()
            if str(k) not in _STATUS_VOLATILE_KEYS
        }
    if isinstance(obj, list):
        return [_strip_status_volatiles(item, workdir_str) for item in obj]
    if isinstance(obj, str) and workdir_str:
        norm = obj.replace("\\", "/")
        wd_norm = workdir_str.replace("\\", "/")
        if wd_norm in norm:
            return norm.replace(wd_norm, "<WORKDIR>")
    return obj


class BloodBusCommsParetoAdapter:
    """NativeParetoOracle adapter for Blood ``fractalpus-bus-comms status --json``."""

    name: str = "bus_comms"
    thresholds: GateThresholds = GateThresholds(
        max_median_ms=25.0,
        min_parity_rate=1.0,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        warmup_runs=1,
        measured_runs=6,
    )

    def load_vectors(self, repo_root: Path) -> Sequence[ParityVector]:
        del repo_root
        return _status_fixtures()

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        del repo_root
        ops_dir = Path(workdir) / ".ops"
        shifts_dir = ops_dir / "shifts"
        shifts_dir.mkdir(parents=True, exist_ok=True)

        spec = vector.fixture_spec
        mission = spec.get("mission") or {
            "schema_version": "1.0",
            "title": "Parity Mission",
            "state": "active",
        }
        (ops_dir / "MISSION.json").write_text(
            json.dumps(mission, indent=2), encoding="utf-8"
        )
        (ops_dir / "CURRENT.md").write_text(
            f"# Current State\nFixture: {vector.vector_id}\n", encoding="utf-8"
        )
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"schema_version": "1.0", "mode": "adaptive"}, indent=2),
            encoding="utf-8",
        )
        for idx, (lane_id, status) in enumerate(spec.get("lanes") or ()):
            card = {
                "schema_version": "1.0",
                "shift_id": lane_id,
                "lane": lane_id,
                "status": status,
                "model": "synthetic-fixture-model",
                "cost_usd": round(0.01 * (idx + 1), 4),
                "ts_utc": f"2026-12-26T00:{idx:02d}:00Z",
                "summary": f"Synthetic {lane_id} in state {status}",
            }
            (shifts_dir / f"{lane_id}.json").write_text(
                json.dumps(card, indent=2), encoding="utf-8"
            )

    def build_baseline_cmd(
        self, repo_root: Path, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        # Ensure repo_root is on sys.path even when PYTHONPATH is cleared by the harness.
        snippet = (
            "import sys;"
            f"sys.path.insert(0, {str(Path(repo_root).resolve())!r});"
            "from fractalpus.status_reader import main;"
            "raise SystemExit(main(sys.argv[1:]))"
        )
        return [
            sys.executable,
            "-B",
            "-c",
            snippet,
            "--json",
            "--repo",
            str(workdir),
            "--shifts-dir",
            str(Path(workdir) / ".ops" / "shifts"),
        ]

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        return build_domain_argv(
            candidate_exe,
            "bus_comms",
            [
                "status",
                "--json",
                "--repo",
                str(workdir),
                "--ops-dir",
                str(Path(workdir) / ".ops"),
                "--shifts-dir",
                str(Path(workdir) / ".ops" / "shifts"),
            ],
        )

    def normalize(
        self,
        exit_code: int,
        stdout: bytes,
        stderr: bytes,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome:
        del vector
        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        if exit_code != 0 or not out_text:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error=f"status_failed:rc={exit_code}",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )
        try:
            raw = json.loads(out_text)
        except (ValueError, TypeError) as exc:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error=f"invalid_json:{exc}",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )
        cleaned = _strip_status_volatiles(raw, str(workdir))
        lanes_raw = cleaned.get("lanes") if isinstance(cleaned, dict) else []
        lanes_list = lanes_raw if isinstance(lanes_raw, list) else []
        state_counts: dict[str, int] = {}
        for lane in lanes_list:
            if isinstance(lane, dict):
                st = str(lane.get("status") or "unknown").strip().lower()
                state_counts[st] = state_counts.get(st, 0) + 1
        mission_raw = cleaned.get("mission") if isinstance(cleaned, dict) else {}
        mission_norm = (
            {
                "title": mission_raw.get("title"),
                "state": mission_raw.get("state"),
            }
            if isinstance(mission_raw, dict)
            else {}
        )
        progress_raw = cleaned.get("progress") if isinstance(cleaned, dict) else {}
        progress_norm = (
            {
                "total": progress_raw.get("total"),
                "done": progress_raw.get("done"),
                "working": progress_raw.get("working"),
                "stuck": progress_raw.get("stuck"),
            }
            if isinstance(progress_raw, dict)
            else {}
        )
        blockers_raw = cleaned.get("blockers") if isinstance(cleaned, dict) else []
        blockers_count = len(blockers_raw) if isinstance(blockers_raw, list) else 0
        verdict = {
            "schema_version": cleaned.get("schema_version") if isinstance(cleaned, dict) else None,
            "mission": mission_norm,
            "progress": progress_norm,
            "lane_count": len(lanes_list),
            "lane_states": dict(sorted(state_counts.items())),
            "blockers_count": blockers_count,
        }
        return NormalizedOutcome(
            exit_code=exit_code,
            verdict=verdict,
            ok=True,
            raw_stdout_excerpt=out_text[:240],
            raw_stderr_excerpt=err_text[:240],
        )


class BloodStatusParetoAdapter(BloodBusCommsParetoAdapter):
    """NativeParetoOracle adapter for unified Blood ``fractalpus-native status --json``."""

    name: str = "status"
    thresholds: GateThresholds = GateThresholds(
        max_median_ms=50.0,
        min_parity_rate=1.0,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        warmup_runs=1,
        measured_runs=6,
    )

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        return build_domain_argv(
            candidate_exe,
            "status",
            [
                "--json",
                "--repo",
                str(workdir),
                "--shifts-dir",
                str(Path(workdir) / ".ops" / "shifts"),
            ],
        )
