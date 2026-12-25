"""Behavioral tests for sleep-time autophagy (cement tests, SSOT drift, graveyard antibodies, PR plan, CLI)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fractalpus.consolidation.autophagy import (
    build_entropy_reaper_pr_plan,
    detect_cement_tests,
    emit_graveyard_antibodies,
    run_autophagy_sweep,
    scan_ssot_literal_drift,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_SCRIPT = REPO_ROOT / "scripts" / "sleep_consolidation.py"

DRIFT_URL = "https://api.example-svc.internal/v1/ingest"
DRIFT_MODEL = "gemini-9-test-pro"
DRIFT_SEMVER = "4.2.7"
DRIFT_PRICE = "$0.042/1M"
DRIFT_TUPLE = '("alpha.py", "beta.py", "gamma.py")'


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Autophagy Test")
    return repo


def _commit(repo: Path, files: dict[str, str], message: str) -> None:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _build_fixture_repo(tmp_path: Path) -> Path:
    repo = _init_repo(tmp_path)

    # Initial baseline with canonical SSOT owner (config.py), duplicates in
    # service_a.py / service_b.py, and an immutable rail file containing a duplicate.
    _commit(
        repo,
        {
            "config.py": (
                f'INGEST_URL = "{DRIFT_URL}"\n'
                f'DEFAULT_MODEL = "{DRIFT_MODEL}"\n'
                f'API_VERSION = "{DRIFT_SEMVER}"\n'
                f'RATE_CARD = "{DRIFT_PRICE}"\n'
                f"PIPELINE_FILES = {DRIFT_TUPLE}\n"
            ),
            "service_a.py": (
                f'URL = "{DRIFT_URL}"\n'
                f'MODEL = "{DRIFT_MODEL}"\n'
                f'VERSION = "{DRIFT_SEMVER}"\n'
                f'PRICE = "{DRIFT_PRICE}"\n'
                f"FILES = {DRIFT_TUPLE}\n"
                "def run_a():\n    return 1\n"
            ),
            "service_b.py": (
                f'ENDPOINT = "{DRIFT_URL}"\n'
                f'MODEL_SLUG = "{DRIFT_MODEL}"\n'
                f'SEMVER = "{DRIFT_SEMVER}"\n'
                f'COST = "{DRIFT_PRICE}"\n'
                f"MODULES = {DRIFT_TUPLE}\n"
                "def run_b():\n    return 2\n"
            ),
            "fractalpus/rsi/immutable_rails.py": (
                f'RAIL_URL = "{DRIFT_URL}"\n'
                f'RAIL_MODEL = "{DRIFT_MODEL}"\n'
                "IMMUTABLE_MARKER = True\n"
            ),
            "tests/test_cement.py": "def test_cement():\n    assert 1 == 1\n",
            "tests/test_healthy.py": "def test_healthy():\n    assert 2 == 2\n",
        },
        "chore: initial fixture",
    )

    # Cement test modified across 3 unrelated refactor commits alongside source files.
    _commit(
        repo,
        {
            "service_a.py": (
                f'URL = "{DRIFT_URL}"\n'
                f'MODEL = "{DRIFT_MODEL}"\n'
                f'VERSION = "{DRIFT_SEMVER}"\n'
                f'PRICE = "{DRIFT_PRICE}"\n'
                f"FILES = {DRIFT_TUPLE}\n"
                "def run_a_renamed():\n    return 1\n"
            ),
            "tests/test_cement.py": "def test_cement():\n    assert 1 == 1  # helper A\n",
        },
        "refactor: rename helper A",
    )
    _commit(
        repo,
        {
            "service_b.py": (
                f'ENDPOINT = "{DRIFT_URL}"\n'
                f'MODEL_SLUG = "{DRIFT_MODEL}"\n'
                f'SEMVER = "{DRIFT_SEMVER}"\n'
                f'COST = "{DRIFT_PRICE}"\n'
                f"MODULES = {DRIFT_TUPLE}\n"
                "def run_b():\n    return  2\n"
            ),
            "tests/test_cement.py": "def test_cement():\n    assert (1 == 1)  # formatting\n",
        },
        "refactor: clean formatting",
    )
    _commit(
        repo,
        {
            "service_a.py": (
                f'URL = "{DRIFT_URL}"\n'
                f'MODEL = "{DRIFT_MODEL}"\n'
                f'VERSION = "{DRIFT_SEMVER}"\n'
                f'PRICE = "{DRIFT_PRICE}"\n'
                f"FILES = {DRIFT_TUPLE}\n"
                "def run_a_reorg():\n    return 1\n"
            ),
            "tests/test_cement.py": "def test_cement():\n    assert True  # module B\n",
        },
        "refactor: reorganize module B",
    )

    # Healthy test touched only once in a real bug-fix commit.
    _commit(
        repo,
        {
            "tests/test_healthy.py": (
                "def test_healthy():\n    denom = 1\n    assert 2 / denom == 2\n"
            ),
        },
        "fix: prevent division by zero",
    )

    return repo


def _collect_findings(repo: Path) -> dict:
    return {
        "cement_tests": detect_cement_tests(repo),
        "ssot_drift": scan_ssot_literal_drift(repo),
    }


def test_detect_cement_tests_flags_churn_not_healthy(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    result = detect_cement_tests(repo)
    candidates = result if isinstance(result, list) else result.get("findings", result.get("cement_tests", []))
    by_path = {entry["path"]: entry for entry in candidates}

    assert "tests/test_cement.py" in by_path
    assert by_path["tests/test_cement.py"]["churn_ratio"] >= 0.5
    assert "tests/test_healthy.py" not in by_path


def test_scan_ssot_literal_drift_resolves_canonical_owner(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    drift = scan_ssot_literal_drift(repo)

    raw_text = json.dumps(drift)
    for literal in (DRIFT_URL, DRIFT_MODEL, DRIFT_SEMVER, DRIFT_PRICE, "alpha.py"):
        assert literal in raw_text

    literal_drifts = drift["literal_drifts"]
    assert len(literal_drifts) >= 1
    assert any(d.get("ssot_owner") == "config.py" for d in literal_drifts)
    assert any(len(d.get("refactor_candidates", [])) >= 1 for d in literal_drifts)


def test_emit_graveyard_antibodies_appends_and_is_idempotent(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    ops_dir = tmp_path / ".ops"
    findings = _collect_findings(repo)

    first = emit_graveyard_antibodies(ops_dir, findings, repo_root=repo, dry_run=False)
    assert first["appended_count"] > 0

    graveyard = ops_dir / "graveyard.jsonl"
    assert graveyard.is_file()
    records = [json.loads(line) for line in graveyard.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == first["appended_count"]
    for rec in records:
        assert "scar_id" in rec or "id" in rec
        assert "ttl_days" in rec or "expires_at" in rec or "ttl_waves" in rec

    second = emit_graveyard_antibodies(ops_dir, findings, repo_root=repo, dry_run=False)
    assert second["appended_count"] == 0
    assert second["deduped_count"] > 0


def test_build_entropy_reaper_pr_plan_rejects_immutable_rail(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    ops_dir = tmp_path / ".ops"
    findings = _collect_findings(repo)

    plan = build_entropy_reaper_pr_plan(
        repo,
        findings,
        ops_dir=ops_dir,
        propose_pr=True,
        auto_merge_safe=True,
        dry_run=True,
    )
    rejected = plan["rejected_immutable_rail_candidates"]
    assert len(rejected) >= 1
    assert "immutable_rails.py" in json.dumps(rejected)
    assert plan["auto_merge_safe_allowed"] is False


def test_run_autophagy_sweep_dry_run_is_sealed_and_non_mutating(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    ops_dir = tmp_path / ".ops"
    graveyard = ops_dir / "graveyard.jsonl"

    receipt = run_autophagy_sweep(repo, ops_dir=ops_dir, dry_run=True)
    digest = receipt.get("receipt_sha256") or receipt.get("sha256")
    assert isinstance(digest, str) and len(digest) == 64
    assert not graveyard.exists()


def test_sleep_consolidation_cli_runs_autophagy_and_writes_report(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    report_path = tmp_path / "autophagy_report.json"

    proc = subprocess.run(
        [
            sys.executable,
            str(CLI_SCRIPT),
            "--repo-root",
            str(repo),
            "--ops-dir",
            str(ops_dir),
            "--shifts-dir",
            str(shifts_dir),
            "--arena-mode",
            "skip",
            "--dry-run",
            "--json",
            "--autophagy-out",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert "autophagy" in payload
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert isinstance(report, dict)


def test_detect_cement_tests_skips_deleted_by_default_and_supports_opt_in(
    tmp_path: Path,
) -> None:
    repo = _build_fixture_repo(tmp_path)
    (repo / "tests" / "test_cement.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: remove cement test")

    default_res = detect_cement_tests(repo)
    assert default_res["deleted_test_files_skipped"] >= 1
    default_paths = {entry["path"] for entry in default_res["cement_tests"]}
    assert "tests/test_cement.py" not in default_paths

    opt_in_res = detect_cement_tests(repo, include_deleted=True)
    assert opt_in_res["deleted_test_files_skipped"] == 0
    opt_in_paths = {entry["path"] for entry in opt_in_res["cement_tests"]}
    assert "tests/test_cement.py" in opt_in_paths


def test_scan_ssot_literal_drift_precision_filters_noise_keeps_real(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    sample = (
        "pass_rate = 0.85\n"
        "success_rate = 0.92\n"
        "error_rate = 0.03\n"
        "hit_rate = 0.77\n"
        "cost_weight = 0.42\n"
        'TOOL_NAME = "claude-code"\n'
        'PLUGIN_DIR = "claude-plugin"\n'
        'ROOT_URL = "https://github.com/"\n'
        'REAL_PRICE = "$0.042/1M"\n'
        "TOKEN_COST_USD = 0.123\n"
        'REAL_MODEL = "gemini-9-test-pro"\n'
        'REAL_API_URL = "https://api.example-svc.internal/v1/ingest"\n'
    )
    _commit(
        repo,
        {
            "mod_a.py": sample,
            "mod_b.py": sample,
        },
        "chore: add precision fixture modules",
    )

    drift = scan_ssot_literal_drift(repo)
    found = {(d["kind"], d["value"]) for d in drift["literal_drifts"]}

    for noise in (
        ("pricing_rate", "0.85"),
        ("pricing_rate", "0.92"),
        ("pricing_rate", "0.03"),
        ("pricing_rate", "0.77"),
        ("pricing_rate", "0.42"),
        ("model_slug", "claude-code"),
        ("model_slug", "claude-plugin"),
        ("url", "https://github.com/"),
    ):
        assert noise not in found

    for real_signal in (
        ("pricing_rate", "$0.042/1M"),
        ("pricing_rate", "0.123"),
        ("model_slug", "gemini-9-test-pro"),
        ("url", "https://api.example-svc.internal/v1/ingest"),
    ):
        assert real_signal in found


def test_scan_ssot_literal_drift_prefers_budget_ledger_owner(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        {
            "fractalpus/polyglot_onboard.py": f'API = "{DRIFT_URL}"\n',
            "fractalpus/budget/ledger.py": f'API = "{DRIFT_URL}"\n',
        },
        "chore: add owner ranking fixture",
    )

    drift = scan_ssot_literal_drift(repo)
    url_drifts = [
        d
        for d in drift["literal_drifts"]
        if d["kind"] == "url" and d["value"] == DRIFT_URL
    ]
    assert len(url_drifts) == 1
    assert url_drifts[0]["ssot_owner"] == "fractalpus/budget/ledger.py"


def test_consolidation_module_exec_has_no_runpy_runtime_warning() -> None:
    for mod in (
        "fractalpus.consolidation.autophagy",
        "fractalpus.consolidation.sleep_engine",
    ):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", mod, "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"mod={mod} stderr={proc.stderr}"
        assert "RuntimeWarning" not in proc.stderr, f"mod={mod} stderr={proc.stderr}"
