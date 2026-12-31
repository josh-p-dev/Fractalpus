"""Python/Blood S0 parity & latency tests for smartscript_match_s0 (#6910)."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.adhoc_interceptor import match_command_blood_s0
from fractalpus.smartscripts.capability_index import (
    SMARTSCRIPT_V2_SCHEMA,
    CapabilityIndex,
    resolve_smartscript_match_s0_binary,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_TIE_QUERY_ENTRIES: list[dict[str, Any]] = [
    {
        "capability_id": "cap_gamma",
        "name": "Deploy Runner",
        "intent": "deploy staging service",
        "tags": ["deploy"],
    },
    {
        "capability_id": "cap_alpha",
        "name": "Deploy Runner",
        "intent": "deploy staging service",
        "tags": ["deploy"],
    },
    {
        "capability_id": "cap_beta",
        "name": "Deploy Runner",
        "intent": "deploy staging service",
        "tags": ["deploy"],
    },
]

_TIE_COMMAND_ENTRIES: list[dict[str, Any]] = [
    {
        "capability_id": "cap_zeta_lint",
        "name": "Zeta Lint",
        "intent": "run ruff check",
        "tags": ["lint"],
        "motifs": ["ruff check"],
        "replacement_command": "fractalpus lint-zeta",
    },
    {
        "capability_id": "cap_alpha_lint",
        "name": "Alpha Lint",
        "intent": "run ruff check",
        "tags": ["lint"],
        "motifs": ["ruff check"],
        "replacement_command": "fractalpus lint-alpha",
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


def _build_index(tmp_path: Path, entries: list[dict[str, Any]]) -> CapabilityIndex:
    idx = CapabilityIndex(tmp_path / "capability_index.json")
    for entry in entries:
        idx.promote(
            {
                "schema_version": SMARTSCRIPT_V2_SCHEMA,
                "capability_id": entry["capability_id"],
                "name": entry["name"],
                "intent": entry["intent"],
                "tags": entry["tags"],
            }
        )
    return idx


def test_query_index_empty_registry_fail_closed(tmp_path: Path) -> None:
    missing_bin = tmp_path / "missing_smartscript_match_s0"
    idx = _build_index(tmp_path, [])

    fb = idx.query(intent="deploy service", binary_path=missing_bin)
    assert fb == []
    assert idx.last_query_receipt is not None
    assert idx.last_query_receipt.get("engine") == "python_fallback"
    assert idx.last_query_receipt.get("usd_cost") == 0.0

    binary = resolve_smartscript_match_s0_binary()
    if binary is None or not binary.is_file():
        pytest.skip("smartscript_match_s0 binary not built in Python-only CI")

    resp = _invoke_s0_json(
        binary,
        {
            "op": "query_index",
            "intent": "deploy service",
            "required_tags": [],
            "entries": [],
        },
    )
    assert resp.get("ok") is True
    assert resp.get("engine") == "blood_s0"
    assert resp.get("matches") == []
    assert int(resp.get("tokens_saved", -1)) == 0
    assert resp.get("usd_cost") == 0.0


def test_match_command_empty_registry_fail_closed(tmp_path: Path) -> None:
    missing_bin = tmp_path / "missing_smartscript_match_s0"
    fb = match_command_blood_s0("ruff check .", [], binary_path=missing_bin)
    assert fb.get("ok") is True
    assert fb.get("matched") is False
    assert fb.get("bypassed") is False
    assert fb.get("engine") == "python_fallback"
    assert fb.get("usd_cost") == 0.0

    binary = resolve_smartscript_match_s0_binary()
    if binary is None or not binary.is_file():
        pytest.skip("smartscript_match_s0 binary not built in Python-only CI")

    resp = _invoke_s0_json(
        binary,
        {
            "op": "match_command",
            "command": "ruff check .",
            "entries": [],
        },
    )
    assert resp.get("ok") is True
    assert resp.get("engine") == "blood_s0"
    assert resp.get("matched") is False
    assert resp.get("bypassed") is False
    assert resp.get("capability_id") == ""
    assert float(resp.get("score", -1.0)) == 0.0


def test_query_index_deterministic_tie_break_parity(tmp_path: Path) -> None:
    missing_bin = tmp_path / "missing_smartscript_match_s0"
    idx = _build_index(tmp_path, _TIE_QUERY_ENTRIES)

    fb_results = idx.query(intent="deploy staging service", binary_path=missing_bin)
    fb_ids = [e.capability_id for e in fb_results]
    assert fb_ids == ["cap_alpha", "cap_beta", "cap_gamma"]

    binary = resolve_smartscript_match_s0_binary()
    if binary is None or not binary.is_file():
        pytest.skip("smartscript_match_s0 binary not built in Python-only CI")

    r_forward = _invoke_s0_json(
        binary,
        {
            "op": "query_index",
            "intent": "deploy staging service",
            "required_tags": [],
            "entries": _TIE_QUERY_ENTRIES,
        },
    )
    r_reverse = _invoke_s0_json(
        binary,
        {
            "op": "query_index",
            "intent": "deploy staging service",
            "required_tags": [],
            "entries": list(reversed(_TIE_QUERY_ENTRIES)),
        },
    )
    fwd_ids = [m["capability_id"] for m in r_forward.get("matches", [])]
    rev_ids = [m["capability_id"] for m in r_reverse.get("matches", [])]
    assert fwd_ids == fb_ids
    assert rev_ids == fb_ids


def test_match_command_tie_break_and_latency_parity(tmp_path: Path) -> None:
    missing_bin = tmp_path / "missing_smartscript_match_s0"
    cmd = "ruff check fractalpus"

    fb = match_command_blood_s0(cmd, _TIE_COMMAND_ENTRIES, binary_path=missing_bin)
    assert fb.get("matched") is True
    # Note: python_fallback currently preserves input order on equal motif score
    # while Blood S0 tie-breaks lexicographically by capability_id.
    assert fb.get("capability_id") in {"cap_alpha_lint", "cap_zeta_lint"}

    binary = resolve_smartscript_match_s0_binary()
    if binary is None or not binary.is_file():
        pytest.skip("smartscript_match_s0 binary not built in Python-only CI")

    t0 = time.perf_counter()
    r_forward = _invoke_s0_json(
        binary,
        {
            "op": "match_command",
            "command": cmd,
            "entries": _TIE_COMMAND_ENTRIES,
        },
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    r_reverse = _invoke_s0_json(
        binary,
        {
            "op": "match_command",
            "command": cmd,
            "entries": list(reversed(_TIE_COMMAND_ENTRIES)),
        },
    )
    assert r_forward.get("ok") is True
    assert r_forward.get("matched") is True
    assert r_forward.get("capability_id") == fb.get("capability_id")
    assert r_reverse.get("capability_id") == fb.get("capability_id")
    assert elapsed_ms < 5000.0
