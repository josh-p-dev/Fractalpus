"""BloodAutopilotParetoAdapter and formal proof inspection cell."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.manifest import build_domain_argv
from fractalpus.native_cutover.oracle_cells.common import (
    _AUTOPILOT_FIXED_NOW,
    DEFAULT_E_VALUE_THRESHOLD,
    GateThresholds,
    NormalizedOutcome,
    ParityVector,
)
from fractalpus.native_cutover.oracle_cells.compiler import (
    _prune_and_remove_db,
    discover_blood_compiler,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _autopilot_fixtures() -> list[ParityVector]:
    return [
        ParityVector(
            vector_id="ap_01_waiting_parent_and_live_child",
            category="autopilot_parity",
            fixture_spec={
                "cards": {
                    "01_l1_parent.json": {
                        "cid": "cid-l1-parent",
                        "parent_cid": "",
                        "level": "L1",
                        "role": "domain_lead",
                        "status": "running",
                        "run_state": "waiting",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 300,
                    },
                    "02_l2_active_child.json": {
                        "cid": "cid-l2-active",
                        "parent_cid": "cid-l1-parent",
                        "level": "L2",
                        "role": "feature_coord",
                        "status": "running",
                        "run_state": "working",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 30,
                    },
                },
                "pre_nudged_cids": [],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="ap_02_standing_by_cos_and_done_skipped",
            category="autopilot_parity",
            fixture_spec={
                "cards": {
                    "01_cos.json": {
                        "cid": "cid-cos",
                        "parent_cid": "",
                        "level": "L1",
                        "role": "chief_of_staff",
                        "status": "standing_by",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": True,
                        "canceled": False,
                        "silence_age_sec": 400,
                    },
                    "02_done.json": {
                        "cid": "cid-done",
                        "parent_cid": "",
                        "level": "L3",
                        "role": "worker",
                        "status": "done",
                        "done": True,
                        "active": False,
                        "silence_age_sec": 500,
                    },
                },
                "pre_nudged_cids": [],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="ap_03_leaf_nudge_150s",
            category="autopilot_parity",
            fixture_spec={
                "cards": {
                    "01_leaf_nudge.json": {
                        "cid": "cid-l3-nudge",
                        "parent_cid": "cid-l2-active",
                        "level": "L3",
                        "role": "worker",
                        "status": "running",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 150,
                    },
                },
                "pre_nudged_cids": [],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="ap_04_full_topology_nudge_and_alert",
            category="autopilot_parity",
            fixture_spec={
                "cards": {
                    "01_l1_parent.json": {
                        "cid": "cid-l1-parent",
                        "parent_cid": "",
                        "level": "L1",
                        "role": "domain_lead",
                        "status": "running",
                        "run_state": "waiting",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 300,
                    },
                    "02_l2_active_child.json": {
                        "cid": "cid-l2-active",
                        "parent_cid": "cid-l1-parent",
                        "level": "L2",
                        "role": "feature_coord",
                        "status": "running",
                        "run_state": "working",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 30,
                    },
                    "03_cos_standing_by.json": {
                        "cid": "cid-cos",
                        "parent_cid": "",
                        "level": "L1",
                        "role": "chief_of_staff",
                        "status": "standing_by",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": True,
                        "canceled": False,
                        "silence_age_sec": 400,
                    },
                    "04_l3_nudge.json": {
                        "cid": "cid-l3-nudge",
                        "parent_cid": "cid-l2-active",
                        "level": "L3",
                        "role": "worker",
                        "status": "running",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 150,
                    },
                    "05_l3_alert.json": {
                        "cid": "cid-l3-alert",
                        "parent_cid": "cid-l2-active",
                        "level": "L3",
                        "role": "worker",
                        "status": "running",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": False,
                        "canceled": True,
                        "silence_age_sec": 260,
                    },
                    "06_inactive_done.json": {
                        "cid": "cid-done",
                        "parent_cid": "cid-l2-active",
                        "level": "L3",
                        "role": "worker",
                        "status": "done",
                        "done": True,
                        "active": False,
                        "silence_age_sec": 500,
                    },
                },
                "pre_nudged_cids": ["cid-l3-alert"],
            },
            expected_exit_code=0,
        ),
    ]


def _normalize_autopilot_action_class(raw_action: str) -> str:
    act = str(raw_action or "").strip().lower()
    if act in {"skip_waiting_on_active_child", "skip_post_child_done_grace"}:
        return "skip_waiting_on_active_child"
    if act == "skip_standing_by":
        return "skip_standing_by"
    if act == "nudge":
        return "nudge"
    if act in {"alert_parent_240s", "rescue", "rescue_sniper", "alert"}:
        return "alert_or_rescue"
    return act


class BloodAutopilotParetoAdapter:
    """NativeParetoOracle adapter for Blood ``fractalpus-autopilot scan``."""

    name: str = "autopilot"
    thresholds: GateThresholds = GateThresholds(
        max_median_ms=25.0,
        min_parity_rate=1.0,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        warmup_runs=1,
        measured_runs=6,
    )

    def load_vectors(self, repo_root: Path) -> Sequence[ParityVector]:
        del repo_root
        return _autopilot_fixtures()

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        del repo_root
        wd = Path(workdir)
        shifts_dir = wd / "shifts"
        inbox_dir = wd / "inbox"
        shifts_dir.mkdir(parents=True, exist_ok=True)
        inbox_dir.mkdir(parents=True, exist_ok=True)

        spec = vector.fixture_spec
        cards = spec.get("cards") or {}
        for filename, card in cards.items():
            card_path = shifts_dir / filename
            card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
            age = int(card.get("silence_age_sec", 0))
            ts = float(_AUTOPILOT_FIXED_NOW - age)
            os.utime(card_path, (ts, ts))

        pre_nudged = list(spec.get("pre_nudged_cids") or ())
        if pre_nudged:
            py_state = {
                "lanes": {
                    cid: {"nudged_at": float(_AUTOPILOT_FIXED_NOW - 140), "nudge_count": 1}
                    for cid in pre_nudged
                }
            }
            (wd / "py_state.json").write_text(
                json.dumps(py_state, indent=2), encoding="utf-8"
            )

    def build_baseline_cmd(
        self, repo_root: Path, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        wd = Path(workdir)
        snippet = (
            "import json, sys;"
            "from pathlib import Path;"
            f"sys.path.insert(0, {str(Path(repo_root).resolve())!r});"
            "from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor, HeartbeatSupervisorDaemon;"
            f"wd = Path({str(wd)!r});"
            "gov = DynamicResourceGovernor(repo_root=wd, min_free_ram_gb=0.0, max_cpu_percent=100.0);"
            "daemon = HeartbeatSupervisorDaemon("
            "repo_root=wd, shifts_dir=wd/'shifts', state_path=wd/'py_state.json', "
            "events_path=wd/'py_events.jsonl', nudge_sec=120, rescue_sec=240, "
            f"dry_run=True, use_jev=False, governor=gov, clock=lambda: {float(_AUTOPILOT_FIXED_NOW)!r}, "
            "active_process_checker=lambda _wt: False);"
            "print(json.dumps(daemon.run_once()))"
        )
        return [sys.executable, "-B", "-c", snippet]

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        wd = Path(workdir)
        return build_domain_argv(
            candidate_exe,
            "autopilot",
            [
                "scan",
                "--shifts-dir",
                str(wd / "shifts"),
                "--inbox-dir",
                str(wd / "inbox"),
                "--now",
                str(_AUTOPILOT_FIXED_NOW),
                "--nudge-sec",
                "120",
                "--rescue-sec",
                "240",
                "--state-file",
                str(wd / "blood_state.json"),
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
        del vector, workdir
        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        if exit_code != 0 or not out_text:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error=f"autopilot_failed:rc={exit_code}",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )
        try:
            first_line = out_text.splitlines()[0]
            raw = json.loads(first_line)
        except (ValueError, TypeError, IndexError) as exc:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error=f"invalid_json:{exc}",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )
        if not isinstance(raw, dict):
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error="non_object_json",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )

        per_cid: dict[str, str] = {}
        for act in raw.get("actions") or ():
            if isinstance(act, dict) and act.get("cid"):
                per_cid[str(act["cid"])] = _normalize_autopilot_action_class(
                    str(act.get("action") or "")
                )

        false_reaps = int(raw.get("false_reaps", 0))
        scanned_cards = int(raw.get("scanned_cards", 0))
        verdict = {
            "scanned_cards": scanned_cards,
            "actions_by_cid": dict(sorted(per_cid.items())),
            "false_reaps": false_reaps,
        }
        ok = exit_code == 0 and false_reaps == 0
        error = None if ok else f"false_reaps={false_reaps}"
        return NormalizedOutcome(
            exit_code=exit_code,
            verdict=verdict,
            ok=ok,
            error=error,
            raw_stdout_excerpt=out_text[:240],
            raw_stderr_excerpt=err_text[:240],
        )


def inspect_autopilot_formal_proofs(
    repo_root: Path,
    *,
    blood_bin: Path | None = None,
    run_blood_test: bool = False,
) -> dict[str, Any]:
    """Inspect ``fractalpus-native/autopilot/verify_tests.blood`` for proved specs."""
    root = Path(repo_root).resolve()
    autopilot_dir = root / "fractalpus-native" / "autopilot"
    verify_file = autopilot_dir / "verify_tests.blood"
    if not verify_file.is_file():
        return {
            "ok": False,
            "verify_file": str(verify_file),
            "proved_markers": 0,
            "test_blocks": 0,
            "blood_test_ran": False,
            "blood_test_passed": None,
            "reason": "verify_tests_missing",
        }

    text = verify_file.read_text(encoding="utf-8", errors="replace")
    proved_markers = len(re.findall(r"verify\.Proof\.Proved\b", text))
    test_blocks = len(re.findall(r'^\s*test\s+"', text, re.MULTILINE))

    result: dict[str, Any] = {
        "ok": proved_markers >= 4 and test_blocks >= 4,
        "verify_file": verify_file.relative_to(root).as_posix(),
        "proved_markers": proved_markers,
        "test_blocks": test_blocks,
        "blood_test_ran": False,
        "blood_test_passed": None,
        "reason": "static_ok" if proved_markers >= 4 else "insufficient_proved_markers",
    }

    if run_blood_test:
        compiler = blood_bin or discover_blood_compiler(root)
        if compiler is None or not Path(compiler).is_file():
            result["ok"] = False
            result["reason"] = "blood_compiler_missing"
            return result
        compiler_path = Path(compiler)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmp_db = Path(tmp) / "autopilot_verify.db"
            try:
                proc = subprocess.run(
                    [
                        str(compiler_path),
                        "test",
                        "--show-output",
                        "--db",
                        str(tmp_db),
                    ],
                    cwd=str(autopilot_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=180,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
                passed_match = re.search(r"\bpassed=(\d+)\b", combined)
                passed_count = int(passed_match.group(1)) if passed_match else 0
                failed_zero = "failed=0" in combined
                test_ok = proc.returncode == 0 and failed_zero and passed_count > 0
                result["blood_test_ran"] = True
                result["blood_test_passed"] = test_ok
                result["blood_test_passed_count"] = passed_count
                result["ok"] = bool(result["ok"] and test_ok)
                result["reason"] = "verified_live" if result["ok"] else "blood_test_failed"
            finally:
                _prune_and_remove_db(compiler_path, tmp_db, cwd=autopilot_dir)

    return result
