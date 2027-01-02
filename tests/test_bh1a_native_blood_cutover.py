"""Tests for BH-1A (#9465): .ops/native/fractalpus-native SHA-256 cutover."""

from __future__ import annotations

import hashlib
import os
import subprocess
import time
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.bus import native_dispatch
from fractalpus.bus.native_dispatch import (
    BACKEND_PYTHON_FALLBACK,
    ENV_DISABLE_NATIVE,
    ENV_NATIVE_BIN,
    clear_ops_native_sha256_cache,
    resolve_native_bus_binary,
    resolve_verified_ops_native_binary,
)
from fractalpus.smartscripts.blood_runner_bridge import (
    ENV_RUNNER_BIN,
    benchmark_native_vs_python,
    build_sample_dag,
    resolve_smartscript_runner_binary,
    resolve_smartscript_runner_binary_with_reason,
    run_smartscript_dag,
    validate_smartscript_dag,
)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _write_ops_native(
    repo_root: Path,
    payload: bytes = b"synthetic-native-binary-v1",
    *,
    filename: str | None = None,
    manifest_name: str = "SHA256SUMS.txt",
    manifest_digest: str | None = None,
    manifest_entry_name: str | None = None,
    binary_mode_star: bool = False,
) -> tuple[Path, Path]:
    ops_dir = repo_root / ".ops" / "native"
    ops_dir.mkdir(parents=True, exist_ok=True)
    bin_name = filename or ("fractalpus-native.exe" if os.name == "nt" else "fractalpus-native")
    bin_path = ops_dir / bin_name
    bin_path.write_bytes(payload)

    manifest_path = ops_dir / manifest_name
    digest = _sha256_hex(payload) if manifest_digest is None else manifest_digest
    entry_name = bin_name if manifest_entry_name is None else manifest_entry_name
    prefix = "*" if binary_mode_star else ""
    manifest_path.write_text(f"{digest}  {prefix}{entry_name}\n", encoding="utf-8")
    return bin_path, manifest_path


@pytest.fixture(autouse=True)
def _clean_env_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_ops_native_sha256_cache()
    monkeypatch.delenv(ENV_NATIVE_BIN, raising=False)
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.delenv(ENV_RUNNER_BIN, raising=False)


class TestNativeBusSha256Resolution:
    def test_ops_native_verified_beats_path_and_local_bin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bin_path, _ = _write_ops_native(tmp_path)
        fake_path_bin = tmp_path / "path_bin" / "fractalpus-native.exe"
        fake_path_bin.parent.mkdir(parents=True, exist_ok=True)
        fake_path_bin.write_bytes(b"from-path")
        fake_home = tmp_path / "fake_home"
        fake_local = fake_home / ".local" / "bin" / "fractalpus-native.exe"
        fake_local.parent.mkdir(parents=True, exist_ok=True)
        fake_local.write_bytes(b"from-local-bin")

        monkeypatch.setattr(native_dispatch.shutil, "which", lambda _name: str(fake_path_bin))
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

        resolved, source = resolve_native_bus_binary(repo_root=tmp_path)
        assert resolved == bin_path.resolve()
        assert source == "ops_native_verified"

    def test_alt_manifest_name_and_star_prefix_supported(self, tmp_path: Path) -> None:
        bin_path, _ = _write_ops_native(
            tmp_path,
            manifest_name="fractalpus-native-SHA256SUMS.txt",
            binary_mode_star=True,
        )
        resolved, reason = resolve_verified_ops_native_binary(repo_root=tmp_path)
        assert resolved == bin_path.resolve()
        assert reason == "ops_native_verified"

    def test_tampered_binary_rejected_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bin_path, _ = _write_ops_native(tmp_path, payload=b"original-bytes")
        bin_path.write_bytes(b"tampered-bytes")

        monkeypatch.setattr(native_dispatch.shutil, "which", lambda _name: None)
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "empty_home"))

        resolved, reason = resolve_native_bus_binary(repo_root=tmp_path)
        assert resolved is None
        assert reason == "sha256_mismatch"

        with mock.patch("fractalpus.bus.native_dispatch.subprocess.run") as run_mock:
            result = native_dispatch._run_native_or_fallback(
                op="status",
                native_args=["bus", "status", "--json"],
                validator=lambda _obj: None,
                fallback_fn=lambda: {"ok": True, "source": "python"},
                repo_root=tmp_path,
            )
            run_mock.assert_not_called()

        assert result.ok is True
        assert result.backend == BACKEND_PYTHON_FALLBACK
        assert result.fallback_reason == "sha256_mismatch"

    def test_missing_manifest_and_missing_entry_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(native_dispatch.shutil, "which", lambda _name: None)
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "empty_home"))

        # Missing manifest
        ops_dir = tmp_path / ".ops" / "native"
        ops_dir.mkdir(parents=True, exist_ok=True)
        bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
        (ops_dir / bin_name).write_bytes(b"binary-without-manifest")

        resolved, reason = resolve_native_bus_binary(repo_root=tmp_path)
        assert resolved is None
        assert reason == "sha256_manifest_missing"

        # Manifest present, missing entry for target binary
        manifest = ops_dir / "SHA256SUMS.txt"
        manifest.write_text(
            f"{'a' * 64}  some-other-binary.exe\n",
            encoding="utf-8",
        )
        clear_ops_native_sha256_cache()
        resolved, reason = resolve_native_bus_binary(repo_root=tmp_path)
        assert resolved is None
        assert reason == "sha256_manifest_entry_missing"

    def test_missing_binary_returns_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(native_dispatch.shutil, "which", lambda _name: None)
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "empty_home"))

        resolved, reason = resolve_native_bus_binary(repo_root=tmp_path)
        assert resolved is None
        assert reason == "missing"

    def test_env_override_takes_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_ops_native(tmp_path)
        env_bin = tmp_path / "custom_native.exe"
        env_bin.write_bytes(b"custom-override")
        monkeypatch.setenv(ENV_NATIVE_BIN, str(env_bin))

        resolved, source = resolve_native_bus_binary(repo_root=tmp_path)
        assert resolved == env_bin
        assert source == "env"

    def test_cache_invalidation_on_binary_and_manifest_change(self, tmp_path: Path) -> None:
        bin_path, manifest_path = _write_ops_native(tmp_path, payload=b"version-1")
        resolved, reason = resolve_verified_ops_native_binary(repo_root=tmp_path)
        assert resolved == bin_path.resolve()
        assert reason == "ops_native_verified"

        # Tamper binary with changed size -> cache must invalidate immediately.
        bin_path.write_bytes(b"version-1-tampered-extra-bytes")
        resolved2, reason2 = resolve_verified_ops_native_binary(repo_root=tmp_path)
        assert resolved2 is None
        assert reason2 == "sha256_mismatch"

        # Update manifest with matching digest and bump mtime_ns.
        new_digest = _sha256_hex(b"version-1-tampered-extra-bytes")
        prev_ns = manifest_path.stat().st_mtime_ns
        manifest_path.write_text(f"{new_digest}  {bin_path.name}\n", encoding="utf-8")
        if manifest_path.stat().st_mtime_ns == prev_ns:
            os.utime(manifest_path, ns=(prev_ns + 1_000_000, prev_ns + 1_000_000))

        resolved3, reason3 = resolve_verified_ops_native_binary(repo_root=tmp_path)
        assert resolved3 == bin_path.resolve()
        assert reason3 == "ops_native_verified"


class TestBloodRunnerBridgeCutover:
    def test_ops_native_verified_selected_over_legacy_candidates(
        self, tmp_path: Path
    ) -> None:
        bin_path, _ = _write_ops_native(tmp_path)
        legacy = tmp_path / "fractalpus-native" / "smartscript_runner" / "smartscript_runner"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_bytes(b"legacy-runner")

        resolved, reason = resolve_smartscript_runner_binary_with_reason(repo_root=tmp_path)
        assert resolved == bin_path.resolve()
        assert reason == "ops_native_verified"
        assert resolve_smartscript_runner_binary(repo_root=tmp_path) == bin_path.resolve()

    def test_tampered_ops_native_fails_closed_for_all_bridge_entrypoints(
        self, tmp_path: Path
    ) -> None:
        _write_ops_native(
            tmp_path,
            payload=b"tampered-binary",
            manifest_digest="0" * 64,
        )
        dag = build_sample_dag(step_count=3)

        assert resolve_smartscript_runner_binary(repo_root=tmp_path) is None

        with mock.patch("fractalpus.smartscripts.blood_runner_bridge.subprocess.run") as run_mock:
            val_res = validate_smartscript_dag(dag, repo_root=tmp_path)
            run_res = run_smartscript_dag(dag, dry_run=True, repo_root=tmp_path)
            bench_res = benchmark_native_vs_python(dag, iterations=2, repo_root=tmp_path)
            run_mock.assert_not_called()

        for res in (val_res, run_res, bench_res):
            assert res["ok"] is True
            assert res["backend"] == "python_fallback"
            assert res["fallback_reason"] == "sha256_mismatch"

    def test_env_override_takes_precedence_in_blood_runner_bridge(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_ops_native(tmp_path, manifest_digest="0" * 64)
        override_bin = tmp_path / "override_runner.exe"
        override_bin.write_bytes(b"override-runner")
        monkeypatch.setenv(ENV_RUNNER_BIN, str(override_bin))

        resolved, reason = resolve_smartscript_runner_binary_with_reason(repo_root=tmp_path)
        assert resolved == override_bin.resolve()
        assert reason == "env"

    def test_unsupported_subcommand_contract_falls_back_cleanly(
        self, tmp_path: Path
    ) -> None:
        _write_ops_native(tmp_path)
        dag = build_sample_dag(step_count=2)

        fake_proc = subprocess.CompletedProcess(
            args=["fractalpus-native", "run", "--dry-run"],
            returncode=2,
            stdout="",
            stderr="unknown subcommand",
        )
        with mock.patch(
            "fractalpus.smartscripts.blood_runner_bridge.subprocess.run",
            return_value=fake_proc,
        ):
            res = run_smartscript_dag(dag, dry_run=True, repo_root=tmp_path)

        assert res["ok"] is True
        assert res["backend"] == "python_fallback"
        assert "unknown subcommand" in res["fallback_reason"]

    def test_cached_resolution_under_10ms(self, tmp_path: Path) -> None:
        # Use synthetic 2 MiB binary to verify warm cache skips hashing.
        payload = b"x" * (2 * 1024 * 1024)
        bin_path, _ = _write_ops_native(tmp_path, payload=payload)

        # Cold verification populates cache.
        cold_path, cold_reason = resolve_verified_ops_native_binary(repo_root=tmp_path)
        assert cold_path == bin_path.resolve()
        assert cold_reason == "ops_native_verified"

        # Warm lookup must stay well under 10ms per call.
        t0 = time.perf_counter()
        for _ in range(20):
            warm_path, warm_reason = resolve_verified_ops_native_binary(repo_root=tmp_path)
            assert warm_path == bin_path.resolve()
            assert warm_reason == "ops_native_verified"
        avg_ms = ((time.perf_counter() - t0) * 1000.0) / 20.0
        assert avg_ms < 10.0, f"Expected cached resolution <10ms, got {avg_ms:.3f}ms"

    def test_live_ops_native_binary_if_present(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        ops_dir = repo_root / ".ops" / "native"
        if not ops_dir.is_dir():
            pytest.skip(".ops/native not present in this checkout/worktree")
        if not any((ops_dir / name).is_file() for name in ("fractalpus-native.exe", "fractalpus-native")):
            pytest.skip("fractalpus-native binary not present in .ops/native")

        bin_path, reason = resolve_verified_ops_native_binary(repo_root=repo_root)
        assert bin_path is not None
        assert reason == "ops_native_verified"

        t0 = time.perf_counter()
        warm_path, warm_reason = resolve_verified_ops_native_binary(repo_root=repo_root)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert warm_path == bin_path
        assert warm_reason == "ops_native_verified"
        assert elapsed_ms < 10.0
