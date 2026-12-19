"""Wave 3 physics tests for Issue #37 RSI telemetry in hooks/pcp_recovery_hook.py.

Verifies incremental byte-offset telemetry scanning, anti-monkey-paw invariants,
sidecar ingestion into scripts/rsi_metrics.py without mutating DONE/HANDOFF/registry,
UTF-8 BOM stdin handling under PYTHONUTF8=0, Windows atomic-replace retries,
backward compatibility with v1.1 state files, and O(1) unchanged-file fast-path.

Public repo hygiene: uses `tmp_path` exclusively with zero machine-local paths or secrets.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"

for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pcp_engine  # noqa: E402
import pcp_recovery_hook  # noqa: E402
import rsi_metrics  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate tests from machine-local user configs and ambient env overrides."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "nonexistent_user_config.json"))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    for var in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_LEVEL",
        "PCP_LEVEL",
        "PLUGIN_DATA",
    ):
        monkeypatch.delenv(var, raising=False)


def _append_jsonl(path: Path, records: list[dict[str, Any]], *, bom: bool = False) -> None:
    prefix = b"\xef\xbb\xbf" if bom else b""
    with path.open("ab") as fh:
        for rec in records:
            fh.write(prefix + json.dumps(rec).encode("utf-8") + b"\n")


def _load_state(art_dir: Path) -> dict[str, Any]:
    state_path = art_dir / "scratch" / ".pcp_state.json"
    return json.loads(state_path.read_text(encoding="utf-8-sig"))


def _make_shift_env(
    tmp_path: Path,
    *,
    cid: str = "cid-wave3-test",
    level: str = "L1",
    role: str = "coordinator",
    slot: str = "l1_wave3_test",
    with_done_sentinel: bool = True,
) -> tuple[Path, Path, Path, Path, dict[str, Any]]:
    repo = tmp_path / "repo"
    (repo / ".ops" / "pcp").mkdir(parents=True, exist_ok=True)
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    tr.write_text("", encoding="utf-8")

    ops_dir = tmp_path / "ops_runtime"
    wave_dir = ops_dir / "wave3" / slot
    done_sentinel = ""
    if with_done_sentinel:
        wave_dir.mkdir(parents=True, exist_ok=True)
        done_sentinel = str(wave_dir / "DONE.json")

    pcp_engine.mint_shift_card(
        conversation_id=cid,
        level=level,
        role=role,
        slot=slot,
        parent_conversation_id="cid-parent-l0",
        workspace_root=repo,
        artifact_dir=art,
        done_sentinel=done_sentinel,
        strict_index=True,
    )

    base_payload: dict[str, Any] = {
        "conversationId": cid,
        "transcriptPath": str(tr),
        "artifactDirectoryPath": str(art),
        "cwd": str(repo),
        "invocationNum": 0,
        "initialNumSteps": 0,
    }
    return repo, art, tr, ops_dir, base_payload


def _sidecar_path(ops_dir: Path, slot: str, cid: str) -> Path:
    safe_cid = "".join(ch for ch in cid if ch.isalnum() or ch in ("-", "_"))[:64] or "default"
    return ops_dir / "wave3" / slot / f"manifest_telemetry_{safe_cid}.json"


class TestIncrementalTelemetryAndClassification:
    def test_zero_compaction_incremental_tracking_and_classification(self, tmp_path: Path) -> None:
        _, art, tr, ops_dir, base = _make_shift_env(tmp_path, cid="cid-inc-01", slot="l1_inc")

        # Turn 1: mix of ops and strategy tool calls + BOM prefix + non-command GENERIC (no exit_code)
        _append_jsonl(
            tr,
            [
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": "src/app.py"}},
                        {"name": "search_web", "args": {"query": "fractal topology"}},
                        {"name": "edit_file", "args": {"Path": "hooks/pcp_recovery_hook.py"}},
                        {"name": "write_file", "args": {"Path": ".ops/CURRENT.md"}},
                        {"name": "edit_file", "args": {"Path": "wave3/slot/DONE.json"}},
                        {"name": "write_file", "args": {"Path": "wave3/slot/SHIFT_HANDOFF.json"}},
                        {"name": "invoke_subagent", "args": {"Role": "Verifier"}},
                        {"name": "swarm", "args": {"action": "add", "name": "worker-1"}},
                        {"name": "ask_question", "args": {"questions": []}},
                        {"name": "run_command", "args": {"CommandLine": "python -B scripts/org_bus.py launch-one --slot l2_x"}},
                        {"name": "run_command", "args": {"CommandLine": "python -B scripts/org_bus.py validate --kind done --file DONE.json"}},
                        {"name": "run_command", "args": {"CommandLine": "python -B scripts/gh_board.py transition --issue 37 --status in-progress"}},
                        {"name": "run_command", "args": {"CommandLine": "\"git -C repo status -sb; git diff --stat\""}},
                        {"name": "run_command", "args": {"CommandLine": "gh pr view 42"}},
                    ],
                },
                # Non-command GENERIC results without exit_code must NOT disturb pending_ci_checks
                {"step_index": 3, "source": "MODEL", "type": "GENERIC", "content": "file contents"},
                # Exit codes for the 5 command calls above (all non-CI)
                {"step_index": 4, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
                {"step_index": 5, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
                {"step_index": 6, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
                {"step_index": 7, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
                {"step_index": 8, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
            ],
            bom=True,
        )

        # Zero compactions: hook returns {} while still emitting telemetry sidecar & v1.2 state.
        assert pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=9)) == {}

        state = _load_state(art)
        assert state["schema_version"] == "1.2"
        assert state["compactions"] == 0
        assert state["steps"] == 9
        # ops: .ops/CURRENT.md, DONE.json, SHIFT_HANDOFF.json, org_bus validate, gh_board, git status/diff, gh pr = 7
        assert state["ops_steps"] == 7
        # strategy: read_file, search_web, edit hooks/..., invoke_subagent, swarm, ask_question, org_bus launch-one = 7
        assert state["strategy_steps"] == 7
        assert state["pending_ci_checks"] == []
        assert state["ci_commands_seen"] == 0
        assert state["ci_caught"] is None
        assert state["ci_failed"] is None
        assert state["ci_passed"] is None

        sidecar = _sidecar_path(ops_dir, "l1_inc", "cid-inc-01")
        assert sidecar.is_file()
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        assert payload["schema_version"] == "1.0"
        conv = payload["conversations"][0]
        assert conv["conversation_id"] == "cid-inc-01"
        assert conv["compactions"] == 0
        assert conv["steps"] == 9
        assert conv["ops_steps"] == 7
        assert conv["strategy_steps"] == 7
        assert "ci_caught" not in conv
        assert "ci_failed" not in conv
        assert "ci_passed" not in conv

        # Turn 2: append partial line without newline (deferred), then complete it.
        partial = json.dumps({
            "step_index": 12,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "python -B -m pytest -v"}},
            ],
        })
        with tr.open("ab") as fh:
            fh.write(partial.encode("utf-8"))
        assert pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=9)) == {}
        state_mid = _load_state(art)
        assert state_mid["ops_steps"] == 7  # partial line not yet scanned
        assert state_mid["steps"] == 9

        # Finish the line and add exit_code=0 (bool exit_code ignored before real int)
        with tr.open("ab") as fh:
            fh.write(b"\n")
        _append_jsonl(
            tr,
            [
                {"step_index": True, "source": "MODEL", "type": "GENERIC", "exit_code": True},
                {"step_index": 13, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
            ],
        )
        assert pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=10)) == {}
        state2 = _load_state(art)
        assert state2["steps"] == 13
        assert state2["ops_steps"] == 8
        assert state2["ci_commands_seen"] == 1
        assert state2["ci_passed"] is True
        assert state2["ci_caught"] is False
        assert state2["ci_failed"] is False

    def test_pending_ci_checks_capped_at_64(self, tmp_path: Path) -> None:
        _, art, tr, _, base = _make_shift_env(tmp_path, cid="cid-cap-64", with_done_sentinel=False)
        calls = [{"name": "run_command", "args": {"CommandLine": f"echo {i}"}} for i in range(70)]
        calls.append({"name": "run_command", "args": {"CommandLine": "python -m unittest"}})
        _append_jsonl(tr, [{"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "tool_calls": calls}])

        assert pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=2)) == {}
        state = _load_state(art)
        assert len(state["pending_ci_checks"]) == 64
        assert state["pending_ci_checks"][-1] is True
        assert state["pending_ci_checks"][0] is False

    def test_transcript_replacement_resets_telemetry_and_checkpoints(self, tmp_path: Path) -> None:
        _, art, tr, ops_dir, base = _make_shift_env(tmp_path, cid="cid-reset-01", slot="l1_reset")
        _append_jsonl(
            tr,
            [
                {
                    "step_index": 10,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "python -m pytest -q"}},
                        {"name": "read_file", "args": {"Path": "README.md"}},
                    ],
                },
                {"step_index": 11, "source": "MODEL", "type": "GENERIC", "exit_code": 1},
                {"step_index": 20, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp1"},
                {"step_index": 40, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp2"},
            ],
        )
        r1 = pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=41))
        assert "injectSteps" in r1
        s1 = _load_state(art)
        assert s1["compactions"] == 2
        assert s1["ci_failed"] is True
        assert s1["ci_failed_count"] == 1
        assert s1["ops_steps"] == 1
        assert s1["strategy_steps"] == 1

        # Replace transcript completely with a shorter fresh session (no CI, 1 checkpoint)
        tr.write_text("", encoding="utf-8")
        _append_jsonl(
            tr,
            [
                {"step_index": 5, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "fresh"},
            ],
        )
        r2 = pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=6))
        msg2 = r2["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "checkpoint_step=5" in msg2

        s2 = _load_state(art)
        assert s2["compactions"] == 1
        assert s2["steps"] == 6
        assert s2["ops_steps"] == 0
        assert s2["strategy_steps"] == 0
        assert s2["ci_commands_seen"] == 0
        assert s2["ci_failed_count"] == 0
        assert s2["ci_caught"] is None
        assert s2["ci_failed"] is None
        assert s2["ci_passed"] is None
        assert s2["injected_checkpoint_ids"] == ["step:5"]

        conv = json.loads(_sidecar_path(ops_dir, "l1_reset", "cid-reset-01").read_text(encoding="utf-8"))["conversations"][0]
        assert "ops_steps" not in conv
        assert "strategy_steps" not in conv
        assert "ci_caught" not in conv


class TestAntiMonkeyPawInvariants:
    def test_unobserved_ci_and_zero_tool_calls_omit_keys(self, tmp_path: Path) -> None:
        _, _, tr, ops_dir, base = _make_shift_env(tmp_path, cid="cid-amp-none", slot="l1_amp_none")
        _append_jsonl(
            tr,
            [{"step_index": 3, "source": "USER", "type": "USER_INPUT", "content": "hello"}],
        )
        pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=4))

        snap = pcp_recovery_hook.build_telemetry_snapshot(_load_state(tmp_path / "art"), "cid-amp-none")
        assert snap["compactions"] == 0
        assert snap["steps"] == 4
        assert "ops_steps" not in snap
        assert "strategy_steps" not in snap
        assert "ci_caught" not in snap
        assert "ci_failed" not in snap
        assert "ci_passed" not in snap

        report = rsi_metrics.build_report(ops_dir)
        assert report["overall"]["ci_catch_rate"]["reported_count"] == 0
        assert report["overall"]["ci_catch_rate"]["source"] == "none"
        assert report["overall"]["ops_to_strategy_ratio"]["method"] == "conversation_proxy"

    def test_passing_ci_reports_explicit_pass(self, tmp_path: Path) -> None:
        _, art, tr, ops_dir, base = _make_shift_env(tmp_path, cid="cid-amp-pass", slot="l1_amp_pass")
        _append_jsonl(
            tr,
            [
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "python -B scripts/check_public_hygiene.py"}},
                    ],
                },
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
            ],
        )
        pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=3))
        state = _load_state(art)
        assert state["ci_passed"] is True
        assert state["ci_caught"] is False
        assert state["ci_failed"] is False

        report = rsi_metrics.build_report(ops_dir)
        ci = report["overall"]["ci_catch_rate"]
        assert ci["source"] == "explicit"
        assert ci["reported_count"] == 1
        assert ci["caught_count"] == 0
        assert ci["value"] == 0.0

    def test_failing_ci_then_passing_rerun_preserves_failure(self, tmp_path: Path) -> None:
        _, art, tr, ops_dir, base = _make_shift_env(tmp_path, cid="cid-amp-catch", slot="l1_amp_catch")
        _append_jsonl(
            tr,
            [
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "python -B -m pytest -v tests/"}},
                    ],
                },
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "exit_code": 1},
            ],
        )
        pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=3))

        # Subsequent passing rerun must NOT clear ci_caught/ci_failed or flip ci_passed to True.
        _append_jsonl(
            tr,
            [
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "python -B -m pytest -v tests/"}},
                    ],
                },
                {"step_index": 4, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
            ],
        )
        pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=5))

        state = _load_state(art)
        assert state["ci_commands_seen"] == 2
        assert state["ci_failed_count"] == 1
        assert state["ci_caught"] is True
        assert state["ci_failed"] is True
        assert state["ci_passed"] is False

        report = rsi_metrics.build_report(ops_dir)
        ci = report["overall"]["ci_catch_rate"]
        assert ci["source"] == "explicit"
        assert ci["reported_count"] == 1
        assert ci["caught_count"] == 1
        assert ci["value"] == 1.0


class TestEndToEndRsiMetricsAndSafety:
    def test_end_to_end_rsi_metrics_and_no_mutation_of_shared_files(self, tmp_path: Path) -> None:
        _, _, tr, ops_dir, base = _make_shift_env(tmp_path, cid="cid-e2e-rsi", slot="l1_e2e_rsi")
        slot_dir = ops_dir / "wave3" / "l1_e2e_rsi"

        done_file = slot_dir / "DONE.json"
        handoff_file = slot_dir / "SHIFT_HANDOFF.json"
        registry_file = ops_dir / "wave3" / "registry.json"

        done_bytes = json.dumps({
            "slot": "l1_e2e_rsi",
            "status": "completed",
            "conversation_id": "cid-e2e-rsi",
            "deliverable_path": "deliverable.md",
            "completed_utc": "2026-12-18T12:10:00Z",
        }, indent=2).encode("utf-8")
        handoff_bytes = json.dumps({
            "conversation_id": "cid-e2e-rsi",
            "shift_id": "l1_e2e_rsi",
            "role_level": "L1",
            "handoff_utc": "2026-12-18T12:09:00Z",
            "trigger_level": "yellow",
            "trigger_reasons": ["compaction"],
        }, indent=2).encode("utf-8")
        registry_bytes = json.dumps({
            "schema_version": "1.0",
            "conversations": [{
                "conversation_id": "cid-e2e-rsi",
                "slot": "l1_e2e_rsi",
                "level": "L1",
                "role": "coordinator",
                "launch_utc": "2026-12-18T12:00:00Z",
            }],
        }, indent=2).encode("utf-8")

        done_file.write_bytes(done_bytes)
        handoff_file.write_bytes(handoff_bytes)
        registry_file.write_bytes(registry_bytes)

        _append_jsonl(
            tr,
            [
                {
                    "step_index": 5,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": "scripts/pcp_engine.py"}},
                        {"name": "edit_file", "args": {"Path": "hooks/pcp_recovery_hook.py"}},
                        {"name": "run_command", "args": {"CommandLine": "gh run list --limit 1"}},
                    ],
                },
                {"step_index": 6, "source": "MODEL", "type": "GENERIC", "exit_code": 1},
                {"step_index": 25, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp"},
            ],
        )

        res = pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=26))
        assert "injectSteps" in res

        # Verify shared files are completely untouched byte-for-byte.
        assert done_file.read_bytes() == done_bytes
        assert handoff_file.read_bytes() == handoff_bytes
        assert registry_file.read_bytes() == registry_bytes

        report = rsi_metrics.build_report(ops_dir)
        ov = report["overall"]
        assert ov["compactions"]["recorded_count"] >= 1
        assert ov["compactions"]["total"] == 1.0
        assert ov["l0_l1_step_efficiency"]["all_steps_recorded_count"] >= 1
        assert ov["l0_l1_step_efficiency"]["step_sources"].get("explicit", 0) >= 1
        assert ov["ops_to_strategy_ratio"]["method"] == "explicit_steps"
        assert ov["ops_to_strategy_ratio"]["ops_value"] == 1.0
        assert ov["ops_to_strategy_ratio"]["strategy_value"] == 2.0
        assert ov["ci_catch_rate"]["source"] == "explicit"
        assert ov["ci_catch_rate"]["caught_count"] == 1

    def test_empty_done_sentinel_writes_only_state_file(self, tmp_path: Path) -> None:
        repo, art, tr, ops_dir, base = _make_shift_env(
            tmp_path, cid="cid-no-sentinel", with_done_sentinel=False
        )
        _append_jsonl(
            tr,
            [
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "git status"}}],
                },
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
            ],
        )
        assert pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=3)) == {}
        assert (art / "scratch" / ".pcp_state.json").is_file()
        assert list(repo.rglob("manifest_telemetry_*.json")) == []
        assert list(art.rglob("manifest_telemetry_*.json")) == []
        assert not ops_dir.exists()

    def test_sidecar_oserror_does_not_break_pcp_recovery(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, art, tr, ops_dir, base = _make_shift_env(tmp_path, cid="cid-ro-ops", slot="l1_ro_ops")
        _append_jsonl(
            tr,
            [{"step_index": 10, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp"}],
        )

        orig_write = pcp_recovery_hook._atomic_write_json

        def _fail_on_sidecar(path: Path, obj: dict[str, Any]) -> None:
            if path.name.startswith("manifest_telemetry_"):
                raise PermissionError("simulated read-only ops dir")
            orig_write(path, obj)

        monkeypatch.setattr(pcp_recovery_hook, "_atomic_write_json", _fail_on_sidecar)

        res = pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=11))
        assert "injectSteps" in res
        assert "checkpoint_step=10" in res["injectSteps"][0]["systemMessage"]["systemMessage"]
        state = _load_state(art)
        assert state["compactions"] == 1
        assert state["telemetry_emitted_sig"] == ""
        assert not _sidecar_path(ops_dir, "l1_ro_ops", "cid-ro-ops").exists()

    def test_subprocess_utf8_bom_under_pythonutf8_0(self, tmp_path: Path) -> None:
        repo, art, tr, ops_dir, base = _make_shift_env(tmp_path, cid="cid-bom-cli", slot="l1_bom_cli")
        _append_jsonl(
            tr,
            [
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "python -B hooks/pcp_recovery_hook.py --self-test"}},
                    ],
                },
                {"step_index": 3, "source": "MODEL", "type": "GENERIC", "exit_code": 0},
                {"step_index": 9, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "bom cp"},
            ],
            bom=True,
        )
        payload = dict(base, initialNumSteps=10)
        raw = b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8")

        env = dict(os.environ)
        env["PLUGIN_ROOT"] = str(REPO_ROOT)
        env["PYTHONUTF8"] = "0"
        env["FRACTALPUS_USER_CONFIG"] = str(tmp_path / "nonexistent_user_config.json")

        proc = subprocess.run(
            [sys.executable, "-B", str(HOOKS_DIR / "pcp_recovery_hook.py")],
            input=raw,
            cwd=str(repo),
            env=env,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode(errors="replace")
        out = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        assert "injectSteps" in out
        assert "checkpoint_step=9" in out["injectSteps"][0]["systemMessage"]["systemMessage"]

        state = _load_state(art)
        assert state["compactions"] == 1
        assert state["ci_passed"] is True
        sidecar = _sidecar_path(ops_dir, "l1_bom_cli", "cid-bom-cli")
        assert sidecar.is_file()
        conv = json.loads(sidecar.read_text(encoding="utf-8"))["conversations"][0]
        assert conv["compactions"] == 1
        assert conv["ci_passed"] is True

    def test_fast_path_unchanged_file_performs_zero_disk_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, _, tr, ops_dir, base = _make_shift_env(tmp_path, cid="cid-fast-01", slot="l1_fast")
        _append_jsonl(
            tr,
            [
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [{"name": "read_file", "args": {"Path": "README.md"}}],
                }
            ],
        )
        payload = dict(base, initialNumSteps=2)
        assert pcp_recovery_hook.handle_pre_invocation(payload) == {}
        assert _sidecar_path(ops_dir, "l1_fast", "cid-fast-01").is_file()

        writes: list[Path] = []
        orig_write = pcp_recovery_hook._atomic_write_json

        def _spy_write(path: Path, obj: dict[str, Any]) -> None:
            writes.append(path)
            orig_write(path, obj)

        monkeypatch.setattr(pcp_recovery_hook, "_atomic_write_json", _spy_write)

        # Identical file size, offset, and initialNumSteps -> strictly zero writes.
        assert pcp_recovery_hook.handle_pre_invocation(payload) == {}
        assert writes == []

        # Increasing initialNumSteps triggers telemetry update.
        assert pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=5)) == {}
        assert len(writes) == 2  # sidecar + .pcp_state.json

    def test_atomic_write_retries_permission_error_and_upgrades_v11(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "retry_target.json"
        attempts = 0
        orig_replace = os.replace

        def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise PermissionError("simulated AV lock")
            orig_replace(src, dst)

        monkeypatch.setattr(os, "replace", _flaky_replace)
        monkeypatch.setattr(pcp_recovery_hook.time, "sleep", lambda _s: None)

        pcp_recovery_hook._atomic_write_json(target, {"ok": True})
        assert attempts == 3
        assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
        assert list(tmp_path.glob("*.tmp")) == []

        # Backward compatibility: v1.1 state upgrades cleanly to v1.2 while preserving injected IDs.
        monkeypatch.setattr(os, "replace", orig_replace)
        _, art, tr, _, base = _make_shift_env(tmp_path, cid="cid-v11", with_done_sentinel=False)
        _append_jsonl(
            tr,
            [{"step_index": 7, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "old"}],
        )
        scan = pcp_engine.scan_transcript_checkpoints(tr)
        state_file = art / "scratch" / ".pcp_state.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            json.dumps({
                "schema_version": "1.1",
                "conversation_id": "cid-v11",
                "transcript_path": str(tr),
                "fingerprint": scan["fingerprint"],
                "last_offset": scan["new_offset"],
                "checkpoint_ids": scan["checkpoint_ids"],
                "injected_checkpoint_ids": scan["checkpoint_ids"],
                "checkpoint_count": 1,
                "rotation_triggered_at_count": 0,
                "last_injected_utc": "2026-12-18T00:00:00Z",
            }),
            encoding="utf-8",
        )
        # Must NOT re-inject old checkpoint, while upgrading state to v1.2.
        assert pcp_recovery_hook.handle_pre_invocation(dict(base, initialNumSteps=8)) == {}
        upgraded = _load_state(art)
        assert upgraded["schema_version"] == "1.2"
        assert upgraded["compactions"] == 1
        assert upgraded["steps"] == 8
        assert upgraded["injected_checkpoint_ids"] == ["step:7"]
