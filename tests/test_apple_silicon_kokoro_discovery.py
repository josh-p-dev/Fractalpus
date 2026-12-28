"""Behavioral tests for Apple Silicon Kokoro TTS discovery, env helpers, and multi-backend synthesis."""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
from typing import Any
import wave

import pytest

from fractalpus.podcast import kokoro_driver


def _write_site(site_dir: Path, files: dict[str, str]) -> Path:
    """Create an isolated Python package tree on disk for real subprocess execution."""
    site_dir.mkdir(parents=True, exist_ok=True)
    for rel_name, content in files.items():
        target = site_dir / rel_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return site_dir


def _touch(path: Path, text: str = "#!/bin/sh\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _torch_src(*, cuda: bool = False, mps: bool = False, gpu_name: str | None = None) -> str:
    return (
        "class cuda:\n"
        "    @staticmethod\n"
        f"    def is_available():\n        return {cuda!r}\n"
        "    @staticmethod\n"
        f"    def get_device_name(idx=0):\n        return {gpu_name!r}\n"
        "class backends:\n"
        "    class mps:\n"
        "        @staticmethod\n"
        f"        def is_available():\n            return {mps!r}\n"
    )


def _mlx_files(*, metal_available: bool = True, device_name: str = "Apple M3 Max") -> dict[str, str]:
    return {
        "mlx/__init__.py": "",
        "mlx/core.py": (
            "class metal:\n"
            "    @staticmethod\n"
            f"    def is_available():\n        return {metal_available!r}\n"
            "    @staticmethod\n"
            "    def device_info():\n"
            f"        return {{'device_name': {device_name!r}}}\n"
        ),
        "mlx_audio/__init__.py": "",
        "mlx_audio/tts/__init__.py": "",
        "mlx_audio/tts/utils.py": (
            "class _Res:\n"
            "    def __init__(self, audio, sample_rate=24000):\n"
            "        self.audio = audio\n"
            "        self.sample_rate = sample_rate\n"
            "class _Model:\n"
            "    def __init__(self, model_id):\n"
            "        self.model_id = model_id\n"
            "    def generate(self, text, voice='af_heart', speed=1.0, lang_code='a'):\n"
            "        import math\n"
            "        samples = [0.2 * math.sin(2.0 * math.pi * 440.0 * i / 24000.0) for i in range(4800)]\n"
            "        yield _Res(samples, 24000)\n"
            "def load_model(model_id):\n"
            "    return _Model(model_id)\n"
        ),
    }


def _install_simulated_interpreters(
    monkeypatch: pytest.MonkeyPatch,
    env_map: dict[Path, Path],
    *,
    allow_host_packages: bool = False,
) -> list[dict[str, Any]]:
    """Route candidate python paths to real subprocesses backed by isolated site dirs."""
    real_run = subprocess.run
    calls: list[dict[str, Any]] = []
    str_map = {str(cand): site for cand, site in env_map.items()}

    def routed_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cand_key = cmd[0]
        if cand_key not in str_map:
            return real_run(cmd, **kwargs)
        calls.append({"candidate": cand_key, "cmd": list(cmd), "timeout": kwargs.get("timeout")})
        base_env = dict(kwargs.pop("env", None) or os.environ)
        existing_pp = base_env.get("PYTHONPATH", "")
        base_env["PYTHONPATH"] = (
            f"{str_map[cand_key]}{os.pathsep}{existing_pp}" if existing_pp else str(str_map[cand_key])
        )
        py_args = [sys.executable, *cmd[1:]] if allow_host_packages else [sys.executable, "-S", *cmd[1:]]
        proc = real_run(py_args, env=base_env, **kwargs)
        if proc.returncode == 0 and proc.stdout and len(cmd) >= 2 and cmd[1] == "-c":
            try:
                payload = json.loads(proc.stdout.strip())
                if isinstance(payload, dict) and "python" in payload:
                    payload["python"] = cand_key
                    return subprocess.CompletedProcess(
                        cmd, proc.returncode, stdout=json.dumps(payload), stderr=proc.stderr
                    )
            except json.JSONDecodeError:
                pass
        return proc

    monkeypatch.setattr(kokoro_driver.subprocess, "run", routed_run)
    return calls


def test_macos_candidate_discovery_finds_all_apple_silicon_layouts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discover conda/miniforge/Caskroom/uv/pipx/pyenv/venv/Homebrew/shebang interpreters on macOS."""
    fake_home = tmp_path / "mac_home"
    fake_cwd = tmp_path / "workspace"
    fake_homebrew = tmp_path / "opt_homebrew"
    fake_usr_local = tmp_path / "usr_local"
    fake_bin = tmp_path / "extra_bin"

    expected: dict[str, Path] = {
        "override": _touch(tmp_path / "explicit_override" / "bin" / "python3"),
        "virtual_env": _touch(tmp_path / "active_venv" / "bin" / "python3"),
        "conda_prefix": _touch(tmp_path / "active_conda" / "bin" / "python3"),
        "cwd_venv": _touch(fake_cwd / ".venv" / "bin" / "python3"),
        "home_venv": _touch(fake_home / ".venv" / "bin" / "python3"),
        "kokoro_venv": _touch(fake_home / "kokoro-app" / ".venv" / "bin" / "python3"),
        "tts_venv": _touch(fake_home / "tts-lab" / ".venv" / "bin" / "python3"),
        "mlx_venv": _touch(fake_home / "mlx-audio-lab" / ".venv" / "bin" / "python3"),
        "miniforge_base": _touch(fake_home / "miniforge3" / "bin" / "python3"),
        "miniforge_env": _touch(fake_home / "miniforge3" / "envs" / "kokoro" / "bin" / "python3"),
        "mambaforge_base": _touch(fake_home / "mambaforge" / "bin" / "python3"),
        "conda_txt_env": _touch(tmp_path / "custom_conda_env" / "bin" / "python3"),
        "caskroom_base": _touch(fake_homebrew / "Caskroom" / "miniforge" / "base" / "bin" / "python3"),
        "caskroom_env": _touch(fake_homebrew / "Caskroom" / "miniforge" / "base" / "envs" / "tts" / "bin" / "python3"),
        "homebrew_anaconda": _touch(fake_homebrew / "anaconda3" / "bin" / "python3"),
        "uv_local": _touch(fake_home / ".local" / "share" / "uv" / "tools" / "kokoro-tts" / "bin" / "python3"),
        "uv_app_support": _touch(fake_home / "Library" / "Application Support" / "uv" / "tools" / "mlx-audio" / "bin" / "python3"),
        "pipx_local": _touch(fake_home / ".local" / "pipx" / "venvs" / "kokoro" / "bin" / "python3"),
        "pipx_app_support": _touch(fake_home / "Library" / "Application Support" / "pipx" / "venvs" / "tts" / "bin" / "python3"),
        "pyenv_ver": _touch(fake_home / ".pyenv" / "versions" / "3.12.4" / "bin" / "python3"),
        "pyenv_venv": _touch(fake_home / ".pyenv" / "versions" / "3.12.4" / "envs" / "kokoro" / "bin" / "python3"),
        "hb_py3": _touch(fake_homebrew / "bin" / "python3"),
        "hb_py312": _touch(fake_homebrew / "bin" / "python3.12"),
        "hb_opt_py": _touch(fake_homebrew / "opt" / "python@3.12" / "bin" / "python3.12"),
        "usr_local_py": _touch(fake_usr_local / "bin" / "python3.11"),
        "shebang_kokoro": _touch(tmp_path / "shebang_kokoro_env" / "bin" / "python3"),
        "shebang_mlx_spaced": _touch(tmp_path / "My MLX Env" / "bin" / "python3"),
    }
    non_python_script = _touch(fake_homebrew / "bin" / "python3-config")

    envs_txt = fake_home / ".conda" / "environments.txt"
    envs_txt.parent.mkdir(parents=True, exist_ok=True)
    envs_txt.write_text(
        f"# conda environments\n\n{expected['conda_txt_env'].parent.parent}\n",
        encoding="utf-8",
    )

    _touch(fake_bin / "kokoro-tts", f"#!{expected['shebang_kokoro']}\nimport sys\n")
    _touch(
        fake_bin / "mlx_audio.tts.generate",
        f"#!/bin/sh\n'''exec' '{expected['shebang_mlx_spaced']}' \"$0\" \"$@\"\n' '''\n",
    )

    monkeypatch.setenv("FRACTALPUS_KOKORO_PYTHON", str(expected["override"]))
    monkeypatch.setenv("VIRTUAL_ENV", str(expected["virtual_env"].parent.parent))
    monkeypatch.setenv("CONDA_PREFIX", str(expected["conda_prefix"].parent.parent))

    discovered = kokoro_driver._candidate_interpreters(
        home=fake_home,
        cwd=fake_cwd,
        platform="darwin",
        system_prefixes=[fake_homebrew, fake_usr_local],
        extra_bin_dirs=[fake_bin],
    )
    norm_discovered = [os.path.normcase(os.path.abspath(str(p))) for p in discovered]

    assert norm_discovered[0] == os.path.normcase(os.path.abspath(str(expected["override"])))
    assert len(norm_discovered) == len(set(norm_discovered))
    for label, path in expected.items():
        norm_path = os.path.normcase(os.path.abspath(str(path)))
        assert norm_path in norm_discovered, f"Missing expected macOS candidate '{label}': {path}"
    assert os.path.normcase(os.path.abspath(str(non_python_script))) not in norm_discovered


def test_backend_preference_ranks_mlx_mps_cuda_over_cpu_and_avoids_false_cuda(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prefer accelerated runtimes (CUDA/MLX/MPS) over CPU and reject broken installs cleanly."""
    cpu_site = _write_site(
        tmp_path / "cpu_site",
        {"kokoro.py": "KPipeline = object\n", "soundfile.py": "OK = True\n", "torch.py": _torch_src()},
    )
    mps_site = _write_site(
        tmp_path / "mps_site",
        {"kokoro.py": "KPipeline = object\n", "soundfile.py": "OK = True\n", "torch.py": _torch_src(mps=True)},
    )
    mlx_site = _write_site(tmp_path / "mlx_site", _mlx_files(metal_available=True, device_name="Apple M3 Max"))
    broken_mlx_site = _write_site(
        tmp_path / "broken_mlx_site",
        {
            "mlx_audio/__init__.py": "",
            "mlx_audio/tts/__init__.py": 'raise OSError("libmlx.dylib missing")\n',
        },
    )
    cuda_site = _write_site(
        tmp_path / "cuda_site",
        {
            "kokoro.py": "KPipeline = object\n",
            "soundfile.py": "OK = True\n",
            "torch.py": _torch_src(cuda=True, gpu_name="NVIDIA RTX 4090"),
        },
    )

    cand_cpu = tmp_path / "py_cpu" / "python"
    cand_mps = tmp_path / "py_mps" / "python"
    cand_mlx = tmp_path / "py_mlx" / "python"
    cand_broken_mlx = tmp_path / "py_broken_mlx" / "python"
    cand_cuda = tmp_path / "py_cuda" / "python"
    _install_simulated_interpreters(
        monkeypatch,
        {
            cand_cpu: cpu_site,
            cand_mps: mps_site,
            cand_mlx: mlx_site,
            cand_broken_mlx: broken_mlx_site,
            cand_cuda: cuda_site,
        },
    )

    # 1. CPU first, MPS second -> prefers MPS and never falsely claims CUDA.
    rt_mps = kokoro_driver.discover_kokoro_runtime(candidates=[cand_cpu, cand_mps])
    assert rt_mps["available"] is True
    assert rt_mps["python"] == str(cand_mps)
    assert rt_mps["backend"] == "kokoro"
    assert rt_mps["device"] == "mps"
    assert rt_mps["mps_available"] is True
    assert rt_mps["cuda_available"] is False
    assert rt_mps["cuda_verified"] is True
    assert rt_mps["mlx_available"] is False
    assert rt_mps["accelerator_available"] is True
    assert rt_mps["gpu_name"] == "Apple Silicon (MPS)"

    # 2. CPU -> MPS -> MLX -> prefers native MLX on Apple Silicon with honest cuda_available=False.
    rt_mlx = kokoro_driver.discover_kokoro_runtime(candidates=[cand_cpu, cand_mps, cand_mlx])
    assert rt_mlx["available"] is True
    assert rt_mlx["python"] == str(cand_mlx)
    assert rt_mlx["backend"] == "mlx_audio"
    assert rt_mlx["device"] == "mlx"
    assert rt_mlx["mlx_available"] is True
    assert rt_mlx["mps_available"] is False
    assert rt_mlx["cuda_available"] is False
    assert rt_mlx["accelerator_available"] is True
    assert rt_mlx["gpu_name"] == "Apple M3 Max"

    # 3. Broken mlx_audio does NOT shadow a working MPS interpreter.
    rt_fallback = kokoro_driver.discover_kokoro_runtime(candidates=[cand_broken_mlx, cand_mps])
    assert rt_fallback["available"] is True
    assert rt_fallback["python"] == str(cand_mps)
    assert rt_fallback["backend"] == "kokoro"
    assert rt_fallback["device"] == "mps"

    # 4. CUDA still beats CPU and reports verified CUDA.
    rt_cuda = kokoro_driver.discover_kokoro_runtime(candidates=[cand_cpu, cand_cuda])
    assert rt_cuda["available"] is True
    assert rt_cuda["python"] == str(cand_cuda)
    assert rt_cuda["backend"] == "kokoro"
    assert rt_cuda["device"] == "cuda"
    assert rt_cuda["cuda_available"] is True
    assert rt_cuda["cuda_verified"] is True
    assert rt_cuda["accelerator_available"] is True


def test_kokoro_onnx_discovered_when_pytorch_absent_and_loses_to_accelerated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discover kokoro_onnx when PyTorch kokoro is absent, while still preferring MPS/MLX."""
    onnx_site = _write_site(tmp_path / "onnx_site", {"kokoro_onnx.py": "Kokoro = object\n"})
    mps_site = _write_site(
        tmp_path / "mps_over_onnx_site",
        {"kokoro.py": "KPipeline = object\n", "soundfile.py": "OK = True\n", "torch.py": _torch_src(mps=True)},
    )
    cand_onnx = tmp_path / "py_onnx" / "python"
    cand_mps = tmp_path / "py_mps_2" / "python"
    _install_simulated_interpreters(monkeypatch, {cand_onnx: onnx_site, cand_mps: mps_site})

    rt_onnx = kokoro_driver.discover_kokoro_runtime(candidates=[cand_onnx])
    assert rt_onnx["available"] is True
    assert rt_onnx["python"] == str(cand_onnx)
    assert rt_onnx["backend"] == "kokoro_onnx"
    assert rt_onnx["device"] == "onnx"
    assert rt_onnx["cuda_available"] is False
    assert rt_onnx["mps_available"] is False
    assert rt_onnx["mlx_available"] is False
    assert rt_onnx["accelerator_available"] is False

    rt_accel = kokoro_driver.discover_kokoro_runtime(candidates=[cand_onnx, cand_mps])
    assert rt_accel["python"] == str(cand_mps)
    assert rt_accel["backend"] == "kokoro"
    assert rt_accel["device"] == "mps"
    assert rt_accel["accelerator_available"] is True


def test_macos_gui_env_injection_and_homebrew_tool_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inject Homebrew PATH, PHONEMIZER_ESPEAK_LIBRARY, PYTORCH_ENABLE_MPS_FALLBACK & find ffmpeg."""
    fake_home = PurePosixPath("/tmp/apple_silicon_home")
    fake_lib = tmp_path / "homebrew_lib" / "libespeak-ng.dylib"
    _touch(fake_lib, "dylib-placeholder")
    missing_lib = tmp_path / "missing" / "libespeak-ng.dylib"

    gui_env = {"PATH": "/usr/bin:/bin"}
    augmented = kokoro_driver._build_subprocess_env(
        gui_env,
        platform="darwin",
        home=fake_home,  # type: ignore[arg-type]
        espeak_candidates=[missing_lib, fake_lib],
    )
    path_entries = augmented["PATH"].split(":")
    assert path_entries[:2] == ["/usr/bin", "/bin"]
    assert "/opt/homebrew/bin" in path_entries
    assert "/usr/local/bin" in path_entries
    assert "/tmp/apple_silicon_home/.local/bin" in path_entries
    assert augmented["PHONEMIZER_ESPEAK_LIBRARY"] == str(fake_lib)
    assert augmented["PYTORCH_ENABLE_MPS_FALLBACK"] == "1"

    # Respects explicit user overrides.
    preserved = kokoro_driver._build_subprocess_env(
        {
            "PATH": "/opt/homebrew/bin:/usr/bin",
            "PHONEMIZER_ESPEAK_LIBRARY": "/custom/libespeak-ng.dylib",
            "PYTORCH_ENABLE_MPS_FALLBACK": "0",
        },
        platform="darwin",
        home=fake_home,
        espeak_candidates=[fake_lib],
    )
    assert preserved["PATH"].split(":").count("/opt/homebrew/bin") == 1
    assert preserved["PHONEMIZER_ESPEAK_LIBRARY"] == "/custom/libespeak-ng.dylib"
    assert preserved["PYTORCH_ENABLE_MPS_FALLBACK"] == "0"

    # Non-macOS env is returned unchanged.
    linux_env = kokoro_driver._build_subprocess_env(gui_env, platform="linux", home=fake_home)
    assert linux_env == gui_env

    # Homebrew ffmpeg/ffprobe resolution when default PATH lacks them.
    hb_bin = tmp_path / "hb_bin"
    fake_ffmpeg = _touch(hb_bin / "ffmpeg")
    fake_ffprobe = _touch(hb_bin / "ffprobe")
    real_which = kokoro_driver.shutil.which
    monkeypatch.setattr(
        kokoro_driver.shutil,
        "which",
        lambda name, path=None: None if path is None else real_which(name, path=path),
    )
    assert kokoro_driver._which_tool("ffmpeg", platform="darwin", extra_dirs=[hb_bin]) == str(fake_ffmpeg)
    assert kokoro_driver._which_tool("ffprobe", platform="darwin", extra_dirs=[hb_bin]) == str(fake_ffprobe)


def test_backward_compatible_schema_and_explicit_candidates_ordering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve all existing schema keys, add new Apple Silicon keys, and honor candidate order."""
    cpu_a = _write_site(
        tmp_path / "cpu_a",
        {"kokoro.py": "KPipeline = object\n", "soundfile.py": "OK = True\n", "torch.py": _torch_src()},
    )
    cpu_b = _write_site(
        tmp_path / "cpu_b",
        {"kokoro.py": "KPipeline = object\n", "soundfile.py": "OK = True\n", "torch.py": _torch_src()},
    )
    cand_a = tmp_path / "order_a" / "python"
    cand_b = tmp_path / "order_b" / "python"
    _install_simulated_interpreters(monkeypatch, {cand_a: cpu_a, cand_b: cpu_b})

    required_keys = {
        "available",
        "python",
        "cuda_available",
        "cuda_verified",
        "mps_available",
        "mlx_available",
        "accelerator_available",
        "backend",
        "device",
        "gpu_name",
        "probe_mode",
        "ffmpeg",
        "ffprobe",
        "candidates_probed",
    }

    rt_deep = kokoro_driver.discover_kokoro_runtime(candidates=[cand_a, cand_b])
    assert required_keys.issubset(rt_deep)
    assert rt_deep["python"] == str(cand_a)

    rt_reversed = kokoro_driver.discover_kokoro_runtime(candidates=[cand_b, cand_a])
    assert required_keys.issubset(rt_reversed)
    assert rt_reversed["python"] == str(cand_b)

    rt_fast = kokoro_driver.discover_kokoro_runtime(deep_import=False, candidates=[cand_a])
    assert required_keys.issubset(rt_fast)
    assert rt_fast["cuda_available"] is None
    assert rt_fast["mps_available"] is None
    assert rt_fast["mlx_available"] is None
    assert rt_fast["accelerator_available"] is None
    assert rt_fast["backend"] == "kokoro"
    assert rt_fast["device"] is None


def test_batch_synthesis_executes_mlx_onnx_and_mps_runtime_cpu_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify real subprocess batch synthesis across mlx_audio, kokoro_onnx, and MPS->CPU fallback."""
    pytest.importorskip("numpy")

    cue_path = tmp_path / "cues.json"
    cue_path.write_text(
        json.dumps(
            {
                "schema": "CueSheetV1",
                "chapters": [
                    {
                        "id": "ch_01",
                        "title": "Chapter 1",
                        "segments": [
                            {"text": "Hello from Apple Silicon.", "voice": "af_heart", "pause_ms_after": 50}
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. Native mlx_audio backend produces non-silent WAV via wave fallback even without soundfile.
    mlx_site = _write_site(tmp_path / "batch_mlx_site", _mlx_files(metal_available=True, device_name="Apple M4 Max"))
    cand_mlx = tmp_path / "batch_mlx_py" / "python"

    # 2. PyTorch kokoro on MPS automatically falls back to CPU on runtime op error.
    mps_fallback_site = _write_site(
        tmp_path / "batch_mps_fallback_site",
        {
            "torch.py": _torch_src(mps=True),
            "soundfile.py": (
                "import wave, numpy as np\n"
                "def write(path, data, sr, subtype=None):\n"
                "    pcm = (np.clip(data, -1.0, 1.0) * 32767.0).astype('<i2')\n"
                "    with wave.open(str(path), 'wb') as wf:\n"
                "        wf.setparams((1, 2, sr, 0, 'NONE', 'not compressed'))\n"
                "        wf.writeframes(pcm.tobytes())\n"
            ),
            "kokoro.py": (
                "import math\n"
                "class KPipeline:\n"
                "    def __init__(self, lang_code='a', repo_id=None, device='cpu'):\n"
                "        self.device = device\n"
                "    def __call__(self, text, voice='af_heart', speed=1.0):\n"
                "        if self.device == 'mps':\n"
                "            raise RuntimeError('unsupported MPS op')\n"
                "        samples = [0.2 * math.sin(2.0 * math.pi * 440.0 * i / 24000.0) for i in range(4800)]\n"
                "        yield ('gs', 'ps', samples)\n"
            ),
        },
    )
    cand_mps = tmp_path / "batch_mps_py" / "python"

    # 3. kokoro_onnx backend discovers model/voices via env and produces non-silent WAV.
    onnx_site = _write_site(
        tmp_path / "batch_onnx_site",
        {
            "kokoro_onnx.py": (
                "import math\n"
                "from pathlib import Path, PurePosixPath\n"
                "class Kokoro:\n"
                "    def __init__(self, model_path, voices_path):\n"
                "        assert Path(model_path).is_file()\n"
                "        assert Path(voices_path).is_file()\n"
                "    def create(self, text, voice='af_heart', speed=1.0, lang='en-us'):\n"
                "        samples = [0.2 * math.sin(2.0 * math.pi * 520.0 * i / 24000.0) for i in range(4800)]\n"
                "        return samples, 24000\n"
            ),
        },
    )
    cand_onnx = tmp_path / "batch_onnx_py" / "python"

    _install_simulated_interpreters(
        monkeypatch,
        {cand_mlx: mlx_site, cand_mps: mps_fallback_site, cand_onnx: onnx_site},
        allow_host_packages=True,
    )

    mlx_manifest = kokoro_driver.run_kokoro_batch(cue_path, tmp_path / "out_mlx", candidates=[cand_mlx])
    assert mlx_manifest["schema"] == "SynthManifestV1"
    assert mlx_manifest["backend"] == "mlx_audio"
    assert mlx_manifest["device"] == "mlx"
    assert mlx_manifest["gpu_name"] == "Apple M4 Max"
    assert mlx_manifest["missing_segments"] == 0
    assert mlx_manifest["silent_chapters"] == 0
    mlx_wav = Path(mlx_manifest["chapters"][0]["wav_path"])
    assert mlx_wav.is_file()
    raw_hdr = mlx_wav.read_bytes()[:12]
    assert raw_hdr[:4] == b"RIFF" and raw_hdr[8:12] == b"WAVE"
    assert mlx_wav.stat().st_size > 1000

    mps_manifest = kokoro_driver.run_kokoro_batch(cue_path, tmp_path / "out_mps", candidates=[cand_mps])
    assert mps_manifest["backend"] == "kokoro"
    assert mps_manifest["device"] == "cpu"
    assert mps_manifest["missing_segments"] == 0
    assert mps_manifest["silent_chapters"] == 0
    mps_wav = Path(mps_manifest["chapters"][0]["wav_path"])
    assert mps_wav.is_file()
    with wave.open(str(mps_wav), "rb") as wf:
        assert wf.getnframes() > 0

    onnx_model = _touch(tmp_path / "onnx_assets" / "kokoro-v1.0.onnx", "onnx")
    onnx_voices = _touch(tmp_path / "onnx_assets" / "voices-v1.0.bin", "voices")
    monkeypatch.setenv("FRACTALPUS_KOKORO_ONNX_MODEL", str(onnx_model))
    monkeypatch.setenv("FRACTALPUS_KOKORO_ONNX_VOICES", str(onnx_voices))
    onnx_manifest = kokoro_driver.run_kokoro_batch(cue_path, tmp_path / "out_onnx", candidates=[cand_onnx])
    assert onnx_manifest["backend"] == "kokoro_onnx"
    assert onnx_manifest["device"] == "onnx"
    assert onnx_manifest["missing_segments"] == 0
    assert onnx_manifest["silent_chapters"] == 0
    onnx_wav = Path(onnx_manifest["chapters"][0]["wav_path"])
    assert onnx_wav.is_file()
    onnx_hdr = onnx_wav.read_bytes()[:12]
    assert onnx_hdr[:4] == b"RIFF" and onnx_hdr[8:12] == b"WAVE"
