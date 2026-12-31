"""Edge-case and fail-closed tests for release_train parity and post-cut hooks."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from fractalpus.release_train import parity_hook, post_cut_hook
from fractalpus.release_train.parity import ParityResult


@dataclass
class _FakeMirrorReport:
    ok: Any = True
    exit_code: Any = 0
    status: str = "ok"
    expected_version: str = "1.2.3"
    checks: list[dict[str, Any]] = field(default_factory=lambda: [{"check": "version", "ok": True}])
    failures: Any = field(default_factory=list)
    warnings: Any = field(default_factory=list)
    elapsed_ms: Any = 12.5

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "status": self.status,
            "expected_version": self.expected_version,
            "checks": self.checks,
            "failures": self.failures,
            "warnings": self.warnings,
            "elapsed_ms": self.elapsed_ms,
        }


def _make_full_repo(tmp_path: Path) -> Path:
    (tmp_path / "fractalpus").mkdir(parents=True, exist_ok=True)
    return tmp_path


class _FakeVerifier:
    def __init__(self, result: Any = None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc

    def verify_local_release(self, *_args: Any, **_kwargs: Any) -> Any:
        if self._exc is not None:
            raise self._exc
        return self._result

    def verify_github_release(self, *_args: Any, **_kwargs: Any) -> Any:
        if self._exc is not None:
            raise self._exc
        return self._result


# ---------------------------------------------------------------------------
# parity_hook tests
# ---------------------------------------------------------------------------


def test_parity_hook_rejects_invalid_strict_mirror(tmp_path: Path) -> None:
    res = parity_hook.run_pre_tag_parity_gate(tmp_path, strict_mirror="yes")  # type: ignore[arg-type]
    assert res.ok is False
    assert res.exit_code == 1
    assert res.status == "failed"
    assert any(m["label"] == "parity_hook.invalid_strict_mirror" for m in res.mismatches)


@pytest.mark.parametrize("bad_version", ["", "   ", 123])
def test_parity_hook_rejects_invalid_expected_version(tmp_path: Path, bad_version: Any) -> None:
    res = parity_hook.run_pre_tag_parity_gate(tmp_path, expected_version=bad_version)
    assert res.ok is False
    assert res.exit_code == 1
    assert any(m["label"] == "parity_hook.invalid_expected_version" for m in res.mismatches)


def test_parity_hook_captures_base_check_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_a: Any, **_k: Any) -> ParityResult:
        raise RuntimeError("parity boom")

    monkeypatch.setattr(parity_hook, "run_parity_check", _boom)
    res = parity_hook.run_pre_tag_parity_gate(tmp_path, expected_version="1.0.0")
    assert res.ok is False
    assert res.exit_code == 1
    assert any(m["label"] == "parity_hook.parity_check_exception" for m in res.mismatches)


def test_parity_hook_rejects_non_zero_base_exit_code_even_if_ok_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        parity_hook,
        "run_parity_check",
        lambda *_a, **_k: ParityResult(
            ok=True,
            exit_code=2,
            status="ok",
            expected_version="1.2.3",
            mismatches=[],
            advisories=[],
            missing_files=[],
            raw={},
        ),
    )
    res = parity_hook.run_pre_tag_parity_gate(tmp_path)
    assert res.ok is False
    assert res.exit_code == 2
    assert any(m["label"] == "parity_hook.invalid_base_exit_code" for m in res.mismatches)


def test_parity_hook_rejects_truthy_non_bool_mirror_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_full_repo(tmp_path)
    monkeypatch.setattr(
        parity_hook,
        "run_parity_check",
        lambda *_a, **_k: ParityResult(
            ok=True,
            exit_code=0,
            status="ok",
            expected_version="1.2.3",
            mismatches=[],
            advisories=[],
            missing_files=[],
            raw={},
        ),
    )
    monkeypatch.setattr(
        parity_hook,
        "run_pre_release_parity_mirror",
        lambda *_a, **_k: _FakeMirrorReport(ok="false", exit_code=0, status="ok"),
    )
    res = parity_hook.run_pre_tag_parity_gate(repo, strict_mirror=True)
    assert res.ok is False
    assert res.exit_code == 1


@pytest.mark.parametrize("bad_elapsed", [math.nan, math.inf, -1.0, "10"])
def test_parity_hook_rejects_non_finite_or_negative_elapsed_ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_elapsed: Any
) -> None:
    repo = _make_full_repo(tmp_path)
    monkeypatch.setattr(
        parity_hook,
        "run_parity_check",
        lambda *_a, **_k: ParityResult(
            ok=True,
            exit_code=0,
            status="ok",
            expected_version="1.2.3",
            mismatches=[],
            advisories=[],
            missing_files=[],
            raw={},
        ),
    )
    monkeypatch.setattr(
        parity_hook,
        "run_pre_release_parity_mirror",
        lambda *_a, **_k: _FakeMirrorReport(elapsed_ms=bad_elapsed),
    )
    res = parity_hook.run_pre_tag_parity_gate(repo, strict_mirror=True)
    assert res.ok is False
    assert any(m["label"] == "parity_mirror.invalid_elapsed_ms" for m in res.mismatches)


def test_parity_hook_captures_mirror_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_full_repo(tmp_path)
    monkeypatch.setattr(
        parity_hook,
        "run_parity_check",
        lambda *_a, **_k: ParityResult(
            ok=True,
            exit_code=0,
            status="ok",
            expected_version="1.2.3",
            mismatches=[],
            advisories=[],
            missing_files=[],
            raw={},
        ),
    )

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise ValueError("mirror failed")

    monkeypatch.setattr(parity_hook, "run_pre_release_parity_mirror", _boom)
    res = parity_hook.run_pre_tag_parity_gate(repo, strict_mirror=True)
    assert res.ok is False
    assert res.exit_code == 1
    assert any(m["label"] == "parity_mirror.exception" for m in res.mismatches)


def test_parity_hook_valid_full_repo_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_full_repo(tmp_path)
    monkeypatch.setattr(
        parity_hook,
        "run_parity_check",
        lambda *_a, **_k: ParityResult(
            ok=True,
            exit_code=0,
            status="ok",
            expected_version="1.2.3",
            mismatches=[],
            advisories=[],
            missing_files=[],
            raw={"ok": True},
        ),
    )
    monkeypatch.setattr(
        parity_hook,
        "run_pre_release_parity_mirror",
        lambda *_a, **_k: _FakeMirrorReport(ok=True, exit_code=0, status="ok", elapsed_ms=9.0),
    )
    res = parity_hook.run_pre_tag_parity_gate(repo, expected_version="1.2.3", strict_mirror=True)
    assert res.ok is True
    assert res.exit_code == 0
    assert res.status == "ok"
    assert res.raw["elapsed_ms"] == 9.0


# ---------------------------------------------------------------------------
# post_cut_hook tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_tag", ["", "   ", None])
def test_post_cut_hook_rejects_empty_release_tag(tmp_path: Path, bad_tag: Any) -> None:
    res = post_cut_hook.run_post_cut_verification(
        repo_root=tmp_path,
        release_tag=bad_tag,
        verifier=_FakeVerifier({"overall_ok": True}),
        local_wheel_path=tmp_path / "pkg.whl",
    )
    assert res["ok"] is False
    assert "release_tag" in res["error"]


@pytest.mark.parametrize("bad_timeout", [0, -1.0, math.nan, math.inf, True, "5"])
def test_post_cut_hook_rejects_invalid_canary_timeout(tmp_path: Path, bad_timeout: Any) -> None:
    res = post_cut_hook.run_post_cut_verification(
        repo_root=tmp_path,
        release_tag="v1.0.0",
        verifier=_FakeVerifier({"overall_ok": True}),
        local_wheel_path=tmp_path / "pkg.whl",
        canary_timeout_seconds=bad_timeout,
    )
    assert res["ok"] is False
    assert "canary_timeout_seconds" in res["error"]


@pytest.mark.parametrize("bad_ratio", [-0.1, math.nan, math.inf, False, "0.25"])
def test_post_cut_hook_rejects_invalid_max_regression_ratio(tmp_path: Path, bad_ratio: Any) -> None:
    res = post_cut_hook.run_post_cut_verification(
        repo_root=tmp_path,
        release_tag="v1.0.0",
        verifier=_FakeVerifier({"overall_ok": True}),
        local_wheel_path=tmp_path / "pkg.whl",
        max_regression_ratio=bad_ratio,
    )
    assert res["ok"] is False
    assert "max_regression_ratio" in res["error"]


@pytest.mark.parametrize("bad_ok", ["false", "true", 1, {"ok": True}, None])
def test_post_cut_hook_rejects_non_bool_overall_ok(tmp_path: Path, bad_ok: Any) -> None:
    res = post_cut_hook.run_post_cut_verification(
        repo_root=tmp_path,
        release_tag="v1.0.0",
        verifier=_FakeVerifier({"overall_ok": bad_ok}),
        local_wheel_path=tmp_path / "pkg.whl",
    )
    assert res["ok"] is False


def test_post_cut_hook_rejects_sha256_mismatch(tmp_path: Path) -> None:
    res = post_cut_hook.run_post_cut_verification(
        repo_root=tmp_path,
        release_tag="v1.0.0",
        expected_sha256="aaaa" * 16,
        verifier=_FakeVerifier({"overall_ok": True, "sha256": "bbbb" * 16}),
        local_wheel_path=tmp_path / "pkg.whl",
    )
    assert res["ok"] is False
    assert "sha256 mismatch" in res["error"]


def test_post_cut_hook_requires_github_repo_without_local_wheel(tmp_path: Path) -> None:
    res = post_cut_hook.run_post_cut_verification(
        repo_root=tmp_path,
        release_tag="v1.0.0",
        github_repo="   ",
        verifier=_FakeVerifier({"overall_ok": True}),
    )
    assert res["ok"] is False
    assert "github_repo is required" in res["error"]


def test_post_cut_hook_persists_valid_receipt(tmp_path: Path) -> None:
    res = post_cut_hook.run_post_cut_verification(
        repo_root=tmp_path,
        release_tag="v1.2.3",
        expected_sha256="abcd" * 16,
        verifier=_FakeVerifier({"overall_ok": True, "sha256": "ABCD" * 16}),
        local_wheel_path=tmp_path / "pkg.whl",
    )
    assert res["ok"] is True
    receipt_path = Path(res["receipt_path"])
    assert receipt_path.is_file()
    payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["release_tag"] == "v1.2.3"


def test_post_cut_hook_rejects_nan_in_receipt_on_persist(tmp_path: Path) -> None:
    res = post_cut_hook.run_post_cut_verification(
        repo_root=tmp_path,
        release_tag="v1.2.4",
        verifier=_FakeVerifier({"overall_ok": True, "latency_ms": math.nan}),
        local_wheel_path=tmp_path / "pkg.whl",
    )
    assert res["ok"] is False
    assert res["receipt_path"] is None
    assert "Failed to write post-cut verification receipt" in res["error"]
