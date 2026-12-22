"""Tests for Wave 27-C: Helium default model tiers, hydrogen ban, and verified wheel upgrade."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli as cli  # noqa: E402


def _make_args(
    repo_dir: Path,
    *,
    ref: str = "v2.0.1",
    dry_run: bool = False,
    json_out: bool = True,
    force: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        repo=str(repo_dir),
        ref=ref,
        dry_run=dry_run,
        auto_upgrade=False,
        all_repos=False,
        json=json_out,
        mode="auto",
        force=force,
        migrate_legacy=False,
    )


class _FakeHTTPResponse:
    """Minimal context-manager response object for mocking urllib.request.urlopen."""

    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


def _release_payload(
    *,
    whl_name: str = "fractalpus-2.0.1-py3-none-any.whl",
    whl_url: str = "https://example.invalid/downloads/fractalpus-2.0.1-py3-none-any.whl",
    sums_name: str = "SHA256SUMS.txt",
    sums_url: str = "https://example.invalid/downloads/SHA256SUMS.txt",
    include_wheel: bool = True,
    include_sums: bool = True,
) -> bytes:
    assets: list[dict[str, str]] = []
    if include_wheel:
        assets.append({"name": whl_name, "browser_download_url": whl_url})
    if include_sums:
        assets.append({"name": sums_name, "browser_download_url": sums_url})
    return json.dumps({"tag_name": "v2.0.1", "assets": assets}).encode("utf-8")


def _patch_upgrade_helpers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    commit_sha: str = "a" * 40,
    pip_calls: list[str] | None = None,
    pip_ok: bool = True,
) -> None:
    monkeypatch.setattr(
        cli,
        "_resolve_github_ref",
        lambda repo_slug, ref: {"ok": True, "commit_sha": commit_sha},
    )

    def _fake_pip(package_spec: str, force_reinstall: bool = False) -> tuple[bool, str]:
        if pip_calls is not None:
            pip_calls.append(package_spec)
        return pip_ok, "installed ok" if pip_ok else "pip failed"

    monkeypatch.setattr(cli, "_pip_install_from_github", _fake_pip)
    monkeypatch.setattr(
        cli,
        "_refresh_plugin_install",
        lambda **kwargs: {"status": "skipped", "reason": "mocked"},
    )
    monkeypatch.setattr(
        cli,
        "_run_doctor_subprocess",
        lambda **kwargs: {"ok": True, "checks": []},
    )


def test_hydrogen_in_banned_models_universal_substrings() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    universal = cfg["banned_models"]["universal_substrings"]
    assert "hydrogen" in universal


def test_default_model_tiers_helium() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    models = cfg["models"]
    assert models["l0"] == "gemini-4-neon-high"
    assert models["l1"] == "gemini-helium-high"
    assert models["l2"] == "gemini-helium-medium"
    assert models["l3"] == "gemini-helium-medium"
    assert models["l3_subagent"] == "gemini-helium-low"
    assert models["worker"] == "gemini-helium-low"
    assert models["subagent"] == "gemini-helium-low"


def test_verified_release_wheel_upgrade_succeeds_and_cleans_temp_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    whl_name = "fractalpus-2.0.1-py3-none-any.whl"
    whl_bytes = b"fake-wheel-contents-for-sha256-verification"
    whl_sha = hashlib.sha256(whl_bytes).hexdigest()
    sums_text = f"{whl_sha}  {whl_name}\n".encode("utf-8")
    release_json = _release_payload(whl_name=whl_name)

    def _fake_urlopen(req: Any, timeout: int = 30) -> _FakeHTTPResponse:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "/releases/tags/" in url:
            return _FakeHTTPResponse(release_json)
        if url.endswith(whl_name):
            return _FakeHTTPResponse(whl_bytes)
        if url.endswith("SHA256SUMS.txt"):
            return _FakeHTTPResponse(sums_text)
        raise AssertionError(f"unexpected URL: {url}")

    pip_calls: list[str] = []
    _patch_upgrade_helpers(monkeypatch, pip_calls=pip_calls)
    monkeypatch.setattr(cli.urllib.request, "urlopen", _fake_urlopen)

    rc = cli._cmd_upgrade_from_github(_make_args(repo_dir, ref="v2.0.1"), plugins_dir=plugins_dir)
    out = capsys.readouterr().out
    payload = json.loads(out)

    assert rc == 0
    assert len(pip_calls) == 1
    installed_spec = pip_calls[0]
    assert installed_spec.endswith(".whl")
    assert "git+https" not in installed_spec
    assert payload["wheel_sha256_verified"] is True
    assert payload["install_source"] == "release_wheel"

    # Temporary directory holding the downloaded wheel must be removed after pip finishes.
    installed_path = Path(installed_spec)
    assert not installed_path.exists()
    assert not installed_path.parent.exists()


def test_tampered_wheel_sha256_mismatch_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    whl_name = "fractalpus-2.0.1-py3-none-any.whl"
    tampered_bytes = b"tampered-wheel-bytes"
    expected_sha = "0" * 64
    sums_text = f"{expected_sha}  {whl_name}\n".encode("utf-8")
    release_json = _release_payload(whl_name=whl_name)

    def _fake_urlopen(req: Any, timeout: int = 30) -> _FakeHTTPResponse:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "/releases/tags/" in url:
            return _FakeHTTPResponse(release_json)
        if url.endswith(whl_name):
            return _FakeHTTPResponse(tampered_bytes)
        if url.endswith("SHA256SUMS.txt"):
            return _FakeHTTPResponse(sums_text)
        raise AssertionError(f"unexpected URL: {url}")

    pip_calls: list[str] = []
    _patch_upgrade_helpers(monkeypatch, pip_calls=pip_calls)
    monkeypatch.setattr(cli.urllib.request, "urlopen", _fake_urlopen)

    rc = cli._cmd_upgrade_from_github(_make_args(repo_dir, ref="v2.0.1"), plugins_dir=plugins_dir)
    out = capsys.readouterr().out
    payload = json.loads(out)

    assert rc == 1
    assert payload["status"] == "error"
    assert payload["wheel_sha256_verified"] is False
    assert payload["install_source"] == "release_wheel"
    assert pip_calls == []


@pytest.mark.parametrize(
    "case",
    ["missing_wheel", "missing_sums", "http_404", "network_error"],
)
def test_fallback_to_git_https_on_release_lookup_failures(
    case: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    def _fake_urlopen(req: Any, timeout: int = 30) -> _FakeHTTPResponse:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if case == "missing_wheel":
            return _FakeHTTPResponse(_release_payload(include_wheel=False, include_sums=True))
        if case == "missing_sums":
            return _FakeHTTPResponse(_release_payload(include_wheel=True, include_sums=False))
        if case == "http_404":
            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
        if case == "network_error":
            raise urllib.error.URLError("connection refused")
        raise AssertionError(case)

    pip_calls: list[str] = []
    _patch_upgrade_helpers(monkeypatch, pip_calls=pip_calls)
    monkeypatch.setattr(cli.urllib.request, "urlopen", _fake_urlopen)

    rc = cli._cmd_upgrade_from_github(_make_args(repo_dir, ref="v2.0.1"), plugins_dir=plugins_dir)
    out = capsys.readouterr().out
    payload = json.loads(out)

    expected_spec = f"fractalpus @ git+https://github.com/{cli._DEFAULT_GITHUB_REPO}.git@v2.0.1"
    assert rc == 0
    assert pip_calls == [expected_spec]
    assert payload["wheel_sha256_verified"] is False
    assert payload["install_source"] == "git+https"


@pytest.mark.parametrize("ref", ["main", "b" * 40])
def test_fallback_to_git_https_on_non_tag_ref(
    ref: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    def _fail_urlopen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"urlopen should not be called for non-tag ref {ref!r}")

    pip_calls: list[str] = []
    _patch_upgrade_helpers(monkeypatch, pip_calls=pip_calls)
    monkeypatch.setattr(cli.urllib.request, "urlopen", _fail_urlopen)

    rc = cli._cmd_upgrade_from_github(_make_args(repo_dir, ref=ref), plugins_dir=plugins_dir)
    out = capsys.readouterr().out
    payload = json.loads(out)

    expected_spec = f"fractalpus @ git+https://github.com/{cli._DEFAULT_GITHUB_REPO}.git@{ref}"
    assert rc == 0
    assert pip_calls == [expected_spec]
    assert payload["wheel_sha256_verified"] is False
    assert payload["install_source"] == "git+https"


def test_dry_run_includes_package_spec_wheel_verified_and_install_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    _patch_upgrade_helpers(monkeypatch)
    monkeypatch.setattr(
        cli.urllib.request,
        "urlopen",
        lambda *args, **kwargs: _FakeHTTPResponse(_release_payload(include_wheel=False)),
    )

    rc = cli._cmd_upgrade_from_github(
        _make_args(repo_dir, ref="main", dry_run=True),
        plugins_dir=plugins_dir,
    )
    out = capsys.readouterr().out
    payload = json.loads(out)

    assert rc == 0
    assert "package_spec" in payload
    assert "wheel_sha256_verified" in payload
    assert "install_source" in payload
    assert payload["wheel_sha256_verified"] is False
    assert payload["install_source"] == "git+https"


def test_upgrade_from_github_runs_doctor_in_subprocess_not_in_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    orig_run_doctor_subprocess = cli._run_doctor_subprocess
    _patch_upgrade_helpers(monkeypatch)
    monkeypatch.setattr(cli, "_run_doctor_subprocess", orig_run_doctor_subprocess)
    monkeypatch.setattr(
        cli.urllib.request,
        "urlopen",
        lambda *args, **kwargs: _FakeHTTPResponse(_release_payload(include_wheel=False)),
    )

    def _fail_in_process(**kwargs: Any) -> dict[str, Any]:
        raise AssertionError("_run_doctor_checks must not be called in-process after upgrade")

    subprocess_calls: list[list[str]] = []

    def _fake_subprocess_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        subprocess_calls.append(list(cmd))
        return type(
            "_Proc",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    {
                        "ok": True,
                        "checks": [
                            {"name": "wheel_plugin_parity", "status": "PASS", "detail": "ok"}
                        ],
                    }
                ),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(cli, "_run_doctor_checks", _fail_in_process)
    monkeypatch.setattr(cli.subprocess, "run", _fake_subprocess_run)

    rc = cli._cmd_upgrade_from_github(_make_args(repo_dir, ref="main"), plugins_dir=plugins_dir)
    out = capsys.readouterr().out
    payload = json.loads(out)

    assert rc == 0
    assert payload["doctor"]["ok"] is True
    assert payload["doctor"]["checks"][0]["name"] == "wheel_plugin_parity"
    assert len(subprocess_calls) == 1
    cmd = subprocess_calls[0]
    assert "doctor" in cmd
    assert "--repo" in cmd and str(repo_dir) in cmd
    assert "--plugins-dir" in cmd and str(plugins_dir) in cmd
    assert "--json" in cmd


def test_run_doctor_subprocess_non_json_and_error_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: type("_Proc", (), {"returncode": 1, "stdout": "not-json{", "stderr": ""})(),
    )
    res_bad = cli._run_doctor_subprocess(repo_dir, plugins_dir)
    assert res_bad["ok"] is False
    assert res_bad["checks"][0]["name"] == "doctor_subprocess"
    assert res_bad["checks"][0]["status"] == "fail"
    assert "invalid JSON" in res_bad["checks"][0]["detail"]

    def _raise_os(*args: Any, **kwargs: Any) -> Any:
        raise OSError("spawn failed")

    monkeypatch.setattr(cli.subprocess, "run", _raise_os)
    res_err = cli._run_doctor_subprocess(repo_dir, plugins_dir)
    assert res_err["ok"] is False
    assert res_err["checks"][0]["name"] == "doctor_subprocess"
    assert res_err["checks"][0]["status"] == "fail"
    assert "spawn failed" in res_err["checks"][0]["detail"]
