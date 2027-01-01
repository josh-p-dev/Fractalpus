"""Behavioral & adversarial tests for GK-3 (#9126 / Discussion #9117).

Covers:
1. Upgrade-window sentinel suppression of transient mid-upgrade ModuleNotFoundError writes.
2. Live importlib.import_module re-import auto-resolve into degraded_organs.resolved.jsonl.
3. Doctor native_shadow_check duplicate fractalpus/fractalpus-native PATH-shadow warnings.
4. gh_issue_living_spec_fetch bounded exponential-backoff retry on TLS timeout & fast-fail on HTTP 401.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus_cells import budget_circuit_cell
from fractalpus.doctor_cells.native_shadow_check import audit_native_path_shadow
from fractalpus.vitals.degraded_organs_auto_resolver import (
    UPGRADE_SENTINEL_FILENAME,
    UPGRADE_WINDOW_ENV_VAR,
    auto_resolve_degraded_organs,
    is_upgrade_window_active,
    should_suppress_transient_degraded_write,
    upgrade_window_sentinel,
)
from fractalpus.vitals.degraded_organs_drilldown import (
    collect_degraded_organs_drilldown,
)


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n",
        encoding="utf-8",
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class TestUpgradeWindowSentinelSuppression:
    def test_sentinel_context_suppresses_transient_mid_upgrade_writes(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        assert not is_upgrade_window_active(ops_dir, env={})
        assert not should_suppress_transient_degraded_write(
            "fractalpus._paths",
            "ModuleNotFoundError",
            "No module named 'fractalpus._paths'",
            ops_dir=ops_dir,
            env={},
        )

        with upgrade_window_sentinel(ops_dir) as sentinel_path:
            assert sentinel_path.name == UPGRADE_SENTINEL_FILENAME
            assert sentinel_path.is_file()
            assert is_upgrade_window_active(ops_dir, env={})

            for mod in ("fractalpus._paths", "calibration", "bus_parallel"):
                assert should_suppress_transient_degraded_write(
                    mod,
                    "ModuleNotFoundError",
                    f"No module named '{mod}'",
                    ops_dir=ops_dir,
                    env={},
                )

            # Non-import errors or unrelated broken modules must NOT be suppressed.
            assert not should_suppress_transient_degraded_write(
                "fractalpus._paths",
                "RuntimeError",
                "disk full",
                ops_dir=ops_dir,
                env={},
            )
            assert not should_suppress_transient_degraded_write(
                "totally_unrelated_organ",
                "ModuleNotFoundError",
                "No module named 'totally_unrelated_organ'",
                ops_dir=ops_dir,
                env={},
            )

        assert not (ops_dir / UPGRADE_SENTINEL_FILENAME).exists()
        assert not is_upgrade_window_active(ops_dir, env={})

    def test_env_flag_activates_upgrade_window(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        assert is_upgrade_window_active(ops_dir, env={UPGRADE_WINDOW_ENV_VAR: "1"})
        assert should_suppress_transient_degraded_write(
            "bus_parallel",
            "ModuleNotFoundError",
            "No module named 'bus_parallel'",
            ops_dir=ops_dir,
            env={UPGRADE_WINDOW_ENV_VAR: "true"},
        )


class TestLiveReimportAutoResolver:
    def test_live_reimport_moves_healed_entries_and_keeps_broken_active(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        degraded_path = ops_dir / "degraded_organs.jsonl"
        _write_jsonl(
            degraded_path,
            [
                {
                    "organ": "json_healed_organ",
                    "error_type": "ModuleNotFoundError",
                    "error": "No module named 'json'",
                },
                {
                    "organ": "broken_missing_organ",
                    "error_type": "ModuleNotFoundError",
                    "error": "No module named 'fractalpus._definitely_missing_gk3_mod'",
                },
                {
                    "organ": "runtime_alarm_organ",
                    "error_type": "RuntimeError",
                    "error": "upstream timeout",
                },
            ],
        )

        fixed_now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        result = auto_resolve_degraded_organs(ops_dir, now_utc=fixed_now, env={})

        assert result.resolved_count == 1
        assert result.resolved_organs == ("json_healed_organ",)
        assert result.active_count == 2
        assert set(result.active_organs) == {"broken_missing_organ", "runtime_alarm_organ"}

        resolved_rows = _read_jsonl(ops_dir / "degraded_organs.resolved.jsonl")
        assert len(resolved_rows) == 1
        assert resolved_rows[0]["organ"] == "json_healed_organ"
        assert resolved_rows[0]["resolved"] is True
        assert resolved_rows[0]["resolved_utc"] == "2027-01-01T12:00:00Z"
        assert resolved_rows[0]["resolution_reason"] == "live_reimport_verified"
        assert resolved_rows[0]["verified_module"] == "json"

        active_rows = _read_jsonl(degraded_path)
        assert [r["organ"] for r in active_rows] == [
            "broken_missing_organ",
            "runtime_alarm_organ",
        ]

    def test_drilldown_wires_auto_resolve_and_upgrade_suppression(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        degraded_path = ops_dir / "degraded_organs.jsonl"
        _write_jsonl(
            degraded_path,
            [
                {
                    "organ": "fractalpus._paths",
                    "error_type": "ModuleNotFoundError",
                    "error": "No module named 'fractalpus._paths'",
                },
                {
                    "organ": "json_healed",
                    "error_type": "ModuleNotFoundError",
                    "error": "No module named 'json'",
                },
                {
                    "organ": "still_broken",
                    "error_type": "ModuleNotFoundError",
                    "error": "No module named 'nonexistent_gk3_organ_xyz'",
                },
            ],
        )

        # During upgrade window (read-only), transient fractalpus._paths is suppressed.
        with upgrade_window_sentinel(ops_dir):
            diags_during_upgrade = collect_degraded_organs_drilldown(ops_dir=ops_dir)
            names_during = {d.organ_name for d in diags_during_upgrade}
            assert "fractalpus._paths" not in names_during
            assert "still_broken" in names_during

        # Outside upgrade window with auto_resolve=True, json_healed is resolved and moved.
        diags_after = collect_degraded_organs_drilldown(ops_dir=ops_dir, auto_resolve=True)
        names_after = {d.organ_name for d in diags_after}
        assert "json_healed" not in names_after
        assert "still_broken" in names_after
        assert (ops_dir / "degraded_organs.resolved.jsonl").is_file()


class TestDoctorPathShadowDuplicateDetection:
    def test_warns_on_duplicate_fractalpus_and_native_binaries_on_path(self, tmp_path: Path) -> None:
        dir_a = tmp_path / "bin_a"
        dir_b = tmp_path / "bin_b"
        dir_a.mkdir()
        dir_b.mkdir()

        wrapper_a = dir_a / "fractalpus.exe"
        wrapper_b = dir_b / "fractalpus.exe"
        native_a = dir_a / "fractalpus-native.exe"
        native_b = dir_b / "fractalpus-native.exe"

        payload = b"X" * 4096
        wrapper_a.write_bytes(payload)
        wrapper_b.write_bytes(payload)
        native_a.write_bytes(payload)
        native_b.write_bytes(payload)

        path_env = os.pathsep.join([str(dir_a), str(dir_b)])
        report = audit_native_path_shadow(path_env=path_env, probe_version=False)

        assert report["status"] == "warn"
        assert report["severity"] == "WARN"
        symptom = report["symptom"]
        assert str(wrapper_a) in symptom
        assert str(wrapper_b) in symptom
        assert str(native_a) in symptom
        assert str(native_b) in symptom
        assert len(report["evidence"]["duplicate_wrappers"]) == 2
        assert len(report["evidence"]["duplicate_natives"]) == 2

    def test_clean_single_wrapper_on_path_is_ok(self, tmp_path: Path) -> None:
        dir_a = tmp_path / "bin_a"
        dir_a.mkdir()
        (dir_a / "fractalpus.exe").write_bytes(b"X" * 4096)

        report = audit_native_path_shadow(path_env=str(dir_a), probe_version=False)
        assert report["status"] == "ok"
        assert report["evidence"]["duplicate_wrappers"] == []
        assert report["evidence"]["duplicate_natives"] == []


class TestGhIssueLivingSpecFetchRetryAnd401:
    def test_retries_transient_tls_timeout_and_succeeds_on_recovery(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls: list[list[str]] = []
        sleeps: list[float] = []
        degraded_calls: list[tuple[str, Any, str]] = []

        def fake_run_gh(args: list[str]) -> str:
            calls.append(args)
            if len(calls) < 3:
                raise RuntimeError("Post https://api.github.com/graphql: net/http: TLS handshake timeout")
            return json.dumps(
                {
                    "number": 9126,
                    "state": "OPEN",
                    "title": "GK-3 Cure",
                    "body": "## Summary\nDetailed living spec body with acceptance criteria.",
                    "labels": [],
                }
            )

        def fake_record_degraded(organ: str, exc: Any, *, context: str = "", **kwargs: Any) -> None:
            degraded_calls.append((organ, exc, context))

        monkeypatch.setattr(budget_circuit_cell.gh_board, "run_gh", fake_run_gh)
        monkeypatch.setattr(budget_circuit_cell, "record_degraded_organ", fake_record_degraded)

        result = budget_circuit_cell._fetch_issue_metadata(
            "josh-p-dev/Fractalpus",
            "9126",
            cwd=tmp_path,
            max_attempts=3,
            base_delay_s=0.25,
            max_delay_s=2.0,
            sleep_fn=sleeps.append,
        )

        assert result is not None
        assert result["number"] == 9126
        assert len(calls) == 3
        assert sleeps == [0.25, 0.5]
        assert degraded_calls == []

    def test_http_401_fails_fast_with_gh_auth_login_hint(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls: list[list[str]] = []
        sleeps: list[float] = []
        degraded_calls: list[tuple[str, Any, str]] = []

        def fake_run_gh(args: list[str]) -> str:
            calls.append(args)
            raise RuntimeError("HTTP 401: Bad credentials (https://api.github.com/graphql)")

        def fake_record_degraded(organ: str, exc: Any, *, context: str = "", **kwargs: Any) -> None:
            degraded_calls.append((organ, exc, context))

        monkeypatch.setattr(budget_circuit_cell.gh_board, "run_gh", fake_run_gh)
        monkeypatch.setattr(budget_circuit_cell, "record_degraded_organ", fake_record_degraded)

        result = budget_circuit_cell._fetch_issue_metadata(
            "josh-p-dev/Fractalpus",
            "9126",
            cwd=tmp_path,
            max_attempts=3,
            base_delay_s=0.25,
            sleep_fn=sleeps.append,
        )

        assert result is None
        assert len(calls) == 1
        assert sleeps == []
        assert len(degraded_calls) == 1
        organ, _exc, ctx = degraded_calls[0]
        assert organ == "gh_issue_living_spec_fetch"
        assert "gh auth login" in ctx
