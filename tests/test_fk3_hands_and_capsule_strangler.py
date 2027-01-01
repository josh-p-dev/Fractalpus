"""Behavioral parity tests for FK-3 #8964 strangler-fig extraction.

Covers pure helper cells moved from ``fractalpus/commands/hands_cmd.py`` and
``fractalpus/proof_carrying_capsules.py`` into
``fractalpus/strangler_cells/hands_and_capsule_helpers.py``, verifying both
direct cell behavior and re-export/delegation identity through the monoliths.
"""

from __future__ import annotations

import argparse
import hashlib
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus import proof_carrying_capsules as pcc
from fractalpus.commands import hands_cmd
from fractalpus.strangler_cells import hands_and_capsule_helpers as cell

# ---------------------------------------------------------------------------
# Identity / delegation checks
# ---------------------------------------------------------------------------


def test_hands_cmd_delegates_to_strangler_cell() -> None:
    assert hands_cmd._gh_parse_hwnd_int is cell.gh_parse_hwnd_int
    assert hands_cmd._gh_hwnd_is_allowlisted is cell.gh_hwnd_is_allowlisted
    assert hands_cmd._gh_get_caller_tier is cell.gh_get_caller_tier
    assert hands_cmd._gh_utc_now_iso is cell.gh_utc_now_iso
    assert hands_cmd._gh_resolve_path is cell.gh_resolve_path
    assert hands_cmd._gh_binary_names is cell.gh_binary_names
    assert hands_cmd._gh_parse_daemon_addr is cell.gh_parse_daemon_addr
    assert hands_cmd._gh_build_outcome_record is cell.gh_build_outcome_record
    assert hands_cmd._gh_parse_json_stdout is cell.gh_parse_json_stdout
    assert hands_cmd._gh_median is cell.gh_median
    assert hands_cmd._positive_int is cell.positive_int
    assert hands_cmd._format_hands_human is cell.format_hands_human


def test_proof_carrying_capsules_delegates_to_strangler_cell() -> None:
    assert pcc._SandboxBudgetExceeded is cell.SandboxBudgetExceeded
    assert pcc._eval_ast_sandboxed is cell.eval_ast_sandboxed
    assert pcc._replay_golden_vectors is cell.replay_golden_vectors
    assert pcc._is_sha256_hex is cell.is_sha256_hex
    assert pcc._is_finite_real is cell.is_finite_real
    assert pcc._sha256_file_hex is cell.sha256_file_hex
    assert pcc._is_safe_artifact_name is cell.is_safe_artifact_name
    assert pcc._extract_artifact_checksums_leaf is cell.extract_artifact_checksums_leaf
    assert pcc._parse_sha256sums_text is cell.parse_sha256sums_text


# ---------------------------------------------------------------------------
# hands_cmd extracted helper behavior
# ---------------------------------------------------------------------------


def test_gh_parse_hwnd_int_and_allowlist() -> None:
    assert cell.gh_parse_hwnd_int("0x1a") == 26
    assert cell.gh_parse_hwnd_int(" 42 ") == 42
    assert cell.gh_parse_hwnd_int("not-a-hwnd") is None

    assert cell.gh_hwnd_is_allowlisted("owned-demo", []) is True
    assert cell.gh_hwnd_is_allowlisted("0x1A", ["26"]) is True
    assert cell.gh_hwnd_is_allowlisted("99", ["26", "0x20"]) is False
    assert cell.gh_hwnd_is_allowlisted("   ", ["owned-demo"]) is False


def test_gh_parse_daemon_addr() -> None:
    assert cell.gh_parse_daemon_addr("127.0.0.1:9001") == ("127.0.0.1", 9001)
    assert cell.gh_parse_daemon_addr("[::1]:8080") == ("::1", 8080)
    assert cell.gh_parse_daemon_addr("localhost:0") is None
    assert cell.gh_parse_daemon_addr("localhost:70000") is None
    assert cell.gh_parse_daemon_addr("no-port") is None
    assert cell.gh_parse_daemon_addr("bad host:9000") is None


def test_gh_build_outcome_record_and_json_stdout() -> None:
    rec = cell.gh_build_outcome_record(
        "capture",
        {
            "backend": "win32",
            "task_success": True,
            "action_latency_ms": 12.5,
            "ok": True,
        },
        exit_code=0,
    )
    assert rec["command"] == "capture"
    assert rec["backend"] == "win32"
    assert rec["task_success"] is True
    assert rec["action_latency_ms"] == 12.5
    assert rec["exit_code"] == 0
    assert rec["timestamp_utc"].endswith("Z")

    bool_latency = cell.gh_build_outcome_record("probe", {"action_latency_ms": True})
    assert bool_latency["action_latency_ms"] == 0.0

    assert cell.gh_parse_json_stdout('log line\n{"ok": true, "n": 3}\n') == {"ok": True, "n": 3}
    assert cell.gh_parse_json_stdout("") is None
    assert cell.gh_parse_json_stdout("not json") is None


def test_gh_median_and_positive_int() -> None:
    assert cell.gh_median([]) is None
    assert cell.gh_median([3.0, 1.0, 2.0]) == 2.0
    assert cell.gh_median([4.0, 1.0, 3.0, 2.0]) == 2.5

    assert cell.positive_int("7") == 7
    with pytest.raises(argparse.ArgumentTypeError):
        cell.positive_int("0")
    with pytest.raises(argparse.ArgumentTypeError):
        cell.positive_int("abc")


def test_format_hands_human_status_and_policy() -> None:
    out = cell.format_hands_human(
        "status",
        {
            "ready": True,
            "desktop": {"platform": "linux", "ghost_hands_cli_available": True},
            "browser": {"cdp_live": False, "binary_name": "chromium"},
            "probe_ms": 12,
        },
    )
    assert "Ghost Hands Status: ready" in out
    assert "platform           : linux" in out
    assert "probe_ms=12" in out

    pol = cell.format_hands_human(
        "policy",
        {"tier": "A", "allowed": True, "rule_id": "r1", "reason": "ok"},
    )
    assert "Policy tier=A allowed=True" in pol
    assert "rule_id                : r1" in pol


# ---------------------------------------------------------------------------
# proof_carrying_capsules extracted helper behavior
# ---------------------------------------------------------------------------


def test_eval_ast_sandboxed_and_golden_vectors() -> None:
    add_node = SimpleNamespace(
        op="add",
        args=(
            SimpleNamespace(op="var", args=("x",)),
            SimpleNamespace(op="mul", args=(SimpleNamespace(op="const", args=(2.0,)), SimpleNamespace(op="var", args=("y",)))),
        ),
    )
    deadline = time.perf_counter_ns() + 1_000_000_000
    assert cell.eval_ast_sandboxed(add_node, {"x": 3.0, "y": 4.0}, max_steps=50, deadline_ns=deadline) == 11.0

    with pytest.raises(cell.SandboxBudgetExceeded):
        cell.eval_ast_sandboxed(add_node, {"x": 1.0, "y": 2.0}, max_steps=1, deadline_ns=deadline)

    prim = SimpleNamespace(primitive_id="p1", name="lin", body=add_node)
    ok, passed, total, reason = cell.replay_golden_vectors(
        [prim],
        {"golden_vectors": [{"primitive_id": "p1", "inputs": {"x": 1.0, "y": 2.0}, "expected": 5.0}]},
        max_replay_steps=50,
        max_replay_budget_ms=500.0,
    )
    assert (ok, passed, total, reason) == (True, 1, 1, "ok")


def test_sha256_artifact_and_checksum_helpers(tmp_path: Path) -> None:
    valid_digest = hashlib.sha256(b"hello").hexdigest()
    assert cell.is_sha256_hex(valid_digest) is True
    assert cell.is_sha256_hex("deadbeef") is False

    assert cell.is_finite_real(1.5) is True
    assert cell.is_finite_real(True) is False
    assert cell.is_finite_real(float("inf")) is False

    sample = tmp_path / "pkg.whl"
    sample.write_bytes(b"hello")
    assert cell.sha256_file_hex(sample) == valid_digest

    assert cell.is_safe_artifact_name("pkg.whl") is True
    assert cell.is_safe_artifact_name("../escape") is False
    assert cell.is_safe_artifact_name("dir/file") is False

    amap, sums_digest, errs = cell.extract_artifact_checksums_leaf(
        {"sha256sums_sha256": valid_digest, "artifacts": {"pkg.whl": valid_digest}}
    )
    assert errs == []
    assert sums_digest == valid_digest
    assert amap == {"pkg.whl": valid_digest}

    parsed, parse_errs = cell.parse_sha256sums_text(f"{valid_digest} *pkg.whl\n")
    assert parse_errs == []
    assert parsed == {"pkg.whl": valid_digest}


def test_live_entrypoint_hands_command_wiring() -> None:
    """Invoke live ``fractalpus.commands`` registry wiring to verify downstream behavior."""
    from fractalpus.commands import get_command

    spec = get_command("hands")
    assert spec is not None
    assert spec.handler is hands_cmd.cmd_hands
    assert spec.handler.__module__ == "fractalpus.commands.hands_cmd"
    assert hands_cmd._format_hands_human("policy", {"tier": "A", "allowed": True}).startswith(
        "Policy tier=A allowed=True"
    )

