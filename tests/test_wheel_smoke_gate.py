"""Unit and end-to-end tests for scripts/wheel_smoke_gate.py and CI wiring."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "wheel_smoke_gate.py"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
_MODULE_NAME = "_fractalpus_wheel_smoke_gate"

EXPECTED_CRITICAL_IMPORTS: tuple[str, ...] = (
    "fractalpus",
    "fractalpus.cli",
    "fractalpus.disk_guard",
    "fractalpus.consolidation.sleep_engine",
    "fractalpus.cul",
    "fractalpus.rsi",
    "fractalpus.rsi.immutable_rails",
    "fractalpus.arena.singularity_arena",
    "fractalpus.frontier.wave_planner",
    "fractalpus.smartscripts.fleet_ops",
)

SENTINEL_MISSING_MODULE = "fractalpus._nonexistent_smoke_sentinel"


def _load_gate() -> ModuleType:
    """Load scripts/wheel_smoke_gate.py without bare ``scripts`` imports or clobbering."""
    existing = sys.modules.get(_MODULE_NAME)
    if existing is not None:
        return existing
    if not SCRIPT_PATH.is_file():
        raise FileNotFoundError(f"Missing wheel smoke gate script: {SCRIPT_PATH}")
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to create import spec for {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def _extract_job_block(workflow_text: str, job_name: str, next_job_name: str) -> str:
    start_marker = f"\n  {job_name}:\n"
    end_marker = f"\n  {next_job_name}:\n"
    start = workflow_text.find(start_marker)
    assert start != -1, f"Job {job_name!r} not found in {CI_WORKFLOW_PATH}"
    end = workflow_text.find(end_marker, start + len(start_marker))
    assert end != -1, f"Following job {next_job_name!r} not found after {job_name!r}"
    return workflow_text[start:end]


def _import_entries(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    raw = receipt.get("imports")
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return [
            {"module": name, **entry} if isinstance(entry, dict) and "module" not in entry else entry
            for name, entry in raw.items()
        ]
    raise AssertionError(f"Unexpected receipt['imports'] type: {type(raw).__name__}")


def _build_test_wheel(wheel_dir: Path) -> Path:
    """Build a single repository wheel into *wheel_dir* offline using an isolated copy."""
    wheel_dir.mkdir(parents=True, exist_ok=True)
    repo_copy = wheel_dir.parent / "wheel_build_src"
    if repo_copy.exists():
        shutil.rmtree(repo_copy, ignore_errors=True)
    shutil.copytree(
        REPO_ROOT,
        repo_copy,
        ignore=shutil.ignore_patterns(
            ".git",
            ".ops",
            ".pytest_cache",
            "__pycache__",
            "build",
            "dist",
            "*.egg-info",
            "*.pyc",
        ),
    )
    primary = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--wheel-dir",
            str(wheel_dir),
            str(repo_copy),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1"},
        check=False,
    )
    if primary.returncode != 0:
        fallback = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys; import fractalpus._build_backend as bb; print(bb.build_wheel(sys.argv[1]))",
                str(wheel_dir),
            ],
            cwd=str(repo_copy),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert fallback.returncode == 0, (
            f"Wheel build failed.\nprimary stderr:\n{primary.stderr}\n"
            f"fallback stderr:\n{fallback.stderr}"
        )
    wheels = sorted(wheel_dir.glob("*.whl"))
    assert len(wheels) == 1, f"Expected exactly 1 wheel in {wheel_dir}, found: {wheels}"
    return wheels[0]


@pytest.fixture(scope="module")
def gate() -> ModuleType:
    return _load_gate()


@pytest.fixture(scope="module")
def built_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    wheel_dir = tmp_path_factory.mktemp("wheel-smoke-cache")
    return _build_test_wheel(wheel_dir)


def test_schema_and_critical_imports_contract(gate: ModuleType) -> None:
    assert gate.SCHEMA_VERSION == "1.0"
    assert tuple(gate.CRITICAL_IMPORTS) == EXPECTED_CRITICAL_IMPORTS
    assert "fractalpus.disk_guard" in gate.CRITICAL_IMPORTS
    assert len(gate.CRITICAL_IMPORTS) == 10


def test_ci_workflow_wires_wheel_smoke_gate() -> None:
    workflow_text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    static_job = _extract_job_block(workflow_text, "fast-gate-static", "fast-gate-tests")

    assert '"setuptools>=77.0.3" wheel' in static_job
    assert "python -B scripts/wheel_smoke_gate.py --json" in static_job
    assert "static-wheel-smoke.log" in static_job
    assert "PID_WHEEL_SMOKE" in static_job
    assert "RC_WHEEL_SMOKE" in static_job
    assert "wheel-smoke:$RC_WHEEL_SMOKE:$LOG_DIR/static-wheel-smoke.log" in static_job


def test_ci_workflow_full_matrix_name_has_no_matrix_expression() -> None:
    workflow_text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    marker = "\n  full-matrix:\n"
    start = workflow_text.find(marker)
    assert start != -1, f"Job 'full-matrix' not found in {CI_WORKFLOW_PATH}"

    name_value: str | None = None
    for line in workflow_text[start + len(marker) :].splitlines():
        if line and not line.startswith("    "):
            break
        if line.startswith("    name:"):
            name_value = line.split(":", 1)[1].strip().strip("'\"")
            break

    assert name_value == "Full matrix (scheduled/tag)", (
        f"Expected full-matrix name 'Full matrix (scheduled/tag)', got {name_value!r}"
    )
    assert "${{ matrix." not in name_value


def test_validate_import_origin_passes_for_site_packages(gate: ModuleType, tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    site_packages = tmp_path / "venv" / "lib" / "site-packages"
    mod_file = site_packages / "fractalpus" / "cli.py"
    mod_file.parent.mkdir(parents=True)
    mod_file.write_text("# stub\n", encoding="utf-8")
    repo_root.mkdir(parents=True)

    result = gate.validate_import_origin(
        "fractalpus.cli",
        str(mod_file),
        site_packages_dirs=[site_packages],
        repo_root=repo_root,
    )
    assert result["ok"] is True
    assert result["module"] == "fractalpus.cli"
    assert result["in_site_packages"] is True
    assert result["in_repo_root"] is False
    assert result["error"] is None


def test_validate_import_origin_fails_closed_for_repo_root(gate: ModuleType, tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    site_packages = tmp_path / "venv" / "lib" / "site-packages"
    mod_file = repo_root / "fractalpus" / "cli.py"
    mod_file.parent.mkdir(parents=True)
    mod_file.write_text("# stub\n", encoding="utf-8")
    site_packages.mkdir(parents=True)

    # Even if repo_root were passed as a site-packages dir, in_repo_root must fail closed.
    result = gate.validate_import_origin(
        "fractalpus.cli",
        str(mod_file),
        site_packages_dirs=[site_packages, repo_root],
        repo_root=repo_root,
    )
    assert result["ok"] is False
    assert result["in_repo_root"] is True
    assert result["error"]


def test_validate_import_origin_fails_closed_outside_site_packages(
    gate: ModuleType, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    site_packages = tmp_path / "venv" / "lib" / "site-packages"
    user_site = tmp_path / "user-site"
    mod_file = user_site / "fractalpus" / "cli.py"
    mod_file.parent.mkdir(parents=True)
    mod_file.write_text("# stub\n", encoding="utf-8")
    repo_root.mkdir(parents=True)
    site_packages.mkdir(parents=True)

    result = gate.validate_import_origin(
        "fractalpus.cli",
        str(mod_file),
        site_packages_dirs=[site_packages],
        repo_root=repo_root,
    )
    assert result["ok"] is False
    assert result["in_site_packages"] is False
    assert result["in_repo_root"] is False
    assert result["error"]


def test_validate_import_origin_fails_closed_for_none_module_file(
    gate: ModuleType, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    site_packages = tmp_path / "venv" / "lib" / "site-packages"
    repo_root.mkdir(parents=True)
    site_packages.mkdir(parents=True)

    result = gate.validate_import_origin(
        "fractalpus.namespace",
        None,
        site_packages_dirs=[site_packages],
        repo_root=repo_root,
    )
    assert result["ok"] is False
    assert result["module_file"] is None
    assert result["error"]


def test_validate_command_result_passes_on_clean_output_and_json(gate: ModuleType) -> None:
    plain = gate.validate_command_result(
        ["fractalpus", "--version"],
        returncode=0,
        stdout="fractalpus 1.0.0\n",
        stderr="",
        expect_json=False,
    )
    assert plain["ok"] is True
    assert plain["returncode"] == 0
    assert plain["errors"] == []
    assert plain["error"] is None

    json_ok = gate.validate_command_result(
        ["fractalpus", "doctor", "--json"],
        returncode=0,
        stdout='{"ok": true, "checks": []}\n',
        stderr="",
        expect_json=True,
    )
    assert json_ok["ok"] is True
    assert json_ok["returncode"] == 0
    assert json_ok["errors"] == []
    assert json_ok["error"] is None


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expect_json"),
    [
        (1, "error", "", False),
        (2, "", "boom", False),
        (0, "ModuleNotFoundError: No module named 'fractalpus.disk_guard'", "", False),
        (0, "", "Traceback: ModuleNotFoundError: No module named 'x'", False),
        (0, '{"status": "module_unavailable"}', "", True),
        (0, "", "warning: module_unavailable for optional component", False),
        (0, "not valid json {{{", "", True),
        (0, "", "", True),
    ],
)
def test_validate_command_result_fails_closed(
    gate: ModuleType,
    returncode: int,
    stdout: str,
    stderr: str,
    expect_json: bool,
) -> None:
    result = gate.validate_command_result(
        ["fractalpus", "check"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        expect_json=expect_json,
    )
    assert result["ok"] is False
    assert result["returncode"] == returncode
    assert result["errors"]
    assert result["error"]


def test_temp_dir_cleaned_up_on_missing_wheel_failure(gate: ModuleType, tmp_path: Path) -> None:
    missing_wheel = tmp_path / "does_not_exist.whl"
    receipt = gate.run_wheel_smoke_gate(
        repo_root=REPO_ROOT,
        wheel_path=missing_wheel,
        modules=("fractalpus",),
        keep_temp=False,
    )
    assert receipt["ok"] is False
    assert receipt["errors"]
    temp_root = receipt.get("temp_root")
    if temp_root:
        assert not Path(temp_root).exists(), f"temp_root was not cleaned up: {temp_root}"


def test_temp_dir_cleanup_and_keep_temp_on_missing_module(
    gate: ModuleType, built_wheel: Path
) -> None:
    cleaned = gate.run_wheel_smoke_gate(
        repo_root=REPO_ROOT,
        wheel_path=built_wheel,
        modules=(SENTINEL_MISSING_MODULE,),
        keep_temp=False,
    )
    assert cleaned["ok"] is False
    assert cleaned.get("temp_root"), "Expected receipt to record temp_root"
    assert not Path(cleaned["temp_root"]).exists(), (
        f"temp_root was not cleaned up after failing run: {cleaned['temp_root']}"
    )

    preserved_path: Path | None = None
    try:
        kept = gate.run_wheel_smoke_gate(
            repo_root=REPO_ROOT,
            wheel_path=built_wheel,
            modules=(SENTINEL_MISSING_MODULE,),
            keep_temp=True,
        )
        assert kept["ok"] is False
        assert kept.get("temp_root"), "Expected receipt to record temp_root when keep_temp=True"
        preserved_path = Path(kept["temp_root"])
        assert preserved_path.exists(), (
            f"temp_root was not preserved with keep_temp=True: {preserved_path}"
        )
    finally:
        if preserved_path is not None and preserved_path.exists():
            shutil.rmtree(preserved_path, ignore_errors=True)


def test_end_to_end_wheel_smoke_gate_cli() -> None:
    has_disk_guard = (REPO_ROOT / "fractalpus" / "disk_guard.py").is_file()
    cmd = [
        sys.executable,
        "-B",
        str(SCRIPT_PATH),
        "--repo-root",
        str(REPO_ROOT),
        "--json",
    ]
    if has_disk_guard:
        expected_modules = EXPECTED_CRITICAL_IMPORTS
    else:
        expected_modules = tuple(
            mod for mod in EXPECTED_CRITICAL_IMPORTS if mod != "fractalpus.disk_guard"
        )
        cmd.extend(["--modules", *expected_modules])

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed ({proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    receipt = json.loads(proc.stdout)
    assert receipt["schema_version"] == "1.0"
    assert receipt["ok"] is True
    assert receipt["errors"] == []

    entries = _import_entries(receipt)
    assert len(entries) == len(expected_modules)
    observed_modules = {entry["module"] for entry in entries}
    assert observed_modules == set(expected_modules)
    for entry in entries:
        assert entry["ok"] is True, f"Import failed: {entry}"
        assert entry["in_site_packages"] is True, f"Import not from site-packages: {entry}"
        assert entry["in_repo_root"] is False, f"Import leaked from repo_root: {entry}"
        assert entry["module_file"], f"Missing module_file: {entry}"

    commands = receipt["commands"]
    assert len(commands) == 5
    for cmd_result in commands:
        assert cmd_result["ok"] is True, f"Command failed: {cmd_result}"
        assert cmd_result["returncode"] == 0, f"Non-zero command exit: {cmd_result}"

    if receipt.get("temp_root"):
        assert not Path(receipt["temp_root"]).exists(), (
            f"temp_root was not cleaned up: {receipt['temp_root']}"
        )


def test_end_to_end_missing_module_fails_closed_cli(built_wheel: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPT_PATH),
            "--repo-root",
            str(REPO_ROOT),
            "--wheel",
            str(built_wheel),
            "--modules",
            SENTINEL_MISSING_MODULE,
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 1, (
        f"Expected exit 1 for missing module, got {proc.returncode}.\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )

    receipt = json.loads(proc.stdout)
    assert receipt["ok"] is False
    entries = _import_entries(receipt)
    assert any(entry["module"] == SENTINEL_MISSING_MODULE and entry["ok"] is False for entry in entries)
    if receipt.get("temp_root"):
        assert not Path(receipt["temp_root"]).exists(), (
            f"temp_root was not cleaned up: {receipt['temp_root']}"
        )
