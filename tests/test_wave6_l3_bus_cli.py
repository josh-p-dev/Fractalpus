"""Live E2E tests for Wave 6B L3 board labels, CLI model tiers, and doctor checks (Issue #85)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gh_board  # noqa: E402

_HEX_COLOR_RE = re.compile(r"^[0-9A-Fa-f]{6}$")


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent machine-local user configs and ambient env vars from leaking into tests."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "nonexistent_user_config.json"))
    monkeypatch.setenv("FRACTALPUS_ROOT", str(REPO_ROOT))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    for var in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_L3",
        "FRACTALPUS_MODEL_L3_SUBAGENT",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_MODEL_SUBAGENT",
        "FRACTALPUS_MODEL_PEER_SNIPER",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_LEVEL",
        "PCP_LEVEL",
    ):
        monkeypatch.delenv(var, raising=False)


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "fractalpus_cli.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_repo(repo: Path) -> Path:
    proc = _run_cli("init", str(repo))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return repo / ".ops" / "fractalpus.json"


# ---------------------------------------------------------------------------
# gh_board.py: level:L3 label taxonomy, self-test, plan & close label helpers
# ---------------------------------------------------------------------------


def test_gh_board_standard_labels_includes_level_l3() -> None:
    names = [name for name, _, _ in gh_board.STANDARD_LABELS]
    assert "level:L2" in names
    assert "level:L3" in names
    assert names.index("level:L3") == names.index("level:L2") + 1

    meta = {name: (color, desc) for name, color, desc in gh_board.STANDARD_LABELS}
    color, desc = meta["level:L3"]
    assert color == "0E8A16"
    assert _HEX_COLOR_RE.match(color), f"Invalid hex color: {color!r}"
    assert isinstance(desc, str) and desc.strip()


def test_gh_board_self_test_and_cli_board_passthrough() -> None:
    direct = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "gh_board.py"), "--self-test"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert direct.returncode == 0, direct.stdout + direct.stderr
    assert "PASS:" in direct.stdout
    assert "level:L3" in direct.stdout

    via_cli = _run_cli("board", "--self-test")
    assert via_cli.returncode == 0, via_cli.stdout + via_cli.stderr
    assert "PASS:" in via_cli.stdout


def test_gh_board_collect_plan_and_close_labels_handle_level_l3() -> None:
    plan = {
        "epics": [
            {
                "key": "ep-l3",
                "title": "L3 Epic",
                "labels": ["type:epic", "level:L1"],
                "status": "in-progress",
                "sub_issues": [
                    {
                        "key": "sub-l3",
                        "title": "Mode A Worker",
                        "labels": ["type:feature,level:L3"],
                        "status": "ready",
                    }
                ],
            }
        ],
        "standalone_issues": [
            {
                "key": "solo-l3",
                "title": "Solo L3 Task",
                "labels": ["type:bug", "level:L3"],
            }
        ],
    }
    required = gh_board.collect_plan_labels(plan)
    assert "level:L3" in required
    assert required == sorted(required)

    removed = gh_board.compute_close_label_removals(
        ["type:feature", "level:L3", "status:in-review", "status:blocked"]
    )
    assert removed == ["status:in-review", "status:blocked"]


# ---------------------------------------------------------------------------
# fractalpus_cli.py: models set/show for L3 & banned-model enforcement
# ---------------------------------------------------------------------------


def test_cli_models_set_and_show_l3_tiers(tmp_path: Path) -> None:
    repo = tmp_path / "l3_models_repo"
    cfg_path = _init_repo(repo)

    # Pre-6A config (no explicit l3 keys) still resolves safe fallbacks in models show
    show_pre = _run_cli("models", "show", "--repo", str(repo), "--json")
    assert show_pre.returncode == 0, show_pre.stdout + show_pre.stderr
    pre_payload = json.loads(show_pre.stdout)
    assert pre_payload["models"]["l3"]
    assert pre_payload["models"]["l3_subagent"]

    # Set explicit L3 and L3 subagent tiers
    set_proc = _run_cli(
        "models",
        "set",
        "--repo",
        str(repo),
        "--l3",
        "gemini-helium-medium",
        "--l3-subagent",
        "gemini-helium-low",
    )
    assert set_proc.returncode == 0, set_proc.stdout + set_proc.stderr

    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert written["models"]["l3"] == "gemini-helium-medium"
    assert written["models"]["l3_subagent"] == "gemini-helium-low"

    # JSON show reflects explicit values
    show_json = _run_cli("models", "show", "--repo", str(repo), "--json")
    assert show_json.returncode == 0, show_json.stdout + show_json.stderr
    payload = json.loads(show_json.stdout)
    assert payload["models"]["l3"] == "gemini-helium-medium"
    assert payload["models"]["l3_subagent"] == "gemini-helium-low"

    # Human show also prints both tiers
    show_txt = _run_cli("models", "show", "--repo", str(repo))
    assert show_txt.returncode == 0, show_txt.stdout + show_txt.stderr
    assert "l3" in show_txt.stdout and "gemini-helium-medium" in show_txt.stdout
    assert "l3_subagent" in show_txt.stdout and "gemini-helium-low" in show_txt.stdout


@pytest.mark.parametrize(
    "flag,bad_model",
    [
        ("--l3", "gemini-carbon-medium"),
        ("--l3", "gemini-4-neon-high"),
        ("--l3", "claude-opus-4"),
        ("--l3-subagent", "gemini-flash-lite"),
        ("--l3-subagent", "neon-xhigh"),
        ("--l3", "   "),
    ],
)
def test_cli_models_set_rejects_banned_or_empty_l3_models(
    tmp_path: Path, flag: str, bad_model: str
) -> None:
    repo = tmp_path / "ban_repo"
    cfg_path = _init_repo(repo)
    before = cfg_path.read_text(encoding="utf-8")

    proc = _run_cli("models", "set", "--repo", str(repo), flag, bad_model)
    assert proc.returncode != 0, f"Expected failure for {flag} {bad_model!r}: {proc.stdout}"
    assert "error:" in proc.stderr.lower()
    # Config must remain untouched on validation failure
    assert cfg_path.read_text(encoding="utf-8") == before


def test_cli_models_set_enforces_same_command_ban_and_sparse_config_defaults(tmp_path: Path) -> None:
    repo = tmp_path / "same_cmd_ban_repo"
    cfg_path = _init_repo(repo)
    before = cfg_path.read_text(encoding="utf-8")

    proc = _run_cli(
        "models",
        "set",
        "--repo",
        str(repo),
        "--ban",
        "forbidden-tier",
        "--l3",
        "forbidden-tier-v2",
    )
    assert proc.returncode != 0
    assert "forbidden-tier" in proc.stderr
    assert cfg_path.read_text(encoding="utf-8") == before

    # Sparse explicit config without banned_models still enforces plugin defaults
    sparse_cfg = tmp_path / "sparse.json"
    sparse_cfg.write_text(json.dumps({"models": {"l2": "gemini-helium-high"}}), encoding="utf-8")
    sparse_proc = _run_cli(
        "models",
        "set",
        "--config",
        str(sparse_cfg),
        "--l3",
        "gemini-carbon-low",
    )
    assert sparse_proc.returncode != 0
    assert "carbon" in sparse_proc.stderr.lower()
    assert "l3" not in json.loads(sparse_cfg.read_text(encoding="utf-8"))["models"]


# ---------------------------------------------------------------------------
# fractalpus_cli.py: doctor L3 models & topology budget checks
# ---------------------------------------------------------------------------


def test_cli_doctor_passes_on_default_pre_6a_repo(tmp_path: Path) -> None:
    repo = tmp_path / "pre6a_repo"
    _init_repo(repo)

    proc = _run_cli("doctor", "--repo", str(repo), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["topology_config"]["status"] == "PASS", by_name["topology_config"]
    assert by_name["l3_models"]["status"] == "PASS", by_name["l3_models"]
    assert "fallback" in by_name["l3_models"]["detail"] or "l3=" in by_name["l3_models"]["detail"]

    human = _run_cli("doctor", "--repo", str(repo))
    assert human.returncode == 0, human.stdout + human.stderr
    assert "l3_models" in human.stdout
    assert "Result: OK" in human.stdout


@pytest.mark.parametrize("enforce_mode", ["off", "nudge", "strict"])
def test_cli_doctor_passes_with_full_l3_config(tmp_path: Path, enforce_mode: str) -> None:
    repo = tmp_path / f"full_l3_{enforce_mode}"
    cfg_path = _init_repo(repo)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["models"]["l3"] = "gemini-helium-medium"
    cfg["models"]["l3_subagent"] = "gemini-helium-low"
    cfg["topology"]["max_parallel_l3_per_l2"] = 4
    cfg["topology"]["max_subagents_per_l3"] = 3
    cfg["topology"]["l2_direct_edit_soft_limit"] = 5
    cfg["topology"]["l2_enforce_mode"] = enforce_mode
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    proc = _run_cli("doctor", "--repo", str(repo), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["topology_config"]["status"] == "PASS"
    assert "max_parallel_l3_per_l2=4" in by_name["topology_config"]["detail"]
    assert "max_subagents_per_l3=3" in by_name["topology_config"]["detail"]
    assert "l2_direct_edit_soft_limit=5" in by_name["topology_config"]["detail"]
    assert f"l2_enforce_mode={enforce_mode}" in by_name["topology_config"]["detail"]
    assert by_name["l3_models"]["status"] == "PASS"
    assert "l3=gemini-helium-medium" in by_name["l3_models"]["detail"]
    assert "l3_subagent=gemini-helium-low" in by_name["l3_models"]["detail"]


@pytest.mark.parametrize(
    "section,key,bad_value,expected_check",
    [
        ("models", "l3", "gemini-carbon-medium", "l3_models"),
        ("models", "l3", "gemini-4-neon-high", "l3_models"),
        ("models", "l3", "", "l3_models"),
        ("models", "l3_subagent", "claude-sonnet-4", "l3_models"),
        ("models", "l3_subagent", 123, "l3_models"),
        ("topology", "max_parallel_l3_per_l2", 0, "topology_config"),
        ("topology", "max_parallel_l3_per_l2", -1, "topology_config"),
        ("topology", "max_parallel_l3_per_l2", True, "topology_config"),
        ("topology", "max_subagents_per_l3", 0, "topology_config"),
        ("topology", "max_subagents_per_l3", -2, "topology_config"),
        ("topology", "l2_direct_edit_soft_limit", 0, "topology_config"),
        ("topology", "l2_enforce_mode", "invalid-mode", "topology_config"),
        ("topology", "l2_enforce_mode", 42, "topology_config"),
    ],
)
def test_cli_doctor_fails_on_invalid_l3_models_or_topology(
    tmp_path: Path,
    section: str,
    key: str,
    bad_value: object,
    expected_check: str,
) -> None:
    repo = tmp_path / "invalid_l3_repo"
    cfg_path = _init_repo(repo)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg[section][key] = bad_value
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    proc = _run_cli("doctor", "--repo", str(repo), "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name[expected_check]["status"] == "FAIL", by_name[expected_check]
    assert key in by_name[expected_check]["detail"]

    human = _run_cli("doctor", "--repo", str(repo))
    assert human.returncode == 1
    assert "Result: FAIL" in human.stdout
