"""Behavioral edge tests for fractalpus.board_cells.self_test and self_test_core."""

from __future__ import annotations

import pytest

from fractalpus.board_cells import _common, self_test, self_test_core


def test_run_self_test_baseline_passes_with_receipt(capsys: pytest.CaptureFixture[str]) -> None:
    rc = self_test._run_self_test()
    captured = capsys.readouterr()
    assert rc == 0
    assert "PASS:" in captured.out


@pytest.mark.parametrize("bad_target", [None, "not-callable"])
def test_patch_run_gh_rejects_non_callable(bad_target: object) -> None:
    orig_run_gh = _common.run_gh
    with pytest.raises(TypeError), self_test_core._patch_run_gh(bad_target):  # type: ignore[arg-type]
        pass
    assert _common.run_gh is orig_run_gh


def test_patch_run_gh_restores_on_exception() -> None:
    orig_run_gh = _common.run_gh

    def _dummy_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        return "[]"

    with pytest.raises(RuntimeError, match="boom"), self_test_core._patch_run_gh(_dummy_run_gh):
        assert _common.run_gh is _dummy_run_gh
        raise RuntimeError("boom")
    assert _common.run_gh is orig_run_gh


def test_run_self_test_fails_closed_when_core_raises(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _boom() -> None:
        raise RuntimeError("core failed")

    monkeypatch.setattr(self_test, "_run_self_test_core", _boom)
    with pytest.raises(RuntimeError, match="core failed"):
        self_test._run_self_test()
    assert "PASS:" not in capsys.readouterr().out


def test_run_self_test_fails_closed_when_extended_raises(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _noop() -> None:
        return None

    def _boom() -> None:
        raise AssertionError("extended failed")

    monkeypatch.setattr(self_test, "_run_self_test_core", _noop)
    monkeypatch.setattr(self_test, "_run_self_test_extended", _boom)
    with pytest.raises(AssertionError, match="extended failed"):
        self_test._run_self_test()
    assert "PASS:" not in capsys.readouterr().out


@pytest.mark.parametrize("corrupt_return", [False, {"ok": False}])
def test_run_self_test_fails_closed_on_corrupt_section_return(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    corrupt_return: object,
) -> None:
    monkeypatch.setattr(self_test, "_run_self_test_core", lambda: corrupt_return)
    with pytest.raises(RuntimeError):
        self_test._run_self_test()
    assert "PASS:" not in capsys.readouterr().out


def test_execute_self_test_section_rejects_non_callable() -> None:
    with pytest.raises(TypeError):
        self_test._execute_self_test_section("bad", 123)  # type: ignore[arg-type]
