"""Comprehensive behavioral tests for the Fractalpus-native Bloodshot tool."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.bloodshot_runtime import (
    _build_process_env,
    audit_path,
    build_run_plan,
    execute_scaffold,
    is_gpu_trace_output,
    is_valid_film_name,
    query_parity,
    run_doctor,
    run_sync,
)
from fractalpus.commands import get_command_spec
from fractalpus.native_blood_runner import audit_crate

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "bloodshot", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def test_command_cell_registered_and_cli_help() -> None:
    spec = get_command_spec("bloodshot")
    assert spec is not None
    assert spec.passthrough is True

    res_help = _run_cli("--help", "--engine", "python")
    assert res_help.returncode == 0
    assert "doctor" in res_help.stdout
    assert "audit" in res_help.stdout

    res_ver = _run_cli("--version", "--engine", "python")
    assert res_ver.returncode == 0
    assert "fractalpus_bloodshot 0.1.0" in res_ver.stdout

    res_health = _run_cli("health", "--json", "--engine", "python")
    assert res_health.returncode == 0
    body = json.loads(res_health.stdout)
    assert body["ok"] is True
    assert body["unsafe_free"] is True
    assert body["blood_doctor_blocked"] is True
    assert body["engine"] == "python_fallback"


def test_parity_topics_and_json_contract() -> None:
    all_rep = query_parity("all")
    assert all_rep["ok"] is True
    assert all_rep["count"] >= 20

    res = _run_cli("parity", "--topic", "optics", "--json", "--engine", "python")
    assert res.returncode == 0
    data = json.loads(res.stdout)
    ids = {e["id"] for e in data["entries"]}
    assert "OPT-01" in ids
    assert "OPT-02" in ids


def test_audit_detects_errors_and_warnings_and_skips_comments(tmp_path: Path) -> None:
    bad = tmp_path / "bad.blood"
    bad.write_bytes(
        (
            "let a = alpha_map\n"
            "let b = holdout\n"
            "let c = std.Unsafe\n"
            "run blood doctor\n"
            "let p = Pane3D {}\n"
            "let s = push_scrim(reflection_set: 1u32)\n"
            "let m = MaterialMasks3D {}\n"
            "let w = Weathering {}\n"
            "let t = triplanar_scale\n"
            "let v = Vol3D {}\n"
            "let g = SphereCloud3D {}\n"
            "let lf = linear_filter\n"
            "let sm = Smoothstep(0.0, 1.0)\n"
            "let air = Air3D {}\n"
            "let sky = bake_physical_sky()\n"
            "let d = directional()\n"
            "let e = emission: 1.0\n"
            "let cl = xs.map |x| x + 1\n"
        ).encode("utf-8")
    )
    rep = audit_path(bad, "portable")
    assert rep["ok"] is False
    rules = {f["rule_id"] for f in rep["findings"]}
    for expected in (
        "BS001", "BS002", "BS003", "BS004", "BS005", "BS006", "BS007", "BS008",
        "BS009", "BS010", "BS011", "BS012", "BS013", "BS016", "BS017", "BS018",
    ):
        assert expected in rules, f"Missing rule {expected} in {rules}"

    # CRLF detection (BS014)
    crlf = tmp_path / "crlf.blood"
    crlf.write_bytes(b"namespace bloodshot.demo\r\npub fn main() -> u8 { 0u8 }\r\n")
    r_crlf = audit_path(crlf, "portable")
    assert r_crlf["ok"] is False
    assert "BS014" in {f["rule_id"] for f in r_crlf["findings"]}

    # Comment-skipping anti-false-positive
    commented = tmp_path / "clean.blood"
    commented.write_bytes(
        b"// Avoid alpha_map, holdout, std.Unsafe, blood doctor\npub fn main() -> u8 { 0u8 }\n"
    )
    r_clean = audit_path(commented, "portable")
    assert r_clean["ok"] is True
    assert r_clean["errors"] == 0
    assert r_clean["warnings"] == 0

    # macOS target allows MetalRT features
    mac_rep = audit_path(bad, "macos")
    mac_rules = {f["rule_id"] for f in mac_rep["findings"]}
    assert "BS001" not in mac_rules
    assert "BS002" not in mac_rules

    # Nested subdir inside film dir (BS015)
    film_dir = tmp_path / "nested_film"
    (film_dir / "sub").mkdir(parents=True)
    (film_dir / "main.blood").write_bytes(b"pub fn main() -> u8 { 0u8 }\n")
    r_nested = audit_path(film_dir, "portable")
    assert r_nested["ok"] is False
    assert "BS015" in {f["rule_id"] for f in r_nested["findings"]}


@pytest.mark.parametrize("kind", ["2d", "3d", "multifile"])
def test_scaffold_roundtrip_passes_audit_cleanly(tmp_path: Path, kind: str) -> None:
    assert is_valid_film_name("spitfire_demo") is True
    assert is_valid_film_name("../escape") is False
    assert is_valid_film_name("BadName") is False

    rep = execute_scaffold("demo_film", kind=kind, out_dir=str(tmp_path / "films"), dry_run=False)
    assert rep["ok"] is True
    target = tmp_path / "films" / ("demo_film" if kind == "multifile" else "demo_film.blood")
    aud = audit_path(target, "portable")
    assert aud["ok"] is True
    assert aud["errors"] == 0
    assert aud["warnings"] == 0


def test_sync_manifest_crlf_normalization_and_nested_rejection(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    bs = repo / "vendor" / "bloodshot"
    films = repo / "films"
    films.mkdir(parents=True)
    (repo / ".git/modules/vendor/bloodshot/info").mkdir(parents=True)
    (repo / ".git/modules/vendor/bloodshot/info/exclude").write_text(
        "src/examples/studies/\n", encoding="utf-8"
    )
    (films / "alpha.blood").write_bytes(b"namespace bloodshot.alpha\r\npub fn main() -> u8 { 0u8 }\r\n")

    # Dry-run writes nothing
    dry = run_sync(str(repo), str(bs), dry_run=True)
    assert dry["ok"] is True
    assert dry["synced_count"] == 1
    assert dry["crlf_normalized_count"] == 1
    assert dry["exclude_configured"] is True
    assert not (bs / "src/examples/studies/alpha.blood").exists()

    # Real sync normalizes CRLF -> LF
    live = run_sync(str(repo), str(bs), dry_run=False)
    assert live["ok"] is True
    synced_bytes = (bs / "src/examples/studies/alpha.blood").read_bytes()
    assert b"\r" not in synced_bytes

    # Remove alpha and re-sync -> cleans up stale entry
    (films / "alpha.blood").unlink()
    clean = run_sync(str(repo), str(bs), dry_run=False)
    assert clean["ok"] is True
    assert clean["removed_entries"] == ["alpha.blood"]
    assert not (bs / "src/examples/studies/alpha.blood").exists()

    # Nested subdir inside film dir is rejected before writing
    bad_film = films / "bad_multi"
    (bad_film / "sub").mkdir(parents=True)
    (bad_film / "main.blood").write_bytes(b"pub fn main() -> u8 { 0u8 }\n")
    rej = run_sync(str(repo), str(bs), dry_run=False)
    assert rej["ok"] is False
    assert any("Nested subdirectory" in e for e in rej["errors"])


def test_doctor_probes_std_store_and_privacy_without_blood_doctor(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    bs = repo / "vendor" / "bloodshot"
    (bs / "scripts").mkdir(parents=True)
    (bs / "scripts/bloodshot").write_bytes(b"#!/usr/bin/env bash\necho ok\n")
    (bs / "scripts/measure").write_bytes(b"#!/usr/bin/env bash\necho measure\n")
    (bs / "pkg/abi").mkdir(parents=True)
    (bs / "pkg/abi/package.blood").write_bytes(b"Package { name: \"abi\" }\n")
    (repo / ".gitignore").write_text("renders/\n*.mp4\n*.exr\n*.wav\nmoodboards/\n", encoding="utf-8")

    rep = run_doctor(str(repo), str(bs))
    assert rep["blood_doctor_blocked"] is True
    by_id = {c["id"]: c for c in rep["checks"]}
    assert by_id["bloodshot_lf"]["status"] == "pass"
    assert by_id["bloodshot_measure"]["status"] == "pass"
    assert by_id["gitignore_privacy"]["status"] == "pass"


def test_runner_plan_measure_crop_warning_and_gpu_detection() -> None:
    assert is_gpu_trace_output("trace: wgpu (Vulkan RTX 4070)") is True
    assert is_gpu_trace_output("compute: Vulkan") is True
    assert is_gpu_trace_output("trace: cpu fallback") is False

    plan_m = build_run_plan("measure", ".", "vendor/bloodshot", ["compare", "a.png", "b.png"], dry_run=True)
    assert plan_m["ok"] is True
    assert plan_m["subcommand"] == "measure"
    if os.name == "nt":
        assert plan_m["routed_via_git_bash"] is True
        assert plan_m["args"][0].replace("\\", "/").endswith("scripts/measure")

    plan_crop = build_run_plan(
        "frame", ".", "vendor/bloodshot", ["demo", "0", "--crop", "0,0,100,100", "--scale", "2"],
        require_gpu=True,
        dry_run=True,
    )
    assert plan_crop["ok"] is True
    assert plan_crop["require_gpu"] is True
    assert any("full frame" in w for w in plan_crop["warnings"])

    if os.name == "nt":
        blocked = build_run_plan("blood", ".", "vendor/bloodshot", ["doctor"], dry_run=True)
        assert blocked["ok"] is False
        assert "Hazard Guard #7" in blocked["error"]


def test_native_bloodshot_crate_has_zero_unsafe() -> None:
    crate = REPO_ROOT / "fractalpus-native" / "bloodshot"
    assert crate.is_dir()
    audit = audit_crate(crate)
    assert audit["unsafe_violations"] == []
    assert audit["files_scanned"] >= 7


def test_process_env_and_no_sync_flag(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    bs = repo / "vendor" / "bloodshot"
    win_bin = bs / "target" / "win" / "bin"
    win_bin.mkdir(parents=True)

    orig_environ = dict(os.environ)
    env = _build_process_env(str(repo), str(bs), require_gpu=True)

    assert env["BLOODSHOT_GPU_INFO"] == "1"
    assert "BLOOD_DB" in env
    if os.name == "nt":
        path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
        assert env[path_key].startswith(str(win_bin))
    assert dict(os.environ) == orig_environ

    res = _run_cli(
        "verify",
        "demo",
        "--repo",
        str(repo),
        "--bloodshot-dir",
        str(bs),
        "--no-sync",
        "--dry-run",
        "--json",
        "--engine",
        "python",
    )
    assert res.returncode == 0
    data = json.loads(res.stdout)
    assert data["ok"] is True


def test_resolve_native_binary_path_and_std_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fractalpus.commands.bloodshot_cmd as bloodshot_cmd

    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "cwd"
    fake_py_dir = tmp_path / "pybin"
    fake_bin_dir = tmp_path / "pathbin"
    fake_repo_root = tmp_path / "empty_repo"
    for d in (fake_home, fake_cwd, fake_py_dir, fake_bin_dir, fake_repo_root):
        d.mkdir(parents=True)

    suffix = ".exe" if os.name == "nt" else ""
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.chdir(fake_cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(sys, "executable", str(fake_py_dir / f"python{suffix}"))
    monkeypatch.setattr(bloodshot_cmd, "__file__", str(fake_repo_root / "fractalpus" / "commands" / "bloodshot_cmd.py"))

    # 1. PATH discovery resolves fractalpus-native when env and local dirs are empty
    path_exe = fake_bin_dir / f"fractalpus-native{suffix}"
    path_exe.write_bytes(b"fake")
    monkeypatch.setattr(bloodshot_cmd.shutil, "which", lambda name: str(path_exe) if name == "fractalpus-native" else None)
    resolved = bloodshot_cmd._resolve_native_binary()
    assert resolved == (path_exe, True)

    # 2. Standard install dir ~/.local/bin fallback when PATH returns None
    monkeypatch.setattr(bloodshot_cmd.shutil, "which", lambda name: None)
    local_bin_exe = fake_home / ".local" / "bin" / f"fractalpus-native{suffix}"
    local_bin_exe.parent.mkdir(parents=True)
    local_bin_exe.write_bytes(b"fake")
    resolved_home = bloodshot_cmd._resolve_native_binary()
    assert resolved_home == (local_bin_exe, True)

    # 3. Interpreter dir fallback when ~/.local/bin does not exist
    local_bin_exe.unlink()
    py_exe = fake_py_dir / f"fractalpus-native{suffix}"
    py_exe.write_bytes(b"fake")
    resolved_py = bloodshot_cmd._resolve_native_binary()
    assert resolved_py == (py_exe, True)

    # 4. Bare command name in FRACTALPUS_NATIVE_BIN resolves via shutil.which
    custom_exe = tmp_path / f"custom_bloodshot{suffix}"
    custom_exe.write_bytes(b"fake")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", "custom_bloodshot")
    monkeypatch.setattr(bloodshot_cmd.shutil, "which", lambda name: str(custom_exe) if name == "custom_bloodshot" else None)
    resolved_env = bloodshot_cmd._resolve_native_binary()
    assert resolved_env == (custom_exe, False)


def test_dispatch_bloodshot_auto_and_native_use_path_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import fractalpus.commands.bloodshot_cmd as bloodshot_cmd

    fake_bin = tmp_path / ("fractalpus-native.exe" if os.name == "nt" else "fractalpus-native")
    fake_bin.write_bytes(b"fake")
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.setattr(bloodshot_cmd, "_resolve_native_binary", lambda: (fake_bin, True))

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(bloodshot_cmd.subprocess, "run", fake_run)
    assert bloodshot_cmd.dispatch_bloodshot(["health", "--engine", "native", "--json"]) == 0
    assert bloodshot_cmd.dispatch_bloodshot(["health", "--engine", "auto", "--json"]) == 0
    assert seen_cmds == [
        [str(fake_bin), "bloodshot", "health", "--json"],
        [str(fake_bin), "bloodshot", "health", "--json"],
    ]

    # Auto mode falls back to python_fallback on exit code 78 (_EXIT_NOT_YET_LINKED)
    def fake_run_78(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 78)

    monkeypatch.setattr(bloodshot_cmd.subprocess, "run", fake_run_78)
    rc_auto = bloodshot_cmd.dispatch_bloodshot(["health", "--engine", "auto", "--json"])
    assert rc_auto == 0
    out = capsys.readouterr().out
    assert json.loads(out)["engine"] == "python_fallback"
