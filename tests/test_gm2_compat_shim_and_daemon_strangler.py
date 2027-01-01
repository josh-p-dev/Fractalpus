"""Behavioral parity and structural invariant tests for GM-2 (#9143) strangler decomposition."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.autopilot import daemon_supervisor
from fractalpus.release_train import compat_shim
from fractalpus.strangler_cells import (
    compat_shim_retired_helpers as cs_helpers,
)
from fractalpus.strangler_cells import (
    daemon_supervisor_helpers as ds_helpers,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _git_line_count(ref: str, rel_path: str) -> int:
    proc = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return len(proc.stdout.splitlines())


def test_strangler_cells_under_800_loc_and_god_files_reduced() -> None:
    cs_cell = REPO_ROOT / "fractalpus" / "strangler_cells" / "compat_shim_retired_helpers.py"
    ds_cell = REPO_ROOT / "fractalpus" / "strangler_cells" / "daemon_supervisor_helpers.py"
    compat_path = REPO_ROOT / "fractalpus" / "release_train" / "compat_shim.py"
    daemon_path = REPO_ROOT / "fractalpus" / "autopilot" / "daemon_supervisor.py"

    assert _line_count(cs_cell) < 800
    assert _line_count(ds_cell) < 800
    assert _line_count(compat_path) < _git_line_count(
        "origin/main", "fractalpus/release_train/compat_shim.py"
    )
    assert _line_count(daemon_path) < _git_line_count(
        "origin/main", "fractalpus/autopilot/daemon_supervisor.py"
    )


def test_strangler_cells_invariants_and_untouched_init() -> None:
    cs_cell = REPO_ROOT / "fractalpus" / "strangler_cells" / "compat_shim_retired_helpers.py"
    ds_cell = REPO_ROOT / "fractalpus" / "strangler_cells" / "daemon_supervisor_helpers.py"
    for cell_path in (cs_cell, ds_cell):
        text = cell_path.read_text(encoding="utf-8")
        # Strip module docstring when checking runtime tokens
        body = text.split('"""', 2)[-1] if text.startswith('"""') else text
        assert "datetime.UTC" not in body
        assert "HARD_CAP_" not in body
        assert "MAX_WORKERS" not in body

    assert "fractalpus.fs_atomic" in ds_cell.read_text(encoding="utf-8")

    # Verify __init__.py has zero diff against origin/main
    diff = subprocess.run(
        ["git", "diff", "origin/main", "--", "fractalpus/strangler_cells/__init__.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert diff.stdout.strip() == ""


def test_compat_shim_helpers_zero_circular_import() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import fractalpus.strangler_cells.compat_shim_retired_helpers; "
                "assert 'fractalpus.release_train.compat_shim' not in sys.modules"
            ),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_daemon_supervisor_helpers_zero_circular_import() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import fractalpus.strangler_cells.daemon_supervisor_helpers; "
                "assert 'fractalpus.autopilot.daemon_supervisor' not in sys.modules"
            ),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# compat_shim_retired_helpers parity tests
# ---------------------------------------------------------------------------


def test_compat_tag_and_pyproject_version_parity(tmp_path: Path) -> None:
    assert cs_helpers.normalize_tag_version("v1.2.3") == "1.2.3"
    assert compat_shim._normalize_tag_version("v1.2.3") == "1.2.3"
    assert cs_helpers.normalize_tag_version(None) is None
    assert compat_shim._normalize_tag_version("") is None

    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "2.3.4"\n', encoding="utf-8")
    direct = cs_helpers.read_pyproject_version(
        tmp_path,
        version_re=compat_shim.PYPROJECT_VERSION_RE,
        validate_semver_fn=compat_shim.validate_semver,
    )
    assert direct == "2.3.4"
    assert compat_shim._read_pyproject_version(tmp_path) == "2.3.4"


def test_compat_wheel_and_artifact_identity_parity(tmp_path: Path) -> None:
    whl = tmp_path / "demo-1.0.0-py3-none-any.whl"
    payload = b"wheel-bytes"
    whl.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    direct = cs_helpers.compute_wheel_artifact_identity(
        wheel_dir=tmp_path,
        public_wheel_sha256=digest.upper(),
    )
    wrapped = compat_shim.compute_wheel_artifact_identity(
        wheel_dir=tmp_path,
        public_wheel_sha256=digest.upper(),
    )
    assert direct == wrapped
    assert wrapped["matches_public"] is True

    miss = compat_shim.compute_wheel_artifact_identity(
        wheel_dir=tmp_path,
        public_wheel_sha256="0" * 64,
    )
    assert miss["matches_public"] is False

    id_direct = cs_helpers.compute_artifact_identity(
        head_sha="abc",
        pyproject_version="1.2.3",
        branch="main",
        latest_tag="v1.2.3",
        tag_commit_sha="abc",
        ahead_by=0,
        behind_by=0,
    )
    id_wrapped = compat_shim.compute_artifact_identity(
        head_sha="abc",
        pyproject_version="1.2.3",
        branch="main",
        latest_tag="v1.2.3",
        tag_commit_sha="abc",
        ahead_by=0,
        behind_by=0,
    )
    assert id_direct == id_wrapped
    assert id_wrapped["aligned"] is True


def test_compat_parsers_and_export_telemetry_parity() -> None:
    p_status_direct = cs_helpers.build_status_parser().parse_args(["--json", "--allow-not-ready"])
    p_status_wrap = compat_shim.build_status_parser().parse_args(["--json", "--allow-not-ready"])
    assert vars(p_status_direct) == vars(p_status_wrap)

    p_main_direct = cs_helpers.build_release_train_parser(
        default_timeout=compat_shim.DEFAULT_SUBPROCESS_TIMEOUT
    ).parse_args(["--version", "1.2.3", "--dry-run", "--json"])
    p_main_wrap = compat_shim.build_parser().parse_args(["--version", "1.2.3", "--dry-run", "--json"])
    assert vars(p_main_direct) == vars(p_main_wrap)

    res = compat_shim.ReleaseTrainResult(
        ok=True,
        state=compat_shim.ReleaseState.DONE,
        version="1.2.3",
        tag="v1.2.3",
        release_branch="release/v1.2.3",
        commit_sha="deadbeef",
        timings_ms={"build": 10.0},
        events=[{"stage": "build"}],
    )
    exported = compat_shim.export_stage_telemetry(res)
    exported_direct = cs_helpers.export_result_stage_telemetry(
        res,
        state_enum=compat_shim.ReleaseState,
    )
    assert exported == exported_direct
    exported["timings_ms"]["build"] = 999.0
    assert res.timings_ms["build"] == 10.0


def test_compat_keyring_and_verify_manifest_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    kr_path = tmp_path / "keyring.json"
    kr_path.write_text(json.dumps({"keys": {"k1": "s1"}}), encoding="utf-8")
    kr_direct = cs_helpers.load_keyring_from_json(kr_path)
    kr_wrap = compat_shim._load_keyring_from_json(kr_path)
    assert type(kr_direct) is type(kr_wrap)
    assert vars(kr_direct) == vars(kr_wrap)

    bad_kr = tmp_path / "bad.json"
    bad_kr.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="object"):
        compat_shim._load_keyring_from_json(bad_kr)

    dist = tmp_path / "dist"
    dist.mkdir()
    asset = "fractalpus-native-linux-x86_64"
    bin_file = dist / asset
    bin_file.write_bytes(b"native-binary")
    sha = hashlib.sha256(b"native-binary").hexdigest()
    (dist / "SHA256SUMS.txt").write_text(f"{sha}  {asset}\n", encoding="utf-8")

    vr = compat_shim.verify_native_blood_release_manifest(dist, asset_name=asset)
    assert isinstance(vr, compat_shim.DualModeVerificationResult)
    assert vr.verified is True
    assert vr.tampered is False
    assert vr.fallback_mode == "native"

    args = compat_shim.build_parser().parse_args(["--verify-dist", str(dist), "--json"])
    assert compat_shim._verify_dist_cli(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["artifacts_checked"] == 1

    # Absent binary returns python fallback cleanly
    missing = compat_shim.verify_native_blood_release_manifest(
        dist,
        asset_name="fractalpus-native-macos-arm64",
    )
    assert missing.verified is False
    assert missing.tampered is False
    assert missing.reason == "binary_absent"


# ---------------------------------------------------------------------------
# daemon_supervisor_helpers parity tests
# ---------------------------------------------------------------------------


def test_daemon_presets_and_silent_popen_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ds_helpers.resolve_preset_subsystems("watchdog") == ["heartbeat", "cerebellum"]
    assert daemon_supervisor.resolve_preset_subsystems("watchdog") == ["heartbeat", "cerebellum"]
    assert daemon_supervisor.resolve_preset_subsystems("full") is None

    with pytest.raises(ValueError, match="Unknown autopilot preset"):
        daemon_supervisor.resolve_preset_subsystems("nonexistent")
    with pytest.raises(ValueError, match="Cannot specify both"):
        daemon_supervisor.resolve_preset_subsystems("safe", ["heartbeat"])

    monkeypatch.delenv("FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", raising=False)
    kw_direct = ds_helpers.apply_silent_popen_kwargs({"creationflags": 0})
    kw_wrap = daemon_supervisor._apply_silent_popen_kwargs({"creationflags": 0})
    assert kw_direct["creationflags"] == kw_wrap["creationflags"]

    assert daemon_supervisor._apply_silent_popen_kwargs({"allow_console_window": True}) == {}


def test_daemon_background_priority_and_windowless_exe() -> None:
    non_win = daemon_supervisor.apply_windows_background_priority(platform="linux")
    assert non_win["applied"] is False
    assert non_win["reason"] == "non_windows"

    class _FakeK32:
        def __init__(self, first: bool, second: bool) -> None:
            self._responses = [first, second]

        def GetCurrentProcess(self) -> int:
            return 1

        def SetPriorityClass(self, _handle: int, _cls: int) -> bool:
            return self._responses.pop(0)

    bg = daemon_supervisor.apply_windows_background_priority(kernel32=_FakeK32(True, True))
    assert bg["applied"] is True
    assert bg["background_mode"] is True

    fb = ds_helpers.apply_windows_background_priority(kernel32=_FakeK32(False, True))
    assert fb["applied"] is True
    assert fb["reason"] == "below_normal_fallback"

    exe = daemon_supervisor._resolve_windowless_executable("some_tool.exe")
    assert exe == "some_tool.exe"


def test_daemon_fingerprint_and_shift_cards_parity(tmp_path: Path) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    (shifts / "active.json").write_text(json.dumps({"status": "active"}), encoding="utf-8")
    (shifts / "done.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (shifts / "note.md").write_text("# active", encoding="utf-8")
    (shifts / ".hidden.json").write_text("{}", encoding="utf-8")

    assert ds_helpers.count_active_shift_cards(shifts) == 2
    assert daemon_supervisor._count_active_shift_cards(shifts) == 2
    assert daemon_supervisor._count_active_shift_cards(None) == 0

    fp_direct = ds_helpers.compute_repo_activity_fingerprint(tmp_path, shifts_dir=shifts)
    fp_wrap = daemon_supervisor._compute_repo_activity_fingerprint(tmp_path, shifts_dir=shifts)
    assert fp_direct == fp_wrap


def test_daemon_atomic_write_read_and_transient_error_parity(tmp_path: Path) -> None:
    assert daemon_supervisor._is_transient_windows_replace_error(PermissionError("locked")) is True
    assert ds_helpers.is_transient_windows_replace_error(ValueError("not-os")) is False

    target = tmp_path / "state.json"
    daemon_supervisor._atomic_write_json(target, {"b": 2, "a": 1})
    assert daemon_supervisor._read_json(target, {}) == {"a": 1, "b": 2}
    assert daemon_supervisor._read_json(tmp_path / "missing.json", {"d": 0}) == {"d": 0}

    calls = {"replace": 0, "sleep": 0}

    def _flaky_replace(src: str | Path, dst: str | Path) -> None:
        calls["replace"] += 1
        if calls["replace"] == 1:
            raise PermissionError("busy")
        Path(src).replace(dst)

    def _record_sleep(_sec: float) -> None:
        calls["sleep"] += 1

    target2 = tmp_path / "retry.json"
    daemon_supervisor._atomic_write_json(
        target2,
        {"ok": True},
        replace_fn=_flaky_replace,
        sleep_fn=_record_sleep,
    )
    assert calls == {"replace": 2, "sleep": 1}
    assert json.loads(target2.read_text(encoding="utf-8")) == {"ok": True}


def test_daemon_backpressure_lease_health_and_config_helpers() -> None:
    bp = ds_helpers.evaluate_backpressure_payload(
        {
            "can_spawn": False,
            "free_ram_gb": 1.0,
            "min_ram_headroom_gb": 2.0,
            "cpu_percent": 40.0,
            "retry_after_sec": 0.0,
            "active_worktrees": 2,
        },
        min_ram_headroom_default=2.0,
        cpu_pause_threshold=90.0,
        interval_seconds=5.0,
        evaluate_wave_admission_fn=lambda **kw: {"ok": False, **kw},
    )
    assert bp["throttled"] is True
    assert bp["reason"] == "ram_below_headroom"
    assert bp["backoff_sec"] >= 5.0

    snap = ds_helpers.build_lease_health_snapshot(
        {
            "heartbeat": {
                "t0_mono": 10.0,
                "lease_ttl_s": 20.0,
                "lease_expires_mono": 30.0,
                "process": None,
                "evicted": False,
            }
        },
        {"heartbeat": 1},
        {"heartbeat": {"reason": "expired"}},
        now_mono=15.0,
        ttl_for_subsystem_fn=lambda _name: 60.0,
    )
    assert snap["total_evicted"] == 1
    assert snap["active_leases"]["heartbeat"]["lease_elapsed_s"] == 5.0
    assert snap["active_leases"]["heartbeat"]["lease_remaining_s"] == 15.0
    assert snap["active_leases"]["heartbeat"]["expired"] is False

    cfg = {
        "autopilot": {
            "ci_triage_v2": False,
            "subsystems": {"reopen_radar": False},
        },
        "auto_upgrade": {"enabled": False},
    }
    assert ds_helpers.is_subsystem_disabled_by_config("ci_triage", cfg) == (
        True,
        "autopilot.ci_triage_v2=false",
    )
    assert ds_helpers.is_subsystem_disabled_by_config("reopen_radar", cfg) == (
        True,
        "autopilot.subsystems.reopen_radar=false",
    )
    assert ds_helpers.is_subsystem_disabled_by_config("downstream_auto_upgrade", cfg) == (
        True,
        "auto_upgrade.enabled=false",
    )
    assert ds_helpers.is_subsystem_disabled_by_config("heartbeat", cfg) == (False, "")
