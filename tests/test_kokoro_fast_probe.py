"""Tests for fast find_spec Kokoro TTS interpreter auto-discovery probe."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.podcast import kokoro_driver


def _make_stub_site(tmp_path: Path, *, modules: tuple[str, ...]) -> Path:
    """Create a temporary site directory with stub modules that raise on import."""
    site_dir = tmp_path / "stub_site"
    site_dir.mkdir(parents=True, exist_ok=True)
    for mod in modules:
        # Raising on import proves find_spec never executes module code or CUDA init.
        (site_dir / f"{mod}.py").write_text(
            f'raise RuntimeError("{mod} must not be imported during fast find_spec probe")\n',
            encoding="utf-8",
        )
    return site_dir


def test_fast_find_spec_probe_succeeds_under_2s_without_importing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub_site = _make_stub_site(tmp_path, modules=("kokoro", "soundfile", "torch"))
    existing = os.environ.get("PYTHONPATH", "")
    new_pypath = f"{stub_site}{os.pathsep}{existing}" if existing else str(stub_site)
    monkeypatch.setenv("PYTHONPATH", new_pypath)
    monkeypatch.setattr(
        kokoro_driver,
        "_candidate_interpreters",
        lambda: [Path(sys.executable)],
    )

    t0 = time.perf_counter()
    runtime = kokoro_driver.discover_kokoro_runtime()
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0, f"Fast find_spec probe took {elapsed:.3f}s (expected <2.0s)"
    assert runtime["available"] is True
    assert runtime["python"] is not None
    assert runtime["candidates_probed"] == 1


@pytest.mark.parametrize("present_modules", [(), ("kokoro",), ("soundfile",)])
def test_fast_find_spec_probe_rejects_missing_packages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    present_modules: tuple[str, ...],
) -> None:
    stub_site = _make_stub_site(tmp_path, modules=present_modules)
    monkeypatch.setenv("PYTHONPATH", str(stub_site))
    monkeypatch.setattr(
        kokoro_driver,
        "_candidate_interpreters",
        lambda: [Path(sys.executable)],
    )

    # Ensure host interpreter doesn't already have kokoro/soundfile installed;
    # if it does, run with isolated stub subprocess check via -I? No, -I ignores PYTHONPATH.
    # Instead, verify _probe_python directly when kokoro/soundfile aren't in sys.executable,
    # or mock find_spec absence if host happens to have both installed.
    info = kokoro_driver._probe_python(Path(sys.executable))
    assert info is not None
    assert info["probe_mode"] == "find_spec"

    # Only assert unavailable if the host python itself doesn't have the missing package(s)
    # in its own site-packages.
    expected_ready = bool(info["kokoro"] and info["soundfile"] and info["torch"])
    runtime = kokoro_driver.discover_kokoro_runtime()
    assert runtime["available"] is expected_ready
    if not expected_ready:
        assert runtime["python"] is None


def test_fast_find_spec_probe_rejects_when_either_spec_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic rejection test independent of host site-packages."""
    for kokoro_ok, sf_ok, torch_ok in (
        (False, False, False),
        (True, False, True),
        (False, True, True),
        (True, True, False),
    ):
        monkeypatch.setattr(
            kokoro_driver,
            "_candidate_interpreters",
            lambda: [Path(sys.executable)],
        )
        monkeypatch.setattr(
            kokoro_driver,
            "_probe_python",
            lambda p, *, timeout_s=None, deep_import=False, _k=kokoro_ok, _s=sf_ok, _t=torch_ok: {
                "python": str(p),
                "kokoro": _k,
                "soundfile": _s,
                "torch": _t,
                "cuda_available": False,
                "gpu_name": None,
                "probe_mode": "find_spec",
            },
        )
        runtime = kokoro_driver.discover_kokoro_runtime()
        assert runtime["available"] is False
        assert runtime["python"] is None
        assert runtime["candidates_probed"] == 1


def test_deep_import_uses_45s_timeout_and_preserves_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append({"cmd": cmd, "timeout": kwargs.get("timeout")})
        payload = {
            "python": cmd[0],
            "kokoro": True,
            "soundfile": True,
            "torch": True,
            "cuda_available": True,
            "gpu_name": "MockGPU",
            "probe_mode": "deep_import" if "import torch" in cmd[2] else "find_spec",
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(kokoro_driver.subprocess, "run", fake_run)
    monkeypatch.setattr(
        kokoro_driver,
        "_candidate_interpreters",
        lambda: [Path(sys.executable)],
    )

    # Default fast probe uses _PROBE_TIMEOUT_S (12.0s) and find_spec script.
    rt_fast = kokoro_driver.discover_kokoro_runtime()
    assert rt_fast["available"] is True
    assert recorded[-1]["timeout"] == kokoro_driver._PROBE_TIMEOUT_S
    assert "find_spec" in recorded[-1]["cmd"][2]

    # deep_import=True uses _DEEP_PROBE_TIMEOUT_S (45.0s) and full import script.
    rt_deep = kokoro_driver.discover_kokoro_runtime(deep_import=True)
    assert rt_deep["available"] is True
    assert rt_deep["cuda_available"] is True
    assert rt_deep["gpu_name"] == "MockGPU"
    assert recorded[-1]["timeout"] == 45.0
    assert "import torch" in recorded[-1]["cmd"][2]

    # Explicit timeout_s override still works for backward compatibility.
    rt_custom = kokoro_driver.discover_kokoro_runtime(timeout_s=7.5, deep_import=True)
    assert rt_custom["available"] is True
    assert recorded[-1]["timeout"] == 7.5
