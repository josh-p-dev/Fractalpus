from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "behavioral_crosscheck.py"
_SPEC = importlib.util.spec_from_file_location("behavioral_crosscheck_wt", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
bc = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = bc
_SPEC.loader.exec_module(bc)


def _sample_result(
    *,
    verdict: str = "no_interaction_in_probes",
    merge_order: str = "a_then_b",
    ranking_source: str = "fixture",
    executed: int = 2,
    total: int = 2,
    skipped: int = 0,
    witnesses: list[dict[str, Any]] | None = None,
    env_errors: list[str] | None = None,
    inconclusive_reason: str | None = None,
    ranking_fallback_reason: str | None = None,
    leaked_worktrees: int = 0,
    leaked_refs: int = 0,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "verdict": verdict,
        "revisions": {
            "base_sha": "a" * 40,
            "a_sha": "b" * 40,
            "b_sha": "c" * 40,
        },
        "merge_order": merge_order,
        "variant_trees": {"base": "1", "a": "2", "b": "3", "ab": "4"},
        "ranking_source": ranking_source,
        "ranking_fallback_reason": ranking_fallback_reason,
        "probes_coverage": {"total": total, "executed": executed, "skipped": skipped},
        "witnesses": witnesses or [],
        "probes": [
            {
                "probe_id": "p1",
                "contract": "c1",
                "required": True,
                "ranking_score": None,
                "interaction_only": False,
                "runs": {
                    "base": {"rc": 0, "pass": True},
                    "a": {"rc": 0, "pass": True},
                    "b": {"rc": 0, "pass": True},
                    "ab": {"rc": 0, "pass": True},
                },
            }
        ],
        "inconclusive_reason": inconclusive_reason,
        "env_errors": env_errors or [],
        "leaked_worktrees": leaked_worktrees,
        "leaked_refs": leaked_refs,
        "timestamp_utc": "2026-12-21T00:00:00Z",
    }


_BASE_ARGS = [
    "--base",
    "HEAD",
    "--a",
    "HEAD",
    "--b",
    "HEAD",
    "--probe-cmd",
    "true",
]


def test_parser_summary_flag() -> None:
    parser = bc.build_parser()
    assert parser.parse_args(_BASE_ARGS).summary is False
    assert parser.parse_args([*_BASE_ARGS, "--summary"]).summary is True


def test_summary_text_clean(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(bc, "run_crosscheck", lambda **_: _sample_result())
    rc = bc.main([*_BASE_ARGS, "--summary"])
    out = capsys.readouterr().out.strip()
    assert rc == 0
    assert len(out.splitlines()) == 1
    assert out == (
        "[behavioral_crosscheck] verdict=no_interaction_in_probes "
        "order=a_then_b ranking=fixture probes=2/2 witnesses=0 env_errors=0"
    )
    assert "inconclusive=" not in out
    assert "fallback=" not in out
    assert "leaked_worktrees=" not in out
    assert "leaked_refs=" not in out


def test_summary_text_with_optional_fields(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        bc,
        "run_crosscheck",
        lambda **_: _sample_result(
            verdict="inconclusive_env_error",
            merge_order="b_then_a",
            ranking_source="fixture",
            executed=1,
            total=3,
            skipped=2,
            env_errors=["boom"],
            inconclusive_reason="probe_env_error",
            ranking_fallback_reason="jev_api_key_missing",
            leaked_worktrees=1,
            leaked_refs=2,
        ),
    )
    rc = bc.main([*_BASE_ARGS, "--summary"])
    out = capsys.readouterr().out.strip()
    assert rc == 3
    assert len(out.splitlines()) == 1
    assert "verdict=inconclusive_env_error" in out
    assert "order=b_then_a" in out
    assert "probes=1/3" in out
    assert "env_errors=1" in out
    assert "inconclusive=probe_env_error" in out
    assert "fallback=jev_api_key_missing" in out
    assert "leaked_worktrees=1" in out
    assert "leaked_refs=2" in out


@pytest.mark.parametrize(
    ("verdict", "expected_rc", "witnesses"),
    [
        ("no_interaction_in_probes", 0, []),
        ("interaction_found", 1, [{"probe_id": "p1"}]),
        ("inconclusive_env_error", 3, []),
    ],
)
def test_summary_json_compact_and_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verdict: str,
    expected_rc: int,
    witnesses: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr(
        bc,
        "run_crosscheck",
        lambda **_: _sample_result(verdict=verdict, witnesses=witnesses),
    )
    rc = bc.main([*_BASE_ARGS, "--summary", "--json"])
    out = capsys.readouterr().out.strip()
    assert rc == expected_rc
    assert len(out.splitlines()) == 1
    payload = json.loads(out)
    assert out == json.dumps(payload, separators=(",", ":"), sort_keys=True)
    assert payload == {
        "env_errors": 0,
        "leaked_refs": 0,
        "leaked_worktrees": 0,
        "merge_order": "a_then_b",
        "probes_executed": 2,
        "probes_skipped": 0,
        "probes_total": 2,
        "ranking_source": "fixture",
        "verdict": verdict,
        "witnesses": len(witnesses),
    }


def test_default_outputs_unchanged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sample = _sample_result()
    monkeypatch.setattr(bc, "run_crosscheck", lambda **_: sample)

    rc_text = bc.main(_BASE_ARGS)
    out_text = capsys.readouterr().out
    assert rc_text == 0
    assert out_text.startswith("Behavioral crosscheck | verdict=no_interaction_in_probes")
    assert len(out_text.strip().splitlines()) >= 4

    rc_json = bc.main([*_BASE_ARGS, "--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    assert "\n  " in out_json
    assert json.loads(out_json) == sample
