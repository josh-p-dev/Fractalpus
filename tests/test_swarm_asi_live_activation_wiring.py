"""Behavioral + live-receipt tests for SW-1 (#5800): Live Generation Activation Receipt Wiring & Tier-1 Canary Resilience."""

from __future__ import annotations

import ast
import inspect
import os
from pathlib import Path
from unittest.mock import patch

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.crucibles import live_contract_canaries as canaries
from fractalpus.mcp_server.live_state import (
    ack_serving_process_generation,
    read_mcp_server_live,
    read_upgrade_epoch,
    stamp_mcp_server_live_epoch,
    stamp_upgrade_epoch,
)
from fractalpus.rsi.proof_receipt import _eval_condition_4

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_stamp_upgrade_epoch_persists_sha256_and_prior_digest(tmp_path: Path) -> None:
    first = stamp_upgrade_epoch(
        tmp_path,
        version="1.0.0",
        commit_sha="aaa111",
    )
    assert first["upgrade_epoch"] == 1
    assert first["upgrade_epoch_sha256"]
    assert first["prior_generation_digest"] is None

    epoch_file = read_upgrade_epoch(tmp_path)
    assert epoch_file is not None
    assert epoch_file["upgrade_epoch_sha256"] == first["upgrade_epoch_sha256"]
    assert epoch_file["prior_generation_digest"] is None

    # skip_if_unchanged=True preserves both fields in returned dict.
    skipped = stamp_upgrade_epoch(
        tmp_path,
        version="1.0.0",
        commit_sha="aaa111",
        skip_if_unchanged=True,
    )
    assert skipped["skipped_unchanged"] is True
    assert skipped["upgrade_epoch_sha256"] == first["upgrade_epoch_sha256"]
    assert skipped["prior_generation_digest"] is None

    # Transition to epoch 2 captures epoch 1's digest as prior_generation_digest.
    second = stamp_upgrade_epoch(
        tmp_path,
        version="1.0.1",
        commit_sha="bbb222",
    )
    assert second["upgrade_epoch"] == 2
    assert second["upgrade_epoch_sha256"] != first["upgrade_epoch_sha256"]
    assert second["prior_generation_digest"] == first["upgrade_epoch_sha256"]

    epoch_file_2 = read_upgrade_epoch(tmp_path)
    assert epoch_file_2 is not None
    assert epoch_file_2["upgrade_epoch_sha256"] == second["upgrade_epoch_sha256"]
    assert epoch_file_2["prior_generation_digest"] == first["upgrade_epoch_sha256"]


def test_upgrader_stamp_keeps_pending_and_ack_activates_serving_pid(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )
    ep1 = stamp_upgrade_epoch(tmp_path, version="9.9.8", commit_sha="c1")
    ep2 = stamp_upgrade_epoch(tmp_path, version="9.9.9", commit_sha="c2")

    pending = stamp_mcp_server_live_epoch(
        tmp_path,
        observed_upgrade_epoch=ep2["upgrade_epoch"],
        observed_upgrade_epoch_sha256=ep2["upgrade_epoch_sha256"],
        prior_generation_digest=ep1["upgrade_epoch_sha256"],
        commit_sha="c2",
        version="9.9.9",
        caller_role="upgrader",
    )
    assert pending["generation_state"] == "pending"
    assert pending["reload_required"] is True
    assert pending["prior_generation_digest"] == ep1["upgrade_epoch_sha256"]

    acked = ack_serving_process_generation(
        tmp_path,
        loaded_generation=ep2["upgrade_epoch"],
        loaded_generation_sha256=ep2["upgrade_epoch_sha256"],
        commit_sha="c2",
        serving_pid=4242,
    )
    assert acked["serving_pid"] == 4242
    assert acked["pid"] == 4242
    assert acked["loaded_generation"] == ep2["upgrade_epoch"]
    assert acked["loaded_generation_digest"] == ep2["upgrade_epoch_sha256"]
    assert acked["prior_generation_digest"] == ep1["upgrade_epoch_sha256"]
    assert acked["generation_state"] == "active"
    assert acked["reload_required"] is False
    assert acked["pending_generation"] is None
    assert acked["version"] == "9.9.9"

    # Idempotent re-ack must NOT clobber prior_generation_digest.
    reacked = ack_serving_process_generation(
        tmp_path,
        loaded_generation=ep2["upgrade_epoch"],
        loaded_generation_sha256=ep2["upgrade_epoch_sha256"],
        commit_sha="c2",
        serving_pid=4242,
    )
    assert reacked["prior_generation_digest"] == ep1["upgrade_epoch_sha256"]
    assert reacked["loaded_generation_digest"] == ep2["upgrade_epoch_sha256"]


def test_daemon_supervisor_ack_serving_generation_resolves_version_and_digests(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "6.7.8"\n',
        encoding="utf-8",
    )
    ep1 = stamp_upgrade_epoch(tmp_path, version="6.7.7", commit_sha="sha1")
    ep2 = stamp_upgrade_epoch(tmp_path, version="6.7.8", commit_sha="sha2")

    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    receipt = sup.ack_serving_generation(resolve_git_sha=False)

    assert receipt["serving_pid"] == os.getpid()
    assert receipt["generation_state"] == "active"
    assert receipt["reload_required"] is False
    assert receipt["version"] == "6.7.8"
    assert receipt["loaded_generation_digest"] == ep2["upgrade_epoch_sha256"]
    assert receipt["prior_generation_digest"] == ep1["upgrade_epoch_sha256"]

    persisted = read_mcp_server_live(tmp_path)
    assert persisted is not None
    assert persisted["generation_state"] == "active"
    assert persisted["reload_required"] is False
    assert persisted["version"] == "6.7.8"


def test_daemon_supervisor_run_forever_acks_on_boot(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "7.0.0"\n',
        encoding="utf-8",
    )
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path, subsystems=("heartbeat",))
    with patch.object(sup, "tick", return_value={"ok": True, "backpressure": {}}):
        sup.run_forever(dry_run=True, max_ticks=1)

    persisted = read_mcp_server_live(tmp_path)
    assert persisted is not None
    assert persisted["generation_state"] == "active"
    assert persisted["reload_required"] is False
    assert persisted["serving_pid"] == os.getpid()
    assert persisted["loaded_generation_digest"]
    assert persisted["version"] == "7.0.0"


def test_no_nested_thread_pool_in_hooks_parity_check() -> None:
    source = inspect.getsource(canaries._check_hooks_json_pre_invocation_parity)
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else ""
            )
            assert name != "ThreadPoolExecutor", (
                "_check_hooks_json_pre_invocation_parity must not nest ThreadPoolExecutor"
            )


def test_validate_pre_invocation_hook_result_stays_strict() -> None:
    ok, errs = canaries.validate_pre_invocation_hook_result({})
    assert ok is True
    assert errs == []

    bad_key, bad_key_errs = canaries.validate_pre_invocation_hook_result({"extra": 1})
    assert bad_key is False
    assert bad_key_errs

    bad_step, bad_step_errs = canaries.validate_pre_invocation_hook_result(
        {"injectSteps": [{"systemMessage": {"metadata": {"user_markdown": 123}}}]}
    )
    assert bad_step is False
    assert bad_step_errs


def test_live_contract_canaries_structure_and_strict_execution() -> None:
    result = canaries.run_live_contract_canaries(REPO_ROOT, timeout_s=4.5, include_cli=True)
    assert isinstance(result, dict)
    assert "ok" in result
    assert "elapsed_ms" in result
    assert isinstance(result["elapsed_ms"], float)
    check_ids = {c["id"] for c in result["checks"]}
    assert {
        "hooks_json_pre_invocation_parity",
        "invocation_num_1_debounce",
        "readme_copy_paste_prompts",
        "cli_contract_health",
    }.issubset(check_ids)
    readme_check = next(c for c in result["checks"] if c["id"] == "readme_copy_paste_prompts")
    assert readme_check["ok"] is True


def test_stamped_receipt_satisfies_condition_4(tmp_path: Path) -> None:
    ep1 = stamp_upgrade_epoch(tmp_path, version="8.0.0", commit_sha="old_sha")
    ep2 = stamp_upgrade_epoch(tmp_path, version="8.0.1", commit_sha="new_sha")
    acked = ack_serving_process_generation(
        tmp_path,
        loaded_generation=ep2["upgrade_epoch"],
        loaded_generation_sha256=ep2["upgrade_epoch_sha256"],
        commit_sha="new_sha",
        version="8.0.1",
        serving_pid=99999,
    )
    bundle = {
        "live_activation": {
            "release_tag": f"v{acked['version']}",
            "target_generation": str(ep2["upgrade_epoch"]),
            "generation_digest": ep2["upgrade_epoch_sha256"],
            "prior_generation_digest": acked["prior_generation_digest"],
            "caller_role": "serving_process",
            "serving_pid": acked["serving_pid"],
            "upgrader_pid": 11111,
            "generation_state": acked["generation_state"],
            "reload_required": acked["reload_required"],
            "loaded_generation": str(acked["loaded_generation"]),
            "loaded_generation_digest": acked["loaded_generation_digest"],
            "live_contract_canaries": {"ok": True, "elapsed_ms": 1200.0},
            "win32_popup_canary": {"ok": True, "popup_count": 0},
        }
    }
    cond4 = _eval_condition_4(bundle)
    assert cond4["passed"] is True, f"Condition 4 failed: {cond4}"
    assert cond4["status"] == "PASS"
    assert acked["prior_generation_digest"] == ep1["upgrade_epoch_sha256"]
