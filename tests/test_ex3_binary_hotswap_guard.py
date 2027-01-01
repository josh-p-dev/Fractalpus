"""Tests for EX-3 #8867 atomic SHA-384 binary hot-swap and rollback guard."""

from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path

import pytest

from fractalpus.native_cutover.binary_hotswap_guard import (
    ERROR_SHARING_VIOLATION,
    HotSwapResult,
    atomic_hotswap_binary,
    compute_file_sha384,
)
from fractalpus.native_cutover.installer import replace_file_rename_aside


def _sha384_bytes(payload: bytes) -> str:
    return hashlib.sha384(payload).hexdigest()


def test_valid_candidate_swaps_atomically_and_preserves_backup(tmp_path: Path) -> None:
    target = tmp_path / "fractalpus-native.exe"
    candidate = tmp_path / "candidate.bin"
    old_bytes = b"old-binary-v1"
    new_bytes = b"new-binary-v2" * 100
    target.write_bytes(old_bytes)
    candidate.write_bytes(new_bytes)
    expected = compute_file_sha384(candidate)

    result = atomic_hotswap_binary(target, candidate, expected)

    assert isinstance(result, HotSwapResult)
    assert result.ok is True
    assert result.error_code is None
    assert result.rolled_back is False
    assert result.sha384 == _sha384_bytes(new_bytes)
    assert result.backup_path is not None
    assert target.read_bytes() == new_bytes
    assert not candidate.exists()

    backup = Path(result.backup_path)
    assert backup.is_file()
    assert ".old." in backup.name
    assert backup.read_bytes() == old_bytes

    payload = result.to_dict()
    required_keys = {
        "ok",
        "error_code",
        "backup_path",
        "rolled_back",
        "sha384",
        "detail",
        "target_path",
        "candidate_path",
    }
    assert required_keys <= payload.keys()
    assert payload["ok"] is True
    assert payload["error_code"] is None
    assert payload["backup_path"] == result.backup_path
    assert payload["rolled_back"] is False
    assert payload["sha384"] == expected
    assert payload["target_path"] == str(target)
    assert payload["candidate_path"] == str(candidate)


def test_tampered_candidate_fails_closed_without_touching_target(tmp_path: Path) -> None:
    target = tmp_path / "fractalpus-native.exe"
    candidate = tmp_path / "candidate.bin"
    old_bytes = b"original-good-binary"
    good_bytes = b"expected-new-binary"
    tampered_bytes = b"expected-new-binarz"  # 1-byte tamper
    target.write_bytes(old_bytes)
    candidate.write_bytes(tampered_bytes)

    result = atomic_hotswap_binary(target, candidate, _sha384_bytes(good_bytes))

    assert result.ok is False
    assert result.error_code == "SHA384_MISMATCH"
    assert result.rolled_back is False
    assert result.backup_path is None
    assert result.sha384 == _sha384_bytes(tampered_bytes)
    assert target.read_bytes() == old_bytes
    assert candidate.read_bytes() == tampered_bytes
    assert not list(tmp_path.glob("*.old.*"))


@pytest.mark.parametrize("bad_expected", ["", "   ", "\t\n"])
def test_empty_or_whitespace_expected_sha384_fails_closed(
    tmp_path: Path, bad_expected: str
) -> None:
    target = tmp_path / "fractalpus-native.exe"
    candidate = tmp_path / "candidate.bin"
    target.write_bytes(b"old")
    candidate.write_bytes(b"new")

    result = atomic_hotswap_binary(target, candidate, bad_expected)

    assert result.ok is False
    assert result.error_code == "INVALID_EXPECTED_SHA384"
    assert result.rolled_back is False
    assert result.backup_path is None
    assert result.sha384 == ""
    assert target.read_bytes() == b"old"


def test_missing_candidate_fails_closed(tmp_path: Path) -> None:
    target = tmp_path / "fractalpus-native.exe"
    missing = tmp_path / "does-not-exist.bin"
    target.write_bytes(b"old")

    result = atomic_hotswap_binary(target, missing, _sha384_bytes(b"anything"))

    assert result.ok is False
    assert result.error_code == "CANDIDATE_UNREADABLE"
    assert result.rolled_back is False
    assert result.backup_path is None
    assert result.sha384 == ""
    assert target.read_bytes() == b"old"


def test_canary_false_triggers_instant_rollback(tmp_path: Path) -> None:
    target = tmp_path / "fractalpus-native.exe"
    candidate = tmp_path / "candidate.bin"
    old_bytes = b"stable-v1"
    new_bytes = b"broken-v2"
    target.write_bytes(old_bytes)
    candidate.write_bytes(new_bytes)
    seen: list[bytes] = []

    def _canary(path: Path) -> bool:
        seen.append(path.read_bytes())
        return False

    result = atomic_hotswap_binary(target, candidate, _sha384_bytes(new_bytes), canary_fn=_canary)

    assert seen == [new_bytes]
    assert result.ok is False
    assert result.error_code == "CANARY_FAILED"
    assert result.rolled_back is True
    assert target.read_bytes() == old_bytes


def test_canary_exception_triggers_instant_rollback(tmp_path: Path) -> None:
    target = tmp_path / "fractalpus-native.exe"
    candidate = tmp_path / "candidate.bin"
    old_bytes = b"stable-v1"
    new_bytes = b"crashing-v2"
    target.write_bytes(old_bytes)
    candidate.write_bytes(new_bytes)

    def _canary(_path: Path) -> bool:
        raise RuntimeError("boom")

    result = atomic_hotswap_binary(target, candidate, _sha384_bytes(new_bytes), canary_fn=_canary)

    assert result.ok is False
    assert result.error_code == "CANARY_EXCEPTION"
    assert result.rolled_back is True
    assert "boom" in result.detail
    assert target.read_bytes() == old_bytes


@pytest.mark.parametrize("canary_return", [True, None])
def test_canary_true_or_none_keeps_promoted_binary(
    tmp_path: Path, canary_return: bool | None
) -> None:
    target = tmp_path / "fractalpus-native.exe"
    candidate = tmp_path / "candidate.bin"
    new_bytes = b"healthy-v2"
    target.write_bytes(b"stable-v1")
    candidate.write_bytes(new_bytes)

    def _canary(path: Path) -> bool | None:
        assert path == target
        return canary_return

    result = atomic_hotswap_binary(target, candidate, _sha384_bytes(new_bytes), canary_fn=_canary)

    assert result.ok is True
    assert result.error_code is None
    assert result.rolled_back is False
    assert target.read_bytes() == new_bytes


def test_simulated_winerror_32_during_promotion_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "fractalpus-native.exe"
    candidate = tmp_path / "candidate.bin"
    old_bytes = b"stable-v1"
    new_bytes = b"candidate-v2"
    target.write_bytes(old_bytes)
    candidate.write_bytes(new_bytes)

    real_replace = os.replace

    def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src) == candidate and Path(dst) == target:
            err = PermissionError(errno.EACCES, "sharing violation")
            err.winerror = ERROR_SHARING_VIOLATION  # type: ignore[attr-defined]
            raise err
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_replace)

    result = atomic_hotswap_binary(target, candidate, _sha384_bytes(new_bytes))

    assert result.ok is False
    assert result.error_code == "FILE_LOCK_ERROR"
    assert result.rolled_back is True
    assert target.read_bytes() == old_bytes


def test_simulated_exdev_during_promotion_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "fractalpus-native.exe"
    candidate = tmp_path / "candidate.bin"
    old_bytes = b"stable-v1"
    new_bytes = b"candidate-v2"
    target.write_bytes(old_bytes)
    candidate.write_bytes(new_bytes)

    real_replace = os.replace

    def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src) == candidate and Path(dst) == target:
            raise OSError(errno.EXDEV, "cross-device link")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_replace)

    result = atomic_hotswap_binary(target, candidate, _sha384_bytes(new_bytes))

    assert result.ok is False
    assert result.error_code == "PROMOTE_FAILED"
    assert result.rolled_back is True
    assert target.read_bytes() == old_bytes


def test_replace_file_rename_aside_delegates_when_expected_sha384_provided(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src.bin"
    dest = tmp_path / "dest.bin"
    old_bytes = b"dest-v1"
    new_bytes = b"src-v2"
    dest.write_bytes(old_bytes)
    src.write_bytes(new_bytes)

    bad_res = replace_file_rename_aside(
        src,
        dest,
        expected_sha384=_sha384_bytes(b"wrong-content"),
    )
    assert bad_res["ok"] is False
    assert bad_res["method"] == "sha384_hotswap"
    assert bad_res["error_code"] == "SHA384_MISMATCH"
    assert bad_res["rolled_back"] is False
    assert dest.read_bytes() == old_bytes
    assert not list(tmp_path.glob(".tmp.*"))

    good_res = replace_file_rename_aside(
        src,
        dest,
        expected_sha384=_sha384_bytes(new_bytes),
        canary_fn=lambda p: p.read_bytes() == new_bytes,
    )
    assert good_res["ok"] is True
    assert good_res["method"] == "sha384_hotswap"
    assert good_res["error_code"] is None
    assert good_res["rolled_back"] is False
    assert good_res["sha384"] == _sha384_bytes(new_bytes)
    assert good_res["aside_path"] is not None
    assert Path(good_res["aside_path"]).read_bytes() == old_bytes
    assert dest.read_bytes() == new_bytes


def test_fresh_install_succeeds_without_backup(tmp_path: Path) -> None:
    target = tmp_path / "new-native.exe"
    candidate = tmp_path / "candidate.bin"
    payload = b"fresh-install-binary"
    candidate.write_bytes(payload)

    result = atomic_hotswap_binary(target, candidate, _sha384_bytes(payload))

    assert result.ok is True
    assert result.error_code is None
    assert result.backup_path is None
    assert result.rolled_back is False
    assert result.sha384 == _sha384_bytes(payload)
    assert target.read_bytes() == payload
    assert not candidate.exists()


def test_fresh_install_canary_failure_removes_target(tmp_path: Path) -> None:
    target = tmp_path / "new-native.exe"
    candidate = tmp_path / "candidate.bin"
    payload = b"fresh-broken-binary"
    candidate.write_bytes(payload)

    result = atomic_hotswap_binary(
        target,
        candidate,
        _sha384_bytes(payload),
        canary_fn=lambda _p: False,
    )

    assert result.ok is False
    assert result.error_code == "CANARY_FAILED"
    assert result.backup_path is None
    assert result.rolled_back is False
    assert not target.exists()
