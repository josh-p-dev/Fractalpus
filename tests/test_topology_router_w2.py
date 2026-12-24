"""Wave 2 consolidation tests for fractalpus.topology_router."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus import topology_router as tr  # noqa: E402
from scripts import race_to_router_ingest as rtri  # noqa: E402

LEGACY_SYMBOLS = (
    "TOPOLOGIES",
    "ALLOWED_FEATURE_FIELDS",
    "FORBIDDEN_LEAKAGE_FIELDS",
    "VALID_RISKS",
    "MIN_CALIBRATED_SAMPLES",
    "LeakageError",
    "load_ledger",
    "predict_topology",
    "record_outcome",
    "evaluate_ledger",
    "build_parser",
)

EXISTING_SYMBOLS = (
    "TopologyDecision",
    "LinUCBBandit",
    "classify_dag_shape",
    "route_topology",
    "update_bandit",
    "ARMS",
    "DAG_SHAPES",
)


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.topology_router", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_consolidated_and_existing_symbols_exported() -> None:
    for name in LEGACY_SYMBOLS + EXISTING_SYMBOLS:
        assert hasattr(tr, name), f"Missing expected symbol: {name}"


def test_leakage_guard_raises_on_all_forbidden_fields() -> None:
    for field in tr.FORBIDDEN_LEAKAGE_FIELDS:
        with pytest.raises(tr.LeakageError):
            tr.predict_topology({"files": 1, field: 1})


def test_round_trip_and_cli_subcommands(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"

    pred = tr.predict_topology(
        {
            "files": 1,
            "shared_contracts": 0,
            "prior_art_hit": True,
            "estimated_steps": 5,
            "risk": "low",
        }
    )
    assert pred["topology"] in tr.TOPOLOGIES

    entry = tr.record_outcome(
        ledger,
        task_id="w2-test-1",
        features={
            "files": 1,
            "shared_contracts": 0,
            "prior_art_hit": True,
            "estimated_steps": 5,
            "risk": "low",
        },
        outcomes={
            "flat_dag_successor": 10.0,
            "fractalpus_4tier": 20.0,
            "heterarchy": 30.0,
        },
    )
    assert entry["winner"] == "flat_dag_successor"

    loaded = tr.load_ledger(ledger)
    assert len(loaded) == 1
    assert loaded[0]["task_id"] == "w2-test-1"

    report = tr.evaluate_ledger(ledger)
    assert report["total_races"] == 1
    assert report["hit_rate"] == 1.0

    # CLI: --self-test
    self_test_proc = _run_cli("--self-test")
    assert self_test_proc.returncode == 0, self_test_proc.stderr

    # CLI: predict
    pred_proc = _run_cli(
        "predict",
        "--features-json",
        json.dumps({"files": 1, "shared_contracts": 0, "risk": "low"}),
        "--json",
    )
    assert pred_proc.returncode == 0, pred_proc.stderr
    assert json.loads(pred_proc.stdout)["topology"] in tr.TOPOLOGIES

    # CLI: record
    cli_ledger = tmp_path / "cli_ledger.jsonl"
    rec_proc = _run_cli(
        "record",
        "--ledger",
        str(cli_ledger),
        "--task-id",
        "w2-cli-1",
        "--features-json",
        json.dumps({"files": 1, "shared_contracts": 0, "risk": "low"}),
        "--outcomes-json",
        json.dumps({"flat_dag_successor": 12.0, "fractalpus_4tier": 24.0}),
        "--json",
    )
    assert rec_proc.returncode == 0, rec_proc.stderr
    assert cli_ledger.is_file()

    # CLI: evaluate
    eval_proc = _run_cli("evaluate", "--ledger", str(cli_ledger), "--json")
    assert eval_proc.returncode == 0, eval_proc.stderr
    eval_payload = json.loads(eval_proc.stdout)
    assert eval_payload["total_races"] == 1


def test_race_to_router_ingest_uses_consolidated_router_and_safe_io(
    tmp_path: Path,
) -> None:
    ingest_path = REPO_ROOT / "scripts" / "race_to_router_ingest.py"
    source = ingest_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(ingest_path))

    imported_from_topology_router = False
    raw_write_opens: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "fractalpus":
            if any(alias.name == "topology_router" for alias in node.names):
                imported_from_topology_router = True
        if isinstance(node, ast.ImportFrom) and node.module == "fractalpus.topology_router":
            imported_from_topology_router = True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "open"
        ):
            for arg in node.args[1:]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if "w" in arg.value or "a" in arg.value:
                        raw_write_opens.append(node.lineno)
            for kw in node.keywords:
                if (
                    kw.arg == "mode"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                    and ("w" in kw.value.value or "a" in kw.value.value)
                ):
                    raw_write_opens.append(node.lineno)

    assert imported_from_topology_router, (
        "race_to_router_ingest.py must import from fractalpus.topology_router"
    )
    assert raw_write_opens == [], (
        f"race_to_router_ingest.py must not use raw open(..., 'w'/'a'): lines {raw_write_opens}"
    )

    # Non-live evidence_mode must raise IngestError.
    race_dir = tmp_path / "sim_race"
    for topo in tr.TOPOLOGIES:
        subdir = race_dir / topo
        subdir.mkdir(parents=True, exist_ok=True)
        (subdir / "trace.json").write_text(
            json.dumps(
                {
                    "topology": topo,
                    "elapsed_seconds": 10.0,
                    "tests_exit_code": 0,
                    "evidence_mode": "simulated",
                }
            ),
            encoding="utf-8",
        )
    with pytest.raises(rtri.IngestError):
        rtri.ingest_race(
            race_dir=race_dir,
            ledger_path=tmp_path / "out.jsonl",
            features_arg=json.dumps({"files": 1, "shared_contracts": 0, "risk": "low"}),
        )


def test_legacy_script_deleted() -> None:
    legacy_path = REPO_ROOT / "scripts" / "dispatch_topology_router.py"
    assert not legacy_path.exists(), f"Legacy script still exists: {legacy_path}"


def test_zero_runtime_imports_of_legacy_script() -> None:
    needle = "dispatch_topology_router"
    self_path = Path(__file__).resolve()
    offenders: list[str] = []

    for subdir in ("fractalpus", "scripts", "tests"):
        root = REPO_ROOT / subdir
        if not root.is_dir():
            continue
        for py_file in root.rglob("*.py"):
            if py_file.resolve() == self_path:
                continue
            source = py_file.read_text(encoding="utf-8")
            if needle not in source:
                continue
            tree = ast.parse(source, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if needle in alias.name:
                            offenders.append(f"{py_file}:{node.lineno}")
                elif isinstance(node, ast.ImportFrom):
                    if node.module and needle in node.module:
                        offenders.append(f"{py_file}:{node.lineno}")
                    for alias in node.names:
                        if needle in alias.name:
                            offenders.append(f"{py_file}:{node.lineno}")

    assert offenders == [], f"Unexpected runtime imports of {needle}: {offenders}"
