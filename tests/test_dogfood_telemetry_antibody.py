"""Regression tests for Causal Graveyard & dogfood telemetry antibody hardening.

Covers:
1. DEF-NC-RSI-1A: prose-only & invalid SHA-256 receipts rejected on `record`.
2. DEF-NC-RSI-1B: forged SHA-256 excluded from active index & reported on `compile-index`.
3. DEF-O1-1: `advice` and `antibody_advice` schema alignment (never `scar_id — scar_id`).
4. DEF-O1-2: `cmd_regex` and `regex` schema alignment & zero false positives.
5. DEF-O1-3: in-root absolute `file_glob` relativization; traversal/outside paths rejected.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import subprocess
import sys
from typing import Any

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
_HOOK_SCRIPT = _REPO_ROOT / "hooks" / "dogfood_telemetry_hook.py"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import graveyard_graph as gg  # noqa: E402

_VALID_HEX_64 = "a" * 64
_VALID_SHA256 = f"sha256:{_VALID_HEX_64}"


def _run_graveyard_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "scripts.graveyard_graph", *args],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
    )


def _run_hook_pre(tmp_path: pathlib.Path, tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "cwd": str(tmp_path),
        "session_id": "test-antibody-session",
    }
    proc = subprocess.run(
        [sys.executable, "-B", str(_HOOK_SCRIPT), "--event", "pre"],
        cwd=str(tmp_path),
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"hook failed: stderr={proc.stderr!r} stdout={proc.stdout!r}"
    stdout = proc.stdout.strip()
    return json.loads(stdout) if stdout else {}


def _write_jsonl(path: pathlib.Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


def _write_index(tmp_path: pathlib.Path, index_obj: dict[str, Any]) -> pathlib.Path:
    idx_path = tmp_path / ".ops" / "graveyard_scars_index.json"
    idx_path.parent.mkdir(parents=True, exist_ok=True)
    idx_path.write_text(json.dumps(index_obj, indent=2) + "\n", encoding="utf-8")
    return idx_path


# ---------------------------------------------------------------------------
# 1. DEF-NC-RSI-1A: prose-only & invalid SHA-256 receipts rejected on record
# ---------------------------------------------------------------------------

def test_def_nc_rsi_1a_prose_only_receipt_rejected_api(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError):
        gg.record_graveyard_scar(
            tmp_path,
            summary="Flaky test guess",
            trust_tier="receipt_verified",
            falsifying_receipt="I think this looked flaky yesterday",
        )


def test_def_nc_rsi_1a_prose_only_receipt_rejected_cli(tmp_path: pathlib.Path) -> None:
    proc = _run_graveyard_cli(
        "record",
        "--repo-root",
        str(tmp_path),
        "--symptom",
        "prose",
        "--trust-tier",
        "receipt_verified",
        "--receipt",
        "I think this looked flaky yesterday",
    )
    assert proc.returncode == 2, f"expected exit 2, got {proc.returncode}: {proc.stderr}"


def test_def_nc_rsi_1a_invalid_explicit_sha256_rejected(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError):
        gg.record_graveyard_scar(
            tmp_path,
            summary="Forged explicit digest",
            trust_tier="receipt_verified",
            falsifying_receipt="pytest exit=1",
            falsifying_receipt_sha256="bogus_not_sha256",
        )


def test_def_nc_rsi_1a_valid_sha256_receipt_normalized(tmp_path: pathlib.Path) -> None:
    upper_hex = "A" * 64
    rec = gg.record_graveyard_scar(
        tmp_path,
        summary="Valid SHA-256 receipt",
        trust_tier="receipt_verified",
        falsifying_receipt=upper_hex,
    )
    assert rec["trust_tier"] == "receipt_verified"
    assert rec["receipt_verified"] is True
    assert rec["falsifying_receipt_sha256"] == f"sha256:{upper_hex.lower()}"


def test_def_nc_rsi_1a_valid_file_path_receipt_derives_sha256(tmp_path: pathlib.Path) -> None:
    receipt_file = tmp_path / "receipt.log"
    content = b"pytest failed with exit=1\n"
    receipt_file.write_bytes(content)
    expected_sha = f"sha256:{hashlib.sha256(content).hexdigest()}"

    rec = gg.record_graveyard_scar(
        tmp_path,
        summary="Valid file path receipt",
        trust_tier="receipt_verified",
        falsifying_receipt=str(receipt_file),
    )
    assert rec["trust_tier"] == "receipt_verified"
    assert rec["receipt_verified"] is True
    assert rec["falsifying_receipt_sha256"] == expected_sha


# ---------------------------------------------------------------------------
# 2. DEF-NC-RSI-1B: forged SHA-256 rejected & excluded on compile-index
# ---------------------------------------------------------------------------

def _forged_scar_record(scar_id: str) -> dict[str, Any]:
    return {
        "schema_version": "2.0",
        "event": "scar",
        "scar_id": scar_id,
        "id": scar_id,
        "fingerprint": f"sha256:{'b' * 64}",
        "source": "tool_failure",
        "antibody_state": "active",
        "severity": "P1",
        "symptom_pattern": "Forged receipt scar",
        "summary": "Forged receipt scar",
        "trigger_matcher": {"tools": ["run_command"], "command_regex": r"\bpytest\b"},
        "antibody_advice": "Should never be active",
        "do_instead": "Should never be active",
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_to": None,
        "hit_count": 1,
        "prevented_count": 0,
        "last_seen_utc": "2026-01-01T00:00:00Z",
        "trust_tier": "receipt_verified",
        "receipt_verified": True,
        "falsifying_receipt": "pytest exit=1",
        "falsifying_receipt_sha256": "bogus_not_sha256",
    }


def test_def_nc_rsi_1b_forged_sha256_excluded_compile_index(tmp_path: pathlib.Path) -> None:
    jsonl_path = tmp_path / ".ops" / "graveyard.jsonl"
    forged_id = "scar-deadbeef0001"
    _write_jsonl(jsonl_path, [_forged_scar_record(forged_id)])

    index = gg.compile_graveyard_index(tmp_path)
    assert index["active_count"] == 0
    assert forged_id not in index["scars"]
    assert forged_id in index["invalid_receipt_ids"]


def test_def_nc_rsi_1b_compile_index_cli_exits_2_and_excludes_forged(tmp_path: pathlib.Path) -> None:
    jsonl_path = tmp_path / ".ops" / "graveyard.jsonl"
    forged_id = "scar-deadbeef0002"
    _write_jsonl(jsonl_path, [_forged_scar_record(forged_id)])

    proc = _run_graveyard_cli("compile-index", "--repo-root", str(tmp_path))
    assert proc.returncode == 2, f"expected exit 2, got {proc.returncode}: {proc.stderr}"

    idx_path = tmp_path / ".ops" / "graveyard_scars_index.json"
    assert idx_path.is_file()
    persisted = json.loads(idx_path.read_text(encoding="utf-8"))
    assert persisted["active_count"] == 0
    assert forged_id not in persisted["scars"]
    assert forged_id in persisted["invalid_receipt_ids"]


def test_def_nc_rsi_1b_valid_scar_kept_while_forged_excluded(tmp_path: pathlib.Path) -> None:
    valid_rec = gg.record_graveyard_scar(
        tmp_path,
        summary="Legit scar with valid sha256",
        antibody_advice="Check bounds before editing",
        trust_tier="receipt_verified",
        falsifying_receipt=_VALID_SHA256,
        trigger_matcher={"tools": ["run_command"], "command_regex": r"\bpytest\b"},
    )
    jsonl_path = tmp_path / ".ops" / "graveyard.jsonl"
    forged_id = "scar-deadbeef0003"
    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_forged_scar_record(forged_id), sort_keys=True) + "\n")

    index = gg.compile_graveyard_index(tmp_path)
    assert index["active_count"] == 1
    assert valid_rec["scar_id"] in index["scars"]
    assert forged_id not in index["scars"]
    assert index["invalid_receipt_ids"] == [forged_id]


# ---------------------------------------------------------------------------
# 3. DEF-O1-1: advice & antibody_advice schema alignment
# ---------------------------------------------------------------------------

def test_def_o1_1_compile_index_emits_both_advice_and_antibody_advice(tmp_path: pathlib.Path) -> None:
    advice_text = "Check discount_calc bounds before editing"
    rec = gg.record_graveyard_scar(
        tmp_path,
        summary="Discount overflow bug",
        antibody_advice=advice_text,
        trust_tier="receipt_verified",
        falsifying_receipt=_VALID_SHA256,
        trigger_matcher={"tools": ["run_command"], "command_regex": r"\bpytest\b"},
    )
    index = gg.compile_graveyard_index(tmp_path)
    entry = index["scars"][rec["scar_id"]]
    assert entry["advice"] == advice_text
    assert entry["antibody_advice"] == advice_text
    assert entry["advice"] != rec["scar_id"]


@pytest.mark.parametrize(
    "fields",
    [
        {"advice": "Only advice field text"},
        {"antibody_advice": "Only antibody_advice field text"},
        {"advice": "Both advice field text", "antibody_advice": "Both antibody_advice field text"},
    ],
)
def test_def_o1_1_hook_renders_real_advice_never_scar_id_pair(
    tmp_path: pathlib.Path,
    fields: dict[str, str],
) -> None:
    sid = "scar-adv000000001"
    entry: dict[str, Any] = {
        "scar_id": sid,
        "antibody_state": "active",
        "trust_tier": "receipt_verified",
        "tools": ["run_command"],
        "cmd_regex": r"\bpytest\b",
        **fields,
    }
    _write_index(
        tmp_path,
        {
            "schema_version": "2.0",
            "scars": {sid: entry},
            "by_tool": {"run_command": [sid]},
            "by_glob_prefix": {},
            "by_token": {},
            "regex_candidates": [{"scar_id": sid, "cmd_regex": r"\bpytest\b"}],
        },
    )
    out = _run_hook_pre(tmp_path, "run_command", {"CommandLine": "pytest tests/test_discount_calc.py"})
    ctx = out.get("hookSpecificOutput", {}).get("additionalContext", "") or out.get("additionalContext", "")
    expected = fields.get("advice") or fields["antibody_advice"]
    assert expected in ctx
    assert f"{sid} — {sid}" not in ctx


# ---------------------------------------------------------------------------
# 4. DEF-O1-2: cmd_regex & regex schema alignment & zero false positives
# ---------------------------------------------------------------------------

def test_def_o1_2_compile_index_emits_both_cmd_regex_and_regex(tmp_path: pathlib.Path) -> None:
    rec = gg.record_graveyard_scar(
        tmp_path,
        summary="Pytest selector scar",
        antibody_advice="Check discount_calc bounds before editing",
        trust_tier="receipt_verified",
        falsifying_receipt=_VALID_SHA256,
        trigger_matcher={"tools": ["run_command"], "command_regex": r"\bpytest\b"},
    )
    index = gg.compile_graveyard_index(tmp_path)
    sid = rec["scar_id"]
    entry = index["scars"][sid]
    assert entry["cmd_regex"] == r"\bpytest\b"
    assert entry["regex"] == r"\bpytest\b"
    assert any(
        c["scar_id"] == sid and c["cmd_regex"] == r"\bpytest\b" and c["regex"] == r"\bpytest\b"
        for c in index["regex_candidates"]
    )


def test_def_o1_2_end_to_end_match_and_zero_false_positive(tmp_path: pathlib.Path) -> None:
    advice_text = "Check discount_calc bounds before editing"
    rec = gg.record_graveyard_scar(
        tmp_path,
        summary="Discount calc bounds",
        antibody_advice=advice_text,
        trust_tier="receipt_verified",
        falsifying_receipt=_VALID_SHA256,
        trigger_matcher={"tools": ["run_command"], "command_regex": r"\bpytest\b"},
    )
    sid = rec["scar_id"]
    gg.compile_graveyard_index(tmp_path)

    hit = _run_hook_pre(tmp_path, "run_command", {"CommandLine": "pytest tests/test_discount_calc.py"})
    ctx = hit.get("hookSpecificOutput", {}).get("additionalContext", "") or hit.get("additionalContext", "")
    assert advice_text in ctx
    assert f"{sid} — {sid}" not in ctx

    miss = _run_hook_pre(tmp_path, "run_command", {"CommandLine": "git status"})
    assert miss == {}


@pytest.mark.parametrize("rx_key", ["cmd_regex", "regex"])
def test_def_o1_2_hook_accepts_cmd_regex_or_regex_only(tmp_path: pathlib.Path, rx_key: str) -> None:
    sid = f"scar-rx-{rx_key}"
    _write_index(
        tmp_path,
        {
            "schema_version": "2.0",
            "scars": {
                sid: {
                    "scar_id": sid,
                    "antibody_state": "active",
                    "trust_tier": "receipt_verified",
                    "tools": ["run_command"],
                    "advice": f"Advice via {rx_key}",
                    rx_key: r"\bpytest\b",
                }
            },
            "by_tool": {"run_command": [sid]},
            "by_glob_prefix": {},
            "by_token": {},
            "regex_candidates": [{"scar_id": sid, rx_key: r"\bpytest\b"}],
        },
    )
    hit = _run_hook_pre(tmp_path, "run_command", {"CommandLine": "pytest -q"})
    ctx = hit.get("hookSpecificOutput", {}).get("additionalContext", "") or hit.get("additionalContext", "")
    assert f"Advice via {rx_key}" in ctx

    miss = _run_hook_pre(tmp_path, "run_command", {"CommandLine": "git status"})
    assert miss == {}


# ---------------------------------------------------------------------------
# 5. DEF-O1-3: relativize in-root absolute file_glob; reject traversal/outside
# ---------------------------------------------------------------------------

def test_def_o1_3_relativizes_in_root_absolute_glob(tmp_path: pathlib.Path) -> None:
    abs_inside = str(tmp_path / "tests" / "test_foo.py")
    rec = gg.record_graveyard_scar(
        tmp_path,
        summary="In-root absolute glob",
        owned_globs=[abs_inside],
        trust_tier="unverified_note",
    )
    assert rec["owned_globs"] == ["tests/test_foo.py"]
    assert rec["trigger_matcher"]["file_globs"] == ["tests/test_foo.py"]


def test_def_o1_3_rejects_parent_traversal_glob(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError):
        gg.record_graveyard_scar(
            tmp_path,
            summary="Traversal glob",
            owned_globs=["../../etc/passwd"],
            trust_tier="unverified_note",
        )


def test_def_o1_3_rejects_outside_absolute_glob(tmp_path: pathlib.Path) -> None:
    outside = str(tmp_path.parent / "outside_dir" / "secret.py")
    with pytest.raises(ValueError):
        gg.record_graveyard_scar(
            tmp_path,
            summary="Outside absolute glob",
            owned_globs=[outside],
            trust_tier="unverified_note",
        )
