"""Behavioral tests for Gen-3 Track P2 sub-2s doctor warp optimizations."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.commands import doctor_cmd
from fractalpus.doctor_cells import _common, env_parity


class TestDoctorCmdLazyImports:
    """Importing doctor_cmd and registering its parser must stay lightweight."""

    def test_import_and_register_parser_do_not_eagerly_import_heavy_modules(self) -> None:
        code = (
            "import argparse, sys\n"
            "from fractalpus.commands import doctor_cmd\n"
            "parser = argparse.ArgumentParser()\n"
            "sub = parser.add_subparsers()\n"
            "doctor_cmd.register_parser(sub)\n"
            "forbidden = [\n"
            "    'fractalpus.commands.cli_cells.doctor_checks_cell',\n"
            "    'fractalpus.doctor',\n"
            "]\n"
            "loaded = [m for m in forbidden if m in sys.modules]\n"
            "assert not loaded, f'eagerly imported: {loaded}'\n"
            "print('OK')\n"
        )
        env = os.environ.copy()
        repo_root = str(Path(__file__).resolve().parent.parent)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing}" if existing else repo_root
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        assert proc.stdout.strip() == "OK"


class TestDoctorCmdConcurrencyAndTimings:
    """Concurrent execution, bounded deadline, and real float timings."""

    def _make_args(
        self, repo: Path, plugins_dir: Path, out: Path, *, run_all: bool = False
    ) -> argparse.Namespace:
        return argparse.Namespace(
            repo=str(repo),
            plugins_dir=str(plugins_dir),
            fix=False,
            dry_run=False,
            strict=False,
            all=run_all,
            json=True,
            out=str(out),
        )

    def test_v3_hang_times_out_fail_closed_and_restores_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        plugins = tmp_path / "plugins"
        repo.mkdir()
        plugins.mkdir()
        out = tmp_path / "doctor.json"

        monkeypatch.setenv("FRACTALPUS_DOCTOR_TOTAL_TIMEOUT_S", "0.5")
        monkeypatch.delenv("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S", raising=False)

        release = threading.Event()

        def slow_v3(*args: Any, **kwargs: Any) -> dict[str, Any]:
            release.wait(timeout=5.0)
            return {"checks": [], "exit_code": 0}

        def fast_legacy(*args: Any, **kwargs: Any) -> dict[str, Any]:
            time.sleep(0.015)
            return {
                "ok": True,
                "checks": [
                    {"name": "legacy.fast", "status": "PASS", "detail": "ok", "elapsed_ms": 15.0}
                ],
            }

        import fractalpus
        import types
        from fractalpus.commands.cli_cells import doctor_checks_cell

        fake_doctor = types.ModuleType("fractalpus.doctor")
        fake_doctor.run_doctor = slow_v3  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)
        monkeypatch.setattr(fractalpus, "doctor", fake_doctor, raising=False)

        try:
            with (
                patch.object(doctor_cmd, "_get_loaded_cli_module", return_value=None),
                patch.object(doctor_checks_cell, "_run_doctor_checks", side_effect=fast_legacy),
            ):
                t0 = time.perf_counter()
                rc = doctor_cmd.cmd_doctor(self._make_args(repo, plugins, out))
                wall_s = time.perf_counter() - t0
        finally:
            release.set()

        assert rc == 1
        assert wall_s < 2.0, f"cmd_doctor took {wall_s:.3f}s (expected < 2.0s)"
        assert "FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S" not in os.environ

        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["ok"] is False
        by_name = {c["name"]: c for c in payload["checks"]}
        assert "doctor.v3_timeout" in by_name
        assert by_name["doctor.v3_timeout"]["status"] == "FAIL"
        assert isinstance(by_name["doctor.v3_timeout"]["elapsed_ms"], float)
        assert by_name["doctor.v3_timeout"]["elapsed_ms"] > 0.0
        assert isinstance(payload["elapsed_ms"], float) and payload["elapsed_ms"] > 0.0
        assert isinstance(payload["duration_ms"], float) and payload["duration_ms"] > 0.0

    def test_legacy_hang_times_out_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        plugins = tmp_path / "plugins"
        repo.mkdir()
        plugins.mkdir()
        out = tmp_path / "doctor.json"

        monkeypatch.setenv("FRACTALPUS_DOCTOR_TOTAL_TIMEOUT_S", "0.5")
        monkeypatch.delenv("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S", raising=False)

        release = threading.Event()

        def fast_v3(*args: Any, **kwargs: Any) -> dict[str, Any]:
            time.sleep(0.015)
            return {
                "checks": [
                    {
                        "id": "v3.fast",
                        "status": "ok",
                        "symptom": "healthy",
                        "duration_ms": 15.25,
                    }
                ],
                "exit_code": 0,
            }

        def slow_legacy(*args: Any, **kwargs: Any) -> dict[str, Any]:
            release.wait(timeout=5.0)
            return {"ok": True, "checks": []}

        import fractalpus
        import types
        from fractalpus.commands.cli_cells import doctor_checks_cell

        fake_doctor = types.ModuleType("fractalpus.doctor")
        fake_doctor.run_doctor = fast_v3  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)
        monkeypatch.setattr(fractalpus, "doctor", fake_doctor, raising=False)

        try:
            with (
                patch.object(doctor_cmd, "_get_loaded_cli_module", return_value=None),
                patch.object(doctor_checks_cell, "_run_doctor_checks", side_effect=slow_legacy),
            ):
                t0 = time.perf_counter()
                rc = doctor_cmd.cmd_doctor(self._make_args(repo, plugins, out))
                wall_s = time.perf_counter() - t0
        finally:
            release.set()

        assert rc == 1
        assert wall_s < 2.0, f"cmd_doctor took {wall_s:.3f}s (expected < 2.0s)"
        assert "FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S" not in os.environ

        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["ok"] is False
        by_name = {c["name"]: c for c in payload["checks"]}
        assert "doctor.legacy_timeout" in by_name
        assert by_name["doctor.legacy_timeout"]["status"] == "FAIL"
        assert isinstance(by_name["doctor.legacy_timeout"]["elapsed_ms"], float)
        assert by_name["doctor.legacy_timeout"]["elapsed_ms"] > 0.0
        assert "v3.fast" in by_name
        assert by_name["v3.fast"]["duration_ms"] == 15.25
        assert by_name["v3.fast"]["elapsed_ms"] == 15.25

    def test_doctor_all_runs_slow_checks_to_completion_without_truncation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        plugins = tmp_path / "plugins"
        repo.mkdir()
        plugins.mkdir()
        out = tmp_path / "doctor_all.json"

        # Even if a tight outer timeout is set in env, --all MUST NOT truncate.
        monkeypatch.setenv("FRACTALPUS_DOCTOR_TOTAL_TIMEOUT_S", "0.1")
        monkeypatch.delenv("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S", raising=False)

        observed_check_timeout: list[str | None] = []

        def slow_real_v3(*args: Any, **kwargs: Any) -> dict[str, Any]:
            observed_check_timeout.append(os.environ.get("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S"))
            time.sleep(0.25)
            return {
                "checks": [
                    {
                        "id": "hooks.registration",
                        "status": "ok",
                        "symptom": "all hooks registered",
                        "duration_ms": 250.0,
                    },
                    {
                        "id": "hooks.stripped_path_canary",
                        "status": "ok",
                        "symptom": "canary ok",
                        "duration_ms": 12.0,
                    },
                ],
                "exit_code": 0,
            }

        def slow_real_legacy(*args: Any, **kwargs: Any) -> dict[str, Any]:
            time.sleep(0.25)
            return {
                "ok": True,
                "checks": [
                    {"name": "parity.release_semver", "status": "PASS", "detail": "ok", "elapsed_ms": 250.0}
                ],
            }

        import fractalpus
        import types
        from fractalpus.commands.cli_cells import doctor_checks_cell

        fake_doctor = types.ModuleType("fractalpus.doctor")
        fake_doctor.run_doctor = slow_real_v3  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)
        monkeypatch.setattr(fractalpus, "doctor", fake_doctor, raising=False)

        with (
            patch.object(doctor_cmd, "_get_loaded_cli_module", return_value=None),
            patch.object(doctor_checks_cell, "_run_doctor_checks", side_effect=slow_real_legacy),
        ):
            rc = doctor_cmd.cmd_doctor(self._make_args(repo, plugins, out, run_all=True))

        assert rc == 0
        assert "FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S" not in os.environ
        assert observed_check_timeout == ["60.0"]
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["ok"] is True
        by_name = {c["name"]: c for c in payload["checks"]}
        assert "doctor.v3_timeout" not in by_name
        assert "doctor.legacy_timeout" not in by_name
        assert "hooks.registration" in by_name
        assert "hooks.stripped_path_canary" in by_name
        assert "parity.release_semver" in by_name

    def test_default_doctor_sets_realistic_15s_per_check_timeout_and_restores_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        plugins = tmp_path / "plugins"
        repo.mkdir()
        plugins.mkdir()
        out = tmp_path / "doctor_default_budget.json"

        monkeypatch.delenv("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S", raising=False)
        observed_check_timeout: list[str | None] = []

        def v3_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
            observed_check_timeout.append(os.environ.get("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S"))
            return {
                "checks": [{"id": "hooks.stripped_path_canary", "status": "ok", "symptom": "ok", "duration_ms": 10.0}],
                "exit_code": 0,
            }

        def leg_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "checks": [{"name": "leg.ok", "status": "PASS", "detail": "ok", "elapsed_ms": 5.0}],
            }

        import fractalpus
        import types
        from fractalpus.commands.cli_cells import doctor_checks_cell

        fake_doctor = types.ModuleType("fractalpus.doctor")
        fake_doctor.run_doctor = v3_fn  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)
        monkeypatch.setattr(fractalpus, "doctor", fake_doctor, raising=False)

        with (
            patch.object(doctor_cmd, "_get_loaded_cli_module", return_value=None),
            patch.object(doctor_checks_cell, "_run_doctor_checks", side_effect=leg_fn),
        ):
            rc = doctor_cmd.cmd_doctor(self._make_args(repo, plugins, out, run_all=False))

        assert rc == 0
        assert observed_check_timeout == ["15.0"]
        assert "FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S" not in os.environ

    def test_doctor_all_runs_v3_and_legacy_on_main_thread_without_concurrent_race(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        plugins = tmp_path / "plugins"
        repo.mkdir()
        plugins.mkdir()
        out = tmp_path / "doctor_all_main_thread.json"

        main_tid = threading.get_ident()
        tids: dict[str, int] = {}

        def v3_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
            tids["v3"] = threading.get_ident()
            return {
                "checks": [{"id": "v3.ok", "status": "ok", "symptom": "ok", "duration_ms": 1.0}],
                "exit_code": 0,
            }

        def leg_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
            tids["leg"] = threading.get_ident()
            return {
                "ok": True,
                "checks": [{"name": "leg.ok", "status": "PASS", "detail": "ok", "elapsed_ms": 1.0}],
            }

        import fractalpus
        import types
        from fractalpus.commands.cli_cells import doctor_checks_cell

        fake_doctor = types.ModuleType("fractalpus.doctor")
        fake_doctor.run_doctor = v3_fn  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)
        monkeypatch.setattr(fractalpus, "doctor", fake_doctor, raising=False)

        with (
            patch.object(doctor_cmd, "_get_loaded_cli_module", return_value=None),
            patch.object(doctor_checks_cell, "_run_doctor_checks", side_effect=leg_fn),
        ):
            rc = doctor_cmd.cmd_doctor(self._make_args(repo, plugins, out, run_all=True))

        assert rc == 0
        assert tids == {"v3": main_tid, "leg": main_tid}

    def test_zero_non_timeout_real_checks_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        plugins = tmp_path / "plugins"
        repo.mkdir()
        plugins.mkdir()
        out = tmp_path / "doctor_empty.json"

        import fractalpus
        import types
        from fractalpus.commands.cli_cells import doctor_checks_cell

        fake_doctor = types.ModuleType("fractalpus.doctor")
        fake_doctor.run_doctor = lambda *a, **kw: {"checks": [], "exit_code": 0}  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)
        monkeypatch.setattr(fractalpus, "doctor", fake_doctor, raising=False)

        with (
            patch.object(doctor_cmd, "_get_loaded_cli_module", return_value=None),
            patch.object(
                doctor_checks_cell,
                "_run_doctor_checks",
                return_value={"ok": True, "checks": []},
            ),
        ):
            rc = doctor_cmd.cmd_doctor(self._make_args(repo, plugins, out))

        assert rc == 1
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["ok"] is False

    def test_v3_per_check_timeout_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        plugins = tmp_path / "plugins"
        repo.mkdir()
        plugins.mkdir()
        out = tmp_path / "doctor_check_to.json"

        import fractalpus
        import types
        from fractalpus.commands.cli_cells import doctor_checks_cell

        fake_doctor = types.ModuleType("fractalpus.doctor")
        fake_doctor.run_doctor = lambda *a, **kw: {  # type: ignore[attr-defined]
            "checks": [
                {
                    "id": "hooks.stripped_path_canary",
                    "status": "warn",
                    "symptom": "Check hooks.stripped_path_canary timed out after 2.0s.",
                    "evidence": {"timeout_s": 2.0, "timed_out": True},
                    "duration_ms": 2000.0,
                }
            ],
            "exit_code": 0,
        }
        monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)
        monkeypatch.setattr(fractalpus, "doctor", fake_doctor, raising=False)

        with (
            patch.object(doctor_cmd, "_get_loaded_cli_module", return_value=None),
            patch.object(
                doctor_checks_cell,
                "_run_doctor_checks",
                return_value={
                    "ok": True,
                    "checks": [{"name": "leg.ok", "status": "PASS", "detail": "ok", "elapsed_ms": 5.0}],
                },
            ),
        ):
            rc = doctor_cmd.cmd_doctor(self._make_args(repo, plugins, out))

        assert rc == 1
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["ok"] is False
        by_name = {c["name"]: c for c in payload["checks"]}
        assert by_name["hooks.stripped_path_canary"]["status"] == "FAIL"

    def test_json_output_preserves_positive_float_timings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        plugins = tmp_path / "plugins"
        repo.mkdir()
        plugins.mkdir()
        out = tmp_path / "doctor.json"

        monkeypatch.setenv("FRACTALPUS_DOCTOR_TOTAL_TIMEOUT_S", "2.0")

        def v3_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
            t0 = time.perf_counter()
            time.sleep(0.01)
            dur = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "checks": [
                    {"id": "v3.timed", "status": "ok", "symptom": "ok", "duration_ms": dur}
                ],
                "exit_code": 0,
            }

        def leg_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
            t0 = time.perf_counter()
            time.sleep(0.01)
            dur = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "ok": True,
                "checks": [
                    {"name": "leg.timed", "status": "PASS", "detail": "ok", "duration_ms": dur}
                ],
            }

        import fractalpus
        import types
        from fractalpus.commands.cli_cells import doctor_checks_cell

        fake_doctor = types.ModuleType("fractalpus.doctor")
        fake_doctor.run_doctor = v3_fn  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)
        monkeypatch.setattr(fractalpus, "doctor", fake_doctor, raising=False)

        with (
            patch.object(doctor_cmd, "_get_loaded_cli_module", return_value=None),
            patch.object(doctor_checks_cell, "_run_doctor_checks", side_effect=leg_fn),
        ):
            rc = doctor_cmd.cmd_doctor(self._make_args(repo, plugins, out))

        assert rc == 0
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert isinstance(payload["elapsed_ms"], float) and payload["elapsed_ms"] > 0.0
        assert isinstance(payload["duration_ms"], float) and payload["duration_ms"] > 0.0
        by_name = {c["name"]: c for c in payload["checks"]}
        for name in ("v3.timed", "leg.timed"):
            assert isinstance(by_name[name]["elapsed_ms"], float) and by_name[name]["elapsed_ms"] > 0.0
            assert isinstance(by_name[name]["duration_ms"], float) and by_name[name]["duration_ms"] > 0.0


class TestCommonRunCache:
    """_RUN_CACHE memoization, thread safety, and invalidation."""

    def test_helpers_memoize_within_run_cache(self, tmp_path: Path) -> None:
        json_path = tmp_path / "data.json"
        json_path.write_text('{"version": "1.0.0"}\n', encoding="utf-8")
        text_path = tmp_path / "note.txt"
        text_path.write_text("hello cache", encoding="utf-8")
        plugins_dir = tmp_path / "plugins"
        plugins_dir.mkdir()

        cache: dict[str, Any] = {}
        token = _common._RUN_CACHE.set(cache)
        try:
            # _read_json caches
            data1, err1 = _common._read_json(json_path)
            assert err1 is None and data1 == {"version": "1.0.0"}
            json_path.write_text('{"version": "9.9.9"}\n', encoding="utf-8")
            data2, err2 = _common._read_json(json_path)
            assert err2 is None and data2 == {"version": "1.0.0"}

            # _sha256_file caches
            h1 = _common._sha256_file(text_path)
            text_path.write_text("mutated content", encoding="utf-8")
            h2 = _common._sha256_file(text_path)
            assert h1 == h2

            # _read_text_cached caches
            t1, terr1 = _common._read_text_cached(text_path, encoding="utf-8")
            assert terr1 is None and t1 == "mutated content"
            text_path.write_text("mutated again", encoding="utf-8")
            t2, terr2 = _common._read_text_cached(text_path, encoding="utf-8")
            assert terr2 is None and t2 == "mutated content"

            # _site_packages_dirs caches
            with patch.object(_common.site, "getsitepackages", return_value=[str(tmp_path / "sp")]) as mock_sp:
                dirs1 = _common._site_packages_dirs(plugins_dir)
                dirs2 = _common._site_packages_dirs(plugins_dir)
                assert dirs1 == dirs2
                assert mock_sp.call_count == 1
        finally:
            _common._RUN_CACHE.reset(token)

    def test_atomic_write_json_invalidates_read_json_cache(self, tmp_path: Path) -> None:
        target = tmp_path / "lock.json"
        target.write_text('{"installed_version": "1.0.0"}\n', encoding="utf-8")

        cache: dict[str, Any] = {}
        token = _common._RUN_CACHE.set(cache)
        try:
            before, err = _common._read_json(target)
            assert err is None and before == {"installed_version": "1.0.0"}
            before_sha = _common._sha256_file(target)

            _common._atomic_write_json(target, {"installed_version": "2.0.0"})

            after, err2 = _common._read_json(target)
            assert err2 is None and after == {"installed_version": "2.0.0"}
            after_sha = _common._sha256_file(target)
            assert after_sha != before_sha
        finally:
            _common._RUN_CACHE.reset(token)

    def test_run_cache_thread_safety_under_concurrent_access(self, tmp_path: Path) -> None:
        files = []
        for idx in range(8):
            p = tmp_path / f"f{idx}.json"
            p.write_text(json.dumps({"idx": idx}), encoding="utf-8")
            files.append(p)

        shared_cache: dict[str, Any] = {}
        barrier = threading.Barrier(8)

        def worker(worker_id: int) -> list[tuple[int, str]]:
            token = _common._RUN_CACHE.set(shared_cache)
            try:
                barrier.wait(timeout=5.0)
                results: list[tuple[int, str]] = []
                for p in files:
                    data, err = _common._read_json(p)
                    assert err is None
                    digest = _common._sha256_file(p)
                    _common._read_text_cached(p, encoding="utf-8")
                    _common._site_packages_dirs(tmp_path)
                    results.append((data["idx"], digest))
                return results
            finally:
                _common._RUN_CACHE.reset(token)

        with ThreadPoolExecutor(max_workers=8) as pool:
            all_results = list(pool.map(worker, range(8)))

        expected = all_results[0]
        assert len(expected) == 8
        assert all(r == expected for r in all_results[1:])


class TestEnvParityHonestyAndCache:
    """env_parity.py honestly detects drift and reuses cached manifest reads."""

    def test_semver_mismatch_detected_as_error(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "fractalpus"\nversion = "1.2.3"\n', encoding="utf-8"
        )
        plugin_dir = tmp_path / ".claude-plugin"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"name": "fractalpus", "version": "1.2.4"}), encoding="utf-8"
        )

        cache: dict[str, Any] = {}
        token = _common._RUN_CACHE.set(cache)
        try:
            check = env_parity._check_parity_release_semver(tmp_path, {"apply_fix": False})
        finally:
            _common._RUN_CACHE.reset(token)

        assert check["status"] == "error"
        assert check["evidence"]["versions"] == {
            "pyproject.toml": "1.2.3",
            ".claude-plugin/plugin.json": "1.2.4",
        }

    def test_sha256_drift_between_repo_and_plugins_dir_detected_as_error(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        plugins = tmp_path / "plugins"
        repo.mkdir()
        plugins.mkdir()
        (repo / "fractalpus.config.json").write_text('{"a": 1}\n', encoding="utf-8")
        (plugins / "fractalpus.config.json").write_text('{"a": 2}\n', encoding="utf-8")

        cache: dict[str, Any] = {}
        token = _common._RUN_CACHE.set(cache)
        try:
            check = env_parity._check_parity_live_runtime_plugin(
                repo, {"apply_fix": False, "plugins_dir": plugins}
            )
        finally:
            _common._RUN_CACHE.reset(token)

        assert check["status"] == "error"
        assert "fractalpus.config.json" in check["evidence"]["mismatches"]

    def test_ops_lock_json_version_drift_detected_as_warn(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "fractalpus"\nversion = "2.5.0"\n', encoding="utf-8"
        )
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "fractalpus.lock.json").write_text(
            json.dumps({"installed_version": "2.4.0"}), encoding="utf-8"
        )

        cache: dict[str, Any] = {}
        token = _common._RUN_CACHE.set(cache)
        try:
            check = env_parity._check_parity_ops_lock_json(tmp_path, {"apply_fix": False})
        finally:
            _common._RUN_CACHE.reset(token)

        assert check["status"] == "warn"
        assert check["evidence"]["issue"] == "version_drift"
        assert check["evidence"]["expected_version"] == "2.5.0"
        assert check["evidence"]["mismatches"] == {"installed_version": "2.4.0"}

    def test_release_semver_and_ops_lock_reuse_cached_manifest_reads(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "fractalpus"\nversion = "3.0.0"\n', encoding="utf-8"
        )
        (tmp_path / "plugin.json").write_text(
            json.dumps({"name": "fractalpus", "version": "3.0.0"}), encoding="utf-8"
        )
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "fractalpus.lock.json").write_text(
            json.dumps({"installed_version": "3.0.0"}), encoding="utf-8"
        )

        text_reads: list[Path] = []
        json_reads: list[Path] = []
        orig_read_text = env_parity._read_text_cached
        orig_read_json = env_parity._read_json

        def spy_read_text(path: Path, encoding: str = "utf-8") -> tuple[str | None, str | None]:
            text_reads.append(path)
            return orig_read_text(path, encoding=encoding)

        def spy_read_json(path: Path) -> tuple[Any | None, str | None]:
            json_reads.append(path)
            return orig_read_json(path)

        cache: dict[str, Any] = {}
        token = _common._RUN_CACHE.set(cache)
        try:
            with (
                patch.object(env_parity, "_read_text_cached", side_effect=spy_read_text),
                patch.object(env_parity, "_read_json", side_effect=spy_read_json),
            ):
                semver_check = env_parity._check_parity_release_semver(tmp_path, {"apply_fix": False})
                lock_check = env_parity._check_parity_ops_lock_json(tmp_path, {"apply_fix": False})
        finally:
            _common._RUN_CACHE.reset(token)

        assert semver_check["status"] == "ok"
        assert lock_check["status"] == "ok"
        assert text_reads.count(tmp_path / "pyproject.toml") == 1
        assert json_reads.count(tmp_path / "plugin.json") == 1
        assert json_reads.count(ops / "fractalpus.lock.json") == 1
