"""Behavioral parity and hygiene tests for FC-3 #8906 strangler-fig extraction."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus import causal_replay
from fractalpus.consolidation import reflex_harvester
from fractalpus.strangler_cells import replay_and_harvester_helpers as helpers


def test_zero_circular_imports() -> None:
    """Importing replay_and_harvester_helpers must not load either monolith."""
    code = (
        "import sys; "
        "import fractalpus.strangler_cells.replay_and_harvester_helpers as h; "
        "assert 'fractalpus.causal_replay' not in sys.modules; "
        "assert 'fractalpus.consolidation.reflex_harvester' not in sys.modules; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "OK"


def test_no_datetime_utc_attribute_in_cell() -> None:
    src = Path(helpers.__file__).read_text(encoding="utf-8")
    code_lines = [line for line in src.splitlines() if "never ``datetime.UTC``" not in line]
    code_only = "\n".join(code_lines)
    assert "from datetime import UTC" not in code_only
    assert "datetime.UTC" not in code_only


# ---------------------------------------------------------------------------
# causal_replay helpers
# ---------------------------------------------------------------------------


def test_to_bool_and_parity() -> None:
    assert helpers.to_bool(None, default=False) is False
    assert helpers.to_bool(None, default=True) is True
    assert helpers.to_bool(True) is True
    assert helpers.to_bool(False) is False
    assert helpers.to_bool(1) is True
    assert helpers.to_bool(0) is False
    for truthy in ("true", "1", "yes", "on", "present", " TRUE "):
        assert helpers.to_bool(truthy) is True
    for falsy in ("false", "0", "no", "off", "absent", " False "):
        assert helpers.to_bool(falsy) is False
    assert causal_replay._to_bool is helpers.to_bool


def test_direction_from_shapley_and_parity() -> None:
    assert helpers.direction_from_shapley(0.1) == "win_driver"
    assert helpers.direction_from_shapley(-0.1) == "regression_driver"
    assert helpers.direction_from_shapley(0.0) == "neutral"
    assert causal_replay._direction_from_shapley(0.1) == helpers.direction_from_shapley(0.1)
    assert causal_replay._direction_from_shapley(-0.1) == helpers.direction_from_shapley(-0.1)
    assert causal_replay._direction_from_shapley(0.0) == helpers.direction_from_shapley(0.0)


def test_or_blame_mechanism_and_parity() -> None:
    assert helpers.or_blame_mechanism({"a": 0.0, "b": 0.0}, {}) == 0.0
    assert helpers.or_blame_mechanism({"a": 0.0, "b": 1.0}, {}) == 1.0
    assert helpers.or_blame_mechanism({}, {}) == 0.0
    assert causal_replay._or_blame_mechanism is helpers.or_blame_mechanism


def test_normalize_signature_fragment_and_parity() -> None:
    raw = "Error in foo.py:123 at 0xDEADBEEF  boom"
    expected = "error in foo.py at <hex> boom"
    assert helpers.normalize_signature_fragment(raw) == expected
    assert causal_replay._normalize_signature_fragment(raw) == expected


def test_build_rsi_recommendation_and_parity() -> None:
    cases = [
        {
            "factor_kind": "spurious_correlate",
            "name": "x",
            "shapley_value": 0.1,
            "interventional_delta": 0.1,
            "direction": "win_driver",
        },
        {
            "factor_kind": "specialization_overlay",
            "name": "ov1",
            "shapley_value": 0.1,
            "interventional_delta": 0.05,
            "direction": "win_driver",
        },
        {
            "factor_kind": "specialization_overlay",
            "name": "ov2",
            "shapley_value": 0.01,
            "interventional_delta": 0.01,
            "direction": "win_driver",
        },
        {
            "factor_kind": "specialization_overlay",
            "name": "ov3",
            "shapley_value": -0.1,
            "interventional_delta": -0.05,
            "direction": "regression_driver",
        },
        {
            "factor_kind": "decomposition_topology",
            "name": "t1",
            "shapley_value": 0.2,
            "interventional_delta": 0.1,
            "direction": "win_driver",
        },
        {
            "factor_kind": "tool_reflex",
            "name": "r1",
            "shapley_value": -0.2,
            "interventional_delta": -0.1,
            "direction": "regression_driver",
        },
        {
            "factor_kind": "tool_reflex",
            "name": "r2",
            "shapley_value": 0.05,
            "interventional_delta": 0.02,
            "direction": "win_driver",
            "dr_ope_verdict": "REJECTED",
        },
        {
            "factor_kind": "tool_reflex",
            "name": "r3",
            "shapley_value": 0.05,
            "interventional_delta": 0.02,
            "direction": "win_driver",
        },
        {
            "factor_kind": "other_factor",
            "name": "f1",
            "shapley_value": 0.01,
            "interventional_delta": 0.0,
            "direction": "win_driver",
        },
        {
            "factor_kind": "other_factor",
            "name": "f2",
            "shapley_value": 0.1,
            "interventional_delta": 0.05,
            "direction": "win_driver",
        },
    ]
    for kwargs in cases:
        assert causal_replay._build_rsi_recommendation(**kwargs) == helpers.build_rsi_recommendation(**kwargs)


def test_build_rsi_recommendation_invalid_actions_raises() -> None:
    with pytest.raises(ValueError, match="Invalid RSI action"):
        helpers.build_rsi_recommendation(
            factor_kind="specialization_overlay",
            name="ov",
            shapley_value=0.1,
            interventional_delta=0.1,
            direction="win_driver",
            valid_actions=frozenset(),
        )


def test_extract_routing_trace_kwargs_and_normalize_parity() -> None:
    raw = {
        "task_id": "t-1",
        "features": {"complexity": "high"},
        "selected_model": "model-a",
        "p_log": 0.5,
        "outcome": True,
        "q_hat": 0.8,
        "metadata": {"k": "v"},
    }
    kw = helpers.extract_routing_trace_kwargs(raw)
    assert kw["trace_id"] == "t-1"
    assert kw["action"] == "model-a"
    assert kw["propensity"] == 0.5
    assert kw["reward"] == 1.0
    assert kw["outcome_pred"] == 0.8
    assert kw["context"] == {"complexity": "high"}
    assert kw["metadata"] == {"k": "v"}

    trace = causal_replay._normalize_routing_trace(raw)
    assert trace.trace_id == "t-1"
    assert trace.action == "model-a"
    assert trace.reward == 1.0


# ---------------------------------------------------------------------------
# consolidation/reflex_harvester helpers
# ---------------------------------------------------------------------------


def test_harvester_time_and_hash_helpers(tmp_path: Path) -> None:
    now = helpers.utc_now()
    assert now.tzinfo == timezone.utc
    assert helpers.format_utc(datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)) == "2027-01-02T03:04:05Z"
    assert helpers.parse_iso_utc("2027-01-02T03:04:05Z") == datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert helpers.parse_iso_utc("2027-01-02T03:04:05") == datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert helpers.parse_iso_utc("") is None
    assert helpers.parse_iso_utc("not-a-date") is None

    assert helpers.sha256_text("hello") == hashlib.sha256(b"hello").hexdigest()
    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"hello")
    assert helpers.sha256_file_hex(sample) == helpers.sha256_text("hello")

    assert reflex_harvester._utc_now is helpers.utc_now
    assert reflex_harvester._format_utc is helpers.format_utc
    assert reflex_harvester._parse_iso_utc is helpers.parse_iso_utc
    assert reflex_harvester._sha256_text is helpers.sha256_text
    assert reflex_harvester._sha256_file_hex is helpers.sha256_file_hex


def test_harvester_text_and_list_helpers() -> None:
    assert helpers.collapse_ws("  a\tb\nc  ") == "a b c"
    assert helpers.truncate("hello world", 0) == ""
    assert helpers.truncate("hello world", 3) == "hel"
    assert helpers.truncate("hello world", 8) == "hello..."
    assert helpers.truncate("hi", 8) == "hi"
    assert helpers.slugify("Hello, World!!") == "hello-world"
    assert helpers.slugify("!!!") == "workflow"
    assert helpers.normalize_lf("a\r\nb\rc") == "a\nb\nc"
    assert helpers.is_exact_int(3) is True
    assert helpers.is_exact_int(True) is False
    assert helpers.as_str_list(None) == []
    assert helpers.as_str_list(" foo ") == ["foo"]
    assert helpers.as_str_list([{"name": "bug"}, " ", "ops"]) == ["bug", "ops"]

    assert reflex_harvester._collapse_ws is helpers.collapse_ws
    assert reflex_harvester._truncate is helpers.truncate
    assert reflex_harvester._slugify is helpers.slugify
    assert reflex_harvester._normalize_lf is helpers.normalize_lf
    assert reflex_harvester._is_exact_int is helpers.is_exact_int
    assert reflex_harvester._as_str_list is helpers.as_str_list


def test_harvester_scar_helpers() -> None:
    digest = "a" * 64
    assert helpers.normalize_sha256(digest) == f"sha256:{digest}"
    assert helpers.normalize_sha256(f"sha256:{digest.upper()}") == f"sha256:{digest}"
    assert helpers.normalize_sha256("bad") is None

    assert helpers.normalize_command_pattern("run 12345 0xbeef " + "a" * 16) == "run <NUM> <HEX> <HASH>"
    assert helpers.normalize_command_pattern("") == ""

    fp1 = helpers.scar_fingerprint("ci", "boom", "pytest", "pytest 12345", ["b/*", "a/*"])
    fp2 = helpers.scar_fingerprint("ci", "boom", "pytest", "pytest 99999", ["a/*", "b/*"])
    assert fp1 == fp2

    assert helpers.extract_file_line("failed at src/app.py:42 ok") == "src/app.py:42"
    assert helpers.extract_file_line("no line here") == ""
    assert helpers.extract_exit_code_from_text("process rc=2 failed") == 2
    assert helpers.extract_exit_code_from_text("clean") is None
    assert helpers.extract_command_from_text("command: pytest -q") == "pytest -q"
    assert helpers.extract_command_from_text("nothing") == ""
    assert helpers.build_command_regex("pytest -q tests/") == r"\bpytest\s+\-q\s+tests/"
    assert helpers.build_command_regex("") == ""
    assert helpers.glob_prefix_key("src/foo/*.py") == "src/foo/"
    assert helpers.glob_prefix_key("*.py") == "*"
    assert helpers.glob_prefix_key("") == ""

    tokens = helpers.extract_scar_tokens(
        {
            "trigger_matcher": {"symbols": ["SymA"]},
            "tags": ["TagB"],
            "symptom": "the timeout error and retry",
        }
    )
    assert "syma" in tokens and "tagb" in tokens and "timeout" in tokens and "the" not in tokens

    assert helpers.normalize_source("ci-build") == "ci_failure"
    assert helpers.normalize_source("deopt_x") == "deopt_bailout"
    assert helpers.normalize_source("astra_review") == "astra_catch"
    assert helpers.normalize_source("manual") == "manual"
    assert helpers.normalize_source("unknown") == "tool_failure"

    assert helpers.normalize_severity("p0") == "P0"
    assert helpers.normalize_severity("", labels=["critical"]) == "P0"
    assert helpers.normalize_severity("", labels=["minor"]) == "P2"
    assert helpers.normalize_severity("") == "P1"

    assert helpers.extract_scar_id({"scar_id": "s1"}) == "s1"
    assert helpers.extract_scar_id({"id": "s2"}) == "s2"

    now_dt = datetime(2027, 1, 10, tzinfo=timezone.utc)
    assert helpers.is_scar_expired({"active": False}, now_dt) == (True, "active_false")
    assert helpers.is_scar_expired({"quarantined": True}, now_dt) == (True, "quarantined")
    assert helpers.is_scar_expired({"state": "expired"}, now_dt) == (True, "state:expired")
    assert helpers.is_scar_expired({"superseded_by": "s9"}, now_dt) == (True, "superseded")
    assert helpers.is_scar_expired({"ttl_waves": 0}, now_dt) == (True, "ttl_waves_exhausted")
    assert helpers.is_scar_expired({"expires_utc": "2027-01-01T00:00:00Z"}, now_dt) == (True, "ttl_expired")
    assert helpers.is_scar_expired({"active": True, "ttl_waves": 2}, now_dt) == (False, "")

    cache: dict[str, int] = {}
    t1 = helpers.fast_parse_ts_seconds("2027-01-02T03:04:05Z", cache)
    t2 = helpers.fast_parse_ts_seconds("2027-01-02T03:04:10Z", cache)
    assert t2 - t1 == 5
    assert helpers.fast_parse_ts_seconds("bad", cache) == -1
