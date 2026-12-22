from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "grand_experiment_1397.py"

REQUIRED_TOP_LEVEL_KEYS = {
    "schema_version",
    "gen_n_commit",
    "gen_n1_commit",
    "module_presence_diff",
    "equal_budget",
    "per_task_results",
    "summary",
    "curve_verdict",
    "rationale",
    "limitations",
    "evidence_mode",
    "ablated_discovery",
    "verified_outcomes_per_usd",
    "time_to_correct_result",
    "failures",
    "capability_delta",
    "cost_delta",
    "failure_delta",
}

REQUIRED_TASK_SIDE_KEYS = {"score", "passed", "latency_ms", "mode", "notes"}
VALID_VERDICTS = {"accelerating", "plateauing", "regressing", "inconclusive"}


def _load_module():
    spec = importlib.util.spec_from_file_location("grand_experiment_1397", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("gen_n_score", "gen_n1_score", "new_modules", "expected"),
    [
        (0.0, 1.0, 5, "accelerating"),
        (0.8, 0.2, 0, "regressing"),
        (0.6, 0.65, 0, "plateauing"),
        (0.0, 0.5, 0, "inconclusive"),
    ],
)
def test_classify_curve_verdicts(gen_n_score, gen_n1_score, new_modules, expected):
    mod = _load_module()
    verdict, rationale = mod.classify_curve(gen_n_score, gen_n1_score, new_modules)
    assert verdict == expected
    assert isinstance(rationale, str) and len(rationale) > 0


def _make_fixture_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a tiny 2-commit temp git repo that works on shallow CI clones."""
    mod = _load_module()
    source_root = SCRIPT_PATH.parent.parent
    repo = tmp_path / "fixture_repo"
    repo.mkdir()

    def _git(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test Runner")
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    _git("add", "README.md")
    _git("commit", "-m", "gen_n baseline")
    gen_n_ref = _git("rev-parse", "HEAD")

    for relpath in mod.WAVE_II_MODULES:
        src = source_root / relpath
        dst = repo / relpath
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
    _git("add", ".")
    _git("commit", "-m", "gen_n1 wave ii")
    gen_n1_ref = _git("rev-parse", "HEAD")
    return repo, gen_n_ref, gen_n1_ref


def test_cli_json_out_schema_and_symmetry(tmp_path: Path):
    repo, gen_n_ref, gen_n1_ref = _make_fixture_repo(tmp_path)
    out_file = tmp_path / "results.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(repo),
            "--gen-n-ref",
            gen_n_ref,
            "--gen-n1-ref",
            gen_n1_ref,
            "--json-out",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    assert out_file.is_file()

    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert REQUIRED_TOP_LEVEL_KEYS.issubset(data.keys())

    assert data["curve_verdict"] in VALID_VERDICTS
    assert data["evidence_mode"] == "simulated"
    assert data["ablated_discovery"] is None

    equal_budget = data["equal_budget"]
    per_task_results = data["per_task_results"]
    assert isinstance(equal_budget, dict)
    assert isinstance(per_task_results, list)
    assert len(per_task_results) == equal_budget["task_count"] == 5

    for task in per_task_results:
        assert isinstance(task, dict)
        for side in ("gen_n", "gen_n1"):
            assert side in task
            entry = task[side]
            assert isinstance(entry, dict)
            assert REQUIRED_TASK_SIDE_KEYS.issubset(entry.keys())


def test_cli_ablate_discovery(tmp_path: Path):
    repo, gen_n_ref, gen_n1_ref = _make_fixture_repo(tmp_path)
    out_file = tmp_path / "ablated.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(repo),
            "--gen-n-ref",
            gen_n_ref,
            "--gen-n1-ref",
            gen_n1_ref,
            "--ablate-discovery",
            "graveyard_recall",
            "--json-out",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    assert out_file.is_file()

    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["ablated_discovery"] == "graveyard_recall"
    assert data["failures"]["gen_n1"] >= 1

    matching = [
        task
        for task in data["per_task_results"]
        if task.get("task_id") == "graveyard_recall"
        or task.get("name") == "graveyard_recall"
        or task.get("discovery") == "graveyard_recall"
        or "graveyard_recall" in json.dumps(task)
    ]
    assert matching, "expected graveyard_recall task in per_task_results"
    task = matching[0]
    assert task["gen_n1"]["mode"] == "ablated"
    assert task["gen_n1"]["passed"] is False
