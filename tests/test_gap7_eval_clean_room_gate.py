"""Behavioral tests for live arena_v2 wiring in eval_release_pipeline (Gap 7)."""

from __future__ import annotations

from pathlib import Path

from fractalpus.arena_v2.coevolving_shadow_ring import (
    HOLDOUT_SEAL_SHA256,
    ProbeCandidate,
)
from fractalpus.arena_v2.cross_family_pareto_arena import FixedBudgetSpec
from fractalpus.arena_v2.evalue_bai_router import ArmSpec
from fractalpus.octopus_mesh.eval_release_pipeline import run_arena_eval


def _lifecycle_events_for(result: dict, capability_id: str) -> list[dict]:
    return [
        ev
        for ev in result["ledger_events"]
        if ev.get("capability_id") == capability_id
    ]


def test_run_arena_eval_replaces_retired_frontier_stub_with_live_arena_v2(
    tmp_path: Path,
) -> None:
    """run_arena_eval invokes all 3 live arena_v2 organs and emits SOUND lifecycle."""
    result = run_arena_eval(
        {
            "state_dir": ".eval_state",
            "solver_pass_rate": 0.4,
            "shadow_synth_count": 0,
        },
        repo_root=tmp_path,
    )

    assert "frontier_arena_v2" not in result["organs_invoked"]
    assert "frontier_result" not in result
    assert "arena_v2_shadow_pareto_bai" in result["organs_invoked"]

    ext = result["arena_v2_ring_pareto_bai_result"]
    assert ext["ok"] is True
    assert ext.get("retired") is not True

    shadow = ext["coevolving_shadow_ring"]
    assert shadow["ok"] is True
    assert shadow["holdout_seal_sha256"] == HOLDOUT_SEAL_SHA256
    assert shadow["round_receipt"]["seal_verified"] is True
    assert shadow["round_receipt"]["ratcheted"] is False

    pareto = ext["cross_family_pareto_arena"]
    assert pareto["ok"] is True
    assert pareto["frontier_invariant_ok"] is True
    assert pareto["freeze_state"]["frozen"] is False

    bai = ext["evalue_bai_router"]
    assert bai["ok"] is True
    assert bai["selection"]["arm_id"] in {"baseline", "challenger"}
    assert set(bai["status"]["active_arms"]) == {"baseline", "challenger"}

    events = _lifecycle_events_for(result, "arena_v2_shadow_pareto_bai")
    assert len(events) > 0
    assert any(
        ev.get("outcome_label") == "SOUND" or ev.get("detail", {}).get("outcome_label") == "SOUND"
        for ev in events
    )


def test_run_arena_eval_exercises_shadow_pareto_and_bai_end_to_end(
    tmp_path: Path,
) -> None:
    """End-to-end inputs flow through shadow ring, pareto LCB dominance, and BAI."""
    budget = FixedBudgetSpec(
        budget_id="gap7-budget-v1",
        task_ids=("t1", "t2", "t3"),
        max_tasks=3,
        seed=7,
    )
    good_probe = ProbeCandidate(
        probe_id="gap7-probe-1",
        target_path="shadow_probes/example.py",
        diff_text="--- a/shadow_probes/example.py\n+++ b/shadow_probes/example.py\n@@ -1 +1 @@\n-return 0\n+return 1\n",
        before_text="def f(x):\n    return 0\n",
        after_text="def f(x):\n    return 1\n",
        probe_fn=lambda target: target.get("ok") is True,
        baseline_target={"ok": True},
        mutant_targets=(("m1", {"ok": False}),),
        difficulty_tier=2,
        bug_kind="boundary_condition",
    )
    result = run_arena_eval(
        {
            "state_dir": ".eval_state",
            "solver_pass_rate": 0.92,
            "saturation_threshold": 0.85,
            "shadow_synth_count": 0,
            "candidate_probes": [good_probe],
            "pareto_budget": budget,
            "pareto_n_resamples": 100,
            "pareto_candidates": [
                {
                    "candidate_id": "cand-strong",
                    "family": "family-a",
                    "per_task_objectives": {
                        "t1": {"quality": 0.9, "speed": 0.8},
                        "t2": {"quality": 0.95, "speed": 0.85},
                        "t3": {"quality": 0.92, "speed": 0.82},
                    },
                    "train_score": 0.92,
                    "holdout_score": 0.90,
                },
                {
                    "candidate_id": "cand-dominated",
                    "family": "family-b",
                    "per_task_objectives": {
                        "t1": {"quality": 0.5, "speed": 0.4},
                        "t2": {"quality": 0.55, "speed": 0.45},
                        "t3": {"quality": 0.52, "speed": 0.42},
                    },
                    "train_score": 0.52,
                    "holdout_score": 0.50,
                },
            ],
            "bai_arms": [
                ArmSpec(arm_id="arm-fast", kind="candidate", unit_cost=1.0),
                ArmSpec(arm_id="arm-slow", kind="candidate", unit_cost=2.0),
            ],
            "bai_observations": [
                ("arm-fast", 1.0),
                ("arm-fast", 1.0),
                ("arm-slow", 0.0),
                ("arm-slow", 0.0),
            ],
        },
        repo_root=tmp_path,
    )

    ext = result["arena_v2_ring_pareto_bai_result"]
    assert ext["ok"] is True

    shadow_receipt = ext["coevolving_shadow_ring"]["round_receipt"]
    assert shadow_receipt["ratcheted"] is True
    assert shadow_receipt["previous_difficulty"] == 1
    assert shadow_receipt["new_difficulty"] == 2
    assert "gap7-probe-1" in shadow_receipt["admitted_probes"]

    pareto = ext["cross_family_pareto_arena"]
    assert pareto["frontier_ids"] == ["cand-strong"]
    assert pareto["frontier_invariant_ok"] is True
    receipts_by_id = {r["candidate_id"]: r for r in pareto["receipts"]}
    assert receipts_by_id["cand-strong"]["promoted"] is True
    assert receipts_by_id["cand-dominated"]["promoted"] is False
    assert receipts_by_id["cand-dominated"]["decision"] == "REJECTED"
    assert "cand-strong" in receipts_by_id["cand-dominated"]["dominated_by"]

    bai = ext["evalue_bai_router"]
    assert bai["observation_count"] == 4
    assert bai["status"]["total_pulls"] == 4
    assert bai["status"]["arm_stats"]["arm-fast"]["empirical_mean"] == 1.0
    assert bai["status"]["arm_stats"]["arm-slow"]["empirical_mean"] == 0.0


def test_run_arena_eval_marks_unsound_on_holdout_gap_freeze(tmp_path: Path) -> None:
    """Holdout-gap auto-freeze fails closed and emits UNSOUND lifecycle event."""
    result = run_arena_eval(
        {
            "state_dir": ".eval_state",
            "pareto_candidates": [
                {
                    "candidate_id": "cand-overfit",
                    "family": "family-x",
                    "per_task_objectives": {
                        "t1": {"quality": 0.99},
                        "t2": {"quality": 0.98},
                    },
                    "train_score": 0.99,
                    "holdout_score": 0.40,
                }
            ],
        },
        repo_root=tmp_path,
    )

    ext = result["arena_v2_ring_pareto_bai_result"]
    assert ext["ok"] is False
    assert ext["cross_family_pareto_arena"]["ok"] is False
    assert ext["cross_family_pareto_arena"]["freeze_state"]["frozen"] is True
    assert ext["cross_family_pareto_arena"]["receipts"][0]["decision"] == "FROZEN"

    assert result["outcome_label"] == "UNSOUND"
    events = _lifecycle_events_for(result, "arena_v2_shadow_pareto_bai")
    assert len(events) > 0
    assert any(
        ev.get("outcome_label") == "UNSOUND" or ev.get("detail", {}).get("outcome_label") == "UNSOUND"
        for ev in events
    )


def test_run_arena_eval_marks_unsound_on_tampered_holdout_seal(
    tmp_path: Path,
) -> None:
    """Tampered holdout seal raises HoldoutIsolationViolation and emits UNSOUND."""
    bad_seal = "0" * 64
    result = run_arena_eval(
        {
            "state_dir": ".eval_state",
            "holdout_seal_sha256": bad_seal,
        },
        repo_root=tmp_path,
    )

    ext = result["arena_v2_ring_pareto_bai_result"]
    assert ext["ok"] is False
    assert "HoldoutIsolationViolation" in ext["error"]
    assert result["outcome_label"] == "UNSOUND"


def _make_clean_room_report(
    *,
    overall_pass: bool = True,
    gate_passed: bool = True,
    skipped_count: int = 0,
    unobserved_count: int = 0,
    fault_status: str = "passed",
    live_status: str = "passed",
) -> dict:
    return {
        "overall_pass": overall_pass,
        "gate_passed": gate_passed,
        "skipped_count": skipped_count,
        "unobserved_count": unobserved_count,
        "fault_injection_results": [
            {"name": "capabilities_cli_probe", "status": fault_status}
        ],
        "live_results": [
            {"name": "live_host_bus_cli_probe", "status": live_status}
        ],
    }


def test_run_clean_room_acceptance_gate_missing_wheel_and_script(
    tmp_path: Path,
) -> None:
    """run_clean_room_acceptance_gate fails closed when wheel or script is missing."""
    import pytest

    from fractalpus.release_train import run_clean_room_acceptance_gate

    missing_wheel = tmp_path / "fractalpus-0.0.0-py3-none-any.whl"
    with pytest.raises(RuntimeError, match="missing wheel"):
        run_clean_room_acceptance_gate(missing_wheel, repo_root=tmp_path)

    real_wheel = tmp_path / "fractalpus-1.0.0-py3-none-any.whl"
    real_wheel.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    fake_script = tmp_path / "scripts" / "clean_room_acceptance.py"
    fake_script.parent.mkdir(parents=True, exist_ok=True)
    fake_script.write_text("# stub\n", encoding="utf-8")

    from fractalpus.train_autopilot import CommandResult

    # Non-zero exit code fails closed even if script exists.
    def _fail_runner(_cmd: list[str], _cwd: str | None) -> CommandResult:
        return CommandResult(returncode=1, stdout="", stderr="gate failed")

    with pytest.raises(RuntimeError, match="exit=1"):
        run_clean_room_acceptance_gate(
            real_wheel, repo_root=tmp_path, runner=_fail_runner
        )


def test_run_clean_room_acceptance_gate_rejects_skipped_unobserved_and_bad_json(
    tmp_path: Path,
) -> None:
    """Fail closed on skipped, UNOBSERVED, or non-dict report even when rc==0."""
    import json

    import pytest

    from fractalpus.release_train import run_clean_room_acceptance_gate
    from fractalpus.train_autopilot import CommandResult

    wheel = tmp_path / "fractalpus-1.0.0-py3-none-any.whl"
    wheel.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    script = tmp_path / "scripts" / "clean_room_acceptance.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# stub\n", encoding="utf-8")

    def _runner_writing(payload: object):
        def _run(cmd: list[str], _cwd: str | None) -> CommandResult:
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_text(
                json.dumps(payload), encoding="utf-8"
            )
            return CommandResult(returncode=0, stdout="", stderr="")

        return _run

    # Skipped count > 0 must fail closed even if overall_pass/gate_passed claim True.
    with pytest.raises(RuntimeError, match="skipped=1"):
        run_clean_room_acceptance_gate(
            wheel,
            repo_root=tmp_path,
            runner=_runner_writing(_make_clean_room_report(skipped_count=1)),
        )

    # UNOBSERVED criterion in fault_injection_results must fail closed.
    with pytest.raises(RuntimeError, match="UNOBSERVED"):
        run_clean_room_acceptance_gate(
            wheel,
            repo_root=tmp_path,
            runner=_runner_writing(
                _make_clean_room_report(
                    unobserved_count=1, fault_status="UNOBSERVED"
                )
            ),
        )

    # UNOBSERVED criterion in live_results must fail closed.
    with pytest.raises(RuntimeError, match="UNOBSERVED"):
        run_clean_room_acceptance_gate(
            wheel,
            repo_root=tmp_path,
            runner=_runner_writing(
                _make_clean_room_report(live_status="UNOBSERVED")
            ),
        )

    # Non-dict JSON report must raise TypeError.
    with pytest.raises(TypeError, match="JSON object"):
        run_clean_room_acceptance_gate(
            wheel,
            repo_root=tmp_path,
            runner=_runner_writing(["not", "a", "dict"]),
        )


def test_run_clean_room_acceptance_gate_passes_on_valid_report(
    tmp_path: Path,
) -> None:
    """Valid passing report with zero skipped/UNOBSERVED criteria returns ok=True."""
    import json

    from fractalpus.release_train import run_clean_room_acceptance_gate
    from fractalpus.train_autopilot import CommandResult

    wheel = tmp_path / "fractalpus-1.0.0-py3-none-any.whl"
    wheel.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    script = tmp_path / "scripts" / "clean_room_acceptance.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# stub\n", encoding="utf-8")

    captured_cmd: list[str] = []

    def _ok_runner(cmd: list[str], _cwd: str | None) -> CommandResult:
        captured_cmd.extend(cmd)
        out_idx = cmd.index("--out") + 1
        Path(cmd[out_idx]).write_text(
            json.dumps(_make_clean_room_report()), encoding="utf-8"
        )
        return CommandResult(returncode=0, stdout="", stderr="")

    receipt = run_clean_room_acceptance_gate(
        wheel, repo_root=tmp_path, runner=_ok_runner
    )
    assert receipt["ok"] is True
    assert receipt["gate_passed"] is True
    assert receipt["overall_pass"] is True
    assert receipt["skipped_count"] == 0
    assert receipt["unobserved_count"] == 0
    assert "--wheel" in captured_cmd
    assert "--strict-release-gate" in captured_cmd
    assert "--live" in captured_cmd
    assert "mechanistic" in captured_cmd


def test_clean_room_acceptance_strict_gate_fails_closed_on_skipped_or_unobserved(
    tmp_path: Path, monkeypatch
) -> None:
    """clean_room_acceptance.run_acceptance fails closed in strict mode on skipped/UNOBSERVED."""
    import subprocess

    from scripts import clean_room_acceptance as cra

    fake_wheel = tmp_path / "fractalpus-1.0.0-py3-none-any.whl"
    fake_wheel.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    def _fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[bytes]:
        joined = " ".join(str(c) for c in cmd)
        if "import fractalpus, pathlib" in joined:
            # Pretend fractalpus imports from inside temp_root/venv.
            venv_idx = cmd[0]
            venv_root = Path(venv_idx).resolve().parent.parent
            return subprocess.CompletedProcess(
                cmd,
                0,
                f"{venv_root / 'Lib' / 'site-packages' / 'fractalpus' / '__init__.py'}\n".encode(),
                b"",
            )
        if "importlib.metadata" in joined:
            return subprocess.CompletedProcess(cmd, 0, b"1.0.0\n", b"")
        if "capabilities" in joined:
            # Force capability probe failure -> skipped_missing_capability in non-strict, failed in strict.
            return subprocess.CompletedProcess(cmd, 1, b"", b"missing cap")
        return subprocess.CompletedProcess(cmd, 0, b"{}", b"")

    monkeypatch.setattr(cra, "_run", _fake_run)
    monkeypatch.setattr(
        cra,
        "_run_wake_liveness_probe",
        lambda *_a, **_kw: {"status": "UNOBSERVED", "live": False},
    )

    # Without --live, strict_release_gate must fail closed with skipped_count >= 1.
    report_no_live = cra.run_acceptance(
        wheel_path=fake_wheel,
        source_dir=None,
        out_path=None,
        live=False,
        strict_release_gate=True,
        keep_temp=False,
        mode="mechanistic",
    )
    assert report_no_live["gate_passed"] is False
    assert report_no_live["overall_pass"] is False
    assert report_no_live["exit_code"] == 1
    assert report_no_live["skipped_count"] >= 1

    # With --live but an UNOBSERVED wake probe, strict_release_gate must fail closed.
    monkeypatch.setattr(
        cra,
        "_run_wake_liveness_probe",
        lambda *_a, **_kw: {"status": "UNOBSERVED", "live": True},
    )
    report_unobserved = cra.run_acceptance(
        wheel_path=fake_wheel,
        source_dir=None,
        out_path=None,
        live=True,
        strict_release_gate=True,
        keep_temp=False,
        mode="mechanistic",
    )
    assert report_unobserved["gate_passed"] is False
    assert report_unobserved["overall_pass"] is False
    assert report_unobserved["exit_code"] == 1


def test_release_workflow_wires_clean_room_gate_between_build_and_publish() -> None:
    """Heavy clean-room acceptance runs in nightly-audits.yml, outside release.yml."""
    import ast
    import re
    import textwrap

    def _unquote(value: str) -> str:
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            return value[1:-1]
        return value

    def _parse_job_steps(workflow_text: str, job_name: str) -> list[dict[str, str]]:
        lines = workflow_text.splitlines()
        in_jobs = False
        jobs_indent = -1
        in_target_job = False
        job_indent = -1
        in_steps = False
        steps_indent = -1
        item_indent = -1
        key_indent = -1
        steps: list[dict[str, str]] = []
        current: dict[str, str] | None = None
        i = 0

        while i < len(lines):
            raw = lines[i]
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                i += 1
                continue
            indent = len(raw) - len(raw.lstrip(" "))

            if not in_jobs:
                if stripped == "jobs:":
                    in_jobs = True
                    jobs_indent = indent
                i += 1
                continue

            if indent <= jobs_indent:
                break

            if not in_target_job:
                if stripped == f"{job_name}:":
                    in_target_job = True
                    job_indent = indent
                i += 1
                continue

            if indent <= job_indent:
                break

            if not in_steps:
                if stripped == "steps:":
                    in_steps = True
                    steps_indent = indent
                i += 1
                continue

            if indent <= steps_indent:
                break

            if stripped.startswith("- ") and (item_indent == -1 or indent == item_indent):
                if current is not None:
                    steps.append(current)
                current = {}
                item_indent = indent
                item_content = stripped[2:].strip()
                key_indent = indent + 2
                if ":" in item_content:
                    k, v = item_content.split(":", 1)
                    k = k.strip()
                    v = v.strip()
                    if v in ("|", "|-", "|+", ">", ">-", ">+"):
                        block_lines: list[str] = []
                        i += 1
                        while i < len(lines):
                            braw = lines[i]
                            bstripped = braw.strip()
                            bindent = len(braw) - len(braw.lstrip(" "))
                            if bstripped and bindent <= item_indent:
                                break
                            block_lines.append(braw)
                            i += 1
                        if k in ("name", "run"):
                            current[k] = textwrap.dedent("\n".join(block_lines))
                        continue
                    if k in ("name", "run"):
                        current[k] = _unquote(v)
                i += 1
                continue

            if current is not None and indent == key_indent and ":" in stripped:
                k, v = stripped.split(":", 1)
                k = k.strip()
                v = v.strip()
                if v in ("|", "|-", "|+", ">", ">-", ">+"):
                    block_lines = []
                    i += 1
                    while i < len(lines):
                        braw = lines[i]
                        bstripped = braw.strip()
                        bindent = len(braw) - len(braw.lstrip(" "))
                        if bstripped and bindent <= indent:
                            break
                        block_lines.append(braw)
                        i += 1
                    if k in ("name", "run"):
                        current[k] = textwrap.dedent("\n".join(block_lines))
                    continue
                if k in ("name", "run"):
                    current[k] = _unquote(v)
            i += 1

        if current is not None:
            steps.append(current)
        return steps

    def _parse_embedded_python(step: dict[str, str]) -> ast.Module:
        script = str(step.get("run", ""))
        match = re.search(r"<<'PY'\n(.*?)\nPY\s*$", script, re.DOTALL)
        assert match is not None, f"Expected embedded Python heredoc in step {step.get('name')!r}"
        return ast.parse(match.group(1))

    import yaml

    workflows_dir = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    release_wf = yaml.safe_load((workflows_dir / "release.yml").read_text(encoding="utf-8"))
    release_steps = release_wf["jobs"]["release"]["steps"]
    for step in release_steps:
        run_text = str(step.get("run", ""))
        if "<<'PY'" not in run_text:
            continue
        step_tree = _parse_embedded_python(step)
        step_strings = {
            node.value
            for node in ast.walk(step_tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        assert not step_strings.intersection({"scripts/clean_room_acceptance.py", "clean_room_acceptance.py"})
    prov_step = next(
        s for s in release_steps if s.get("name") == "Generate and verify SHA256SUMS and SLSA provenance manifest"
    )
    prov_tree = _parse_embedded_python(prov_step)
    prov_receipt_keys: set[str] = set()
    for node in ast.walk(prov_tree):
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "manifest" for t in node.targets)
            and isinstance(node.value, ast.Dict)
        ):
            for k, v in zip(node.value.keys, node.value.values):
                if isinstance(k, ast.Constant) and k.value == "predicate" and isinstance(v, ast.Dict):
                    for pk, pv in zip(v.keys, v.values):
                        if isinstance(pk, ast.Constant) and pk.value == "runDetails" and isinstance(pv, ast.Dict):
                            for rk, rv in zip(pv.keys, pv.values):
                                if (
                                    isinstance(rk, ast.Constant)
                                    and rk.value == "verificationReceipts"
                                    and isinstance(rv, ast.Dict)
                                ):
                                    for wk in rv.keys:
                                        if isinstance(wk, ast.Constant) and isinstance(wk.value, str):
                                            prov_receipt_keys.add(wk.value)
    assert prov_receipt_keys == {
        "fastSecurityLeakScan",
        "isolatedVenvDoctorGate",
        "unifiedNativeBloodBinaries",
        "windowsGhostHandsBinaries",
        "zeroDependencyWheelAndSdist",
    }

    nightly_steps = _parse_job_steps(
        (workflows_dir / "nightly-audits.yml").read_text(encoding="utf-8"),
        "nightly-audits",
    )
    names = [str(s.get("name", "")) for s in nightly_steps]
    build_idx = names.index("Build wheel for clean-room acceptance audit")
    gate_idx = names.index("Run clean-room packaged-wheel acceptance gate")
    assert build_idx < gate_idx

    gate_tree = _parse_embedded_python(nightly_steps[gate_idx])
    cmd_args: list[str] = []
    report_keys: set[str] = set()
    for node in ast.walk(gate_tree):
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "cmd" for t in node.targets)
            and isinstance(node.value, ast.List)
        ):
            cmd_args.extend(
                elt.value
                for elt in node.value.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "report"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            report_keys.add(node.args[0].value)

    assert {
        "scripts/clean_room_acceptance.py",
        "--wheel",
        "--strict-release-gate",
        "--live",
    }.issubset(cmd_args)
    assert {"skipped_count", "unobserved_count"}.issubset(report_keys)
