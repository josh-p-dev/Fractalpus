"""Tests for Kokoro TTS fast find_spec prefilter and validated GPU-aware discovery."""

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


def _write_site(site_dir: Path, files: dict[str, str]) -> Path:
    """Create an isolated Python package directory on disk for real subprocess probes."""
    site_dir.mkdir(parents=True, exist_ok=True)
    for rel_name, content in files.items():
        (site_dir / rel_name).write_text(content, encoding="utf-8")
    return site_dir


def _working_torch_src(*, cuda: bool, gpu_name: str | None = None) -> str:
    gpu_repr = repr(gpu_name) if gpu_name is not None else "None"
    return (
        "class cuda:\n"
        "    @staticmethod\n"
        f"    def is_available():\n        return {cuda!r}\n"
        "    @staticmethod\n"
        f"    def get_device_name(idx=0):\n        return {gpu_repr}\n"
    )


def _install_simulated_interpreters(
    monkeypatch: pytest.MonkeyPatch,
    env_map: dict[Path, Path],
) -> list[dict[str, Any]]:
    """Run real Python subprocesses isolated to per-candidate stub site directories.

    Each candidate path maps to its own site directory via ``PYTHONPATH`` and
    runs ``sys.executable -S`` so host site-packages cannot interfere with the
    real ``find_spec`` / ``import`` probe scripts.
    """
    real_run = subprocess.run
    calls: list[dict[str, Any]] = []
    str_map = {str(cand): site for cand, site in env_map.items()}

    def routed_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cand_key = cmd[0]
        if cand_key not in str_map:
            return real_run(cmd, **kwargs)
        calls.append({"candidate": cand_key, "cmd": list(cmd), "timeout": kwargs.get("timeout")})
        env = dict(os.environ)
        env["PYTHONPATH"] = str(str_map[cand_key])
        proc = real_run([sys.executable, "-S", *cmd[1:]], env=env, **kwargs)
        if proc.returncode == 0 and proc.stdout:
            try:
                payload = json.loads(proc.stdout.strip())
                if isinstance(payload, dict) and "python" in payload:
                    payload["python"] = cand_key
                    return subprocess.CompletedProcess(
                        cmd,
                        proc.returncode,
                        stdout=json.dumps(payload),
                        stderr=proc.stderr,
                    )
            except json.JSONDecodeError:
                pass
        return proc

    monkeypatch.setattr(kokoro_driver.subprocess, "run", routed_run)
    return calls


def test_fast_find_spec_mode_succeeds_under_2s_without_importing_and_marks_cuda_unverified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub_site = _write_site(
        tmp_path / "stub_site",
        {
            f"{mod}.py": f'raise RuntimeError("{mod} must not be imported in find_spec mode")\n'
            for mod in ("kokoro", "soundfile", "torch")
        },
    )
    cand = tmp_path / "env_stub" / "python"
    _install_simulated_interpreters(monkeypatch, {cand: stub_site})

    t0 = time.perf_counter()
    runtime = kokoro_driver.discover_kokoro_runtime(deep_import=False, candidates=[cand])
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0, f"Fast find_spec probe took {elapsed:.3f}s (expected <2.0s)"
    assert runtime["available"] is True
    assert runtime["python"] == str(cand)
    assert runtime["cuda_available"] is None
    assert runtime["cuda_verified"] is False
    assert runtime["gpu_name"] is None
    assert runtime["probe_mode"] == "find_spec"
    assert runtime["candidates_probed"] == 1


def test_default_prefilter_skips_non_kokoro_envs_without_importing_torch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default discovery rejects non-Kokoro envs via find_spec without importing torch."""
    torch_only_site = _write_site(
        tmp_path / "torch_only_site",
        {
            "torch.py": 'raise RuntimeError("torch must not be imported when kokoro is absent")\n',
        },
    )
    cand = tmp_path / "env_torch_only" / "python"
    calls = _install_simulated_interpreters(monkeypatch, {cand: torch_only_site})

    t0 = time.perf_counter()
    runtime = kokoro_driver.discover_kokoro_runtime(candidates=[cand])
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0, f"Prefilter rejection took {elapsed:.3f}s (expected <2.0s)"
    assert runtime["available"] is False
    assert runtime["python"] is None
    assert runtime["candidates_probed"] == 1
    assert len(calls) == 1
    assert "find_spec" in calls[0]["cmd"][2]


@pytest.mark.parametrize("present_modules", [(), ("kokoro",), ("soundfile",), ("kokoro", "torch")])
def test_fast_find_spec_probe_rejects_missing_packages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    present_modules: tuple[str, ...],
) -> None:
    stub_site = _write_site(
        tmp_path / f"partial_{'_'.join(present_modules) or 'empty'}",
        {f"{mod}.py": "VALUE = 1\n" for mod in present_modules},
    )
    cand = tmp_path / "env_partial" / "python"
    _install_simulated_interpreters(monkeypatch, {cand: stub_site})

    info = kokoro_driver._probe_python(cand)
    assert info is not None
    assert info["probe_mode"] == "find_spec"

    runtime = kokoro_driver.discover_kokoro_runtime(candidates=[cand])
    assert runtime["available"] is False
    assert runtime["python"] is None
    assert runtime["candidates_probed"] == 1


def test_fast_mode_preserves_unverified_cuda_when_no_candidate_qualifies() -> None:
    """Fast find_spec mode keeps cuda_available=None and cuda_verified=False even when unavailable."""
    runtime = kokoro_driver.discover_kokoro_runtime(deep_import=False, candidates=[])
    assert runtime["available"] is False
    assert runtime["python"] is None
    assert runtime["cuda_available"] is None
    assert runtime["cuda_verified"] is False
    assert runtime["gpu_name"] is None
    assert runtime["probe_mode"] == "find_spec"
    assert runtime["candidates_probed"] == 0


def test_broken_cuda_device_query_falls_back_to_working_cpu_interpreter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject CUDA interpreter whose get_device_name(0) raises and fall back to working CPU env."""
    broken_cuda_site = _write_site(
        tmp_path / "broken_cuda_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": (
                "class cuda:\n"
                "    @staticmethod\n"
                "    def is_available():\n        return True\n"
                "    @staticmethod\n"
                "    def get_device_name(idx=0):\n"
                '        raise RuntimeError("cuda init failed")\n'
            ),
        },
    )
    cpu_site = _write_site(
        tmp_path / "fallback_cpu_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=False),
        },
    )
    cand_broken_cuda = tmp_path / "env_broken_cuda" / "python"
    cand_cpu = tmp_path / "env_fallback_cpu" / "python"
    _install_simulated_interpreters(
        monkeypatch,
        {cand_broken_cuda: broken_cuda_site, cand_cpu: cpu_site},
    )

    runtime = kokoro_driver.discover_kokoro_runtime(candidates=[cand_broken_cuda, cand_cpu])
    assert runtime["available"] is True
    assert runtime["python"] == str(cand_cpu)
    assert runtime["cuda_available"] is False
    assert runtime["cuda_verified"] is True
    assert runtime["gpu_name"] is None
    assert runtime["candidates_probed"] == 2


def test_missing_kpipeline_export_rejected_and_falls_back_to_working_interpreter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deep validation requires KPipeline export from kokoro, not just an empty module."""
    incomplete_kokoro_site = _write_site(
        tmp_path / "incomplete_kokoro_site",
        {
            "kokoro.py": 'VERSION = "0.0"\n',
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=True, gpu_name="IncompleteKokoroGPU"),
        },
    )
    working_site = _write_site(
        tmp_path / "complete_kokoro_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=False),
        },
    )
    cand_incomplete = tmp_path / "env_incomplete" / "python"
    cand_working = tmp_path / "env_complete" / "python"
    _install_simulated_interpreters(
        monkeypatch,
        {cand_incomplete: incomplete_kokoro_site, cand_working: working_site},
    )

    runtime = kokoro_driver.discover_kokoro_runtime(candidates=[cand_incomplete, cand_working])
    assert runtime["available"] is True
    assert runtime["python"] == str(cand_working)
    assert runtime["cuda_available"] is False
    assert runtime["cuda_verified"] is True
    assert runtime["candidates_probed"] == 2


def test_broken_first_working_second_falls_back_to_working_interpreter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #1 regression: broken installation (specs present, import fails) must not shadow working one."""
    broken_site = _write_site(
        tmp_path / "broken_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": 'raise OSError("libsndfile missing")\n',
            "torch.py": _working_torch_src(cuda=True, gpu_name="BrokenEnvGPU"),
        },
    )
    working_site = _write_site(
        tmp_path / "working_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=False),
        },
    )
    cand_broken = tmp_path / "env_broken" / "python"
    cand_working = tmp_path / "env_working" / "python"
    _install_simulated_interpreters(
        monkeypatch,
        {cand_broken: broken_site, cand_working: working_site},
    )

    runtime = kokoro_driver.discover_kokoro_runtime(candidates=[cand_broken, cand_working])
    assert runtime["available"] is True
    assert runtime["python"] == str(cand_working)
    assert runtime["cuda_available"] is False
    assert runtime["cuda_verified"] is True
    assert runtime["gpu_name"] is None
    assert runtime["probe_mode"] == "deep_import"
    assert runtime["candidates_probed"] == 2


def test_broken_only_interpreter_reports_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #1 regression: when the only spec-matching interpreter fails import, report unavailable."""
    broken_site = _write_site(
        tmp_path / "broken_only_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": 'raise OSError("libsndfile missing")\n',
            "torch.py": _working_torch_src(cuda=False),
        },
    )
    cand_broken = tmp_path / "env_broken_only" / "python"
    _install_simulated_interpreters(monkeypatch, {cand_broken: broken_site})

    runtime = kokoro_driver.discover_kokoro_runtime(candidates=[cand_broken])
    assert runtime["available"] is False
    assert runtime["python"] is None
    assert runtime["candidates_probed"] == 1


def test_cpu_first_gpu_second_prefers_cuda_interpreter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #2 regression: CPU-only first interpreter followed by CUDA second selects the CUDA one."""
    cpu_site = _write_site(
        tmp_path / "cpu_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=False),
        },
    )
    gpu_site = _write_site(
        tmp_path / "gpu_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=True, gpu_name="NVIDIA GeForce RTX 4090"),
        },
    )
    gpu_after_site = _write_site(
        tmp_path / "gpu_after_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=True, gpu_name="ShouldNotBeProbed"),
        },
    )
    cand_cpu = tmp_path / "env_cpu" / "python"
    cand_gpu = tmp_path / "env_gpu" / "python"
    cand_gpu_after = tmp_path / "env_gpu_after" / "python"
    _install_simulated_interpreters(
        monkeypatch,
        {cand_cpu: cpu_site, cand_gpu: gpu_site, cand_gpu_after: gpu_after_site},
    )

    runtime = kokoro_driver.discover_kokoro_runtime(candidates=[cand_cpu, cand_gpu, cand_gpu_after])
    assert runtime["available"] is True
    assert runtime["python"] == str(cand_gpu)
    assert runtime["cuda_available"] is True
    assert runtime["cuda_verified"] is True
    assert runtime["gpu_name"] == "NVIDIA GeForce RTX 4090"
    assert runtime["probe_mode"] == "deep_import"
    # Stops immediately after finding a verified CUDA interpreter.
    assert runtime["candidates_probed"] == 2


def test_gpu_only_interpreter_reports_cuda_and_gpu_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #2 regression: single CUDA interpreter accurately reports cuda_available=True and gpu_name."""
    gpu_site = _write_site(
        tmp_path / "gpu_only_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=True, gpu_name="NVIDIA RTX 5090"),
        },
    )
    cand_gpu = tmp_path / "env_gpu_only" / "python"
    _install_simulated_interpreters(monkeypatch, {cand_gpu: gpu_site})

    runtime = kokoro_driver.discover_kokoro_runtime(candidates=[cand_gpu])
    assert runtime["available"] is True
    assert runtime["python"] == str(cand_gpu)
    assert runtime["cuda_available"] is True
    assert runtime["cuda_verified"] is True
    assert runtime["gpu_name"] == "NVIDIA RTX 5090"
    assert runtime["probe_mode"] == "deep_import"
    assert runtime["candidates_probed"] == 1


def test_run_kokoro_batch_selects_working_gpu_interpreter_over_broken_and_cpu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end check that run_kokoro_batch skips broken/CPU envs and invokes the working GPU python."""
    broken_site = _write_site(
        tmp_path / "batch_broken",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": 'raise OSError("libsndfile missing")\n',
            "torch.py": _working_torch_src(cuda=True, gpu_name="BrokenGPU"),
        },
    )
    cpu_site = _write_site(
        tmp_path / "batch_cpu",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=False),
        },
    )
    gpu_site = _write_site(
        tmp_path / "batch_gpu",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _working_torch_src(cuda=True, gpu_name="BatchGPU"),
        },
    )
    cand_broken = tmp_path / "b_broken" / "python"
    cand_cpu = tmp_path / "b_cpu" / "python"
    cand_gpu = tmp_path / "b_gpu" / "python"
    _install_simulated_interpreters(
        monkeypatch,
        {cand_broken: broken_site, cand_cpu: cpu_site, cand_gpu: gpu_site},
    )

    real_routed = kokoro_driver.subprocess.run
    batch_invocations: list[list[str]] = []

    def intercept_batch(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(cmd) >= 2 and cmd[1].endswith("_kokoro_batch_runner.py"):
            batch_invocations.append(list(cmd))
            manifest = {"schema": "SynthManifestV1", "device": "cuda", "gpu_name": "BatchGPU"}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(manifest), stderr="")
        return real_routed(cmd, **kwargs)

    monkeypatch.setattr(kokoro_driver.subprocess, "run", intercept_batch)

    cue_path = tmp_path / "cues.json"
    cue_path.write_text(json.dumps({"chapters": []}), encoding="utf-8")
    out_dir = tmp_path / "out"

    manifest = kokoro_driver.run_kokoro_batch(
        cue_path,
        out_dir,
        candidates=[cand_broken, cand_cpu, cand_gpu],
    )
    assert manifest["device"] == "cuda"
    assert len(batch_invocations) == 1
    assert batch_invocations[0][0] == str(cand_gpu)


def test_timeouts_and_signature_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append({"cmd": cmd, "timeout": kwargs.get("timeout")})
        is_deep = "import torch" in cmd[2]
        payload = {
            "python": cmd[0],
            "kokoro": True,
            "soundfile": True,
            "torch": True,
            "cuda_available": True if is_deep else None,
            "cuda_verified": is_deep,
            "gpu_name": "MockGPU" if is_deep else None,
            "probe_mode": "deep_import" if is_deep else "find_spec",
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(kokoro_driver.subprocess, "run", fake_run)
    explicit_candidates = [Path(sys.executable)]

    # Explicit deep_import=False uses _PROBE_TIMEOUT_S (12.0s) and find_spec script only.
    rt_fast = kokoro_driver.discover_kokoro_runtime(deep_import=False, candidates=explicit_candidates)
    assert rt_fast["available"] is True
    assert rt_fast["cuda_available"] is None
    assert rt_fast["cuda_verified"] is False
    assert len(recorded) == 1
    assert recorded[0]["timeout"] == kokoro_driver._PROBE_TIMEOUT_S
    assert "find_spec" in recorded[0]["cmd"][2]

    # Default (deep_import=True) runs fast prefilter (12.0s) then deep import (45.0s).
    recorded.clear()
    rt_deep = kokoro_driver.discover_kokoro_runtime(candidates=explicit_candidates)
    assert rt_deep["available"] is True
    assert rt_deep["cuda_available"] is True
    assert rt_deep["cuda_verified"] is True
    assert rt_deep["gpu_name"] == "MockGPU"
    assert len(recorded) == 2
    assert recorded[0]["timeout"] == kokoro_driver._PROBE_TIMEOUT_S
    assert "find_spec" in recorded[0]["cmd"][2]
    assert recorded[1]["timeout"] == kokoro_driver._DEEP_PROBE_TIMEOUT_S
    assert "import torch" in recorded[1]["cmd"][2]

    # Explicit timeout_s override applies to both stages for backward compatibility.
    recorded.clear()
    rt_custom = kokoro_driver.discover_kokoro_runtime(
        timeout_s=7.5,
        deep_import=True,
        candidates=explicit_candidates,
    )
    assert rt_custom["available"] is True
    assert len(recorded) == 2
    assert recorded[0]["timeout"] == 7.5
    assert recorded[1]["timeout"] == 7.5
