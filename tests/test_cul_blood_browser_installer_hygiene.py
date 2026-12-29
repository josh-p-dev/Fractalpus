"""Hygiene and fail-closed tests for ``fractalpus.ghost_hands.blood_browser_installer``."""

from __future__ import annotations

import gzip
from pathlib import Path
import re
import sys

import pytest

from fractalpus.ghost_hands import blood_browser_installer as bbi
from fractalpus.ghost_hands.binary_installer import ChecksumVerificationError

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ASSET_NAME = bbi.BLOOD_BROWSER_ASSET_NAMES["linux-x64"]


def _clear_fallback_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "FRACTALPUS_OPS_ROOT",
        "FRACTALPUS_OPS_DIR",
        "FRACTALPUS_BLOOD_BROWSER_LINUX_GZ",
        "LOCALAPPDATA",
        "XDG_CACHE_HOME",
    ):
        monkeypatch.delenv(var, raising=False)


def test_no_hardcoded_ops_path_and_legacy_constant_removed() -> None:
    src = Path(bbi.__file__).read_text(encoding="utf-8")
    assert "D:/Fractalpus-ops" not in src
    assert "D:\\Fractalpus-ops" not in src
    assert not hasattr(bbi, "_DEFAULT_LINUX_GZ_FALLBACK")


def test_resolve_fallback_ops_env_precedence_and_whitespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_fallback_env(monkeypatch)
    monkeypatch.setenv("FRACTALPUS_OPS_ROOT", "/custom/ops-root")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", "/custom/ops-dir")
    assert bbi._resolve_default_linux_gz_fallback() == (
        Path("/custom/ops-root") / "research" / "blood_browser" / "l2_b" / "dist_linux" / _ASSET_NAME
    )

    monkeypatch.setenv("FRACTALPUS_OPS_ROOT", "   ")
    assert bbi._resolve_default_linux_gz_fallback() == (
        Path("/custom/ops-dir") / "research" / "blood_browser" / "l2_b" / "dist_linux" / _ASSET_NAME
    )

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", "\t  ")
    monkeypatch.setattr(sys, "platform", "win32")
    assert bbi._resolve_default_linux_gz_fallback() is None


def test_resolve_fallback_windows_localappdata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_fallback_env(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert bbi._resolve_default_linux_gz_fallback() is None

    candidate = tmp_path / "fractalpus" / "cache" / "blood-browser" / _ASSET_NAME
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"placeholder")
    assert bbi._resolve_default_linux_gz_fallback() == candidate


def test_resolve_fallback_posix_xdg_and_home_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_fallback_env(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")

    xdg_dir = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_dir))
    assert bbi._resolve_default_linux_gz_fallback() is None
    xdg_candidate = xdg_dir / "fractalpus" / "blood-browser" / _ASSET_NAME
    xdg_candidate.parent.mkdir(parents=True)
    xdg_candidate.write_bytes(b"xdg")
    assert bbi._resolve_default_linux_gz_fallback() == xdg_candidate

    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    assert bbi._resolve_default_linux_gz_fallback() is None
    home_candidate = fake_home / ".cache" / "fractalpus" / "blood-browser" / _ASSET_NAME
    home_candidate.parent.mkdir(parents=True)
    home_candidate.write_bytes(b"home")
    assert bbi._resolve_default_linux_gz_fallback() == home_candidate


def test_prepare_docker_binary_handles_none_fallback_and_rejects_tampered_gz(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_fallback_env(monkeypatch)
    install_dir = tmp_path / "install"
    install_dir.mkdir()
    empty_xdg = tmp_path / "empty_xdg"
    empty_home = tmp_path / "empty_home"
    monkeypatch.setenv("XDG_CACHE_HOME", str(empty_xdg))
    monkeypatch.setattr(Path, "home", lambda: empty_home)
    monkeypatch.setattr(bbi, "default_install_dir", lambda: install_dir)

    assert bbi._prepare_linux_x64_binary_for_docker() == (None, "docker_linux_binary_not_found")

    tampered = tmp_path / _ASSET_NAME
    with gzip.open(tampered, "wb") as handle:
        handle.write(b"not-the-pinned-binary")
    monkeypatch.setenv("FRACTALPUS_BLOOD_BROWSER_LINUX_GZ", str(tampered))
    assert bbi._prepare_linux_x64_binary_for_docker() == (None, "docker_gz_sha256_mismatch")


def test_pinned_sha256_digests_valid_and_installer_fail_closed(
    tmp_path: Path,
) -> None:
    for key, digest in bbi.BLOOD_BROWSER_PINNED_SHA256.items():
        assert _HEX64_RE.fullmatch(digest) is not None, f"invalid digest for {key}"

    bad_payload = gzip.compress(b"tampered")
    sums_text = (
        f"{'0' * 64}  {_ASSET_NAME}\n"
    ).encode("utf-8")

    def fake_fetch(url: str, timeout: float = 30.0) -> bytes:
        del timeout
        if url.endswith("SHA256SUMS"):
            return sums_text
        return bad_payload

    with pytest.raises(ChecksumVerificationError):
        bbi.install_blood_browser_binary(
            platform_key="linux-x64",
            target_dir=tmp_path / "install",
            fetcher=fake_fetch,
        )
