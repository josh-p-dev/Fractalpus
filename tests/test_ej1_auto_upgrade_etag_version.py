"""Unit tests for EJ-1 #8772: zero-race ETag, on-disk version, and SHA256SUMS.txt verification."""

from __future__ import annotations

import importlib.metadata
import io
import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Self

import pytest

import fractalpus
from fractalpus.upgrade_cells import downstream_auto_upgrade as dau

_SAMPLE_SHA256 = "a" * 64
_WHEEL_NAME = "fractalpus-2.0.0-py3-none-any.whl"
_WHEEL_URL = f"https://example.invalid/releases/download/v2.0.0/{_WHEEL_NAME}"
_SUMS_URL = "https://example.invalid/releases/download/v2.0.0/SHA256SUMS.txt"


class _FakeHTTPResponse(io.BytesIO):
    """Minimal context-manager HTTP response stub backed by ``io.BytesIO``."""

    def __init__(
        self,
        body: bytes,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(body)
        self.status = status
        self.headers = headers or {}

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _write_enabled_config(path: Path, *, interval_minutes: int = 15) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "auto_upgrade": {
                    "enabled": True,
                    "channel": "latest",
                    "check_interval_minutes": interval_minutes,
                    "allow_major": True,
                    "verify_canary": True,
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_plugin_json(fake_home: Path, version: str) -> Path:
    plugin_json = fake_home / ".gemini" / "config" / "plugins" / "fractalpus" / "plugin.json"
    plugin_json.parent.mkdir(parents=True, exist_ok=True)
    plugin_json.write_text(json.dumps({"version": version}), encoding="utf-8")
    return plugin_json


def _make_release_payload(*, wheel_digest: str | None = None, include_sums: bool = True) -> dict[str, Any]:
    wheel_asset: dict[str, Any] = {
        "name": _WHEEL_NAME,
        "browser_download_url": _WHEEL_URL,
    }
    if wheel_digest is not None:
        wheel_asset["digest"] = wheel_digest
    assets = [wheel_asset]
    if include_sums:
        assets.append(
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": _SUMS_URL,
            }
        )
    return {
        "tag_name": "v2.0.0",
        "assets": assets,
    }


def test_get_installed_version_prefers_higher_on_disk_plugin_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    _write_plugin_json(fake_home, "2.0.0")
    monkeypatch.setattr(fractalpus, "__version__", "1.0.0")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.0.0")

    assert dau.get_installed_version() == "2.0.0"


def test_get_installed_version_prefers_higher_importlib_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(fractalpus, "__version__", "1.0.0")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "v1.5.0")

    assert dau.get_installed_version() == "1.5.0"


def test_get_installed_version_prefers_higher_in_memory_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    _write_plugin_json(fake_home, "1.2.0")
    monkeypatch.setattr(fractalpus, "__version__", "3.0.0")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.1.0")

    assert dau.get_installed_version() == "3.0.0"


@pytest.mark.parametrize(
    "prev_extra",
    [
        {"wheel_sha256_verified": False},
        {"skipped_reason": "wheel_sha256_unverified"},
    ],
)
def test_run_downstream_auto_upgrade_clears_poisoned_prev_etag(
    tmp_path: Path,
    prev_extra: dict[str, Any],
) -> None:
    repo = tmp_path / "downstream_repo"
    repo.mkdir()
    state_dir = tmp_path / "state"
    cfg_path = _write_enabled_config(tmp_path / "config.json")
    cur_now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    state_path = dau.resolve_state_path(repo, state_dir=state_dir)
    dau.write_state(
        state_path,
        {
            "etag": '"stale-unverified-etag"',
            "next_check_utc": dau._format_utc(cur_now - timedelta(minutes=1)),
            **prev_extra,
        },
    )

    seen_etags: list[str] = []

    def fake_fetch(*, github_repo: str = "", etag: str = "") -> dict[str, Any]:
        del github_repo
        seen_etags.append(etag)
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": "v2.0.0",
            "version": "2.0.0",
            "etag": '"fresh-etag"',
            "wheel_sha256_verified": False,
            "wheel_sha256": "",
        }

    receipt = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=cfg_path,
        state_dir=state_dir,
        installed_version="1.0.0",
        fetch_fn=fake_fetch,
        now=cur_now,
    )

    assert seen_etags == [""]
    assert receipt["status"] == "blocked"
    assert receipt["skipped_reason"] == "wheel_sha256_unverified"


def test_run_downstream_auto_upgrade_unverified_mid_publish_clears_etag_and_backs_off(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "downstream_repo"
    repo.mkdir()
    state_dir = tmp_path / "state"
    cfg_path = _write_enabled_config(tmp_path / "config.json", interval_minutes=15)
    cur_now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    def fake_fetch(*, github_repo: str = "", etag: str = "") -> dict[str, Any]:
        del github_repo, etag
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": "v2.0.0",
            "version": "2.0.0",
            "etag": '"mid-publish-etag"',
            "wheel_sha256_verified": False,
            "wheel_sha256": "",
        }

    receipt = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=cfg_path,
        state_dir=state_dir,
        installed_version="1.0.0",
        fetch_fn=fake_fetch,
        now=cur_now,
    )

    saved = dau.read_state(dau.resolve_state_path(repo, state_dir=state_dir))
    next_check = dau._parse_utc(saved.get("next_check_utc"))
    assert receipt["status"] == "blocked"
    assert saved["status"] == "blocked"
    assert saved["skipped_reason"] == "wheel_sha256_unverified"
    assert saved["etag"] == ""
    assert receipt["etag"] == ""
    assert next_check is not None
    assert next_check <= cur_now + timedelta(seconds=60)


def test_run_downstream_auto_upgrade_retries_without_etag_and_upgrades_once_verified(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "downstream_repo"
    repo.mkdir()
    state_dir = tmp_path / "state"
    cfg_path = _write_enabled_config(tmp_path / "config.json", interval_minutes=15)
    t0 = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    seen_etags: list[str] = []
    runner_calls: list[str] = []
    attempt = {"n": 0}

    def fake_fetch(*, github_repo: str = "", etag: str = "") -> dict[str, Any]:
        del github_repo
        seen_etags.append(etag)
        attempt["n"] += 1
        if attempt["n"] == 1:
            return {
                "ok": True,
                "status": 200,
                "not_modified": False,
                "tag": "v2.0.0",
                "version": "2.0.0",
                "etag": '"mid-publish-etag"',
                "wheel_sha256_verified": False,
                "wheel_sha256": "",
            }
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": "v2.0.0",
            "version": "2.0.0",
            "etag": '"verified-etag"',
            "wheel_sha256_verified": True,
            "wheel_sha256": _SAMPLE_SHA256,
        }

    def fake_runner(target_ref: str, repo_root: Path | None = None) -> dict[str, Any]:
        del repo_root
        runner_calls.append(target_ref)
        return {
            "ok": True,
            "changed": True,
            "installed_version": "2.0.0",
            "canary_ok": True,
            "wheel_sha256": _SAMPLE_SHA256,
            "wheel_sha256_verified": True,
        }

    first = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=cfg_path,
        state_dir=state_dir,
        installed_version="1.0.0",
        fetch_fn=fake_fetch,
        upgrade_runner=fake_runner,
        now=t0,
    )
    assert first["status"] == "blocked"
    assert runner_calls == []

    second = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=cfg_path,
        state_dir=state_dir,
        installed_version="1.0.0",
        fetch_fn=fake_fetch,
        upgrade_runner=fake_runner,
        now=t0 + timedelta(seconds=61),
    )

    assert seen_etags == ["", ""]
    assert runner_calls == ["v2.0.0"]
    assert second["status"] == "upgraded"
    assert second["wheel_sha256_verified"] is True
    assert second["wheel_sha256"] == _SAMPLE_SHA256


def test_fetch_latest_github_release_fetches_and_parses_sha256sums_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release_body = json.dumps(_make_release_payload()).encode("utf-8")
    manifest_body = f"{_SAMPLE_SHA256}  {_WHEEL_NAME}\n".encode()

    def fake_urlopen(req: urllib.request.Request, timeout: float = 10.0) -> _FakeHTTPResponse:
        del timeout
        url = req.full_url
        if url.endswith("/releases/latest"):
            return _FakeHTTPResponse(release_body, headers={"ETag": '"rel-v2"'})
        if url == _SUMS_URL:
            return _FakeHTTPResponse(manifest_body)
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = dau.fetch_latest_github_release(github_repo="owner/repo")

    assert result["ok"] is True
    assert result["wheel_sha256"] == _SAMPLE_SHA256
    assert result["wheel_sha256_verified"] is True
    assert result["etag"] == '"rel-v2"'


@pytest.mark.parametrize(
    "manifest_mode",
    [
        "malformed",
        "missing_wheel",
        "http_error",
    ],
)
def test_fetch_latest_github_release_fails_closed_on_bad_sha256sums_manifest(
    monkeypatch: pytest.MonkeyPatch,
    manifest_mode: str,
) -> None:
    release_body = json.dumps(_make_release_payload()).encode("utf-8")

    def fake_urlopen(req: urllib.request.Request, timeout: float = 10.0) -> _FakeHTTPResponse:
        del timeout
        url = req.full_url
        if url.endswith("/releases/latest"):
            return _FakeHTTPResponse(release_body, headers={"ETag": '"rel-v2"'})
        if url == _SUMS_URL:
            if manifest_mode == "malformed":
                return _FakeHTTPResponse(b"not-a-valid-sha256sums-entry\n")
            if manifest_mode == "missing_wheel":
                other = "b" * 64
                return _FakeHTTPResponse(f"{other}  other-1.0.0-py3-none-any.whl\n".encode())
            raise urllib.error.HTTPError(
                url=url,
                code=404,
                msg="Not Found",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(b""),
            )
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = dau.fetch_latest_github_release(github_repo="owner/repo")

    assert result["wheel_sha256"] == ""
    assert result["wheel_sha256_verified"] is False
    assert result["etag"] == ""
