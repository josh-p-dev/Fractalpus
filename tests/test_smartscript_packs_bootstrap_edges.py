"""Edge-case & fail-closed validation tests for stack_packs and project_bootstrap."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.onboarding_cells.adapters import PolyglotStackDetection
from fractalpus.smartscripts import project_bootstrap, stack_packs
from fractalpus.smartscripts.compiler import SmartScriptManifest

# ---------------------------------------------------------------------------
# 1. stack_packs.execute_stack_pack
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_skill_id", ["", "   ", "\t\n", None, 123, ["stack-python-verify"]])
def test_execute_stack_pack_invalid_skill_id(tmp_path: Path, bad_skill_id: Any) -> None:
    res = stack_packs.execute_stack_pack(bad_skill_id, tmp_path)
    assert res["ok"] is False
    assert res["status"] == "invalid_skill_id"
    assert res["skill_id"] == bad_skill_id
    assert res.get("error")


def test_execute_stack_pack_unknown_skill_id(tmp_path: Path) -> None:
    res = stack_packs.execute_stack_pack("stack-does-not-exist", tmp_path)
    assert res["ok"] is False
    assert res["status"] == "unknown_skill_id"
    assert res["skill_id"] == "stack-does-not-exist"
    assert "Unknown" in res["error"]


@pytest.mark.parametrize("bad_root", ["", "   ", "\n", None, 42, object()])
def test_execute_stack_pack_invalid_repo_root_type_or_empty(bad_root: Any) -> None:
    res = stack_packs.execute_stack_pack("stack-python-verify", bad_root)
    assert res["ok"] is False
    assert res["status"] == "invalid_repo_root"
    assert res.get("error")


def test_execute_stack_pack_nonexistent_repo_root(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    res = stack_packs.execute_stack_pack("stack-python-verify", missing)
    assert res["ok"] is False
    assert res["status"] == "invalid_repo_root"


@pytest.mark.parametrize("bad_flag", [1, 0, "true", "false", None, []])
def test_execute_stack_pack_non_bool_dry_run(tmp_path: Path, bad_flag: Any) -> None:
    res = stack_packs.execute_stack_pack("stack-python-verify", tmp_path, dry_run=bad_flag)
    assert res["ok"] is False
    assert res["status"] == "invalid_flag"


@pytest.mark.parametrize("bad_flag", [1, 0, "true", "false", None, {}])
def test_execute_stack_pack_non_bool_prune(tmp_path: Path, bad_flag: Any) -> None:
    res = stack_packs.execute_stack_pack("stack-python-verify", tmp_path, prune=bad_flag)
    assert res["ok"] is False
    assert res["status"] == "invalid_flag"


# ---------------------------------------------------------------------------
# 2. stack_packs.build_stack_pack_manifest
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_version",
    [True, False, 0, -1, -100, 1.5, float("nan"), float("inf"), float("-inf"), "1", None],
)
def test_build_stack_pack_manifest_invalid_version(bad_version: Any) -> None:
    with pytest.raises(ValueError):
        stack_packs.build_stack_pack_manifest("stack-python-verify", version=bad_version)


@pytest.mark.parametrize("bad_skill_id", ["", "   ", "unknown-pack", None, 99])
def test_build_stack_pack_manifest_invalid_skill_id(bad_skill_id: Any) -> None:
    with pytest.raises(ValueError):
        stack_packs.build_stack_pack_manifest(bad_skill_id, version=1)


def test_build_stack_pack_manifest_valid_round_trip(tmp_path: Path) -> None:
    manifest, script_source = stack_packs.build_stack_pack_manifest("stack-python-verify", version=2)
    assert manifest.skill_id == "stack-python-verify"
    assert manifest.version == 2
    assert manifest.script_filename == "v2_script.py"
    assert len(manifest.script_sha256) == 64
    assert len(manifest.manifest_sha256) == 64

    script_path = tmp_path / manifest.script_filename
    manifest_path = tmp_path / "v2.manifest.json"
    script_path.write_text(script_source, encoding="utf-8")
    manifest.save(manifest_path)

    loaded = SmartScriptManifest.load(manifest_path)
    ok, reason = loaded.verify_integrity(script_path)
    assert ok is True, reason
    assert loaded.version == 2
    assert loaded.skill_id == "stack-python-verify"


# ---------------------------------------------------------------------------
# 3. stack_packs.materialize_stack_packs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_root", ["", "   ", None, 123])
def test_materialize_stack_packs_invalid_repo_root(tmp_path: Path, bad_root: Any) -> None:
    with pytest.raises(ValueError):
        stack_packs.materialize_stack_packs(bad_root, store_dir=tmp_path / "store")


@pytest.mark.parametrize("bad_store", ["", "   ", 123, ["store"]])
def test_materialize_stack_packs_invalid_store_dir(tmp_path: Path, bad_store: Any) -> None:
    with pytest.raises(ValueError):
        stack_packs.materialize_stack_packs(tmp_path, store_dir=bad_store)


@pytest.mark.parametrize("bad_overwrite", [1, 0, "true", None])
def test_materialize_stack_packs_non_bool_overwrite(tmp_path: Path, bad_overwrite: Any) -> None:
    with pytest.raises(ValueError):
        stack_packs.materialize_stack_packs(
            tmp_path,
            store_dir=tmp_path / "store",
            overwrite=bad_overwrite,
        )


def test_materialize_stack_packs_rejects_string_stacks(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        stack_packs.materialize_stack_packs(
            tmp_path,
            store_dir=tmp_path / "store",
            stacks="python",
        )


@pytest.mark.parametrize("bad_item", ["", "   ", None, 42])
def test_materialize_stack_packs_rejects_empty_or_non_str_stack_item(
    tmp_path: Path, bad_item: Any
) -> None:
    with pytest.raises(ValueError):
        stack_packs.materialize_stack_packs(
            tmp_path,
            store_dir=tmp_path / "store",
            stacks=[bad_item],
        )


def test_materialize_stack_packs_valid_round_trip(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    store = tmp_path / "store"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    first = stack_packs.materialize_stack_packs(repo, store_dir=store, stacks=["python"])
    assert first["materialized"] == ["stack-python-verify"]
    assert first["skipped"] == []

    skill_dir = store / "stack-python-verify"
    assert (skill_dir / "v1.manifest.json").is_file()
    assert (skill_dir / "v1_script.py").is_file()
    active = json.loads((skill_dir / "active.json").read_text(encoding="utf-8"))
    assert active["active_version"] == 1

    # Second run is idempotent (skipped, not re-materialized).
    second = stack_packs.materialize_stack_packs(repo, store_dir=store, stacks=["python"])
    assert second["materialized"] == []
    assert second["skipped"] == ["stack-python-verify"]


# ---------------------------------------------------------------------------
# 4. stack_packs._run_cmd
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf"), float("-inf"), -1, 0, True, False])
def test_run_cmd_rejects_invalid_timeout_s(tmp_path: Path, bad_timeout: Any) -> None:
    rc, out, err = stack_packs._run_cmd(["python", "--version"], cwd=tmp_path, timeout_s=bad_timeout)
    assert rc == 1
    assert out == ""
    assert "timeout_s" in err


# ---------------------------------------------------------------------------
# 5. stack_packs.detect_repo_stacks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_root", ["", "   ", "\t", None, 123, []])
def test_detect_repo_stacks_invalid_repo_root(bad_root: Any) -> None:
    with pytest.raises(ValueError):
        stack_packs.detect_repo_stacks(bad_root)


# ---------------------------------------------------------------------------
# 6. project_bootstrap functions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_root", ["", "   ", "\n", None, 42, {}])
def test_project_bootstrap_rejects_invalid_repo_root(bad_root: Any) -> None:
    with pytest.raises(ValueError):
        project_bootstrap.detect_project_stacks(bad_root)
    with pytest.raises(ValueError):
        project_bootstrap.get_smartscripts_auto_activate_state(bad_root)
    with pytest.raises(ValueError):
        project_bootstrap.record_smartscripts_auto_activate_choice(bad_root, True)
    with pytest.raises(ValueError):
        project_bootstrap.ensure_project_smartscripts(bad_root)


@pytest.mark.parametrize("bad_enabled", [1, 0, "true", "false", None])
def test_record_smartscripts_auto_activate_choice_non_bool(
    tmp_path: Path, bad_enabled: Any
) -> None:
    with pytest.raises(ValueError):
        project_bootstrap.record_smartscripts_auto_activate_choice(tmp_path, bad_enabled)


@pytest.mark.parametrize("bad_force", [1, 0, "true", "false", None])
def test_ensure_project_smartscripts_non_bool_force(tmp_path: Path, bad_force: Any) -> None:
    with pytest.raises(ValueError):
        project_bootstrap.ensure_project_smartscripts(tmp_path, force=bad_force)


def test_project_bootstrap_round_trip_and_noop_cache_hit(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'edge-demo'\n", encoding="utf-8")

    assert project_bootstrap.get_smartscripts_auto_activate_state(repo) is None
    cfg_path = project_bootstrap.record_smartscripts_auto_activate_choice(repo, True)
    assert cfg_path.is_file()
    assert project_bootstrap.get_smartscripts_auto_activate_state(repo) is True

    first = project_bootstrap.ensure_project_smartscripts(repo)
    assert first["status"] == "seeded"
    assert first["cached"] is False
    assert "python" in first["stacks"]
    assert first["auto_activate"] is True
    assert first["consent_notice"] == ""
    assert Path(first["capability_index_path"]).is_file()

    second = project_bootstrap.ensure_project_smartscripts(repo)
    assert second["status"] == "noop"
    assert second["cached"] is True
    assert second["fingerprint"] == first["fingerprint"]


# ---------------------------------------------------------------------------
# 7. project_bootstrap._build_stack_verify_pack
# ---------------------------------------------------------------------------


def _make_detection(stack_id: str, confidence: float | bool) -> PolyglotStackDetection:
    return PolyglotStackDetection(
        stack_id=stack_id,
        display_name="Demo",
        confidence=confidence,  # type: ignore[arg-type]
        detected_tools=[],
        test_commands=[],
        lint_commands=[],
        build_commands=[],
        marker_evidence=[],
        source="test",
    )


@pytest.mark.parametrize("bad_stack_id", ["", "   ", "\t"])
def test_build_stack_verify_pack_rejects_empty_stack_id(bad_stack_id: str) -> None:
    with pytest.raises(ValueError):
        project_bootstrap._build_stack_verify_pack(_make_detection(bad_stack_id, 0.9))


@pytest.mark.parametrize(
    "bad_confidence",
    [math.nan, math.inf, -math.inf, -0.01, 1.01, True, False],
)
def test_build_stack_verify_pack_rejects_invalid_confidence(bad_confidence: Any) -> None:
    with pytest.raises(ValueError):
        project_bootstrap._build_stack_verify_pack(_make_detection("python", bad_confidence))


# ---------------------------------------------------------------------------
# 8. project_bootstrap._compact_proof_certificate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("non_true_verified", ["false", "true", "yes", 1, 0, None, False])
def test_compact_proof_certificate_does_not_coerce_non_bool_verified(
    non_true_verified: Any,
) -> None:
    compact = project_bootstrap._compact_proof_certificate(
        "stack-python-verify",
        {
            "schema_version": "1.0",
            "verified": non_true_verified,
            "verdict": "fail",
            "certificate_sha256": "abc",
            "manifest_sha256": "def",
        },
    )
    assert compact is not None
    assert compact["verified"] is False


def test_compact_proof_certificate_accepts_literal_true() -> None:
    compact = project_bootstrap._compact_proof_certificate(
        "stack-python-verify",
        {
            "schema_version": "1.0",
            "verified": True,
            "verdict": "pass",
            "certificate_sha256": "abc",
            "manifest_sha256": "def",
        },
    )
    assert compact is not None
    assert compact["verified"] is True
