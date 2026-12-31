"""End-to-end regression tests for DE-2 (#5751): /model-gearing Ergonomics RSI."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.skill_prefs.emergent_interview import inspect_project_context
from fractalpus.skill_prefs.model_gearing_interview import (
    build_model_gearing_execution_spec,
    inspect_model_gearing_state,
    resolve_canonical_active_gear,
)


def _init_repo(tmp_path: Path, name: str = "demo-repo", cfg: dict[str, Any] | None = None) -> Path:
    repo = tmp_path / name
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    if cfg is not None:
        (repo / ".ops" / "fractalpus.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return repo


# ---------------------------------------------------------------------------
# 1. --answers-file and @<path> / @- support on gear interview & apply-spec
# ---------------------------------------------------------------------------


def test_gear_interview_answers_at_file_and_bom(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_repo(tmp_path, cfg={"gear_state": {"default": "cruise", "min_gear": "eco", "max_gear": "overdrive"}})
    answers_file = tmp_path / "answers.json"
    # Write with UTF-8-SIG (BOM) as Windows PowerShell 5.1 Set-Content/Out-File often does
    answers_file.write_text(
        json.dumps({"gearing_preset": "eco_savings", "config_scope": "repo"}),
        encoding="utf-8-sig",
    )

    rc = cli_main(
        [
            "gear",
            "interview",
            "--repo",
            str(repo),
            "--answers",
            f"@{answers_file}",
            "--build-spec",
            "--json",
        ]
    )
    assert rc == 0
    spec = json.loads(capsys.readouterr().out)
    assert spec["preset"] == "eco_savings"
    assert spec["gear_state"]["active_gear"] == "eco"

    # Also verify --answers-json @<path>
    rc2 = cli_main(
        [
            "gear",
            "interview",
            "--repo",
            str(repo),
            "--answers-json",
            f"@{answers_file}",
            "--build-spec",
            "--json",
        ]
    )
    assert rc2 == 0
    spec2 = json.loads(capsys.readouterr().out)
    assert spec2["preset"] == "eco_savings"


def test_gear_interview_answers_at_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_repo(tmp_path, cfg={"gear_state": {"default": "cruise"}})
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"gearing_preset": "overdrive_frontier"})))

    rc = cli_main(
        [
            "gear",
            "interview",
            "--repo",
            str(repo),
            "--answers",
            "@-",
            "--build-spec",
            "--json",
        ]
    )
    assert rc == 0
    spec = json.loads(capsys.readouterr().out)
    assert spec["preset"] == "overdrive_frontier"
    assert spec["gear_state"]["active_gear"] == "overdrive"


def test_gear_apply_spec_supports_spec_at_file_and_answers_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_repo(tmp_path, cfg={"gear_state": {"default": "cruise", "min_gear": "eco", "max_gear": "overdrive"}})
    answers_file = tmp_path / "answers.json"
    answers_file.write_text(
        json.dumps({"gearing_preset": "eco_savings", "config_scope": "repo"}),
        encoding="utf-8-sig",
    )

    # Apply directly from --answers-file in dry-run mode
    rc = cli_main(
        [
            "gear",
            "apply-spec",
            "--repo",
            str(repo),
            "--answers-file",
            str(answers_file),
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["after"]["gear_state"]["active_gear"] == "eco"

    # Apply using --answers @<path>
    rc2 = cli_main(
        [
            "gear",
            "apply-spec",
            "--repo",
            str(repo),
            "--answers",
            f"@{answers_file}",
            "--json",
        ]
    )
    assert rc2 == 0
    receipt2 = json.loads(capsys.readouterr().out)
    assert receipt2["ok"] is True
    assert receipt2["applied"] is True
    saved = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert saved["gear_state"]["active_gear"] == "eco"

    # Apply using --spec @<path>
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(
        json.dumps({"scope": "repo", "gear_state": {"active_gear": "high", "min_gear": "eco", "max_gear": "overdrive"}}),
        encoding="utf-8-sig",
    )
    rc3 = cli_main(
        [
            "gear",
            "apply-spec",
            "--repo",
            str(repo),
            "--spec",
            f"@{spec_file}",
            "--json",
        ]
    )
    assert rc3 == 0
    receipt3 = json.loads(capsys.readouterr().out)
    assert receipt3["ok"] is True
    assert receipt3["after"]["gear_state"]["active_gear"] == "high"


# ---------------------------------------------------------------------------
# 2. Preserve peer_sniper in Easy Mode presets (unless explicitly overridden)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preset", ["auto_cruise", "overdrive_frontier", "eco_savings"])
def test_easy_mode_presets_preserve_existing_peer_sniper(tmp_path: Path, preset: str) -> None:
    custom_sniper = "custom-peer-sniper-v1"
    repo = _init_repo(
        tmp_path,
        cfg={
            "models": {
                "peer_sniper": custom_sniper,
            },
            "gear_state": {"default": "cruise", "min_gear": "eco", "max_gear": "overdrive"},
        },
    )
    ctx = inspect_project_context(repo)
    spec = build_model_gearing_execution_spec(
        ctx,
        {"gearing_preset": preset, "config_scope": "repo"},
        repo_root=repo,
    )
    canonical_models = json.loads(
        (Path(__file__).resolve().parents[1] / "fractalpus.config.json").read_text(encoding="utf-8")
    )["models"]
    expected_sniper = canonical_models["peer_sniper"] if preset == "auto_cruise" else custom_sniper
    assert spec["models"]["peer_sniper"] == expected_sniper


def test_explicit_peer_sniper_override_still_applies(tmp_path: Path) -> None:
    repo = _init_repo(
        tmp_path,
        cfg={"models": {"peer_sniper": "old-sniper-model"}},
    )
    ctx = inspect_project_context(repo)
    spec = build_model_gearing_execution_spec(
        ctx,
        {"gearing_preset": "overdrive_frontier", "model_peer_sniper": "new-sniper-model"},
        repo_root=repo,
    )
    assert spec["models"]["peer_sniper"] == "new-sniper-model"


# ---------------------------------------------------------------------------
# 3. Repo-override precedence notice on global apply-spec
# ---------------------------------------------------------------------------


def test_global_apply_spec_emits_repo_override_notice_text_and_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    global_cfg = tmp_path / "global_config.json"
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(global_cfg))

    repo_with_override = _init_repo(
        tmp_path,
        name="repo-with-override",
        cfg={"gear_state": {"default": "cruise"}},
    )
    spec_payload = json.dumps({"scope": "global", "gear_state": {"active_gear": "eco", "min_gear": "eco", "max_gear": "overdrive"}})

    # Dry-run plain text
    rc_dry_txt = cli_main(
        ["gear", "apply-spec", "--repo", str(repo_with_override), "--spec", spec_payload, "--dry-run"]
    )
    assert rc_dry_txt == 0
    out_dry_txt = capsys.readouterr().out
    assert ".ops/fractalpus.json" in out_dry_txt
    assert "priority" in out_dry_txt.lower()

    # Apply plain text
    rc_apply_txt = cli_main(
        ["gear", "apply-spec", "--repo", str(repo_with_override), "--spec", spec_payload]
    )
    assert rc_apply_txt == 0
    out_apply_txt = capsys.readouterr().out
    assert ".ops/fractalpus.json" in out_apply_txt
    assert "priority" in out_apply_txt.lower()

    # JSON receipt with repo override
    rc_json = cli_main(
        ["gear", "apply-spec", "--repo", str(repo_with_override), "--spec", spec_payload, "--dry-run", "--json"]
    )
    assert rc_json == 0
    receipt = json.loads(capsys.readouterr().out)
    assert isinstance(receipt["repo_override_notice"], str)
    assert ".ops/fractalpus.json" in receipt["repo_override_notice"]

    # JSON receipt without repo override -> None
    repo_clean = _init_repo(tmp_path, name="repo-clean", cfg=None)
    rc_clean = cli_main(
        ["gear", "apply-spec", "--repo", str(repo_clean), "--spec", spec_payload, "--dry-run", "--json"]
    )
    assert rc_clean == 0
    receipt_clean = json.loads(capsys.readouterr().out)
    assert receipt_clean["repo_override_notice"] is None


# ---------------------------------------------------------------------------
# 4. Canonical active_gear resolver parity across show / interview / apply-spec
# ---------------------------------------------------------------------------


def test_canonical_active_gear_parity_across_show_interview_and_apply_spec(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Deliberately set diverging default vs active_gear so raw dict lookups would drift from resolve_gear
    repo = _init_repo(
        tmp_path,
        cfg={
            "gear_state": {
                "default": "high",
                "active_gear": "eco",
                "min_gear": "eco",
                "max_gear": "overdrive",
            }
        },
    )

    # 1. Direct canonical helper
    cfg_raw = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    canonical = resolve_canonical_active_gear(cfg_raw)
    expected_gear = canonical["active_gear"]
    assert canonical["gear"] == expected_gear

    # 2. gear show --json
    rc_show = cli_main(["gear", "show", "--repo", str(repo), "--json"])
    assert rc_show == 0
    show_data = json.loads(capsys.readouterr().out)
    assert show_data["gear"] == expected_gear
    assert show_data["active_gear"] == expected_gear

    # 3. inspect_model_gearing_state (backing gear interview)
    interview_state = inspect_model_gearing_state(repo_root=repo)
    assert interview_state["gear_state"]["active_gear"] == expected_gear

    # 4. gear apply-spec --dry-run --json (before.gear_state.active_gear)
    rc_apply = cli_main(
        [
            "gear",
            "apply-spec",
            "--repo",
            str(repo),
            "--spec",
            json.dumps({"scope": "repo", "gear_state": {"active_gear": "eco", "min_gear": "eco", "max_gear": "overdrive"}}),
            "--dry-run",
            "--json",
        ]
    )
    assert rc_apply == 0
    apply_data = json.loads(capsys.readouterr().out)
    assert apply_data["before"]["gear_state"]["active_gear"] == expected_gear
    assert apply_data["after"]["gear_state"]["active_gear"] == "eco"
