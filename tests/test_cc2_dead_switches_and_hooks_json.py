from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION_START_PATH = REPO_ROOT / "hooks" / "session_start.py"
PRE_TOOL_USE_PATH = REPO_ROOT / "hooks" / "pre_tool_use_dispatcher.py"
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"

DEAD_SWITCH_ENV_VARS = (
    "FRACTALPUS_ENABLE_LIVE_CONSENT_MEMORY",
    "FRACTALPUS_ENABLE_RECOVER_INTENT",
    "FRACTALPUS_ENABLE_SMARTSCRIPTS_BOOTSTRAP",
    "FRACTALPUS_ENABLE_CAPABILITY_COMPASS",
)

EXPECTED_PRE_TOOL_USE_MATCHERS = (
    "run_command",
    "read_file",
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "swarm",
    "invoke_subagent",
    "send_message",
    "exit_plan_mode",
    "manage_task",
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_no_dead_enable_switches_remain_in_session_start() -> None:
    text = SESSION_START_PATH.read_text(encoding="utf-8")
    for env_var in DEAD_SWITCH_ENV_VARS:
        assert env_var not in text, f"Found dead opt-in switch {env_var} in hooks/session_start.py"


def test_no_dead_skills_mesh_stubs_remain() -> None:
    ss_text = SESSION_START_PATH.read_text(encoding="utf-8")
    ptu_text = PRE_TOOL_USE_PATH.read_text(encoding="utf-8")
    assert "_dispatch_skills_mesh_session_start" not in ss_text
    assert "_format_skills_mesh_receipt" not in ss_text
    assert "_run_skills_mesh_pre_tool_use" not in ptu_text


def test_session_start_organs_run_without_enable_env_vars(tmp_path: Path, monkeypatch) -> None:
    for env_var in DEAD_SWITCH_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)
    for disable_var in (
        "FRACTALPUS_DISABLE_LIVE_CONSENT_MEMORY",
        "FRACTALPUS_DISABLE_RECOVER_INTENT",
        "FRACTALPUS_DISABLE_SMARTSCRIPTS_BOOTSTRAP",
        "FRACTALPUS_DISABLE_CAPABILITY_COMPASS",
    ):
        monkeypatch.delenv(disable_var, raising=False)

    mod = _load_module("_test_session_start_cc2", SESSION_START_PATH)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    fake_ri_receipt = SimpleNamespace(
        triggered=False,
        reason="clean",
        mode="background",
        unmined_sessions_detected=0,
        debounced=False,
        elapsed_ms=0.5,
        harnesses_detected=(),
        to_dict=lambda: {"triggered": False},
    )
    with patch(
        "fractalpus.recover_intent.session_trigger.evaluate_and_trigger_recover_intent",
        return_value=fake_ri_receipt,
    ) as mock_ri:
        _hint, detail = mod._dispatch_recover_intent_session_trigger(tmp_path, ops_dir=ops_dir)
    assert mock_ri.called
    assert isinstance(detail, dict)

    fake_bs_result = {"status": "ok", "cached": True, "stacks": [], "seeded_packs": [], "elapsed_ms": 0.2}
    with patch(
        "fractalpus.smartscripts.project_bootstrap.ensure_project_smartscripts",
        return_value=fake_bs_result,
    ) as mock_bs:
        _notice, bs_detail = mod._dispatch_smartscripts_project_bootstrap(tmp_path, ops_dir=ops_dir)
    assert mock_bs.called
    assert isinstance(bs_detail, dict)

    with patch(
        "fractalpus.capability_discovery.render_capability_compass",
        return_value="Compass ready",
    ) as mock_cc:
        rendered = mod._dispatch_capability_compass(tmp_path)
    assert mock_cc.called
    assert rendered == "Compass ready"


def test_hooks_json_rejects_empty_braces_across_pre_invocation_and_pre_tool_use() -> None:
    raw_bytes = HOOKS_JSON_PATH.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "hooks.json must be BOM-less UTF-8"
    data = json.loads(raw_bytes.decode("utf-8"))

    pre_inv_hooks = data["fractalpus-pre-invocation"]["PreInvocation"]
    assert len(pre_inv_hooks) >= 1
    for hook in pre_inv_hooks:
        cmd = hook["command"]
        assert "!=b'{}'" in cmd, "PreInvocation must reject empty {} fast-path payloads"

    ptu_by_matcher = {
        entry["matcher"]: entry["hooks"]
        for entry in data["fractalpus-pre-tool-use"]["PreToolUse"]
    }
    for matcher in EXPECTED_PRE_TOOL_USE_MATCHERS:
        assert matcher in ptu_by_matcher, f"Missing PreToolUse matcher: {matcher}"
        for hook in ptu_by_matcher[matcher]:
            cmd = hook["command"]
            assert "!=b'{}'" in cmd, f"PreToolUse:{matcher} must reject empty {{}} fast-path payloads"
