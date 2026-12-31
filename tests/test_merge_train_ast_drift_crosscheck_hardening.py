"""Hardening tests for merge_train AST drift and crosscheck fail-closed determinism."""

from __future__ import annotations

import json
import math
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merge_train_cells import ast_drift, crosscheck


def _patch_ast_drift_git(
    monkeypatch: pytest.MonkeyPatch,
    changed: list[tuple[str, str]],
    blobs: dict[str, str | None],
) -> None:
    monkeypatch.setattr(ast_drift, "_get_changed_files_status", lambda _wt, _base: list(changed))
    monkeypatch.setattr(ast_drift, "_read_git_blob", lambda _wt, _base, rel: blobs.get(rel))


def test_ast_drift_valid_python_and_polyglot_no_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "mod.py").write_text("def greet(name: str) -> str:\n    return name\n", encoding="utf-8")
    (tmp_path / "lib.ts").write_text("export function foo() { return 1; }\nexport function bar() { return 2; }\n", encoding="utf-8")
    _patch_ast_drift_git(
        monkeypatch,
        [("M", "mod.py"), ("M", "lib.ts")],
        {
            "mod.py": "def greet(name: str) -> str:\n    return f'hi {name}'\n",
            "lib.ts": "export function foo() { return 1; }\n",
        },
    )
    assert ast_drift.validate_ast_drift(tmp_path, "base_sha") == []


def test_ast_drift_syntax_error_added_and_modified_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "added.py").write_text("def broken(:\n", encoding="utf-8")
    (tmp_path / "mod.py").write_text("def also_broken(:\n", encoding="utf-8")
    _patch_ast_drift_git(
        monkeypatch,
        [("A", "added.py"), ("M", "mod.py")],
        {"mod.py": "def ok():\n    return 1\n"},
    )
    findings = ast_drift.validate_ast_drift(tmp_path, "base_sha")
    assert [(f["file"], f["kind"]) for f in findings] == [
        ("added.py", "syntax_error"),
        ("mod.py", "syntax_error"),
    ]


def test_ast_drift_decode_error_python_and_polyglot_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bad_add.py").write_bytes(b"\xff\xfe\x80")
    (tmp_path / "bad_mod.py").write_bytes(b"\xff\xfe\x80")
    (tmp_path / "bad.ts").write_bytes(b"\xff\xfe\x80")
    _patch_ast_drift_git(
        monkeypatch,
        [("A", "bad_add.py"), ("M", "bad_mod.py"), ("M", "bad.ts")],
        {
            "bad_mod.py": "def ok():\n    return 1\n",
            "bad.ts": "export function gone() { return 1; }\n",
        },
    )
    findings = ast_drift.validate_ast_drift(tmp_path, "base_sha")
    assert [(f["file"], f["kind"]) for f in findings] == [
        ("bad.ts", "decode_error"),
        ("bad_add.py", "decode_error"),
        ("bad_mod.py", "decode_error"),
    ]


def test_ast_drift_collect_family_sources_records_decode_error(tmp_path: Path) -> None:
    (tmp_path / "a_bad.ts").write_bytes(b"\xff\xfe")
    (tmp_path / "b_ok.ts").write_text("export const x = 1;\n", encoding="utf-8")
    errors: list[dict[str, Any]] = []
    sources = ast_drift._collect_family_sources(tmp_path, "js_ts", errors=errors)
    assert "b_ok.ts" in sources and "a_bad.ts" not in sources
    assert len(errors) == 1
    assert errors[0]["file"] == "a_bad.ts"
    assert errors[0]["kind"] == "decode_error"


def test_ast_drift_base_syntax_error_surfaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "mod.py").write_text("def fixed():\n    return 1\n", encoding="utf-8")
    _patch_ast_drift_git(
        monkeypatch,
        [("M", "mod.py")],
        {"mod.py": "def broken_base(:\n"},
    )
    findings = ast_drift.validate_ast_drift(tmp_path, "base_sha")
    assert len(findings) == 1
    assert findings[0]["file"] == "mod.py"
    assert findings[0]["kind"] == "base_syntax_error"


def test_ast_drift_deterministic_ordering_regardless_of_changed_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "z.py").write_text("def z(:\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("def a(:\n", encoding="utf-8")
    (tmp_path / "m.ts").write_bytes(b"\xff\xfe")
    blobs = {"m.ts": "export function gone() {}\n"}
    _patch_ast_drift_git(monkeypatch, [("A", "z.py"), ("M", "m.ts"), ("A", "a.py")], blobs)
    first = ast_drift.validate_ast_drift(tmp_path, "base_sha")
    _patch_ast_drift_git(monkeypatch, [("A", "a.py"), ("A", "z.py"), ("M", "m.ts")], blobs)
    second = ast_drift.validate_ast_drift(tmp_path, "base_sha")
    assert first == second
    assert [f["file"] for f in first] == ["a.py", "m.ts", "z.py"]


@pytest.mark.parametrize(
    ("policy", "result", "expected_passed"),
    [
        ("advisory", {"verdict": "interaction_detected"}, True),
        ("gate", {"verdict": "no_interaction_in_probes"}, True),
        ("gate", {"verdict": "inconclusive"}, False),
        ("gate_p0", {"verdict": "no_interaction_in_probes"}, True),
        ("gate_p0", {"verdict": "interaction_detected"}, False),
        ("gate_p0", {"verdict": "no_interaction_in_probes", "p0_conflict": True}, False),
        ("unknown_policy", {"verdict": "no_interaction_in_probes"}, False),
    ],
)
def test_evaluate_crosscheck_gate_valid_policies(
    policy: str, result: dict[str, Any], expected_passed: bool
) -> None:
    passed, _reason = crosscheck.evaluate_crosscheck_gate(result, policy=policy)
    assert passed is expected_passed


def test_evaluate_crosscheck_gate_rejects_non_dict_and_non_finite() -> None:
    assert crosscheck.evaluate_crosscheck_gate("not-a-dict", policy="advisory") == (  # type: ignore[arg-type]
        False,
        "invalid_crosscheck_result_type",
    )
    assert crosscheck.evaluate_crosscheck_gate({"score": math.nan}, policy="advisory") == (
        False,
        "non_finite_crosscheck_value",
    )
    assert crosscheck.evaluate_crosscheck_gate(
        {"nested": [{"x": [math.inf]}]}, policy="gate"
    ) == (False, "non_finite_crosscheck_value")
    assert crosscheck.evaluate_crosscheck_gate(
        {"nested": (-math.inf,)}, policy="gate_p0"
    ) == (False, "non_finite_crosscheck_value")


def test_append_routing_ledger_receipt_rejects_nan(tmp_path: Path) -> None:
    crosscheck._append_routing_ledger_receipt(tmp_path, {"bad": math.nan})
    ledger_path = tmp_path / ".ops" / "routing_ledger.jsonl"
    assert not ledger_path.exists()

    crosscheck._append_routing_ledger_receipt(tmp_path, {"ok": 1})
    assert ledger_path.exists()
    data = json.loads(ledger_path.read_text(encoding="utf-8").strip())
    assert data == {"ok": 1}


def _install_fake_bc(monkeypatch: pytest.MonkeyPatch, fn: Any) -> None:
    class _FakeProbeSpec:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    fake_mod = types.SimpleNamespace(ProbeSpec=_FakeProbeSpec, run_crosscheck=fn)
    monkeypatch.setattr(crosscheck, "_load_sibling_module", lambda *_args, **_kw: fake_mod)
    monkeypatch.setattr(crosscheck, "resolve_jev_live_config", lambda: {"configured": False})


@pytest.mark.parametrize("bad_timeout", [0, -5, math.nan, math.inf, True, "10"])
def test_run_behavioral_crosscheck_rejects_invalid_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_timeout: Any
) -> None:
    _install_fake_bc(monkeypatch, lambda **_kw: {"verdict": "no_interaction_in_probes"})
    out = crosscheck._run_behavioral_crosscheck(
        base="main",
        branches=["b1", "b2"],
        test_cmd="pytest -q",
        crosscheck_cmd=None,
        crosscheck_policy="gate",
        repo_root=tmp_path,
        worktree_root=tmp_path,
        timeout=bad_timeout,
    )
    assert out["verdict"] == "inconclusive_env_error"
    assert out["passed"] is False
    assert out["inconclusive_reason"] == "invalid crosscheck timeout"


@pytest.mark.parametrize(
    ("pair_res", "expected_reason"),
    [
        ("malformed", "malformed crosscheck result"),
        ({"verdict": "no_interaction_in_probes", "score": math.nan}, "non-finite value in crosscheck result"),
    ],
)
def test_run_behavioral_crosscheck_rejects_malformed_and_non_finite_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pair_res: Any,
    expected_reason: str,
) -> None:
    _install_fake_bc(monkeypatch, lambda **_kw: pair_res)
    out = crosscheck._run_behavioral_crosscheck(
        base="main",
        branches=["b1", "b2"],
        test_cmd="pytest -q",
        crosscheck_cmd=None,
        crosscheck_policy="gate",
        repo_root=tmp_path,
        worktree_root=tmp_path,
        timeout=30,
    )
    assert out["verdict"] == "inconclusive_env_error"
    assert out["passed"] is False
    assert out["inconclusive_reason"] == expected_reason


def test_run_behavioral_crosscheck_deterministic_pair_ordering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_bc(monkeypatch, lambda **_kw: {"verdict": "no_interaction_in_probes"})
    common = {
        "base": "main",
        "test_cmd": "pytest -q",
        "crosscheck_cmd": None,
        "crosscheck_policy": "gate",
        "repo_root": tmp_path,
        "worktree_root": tmp_path,
        "timeout": 30,
    }
    out_a = crosscheck._run_behavioral_crosscheck(branches=["c", "a", "b"], **common)
    out_b = crosscheck._run_behavioral_crosscheck(branches=["b", "c", "a"], **common)
    assert out_a["checked_pairs"] == [["a", "b"], ["a", "c"], ["b", "c"]]
    assert out_a["checked_pairs"] == out_b["checked_pairs"]
    assert out_a["pair_verdicts"] == out_b["pair_verdicts"]
