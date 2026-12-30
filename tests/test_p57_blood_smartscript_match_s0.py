"""Live-entrypoint tests for P57-4 #5385: Pure-Blood S0 SmartScript v2 Motif Matcher."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.adhoc_interceptor import (
    evaluate_shell_command,
    match_command_blood_s0,
    suggest_smartscript_for_command,
)
from fractalpus.smartscripts.capability_index import (
    SMARTSCRIPT_V2_SCHEMA,
    CapabilityIndex,
    resolve_smartscript_match_s0_binary,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_SAMPLE_QUERY_ENTRIES: list[dict[str, Any]] = [
    {
        "capability_id": "cap_deploy_k8s",
        "name": "Deploy Kubernetes Service",
        "intent": "deploy kubernetes staging rollout service",
        "tags": ["deploy", "k8s", "staging"],
    },
    {
        "capability_id": "cap_db_migrate",
        "name": "Database Schema Migration",
        "intent": "run postgres database schema migration safely",
        "tags": ["db", "postgres", "migration"],
    },
    {
        "capability_id": "cap_deploy_docs",
        "name": "Publish Documentation",
        "intent": "deploy static docs site",
        "tags": ["deploy", "docs"],
    },
]

_SAMPLE_COMMAND_ENTRIES: list[dict[str, Any]] = [
    {
        "capability_id": "cap_ruff_check",
        "name": "Ruff Lint Check",
        "intent": "run ruff linter and format check",
        "tags": ["lint", "python", "ruff"],
        "motifs": ["python -m ruff check", "ruff check --fix"],
        "replacement_command": "fractalpus lint check",
    },
    {
        "capability_id": "cap_docker_prune",
        "name": "Docker Cleanup",
        "intent": "prune unused docker containers and images",
        "tags": ["docker", "cleanup", "prune"],
        "motifs": ["docker system prune -af"],
        "replacement_command": "fractalpus ops docker-clean",
    },
]


def _invoke_s0_json(binary: Path, payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [str(binary)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
        **windows_silent_subprocess_kwargs(),
    )
    line = proc.stdout.strip().splitlines()[-1]
    return json.loads(line)


def _require_s0_binary() -> Path:
    binary = resolve_smartscript_match_s0_binary()
    if binary is None or not binary.is_file():
        pytest.skip("smartscript_match_s0 binary not built in Python-only CI")
    return binary


def _build_temp_index(tmp_path: Path) -> CapabilityIndex:
    idx = CapabilityIndex(tmp_path / "capability_index.json")
    for entry in _SAMPLE_QUERY_ENTRIES:
        pack = {
            "schema_version": SMARTSCRIPT_V2_SCHEMA,
            "capability_id": entry["capability_id"],
            "name": entry["name"],
            "intent": entry["intent"],
            "tags": entry["tags"],
        }
        idx.promote(pack)
    return idx


def test_blood_s0_self_test() -> None:
    binary = _require_s0_binary()
    resp = _invoke_s0_json(binary, {"op": "self_test"})
    assert resp.get("ok") is True
    assert resp.get("op") == "self_test"
    assert resp.get("engine") == "blood_s0"


def test_blood_s0_query_index_ranking_and_tag_filter() -> None:
    binary = _require_s0_binary()
    resp = _invoke_s0_json(
        binary,
        {
            "op": "query_index",
            "intent": "deploy kubernetes staging",
            "required_tags": ["deploy"],
            "entries": _SAMPLE_QUERY_ENTRIES,
        },
    )
    assert resp.get("ok") is True
    assert resp.get("engine") == "blood_s0"
    assert resp.get("usd_cost") == 0.0
    assert float(resp.get("latency_ms", -1.0)) >= 0.0
    matches = resp.get("matches", [])
    assert len(matches) >= 1
    assert matches[0]["capability_id"] == "cap_deploy_k8s"
    matched_ids = {m["capability_id"] for m in matches}
    assert "cap_db_migrate" not in matched_ids


def test_blood_s0_match_command_motif_and_savings() -> None:
    binary = _require_s0_binary()
    resp = _invoke_s0_json(
        binary,
        {
            "op": "match_command",
            "command": "python -m ruff check fractalpus/smartscripts",
            "entries": _SAMPLE_COMMAND_ENTRIES,
        },
    )
    assert resp.get("ok") is True
    assert resp.get("matched") is True
    assert resp.get("bypassed") is False
    assert resp.get("capability_id") == "cap_ruff_check"
    assert resp.get("engine") == "blood_s0"
    assert int(resp.get("tokens_saved", 0)) > 0
    assert resp.get("usd_cost") == 0.0
    assert 0.0 <= float(resp.get("latency_ms", -1.0)) < 5000.0


@pytest.mark.parametrize(
    "command",
    [
        "python -m ruff check . # allow-adhoc",
        "python -m ruff check . --allow-adhoc",
        "docker system prune -af # fractalpus:allow-adhoc",
    ],
)
def test_blood_s0_bypass_allow_adhoc_guards(command: str) -> None:
    binary = _require_s0_binary()
    resp = _invoke_s0_json(
        binary,
        {
            "op": "match_command",
            "command": command,
            "entries": _SAMPLE_COMMAND_ENTRIES,
        },
    )
    assert resp.get("ok") is True
    assert resp.get("matched") is False
    assert resp.get("bypassed") is True
    assert resp.get("usd_cost") == 0.0


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "ls -la",
        "pytest -q",
        "echo hello",
    ],
)
def test_blood_s0_everyday_commands_zero_false_positives(command: str) -> None:
    binary = _require_s0_binary()
    resp = _invoke_s0_json(
        binary,
        {
            "op": "match_command",
            "command": command,
            "entries": _SAMPLE_COMMAND_ENTRIES,
        },
    )
    assert resp.get("ok") is True
    assert resp.get("matched") is False
    assert resp.get("bypassed") is False
    assert float(resp.get("score", -1.0)) == 0.0
    assert resp.get("usd_cost") == 0.0


def test_capability_index_query_live_and_fallback_parity(tmp_path: Path) -> None:
    idx = _build_temp_index(tmp_path)
    missing_bin = tmp_path / "does_not_exist_smartscript_match_s0"
    has_binary = resolve_smartscript_match_s0_binary() is not None

    live_results = idx.query(intent="deploy kubernetes staging", tags=["deploy"])
    live_receipt = idx.last_query_receipt
    assert live_receipt is not None
    if has_binary:
        assert live_receipt.get("engine") == "blood_s0"
        assert live_receipt.get("fallback_used") is False
    else:
        assert live_receipt.get("engine") == "python_fallback"
        assert live_receipt.get("fallback_used") is True
    assert live_receipt.get("usd_cost") == 0.0
    assert float(live_receipt.get("latency_ms", -1.0)) >= 0.0

    fb_results = idx.query(
        intent="deploy kubernetes staging",
        tags=["deploy"],
        binary_path=missing_bin,
    )
    fb_receipt = idx.last_query_receipt
    assert fb_receipt is not None
    assert fb_receipt.get("engine") == "python_fallback"
    assert fb_receipt.get("fallback_used") is True
    assert fb_receipt.get("usd_cost") == 0.0

    assert [e.capability_id for e in live_results] == [
        e.capability_id for e in fb_results
    ]
    assert live_results[0].capability_id == "cap_deploy_k8s"


def test_match_command_blood_s0_fallback_parity(tmp_path: Path) -> None:
    missing_bin = tmp_path / "missing_s0_bin"
    cmd = "python -m ruff check fractalpus"
    has_binary = resolve_smartscript_match_s0_binary() is not None

    live = match_command_blood_s0(cmd, _SAMPLE_COMMAND_ENTRIES)
    fb = match_command_blood_s0(
        cmd, _SAMPLE_COMMAND_ENTRIES, binary_path=missing_bin
    )

    if has_binary:
        assert live.get("engine") == "blood_s0"
    else:
        assert live.get("engine") == "python_fallback"
        assert live.get("fallback_used") is True
    assert fb.get("engine") == "python_fallback"
    assert fb.get("fallback_used") is True
    assert fb.get("usd_cost") == 0.0
    assert live.get("matched") == fb.get("matched") is True
    assert live.get("bypassed") == fb.get("bypassed") is False
    assert live.get("capability_id") == fb.get("capability_id") == "cap_ruff_check"

    bypass_cmd = "python -m ruff check . # allow-adhoc"
    bypass_fb = match_command_blood_s0(
        bypass_cmd, _SAMPLE_COMMAND_ENTRIES, binary_path=missing_bin
    )
    assert bypass_fb.get("matched") is False
    assert bypass_fb.get("bypassed") is True
    assert bypass_fb.get("engine") == "python_fallback"
    assert bypass_fb.get("fallback_used") is True
    assert bypass_fb.get("usd_cost") == 0.0


def test_evaluate_and_suggest_live_and_fallback_receipts(tmp_path: Path) -> None:
    missing_bin = tmp_path / "missing_s0_bin"
    cmd = "docker system prune -af"
    has_binary = resolve_smartscript_match_s0_binary() is not None

    live_eval = evaluate_shell_command(
        cmd,
        capability_entries=_SAMPLE_COMMAND_ENTRIES,
        use_blood_s0=True,
    )
    fb_eval = evaluate_shell_command(
        cmd,
        capability_entries=_SAMPLE_COMMAND_ENTRIES,
        binary_path=missing_bin,
        use_blood_s0=True,
    )
    assert live_eval.matched is True
    assert live_eval.decision_effect is not None
    if has_binary:
        assert live_eval.decision_effect.get("engine") == "blood_s0"
    else:
        assert live_eval.decision_effect.get("engine") == "python_fallback"
        assert live_eval.decision_effect.get("fallback_used") is True
    assert live_eval.decision_effect.get("usd_cost") == 0.0
    assert fb_eval.matched is True
    assert fb_eval.decision_effect is not None
    assert fb_eval.decision_effect.get("engine") == "python_fallback"
    assert fb_eval.decision_effect.get("fallback_used") is True
    assert fb_eval.decision_effect.get("usd_cost") == 0.0

    live_suggest = suggest_smartscript_for_command(
        cmd,
        capability_entries=_SAMPLE_COMMAND_ENTRIES,
        use_blood_s0=True,
    )
    fb_suggest = suggest_smartscript_for_command(
        cmd,
        capability_entries=_SAMPLE_COMMAND_ENTRIES,
        binary_path=missing_bin,
        use_blood_s0=True,
    )
    if has_binary:
        assert live_suggest.get("engine") == "blood_s0"
    else:
        assert live_suggest.get("engine") == "python_fallback"
        assert live_suggest.get("fallback_used") is True
    assert live_suggest.get("usd_cost") == 0.0
    assert fb_suggest.get("engine") == "python_fallback"
    assert fb_suggest.get("fallback_used") is True
    assert fb_suggest.get("usd_cost") == 0.0
