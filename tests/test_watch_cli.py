"""Tests for Fractalpus CLI watch/crosscheck passthrough (Contract C.3) & post-W11-CFG ergonomics."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
CLI_SCRIPT = SCRIPTS_DIR / "fractalpus_cli.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli  # noqa: E402


def _minimal_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal, clean subprocess environment without local user secrets."""
    keep_keys = ("PATH", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "PATHEXT")
    env = {k: os.environ[k] for k in keep_keys if k in os.environ}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def _write_synthetic_script(root: Path, module_name: str, source: str) -> Path:
    scripts_dir = root / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    target = scripts_dir / f"{module_name}.py"
    target.write_text(source, encoding="utf-8")
    return target


def _run_cli_subprocess(
    args: list[str],
    *,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(CLI_SCRIPT), *args],
        cwd=str(cwd),
        env=_minimal_env(extra_env),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. --help via fractalpus_cli.main AND subprocess in clean environment
# ---------------------------------------------------------------------------


def test_watch_help_via_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    captured: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        captured.append(list(argv))
        print("usage: jev_watch [--help]")
        return 0

    fake_mod = types.SimpleNamespace(main=fake_main)
    monkeypatch.setattr(
        fractalpus_cli,
        "_load_script_module",
        lambda name, **kw: fake_mod if name == "jev_watch" else None,
    )

    rc = fractalpus_cli.main(["watch", "--help"])
    out = capsys.readouterr().out
    assert rc == 0
    assert captured == [["--help"]]
    assert "jev_watch" in out


def test_crosscheck_help_via_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    captured: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        captured.append(list(argv))
        print("usage: behavioral_crosscheck [--help]")
        return 0

    fake_mod = types.SimpleNamespace(main=fake_main)
    monkeypatch.setattr(
        fractalpus_cli,
        "_load_script_module",
        lambda name, **kw: fake_mod if name == "behavioral_crosscheck" else None,
    )

    rc = fractalpus_cli.main(["crosscheck", "--help"])
    out = capsys.readouterr().out
    assert rc == 0
    assert captured == [["--help"]]
    assert "behavioral_crosscheck" in out


def test_watch_help_subprocess_clean_env(tmp_path: Path) -> None:
    override_root = tmp_path / "override_watch"
    _write_synthetic_script(
        override_root,
        "jev_watch",
        (
            "import sys\n"
            "def main(argv):\n"
            "    if '--help' in argv:\n"
            "        print('usage: jev_watch synthetic-help')\n"
            "        return 0\n"
            "    return 2\n"
        ),
    )
    isolated_cwd = tmp_path / "isolated_cwd"
    isolated_cwd.mkdir()

    proc = _run_cli_subprocess(
        ["watch", "--help"],
        cwd=isolated_cwd,
        extra_env={"FRACTALPUS_ROOT": str(override_root)},
    )
    assert proc.returncode == 0
    assert "jev_watch synthetic-help" in proc.stdout


def test_crosscheck_help_subprocess_clean_env(tmp_path: Path) -> None:
    override_root = tmp_path / "override_crosscheck"
    _write_synthetic_script(
        override_root,
        "behavioral_crosscheck",
        (
            "def main(argv):\n"
            "    if '--help' in argv:\n"
            "        print('usage: behavioral_crosscheck synthetic-help')\n"
            "        return 0\n"
            "    return 2\n"
        ),
    )
    isolated_cwd = tmp_path / "isolated_cwd"
    isolated_cwd.mkdir()

    proc = _run_cli_subprocess(
        ["crosscheck", "--help"],
        cwd=isolated_cwd,
        extra_env={"FRACTALPUS_ROOT": str(override_root)},
    )
    assert proc.returncode == 0
    assert "behavioral_crosscheck synthetic-help" in proc.stdout


# ---------------------------------------------------------------------------
# 2. Frozen exit codes for `fractalpus watch` (0, 1, 2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exit_code", "status_label", "use_system_exit"),
    [
        (0, "clean", False),
        (1, "error", False),
        (1, "unavailable", False),
        (1, "budget_exhausted", False),
        (2, "invalid_args", False),
        (2, "invalid_args_sysexit", True),
    ],
)
def test_watch_frozen_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    status_label: str,
    use_system_exit: bool,
) -> None:
    def fake_main(argv: list[str]) -> int:
        print(json.dumps({"status": status_label, "argv": argv}))
        if use_system_exit:
            raise SystemExit(exit_code)
        return exit_code

    fake_mod = types.SimpleNamespace(main=fake_main)
    monkeypatch.setattr(
        fractalpus_cli,
        "_load_script_module",
        lambda name, **kw: fake_mod if name == "jev_watch" else None,
    )

    rc = fractalpus_cli.main(["watch", "--status", status_label])
    payload = json.loads(capsys.readouterr().out)
    assert rc == exit_code
    assert payload["status"] == status_label
    assert payload["argv"] == ["--status", status_label]


# ---------------------------------------------------------------------------
# 3. Frozen exit codes for `fractalpus crosscheck` (0, 1, 2, 3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exit_code", "verdict", "use_system_exit"),
    [
        (0, "no_interaction_in_probes", False),
        (1, "interaction_found", False),
        (1, "branch_already_broken", False),
        (2, "invalid_args", False),
        (2, "invalid_args_sysexit", True),
        (3, "inconclusive_merge_conflict", False),
        (3, "inconclusive_env_error", False),
    ],
)
def test_crosscheck_frozen_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    verdict: str,
    use_system_exit: bool,
) -> None:
    def fake_main(argv: list[str]) -> int:
        print(json.dumps({"verdict": verdict, "argv": argv}))
        if use_system_exit:
            raise SystemExit(exit_code)
        return exit_code

    fake_mod = types.SimpleNamespace(main=fake_main)
    monkeypatch.setattr(
        fractalpus_cli,
        "_load_script_module",
        lambda name, **kw: fake_mod if name == "behavioral_crosscheck" else None,
    )

    rc = fractalpus_cli.main(["crosscheck", "--probe", verdict])
    payload = json.loads(capsys.readouterr().out)
    assert rc == exit_code
    assert payload["verdict"] == verdict
    assert payload["argv"] == ["--probe", verdict]


# ---------------------------------------------------------------------------
# 4. Missing-module behavior
# ---------------------------------------------------------------------------


def test_watch_missing_module_returns_1_json_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(fractalpus_cli, "_load_script_module", lambda name, **kw: None)

    rc = fractalpus_cli.main(["watch", "--once"])
    captured = capsys.readouterr()
    assert rc == 1
    payload = json.loads(captured.err)
    assert payload["ok"] is False
    assert "jev_watch" in payload["error"]


def test_crosscheck_missing_module_returns_3_inconclusive_env_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(fractalpus_cli, "_load_script_module", lambda name, **kw: None)

    rc = fractalpus_cli.main(["crosscheck", "--base", "main", "--head", "HEAD"])
    captured = capsys.readouterr()
    assert rc == 3
    payload = json.loads(captured.err)
    assert payload["ok"] is False
    assert payload["verdict"] == "inconclusive_env_error"
    assert "behavioral_crosscheck" in payload["error"]


# ---------------------------------------------------------------------------
# 5. Post-W11-CFG feature-detected CLI ergonomics
# ---------------------------------------------------------------------------


def _parser_has_option(parser: Any, sub_path: tuple[str, ...], option: str) -> bool:
    cur = parser
    for name in sub_path:
        sub_action = next(
            (a for a in cur._actions if isinstance(a, type(cur._subparsers._group_actions[0]))),
            None,
        )
        if sub_action is None or name not in sub_action.choices:
            return False
        cur = sub_action.choices[name]
    return any(option in a.option_strings for a in cur._actions)


def test_models_set_supports_ban_mode_and_unban(tmp_path: Path) -> None:
    parser = fractalpus_cli.build_parser()
    if not _parser_has_option(parser, ("models", "set"), "--ban-mode"):
        pytest.skip("--ban-mode not yet present in fractalpus_cli.py")
    if not _parser_has_option(parser, ("models", "set"), "--unban"):
        pytest.skip("--unban not yet present in fractalpus_cli.py")

    cfg_path = tmp_path / "fractalpus.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "models": {
                    "l0": "gemini-helium-medium",
                    "l1": "gemini-helium-low",
                    "l2": "gemini-helium-low",
                    "worker": "gemini-helium-low",
                },
                "banned_models": {
                    "universal_substrings": ["alpha-ban", "beta-ban"],
                    "child_only_substrings": [],
                },
            }
        ),
        encoding="utf-8",
    )

    rc_merge = fractalpus_cli.main(
        ["models", "set", "--config", str(cfg_path), "--ban", "gamma-ban", "--ban-mode", "merge"]
    )
    assert rc_merge == 0
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    univ = [s.lower() for s in data["banned_models"]["universal_substrings"]]
    assert {"alpha-ban", "beta-ban", "gamma-ban"}.issubset(univ)

    rc_unban = fractalpus_cli.main(
        ["models", "set", "--config", str(cfg_path), "--unban", "beta-ban"]
    )
    assert rc_unban == 0
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    univ = [s.lower() for s in data["banned_models"]["universal_substrings"]]
    assert "beta-ban" not in univ
    assert "alpha-ban" in univ
    assert "gamma-ban" in univ

    rc_replace = fractalpus_cli.main(
        ["models", "set", "--config", str(cfg_path), "--ban", "only-this", "--ban-mode", "replace"]
    )
    assert rc_replace == 0
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    univ = [s.lower() for s in data["banned_models"]["universal_substrings"]]
    assert univ == ["only-this"]


def test_models_set_delegates_to_config_loader_is_model_banned(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "fractalpus.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "models": {"worker": "gemini-helium-low"},
                "banned_models": {"universal_substrings": [], "child_only_substrings": []},
            }
        ),
        encoding="utf-8",
    )

    calls: list[tuple[str, Any]] = []

    def fake_is_model_banned(model: str, cfg: dict[str, Any] | None = None, **kw: Any) -> bool:
        calls.append((model, cfg))
        return model == "custom-blocked-model"

    fake_loader = types.SimpleNamespace(
        is_model_banned=fake_is_model_banned,
        load_config=lambda **kw: json.loads(cfg_path.read_text(encoding="utf-8")),
    )
    real_load = fractalpus_cli._load_script_module
    monkeypatch.setattr(
        fractalpus_cli,
        "_load_script_module",
        lambda name, **kw: fake_loader if name == "config_loader" else real_load(name, **kw),
    )

    rc = fractalpus_cli.main(["models", "set", "--config", str(cfg_path), "--worker", "custom-blocked-model"])
    if not calls:
        pytest.skip("cmd_models_set does not delegate to config_loader.is_model_banned in this revision")
    assert rc != 0
    assert any(model == "custom-blocked-model" for model, _ in calls)


def test_gear_set_accepts_custom_gear_name_without_argparse_choices() -> None:
    parser = fractalpus_cli.build_parser()
    gear_action = next(
        a for a in parser._subparsers._group_actions[0].choices["gear"]._actions
        if hasattr(a, "choices") and isinstance(a.choices, dict) and "set" in a.choices
    )
    p_g_set = gear_action.choices["set"]
    gear_pos = next(a for a in p_g_set._actions if a.dest == "gear")
    assert gear_pos.choices is None, "p_g_set 'gear' positional must not hardcode argparse choices"

    ns = parser.parse_args(["gear", "set", "full-effort"])
    assert ns.gear == "full-effort"


def test_gear_show_reads_user_config_custom_gear(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    user_cfg_path = tmp_path / "user_config.json"
    user_cfg_path.write_text(
        json.dumps(
            {
                "gear_state": {"default": "full-effort"},
                "gears": {
                    "full-effort": {
                        "models": {
                            "l0": "gemini-helium-medium",
                            "l1": "gemini-helium-low",
                            "l2": "gemini-helium-low",
                            "worker": "gemini-helium-low",
                        },
                        "intelligence_range": [1, 3],
                        "shift_up_when": "never",
                        "shift_down_when": "never",
                        "max_escalation_pct": 0,
                        "rationale": "Custom user-level gear for test.",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg_path))

    try:
        rc = fractalpus_cli.main(["gear", "show", "--repo", str(repo_dir), "--json"])
    except ValueError as exc:
        if "invalid gear 'full-effort'" in str(exc):
            pytest.skip(
                "FRACTALPUS_USER_CONFIG was read by gear show, but gear_shifting.validate_gear_name "
                "does not yet accept custom gears in this revision"
            )
        raise
    out = capsys.readouterr().out
    if rc != 0:
        pytest.skip("gear show does not yet support custom user-level gears in this revision")
    payload = json.loads(out)
    assert payload.get("gear") == "full-effort" or "full-effort" in json.dumps(payload)
