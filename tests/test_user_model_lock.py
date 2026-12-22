"""Unit tests for user config `model_lock` and `FRACTALPUS_MODEL_LOCK`."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import config_loader


def _write_json(path: Path, data: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _setup_shift63_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_model_lock: bool | None = None,
    include_github_repo: bool = False,
) -> tuple[Path, Path]:
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"

    user_cfg: dict[str, object] = {
        "models": {
            "l0": "gemini-helium-medium",
            "l1": "gemini-helium-low",
            "allowed_l0_models": ["gemini-helium-medium"],
            "allowed_child_models": ["gemini-helium-low"],
        }
    }
    if user_model_lock is not None:
        user_cfg["model_lock"] = user_model_lock

    user_cfg_path = _write_json(tmp_path / "user_config.json", user_cfg)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg_path))
    monkeypatch.delenv("FRACTALPUS_MODEL_LOCK", raising=False)

    repo_cfg: dict[str, object] = {
        "models": {
            "l0": "gemini-4-carbon-high",
            "l1": "gemini-4-neon-medium",
            "allowed_l0_models": ["gemini-4-carbon-high"],
            "allowed_child_models": ["gemini-4-neon-medium"],
        }
    }
    if include_github_repo:
        repo_cfg["github"] = {"repo": "example/shift63"}

    _write_json(ops_dir / "fractalpus.json", repo_cfg)
    _write_json(ops_dir / "ORG_CONFIG.json", repo_cfg)

    return repo_root, user_cfg_path


def test_user_model_lock_blocks_repo_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root, _ = _setup_shift63_conflict(tmp_path, monkeypatch, user_model_lock=True)

    cfg = config_loader.load_config(cwd=repo_root)
    overrides = config_loader.collect_config_overrides(cwd=repo_root)
    summary = config_loader._summarize_config(overrides, cfg)

    models = cfg["models"]
    assert models["l0"] == "gemini-helium-medium"
    assert models["l1"] == "gemini-helium-low"
    assert models["allowed_l0_models"] == ["gemini-helium-medium"]
    assert models["allowed_child_models"] == ["gemini-helium-low"]
    assert summary["model_lock_active"] is True


@pytest.mark.parametrize("env_val", ["1", "true"])
def test_env_model_lock_blocks_repo_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_val: str
) -> None:
    repo_root, _ = _setup_shift63_conflict(tmp_path, monkeypatch, user_model_lock=None)
    monkeypatch.setenv("FRACTALPUS_MODEL_LOCK", env_val)

    cfg = config_loader.load_config(cwd=repo_root)
    overrides = config_loader.collect_config_overrides(cwd=repo_root)
    summary = config_loader._summarize_config(overrides, cfg)

    models = cfg["models"]
    assert models["l0"] == "gemini-helium-medium"
    assert models["l1"] == "gemini-helium-low"
    assert models["allowed_l0_models"] == ["gemini-helium-medium"]
    assert models["allowed_child_models"] == ["gemini-helium-low"]
    assert summary["model_lock_active"] is True


def test_unlocked_allows_repo_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root, _ = _setup_shift63_conflict(tmp_path, monkeypatch, user_model_lock=False)

    cfg = config_loader.load_config(cwd=repo_root)
    overrides = config_loader.collect_config_overrides(cwd=repo_root)
    summary = config_loader._summarize_config(overrides, cfg)

    models = cfg["models"]
    assert models["l0"] == "gemini-4-carbon-high"
    assert models["l1"] == "gemini-4-neon-medium"
    assert models["allowed_l0_models"] == ["gemini-4-carbon-high"]
    assert models["allowed_child_models"] == ["gemini-4-neon-medium"]
    assert summary["model_lock_active"] is False


def test_model_lock_preserves_non_model_repo_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root, _ = _setup_shift63_conflict(
        tmp_path,
        monkeypatch,
        user_model_lock=True,
        include_github_repo=True,
    )

    cfg = config_loader.load_config(cwd=repo_root)

    assert cfg["github"]["repo"] == "example/shift63"
    assert cfg["models"]["l0"] == "gemini-helium-medium"
    assert cfg["models"]["l1"] == "gemini-helium-low"
