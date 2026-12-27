"""Rev 64 config defaults & unified native-cutover installer parity tests."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "scripts"), str(REPO_ROOT / "hooks")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config_loader  # noqa: E402
import fractal_topology_guard  # noqa: E402
from fractalpus.native_cutover.__main__ import main as native_cutover_main  # noqa: E402
from fractalpus.native_cutover.installer import NativeBinaryInstaller  # noqa: E402
from fractalpus.native_cutover.manager import NativeCutoverManager  # noqa: E402
from fractalpus.native_cutover.manifest import (  # noqa: E402
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    NATIVE_TARGETS,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    asset_name_for,
    installed_binary_name,
    resolve_host_platform,
)


def _host_magic_bytes(plat: str) -> bytes:
    if plat == "windows-x86_64":
        return b"MZ" + b"\x00" * 62
    if plat == "linux-x86_64":
        return b"\x7fELF" + b"\x00" * 60
    return b"\xcf\xfa\xed\xfe" + b"\x00" * 60


def _write_sums(path: Path, entries: dict[str, str]) -> None:
    lines = [f"{digest}  {name}\n" for name, digest in sorted(entries.items())]
    path.write_text("".join(lines), encoding="utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_rev64_config_defaults_and_schema() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    schema = json.loads((REPO_ROOT / "fractalpus.config.schema.json").read_text(encoding="utf-8"))

    # Schema validation (when jsonschema is available in environment)
    try:
        import jsonschema  # type: ignore[import-untyped]
    except ImportError:
        pass
    else:
        jsonschema.validate(instance=cfg, schema=schema)

    # Effective config validation via config_loader
    eff = config_loader.validate_effective_config(cfg)
    assert eff["ok"] is True, eff

    # L0 model is allowlisted, unbanned at L0, and blocked for child tiers; gears stay valid
    models = cfg["models"]
    l0_model = models["l0"]
    assert isinstance(l0_model, str) and l0_model.strip()
    assert l0_model in models["allowed_l0_models"]
    assert len(models["allowed_l0_models"]) >= 2
    for gear_name, gear in cfg["gears"].items():
        assert gear["models"]["l0"], gear_name
        for candidate in gear["models"]["l0"]:
            assert candidate in models["allowed_l0_models"], (gear_name, candidate)
            assert config_loader.is_model_banned(candidate, allow_l0=True, cfg=cfg)[0] is False

    child_bans = cfg["banned_models"]["child_only_substrings"]
    assert "carbon" in child_bans
    assert "neon-xhigh" in child_bans
    assert config_loader.is_model_banned(l0_model, allow_l0=True, cfg=cfg)[0] is False
    assert config_loader.is_model_banned(l0_model, allow_l0=False, cfg=cfg)[0] is True
    for banned_tok in child_bans:
        assert config_loader.is_model_banned(f"probe-{banned_tok}-model", allow_l0=False, cfg=cfg)[0] is True

    # Shift budget ordering and level-override invariants (dynamically checked via config_loader)
    sb = cfg["shift_budgets"]
    assert 0 < sb["yellow_turns"] < sb["red_turns"]
    assert 0 < sb["yellow_steps"] < sb["red_steps"]
    assert 0.0 < sb["yellow_context_pct"] < sb["red_context_pct"] < 1.0
    assert sb["yellow_context_pct"] == pytest.approx(0.28)
    assert sb["red_context_pct"] == pytest.approx(0.36)
    l0_sb = sb["by_level"]["L0"]
    assert 0 < l0_sb["yellow_turns"] < l0_sb["red_turns"]
    assert 0 < l0_sb["yellow_steps"] < l0_sb["red_steps"]
    assert l0_sb["red_turns"] > sb["red_turns"]
    assert l0_sb["red_steps"] > sb["red_steps"]
    assert l0_sb["red_turns"] >= int(1.5 * sb["red_turns"])
    for lvl in ("L1", "L2", "L3"):
        lvl_sb = sb["by_level"][lvl]
        assert lvl_sb["yellow_turns"] == sb["yellow_turns"]
        assert lvl_sb["red_turns"] == sb["red_turns"]
    resolved_l0 = config_loader.resolve_shift_budgets(cfg=cfg, level="L0")
    resolved_l1 = config_loader.resolve_shift_budgets(cfg=cfg, level="L1")
    assert resolved_l0["red_turns"] == l0_sb["red_turns"]
    assert resolved_l0["red_steps"] == l0_sb["red_steps"]
    assert resolved_l1["red_turns"] == sb["red_turns"]
    assert resolved_l1["yellow_context_pct"] == sb["yellow_context_pct"]
    assert resolved_l1["red_context_pct"] == sb["red_context_pct"]


def test_rev64_plan_artifact_globs_allowed_at_l0_l1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    globs = cfg["topology"]["allowed_coordinator_edit_globs"]
    assert "**/implementation_plan.md" in globs
    assert "**/walkthrough.md" in globs

    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "missing_user_cfg.json"))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    repo = tmp_path / "plan_repo"
    repo.mkdir()
    for lvl in ("L0", "L1"):
        for rel in ("brain/abc/implementation_plan.md", "brain/abc/walkthrough.md"):
            res = fractal_topology_guard.handle_payload(
                {
                    "cwd": str(repo),
                    "level": lvl,
                    "toolCall": {"name": "write_file", "args": {"Path": str(repo / rel)}},
                }
            )
            assert res["decision"] == "allow", f"{lvl} {rel}: {res}"
        denied = fractal_topology_guard.handle_payload(
            {
                "cwd": str(repo),
                "level": lvl,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
            }
        )
        assert denied["decision"] == "deny", denied


def test_native_cutover_install_unified_with_main_sha256sums_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plat = resolve_host_platform()
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    install_root = tmp_path / "bin"

    asset_name = asset_name_for(UNIFIED_BINARY_TARGET, plat)
    payload = _host_magic_bytes(plat) + b"unified-v4.0.0-payload"
    (dist_dir / asset_name).write_bytes(payload)
    digest = _sha256_bytes(payload)
    _write_sums(dist_dir / MAIN_RELEASE_SHA256SUMS_FILENAME, {asset_name: digest})
    assert not (dist_dir / SHA256SUMS_FILENAME).exists()

    rc = native_cutover_main(
        [
            "install",
            "--repo-root",
            str(tmp_path),
            "--install-root",
            str(install_root),
            "--dist-dir",
            str(dist_dir),
            "--version",
            "4.0.0",
            "--no-smoke",
            "--json",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["ok"] is True
    assert out["binary_mode"] == "unified"
    assert out["verified"] is True
    assert out["verified_hashes"] == {UNIFIED_BINARY_TARGET: digest}

    expected_installed = install_root / "4.0.0" / installed_binary_name(UNIFIED_BINARY_TARGET, plat)
    assert Path(out["installed_binaries"][UNIFIED_BINARY_TARGET]) == expected_installed
    assert expected_installed.is_file()

    status = NativeCutoverManager(tmp_path, install_root=install_root).status(version="4.0.0")
    assert status["installed"]["binary_mode"] == "unified"
    assert status["installed"]["verified"] is True


def test_native_cutover_install_unified_fails_closed_on_hash_mismatch(tmp_path: Path) -> None:
    plat = resolve_host_platform()
    dist_dir = tmp_path / "dist_bad"
    dist_dir.mkdir()
    install_root = tmp_path / "bin_bad"

    asset_name = asset_name_for(UNIFIED_BINARY_TARGET, plat)
    payload = _host_magic_bytes(plat) + b"good-bytes"
    (dist_dir / asset_name).write_bytes(payload)
    wrong_digest = _sha256_bytes(payload + b"tampered")
    _write_sums(dist_dir / MAIN_RELEASE_SHA256SUMS_FILENAME, {asset_name: wrong_digest})

    installer = NativeBinaryInstaller(install_root=install_root)
    res = installer.install_from_dist(dist_dir, "4.0.0", platform_name=plat, smoke_test=False)
    assert res.ok is False
    assert res.verified is False
    assert res.binary_mode == "none"
    assert res.rolled_back is True
    assert res.reason == "source_verification_failed:native:sha256_mismatch"
    assert not installer.version_dir("4.0.0").exists()


def test_native_cutover_install_fallback_precedence_and_legacy_preserved(tmp_path: Path) -> None:
    plat = resolve_host_platform()
    installer = NativeBinaryInstaller(install_root=tmp_path / "bin")

    # 1. Corrupt primary fractalpus-native-SHA256SUMS.txt fails closed even when SHA256SUMS.txt is valid.
    corrupt_dir = tmp_path / "dist_corrupt_primary"
    corrupt_dir.mkdir()
    u_name = asset_name_for(UNIFIED_BINARY_TARGET, plat)
    u_bytes = _host_magic_bytes(plat) + b"u"
    (corrupt_dir / u_name).write_bytes(u_bytes)
    (corrupt_dir / SHA256SUMS_FILENAME).write_text("not-a-valid-checksum\n", encoding="utf-8")
    _write_sums(corrupt_dir / MAIN_RELEASE_SHA256SUMS_FILENAME, {u_name: _sha256_bytes(u_bytes)})
    res_corrupt = installer.install_from_dist(corrupt_dir, "4.0.1", platform_name=plat, smoke_test=False)
    assert res_corrupt.ok is False
    assert res_corrupt.reason.startswith("invalid_sha256sums:")

    # 2. Valid primary lacking unified entry falls back to SHA256SUMS.txt when unified is listed there.
    mixed_dir = tmp_path / "dist_mixed_sums"
    mixed_dir.mkdir()
    (mixed_dir / u_name).write_bytes(u_bytes)
    _write_sums(mixed_dir / SHA256SUMS_FILENAME, {"unrelated.whl": "0" * 64})
    _write_sums(mixed_dir / MAIN_RELEASE_SHA256SUMS_FILENAME, {u_name: _sha256_bytes(u_bytes)})
    res_mixed = installer.install_from_dist(mixed_dir, "4.0.2", platform_name=plat, smoke_test=False)
    assert res_mixed.ok is True, res_mixed.reason
    assert res_mixed.binary_mode == "unified"
    assert res_mixed.verified is True

    # 3. Legacy split binaries without unified still install in legacy mode.
    legacy_dir = tmp_path / "dist_legacy"
    legacy_dir.mkdir()
    legacy_sums: dict[str, str] = {}
    for t in NATIVE_TARGETS:
        name = asset_name_for(t, plat)
        data = _host_magic_bytes(plat) + t.encode("utf-8")
        (legacy_dir / name).write_bytes(data)
        legacy_sums[name] = _sha256_bytes(data)
    _write_sums(legacy_dir / MAIN_RELEASE_SHA256SUMS_FILENAME, legacy_sums)
    res_legacy = installer.install_from_dist(legacy_dir, "3.9.9", platform_name=plat, smoke_test=False)
    assert res_legacy.ok is True, res_legacy.reason
    assert res_legacy.binary_mode == "legacy"
    assert res_legacy.verified is True

    # 4. Explicit targets=("native",) also falls back cleanly to SHA256SUMS.txt.
    res_explicit = installer.install_from_dist(
        mixed_dir,
        "4.0.3",
        platform_name=plat,
        targets=(UNIFIED_BINARY_TARGET,),
        smoke_test=False,
    )
    assert res_explicit.ok is True, res_explicit.reason
    assert res_explicit.binary_mode == "unified"
    assert res_explicit.verified is True

    # 5. Primary conflict under installed filename fails closed for BOTH auto and explicit modes.
    conflict_dir = tmp_path / "dist_alias_conflict"
    conflict_dir.mkdir()
    (conflict_dir / u_name).write_bytes(u_bytes)
    u_installed = installed_binary_name(UNIFIED_BINARY_TARGET, plat)
    _write_sums(conflict_dir / SHA256SUMS_FILENAME, {u_installed: _sha256_bytes(u_bytes + b"bad")})
    _write_sums(conflict_dir / MAIN_RELEASE_SHA256SUMS_FILENAME, {u_name: _sha256_bytes(u_bytes)})
    for req_targets in (None, (UNIFIED_BINARY_TARGET,)):
        res_conflict = installer.install_from_dist(
            conflict_dir,
            "4.0.4",
            platform_name=plat,
            targets=req_targets,
            smoke_test=False,
        )
        assert res_conflict.ok is False, (req_targets, res_conflict)
        assert res_conflict.verified is False
        assert res_conflict.reason == "source_verification_failed:native:sha256_mismatch"

    # 6. Mixed-target install reports unified consistently with manager.status().
    combo_dir = tmp_path / "dist_combo"
    combo_dir.mkdir()
    (combo_dir / u_name).write_bytes(u_bytes)
    combo_sums = {u_name: _sha256_bytes(u_bytes)}
    hooks_name = asset_name_for("hooks", plat)
    hooks_bytes = _host_magic_bytes(plat) + b"hooks"
    (combo_dir / hooks_name).write_bytes(hooks_bytes)
    combo_sums[hooks_name] = _sha256_bytes(hooks_bytes)
    _write_sums(combo_dir / MAIN_RELEASE_SHA256SUMS_FILENAME, combo_sums)
    res_combo = installer.install_from_dist(
        combo_dir,
        "4.0.5",
        platform_name=plat,
        targets=(UNIFIED_BINARY_TARGET, "hooks"),
        smoke_test=False,
    )
    assert res_combo.ok is True, res_combo.reason
    assert res_combo.binary_mode == "unified"
    assert res_combo.verified is True
    combo_status = NativeCutoverManager(tmp_path, install_root=tmp_path / "bin").status(version="4.0.5")
    assert combo_status["installed"]["binary_mode"] == "unified"


def test_rev64_budgets_pass_holdout_arena_release_probe() -> None:
    from fractalpus.organ_probes.holdout_arena_shift_budgets import _check_shift_budgets

    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    assert _check_shift_budgets(cfg, "shipped") == []

