"""Behavioral edge-case tests for SmartScripts v2 agentic engine & path safety."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.smartscripts.agentic.engine import (
    AgenticEngineReceipt,
    SmartScriptAgenticEngine,
    _extract_explicit_confidence,
)
from fractalpus.smartscripts.agentic.safety import (
    _normalize_allowed_patterns,
    _path_matches_allowed,
    is_forbidden_path,
    resolve_safe_path,
)


def test_extract_explicit_confidence_rejects_nan_inf_and_bool() -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), True, False, "0.9", None):
        decision = SimpleNamespace(answer={"confidence": bad}, raw_decision=None)
        assert _extract_explicit_confidence(decision) is None

    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        decision = SimpleNamespace(answer=None, raw_decision={"probability": bad})
        assert _extract_explicit_confidence(decision) is None

    good_ans = SimpleNamespace(answer={"confidence": 0.75}, raw_decision=None)
    assert _extract_explicit_confidence(good_ans) == 0.75

    good_raw = SimpleNamespace(answer={"confidence": float("nan")}, raw_decision={"score": 0.42})
    assert _extract_explicit_confidence(good_raw) == 0.42


def test_receipt_to_dict_sanitizes_non_finite_and_negative_latency() -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), -12.5, True, False):
        receipt = AgenticEngineReceipt(status="ok", answer="done", latency_ms=bad)  # type: ignore[arg-type]
        out = receipt.to_dict()
        assert out["latency_ms"] == 0.0
        assert math.isfinite(out["latency_ms"])

    ok_receipt = AgenticEngineReceipt(status="ok", answer="done", latency_ms=12.3456)
    assert ok_receipt.to_dict()["latency_ms"] == 12.346


def test_engine_init_rejects_invalid_max_turns(tmp_path: Path) -> None:
    for bad in (0, -1, True, False, 1.5, float("nan"), float("inf"), "5"):
        with pytest.raises(ValueError, match="max_turns"):
            SmartScriptAgenticEngine(repo_root=tmp_path, max_turns=bad)  # type: ignore[arg-type]

    engine = SmartScriptAgenticEngine(repo_root=tmp_path, max_turns=3)
    assert engine.max_turns == 3


def test_is_forbidden_path_fail_closed_edges() -> None:
    assert is_forbidden_path(None) is True  # type: ignore[arg-type]
    assert is_forbidden_path(123) is True  # type: ignore[arg-type]
    assert is_forbidden_path("safe/file.py\x00.txt") is True
    assert is_forbidden_path("../etc/passwd") is True
    assert is_forbidden_path("a/b/../c.py") is True
    assert is_forbidden_path(".env") is True
    assert is_forbidden_path(".env.local") is True
    assert is_forbidden_path("certs/server.pem") is True
    assert is_forbidden_path(".ops/captures/shot.png") is True
    assert is_forbidden_path(".git/config") is True
    assert is_forbidden_path(".git/HEAD", for_write=True) is True
    assert is_forbidden_path(".git/HEAD", for_write=False) is False
    assert is_forbidden_path("fractalpus/smartscripts/agentic/engine.py") is False


def test_resolve_safe_path_rejects_invalid_null_and_traversal(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    safe_file = repo / "src" / "app.py"
    safe_file.parent.mkdir(parents=True)
    safe_file.write_text("print('ok')\n", encoding="utf-8")

    resolved, rel = resolve_safe_path(repo, "src/app.py")
    assert resolved == safe_file.resolve()
    assert rel == "src/app.py"

    for bad in ("", "   ", None, "src/app.py\x00.txt", "../outside.py", "..\\outside.py", ".env"):
        with pytest.raises(ValueError):
            resolve_safe_path(repo, bad)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        resolve_safe_path("repo\x00bad", "src/app.py")


def test_allowed_patterns_and_matching_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    pats = _normalize_allowed_patterns(
        repo,
        [
            "src/*.py",
            "../escape/*.py",
            "/abs/*.py",
            "C:/win/*.py",
            "bad\x00/*.py",
            ".env",
            None,  # type: ignore[list-item]
            "docs",
        ],
    )
    assert pats == ("src/*.py", "docs")
    assert _path_matches_allowed("src/main.py", pats) is True
    assert _path_matches_allowed("docs/index.md", pats) is True
    assert _path_matches_allowed("src/main.py\x00", pats) is False
    assert _path_matches_allowed(None, pats) is False  # type: ignore[arg-type]
    assert _path_matches_allowed("other/file.py", pats) is False
    assert _path_matches_allowed("src/main.py", ()) is False
