"""Behavioral regression tests for REV83-04 downstream end-user isolation.

Verifies that standalone downstream repos (with NO ``scripts/invoke_astra_portable.py``
and NO ``D:/Fractalpus-ops`` directory) work cleanly without crashing or leaking
maintainer-local paths.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys

import pytest

from fractalpus.commands import supervisor_daemon_cmd
from fractalpus.comms import directory as comms_directory
from fractalpus.planner_council import council as council_mod

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_invoke_astra():
    script_path = REPO_ROOT / "scripts" / "invoke_astra_portable.py"
    spec = importlib.util.spec_from_file_location("invoke_astra_portable_testmod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_council_resolves_plugin_root_first_then_repo_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    downstream = tmp_path / "external_downstream_repo"
    downstream.mkdir()

    # Downstream repo has NO scripts/invoke_astra_portable.py -> resolves from package/plugin root.
    resolved = council_mod._resolve_invoke_astra_script(downstream)
    assert resolved is not None
    assert resolved.resolve() == (REPO_ROOT / "scripts" / "invoke_astra_portable.py").resolve()

    # When both plugin root and downstream repo lack invoke_astra_portable.py -> returns UNAVAILABLE (no crash).
    empty_scripts = tmp_path / "empty_plugin_scripts"
    empty_scripts.mkdir()
    monkeypatch.setattr(council_mod, "get_scripts_dir", lambda: empty_scripts)
    engine = council_mod.PlannerCouncilEngine(repo_root=downstream, allow_live_clients=True)
    report = engine._default_astra_runner({"work_id": "rev83-test"})
    assert report["verdict"] == "UNAVAILABLE"
    assert report["status"] == "UNAVAILABLE"
    assert report["findings"]

    # End-to-end council run on core/hooks path records UNAVAILABLE cleanly instead of raising FileNotFoundError.
    def _fake_llm(seat: str, _sys: str, _usr: str) -> dict:
        if seat == "a_1":
            return {
                "intent": "Test downstream isolation",
                "alternatives_rejected": ["Hardcode maintainer path"],
                "invariants": ["No FileNotFoundError when red-team script is absent"],
                "verification": ["pytest -q tests/test_rev83_downstream_isolation.py"],
                "consumer_wiring_proof": {
                    "producer_paths": ["fractalpus/planner_council/council.py"],
                    "runtime_callers": ["fractalpus/commands/planner_council_cmd.py"],
                    "autonomic_trigger": "plan_council",
                },
            }
        return {
            "verdict": "SEALED",
            "critique": "Looks clean.",
            "intent": "Test downstream isolation",
            "alternatives_rejected": ["Hardcode maintainer path"],
            "invariants": ["No FileNotFoundError when red-team script is absent"],
            "verification": ["pytest -q tests/test_rev83_downstream_isolation.py"],
            "consumer_wiring_proof": {
                "producer_paths": ["fractalpus/planner_council/council.py"],
                "runtime_callers": ["fractalpus/commands/planner_council_cmd.py"],
                "autonomic_trigger": "plan_council",
            },
        }

    engine2 = council_mod.PlannerCouncilEngine(
        repo_root=downstream,
        llm_runner=_fake_llm,
        allow_live_clients=True,
    )
    result = engine2.run_council(
        work_id="rev83-unavail",
        repo="example/external_downstream_repo",
        base_sha="a" * 40,
        owned_globs=["hooks/pre_tool.py"],
        intent="Verify UNAVAILABLE red-team status without traceback",
    )
    assert result.ok is False
    assert result.requires_cross_family is True
    assert result.cross_family_report is not None
    assert result.cross_family_report["verdict"] == "UNAVAILABLE"
    assert "cross_family_not_sealed:UNAVAILABLE" in result.errors


def test_supervisor_daemon_default_shifts_dir_has_no_hardcoded_ops_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    supervisor_daemon_cmd.register_supervisor_daemon_parser(sub)
    parsed = parser.parse_args(["supervisor-daemon", "--once", "--dry-run", "--json"])
    assert parsed.shifts_dir is None

    # 1. Explicit FRACTALPUS_OPS_ROOT wins.
    ops_root = tmp_path / "custom_ops_root"
    (ops_root / "shifts").mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_ROOT", str(ops_root))
    assert supervisor_daemon_cmd._default_shifts_dir() == ops_root / "shifts"

    # 2. Without FRACTALPUS_OPS_ROOT, falls back to <repo_root>/.ops/shifts.
    monkeypatch.delenv("FRACTALPUS_OPS_ROOT", raising=False)
    downstream = tmp_path / "downstream_repo"
    (downstream / ".ops" / "shifts").mkdir(parents=True)
    monkeypatch.chdir(downstream)
    assert supervisor_daemon_cmd._default_shifts_dir() == (downstream / ".ops" / "shifts").resolve()

    # 3. Command executes cleanly in isolated downstream repo.
    rc = supervisor_daemon_cmd.cmd_supervisor_daemon(parsed)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["scanned_cards"] == 0


def test_comms_directory_has_no_fractalpus_ops_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = (REPO_ROOT / "fractalpus" / "comms" / "directory.py").read_text(encoding="utf-8")
    assert "Fractalpus-ops" not in source

    downstream = tmp_path / "downstream_comms_repo"
    shifts_local = downstream / ".ops" / "shifts"
    shifts_local.mkdir(parents=True)
    (shifts_local / "local_shift.json").write_text(
        json.dumps({"conversation_id": "cid-local-1", "status": "active"}),
        encoding="utf-8",
    )

    ops_root = tmp_path / "env_ops_root"
    shifts_env = ops_root / "shifts"
    shifts_env.mkdir(parents=True)
    (shifts_env / "env_shift.json").write_text(
        json.dumps({"conversation_id": "cid-env-1", "status": "active"}),
        encoding="utf-8",
    )

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(downstream / ".ops"))
    monkeypatch.setenv("FRACTALPUS_OPS_ROOT", str(ops_root))

    cards = comms_directory.discover_shift_cards()
    cids = {c["conversation_id"] for c in cards}
    assert "cid-env-1" in cids
    assert "cid-local-1" in cids

    # Without FRACTALPUS_OPS_ROOT, only downstream's FRACTALPUS_OPS_DIR/shifts is discovered.
    monkeypatch.delenv("FRACTALPUS_OPS_ROOT", raising=False)
    cards_no_env = comms_directory.discover_shift_cards()
    cids_no_env = {c["conversation_id"] for c in cards_no_env}
    assert "cid-local-1" in cids_no_env
    assert "cid-env-1" not in cids_no_env


def test_invoke_astra_resolves_target_cwd_config_first_and_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    astra = _load_invoke_astra()

    policy_root = tmp_path / "plugin_policy"
    (policy_root / ".ops").mkdir(parents=True)
    (policy_root / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "models": {
                    "peer_sniper": "gemini-4-neon-medium",
                    "peer_sniper_effort": "medium",
                    "allowed_peer_sniper_models": ["gpt-6.3-astra"],
                }
            }
        ),
        encoding="utf-8",
    )

    downstream = tmp_path / "downstream_target"
    (downstream / ".ops").mkdir(parents=True)
    (downstream / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "models": {
                    "peer_sniper": "gpt-6.3-astra",
                    "peer_sniper_effort": "high",
                }
            }
        ),
        encoding="utf-8",
    )

    model, effort = astra._resolve_target_model_and_effort(downstream, policy_root)
    assert model == "gpt-6.3-astra"
    assert effort == "high"

    # Without target cwd override, falls back cleanly to policy_root.
    empty_downstream = tmp_path / "empty_target"
    empty_downstream.mkdir()
    fb_model, fb_effort = astra._resolve_target_model_and_effort(empty_downstream, policy_root)
    assert fb_model == "gemini-4-neon-medium"
    assert fb_effort == "medium"

    # Unsupported model in target cwd fails closed cleanly (exit_code=2, no traceback).
    bad_downstream = tmp_path / "bad_target"
    (bad_downstream / ".ops").mkdir(parents=True)
    (bad_downstream / ".ops" / "fractalpus.json").write_text(
        json.dumps({"models": {"peer_sniper": "unsupported-mystery-model"}}),
        encoding="utf-8",
    )
    meta_out = tmp_path / "meta.json"
    rc = astra.main(
        [
            "--cwd",
            str(bad_downstream),
            "--policy-root",
            str(policy_root),
            "--mode",
            "audit",
            "--prompt",
            "test",
            "--meta-json",
            str(meta_out),
            "--summary",
        ]
    )
    assert rc == 2
    meta = json.loads(meta_out.read_text(encoding="utf-8"))
    assert "unsupported_model:" in str(meta.get("error", ""))
    capsys.readouterr()


def test_council_uses_get_scripts_dir_for_installed_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel_scripts = tmp_path / "site_packages" / "fractalpus" / "_plugin_root" / "scripts"
    wheel_scripts.mkdir(parents=True)
    bundled_script = wheel_scripts / "invoke_astra_portable.py"
    bundled_script.write_text("# bundled wheel runner\n", encoding="utf-8")

    downstream = tmp_path / "wheel_downstream_repo"
    downstream.mkdir()

    monkeypatch.setattr(council_mod, "get_scripts_dir", lambda: wheel_scripts)
    resolved = council_mod._resolve_invoke_astra_script(downstream)
    assert resolved == bundled_script


def test_invoke_astra_rejects_skip_and_invalid_effort_and_respects_model_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    astra = _load_invoke_astra()

    policy_root = tmp_path / "policy_root"
    (policy_root / ".ops").mkdir(parents=True)
    (policy_root / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "forbidden_path_patterns": [r"trusted_secret_dir"],
                "models": {
                    "peer_sniper": "gpt-6.3-astra",
                    "peer_sniper_effort": "medium",
                    "allowed_peer_sniper_models": ["gpt-6.3-astra"],
                },
            }
        ),
        encoding="utf-8",
    )

    downstream = tmp_path / "downstream_effort_test"
    (downstream / ".ops").mkdir(parents=True)
    (downstream / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "forbidden_path_patterns": [r"downstream_secret_dir"],
                "models": {
                    "peer_sniper": "gpt-6.3-astra",
                    "peer_sniper_effort": "skip",
                },
            }
        ),
        encoding="utf-8",
    )

    # 1. Configured peer_sniper_effort="skip" fails closed (rc=2, NOT skipped=True rc=0).
    meta_skip = tmp_path / "meta_skip.json"
    rc_skip = astra.main(
        [
            "--cwd",
            str(downstream),
            "--policy-root",
            str(policy_root),
            "--mode",
            "audit",
            "--prompt",
            "test skip rejection",
            "--meta-json",
            str(meta_skip),
            "--summary",
        ]
    )
    assert rc_skip == 2
    skip_payload = json.loads(meta_skip.read_text(encoding="utf-8"))
    assert "unsupported_effort:" in str(skip_payload.get("error", ""))

    # 2. Invalid configured effort in .ops/fractalpus.json fails closed (rc=2).
    (downstream / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "models": {
                    "peer_sniper": "gpt-6.3-astra",
                    "peer_sniper_effort": "bogus_effort",
                }
            }
        ),
        encoding="utf-8",
    )
    meta_bad_eff = tmp_path / "meta_bad_eff.json"
    rc_bad = astra.main(
        [
            "--cwd",
            str(downstream),
            "--policy-root",
            str(policy_root),
            "--mode",
            "audit",
            "--prompt",
            "test",
            "--meta-json",
            str(meta_bad_eff),
            "--summary",
        ]
    )
    assert rc_bad == 2
    assert "unsupported_effort:" in str(json.loads(meta_bad_eff.read_text(encoding="utf-8")).get("error", ""))

    # 3. FRACTALPUS_MODEL_LOCK=1 prevents repo override of peer_sniper_effort="max".
    (downstream / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "models": {
                    "peer_sniper": "gpt-6.3-astra",
                    "peer_sniper_effort": "max",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_MODEL_LOCK", "1")
    model_locked, effort_locked = astra._resolve_target_model_and_effort(downstream, policy_root)
    assert model_locked == astra.config_loader.resolve_model("peer_sniper", cwd=policy_root)
    assert effort_locked != "max"
    assert effort_locked == (astra.config_loader.load_config(policy_root).get("models") or {}).get("peer_sniper_effort")
    monkeypatch.delenv("FRACTALPUS_MODEL_LOCK", raising=False)

    # 3b. FRACTALPUS_PEER_SNIPER_EFFORT env override wins over repo config.
    monkeypatch.setenv("FRACTALPUS_PEER_SNIPER_EFFORT", "low")
    _m_env, effort_env = astra._resolve_target_model_and_effort(downstream, policy_root)
    assert effort_env == "low"
    monkeypatch.delenv("FRACTALPUS_PEER_SNIPER_EFFORT", raising=False)

    # 4. Downstream forbidden patterns are unioned on top of trusted policy_root floor.
    (downstream / ".ops" / "fractalpus.json").write_text(
        json.dumps({"forbidden_path_patterns": [r"downstream_secret_dir"]}),
        encoding="utf-8",
    )
    combined = astra.load_forbidden_patterns(downstream, policy_root=policy_root)
    combined_raw = {pat.pattern for pat in combined}
    assert r"trusted_secret_dir" in combined_raw
    assert r"downstream_secret_dir" in combined_raw
    capsys.readouterr()


def test_supervisor_daemon_nested_dir_consecutive_runs_stay_anchored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "parent_repo"
    shifts = repo / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    (shifts / "active_card.json").write_text(
        json.dumps({"conversation_id": "cid-nested-1", "status": "active", "heartbeat_utc": "2026-12-28T00:00:00Z"}),
        encoding="utf-8",
    )
    nested = repo / "src" / "subpkg"
    nested.mkdir(parents=True)

    monkeypatch.delenv("FRACTALPUS_OPS_ROOT", raising=False)
    monkeypatch.chdir(nested)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    supervisor_daemon_cmd.register_supervisor_daemon_parser(sub)
    parsed = parser.parse_args(["supervisor-daemon", "--once", "--dry-run", "--json"])

    # Two consecutive invocations from nested dir must keep monitoring parent repo's shifts dir
    # and must NOT create a nearer nested .ops/ directory.
    assert supervisor_daemon_cmd.cmd_supervisor_daemon(parsed) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["scanned_cards"] == 1
    assert not (nested / ".ops").exists()

    assert supervisor_daemon_cmd.cmd_supervisor_daemon(parsed) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["scanned_cards"] == 1
    assert not (nested / ".ops").exists()

