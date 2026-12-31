"""Behavioral and parity tests for Pure-Blood S0 motif_hash_s0 bridge."""

from __future__ import annotations

import json
import subprocess
import sys

from fractalpus.smartscripts import native_motif_hash_bridge as mh


def test_fnv1a_empty_sequence_deterministic() -> None:
    assert mh.fnv1a_64("") == 14695981039346656037
    assert mh.fnv1a_64_hex("") == "cbf29ce484222325"
    assert mh.fnv1a_64_hex("run|shell|ok") == mh.fnv1a_64_hex("run|shell|ok")


def test_volatile_args_invariance() -> None:
    win_a = "C:" + "\\users\\alpha\\tmp\\run.log"
    win_b = "D:" + "\\work\\beta\\out.log"
    motif_a = {
        "id": "m1",
        "steps": [
            {
                "action": " Read ",
                "tool": "FS",
                "params": (
                    f"ts=2026-01-02T03:04:05Z id=550e8400-e29b-41d4-a716-446655440000 "
                    f"p={win_a} n=12345678"
                ),
            }
        ],
    }
    motif_b = {
        "id": "m2",
        "steps": [
            {
                "action": "read",
                "tool": "fs",
                "params": (
                    f"ts=2026-12-31T23:59:59.123+02:00 "
                    f"id=11111111-2222-3333-4444-555555555555 p={win_b} n=98765432"
                ),
            }
        ],
    }
    receipt = mh.evaluate_batch({"motifs": [motif_a, motif_b]}, prefer_native=False)
    assert receipt["ok"] is True
    assert receipt["evaluated"] == 2
    assert receipt["unique_count"] == 1
    assert receipt["fingerprints"][0]["hash_hex"] == receipt["fingerprints"][1]["hash_hex"]
    assert receipt["groups"][0]["count"] == 2
    assert receipt["groups"][0]["ids"] == ["m1", "m2"]


def test_order_and_tool_sensitivity() -> None:
    m_order_1 = {
        "id": "o1",
        "steps": [
            {"action": "read", "tool": "fs", "params": "a"},
            {"action": "write", "tool": "fs", "params": "b"},
        ],
    }
    m_order_2 = {
        "id": "o2",
        "steps": [
            {"action": "write", "tool": "fs", "params": "b"},
            {"action": "read", "tool": "fs", "params": "a"},
        ],
    }
    m_diff_tool = {
        "id": "t1",
        "steps": [
            {"action": "read", "tool": "net", "params": "a"},
            {"action": "write", "tool": "fs", "params": "b"},
        ],
    }
    receipt = mh.evaluate_batch(
        {"motifs": [m_order_1, m_order_2, m_diff_tool]},
        prefer_native=False,
    )
    assert receipt["ok"] is True
    assert receipt["unique_count"] == 3


def test_empty_sequence_handling() -> None:
    receipt = mh.evaluate_batch({"motifs": [{"id": "empty", "steps": []}]}, prefer_native=False)
    assert receipt["ok"] is True
    assert receipt["evaluated"] == 1
    assert receipt["unique_count"] == 1
    assert receipt["fingerprints"][0]["canonical_sequence"] == ""
    assert receipt["fingerprints"][0]["step_count"] == 0
    assert receipt["fingerprints"][0]["hash_hex"] == "cbf29ce484222325"


def test_malformed_json_error_receipt() -> None:
    receipt = mh.evaluate_batch_json("{not-json", prefer_native=False)
    assert receipt["ok"] is False
    assert receipt["error"] == "malformed_json"
    assert receipt["evaluated"] == 0


def test_cli_live_entrypoint() -> None:
    health_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.smartscripts.native_motif_hash_bridge", "--health"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert health_proc.returncode == 0
    health_data = json.loads(health_proc.stdout)
    assert health_data["ok"] is True
    assert health_data["package"] == "motif_hash_s0"

    payload = json.dumps(
        {
            "motifs": [
                {
                    "id": "m1",
                    "steps": [
                        {
                            "action": "run",
                            "tool": "shell",
                            "params": "id=550e8400-e29b-41d4-a716-446655440000",
                        }
                    ],
                }
            ]
        }
    )
    eval_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.smartscripts.native_motif_hash_bridge", "eval"],
        input=payload,
        capture_output=True,
        text=True,
        check=False,
    )
    assert eval_proc.returncode == 0
    eval_data = json.loads(eval_proc.stdout)
    assert eval_data["ok"] is True
    assert eval_data["evaluated"] == 1
    assert eval_data["unique_count"] == 1
    assert len(eval_data["fingerprints"][0]["hash_hex"]) == 16


def test_live_miner_integration() -> None:
    from fractalpus.smartscripts.native_wal_motif_miner import fingerprint_motifs_batch

    receipt = fingerprint_motifs_batch(
        [
            {"id": "m1", "steps": [{"action": "run", "tool": "ruff", "params": ""}]},
            {"id": "m2", "steps": [{"action": "RUN", "tool": "RUFF", "params": ""}]},
        ]
    )
    assert receipt["ok"] is True
    assert receipt["evaluated"] == 2
    assert receipt["unique_count"] == 1
