"""Behavioral tests for DM-2 #8587 bidirectional 5-harness config drift auto-healer."""

from __future__ import annotations

import json
from pathlib import Path

import tomllib

from fractalpus.native_cutover import __main__ as native_cutover_cli
from fractalpus.native_cutover.harness_drift_healer import (
    DEFAULT_CODEX_TOML_RELPATH,
    default_canonical_mcp_entry,
    detect_harness_drift,
    heal_harness_drift,
)
from fractalpus.native_cutover.harness_hook_compiler import (
    SUPPORTED_TARGETS,
    TARGET_RELATIVE_PATHS,
    compile_harness,
    default_canonical_spec,
)


def _write_json(path: Path, payload: dict) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    path.write_bytes(raw)
    return raw


def _seed_clobbered_5_harnesses(root: Path) -> tuple[dict[str, bytes], str]:
    """Seed all 5 harnesses with clobbered Fractalpus entries plus custom user state."""
    spec = default_canonical_spec()
    pre_heal_bytes: dict[str, bytes] = {}

    for target in SUPPORTED_TARGETS:
        compiled = compile_harness(spec, target)
        hooks_map = dict(compiled["hooks"])
        first_event = next(iter(hooks_map.keys()))

        # Preserve a custom user hook in the shared event AND clobber the Fractalpus hook.
        clobbered_hooks = dict(hooks_map)
        clobbered_hooks[first_event] = [
            {"command": "my-custom-user-hook --flag", "description": "user owned"},
            {"command": "fractalpus hook clobbered-by-ide", "description": "Fractalpus clobbered"},
        ]

        payload = {
            "userCustomTopKey": {"keep": True, "count": 42},
            "hooks": {
                **clobbered_hooks,
                "customUserEvent": [{"command": "echo keep-me"}],
            },
            "mcpServers": {
                "user_custom_mcp": {"command": "my-mcp", "args": ["--port", "9000"]},
                "fractalpus": {"command": "broken-ide-binary", "args": ["--bad"]},
            },
        }
        path = root / TARGET_RELATIVE_PATHS[target]
        pre_heal_bytes[str(path)] = _write_json(path, payload)

    toml_path = root / DEFAULT_CODEX_TOML_RELPATH
    toml_path.parent.mkdir(parents=True, exist_ok=True)
    toml_text = (
        "# Top-level user comment - must survive verbatim\n"
        'model = "o4-mini"  # inline comment\n'
        "\n"
        "[mcp_servers.user_custom]\n"
        'command = "custom-server"\n'
        'args = ["--safe"]\n'
        "\n"
        "[mcp_servers.fractalpus]\n"
        'command = "clobbered-fractalpus"\n'
        'args = ["--broken"]\n'
        "\n"
        "# Trailing user section comment\n"
        "[features]\n"
        "keep_user_flag = true\n"
    )
    toml_raw = toml_text.encode("utf-8")
    toml_path.write_bytes(toml_raw)
    pre_heal_bytes[str(toml_path)] = toml_raw
    return pre_heal_bytes, toml_text


def test_detect_and_heal_all_five_harnesses_preserves_user_state_and_backups(tmp_path: Path) -> None:
    pre_heal_bytes, _ = _seed_clobbered_5_harnesses(tmp_path)

    # 1. Detect catches all 5 harnesses (including Codex TOML).
    initial = detect_harness_drift(tmp_path)
    assert not initial.ok
    assert set(initial.drifted_harnesses) == set(SUPPORTED_TARGETS)
    assert any(item.kind == "codex_toml" and item.drifted for item in initial.items)

    # 2. Heal restores all 5 harnesses atomically with .bak matching pre-heal bytes.
    heal = heal_harness_drift(tmp_path)
    assert heal.ok
    assert heal.verified_clean
    assert heal.post_heal_report.ok
    assert set(heal.drifted_harnesses) == set(SUPPORTED_TARGETS)
    assert set(heal.healed_paths) == set(pre_heal_bytes)
    assert set(heal.backup_paths) == {f"{p}.bak" for p in pre_heal_bytes}

    for orig_path_str, orig_bytes in pre_heal_bytes.items():
        bak_path = Path(f"{orig_path_str}.bak")
        assert bak_path.exists()
        assert bak_path.read_bytes() == orig_bytes

    # 3. Verify 100% custom user keys, hooks, MCP servers, and TOML comments preserved.
    canonical_mcp = default_canonical_mcp_entry()
    for target in SUPPORTED_TARGETS:
        path = tmp_path / TARGET_RELATIVE_PATHS[target]
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["userCustomTopKey"] == {"keep": True, "count": 42}
        assert data["hooks"]["customUserEvent"] == [{"command": "echo keep-me"}]
        assert data["mcpServers"]["user_custom_mcp"] == {
            "command": "my-mcp",
            "args": ["--port", "9000"],
        }
        assert data["mcpServers"]["fractalpus"] == canonical_mcp

        # Verify custom user hook inside shared event survived.
        first_event = next(iter(compile_harness(default_canonical_spec(), target)["hooks"].keys()))
        assert {"command": "my-custom-user-hook --flag", "description": "user owned"} in data["hooks"][
            first_event
        ]

    toml_path = tmp_path / DEFAULT_CODEX_TOML_RELPATH
    healed_toml = toml_path.read_text(encoding="utf-8")
    assert "# Top-level user comment - must survive verbatim" in healed_toml
    assert 'model = "o4-mini"  # inline comment' in healed_toml
    assert "# Trailing user section comment" in healed_toml
    parsed_toml = tomllib.loads(healed_toml)
    assert parsed_toml["mcp_servers"]["user_custom"] == {
        "command": "custom-server",
        "args": ["--safe"],
    }
    assert parsed_toml["mcp_servers"]["fractalpus"] == canonical_mcp
    assert parsed_toml["features"] == {"keep_user_flag": True}


def test_heal_is_idempotent_on_clean_configs(tmp_path: Path) -> None:
    _seed_clobbered_5_harnesses(tmp_path)
    first = heal_harness_drift(tmp_path)
    assert first.ok

    # Remove initial backups so we can prove the clean pass creates zero .bak files.
    for bak in first.backup_paths:
        Path(bak).unlink()

    mtimes_before = {p: Path(p).stat().st_mtime_ns for p in first.healed_paths}
    bytes_before = {p: Path(p).read_bytes() for p in first.healed_paths}

    second = heal_harness_drift(tmp_path)
    assert second.ok
    assert second.verified_clean
    assert second.healed_paths == ()
    assert second.backup_paths == ()
    assert second.drifted_harnesses == ()

    for path_str in first.healed_paths:
        assert Path(path_str).stat().st_mtime_ns == mtimes_before[path_str]
        assert Path(path_str).read_bytes() == bytes_before[path_str]
        assert not Path(f"{path_str}.bak").exists()


def test_missing_files_corrupt_json_and_selective_targets(tmp_path: Path) -> None:
    # Corrupt JSON in cursor config should be backed up verbatim before healing.
    cursor_path = tmp_path / TARGET_RELATIVE_PATHS["cursor"]
    cursor_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_bytes = b"{not valid json!!!"
    cursor_path.write_bytes(corrupt_bytes)

    # Selective target healing only touches requested targets.
    report = heal_harness_drift(tmp_path, targets=("cursor",))
    assert report.ok
    assert report.verified_clean
    assert report.targets == ("cursor",)
    assert Path(f"{cursor_path}.bak").read_bytes() == corrupt_bytes
    assert not (tmp_path / TARGET_RELATIVE_PATHS["antigravity"]).exists()

    # create_missing=False leaves missing files untouched.
    check_missing = heal_harness_drift(tmp_path, targets=("antigravity",), create_missing=False)
    assert not check_missing.ok
    assert not (tmp_path / TARGET_RELATIVE_PATHS["antigravity"]).exists()


def test_cli_heal_drift_check_and_apply(tmp_path: Path, capsys) -> None:
    rc_check = native_cutover_cli.main(
        ["heal-drift", "--repo-root", str(tmp_path), "--targets", "antigravity", "--check", "--json"]
    )
    assert rc_check == 1
    out_check = json.loads(capsys.readouterr().out)
    assert out_check["ok"] is False
    assert out_check["drifted_harnesses"] == ["antigravity"]

    rc_heal = native_cutover_cli.main(
        ["heal-drift", "--repo-root", str(tmp_path), "--targets", "antigravity", "--json"]
    )
    assert rc_heal == 0
    out_heal = json.loads(capsys.readouterr().out)
    assert out_heal["ok"] is True
    assert out_heal["verified_clean"] is True
