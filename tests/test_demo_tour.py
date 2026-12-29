"""Behavioral tests for `fractalpus demo` (`demo_tour.py` + `demo_cmd.py`)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.demo_tour import format_demo_tour, run_demo_tour


def _make_sample_repo(tmp_path: Path, *, initialized: bool) -> Path:
    repo = tmp_path / ("init_repo" if initialized else "fresh_repo")
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text("def hello() -> str:\n    return 'hi'\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname = 'sample'\n", encoding="utf-8")

    if initialized:
        ops = repo / ".ops"
        ops.mkdir(parents=True, exist_ok=True)
        (ops / "fractalpus.json").write_text(
            json.dumps(
                {
                    "autonomy_profile": "balanced",
                    "models": {"l0": "model-a", "worker": "model-b"},
                }
            ),
            encoding="utf-8",
        )
        (repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        (repo / "fractalpus.config.json").write_text("{}", encoding="utf-8")
        hooks = repo / "hooks"
        hooks.mkdir(exist_ok=True)
        (hooks / "pre_commit.py").write_text("# hook\n", encoding="utf-8")

    return repo


def test_run_demo_tour_uninitialized_repo(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path, initialized=False)
    report = run_demo_tour(repo)

    assert report["schema"] == "fractalpus.demo.v1"
    assert report["offline"] is True
    assert report["cost_usd"] == 0
    assert "Python" in report["repo"]["languages"]
    assert "pytest" in report["repo"]["test_runners"]
    assert report["repo"]["initialized"] is False
    assert report["health"]["ops_fractalpus_json"] is False
    assert report["tts"]["script_only_fallback"] is True
    assert any(
        step["command"] == "fractalpus init --interactive"
        for step in report["next_steps"]
    )

    rendered = format_demo_tour(report)
    assert "Fractalpus 10-Second Offline Tour" in rendered
    assert "Python" in rendered
    assert "fractalpus init --interactive" in rendered


def test_run_demo_tour_initialized_repo(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path, initialized=True)
    report = run_demo_tour(repo)

    assert report["repo"]["initialized"] is True
    assert report["repo"]["autonomy_profile"] == "balanced"
    assert report["repo"]["models"]["l0"] == "model-a"
    assert report["health"]["ops_fractalpus_json"] is True
    assert report["health"]["fractalpus_config_json"] is True
    assert report["health"]["agents_md"] is True
    assert report["health"]["hooks_dir_present"] is True
    assert report["health"]["hook_file_count"] == 1
    assert not any(
        step["command"] == "fractalpus init --interactive"
        for step in report["next_steps"]
    )


def test_cli_demo_json_and_human_output(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path, initialized=False)

    proc_json = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "demo", "--repo-root", str(repo), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_json.returncode == 0, proc_json.stderr
    payload = json.loads(proc_json.stdout)
    assert payload["schema"] == "fractalpus.demo.v1"
    assert "Python" in payload["repo"]["languages"]

    proc_text = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "demo", "--repo-root", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_text.returncode == 0, proc_text.stderr
    assert "Fractalpus 10-Second Offline Tour" in proc_text.stdout
    assert "Tailored Next Steps" in proc_text.stdout


def test_zero_secret_leaks_in_json_and_formatted_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_sample_repo(tmp_path, initialized=False)
    canaries = {
        "OPENROUTER_API_KEY": "sk-" + "or-canary-secret-value-999111",
        "JEV_API_KEY": "jev-" + "canary-secret-value-888222",
        "GEMINI_API_KEY": "AIza" + "-canary-secret-value-777333",
    }
    for env_var, secret_val in canaries.items():
        monkeypatch.setenv(env_var, secret_val)

    report = run_demo_tour(repo)
    keys_present = report["accelerators"]["api_keys_present"]
    for env_var in canaries:
        assert keys_present[env_var] is True

    serialized = json.dumps(report)
    rendered = format_demo_tour(report)
    for secret_val in canaries.values():
        assert secret_val not in serialized
        assert secret_val not in rendered
        assert secret_val[:12] not in serialized
        assert secret_val[:12] not in rendered


def test_sterile_import_gate_demo_cmd() -> None:
    code = (
        "import sys; "
        "import fractalpus.commands.demo_cmd; "
        "assert 'smartscript_depot' not in sys.modules; "
        "assert 'fractalpus.demo_tour' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
