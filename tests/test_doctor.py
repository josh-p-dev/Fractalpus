"""Unit tests for fractalpus.doctor (pure stdlib v3 doctor engine)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import types
from unittest import mock

import pytest

from fractalpus import doctor

EXPECTED_CHECK_IDS = (
    "lock.upgrade_stale",
    "lock.pip_debris",
    "lease.ops_expired",
    "lease.heterarchy_audit",
    "parity.release_semver",
    "parity.live_runtime_plugin",
    "parity.plugin_root_order",
    "parity.ops_lock_json",
    "plugin.legacy_conflicts",
    "hooks.registration",
    "hooks.hash_runtime",
    "shifts.orphaned_cards",
    "worktree.stale_merged",
    "train.hygiene",
    "config.schema_valid",
    "config.banned_models",
    "config.local_gitignored",
    "env.path_shim_shadow",
    "ops.state_files",
    "smartscripts.integrity",
    "prereq.toolchains",
    "organ.runtime_activation",
)

EXPECTED_TOP_KEYS = {
    "schema_version",
    "command",
    "mode",
    "dry_run",
    "duration_ms",
    "exit_code",
    "summary",
    "checks",
}
EXPECTED_SUMMARY_KEYS = {"ok", "warn", "error", "confirm_required", "fixed"}
EXPECTED_CHECK_KEYS = {
    "id",
    "severity",
    "status",
    "fixable",
    "fixed",
    "destructive",
    "symptom",
    "root_cause",
    "evidence",
    "remediation",
    "duration_ms",
}


def _snapshot(root: Path) -> dict[str, int]:
    snap: dict[str, int] = {}
    for p in sorted(root.rglob("*")):
        try:
            snap[str(p.relative_to(root))] = p.stat().st_mtime_ns
        except OSError:
            pass
    return snap


def _make_healthy_repo(tmp_path: Path) -> Path:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "MISSION.json").write_text(json.dumps({"mission": "keep me", "status": "active"}), encoding="utf-8")
    (ops / "CURRENT.md").write_text("# Current\n", encoding="utf-8")
    (tmp_path / "fractalpus.config.json").write_text(json.dumps({"schema_version": "1.0"}), encoding="utf-8")
    return tmp_path


def test_exact_check_ids_and_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_healthy_repo(tmp_path)
    monkeypatch.setenv("FRACTALPUS_UPGRADE_LOCK", str(tmp_path / "missing.lock"))
    report = doctor.run_doctor(repo, fix=False, dry_run=False)

    assert doctor.CHECK_IDS == EXPECTED_CHECK_IDS
    assert set(report.keys()) == EXPECTED_TOP_KEYS
    assert set(report["summary"].keys()) == EXPECTED_SUMMARY_KEYS
    assert len(report["checks"]) == len(EXPECTED_CHECK_IDS)
    assert tuple(c["id"] for c in report["checks"]) == EXPECTED_CHECK_IDS
    for chk in report["checks"]:
        assert set(chk.keys()) == EXPECTED_CHECK_KEYS


def test_read_only_and_dry_run_make_zero_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    leases = ops / "leases"
    leases.mkdir(parents=True)
    (leases / "old.json").write_text(
        json.dumps({"lease_id": "old", "status": "active", "expires_at": "2020-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    (ops / "fractalpus.local.json").write_text("{}", encoding="utf-8")
    lock_file = tmp_path / "fractalpus-upgrade.lock"
    lock_file.write_text(json.dumps({"pid": 999999, "started_at": 1.0}), encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_UPGRADE_LOCK", str(lock_file))

    before_repo = _snapshot(repo)
    before_lock = lock_file.stat().st_mtime_ns

    r1 = doctor.run_doctor(repo, fix=False)
    assert _snapshot(repo) == before_repo
    assert lock_file.stat().st_mtime_ns == before_lock
    assert r1["exit_code"] in (1, 2, 3)

    r2 = doctor.run_doctor(repo, fix=True, dry_run=True)
    assert _snapshot(repo) == before_repo
    assert lock_file.exists()
    assert r2["dry_run"] is True


def test_exit_codes_0_1_2_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_healthy_repo(tmp_path)
    monkeypatch.setenv("FRACTALPUS_UPGRADE_LOCK", str(tmp_path / "no.lock"))

    # Exit 0 on single healthy check
    r0 = doctor.run_doctor(repo, check="ops.state_files")
    assert r0["exit_code"] == 0

    # Exit 1 on warn/fixable (missing CURRENT.md)
    (repo / ".ops" / "CURRENT.md").unlink()
    r1 = doctor.run_doctor(repo, check="ops.state_files")
    assert r1["exit_code"] == 1

    # Exit 2 on unknown check ID
    r2_unknown = doctor.run_doctor(repo, check="does.not.exist")
    assert r2_unknown["exit_code"] == 2
    assert r2_unknown["checks"][0]["status"] == "error"

    # Exit 2 on invalid config JSON
    (repo / "fractalpus.config.json").write_text("{bad json", encoding="utf-8")
    r2_cfg = doctor.run_doctor(repo, check="config.schema_valid")
    assert r2_cfg["exit_code"] == 2

    # Exit 3 on destructive --fix without --yes
    shifts = repo / ".ops" / "shifts"
    shifts.mkdir()
    (shifts / "s1.json").write_text(json.dumps({"status": "active", "orphaned": True}), encoding="utf-8")
    r3 = doctor.run_doctor(repo, check="shifts.orphaned_cards", fix=True, yes=False)
    assert r3["exit_code"] == 3
    assert r3["checks"][0]["status"] == "confirm_required"


def test_safe_fix_lock_upgrade_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_file = tmp_path / "upgrade.lock"
    monkeypatch.setenv("FRACTALPUS_UPGRADE_LOCK", str(lock_file))

    # Stale lock (dead PID) is removed on --fix
    lock_file.write_text(json.dumps({"pid": 99999999, "started_at": 1.0}), encoding="utf-8")
    r_stale = doctor.run_doctor(tmp_path, check="lock.upgrade_stale", fix=True)
    assert r_stale["checks"][0]["status"] == "fixed"
    assert not lock_file.exists()

    # Live lock (current PID, fresh timestamp) is kept
    import time

    lock_file.write_text(json.dumps({"pid": os.getpid(), "started_at": time.time()}), encoding="utf-8")
    r_live = doctor.run_doctor(tmp_path, check="lock.upgrade_stale", fix=True)
    assert r_live["checks"][0]["status"] == "warn"
    assert lock_file.exists()


def test_safe_fix_lease_gitignore_and_ops_state(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    leases = repo / ".ops" / "leases"
    leases.mkdir(parents=True)
    exp_file = leases / "exp.json"
    exp_file.write_text(
        json.dumps({"lease_id": "exp", "status": "active", "expires_at": "2020-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    r_lease = doctor.run_doctor(repo, check="lease.ops_expired", fix=True)
    assert r_lease["checks"][0]["status"] == "fixed"
    assert json.loads(exp_file.read_text(encoding="utf-8"))["status"] == "expired"

    # config.local_gitignored appends entry
    (repo / ".ops" / "fractalpus.local.json").write_text("{}", encoding="utf-8")
    r_gi = doctor.run_doctor(repo, check="config.local_gitignored", fix=True)
    assert r_gi["checks"][0]["status"] == "fixed"
    assert ".ops/fractalpus.local.json" in (repo / ".gitignore").read_text(encoding="utf-8")

    # ops.state_files scaffolds missing CURRENT.md without overwriting active MISSION.json
    mission_path = repo / ".ops" / "MISSION.json"
    mission_path.write_text(json.dumps({"mission": "DO_NOT_OVERWRITE"}), encoding="utf-8")
    r_ops = doctor.run_doctor(repo, check="ops.state_files", fix=True)
    assert r_ops["checks"][0]["status"] == "fixed"
    assert json.loads(mission_path.read_text(encoding="utf-8"))["mission"] == "DO_NOT_OVERWRITE"
    assert (repo / ".ops" / "CURRENT.md").is_file()


def test_worktree_stale_merged_fallback_and_mocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate ImportError fallback cleanly even if worktree_ops is present in the worktree
    import builtins
    import fractalpus as _fp

    real_import = builtins.__import__

    def fake_import(name: str, globals=None, locals=None, fromlist=(), level: int = 0):
        if name == "fractalpus.worktree_ops" or (name == "fractalpus" and fromlist and "worktree_ops" in fromlist):
            raise ImportError("mocked missing worktree_ops")
        return real_import(name, globals, locals, fromlist, level)

    if hasattr(_fp, "worktree_ops"):
        monkeypatch.delattr(_fp, "worktree_ops", raising=False)
    with mock.patch.dict(sys.modules, {"fractalpus.worktree_ops": None}), mock.patch.object(builtins, "__import__", fake_import):
        r_fb = doctor.run_doctor(tmp_path, check="worktree.stale_merged", fix=False)
        assert r_fb["checks"][0]["evidence"].get("fallback") is True

    # Simulate present worktree_ops module
    calls: list[dict[str, object]] = []
    fake_mod = types.ModuleType("fractalpus.worktree_ops")

    def fake_gc(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {"stale_count": 2, "removed": 0}

    fake_mod.gc_worktrees = fake_gc  # type: ignore[attr-defined]
    with mock.patch.dict(sys.modules, {"fractalpus.worktree_ops": fake_mod}):
        # Read-only mode must NOT invoke gc_worktrees (fast git worktree list count only)
        r_ro = doctor.run_doctor(tmp_path, check="worktree.stale_merged", fix=False)
        assert r_ro["checks"][0]["evidence"].get("worktree_ops_available") is True
        assert calls == []

        r_fx = doctor.run_doctor(tmp_path, check="worktree.stale_merged", fix=True)
        assert r_fx["checks"][0]["status"] == "fixed"
        assert calls[-1] == {
            "repo_root": tmp_path,
            "apply": True,
            "stale_hours": 24,
            "max_remove": 10,
            "prune": True,
        }


def test_hooks_smartscripts_banned_and_semver(tmp_path: Path) -> None:
    # hooks.registration missing & hooks.hash_runtime syntax error
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    (hooks_dir / "good.py").write_text("def broken(:\n", encoding="utf-8")
    (hooks_dir / "unregistered.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "hooks.json").write_text(
        json.dumps({"h": {"enabled": True, "PreToolUse": [{"command": "python ./hooks/good.py"}]}}),
        encoding="utf-8",
    )
    assert doctor.run_doctor(tmp_path, check="hooks.registration")["checks"][0]["status"] == "error"
    assert doctor.run_doctor(tmp_path, check="hooks.hash_runtime")["checks"][0]["status"] == "error"

    # smartscripts.integrity SHA drift
    ss = tmp_path / ".ops" / "smartscripts" / "demo"
    ss.mkdir(parents=True)
    script = ss / "v1_script.py"
    script.write_text("print('hi')\n", encoding="utf-8")
    good_sha = hashlib.sha256(script.read_bytes()).hexdigest()
    (ss / "v1.manifest.json").write_text(json.dumps({"sha256": good_sha}), encoding="utf-8")
    assert doctor.run_doctor(tmp_path, check="smartscripts.integrity")["checks"][0]["status"] == "ok"
    (ss / "v1.manifest.json").write_text(json.dumps({"sha256": "0" * 64}), encoding="utf-8")
    assert doctor.run_doctor(tmp_path, check="smartscripts.integrity")["checks"][0]["status"] == "error"

    # config.banned_models null override
    (tmp_path / ".ops" / "fractalpus.json").write_text(
        json.dumps({"banned_models": None, "models": {"worker": "claude-sonnet"}}),
        encoding="utf-8",
    )
    assert doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]["status"] == "error"

    # parity.release_semver mismatch
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "1.0.0"\n', encoding="utf-8")
    cp = tmp_path / ".claude-plugin"
    cp.mkdir()
    (cp / "plugin.json").write_text(json.dumps({"version": "2.0.0"}), encoding="utf-8")
    assert doctor.run_doctor(tmp_path, check="parity.release_semver")["checks"][0]["status"] == "error"


def test_parity_ops_lock_json_absent_ops_dir(tmp_path: Path) -> None:
    report = doctor.run_doctor(tmp_path, check="parity.ops_lock_json")
    chk = report["checks"][0]
    assert chk["status"] == "ok"
    assert chk["evidence"]["ops_exists"] is False


def test_parity_ops_lock_json_matching_lock(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "3.1.0"\n', encoding="utf-8")
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "fractalpus.lock.json").write_text(
        json.dumps({"schema_version": "1.0", "installed_version": "3.1.0"}),
        encoding="utf-8",
    )
    chk = doctor.run_doctor(tmp_path, check="parity.ops_lock_json")["checks"][0]
    assert chk["status"] == "ok"
    assert chk["evidence"]["expected_version"] == "3.1.0"


def test_parity_ops_lock_json_missing_dry_run_and_fix(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "3.2.0"\n', encoding="utf-8")
    ops = tmp_path / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"

    chk_warn = doctor.run_doctor(tmp_path, check="parity.ops_lock_json")["checks"][0]
    assert chk_warn["status"] == "warn"
    assert chk_warn["fixable"] is True
    assert chk_warn["evidence"]["issue"] == "missing"
    assert not lock_path.exists()

    chk_dry = doctor.run_doctor(tmp_path, check="parity.ops_lock_json", fix=True, dry_run=True)["checks"][0]
    assert chk_dry["status"] == "warn"
    assert not lock_path.exists()

    chk_fix = doctor.run_doctor(tmp_path, check="parity.ops_lock_json", fix=True)["checks"][0]
    assert chk_fix["status"] == "fixed"
    assert chk_fix["fixed"] is True
    saved = json.loads(lock_path.read_text(encoding="utf-8"))
    assert saved["installed_version"] == "3.2.0"
    assert saved["schema_version"] == "1.0"


def test_parity_ops_lock_json_version_drift_preserves_fields(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "3.3.0"\n', encoding="utf-8")
    ops = tmp_path / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps({"schema_version": "1.0", "installed_version": "2.0.0", "custom_flag": True}),
        encoding="utf-8",
    )

    chk_warn = doctor.run_doctor(tmp_path, check="parity.ops_lock_json")["checks"][0]
    assert chk_warn["status"] == "warn"
    assert chk_warn["evidence"]["issue"] == "version_drift"
    assert chk_warn["evidence"]["mismatches"] == {"installed_version": "2.0.0"}

    chk_fix = doctor.run_doctor(tmp_path, check="parity.ops_lock_json", fix=True)["checks"][0]
    assert chk_fix["status"] == "fixed"
    saved = json.loads(lock_path.read_text(encoding="utf-8"))
    assert saved["installed_version"] == "3.3.0"
    assert saved["custom_flag"] is True


def test_parity_ops_lock_json_malformed_and_fix(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "3.4.0"\n', encoding="utf-8")
    ops = tmp_path / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    lock_path.write_text("{not valid json", encoding="utf-8")

    chk_warn = doctor.run_doctor(tmp_path, check="parity.ops_lock_json")["checks"][0]
    assert chk_warn["status"] == "warn"
    assert chk_warn["evidence"]["issue"] == "malformed"

    chk_fix = doctor.run_doctor(tmp_path, check="parity.ops_lock_json", fix=True)["checks"][0]
    assert chk_fix["status"] == "fixed"
    saved = json.loads(lock_path.read_text(encoding="utf-8"))
    assert saved["installed_version"] == "3.4.0"


def test_parity_ops_lock_json_ignores_third_party_consumer_pyproject(tmp_path: Path) -> None:
    """Third-party Python repos have their own pyproject.toml version (e.g. 0.1.0);
    parity.ops_lock_json must NOT falsely flag Fractalpus installed_version as drift."""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "consumer-app"\nversion = "0.1.0"\n', encoding="utf-8")
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "fractalpus.lock.json").write_text(
        json.dumps({"schema_version": "1.0", "installed_version": "3.1.0"}),
        encoding="utf-8",
    )
    chk = doctor.run_doctor(tmp_path, check="parity.ops_lock_json")["checks"][0]
    assert chk["status"] == "ok"
    assert chk["evidence"]["expected_version"] is None


def test_verify_live_and_cli_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import builtins
    import fractalpus as _fp

    repo = _make_healthy_repo(tmp_path)
    real_import = builtins.__import__

    def block_live_probes(name: str, globals=None, locals=None, fromlist=(), level: int = 0):
        if name == "fractalpus.live_probes" or (name == "fractalpus" and fromlist and "live_probes" in fromlist):
            raise ImportError("mocked missing live_probes")
        return real_import(name, globals, locals, fromlist, level)

    # ImportError fallback for live_probes (safe even if tests/test_live_probes.py ran earlier)
    monkeypatch.delattr(_fp, "live_probes", raising=False)
    with mock.patch.dict(sys.modules, {"fractalpus.live_probes": None}), mock.patch.object(
        builtins, "__import__", block_live_probes
    ):
        r_miss = doctor.run_doctor(repo, check="ops.state_files", verify_live=True)
        assert r_miss["live_probes"]["available"] is False
        assert r_miss["exit_code"] == 2

    # Mocked live_probes success
    fake_lp = types.ModuleType("fractalpus.live_probes")
    fake_lp.run_live_probes = lambda repo_root=None: {"ok": True, "probes": []}  # type: ignore[attr-defined]
    with mock.patch.dict(sys.modules, {"fractalpus.live_probes": fake_lp}), mock.patch.object(
        _fp, "live_probes", fake_lp, create=True
    ):
        r_ok = doctor.run_doctor(repo, check="ops.state_files", verify_live=True)
        assert r_ok["live_probes"]["ok"] is True
        assert r_ok["exit_code"] == 0

    # CLI --json
    code_json = doctor.main(["--repo", str(repo), "--check", "ops.state_files", "--json"])
    assert code_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["command"] == "fractalpus doctor"

    # CLI human output
    code_hum = doctor.main(["--repo", str(repo), "--check", "ops.state_files"])
    assert code_hum == 0
    out_hum = capsys.readouterr().out
    assert "[OK] ops.state_files:" in out_hum


def test_plugin_legacy_conflicts_detects_corrupt_and_non_dict_manifests(tmp_path: Path) -> None:
    repo = _make_healthy_repo(tmp_path / "repo")
    plugins_dir = tmp_path / "plugins"
    corrupt_dir = plugins_dir / "fractalpus_corrupt"
    corrupt_dir.mkdir(parents=True)
    bad_manifest = corrupt_dir / "plugin.json"
    bad_manifest.write_text("{bad json", encoding="utf-8")

    # Dot-prefixed staging dir should be skipped
    staging_dir = plugins_dir / ".staging_tmp"
    staging_dir.mkdir(parents=True)
    (staging_dir / "plugin.json").write_text("{ignored", encoding="utf-8")

    r_bad = doctor.run_doctor(repo, check="plugin.legacy_conflicts", plugins_dir=plugins_dir)
    chk_bad = r_bad["checks"][0]
    assert chk_bad["status"] == "warn"
    assert str(bad_manifest) in chk_bad["symptom"]
    assert any(item["path"] == str(bad_manifest) for item in chk_bad["evidence"]["corrupt_plugins"])

    # --fix must NOT auto-delete corrupt plugin manifests
    r_fix = doctor.run_doctor(repo, check="plugin.legacy_conflicts", plugins_dir=plugins_dir, fix=True, yes=True)
    assert r_fix["checks"][0]["status"] == "warn"
    assert bad_manifest.exists()

    # Non-dict JSON root (e.g. []) should also warn
    bad_manifest.write_text("[]", encoding="utf-8")
    r_list = doctor.run_doctor(repo, check="plugin.legacy_conflicts", plugins_dir=plugins_dir)
    chk_list = r_list["checks"][0]
    assert chk_list["status"] == "warn"
    assert str(bad_manifest) in chk_list["symptom"]
    assert any("list" in item["error"] for item in chk_list["evidence"]["corrupt_plugins"])


def test_config_banned_models_layering_scoping_and_remediation(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    cfg_path = ops / "fractalpus.json"
    local_path = ops / "fractalpus.local.json"

    # L0 allows child_only substrings like neon-xhigh and carbon
    cfg_path.write_text(
        json.dumps({"models": {"l0": "gemini-4-neon-xhigh", "worker": "gemini-helium-high"}}),
        encoding="utf-8",
    )
    chk = doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]
    assert chk["status"] == "ok"

    # Non-L0 tier with child_only substring is flagged with dynamic CLI remediation
    cfg_path.write_text(
        json.dumps({"models": {"l0": "gemini-4-neon-xhigh", "worker": "gemini-4-neon-xhigh"}}),
        encoding="utf-8",
    )
    chk = doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]
    assert chk["status"] == "error"
    assert "fractalpus models set --worker gemini-helium-high" in chk["remediation"]
    assert "--l0" not in chk["remediation"]

    # mode: "replace" clears inherited child_only/universal bans
    cfg_path.write_text(
        json.dumps(
            {
                "banned_models": {
                    "mode": "replace",
                    "universal_substrings": ["claude"],
                    "child_only_substrings": [],
                },
                "models": {"worker": "gemini-4-neon-xhigh", "l2": "gemini-4-carbon-high"},
            }
        ),
        encoding="utf-8",
    )
    assert doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]["status"] == "ok"

    # unban_substrings removes from both universal and child_only
    cfg_path.write_text(
        json.dumps(
            {
                "banned_models": {"unban_substrings": ["hydrogen", "carbon"]},
                "models": {"l0": "gemini-hydrogen-test", "worker": "gemini-4-carbon-high"},
            }
        ),
        encoding="utf-8",
    )
    assert doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]["status"] == "ok"

    # child_only_unban_substrings removes from child_only without unbanning universal
    cfg_path.write_text(
        json.dumps(
            {
                "banned_models": {"child_only_unban_substrings": ["neon-xhigh"]},
                "models": {"worker": "gemini-4-neon-xhigh"},
            }
        ),
        encoding="utf-8",
    )
    assert doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]["status"] == "ok"

    cfg_path.write_text(
        json.dumps(
            {
                "banned_models": {"child_only_unban_substrings": ["flash_lite"]},
                "models": {"worker": "gemini-flash_lite"},
            }
        ),
        encoding="utf-8",
    )
    chk = doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]
    assert chk["status"] == "error"
    assert "fractalpus models set --worker gemini-helium-high" in chk["remediation"]

    # allow_overrides as list exempts exact lowercase match
    cfg_path.write_text(
        json.dumps(
            {
                "banned_models": {"allow_overrides": ["Claude-Sonnet-Special"]},
                "models": {"worker": "claude-sonnet-special"},
            }
        ),
        encoding="utf-8",
    )
    assert doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]["status"] == "ok"

    # allow_overrides as dict checks both "*" and tier.lower()
    cfg_path.write_text(
        json.dumps(
            {
                "banned_models": {
                    "allow_overrides": {
                        "*": ["claude-global-ok"],
                        "worker": ["claude-worker-ok"],
                    }
                },
                "models": {
                    "l0": "claude-global-ok",
                    "worker": "claude-worker-ok",
                },
            }
        ),
        encoding="utf-8",
    )
    assert doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]["status"] == "ok"

    # Dict tier override does not exempt a different tier
    cfg_path.write_text(
        json.dumps(
            {
                "banned_models": {"allow_overrides": {"worker": ["claude-worker-ok"]}},
                "models": {"l2": "claude-worker-ok"},
            }
        ),
        encoding="utf-8",
    )
    chk = doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]
    assert chk["status"] == "error"
    assert "fractalpus models set --l2 gemini-4-neon-high" in chk["remediation"]

    # Non-model config keys are ignored for string checks, while banned_models: null is still flagged
    local_path.write_text(
        json.dumps(
            {
                "banned_models": None,
                "models": {
                    "l0": "claude-bad",
                    "peer_sniper_effort": "claude-ignore-me",
                    "peer_sniper_enabled": False,
                    "aliases": {"x": "claude"},
                    "role_overrides": {"r": "claude"},
                    "allowed_child_models": ["custom-safe-child"],
                },
            }
        ),
        encoding="utf-8",
    )
    cfg_path.write_text(json.dumps({"models": {"worker": "hydrogen-bad"}}), encoding="utf-8")
    chk = doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]
    assert chk["status"] == "error"
    fields = {(v["file"], v["field"]) for v in chk["evidence"]["violations"]}
    assert (".ops/fractalpus.local.json", "banned_models") in fields
    assert (".ops/fractalpus.local.json", "models.l0") in fields
    assert (".ops/fractalpus.json", "models.worker") in fields
    assert (".ops/fractalpus.local.json", "models.peer_sniper_effort") not in fields
    assert "fractalpus models set --worker custom-safe-child" in chk["remediation"]
    assert "fractalpus models set --l0 gemini-4-neon-high" in chk["remediation"]

    # Null tier override emits dynamic remediation for that tier
    local_path.unlink()
    cfg_path.write_text(json.dumps({"models": {"peer_sniper": None}}), encoding="utf-8")
    chk = doctor.run_doctor(tmp_path, check="config.banned_models")["checks"][0]
    assert chk["status"] == "error"
    assert "fractalpus models set --peer-sniper gpt-6.3-astra" in chk["remediation"]


def test_config_local_gitignored_patterns_negation_and_git_fallback(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "fractalpus.local.json").write_text("{}", encoding="utf-8")
    gi = tmp_path / ".gitignore"

    for pat in (
        ".ops/",
        "/.ops/",
        ".ops",
        "/.ops",
        ".ops/*",
        "/.ops/*",
        ".ops/**",
        "/.ops/**",
        ".ops/fractalpus.local.json",
        "/.ops/fractalpus.local.json",
        "fractalpus.local.json",
        "*.local.json",
        "**/*.local.json",
    ):
        gi.write_text(f"# comment\n{pat}\n", encoding="utf-8")
        chk = doctor.run_doctor(tmp_path, check="config.local_gitignored")["checks"][0]
        assert chk["status"] == "ok", f"expected pattern {pat!r} to cover local config"

    # Negated rule must not count as covering
    gi.write_text("!.ops/fractalpus.local.json\n", encoding="utf-8")
    with mock.patch("subprocess.run", side_effect=FileNotFoundError("no git")):
        chk = doctor.run_doctor(tmp_path, check="config.local_gitignored")["checks"][0]
        assert chk["status"] == "warn"

    # git check-ignore fallback accepts when returncode == 0
    gi.write_text("", encoding="utf-8")
    fake_ok = types.SimpleNamespace(returncode=0)
    with mock.patch("subprocess.run", return_value=fake_ok) as m_run:
        chk = doctor.run_doctor(tmp_path, check="config.local_gitignored")["checks"][0]
        assert chk["status"] == "ok"
        assert m_run.call_args[0][0] == ["git", "-C", str(tmp_path), "check-ignore", "-q", ".ops/fractalpus.local.json"]
        assert m_run.call_args[1]["timeout"] == 3
        assert m_run.call_args[1]["check"] is False

    # Graceful fallback on timeout
    import subprocess

    with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("git", 3)):
        chk = doctor.run_doctor(tmp_path, check="config.local_gitignored")["checks"][0]
        assert chk["status"] == "warn"


def test_smartscripts_integrity_accepts_crlf_lf_sha256_and_rejects_edits(tmp_path: Path) -> None:
    ss = tmp_path / ".ops" / "smartscripts" / "crlf_demo"
    ss.mkdir(parents=True)
    script = ss / "v1_script.py"
    lf_bytes = b"def run():\n    return 42\n"
    crlf_bytes = lf_bytes.replace(b"\n", b"\r\n")
    lf_sha = hashlib.sha256(lf_bytes).hexdigest()

    script.write_bytes(crlf_bytes)
    (ss / "v1.manifest.json").write_text(json.dumps({"sha256": lf_sha}), encoding="utf-8")
    assert doctor.run_doctor(tmp_path, check="smartscripts.integrity")["checks"][0]["status"] == "ok"

    # Real content edit still fails with sha256_mismatch
    script.write_bytes(crlf_bytes + b"# tampered\r\n")
    chk = doctor.run_doctor(tmp_path, check="smartscripts.integrity")["checks"][0]
    assert chk["status"] == "error"
    assert "crlf_demo:sha256_mismatch" in chk["evidence"]["drifted"]


def test_ops_state_files_fix_scaffolds_both_cleanly(tmp_path: Path) -> None:
    repo = tmp_path / "fresh"
    repo.mkdir()
    chk = doctor.run_doctor(repo, check="ops.state_files", fix=True)["checks"][0]
    assert chk["status"] == "fixed"
    assert chk["fixed"] is True
    assert set(chk["evidence"]["created"]) == {".ops/MISSION.json", ".ops/CURRENT.md"}

    mission = json.loads((repo / ".ops" / "MISSION.json").read_text(encoding="utf-8"))
    assert mission["schema_version"] == "1.0"
    assert mission["status"] == "active"
    assert isinstance(mission["mission"], str) and mission["mission"].strip()
    assert isinstance(mission["updated_at"], str) and mission["updated_at"].endswith("Z")

    current_md = (repo / ".ops" / "CURRENT.md").read_text(encoding="utf-8")
    assert current_md.startswith("# Current Mission State")

    # Second run is clean ok and does not overwrite existing files
    (repo / ".ops" / "CURRENT.md").write_text("# Custom\n", encoding="utf-8")
    chk2 = doctor.run_doctor(repo, check="ops.state_files", fix=True)["checks"][0]
    assert chk2["status"] == "ok"
    assert (repo / ".ops" / "CURRENT.md").read_text(encoding="utf-8") == "# Custom\n"
