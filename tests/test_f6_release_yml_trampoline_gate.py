"""Validation gates for F6-3 (#7145): <256 KB Win32 GUI trampoline in release.yml."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"
BUILD_TRAMPOLINE_PY = REPO_ROOT / "fractalpus-native" / "launcher_gui" / "build_trampoline.py"


def _load_build_trampoline():
    spec = importlib.util.spec_from_file_location("build_trampoline", BUILD_TRAMPOLINE_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_release_yml_wires_thin_trampoline_and_size_caps() -> None:
    text = RELEASE_YML.read_text(encoding="utf-8")

    # 1. Watch path covers launcher_gui/ so trampoline changes bust reuse cache.
    assert '"fractalpus-native/launcher_gui/"' in text

    # 2. Reuse gate rejects oversized (>= 256 KB) legacy duplicate nativew binaries.
    assert "trampoline_size >= 256 * 1024" in text

    # 3. Build step invokes build_trampoline.py with --require-compiler and SHA-256 verification.
    assert "fractalpus-native/launcher_gui/build_trampoline.py" in text
    assert '"--require-compiler"' in text
    assert "max_trampoline_bytes = 256 * 1024" in text
    assert "hashlib.sha256(raw).hexdigest().lower()" in text
    assert "actual_sha == expected_sha" in text

    # 4. Build step no longer invokes legacy build_windowless_pe.py to duplicate the 15.97 MB binary.
    step_header = "Build & verify windowless Windows Blood binary (fractalpus-nativew.exe)"
    assert step_header in text
    step_body = text.split(step_header, 1)[1].split("Upload unified native Blood CLI artifact", 1)[0]
    assert "build_windowless_pe.py" not in step_body
    assert "build_trampoline.py" in step_body

    # 5. SHA256SUMS & SLSA provenance step enforces < 256 KB for both nativew artifacts.
    sums_header = "Generate and verify SHA256SUMS and SLSA provenance manifest"
    assert sums_header in text
    sums_body = text.split(sums_header, 1)[1].split("Extract release notes from CHANGELOG.md", 1)[0]
    assert "size_bytes < max_trampoline_bytes" in sums_body


def test_verify_trampoline_output_returns_sha256_and_enforces_size(tmp_path: Path) -> None:
    mod = _load_build_trampoline()
    assert 212_480 <= mod.MAX_TRAMPOLINE_BYTES

    valid = tmp_path / "fractalpus-nativew.exe"
    payload = b"MZ" + b"\x00" * 1024
    valid.write_bytes(payload)
    res_ok = mod.verify_trampoline_output(valid)
    assert res_ok["ok"] is True
    assert res_ok["pe_magic"] is True
    assert res_ok["size_bytes"] == len(payload)
    assert res_ok["sha256"] == hashlib.sha256(payload).hexdigest().lower()

    oversized = tmp_path / "oversized.exe"
    oversized.write_bytes(b"MZ" + b"\x00" * (mod.MAX_TRAMPOLINE_BYTES + 1))
    res_big = mod.verify_trampoline_output(oversized)
    assert res_big["ok"] is False
    assert res_big["reason"] == "oversized"

    not_pe = tmp_path / "not_pe.exe"
    not_pe.write_bytes(b"NOPE")
    res_nope = mod.verify_trampoline_output(not_pe)
    assert res_nope["ok"] is False
    assert res_nope["reason"] == "not_pe"

    res_missing = mod.verify_trampoline_output(tmp_path / "missing.exe")
    assert res_missing["ok"] is False
    assert res_missing["reason"] == "missing"


def test_main_require_compiler_fails_when_skipped(tmp_path: Path) -> None:
    mod = _load_build_trampoline()
    out = tmp_path / "fractalpus-nativew.exe"
    with mock.patch.object(mod, "detect_compiler", return_value=None):
        assert mod.main(["--output", str(out)]) == 0
        assert mod.main(["--output", str(out), "--require-compiler"]) == 1
