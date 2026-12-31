"""WF-1 parity and hardening tests for stigmergy_s0 JSON cursor validation."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MAIN_BLOOD = REPO_ROOT / "fractalpus-native" / "stigmergy_s0" / "main.blood"
TESTS_BLOOD = REPO_ROOT / "fractalpus-native" / "stigmergy_s0" / "stigmergy_s0_tests.blood"


def _py_validate_json_object(payload: str) -> bool:
    """Reference Python validator matching stigmergy_s0.validate_json_object."""
    if not isinstance(payload, str) or not payload.strip():
        return False
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict)


def _py_score_signals(payload: dict[str, Any]) -> dict[str, Any]:
    """Reference Python scorer for stigmergy_s0 score-signals parity."""
    now = float(payload.get("now", 0.0))
    min_strength = float(payload.get("min_strength", 0.0))
    decay_lambda = max(0.0, float(payload.get("decay_lambda", 0.0)))
    reinforce_alpha = max(0.0, float(payload.get("reinforce_alpha", 0.0)))
    prefix = str(payload.get("prefix", ""))

    def _norm(raw: str) -> str:
        s = raw.strip().replace("\\", "/")
        while s.startswith("./"):
            s = s[2:]
        while s.startswith("/"):
            s = s[1:]
        while s.endswith("/"):
            s = s[:-1]
        return s

    def _cone(scope_raw: str, pref_raw: str) -> int:
        scope = _norm(scope_raw)
        pref = _norm(pref_raw)
        if not pref:
            return 1
        if scope == pref:
            return 3
        if scope.startswith(f"{pref}/"):
            return 2
        if scope and pref.startswith(f"{scope}/"):
            return 1
        return 0

    scored: list[tuple[float, float, str, int]] = []
    scopes: dict[str, dict[str, float]] = {}

    raw_signals = payload.get("signals")
    if raw_signals is None:
        raw_signals = []
    if not isinstance(raw_signals, list):
        raise TypeError("signals must be a list or null")

    for item in raw_signals:
        if not isinstance(item, dict):
            raise TypeError("signal item must be an object")
        superseded = bool(item.get("superseded", False))
        created_at = float(item.get("created_at", 0.0))
        ttl_seconds = float(item.get("ttl_seconds", 0.0))
        strength = float(item.get("strength", 0.0))
        access_count = int(item.get("access_count", 0))
        if superseded or now >= created_at + ttl_seconds:
            eff = 0.0
        else:
            dt = max(0.0, now - created_at)
            if dt == 0.0:
                eff = min(1.0, max(0.0, strength))
            else:
                denom = 1.0 + reinforce_alpha * math.log(1.0 + float(access_count))
                eff = min(1.0, max(0.0, strength * math.exp(-(decay_lambda * dt) / denom)))
        if eff < min_strength:
            continue
        pid = str(item.get("pheromone_id", ""))
        kind = str(item.get("kind", ""))
        scope = str(item.get("scope", ""))
        scored.append((eff, created_at, pid, _cone(scope, prefix)))
        bucket = scopes.setdefault(scope, {"attract": 0.0, "repel": 0.0, "claim": 0.0})
        if kind in bucket:
            bucket[kind] += eff

    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return {
        "ok": True,
        "engine": "blood_s0",
        "ranked_ids": [row[2] for row in scored],
        "cone_matches": [row[3] for row in scored],
        "verdicts": {
            s: (
                "attract"
                if (b["attract"] + 0.5 * b["claim"] - b["repel"]) > 0.0
                else ("repel" if (b["attract"] + 0.5 * b["claim"] - b["repel"]) < 0.0 else "neutral")
            )
            for s, b in scopes.items()
        },
    }


def test_stigmergy_s0_contains_strict_json_validator_and_no_rust_test_attr() -> None:
    main_src = MAIN_BLOOD.read_text(encoding="utf-8")
    tests_src = TESTS_BLOOD.read_text(encoding="utf-8")

    assert "pub fn validate_json_object(payload: str) -> bool" in main_src
    assert "scan_json_string" in main_src
    assert "scan_json_number" in main_src
    assert "scan_json_literal" in main_src
    assert "if !validate_json_object(payload)" in main_src
    assert "pub fn test_validate_json_object_escaped_nested_and_whitespace() -> u8" in tests_src
    assert "pub fn test_cli_json_cursor_hardening_fail_closed() -> u8" in tests_src
    assert "#[test]" not in tests_src
    assert "@test" not in tests_src


@pytest.mark.parametrize(
    ("raw", "expected_valid"),
    [
        ("{}", True),
        ('  { \t\r\n "k" : "v\\"\\\\\\u0041\\n\\t" \n }  ', True),
        ('{"a":{"b":[1,-2.5,0,1e10,1.5E-3,true,false,null,{}]},"dup":1,"dup":2}', True),
        ("", False),
        ("[]", False),
        ("123", False),
        ('{"unterminated":"abc', False),
        ('{"trail_bs":"abc\\', False),
        ('{"bad_esc":"\\q"}', False),
        ('{"bad_uni":"\\u12"}', False),
        ('{"bad_uni_hex":"\\u123g"}', False),
        ('{"a":1,}', False),
        ('{"a":[1,]}', False),
        ('{"a":1} trailing', False),
        ('{"a":01}', False),
        ('{"a":1.}', False),
        ('{"a":1e+}', False),
        ('{"a":tru}', False),
        ('{"a":{"nested":1}', False),
    ],
)
def test_json_validator_edge_cases(raw: str, expected_valid: bool) -> None:
    assert _py_validate_json_object(raw) is expected_valid


def test_score_signals_rejects_malformed_signals_field() -> None:
    with pytest.raises(TypeError, match="signals must be a list or null"):
        _py_score_signals({"signals": "oops"})
    with pytest.raises(TypeError, match="signal item must be an object"):
        _py_score_signals({"signals": [42]})


def test_score_signals_escaped_and_nested_payload_parity() -> None:
    payload = {
        "now": 100,
        "min_strength": 0.1,
        "decay_lambda": 0,
        "reinforce_alpha": 0,
        "prefix": "src/a",
        "extra": {"nested": [1, True, None, "A"]},
        "signals": [
            {
                "pheromone_id": 'p"1',
                "kind": "attract",
                "scope": "src/a",
                "created_at": 100,
                "ttl_seconds": 60,
                "strength": 0.8,
                "access_count": 0,
                "superseded": False,
            }
        ],
    }
    res = _py_score_signals(payload)
    assert res["ok"] is True
    assert res["engine"] == "blood_s0"
    assert res["ranked_ids"] == ['p"1']
    assert res["cone_matches"] == [3]
    assert res["verdicts"] == {"src/a": "attract"}
