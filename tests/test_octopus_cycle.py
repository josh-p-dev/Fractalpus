from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "benchmarks" / "rsi" / "octopus_cycle.py"

EXPECTED_STAGES = [
    "stage1_frontier_b",
    "stage2_sim_b",
    "stage3_grand_exp_b",
    "stage4_feedback_rerank_c",
    "stage4_sim_c",
    "stage4_grand_exp_c",
    "stage4_ablation_c",
    "story",
]


def _make_stub_scripts(
    tmp_path: Path,
    *,
    c_cap: float = 0.4,
    c_fail: float = 0.1,
    abl_cap: float = 0.1,
    abl_fail: float = 0.3,
    fail_sim_once: bool = False,
) -> dict[str, Path]:
    counter_file = tmp_path / "stub_calls.log"
    frontier_script = tmp_path / "stub_frontier.py"
    sim_script = tmp_path / "stub_sim.py"
    grand_exp_script = tmp_path / "stub_grand_exp.py"

    frontier_script.write_text(
        f"""
import argparse, json
from pathlib import Path

with open({str(counter_file)!r}, "a", encoding="utf-8") as f:
    f.write("frontier\\n")

p = argparse.ArgumentParser()
p.add_argument("--issues-json", required=True)
p.add_argument("--since", default="v2.12.0")
p.add_argument("--feedback-json", default=None)
p.add_argument("--format", default="json")
args = p.parse_args()

if args.feedback_json:
    hypotheses = [
        {{"issue_number": 102, "issue_title": "Discovery C", "matched_primitives": ["ci_triage"], "score": 0.95}},
        {{"issue_number": 101, "issue_title": "Problem B", "matched_primitives": ["graveyard_recall"], "score": 0.2}},
    ]
else:
    hypotheses = [
        {{"issue_number": 101, "issue_title": "Problem B", "matched_primitives": ["graveyard_recall"], "score": 0.9}},
        {{"issue_number": 102, "issue_title": "Discovery C", "matched_primitives": ["ci_triage"], "score": 0.5}},
    ]

print(json.dumps({{"hypotheses": hypotheses}}))
""",
        encoding="utf-8",
    )

    sim_script.write_text(
        f"""
import argparse, json, sys

with open({str(counter_file)!r}, "a", encoding="utf-8") as f:
    f.write("sim\\n")

p = argparse.ArgumentParser()
p.add_argument("--seed", type=int, default=42)
p.add_argument("--budget", type=int, default=120)
p.add_argument("--regime", default="all")
p.add_argument("--format", default="json")
args = p.parse_args()

if {fail_sim_once!r}:
    print("simulated sim failure", file=sys.stderr)
    sys.exit(3)

print(json.dumps({{"seed": args.seed, "budget": args.budget, "regime": args.regime, "ok": True}}))
""",
        encoding="utf-8",
    )

    grand_exp_script.write_text(
        f"""
import argparse, json
from pathlib import Path

with open({str(counter_file)!r}, "a", encoding="utf-8") as f:
    f.write("grand_exp\\n")

p = argparse.ArgumentParser()
p.add_argument("--json-out", required=True)
p.add_argument("--gen-n-ref", required=True)
p.add_argument("--gen-n1-ref", required=True)
p.add_argument("--repo-root", required=True)
p.add_argument("--evidence-mode", default="simulated")
p.add_argument("--ablate-discovery", default=None)
args = p.parse_args()

if args.ablate_discovery:
    payload = {{
        "capability_delta": {abl_cap!r},
        "failure_delta": {abl_fail!r},
        "cost_delta": 0.05,
        "ablated": args.ablate_discovery,
    }}
else:
    payload = {{
        "capability_delta": {c_cap!r},
        "failure_delta": {c_fail!r},
        "cost_delta": -0.1,
    }}

out = Path(args.json_out)
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(payload), encoding="utf-8")
print(json.dumps(payload))
""",
        encoding="utf-8",
    )

    return {
        "counter": counter_file,
        "frontier": frontier_script,
        "sim": sim_script,
        "grand_exp": grand_exp_script,
    }


def _run_cycle(
    state_dir: Path,
    stubs: dict[str, Path],
    *,
    resume: bool = False,
    fmt: str = "json",
    ablate_discovery: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    cmd = [
        sys.executable,
        str(SCRIPT_PATH),
        "--repo-root",
        str(REPO_ROOT),
        "--state-dir",
        str(state_dir),
        "--frontier-script",
        str(stubs["frontier"]),
        "--sim-script",
        str(stubs["sim"]),
        "--grand-exp-script",
        str(stubs["grand_exp"]),
        "--format",
        fmt,
    ]
    if ablate_discovery is not None:
        cmd.extend(["--ablate-discovery", ablate_discovery])
    if resume:
        cmd.append("--resume")
    return subprocess.run(cmd, env=env, capture_output=True, text=True)


def _read_calls(counter_file: Path) -> list[str]:
    if not counter_file.exists():
        return []
    return [line.strip() for line in counter_file.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_full_end_to_end_cycle_and_distinct_problem_c(tmp_path: Path) -> None:
    stubs = _make_stub_scripts(tmp_path)
    state_dir = tmp_path / "state"

    res = _run_cycle(state_dir, stubs)
    assert res.returncode == 0, f"stderr: {res.stderr}\nstdout: {res.stdout}"

    data: dict[str, Any] = json.loads(res.stdout)
    assert "story_lines" in data and len(data["story_lines"]) == 5
    assert "problem_b" in data
    assert "problem_c" in data
    assert data["problem_c"]["issue_number"] != data["problem_b"]["issue_number"]

    checkpoint_path = state_dir / "checkpoint.json"
    assert checkpoint_path.exists()
    ckpt = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    for stage in EXPECTED_STAGES:
        assert stage in ckpt["stages"]
        assert ckpt["stages"][stage]["status"] == "completed"
        assert stage in ckpt["completed_stages"]


def test_resume_skips_completed_stages_without_reexecuting(tmp_path: Path) -> None:
    stubs = _make_stub_scripts(tmp_path)
    state_dir = tmp_path / "state"

    res1 = _run_cycle(state_dir, stubs)
    assert res1.returncode == 0, res1.stderr
    calls_after_first = len(_read_calls(stubs["counter"]))
    assert calls_after_first > 0

    res2 = _run_cycle(state_dir, stubs, resume=True)
    assert res2.returncode == 0, res2.stderr
    calls_after_resume = len(_read_calls(stubs["counter"]))
    assert calls_after_resume == calls_after_first, "resume must not re-execute completed stage subprocesses"

    ckpt = json.loads((state_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert set(EXPECTED_STAGES).issubset(set(ckpt.get("skipped_stages_on_resume", [])))


def test_ablation_delta_reporting_when_ablation_hurts(tmp_path: Path) -> None:
    stubs = _make_stub_scripts(tmp_path, c_cap=0.5, c_fail=0.1, abl_cap=0.2, abl_fail=0.4)
    state_dir = tmp_path / "state"

    res = _run_cycle(state_dir, stubs, ablate_discovery="ci_failure_triage")
    assert res.returncode == 0, res.stderr

    ckpt = json.loads((state_dir / "checkpoint.json").read_text(encoding="utf-8"))
    ablation = ckpt["stages"]["stage4_ablation_c"]
    assert ablation["causal_link_to_c"] is True
    assert ablation["gain_survived_removal"] is False
    assert ablation["ablation_mode"] == "executed_without_discovery"
    assert abs(ablation["capability_delta_diff"] - 0.3) < 1e-6
    assert abs(ablation["failure_delta_diff"] - 0.3) < 1e-6


def test_honest_refusal_when_gain_survives_removal(tmp_path: Path) -> None:
    stubs = _make_stub_scripts(tmp_path, c_cap=0.3, c_fail=0.1, abl_cap=0.35, abl_fail=0.1)
    state_dir = tmp_path / "state"

    res = _run_cycle(state_dir, stubs)
    assert res.returncode == 0, res.stderr

    data = json.loads(res.stdout)
    ckpt = json.loads((state_dir / "checkpoint.json").read_text(encoding="utf-8"))
    ablation = ckpt["stages"]["stage4_ablation_c"]
    assert ablation["gain_survived_removal"] is True
    assert ablation["ablation_mode"] == "executed_without_discovery"
    assert data.get("refused_sentence")
    assert "REFUSED" in data["refused_sentence"]


def test_honest_failure_handling_records_failed_stage(tmp_path: Path) -> None:
    stubs = _make_stub_scripts(tmp_path, fail_sim_once=True)
    state_dir = tmp_path / "state"

    res = _run_cycle(state_dir, stubs)
    assert res.returncode != 0

    checkpoint_path = state_dir / "checkpoint.json"
    assert checkpoint_path.exists()
    ckpt = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert ckpt["stages"]["stage1_frontier_b"]["status"] == "completed"
    assert ckpt["stages"]["stage2_sim_b"]["status"] == "failed"
    assert "stage2_sim_b" not in ckpt.get("completed_stages", [])


def test_causal_ablation_discrimination_for_problem_c(tmp_path: Path) -> None:
    stubs = _make_stub_scripts(tmp_path, c_cap=0.5, c_fail=0.1, abl_cap=0.2, abl_fail=0.4)

    res_linked = _run_cycle(tmp_path / "state_linked", stubs, ablate_discovery="ci_failure_triage")
    assert res_linked.returncode == 0, res_linked.stderr
    data_linked = json.loads(res_linked.stdout)
    abl_linked = data_linked["ablation"]
    assert abl_linked["causal_link_to_c"] is True
    assert abl_linked["gain_survived_removal"] is False
    assert abl_linked["capability_delta_diff"] > 0
    assert data_linked["refused_sentence"] is None

    for unrelated in ("graveyard_recall", "holdout_gate"):
        res_unrel = _run_cycle(tmp_path / f"state_{unrelated}", stubs, ablate_discovery=unrelated)
        assert res_unrel.returncode == 0, res_unrel.stderr
        data_unrel = json.loads(res_unrel.stdout)
        abl_unrel = data_unrel["ablation"]
        assert abl_unrel["causal_link_to_c"] is False
        assert abl_unrel["gain_survived_removal"] is True
        assert abl_unrel["capability_delta_diff"] == 0.0
        assert abl_unrel["failure_delta_diff"] == 0.0
        assert data_unrel["refused_sentence"] is not None
        assert "REFUSED" in data_unrel["refused_sentence"]


def test_fail_closed_on_unknown_ablate_discovery(tmp_path: Path) -> None:
    stubs = _make_stub_scripts(tmp_path)
    state_dir = tmp_path / "state_unknown"

    res = _run_cycle(state_dir, stubs, ablate_discovery="unknown_probe")
    assert res.returncode != 0
    assert "unsupported --ablate-discovery" in res.stderr
    assert "unknown_probe" in res.stderr
