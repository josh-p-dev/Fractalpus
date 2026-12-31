"""E2E regression tests for DH2: SmartScripts SHA migration & .ops junction hard-ban.

Covers:
1. Legacy v5.20.x ``cul_fallback_tiers`` manifest migration via ``doctor --fix``.
2. Tamper rejection invariant (step/argv tamper & script tamper) in both
   ``doctor --fix`` and ``store_gc.repair_manifest_integrity``.
3. Hard-ban on NTFS junctions targeting ``.ops`` / ``.ops/*`` in
   ``worktree_forge`` and ``_install_helpers._create_junction``, plus a real
   ``git worktree add`` / ``git worktree remove --force`` data-loss proof.
4. AST check proving zero bare ``scripts.*`` imports across owned
   ``fractalpus/smartscripts/`` modules.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.cli_cells import _install_helpers
from fractalpus.smartscripts import __main__ as ss_main
from fractalpus.smartscripts import store_gc
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _canonical_json,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.runtime_cells.store import (
    resolve_smartscript_store_hierarchy,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.worktree_forge import _validate_junction_rel, create_worktree

_REPO_ROOT = Path(__file__).resolve().parent.parent

_OWNED_SMARTSCRIPT_FILES: tuple[str, ...] = (
    "fractalpus/smartscripts/breakers.py",
    "fractalpus/smartscripts/hybrid_workflows.py",
    "fractalpus/smartscripts/miner.py",
    "fractalpus/smartscripts/s2_providers/antigravity_headless.py",
    "fractalpus/smartscripts/s2_providers/base.py",
    "fractalpus/smartscripts/s2_providers/codex_astra.py",
)

_FORBIDDEN_OPS_RELS: tuple[str, ...] = (
    ".ops",
    ".ops/smartscripts",
    r".ops\smartscripts",
    ".OPS/runs",
    "./.ops",
    ".ops/foo/bar",
)


def _run_doctor(
    store_dir: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    extra_args: list[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    argv = ["doctor", "--store-dir", str(store_dir), "--json"]
    if extra_args:
        argv.extend(extra_args)
    rc = ss_main.main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    return rc, payload


def _build_skill_manifest(
    skill_id: str,
    *,
    gh_fallback_tiers: list[str] | None = None,
) -> SmartScriptManifest:
    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="echo_hello",
        params={"argv": ["python", "-c", "print('hello')"]},
        expected_exit_code=0,
        gh_fallback_tiers=list(gh_fallback_tiers or []),
    )
    return SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"workflow-{skill_id}",
        version=1,
        provenance="live_execution",
        verified_run_count=2,
        steps=[step],
        compiled_at_utc="2026-01-01T00:00:00Z",
        script_filename="v1_script.py",
    )


def _write_valid_skill(
    store_dir: Path,
    skill_id: str,
    *,
    gh_fallback_tiers: list[str] | None = None,
) -> tuple[Path, Path, SmartScriptManifest]:
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest = _build_skill_manifest(skill_id, gh_fallback_tiers=gh_fallback_tiers)
    source = generate_script_source(manifest)
    script_path = skill_dir / "v1_script.py"
    script_path.write_text(source, encoding="utf-8")
    manifest.script_sha256 = _sha256_hex(source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    manifest_path = skill_dir / "v1.manifest.json"
    manifest.save(manifest_path)
    (skill_dir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "state": "active",
                "health_state": "healthy",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest_path, script_path, manifest


def _compute_legacy_v520_cul_manifest_sha256(manifest_dict: dict[str, Any]) -> str:
    """Independently compute the v5.20.x canonical SHA-256 with ``cul_fallback_tiers``."""
    steps_legacy: list[dict[str, Any]] = []
    for raw_step in manifest_dict["steps"]:
        sd = dict(raw_step)
        if "gh_fallback_tiers" in sd:
            sd["cul_fallback_tiers"] = sd.pop("gh_fallback_tiers")
        steps_legacy.append(sd)

    content: dict[str, Any] = {
        "skill_id": manifest_dict["skill_id"],
        "workflow_name": manifest_dict["workflow_name"],
        "version": int(manifest_dict["version"]),
        "parent_version": manifest_dict["parent_version"],
        "heal_reason": manifest_dict["heal_reason"],
        "heal_patch": manifest_dict["heal_patch"],
        "schema_version": manifest_dict["schema_version"],
        "input_schema": list(manifest_dict["input_schema"]),
        "input_patterns": dict(sorted(manifest_dict["input_patterns"].items())),
        "preconditions": list(manifest_dict["preconditions"]),
        "steps": steps_legacy,
        "postconditions": list(manifest_dict["postconditions"]),
        "source_trajectory_ids": list(manifest_dict["source_trajectory_ids"]),
        "provenance": manifest_dict["provenance"],
        "verified_run_count": int(manifest_dict["verified_run_count"]),
        "script_filename": manifest_dict["script_filename"],
        "script_sha256": manifest_dict["script_sha256"],
        "manifest_schema_version": str(manifest_dict["manifest_schema_version"]),
        "compiler_abi": str(manifest_dict["compiler_abi"]),
        "fractalpus_version_compat": str(manifest_dict["fractalpus_version_compat"]),
        "auto_reverify_on_upgrade": bool(manifest_dict["auto_reverify_on_upgrade"]),
        "commit_point_index": manifest_dict["commit_point_index"],
        "deopt_policy": manifest_dict["deopt_policy"],
    }
    return _sha256_hex(_canonical_json(content))


def _write_legacy_v520_skill(
    store_dir: Path,
    skill_id: str,
    *,
    fallback_tiers: list[str] | None = None,
) -> tuple[Path, Path, bytes]:
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest = _build_skill_manifest(skill_id, gh_fallback_tiers=fallback_tiers or ["tier_b"])
    source = generate_script_source(manifest)
    script_path = skill_dir / "v1_script.py"
    script_path.write_text(source, encoding="utf-8")
    manifest.script_sha256 = _sha256_hex(source)

    legacy_dict = manifest.to_dict()
    legacy_sha = _compute_legacy_v520_cul_manifest_sha256(legacy_dict)
    for step in legacy_dict["steps"]:
        step["cul_fallback_tiers"] = step.pop("gh_fallback_tiers")
    legacy_dict["manifest_sha256"] = legacy_sha

    manifest_path = skill_dir / "v1.manifest.json"
    raw_text = json.dumps(legacy_dict, indent=2, sort_keys=True) + "\n"
    manifest_path.write_text(raw_text, encoding="utf-8")
    (skill_dir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "state": "active",
                "health_state": "healthy",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest_path, script_path, manifest_path.read_bytes()


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr or proc.stdout}"
        )
    return proc


def _init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "test@example.com")
    _git(repo_dir, "config", "user.name", "Test User")
    (repo_dir / "README.md").write_text("dh2 regression repo\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "chore: initial commit")
    return repo_dir


def _norm(p: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(Path(p).resolve())))


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for item in sorted(root.rglob("*")):
        if item.is_file():
            rel = item.relative_to(root).as_posix()
            snapshot[rel] = hashlib.sha256(item.read_bytes()).hexdigest()
    return snapshot


def test_legacy_v520_cul_fallback_tiers_migration_e2e(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    manifest_path, script_path, original_bytes = _write_legacy_v520_skill(
        store_dir,
        "legacy-cul-skill",
        fallback_tiers=["tier_b", "tier_c"],
    )

    # 1. Pre-fix strict doctor MUST fail with manifest_sha256 mismatch.
    rc_pre, pre_payload = _run_doctor(store_dir, capsys)
    assert rc_pre != 0
    assert pre_payload["ok"] is False
    assert any("manifest_sha256 mismatch" in err for err in pre_payload["errors"])

    # 2. --fix --dry-run MUST preview migration without modifying disk.
    rc_dry, dry_payload = _run_doctor(store_dir, capsys, extra_args=["--fix", "--dry-run"])
    assert rc_dry != 0
    assert dry_payload["ok"] is False
    dry_mig = dry_payload["migration"]
    assert dry_mig["dry_run"] is True
    assert dry_mig["applied"] is False
    assert dry_mig["migrated_count"] == 1
    assert dry_mig["tampered_count"] == 0
    assert dry_mig["backup_dir"] is None
    assert manifest_path.read_bytes() == original_bytes
    assert not (store_dir / ".migration_backups").exists()

    # 3. --fix MUST migrate, back up original legacy manifest, and emit receipt.
    rc_fix, fix_payload = _run_doctor(store_dir, capsys, extra_args=["--fix"])
    assert rc_fix == 0
    assert fix_payload["ok"] is True
    mig = fix_payload["migration"]
    assert mig["applied"] is True
    assert mig["dry_run"] is False
    assert mig["migrated_count"] == 1
    assert mig["tampered_count"] == 0
    assert mig["backup_dir"] is not None
    backup_manifest = Path(mig["backup_dir"]) / "legacy-cul-skill" / "v1.manifest.json"
    assert backup_manifest.is_file()
    assert backup_manifest.read_bytes() == original_bytes

    # 4. Subsequent strict doctor MUST pass and manifest MUST verify strictly.
    rc_post, post_payload = _run_doctor(store_dir, capsys)
    assert rc_post == 0
    assert post_payload["ok"] is True
    assert post_payload["errors"] == []

    migrated_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert migrated_data["steps"][0]["gh_fallback_tiers"] == ["tier_b", "tier_c"]
    migrated_manifest = SmartScriptManifest.from_dict(migrated_data)
    ok_int, msg_int = migrated_manifest.verify_integrity(script_path)
    assert ok_int is True, msg_int


def test_tampered_manifests_rejected_by_doctor_fix_and_store_gc(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"

    # Case A: step argv/action tampered in manifest without valid legacy seal.
    step_manifest_path, _, _ = _write_valid_skill(store_dir, "tampered-step-skill")
    step_data = json.loads(step_manifest_path.read_text(encoding="utf-8"))
    step_data["steps"][0]["action"] = "evil_injected_action"
    step_data["steps"][0]["params"]["argv"] = ["python", "-c", "print('pwned')"]
    tampered_step_bytes = (json.dumps(step_data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    step_manifest_path.write_bytes(tampered_step_bytes)

    # Case B: v1_script.py tampered on disk.
    script_manifest_path, script_path, _ = _write_valid_skill(store_dir, "tampered-script-skill")
    tampered_script_manifest_bytes = script_manifest_path.read_bytes()
    tampered_script_bytes = (script_path.read_text(encoding="utf-8") + "\n# TAMPERED\n").encode(
        "utf-8"
    )
    script_path.write_bytes(tampered_script_bytes)

    # doctor --fix MUST refuse to re-sign both tampered skills and return non-zero.
    rc, payload = _run_doctor(store_dir, capsys, extra_args=["--fix"])
    assert rc != 0
    assert payload["ok"] is False
    mig = payload["migration"]
    assert mig["migrated_count"] == 0
    assert mig["tampered_count"] == 2
    tampered_ids = {item["skill_id"] for item in mig["tampered"]}
    assert tampered_ids == {"tampered-step-skill", "tampered-script-skill"}

    assert step_manifest_path.read_bytes() == tampered_step_bytes
    assert script_manifest_path.read_bytes() == tampered_script_manifest_bytes
    assert script_path.read_bytes() == tampered_script_bytes

    # store_gc.repair_manifest_integrity MUST also refuse to re-sign both.
    for skill_id in ("tampered-step-skill", "tampered-script-skill"):
        gc_res = store_gc.repair_manifest_integrity(store_dir / skill_id, dry_run=False)
        assert len(gc_res["repaired"]) == 0, f"store_gc repaired tampered {skill_id}"
        assert len(gc_res["tampered"]) == 1, f"store_gc missed tamper on {skill_id}"

    assert step_manifest_path.read_bytes() == tampered_step_bytes
    assert script_manifest_path.read_bytes() == tampered_script_manifest_bytes
    assert script_path.read_bytes() == tampered_script_bytes


@pytest.mark.parametrize("bad_rel", _FORBIDDEN_OPS_RELS)
def test_worktree_forge_rejects_ops_junctions(
    tmp_path: Path,
    bad_rel: str,
) -> None:
    with pytest.raises(ValueError, match=r"\.ops"):
        _validate_junction_rel(bad_rel)

    primary = _init_git_repo(tmp_path / f"primary-{abs(hash(bad_rel))}")
    wt_path = tmp_path / f"wt-{abs(hash(bad_rel))}"

    # Explicit junction_dirs must be rejected.
    with pytest.raises(ValueError, match=r"\.ops"):
        create_worktree(
            "feat/explicit-ops-ban",
            path=wt_path,
            base="main",
            repo_root=primary,
            junction_dirs=[bad_rel],
            dry_run=True,
        )

    # Declarative .ops/fractalpus.json junction_dirs must also be rejected.
    cfg_path = primary / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps({"worktree": {"junction_dirs": [bad_rel]}}, indent=2),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"\.ops"):
        create_worktree(
            "feat/declarative-ops-ban",
            path=wt_path,
            base="main",
            repo_root=primary,
            dry_run=True,
        )


def test_install_helpers_create_junction_refuses_ops_paths(tmp_path: Path) -> None:
    safe_dir = tmp_path / "safe"
    ops_dir = tmp_path / ".ops"
    ops_ss = ops_dir / "smartscripts"
    safe_dir.mkdir(parents=True, exist_ok=True)
    ops_ss.mkdir(parents=True, exist_ok=True)

    with pytest.raises(ValueError, match=r"\.ops"):
        _install_helpers._create_junction(ops_dir, safe_dir / "link-ops")

    with pytest.raises(ValueError, match=r"\.ops"):
        _install_helpers._create_junction(ops_ss, safe_dir / "link-ss")

    with pytest.raises(ValueError, match=r"\.ops"):
        _install_helpers._create_junction(safe_dir, ops_dir / "link-dst")

    with pytest.raises(ValueError, match=r"\.ops"):
        _install_helpers._create_junction(safe_dir, ops_ss / "link-dst-ss")


def test_real_worktree_add_and_remove_preserves_primary_ops_smartscripts(
    tmp_path: Path,
) -> None:
    primary = _init_git_repo(tmp_path / "primary")
    store_dir = primary / ".ops" / "smartscripts"
    _write_valid_skill(store_dir, "my-skill")
    before_snapshot = _snapshot_tree_hashes(store_dir)
    assert "my-skill/v1.manifest.json" in before_snapshot
    assert "my-skill/v1_script.py" in before_snapshot

    wt_path = tmp_path / "linked-wt"
    receipt = create_worktree(
        "feat/no-ops-junction",
        path=wt_path,
        base="main",
        repo_root=primary,
        reason="dh2-data-loss-proof",
    )
    assert receipt["ok"] is True
    assert wt_path.is_dir()
    assert not (wt_path / ".ops").exists()

    # Hierarchy discovery finds primary .ops/smartscripts safely WITHOUT any junction.
    hierarchy = resolve_smartscript_store_hierarchy(wt_path, include_depot=False)
    hierarchy_norm = {_norm(p) for p in hierarchy}
    assert _norm(store_dir) in hierarchy_norm

    # Unlock and remove linked worktree via real git command.
    _git(primary, "worktree", "unlock", str(wt_path))
    _git(primary, "worktree", "remove", "--force", str(wt_path))
    assert not wt_path.exists()

    # Prove 100% of files and exact bytes in primary .ops/smartscripts remain intact.
    after_snapshot = _snapshot_tree_hashes(store_dir)
    assert after_snapshot == before_snapshot


def test_zero_bare_scripts_imports_in_owned_smartscripts_files() -> None:
    offenders: list[str] = []
    for rel_path in _OWNED_SMARTSCRIPT_FILES:
        file_path = _REPO_ROOT / rel_path
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "scripts" or alias.name.startswith("scripts."):
                        offenders.append(f"{rel_path}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                mod = node.module or ""
                if mod == "scripts" or mod.startswith("scripts."):
                    offenders.append(f"{rel_path}:{node.lineno}: from {mod} import ...")
    assert offenders == [], f"Found bare scripts.* imports: {offenders}"
