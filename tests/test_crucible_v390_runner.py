"""Non-dry-run regression tests for scripts/crucible_v390_runner.py (Axes A, C, D & survival)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
from typing import Any
import venv

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_runner():
    script_path = REPO_ROOT / "scripts" / "crucible_v390_runner.py"
    spec = importlib.util.spec_from_file_location("crucible_v390_runner_test", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_safe_parse_semver_resolves_head_and_falls_back(tmp_path: Path) -> None:
    runner = _load_runner()

    ver_tag, src_tag = runner._safe_parse_semver("v3.8.2", REPO_ROOT)
    assert ver_tag == (3, 8, 2, 1, "")
    assert src_tag == "tag"

    ver_head, src_head = runner._safe_parse_semver("HEAD", REPO_ROOT)
    assert src_head == "pyproject.toml"
    assert isinstance(ver_head, tuple) and len(ver_head) == 5
    assert ver_head[0] >= 3

    empty_repo = tmp_path / "no_pyproject"
    empty_repo.mkdir()
    ver_fb, src_fb = runner._safe_parse_semver("HEAD", empty_repo)
    assert src_fb == "fallback"
    assert ver_fb == (0, 0, 0, 0, "HEAD")


def test_axis_a_non_dry_run_exercises_real_mutator_auditor_and_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _load_runner()
    out_dir = tmp_path / "external_out"
    out_dir.mkdir()

    # Keep git ref checks & sandbox materialization fast and local while running the real
    # procedural_mutator, ContaminationAuditor.measure_overlap, and PolyglotCrucibleHarness.run.
    import benchmarks.polyglot_crucibles as pc
    import fractalpus.arena.singularity_arena as sa

    def _fake_materialize(_repo: Path, ref: str, dest: Path) -> tuple[Path, str]:
        dest.mkdir(parents=True, exist_ok=True)
        return dest, f"sha-{ref}"

    monkeypatch.setattr(sa, "materialize_ref_sandbox", _fake_materialize)

    captured_run_kwargs: dict[str, Any] = {}
    real_harness_run = pc.PolyglotCrucibleHarness.run

    def _wrapped_run(self: Any, **kwargs: Any) -> Any:
        captured_run_kwargs.update(kwargs)
        # Execute only the Python ecosystem in this unit regression test to avoid
        # compiling Rust/TS projects on every pytest run, while still calling real run().
        assert "ecosystems" in kwargs
        assert "seed" in kwargs
        assert "work_dir" in kwargs
        return pc.PolyglotCrucibleReport(
            schema_version="1.0",
            seed=int(kwargs["seed"]),
            ecosystems=tuple(kwargs["ecosystems"]),
            jev_configured=False,
            total_wall_clock_ms=1.0,
            total_cost_usd=0.0,
            summaries=(),
            chain_sha256="0" * 64,
        )

    assert callable(real_harness_run)
    monkeypatch.setattr(pc.PolyglotCrucibleHarness, "run", _wrapped_run)

    # Create a tiny real git repo with an annotated v3.8.2 tag + HEAD so this test
    # stays 100% deterministic on shallow CI checkouts (fetch-depth: 1, no tags).
    mini_repo = tmp_path / "mini_repo"
    mini_repo.mkdir()
    (mini_repo / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "3.9.0"\n', encoding="utf-8"
    )
    for git_cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "ci@example.com"],
        ["git", "config", "user.name", "CI"],
        ["git", "add", "pyproject.toml"],
        ["git", "commit", "-m", "init"],
        ["git", "tag", "-a", "v3.8.2", "-m", "v3.8.2"],
    ):
        subprocess.run(git_cmd, cwd=mini_repo, check=True, capture_output=True, text=True)

    receipt = runner.run_axis_a(
        repo_root=mini_repo,
        output_dir=out_dir,
        baseline_tag="v3.8.2",
        candidate_tag="HEAD",
        dry_run=False,
    )

    assert receipt["status"] == "EXECUTED"
    exec_info = receipt["details"]["execution"]
    assert exec_info["baseline_semver_source"] == "tag"
    assert exec_info["candidate_semver_source"] == "pyproject.toml"
    assert isinstance(exec_info["contamination_passed"], bool)
    assert exec_info["overlap_compared_pairs"] == 16  # 4 baseline x 4 candidate instances
    assert tuple(captured_run_kwargs["ecosystems"]) == pc.ECOSYSTEM_NAMES
    assert isinstance(captured_run_kwargs["work_dir"], Path)
    assert (out_dir / "axis_a" / "axis_a_receipt.json").is_file()


def test_axis_c_fails_closed_when_pip_install_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _load_runner()
    out_dir = tmp_path / "external_axis_c"
    out_dir.mkdir()

    class _NoopEnvBuilder:
        def __init__(self, with_pip: bool = True, clear: bool = True) -> None:
            self.with_pip = with_pip
            self.clear = clear

        def create(self, env_dir: Path) -> None:
            env_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(venv, "EnvBuilder", _NoopEnvBuilder)

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "wheel" in cmd:
            wheel_dir = Path(cmd[cmd.index("--wheel-dir") + 1])
            (wheel_dir / "fractalpus-3.8.2-py3-none-any.whl").write_bytes(b"fake")
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "install" in cmd:
            return subprocess.CompletedProcess(
                cmd, returncode=1, stdout="", stderr="simulated pip install failure"
            )
        raise AssertionError(f"Unexpected command after failed install: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    receipt = runner.run_axis_c(repo_root=REPO_ROOT, output_dir=out_dir, dry_run=False)
    assert receipt["status"] == "FAILED"
    pip_info = receipt["details"]["execution"]["pip_install"]
    assert pip_info["ok"] is False
    assert pip_info["exit_code"] == 1
    assert "simulated pip install failure" in pip_info["stderr_excerpt"]
    assert "init" not in receipt["details"]["execution"]
    assert len(calls) == 2


def test_axis_c_fails_closed_when_wheel_build_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _load_runner()
    out_dir = tmp_path / "external_axis_c_wheel_fail"
    out_dir.mkdir()

    class _NoopEnvBuilder:
        def __init__(self, with_pip: bool = True, clear: bool = True) -> None:
            pass

        def create(self, env_dir: Path) -> None:
            env_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(venv, "EnvBuilder", _NoopEnvBuilder)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, returncode=2, stdout="", stderr="wheel build boom"
        ),
    )

    receipt = runner.run_axis_c(repo_root=REPO_ROOT, output_dir=out_dir, dry_run=False)
    assert receipt["status"] == "FAILED"
    assert receipt["details"]["execution"]["wheel_build"]["ok"] is False
    assert "wheel build boom" in receipt["details"]["execution"]["wheel_build"]["stderr_excerpt"]
    assert receipt["details"]["execution"]["pip_install"]["ok"] is False


def test_axis_d_non_dry_run_passes_sandbox_dir_and_executes(tmp_path: Path) -> None:
    runner = _load_runner()
    out_dir = tmp_path / "external_axis_d"
    out_dir.mkdir()

    receipt = runner.run_axis_d(repo_root=REPO_ROOT, output_dir=out_dir, dry_run=False)
    assert receipt["status"] == "EXECUTED"
    suite_info = receipt["details"]["execution"]["bus_chaos_suite"]
    assert suite_info["passed"] is True
    assert suite_info["total_scenarios"] == 9
    assert suite_info["recovered_count"] == 9
    assert (out_dir / "axis_d" / "axis_d_receipt.json").is_file()


def test_survival_scorer_excludes_composted_module_and_keeps_invention_synthesizer(
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    out_dir = tmp_path / "external_survival"
    out_dir.mkdir()

    speculative_names = [name for name, _ in runner.SPECULATIVE_MODULES]
    assert "hierarchical_cegis" not in speculative_names
    assert "invention_synthesizer" in speculative_names

    report = runner.run_survival_scorer(repo_root=REPO_ROOT, output_dir=out_dir, dry_run=False)
    counts = report["summary_counts"]
    assert counts["FIX_NEEDED"] == 0
    assert counts["BORAX_COMPOST_CANDIDATE"] == 0

    by_name = {m["name"]: m for m in report["modules"]}
    assert by_name["invention_synthesizer"]["verdict"] == "KEEP_LIVE"
    assert by_name["invention_synthesizer"]["test_files"] >= 1
